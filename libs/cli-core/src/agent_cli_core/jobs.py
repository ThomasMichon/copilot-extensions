"""SQLite-WAL outer-job ledger and ``$CE_PARENT_CLAIM_REF`` emergent-artifact tracking."""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import secrets
import select
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from ._job_models import (
    CE_JOB_ID as CE_JOB_ID,
)
from ._job_models import (
    CE_PARENT_CLAIM_REF as CE_PARENT_CLAIM_REF,
)
from ._job_models import (
    JobArtifact as JobArtifact,
)
from ._job_models import (
    JobRecord as JobRecord,
)
from ._job_models import (
    _utc_now_iso,
)
from ._job_models import (
    default_jobs_db_path as default_jobs_db_path,
)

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


_HAS_PROCFS: bool = sys.platform != "win32" and Path("/proc/self/stat").is_file()
_PS_ZOMBIE_TTL_S: float = 0.50


def _ps_pid_not_zombie(pid: int) -> bool:
    try:
        ps_proc = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return True
    stat_out = (ps_proc.stdout or "").strip().upper()
    if ps_proc.returncode != 0 or not stat_out or stat_out.startswith("Z"):
        return False
    return True


def pid_is_alive(pid: int) -> bool:
    """Return True if ``pid`` is a live, non-zombie OS process without reaping it."""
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
    except PermissionError:
        pass
    except OSError:
        return False

    if pid == os.getpid():
        return True

    if _HAS_PROCFS:
        try:
            stat_txt = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        rpar = stat_txt.rfind(")")
        if rpar != -1:
            fields = stat_txt[rpar + 1 :].strip().split()
            if fields and fields[0].upper().startswith(("Z", "X")):
                return False
        return True

    return _ps_pid_not_zombie(pid)


_pid_is_alive = pid_is_alive


def _probe_wait_pid(pid: int, ps_alive_until: dict[int, float]) -> bool:
    """Check PID liveness during replay waits without reaping or ``ps`` churn."""
    if _pid_is_alive is not pid_is_alive:
        return _pid_is_alive(pid)
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32" or _HAS_PROCFS:
        return pid_is_alive(pid)
    try:
        os.kill(pid, 0)
    except PermissionError:
        pass
    except OSError:
        ps_alive_until.pop(pid, None)
        return False
    now = time.monotonic()
    if now < ps_alive_until.get(pid, 0.0):
        return True
    if _ps_pid_not_zombie(pid):
        ps_alive_until[pid] = now + _PS_ZOMBIE_TTL_S
        return True
    ps_alive_until.pop(pid, None)
    return False


def _ensure_private_dir(path: Path, *, created_only: bool = False) -> None:
    """Create ``path`` safely; restrict newly created/owned dirs to ``0700`` on POSIX."""
    missing: list[Path] = []
    cur = path
    while not cur.exists():
        missing.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32" and os.name != "nt":
        targets = missing if created_only else [path, *missing]
        for target in targets:
            with contextlib.suppress(OSError):
                os.chmod(target, 0o700)


def _open_private_wb(path: Path) -> BinaryIO:
    """Open ``path`` for binary write with ``0600`` mode on POSIX."""
    if sys.platform != "win32" and os.name != "nt":
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
            return os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
    return open(path, "wb")


def _drain_sentinel_pipe(sentinel_r: int | None, *, max_wait: float = 2.0) -> None:
    if sentinel_r is None:
        return
    deadline = time.monotonic() + max_wait
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        try:
            ready, _, _ = select.select([sentinel_r], [], [], min(0.1, rem))
        except (OSError, ValueError):
            break
        if not ready:
            continue
        try:
            chunk = os.read(sentinel_r, 4096)
        except OSError:
            break
        if not chunk:
            break


