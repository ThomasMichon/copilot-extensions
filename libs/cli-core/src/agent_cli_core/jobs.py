"""SQLite-WAL outer-job ledger and ``$CE_PARENT_CLAIM_REF`` emergent-artifact tracking."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import os
import secrets
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .planes import DryRunPlan, Tier
from .streams import OutputFormat, emit_records

CE_PARENT_CLAIM_REF = "CE_PARENT_CLAIM_REF"
CE_JOB_ID = "CE_JOB_ID"

_CREATE_NO_WINDOW = 0x08000000
_CREATE_SUSPENDED = 0x00000004
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_STILL_ACTIVE = 259


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _WindowsJobScope:
    """Contain a spawned Windows process and its descendants in a kill-on-close Job."""

    def __init__(self, handle: int = 0) -> None:
        self._handle: int = handle

    @classmethod
    def open(cls) -> _WindowsJobScope:
        if sys.platform != "win32":
            return cls(0)
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            raise OSError("ctypes.windll is unavailable on Windows")
        k32 = windll.kernel32
        k32.CreateJobObjectW.restype = ctypes.c_void_p
        raw_h = k32.CreateJobObjectW(None, None)
        if not raw_h:
            raise OSError("CreateJobObjectW failed while initializing job containment")
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(
            ctypes.c_void_p(raw_h),
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            k32.CloseHandle(ctypes.c_void_p(raw_h))
            raise OSError("SetInformationJobObject failed while configuring kill-on-close Job")
        return cls(int(raw_h))

    def assign(self, proc: subprocess.Popen[bytes]) -> None:
        if sys.platform != "win32":
            return
        windll = getattr(ctypes, "windll", None)
        proc_h = int(getattr(proc, "_handle", 0) or 0)
        if not self._handle or not proc_h or windll is None:
            raise OSError("Missing Windows Job or process handle for child assignment")
        ok = bool(
            windll.kernel32.AssignProcessToJobObject(
                ctypes.c_void_p(self._handle), ctypes.c_void_p(proc_h)
            )
        )
        if not ok:
            raise OSError("AssignProcessToJobObject failed; refusing to resume uncontained child")

    def resume(self, proc: subprocess.Popen[bytes]) -> None:
        if sys.platform != "win32":
            return
        windll = getattr(ctypes, "windll", None)
        proc_h = int(getattr(proc, "_handle", 0) or 0)
        if not proc_h or windll is None:
            raise OSError("Missing Windows process handle for child resume")
        ntstatus = int(windll.ntdll.NtResumeProcess(ctypes.c_void_p(proc_h)))
        if ntstatus != 0:
            raise OSError(f"NtResumeProcess failed (ntstatus=0x{ntstatus & 0xFFFFFFFF:08x})")

    def terminate_and_close(self) -> None:
        windll = getattr(ctypes, "windll", None)
        if not self._handle or sys.platform != "win32" or windll is None:
            return
        h = ctypes.c_void_p(self._handle)
        self._handle = 0
        windll.kernel32.TerminateJobObject(h, 1)
        windll.kernel32.CloseHandle(h)

    def close(self) -> None:
        windll = getattr(ctypes, "windll", None)
        if not self._handle or sys.platform != "win32" or windll is None:
            return
        h = ctypes.c_void_p(self._handle)
        self._handle = 0
        windll.kernel32.CloseHandle(h)


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return False
        h = windll.kernel32.OpenProcess(0x1000, False, pid)
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not windll.kernel32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code)):
                return False
            return int(code.value) == _STILL_ACTIVE
        finally:
            windll.kernel32.CloseHandle(ctypes.c_void_p(h))
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_process_scope(
    proc: subprocess.Popen[bytes] | None, win_job: _WindowsJobScope
) -> None:
    if sys.platform == "win32":
        win_job.terminate_and_close()
        if proc is not None:
            with contextlib.suppress(OSError):
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5)
        return
    if proc is not None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            with contextlib.suppress(OSError):
                proc.kill()
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=5)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def default_jobs_db_path(*, environ: Mapping[str, str] | None = None) -> Path:
    """Resolve the shared SQLite-WAL job ledger path under durable home."""
    env = os.environ if environ is None else environ
    override = env.get("CE_JOBS_DB_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    durable = env.get("COPILOT_EXTENSIONS_DURABLE_HOME", "").strip()
    if durable:
        base = Path(durable).expanduser()
    else:
        agent_home = env.get("AGENT_HOME", "").strip()
        home = Path(agent_home).expanduser() if agent_home else Path.home()
        base = home / ".copilot-extensions"
    return base / "state" / "jobs.sqlite3"


@dataclass(frozen=True)
class JobArtifact:
    """One emergent artifact produced inside an outer ``job run`` execution."""

    artifact_id: int
    job_id: str
    parent_claim_ref: str
    kind: str
    ref: str
    metadata: dict[str, object]
    created_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "artifact_id": self.artifact_id,
            "job_id": self.job_id,
            "parent_claim_ref": self.parent_claim_ref,
            "kind": self.kind,
            "ref": self.ref,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class JobRecord:
    """Durable record of one outer-script job execution."""

    job_id: str
    name: str
    command: tuple[str, ...]
    cwd: str
    parent_claim_ref: str
    status: str
    pid: int | None
    returncode: int | None
    stdout_path: str
    stderr_path: str
    started_at: str
    ended_at: str | None
    idempotency_key: str | None = None
    owner_pid: int | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "job_id": self.job_id,
            "name": self.name,
            "command": list(self.command),
            "cwd": self.cwd,
            "parent_claim_ref": self.parent_claim_ref,
            "idempotency_key": self.idempotency_key,
            "status": self.status,
            "pid": self.pid,
            "returncode": self.returncode,
            "stdout_path": self.stdout_path,
            "stderr_path": self.stderr_path,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
        }


class JobLedger:
    """Concurrent-safe SQLite-WAL ledger for outer-loop scripted jobs and artifacts."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = (db_path or default_jobs_db_path()).resolve()
        self.logs_dir = self.db_path.parent / "job-logs"
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    command_json TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    parent_claim_ref TEXT NOT NULL,
                    idempotency_key TEXT,
                    owner_pid INTEGER,
                    status TEXT NOT NULL,
                    pid INTEGER,
                    returncode INTEGER,
                    stdout_path TEXT NOT NULL,
                    stderr_path TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT
                )
                """
            )
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
            if "idempotency_key" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN idempotency_key TEXT")
            if "owner_pid" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN owner_pid INTEGER")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_idempotency_key "
                "ON jobs(idempotency_key) WHERE idempotency_key IS NOT NULL"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS job_artifacts (
                    artifact_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    parent_claim_ref TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    ref TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(job_id, kind, ref)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_job_artifacts_job ON job_artifacts(job_id)"
            )

    def record_artifact(
        self,
        job_id: str,
        kind: str,
        ref: str,
        *,
        parent_claim_ref: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> bool:
        clean_job = job_id.strip()
        clean_kind = kind.strip()
        clean_ref = ref.strip()
        if not clean_job or not clean_kind or not clean_ref:
            return False
        meta_json = json.dumps(dict(metadata or {}), sort_keys=True, ensure_ascii=False)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO job_artifacts (
                    job_id, parent_claim_ref, kind, ref, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_job,
                    parent_claim_ref.strip(),
                    clean_kind,
                    clean_ref,
                    meta_json,
                    _utc_now_iso(),
                ),
            )
            return cur.rowcount > 0

    def list_artifacts(
        self,
        *,
        job_id: str | None = None,
        parent_claim_ref: str | None = None,
        kind: str | None = None,
    ) -> list[JobArtifact]:
        clauses: list[str] = []
        params: list[object] = []
        if job_id:
            clauses.append("job_id = ?")
            params.append(job_id)
        if parent_claim_ref:
            clauses.append("parent_claim_ref = ?")
            params.append(parent_claim_ref)
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM job_artifacts {where} ORDER BY artifact_id ASC",
                params,
            ).fetchall()
        out: list[JobArtifact] = []
        for row in rows:
            try:
                parsed_meta = json.loads(str(row["metadata_json"]))
            except ValueError:
                parsed_meta = {}
            out.append(
                JobArtifact(
                    artifact_id=int(row["artifact_id"]),
                    job_id=str(row["job_id"]),
                    parent_claim_ref=str(row["parent_claim_ref"]),
                    kind=str(row["kind"]),
                    ref=str(row["ref"]),
                    metadata=parsed_meta if isinstance(parsed_meta, dict) else {},
                    created_at=str(row["created_at"]),
                )
            )
        return out

    def get_job(self, job_id: str) -> JobRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._row_to_job(row) if row is not None else None

    def list_jobs(self, *, limit: int = 50) -> list[JobRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY started_at DESC LIMIT ?", (max(1, limit),)
            ).fetchall()
        return [self._row_to_job(r) for r in rows]

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> JobRecord:
        try:
            raw_cmd = json.loads(str(row["command_json"]))
            cmd = tuple(str(x) for x in raw_cmd) if isinstance(raw_cmd, list) else ()
        except ValueError:
            cmd = ()
        return JobRecord(
            job_id=str(row["job_id"]),
            name=str(row["name"]),
            command=cmd,
            cwd=str(row["cwd"]),
            parent_claim_ref=str(row["parent_claim_ref"]),
            status=str(row["status"]),
            pid=(int(row["pid"]) if row["pid"] is not None else None),
            returncode=(int(row["returncode"]) if row["returncode"] is not None else None),
            stdout_path=str(row["stdout_path"]),
            stderr_path=str(row["stderr_path"]),
            started_at=str(row["started_at"]),
            ended_at=(str(row["ended_at"]) if row["ended_at"] is not None else None),
            idempotency_key=(
                str(row["idempotency_key"])
                if "idempotency_key" in row.keys() and row["idempotency_key"] is not None
                else None
            ),
            owner_pid=(
                int(row["owner_pid"])
                if "owner_pid" in row.keys() and row["owner_pid"] is not None
                else None
            ),
        )

    def _update_pid(self, job_id: str, pid: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE jobs SET pid = ? WHERE job_id = ?", (pid, job_id))

    def _outcome_receipt_path(self, job_id: str) -> Path:
        return self.logs_dir / f"{job_id}.outcome.json"

    def _write_outcome_receipt(
        self, job_id: str, status: str, rc: int | None, ended_at: str
    ) -> None:
        path = self._outcome_receipt_path(job_id)
        tmp = path.with_suffix(".json.tmp")
        with contextlib.suppress(OSError):
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            tmp.write_text(
                json.dumps(
                    {"status": status, "returncode": rc, "ended_at": ended_at},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            os.replace(tmp, path)

    def _recover_from_receipt(self, current: JobRecord) -> JobRecord | None:
        receipt_path = self._outcome_receipt_path(current.job_id)
        try:
            raw = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict) or not isinstance(raw.get("status"), str):
            return None
        rec_status = str(raw["status"])
        raw_rc = raw.get("returncode")
        rec_rc = int(raw_rc) if isinstance(raw_rc, int) else None
        rec_ended = str(raw.get("ended_at") or _utc_now_iso())
        with contextlib.suppress(OSError, sqlite3.Error):
            with self._connect() as conn:
                conn.execute(
                    "UPDATE jobs SET status = ?, returncode = ?, ended_at = ? "
                    "WHERE job_id = ? AND status = 'running'",
                    (rec_status, rec_rc, rec_ended, current.job_id),
                )
        reloaded = self.get_job(current.job_id)
        if reloaded is not None and reloaded.status != "running":
            return reloaded
        return JobRecord(
            job_id=current.job_id,
            name=current.name,
            command=current.command,
            cwd=current.cwd,
            parent_claim_ref=current.parent_claim_ref,
            status=rec_status,
            pid=current.pid,
            returncode=rec_rc,
            stdout_path=current.stdout_path,
            stderr_path=current.stderr_path,
            started_at=current.started_at,
            ended_at=rec_ended,
            idempotency_key=current.idempotency_key,
            owner_pid=current.owner_pid,
        )

    def _finalize_job_row(
        self, job_id: str, status: str, rc: int | None, ended_at: str | None = None
    ) -> None:
        eff_ended = ended_at or _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET status = ?, returncode = ?, ended_at = ? WHERE job_id = ?",
                (status, rc, eff_ended, job_id),
            )

    def _await_existing_job(
        self, existing_job: JobRecord, *, timeout: float | None
    ) -> tuple[JobRecord, list[JobArtifact]]:
        deadline = (time.monotonic() + timeout) if timeout is not None else None
        dead_owner_polls = 0
        child_exited_polls = 0
        current = existing_job
        while current.status == "running" and current.ended_at is None:
            recovered = self._recover_from_receipt(current)
            if recovered is not None:
                current = recovered
                break
            if deadline is not None and time.monotonic() >= deadline:
                break
            time.sleep(0.02)
            refreshed = self.get_job(current.job_id)
            if refreshed is None:
                break
            current = refreshed
            if current.status != "running" or current.ended_at is not None:
                break
            recovered = self._recover_from_receipt(current)
            if recovered is not None:
                current = recovered
                break
            owner_alive = (
                _pid_is_alive(current.owner_pid)
                if current.owner_pid is not None
                else False
            )
            child_alive = current.pid is not None and _pid_is_alive(current.pid)
            if child_alive:
                dead_owner_polls = 0
                child_exited_polls = 0
                continue
            if owner_alive:
                child_exited_polls += 1
                if child_exited_polls < 25:
                    continue
            else:
                dead_owner_polls += 1
                if dead_owner_polls < 6:
                    continue
            recovered_late = self._recover_from_receipt(current)
            if recovered_late is not None:
                current = recovered_late
                break
            with contextlib.suppress(OSError, sqlite3.Error):
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE jobs SET status = 'failed', ended_at = ? "
                        "WHERE job_id = ? AND status = 'running'",
                        (_utc_now_iso(), current.job_id),
                    )
            after = self.get_job(current.job_id)
            if after is not None and after.status != "running":
                current = after
            else:
                current = JobRecord(
                    job_id=current.job_id,
                    name=current.name,
                    command=current.command,
                    cwd=current.cwd,
                    parent_claim_ref=current.parent_claim_ref,
                    status="failed",
                    pid=current.pid,
                    returncode=current.returncode,
                    stdout_path=current.stdout_path,
                    stderr_path=current.stderr_path,
                    started_at=current.started_at,
                    ended_at=_utc_now_iso(),
                    idempotency_key=current.idempotency_key,
                    owner_pid=current.owner_pid,
                )
            break
        return current, self.list_artifacts(job_id=current.job_id)

    def run_command(
        self,
        command: Sequence[str],
        *,
        name: str | None = None,
        parent_claim_ref: str = "",
        idempotency_key: str | None = None,
        cwd: Path | None = None,
        timeout: float | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> tuple[JobRecord, list[JobArtifact]]:
        if not command:
            raise ValueError("job run requires a non-empty command")
        base_env = os.environ if environ is None else environ
        eff_parent_ref = (parent_claim_ref or base_env.get(CE_PARENT_CLAIM_REF, "")).strip()
        clean_key = (
            idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
        )
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        job_id = f"job-{ts}-{secrets.token_hex(4)}"
        job_name = (name or Path(command[0]).stem or "job").strip()
        work_dir = str((cwd or Path.cwd()).resolve())
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        stdout_file = self.logs_dir / f"{job_id}.stdout.log"
        stderr_file = self.logs_dir / f"{job_id}.stderr.log"
        started = _utc_now_iso()

        claimed_new = False
        existing_job: JobRecord | None = None
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO jobs (
                    job_id, name, command_json, cwd, parent_claim_ref, idempotency_key,
                    owner_pid, status, pid, returncode, stdout_path, stderr_path,
                    started_at, ended_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'running', NULL, NULL, ?, ?, ?, NULL)
                """,
                (
                    job_id,
                    job_name,
                    json.dumps(list(command), ensure_ascii=False),
                    work_dir,
                    eff_parent_ref,
                    clean_key,
                    os.getpid(),
                    str(stdout_file),
                    str(stderr_file),
                    started,
                ),
            )
            if cur.rowcount == 1:
                claimed_new = True
            elif clean_key is not None:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE idempotency_key = ?", (clean_key,)
                ).fetchone()
                if row is not None:
                    existing_job = self._row_to_job(row)

        if not claimed_new:
            assert existing_job is not None
            if (
                existing_job.command != tuple(command)
                or existing_job.cwd != work_dir
                or existing_job.parent_claim_ref != eff_parent_ref
            ):
                raise ValueError(
                    f"idempotency_key {clean_key!r} is already bound to a different job invocation"
                )
            return self._await_existing_job(existing_job, timeout=timeout)

        child_env = dict(base_env)
        child_env[CE_JOB_ID] = job_id
        child_env["CE_JOBS_DB_FILE"] = str(self.db_path)
        if eff_parent_ref:
            child_env[CE_PARENT_CLAIM_REF] = eff_parent_ref
        else:
            child_env.pop(CE_PARENT_CLAIM_REF, None)

        status = "failed"
        rc: int | None = None
        proc: subprocess.Popen[bytes] | None = None
        win_job = _WindowsJobScope(0)
        try:
            win_job = _WindowsJobScope.open()
            with (
                open(stdout_file, "wb") as out_fh,
                open(stderr_file, "wb") as err_fh,
            ):
                if sys.platform == "win32":
                    proc = subprocess.Popen(
                        list(command),
                        cwd=work_dir,
                        env=child_env,
                        stdin=subprocess.DEVNULL,
                        stdout=out_fh,
                        stderr=err_fh,
                        creationflags=_CREATE_NO_WINDOW | _CREATE_SUSPENDED,
                    )
                    win_job.assign(proc)
                    self._update_pid(job_id, proc.pid)
                    win_job.resume(proc)
                else:
                    proc = subprocess.Popen(
                        list(command),
                        cwd=work_dir,
                        env=child_env,
                        stdin=subprocess.DEVNULL,
                        stdout=out_fh,
                        stderr=err_fh,
                        start_new_session=True,
                    )
                    self._update_pid(job_id, proc.pid)
                try:
                    rc = proc.wait(timeout=timeout)
                    status = "succeeded" if rc == 0 else "failed"
                except subprocess.TimeoutExpired:
                    _terminate_process_scope(proc, win_job)
                    rc = 124
                    status = "timed_out"
        except BaseException:
            _terminate_process_scope(proc, win_job)
            with contextlib.suppress(Exception):
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE jobs SET status = 'failed', returncode = ?, ended_at = ? "
                        "WHERE job_id = ?",
                        (rc, _utc_now_iso(), job_id),
                    )
            raise
        finally:
            win_job.close()

        ended_ts = _utc_now_iso()
        self._write_outcome_receipt(job_id, status, rc, ended_ts)
        self._finalize_job_row(job_id, status, rc, ended_ts)
        final_job = self.get_job(job_id)
        assert final_job is not None
        return final_job, self.list_artifacts(job_id=job_id)

    def collect(self, job_id: str, *, max_bytes: int = 32768) -> dict[str, object]:
        job = self.get_job(job_id)
        if job is None:
            raise KeyError(f"Unknown job_id: {job_id}")

        def _tail_text(path_str: str) -> str:
            if max_bytes <= 0:
                return ""
            p = Path(path_str)
            if not p.is_file():
                return ""
            with open(p, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - max_bytes), os.SEEK_SET)
                raw = fh.read(max_bytes)
            return raw.decode("utf-8", errors="replace")

        return {
            "ok": job.status == "succeeded",
            "job": job.to_dict(),
            "stdout": _tail_text(job.stdout_path),
            "stderr": _tail_text(job.stderr_path),
            "artifacts": [a.to_dict() for a in self.list_artifacts(job_id=job_id)],
        }


def record_emergent_artifact(
    kind: str,
    ref: str,
    *,
    metadata: Mapping[str, object] | None = None,
    environ: Mapping[str, str] | None = None,
    db_path: Path | None = None,
) -> bool:
    """Best-effort hook for child CLIs to register an artifact when ``$CE_JOB_ID`` is active."""
    env = os.environ if environ is None else environ
    job_id = env.get(CE_JOB_ID, "").strip()
    parent_ref = env.get(CE_PARENT_CLAIM_REF, "").strip()
    if not job_id and not parent_ref:
        return False
    effective_job = job_id or f"claim:{parent_ref}"
    try:
        ledger = JobLedger(db_path=db_path or default_jobs_db_path(environ=env))
        return ledger.record_artifact(
            effective_job,
            kind,
            ref,
            parent_claim_ref=parent_ref,
            metadata=metadata,
        )
    except Exception:
        return False


def _parse_fmt(
    raw_fmt: str | None, json_flag: bool, default: OutputFormat = "table"
) -> OutputFormat:
    if raw_fmt == "json":
        return "json"
    if raw_fmt == "jsonl":
        return "jsonl"
    if raw_fmt == "table":
        return "table"
    return "json" if json_flag else default


def run_job_cli(
    argv: Sequence[str],
    *,
    prog: str = "agent-worktrees job",
    default_claim_ref: str = "",
    db_path: Path | None = None,
) -> int:
    """Execute ``job <run|status|artifacts|collect|record-artifact>``."""
    parser = argparse.ArgumentParser(prog=prog, allow_abbrev=False)
    sub = parser.add_subparsers(dest="verb", required=True)

    p_run = sub.add_parser(
        "run", allow_abbrev=False, help="Run a script/command and capture emergent artifacts"
    )
    p_run.add_argument("--name", help="Logical job name")
    p_run.add_argument("--claim-ref", default="", help="Override CE_PARENT_CLAIM_REF")
    p_run.add_argument(
        "--idempotency-key",
        default="",
        help="Caller-supplied key to deduplicate retries without re-running effects",
    )
    p_run.add_argument("--timeout", type=float, help="Wall-clock timeout in seconds")
    p_run.add_argument("--dry-run", action="store_true", help="Preview job execution plan")
    p_run.add_argument("--json", action="store_true")
    p_run.add_argument("command", nargs=argparse.REMAINDER, help="-- <command...>")

    p_status = sub.add_parser(
        "status", allow_abbrev=False, help="Inspect one job or list recent jobs"
    )
    p_status.add_argument("job_id", nargs="?")
    p_status.add_argument("--limit", type=int, default=20)
    p_status.add_argument("--format", choices=("json", "jsonl", "table"))
    p_status.add_argument("--json", action="store_true")

    p_art = sub.add_parser(
        "artifacts", allow_abbrev=False, help="List emergent artifacts captured by jobs"
    )
    p_art.add_argument("job_id", nargs="?")
    p_art.add_argument("--kind", help="Filter by artifact kind (worktree, pr, task, session)")
    p_art.add_argument("--format", choices=("json", "jsonl", "table"))
    p_art.add_argument("--json", action="store_true")

    p_col = sub.add_parser(
        "collect", allow_abbrev=False, help="Collect job status, bounded logs, and artifacts"
    )
    p_col.add_argument("job_id", help="Target job_id")
    p_col.add_argument("--max-bytes", type=int, default=32768)
    p_col.add_argument("--json", action="store_true")

    p_rec = sub.add_parser(
        "record-artifact",
        allow_abbrev=False,
        help="Register an emergent artifact into $CE_JOB_ID",
    )
    p_rec.add_argument("--job-id", default="", help="Explicit job_id (defaults to $CE_JOB_ID)")
    p_rec.add_argument("--kind", required=True)
    p_rec.add_argument("--ref", required=True)
    p_rec.add_argument("--meta", default="{}")
    p_rec.add_argument("--json", action="store_true")

    args = parser.parse_args(list(argv))
    preview_db = (db_path or default_jobs_db_path()).resolve()

    if args.verb == "run":
        cmd = list(args.command)
        if cmd[:1] == ["--"]:
            cmd = cmd[1:]
        if not cmd:
            if args.json:
                print(
                    json.dumps({"ok": False, "error": f"{prog} run: missing command after '--'"})
                )
            else:
                print(f"{prog} run: missing command after '--'", file=sys.stderr)
            return 2
        claim_ref = (
            args.claim_ref or os.environ.get(CE_PARENT_CLAIM_REF, "") or default_claim_ref
        ).strip()
        idem_key = args.idempotency_key.strip() or None
        if args.dry_run:
            plan = DryRunPlan(
                action=f"{prog} run",
                tier=Tier.SAFE,
                target=" ".join(cmd),
                steps=(
                    {
                        "step": "insert-job-row",
                        "db": str(preview_db),
                        "idempotency_key": idem_key,
                    },
                    {
                        "step": "spawn-command",
                        "command": cmd,
                        "env": {CE_PARENT_CLAIM_REF: claim_ref},
                    },
                ),
            )
            print(json.dumps(plan.to_dict(), indent=2 if not args.json else None))
            return 0
        ledger = JobLedger(db_path=db_path)
        try:
            job_rec, artifacts = ledger.run_command(
                cmd,
                name=args.name,
                parent_claim_ref=claim_ref,
                idempotency_key=idem_key,
                timeout=args.timeout,
            )
        except (OSError, ValueError) as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            else:
                print(f"{prog} run failed: {exc}", file=sys.stderr)
            return 1
        payload = {
            "ok": job_rec.status == "succeeded",
            "job": job_rec.to_dict(),
            "artifacts": [a.to_dict() for a in artifacts],
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(
                f"[{job_rec.status.upper()}] {job_rec.job_id} (rc={job_rec.returncode}, "
                f"artifacts={len(artifacts)})"
            )
        return 0 if job_rec.status == "succeeded" else (job_rec.returncode or 1)

    ledger = JobLedger(db_path=db_path)

    if args.verb == "status":
        fmt = _parse_fmt(args.format, bool(args.json))
        if args.job_id:
            found = ledger.get_job(args.job_id)
            if found is None:
                if args.json or fmt in ("json", "jsonl"):
                    print(json.dumps({"ok": False, "error": f"unknown job_id: {args.job_id}"}))
                else:
                    print(f"Unknown job_id: {args.job_id}", file=sys.stderr)
                return 1
            if fmt == "json" and args.json and args.format is None:
                print(json.dumps(found.to_dict(), ensure_ascii=False))
                return 0
            emit_records(
                [found.to_dict()],
                fmt=fmt,
                columns=("job_id", "name", "status", "returncode", "started_at"),
            )
            return 0
        jobs = [j.to_dict() for j in ledger.list_jobs(limit=args.limit)]
        emit_records(
            jobs, fmt=fmt, columns=("job_id", "name", "status", "returncode", "started_at")
        )
        return 0

    if args.verb == "artifacts":
        fmt = _parse_fmt(args.format, bool(args.json))
        items = [a.to_dict() for a in ledger.list_artifacts(job_id=args.job_id, kind=args.kind)]
        emit_records(
            items,
            fmt=fmt,
            columns=("artifact_id", "job_id", "kind", "ref", "parent_claim_ref"),
        )
        return 0

    if args.verb == "collect":
        try:
            bundle = ledger.collect(args.job_id, max_bytes=args.max_bytes)
        except KeyError as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc)}))
            else:
                print(str(exc), file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(bundle, ensure_ascii=False))
        else:
            job_d = bundle["job"]
            assert isinstance(job_d, dict)
            print(f"Job: {job_d['job_id']} ({job_d['status']}, rc={job_d['returncode']})")
            if bundle["stdout"]:
                print(f"--- stdout ---\n{bundle['stdout']}", end="")
            if bundle["stderr"]:
                print(f"--- stderr ---\n{bundle['stderr']}", end="")
        return 0 if bundle["ok"] else 1

    if args.verb == "record-artifact":
        try:
            meta_obj = json.loads(args.meta)
        except ValueError as exc:
            print(f"Invalid --meta JSON: {exc}", file=sys.stderr)
            return 2
        target_job = (args.job_id or os.environ.get(CE_JOB_ID, "")).strip()
        if not target_job:
            ok = record_emergent_artifact(
                args.kind,
                args.ref,
                metadata=meta_obj if isinstance(meta_obj, dict) else {},
                db_path=db_path,
            )
        else:
            ok = ledger.record_artifact(
                target_job,
                args.kind,
                args.ref,
                parent_claim_ref=os.environ.get(CE_PARENT_CLAIM_REF, ""),
                metadata=meta_obj if isinstance(meta_obj, dict) else {},
            )
        if args.json:
            print(json.dumps({"ok": ok, "kind": args.kind, "ref": args.ref}))
        return 0 if ok else 1

    return 2