def _wait_and_settle_posix_scope(
    proc: subprocess.Popen[bytes],
    sentinel_r: int | None,
    *,
    timeout: float | None,
    command: Sequence[str],
) -> int:
    """Wait for root exit without reaping, retire remaining group members, then reap root."""
    deadline = (time.monotonic() + timeout) if timeout is not None else None
    waitid_fn = getattr(os, "waitid", None)
    p_pid = getattr(os, "P_PID", None)
    wexited = getattr(os, "WEXITED", None)
    wnowait = getattr(os, "WNOWAIT", None)
    wnohang = int(getattr(os, "WNOHANG", 1))
    sleep_s = 0.005

    while proc.returncode is None:
        if (
            callable(waitid_fn)
            and p_pid is not None
            and wexited is not None
            and wnowait is not None
        ):
            try:
                info = waitid_fn(p_pid, proc.pid, int(wexited) | int(wnowait) | wnohang)
                if info is not None:
                    break
            except ChildProcessError:
                break
            except OSError:
                if not pid_is_alive(proc.pid):
                    break
        elif not pid_is_alive(proc.pid):
            break

        now = time.monotonic()
        if deadline is not None and now >= deadline:
            raise subprocess.TimeoutExpired(list(command), timeout or 0.0)
        wait_step = (
            min(sleep_s, max(0.0, deadline - now)) if deadline is not None else sleep_s
        )
        time.sleep(wait_step)
        sleep_s = min(0.05, sleep_s * 1.5)

    # While `proc.returncode is None`, the exited leader remains an unreaped zombie in our
    # process table, so numeric PGID `proc.pid` cannot be reused while we retire descendants.
    if sys.platform != "win32" and proc.returncode is None:
        kill_sig = int(getattr(signal, "SIGKILL", signal.SIGTERM))
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, kill_sig)
    _drain_sentinel_pipe(sentinel_r, max_wait=2.0)
    return proc.wait(timeout=5)


def _terminate_process_scope(
    proc: subprocess.Popen[bytes] | None,
    win_job: _WindowsJobScope,
    sentinel_r: int | None = None,
) -> None:
    if sys.platform == "win32":
        win_job.terminate_and_close()
        if proc is not None:
            with contextlib.suppress(OSError):
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5)
        return
    if proc is not None and proc.returncode is None:
        kill_sig = int(getattr(signal, "SIGKILL", signal.SIGTERM))
        try:
            os.killpg(proc.pid, kill_sig)
        except (ProcessLookupError, PermissionError, OSError):
            with contextlib.suppress(OSError):
                proc.kill()
        _drain_sentinel_pipe(sentinel_r, max_wait=2.0)
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=5)


class JobLedger:
    """Concurrent-safe SQLite-WAL ledger for outer-loop scripted jobs and artifacts."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = (db_path or default_jobs_db_path()).resolve()
        self.logs_dir = self.db_path.parent / "job-logs"
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        _ensure_private_dir(self.db_path.parent, created_only=True)
        if sys.platform != "win32" and os.name != "nt" and not self.db_path.is_dir():
            fd = os.open(self.db_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                with contextlib.suppress(OSError):
                    os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            if sys.platform != "win32" and os.name != "nt":
                for suffix in ("-wal", "-shm"):
                    sidecar = Path(f"{self.db_path}{suffix}")
                    if sidecar.is_file():
                        with contextlib.suppress(OSError):
                            os.chmod(sidecar, 0o600)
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
            _ensure_private_dir(self.logs_dir, created_only=False)
            payload = json.dumps(
                {"status": status, "returncode": rc, "ended_at": ended_at},
                ensure_ascii=False,
            ).encode("utf-8")
            with _open_private_wb(tmp) as fh:
                fh.write(payload)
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
        ps_alive_until: dict[int, float] = {}
        poll_sleep = 0.02
        dead_owner_since: float | None = None
        dead_owner_polls = 0
        child_exited_since: float | None = None
        child_exited_polls = 0
        current = existing_job
        while current.status == "running" and current.ended_at is None:
            recovered = self._recover_from_receipt(current)
            if recovered is not None:
                current = recovered
                break
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                break
            sleep_for = (
                min(poll_sleep, max(0.0, deadline - now))
                if deadline is not None
                else poll_sleep
            )
            time.sleep(sleep_for)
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
                _probe_wait_pid(current.owner_pid, ps_alive_until)
                if current.owner_pid is not None
                else False
            )
            child_alive = (
                current.pid is not None
                and _probe_wait_pid(current.pid, ps_alive_until)
            )
            now = time.monotonic()
            if child_alive or (owner_alive and current.pid is None):
                dead_owner_since = None
                dead_owner_polls = 0
                child_exited_since = None
                child_exited_polls = 0
                poll_sleep = min(0.20, poll_sleep * 1.6)
                continue
            poll_sleep = 0.05
            if owner_alive:
                dead_owner_since = None
                dead_owner_polls = 0
                if child_exited_since is None:
                    child_exited_since = now
                child_exited_polls += 1
                if child_exited_polls < 2 or (now - child_exited_since) < 0.45:
                    continue
            else:
                child_exited_since = None
                child_exited_polls = 0
                if dead_owner_since is None:
                    dead_owner_since = now
                dead_owner_polls += 1
                if dead_owner_polls < 2 or (now - dead_owner_since) < 0.12:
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
        _ensure_private_dir(self.logs_dir, created_only=False)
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
        sentinel_r: int | None = None
        sentinel_w: int | None = None
        win_job = _WindowsJobScope(0)
        try:
            win_job = _WindowsJobScope.open()
            with (
                _open_private_wb(stdout_file) as out_fh,
                _open_private_wb(stderr_file) as err_fh,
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
                    try:
                        rc = proc.wait(timeout=timeout)
                        win_job.terminate_and_close()
                        status = "succeeded" if rc == 0 else "failed"
                    except subprocess.TimeoutExpired:
                        _terminate_process_scope(proc, win_job)
                        rc = 124
                        status = "timed_out"
                else:
                    sentinel_r, sentinel_w = os.pipe()
                    os.set_inheritable(sentinel_w, True)
                    try:
                        proc = subprocess.Popen(
                            list(command),
                            cwd=work_dir,
                            env=child_env,
                            stdin=subprocess.DEVNULL,
                            stdout=out_fh,
                            stderr=err_fh,
                            start_new_session=True,
                            pass_fds=(sentinel_w,),
                        )
                    finally:
                        os.close(sentinel_w)
                        sentinel_w = None
                    self._update_pid(job_id, proc.pid)
                    try:
                        rc = _wait_and_settle_posix_scope(
                            proc, sentinel_r, timeout=timeout, command=command
                        )
                        status = "succeeded" if rc == 0 else "failed"
                    except subprocess.TimeoutExpired:
                        _terminate_process_scope(proc, win_job, sentinel_r=sentinel_r)
                        rc = 124
                        status = "timed_out"
        except BaseException:
            _terminate_process_scope(proc, win_job, sentinel_r=sentinel_r)
            with contextlib.suppress(Exception):
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE jobs SET status = 'failed', returncode = ?, ended_at = ? "
                        "WHERE job_id = ?",
                        (rc, _utc_now_iso(), job_id),
                    )
            raise
        finally:
            if sentinel_w is not None:
                with contextlib.suppress(OSError):
                    os.close(sentinel_w)
            if sentinel_r is not None:
                with contextlib.suppress(OSError):
                    os.close(sentinel_r)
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


def run_job_cli(
    argv: Sequence[str],
    *,
    prog: str = "agent-worktrees job",
    default_claim_ref: str = "",
    db_path: Path | None = None,
) -> int:
    """Delegate to ``job_cli.run_job_cli``."""
    from . import job_cli

    return job_cli.run_job_cli(
        argv, prog=prog, default_claim_ref=default_claim_ref, db_path=db_path
    )

