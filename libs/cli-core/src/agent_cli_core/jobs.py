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
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path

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
    _ActiveJobLock as _ActiveJobLock,
)
from ._job_models import (
    _connect_job_db,
    _ensure_private_dir,
    _init_schema_db,
    _open_private_wb,
    _row_to_artifact,
    _row_to_job,
    _tail_log_text,
    _utc_now_iso,
)
from ._job_models import (
    _WindowsJobScope as _WindowsJobScope,
)
from ._job_models import (
    default_jobs_db_path as default_jobs_db_path,
)

_CREATE_NO_WINDOW = 0x08000000
_CREATE_SUSPENDED = 0x00000004
_STILL_ACTIVE = 259
_POSIX_GATE_TRAMPOLINE = (
    "import os, sys\n"
    "gf, ef = int(sys.argv[1]), int(sys.argv[2])\n"
    "os.set_inheritable(ef, False)\n"
    "tok = os.read(gf, 1)\n"
    "os.close(gf)\n"
    "if tok != b'1':\n"
    "    raise SystemExit(125)\n"
    "try:\n"
    "    os.execvp(sys.argv[3], sys.argv[3:])\n"
    "except OSError as exc:\n"
    "    os.write(ef, f'{exc.errno or 2}:{exc.strerror or str(exc)}'.encode('utf-8'))\n"
    "    raise SystemExit(127)\n"
)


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


def _require_posix_sigchld_default() -> None:
    if sys.platform == "win32":
        return
    sigchld = getattr(signal, "SIGCHLD", None)
    if sigchld is not None and signal.getsignal(sigchld) != signal.SIG_DFL:
        raise OSError("POSIX job custody requires the default SIGCHLD disposition")


def _reap_owned_posix_child(
    proc: subprocess.Popen[bytes], ownership_lost: list[bool]
) -> int | None:
    if proc.returncode is not None:
        return proc.returncode
    waitpid_fn = getattr(os, "waitpid", None)
    if callable(waitpid_fn):
        try:
            wpid, wstatus = waitpid_fn(proc.pid, 0)
        except ChildProcessError:
            ownership_lost[0] = True
            return None
        if wpid != proc.pid:
            ownership_lost[0] = True
            return None
        to_rc = getattr(os, "waitstatus_to_exitcode", None)
        rc = int(to_rc(wstatus)) if callable(to_rc) else int(wstatus >> 8)
        proc.returncode = rc
        return rc
    return proc.wait(timeout=5)


def _wait_and_settle_posix_scope(
    proc: subprocess.Popen[bytes],
    sentinel_r: int | None,
    *,
    timeout: float | None,
    command: Sequence[str],
    ownership_lost: list[bool],
    on_settling: Callable[[], None] | None = None,
) -> int | None:
    """Wait for root exit without reaping, retire remaining group members, then reap root."""
    deadline = (time.monotonic() + timeout) if timeout is not None else None
    waitid_fn = getattr(os, "waitid", None)
    p_pid = getattr(os, "P_PID", None)
    wexited = getattr(os, "WEXITED", None)
    wnowait = getattr(os, "WNOWAIT", None)
    wnohang = int(getattr(os, "WNOHANG", 1))
    has_waitid = (
        callable(waitid_fn)
        and p_pid is not None
        and wexited is not None
        and wnowait is not None
    )
    ps_alive_until: dict[int, float] = {}
    sleep_s = 0.005

    while proc.returncode is None:
        if has_waitid:
            try:
                assert callable(waitid_fn) and p_pid is not None
                assert wexited is not None and wnowait is not None
                info = waitid_fn(p_pid, proc.pid, int(wexited) | int(wnowait) | wnohang)
                if info is not None:
                    break
            except ChildProcessError:
                ownership_lost[0] = True
                break
            except OSError:
                has_waitid = False
                continue
        else:
            try:
                os.kill(proc.pid, 0)
            except PermissionError:
                pass
            except OSError:
                ownership_lost[0] = True
                break
            if not _probe_wait_pid(proc.pid, ps_alive_until):
                break

        now = time.monotonic()
        if deadline is not None and now >= deadline:
            if not has_waitid:
                ps_alive_until.pop(proc.pid, None)
                try:
                    os.kill(proc.pid, 0)
                except PermissionError:
                    pass
                except OSError:
                    ownership_lost[0] = True
                    break
                if not pid_is_alive(proc.pid):
                    break
            raise subprocess.TimeoutExpired(list(command), timeout or 0.0)
        wait_step = (
            min(sleep_s, max(0.0, deadline - now)) if deadline is not None else sleep_s
        )
        time.sleep(wait_step)
        sleep_s = min(0.05, sleep_s * 1.5)

    if on_settling is not None:
        with contextlib.suppress(OSError, sqlite3.Error):
            on_settling()

    if sys.platform != "win32" and proc.returncode is None and not ownership_lost[0]:
        if not _posix_child_still_owned(proc.pid):
            ownership_lost[0] = True

    if ownership_lost[0]:
        _drain_sentinel_pipe(sentinel_r, max_wait=2.0)
        return None

    # While `proc.returncode is None` and ownership is retained, the exited leader remains an
    # unreaped zombie in our process table, pinning numeric PGID `proc.pid` against reuse.
    if sys.platform != "win32" and proc.returncode is None:
        kill_sig = int(getattr(signal, "SIGKILL", signal.SIGTERM))
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, kill_sig)
    _drain_sentinel_pipe(sentinel_r, max_wait=2.0)
    return _reap_owned_posix_child(proc, ownership_lost)


def _posix_child_still_owned(pid: int) -> bool:
    """Confirm ``pid`` is still an unwaited child of this process before ``os.killpg``."""
    if sys.platform == "win32" or pid <= 0:
        return False
    waitid_fn = getattr(os, "waitid", None)
    p_pid = getattr(os, "P_PID", None)
    wexited = getattr(os, "WEXITED", None)
    wnowait = getattr(os, "WNOWAIT", None)
    wnohang = int(getattr(os, "WNOHANG", 1))
    if (
        callable(waitid_fn)
        and p_pid is not None
        and wexited is not None
        and wnowait is not None
    ):
        try:
            waitid_fn(p_pid, pid, int(wexited) | int(wnowait) | wnohang)
            return True
        except ChildProcessError:
            return False
        except OSError:
            pass
    my_pid = os.getpid()
    if _HAS_PROCFS:
        try:
            stat_txt = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        rpar = stat_txt.rfind(")")
        if rpar == -1:
            return False
        fields = stat_txt[rpar + 1 :].strip().split()
        try:
            return len(fields) >= 2 and int(fields[1]) == my_pid
        except ValueError:
            return False
    try:
        ps_proc = subprocess.run(
            ["ps", "-o", "ppid=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if ps_proc.returncode != 0:
        return False
    try:
        return int((ps_proc.stdout or "").strip()) == my_pid
    except ValueError:
        return False


def _terminate_process_scope(
    proc: subprocess.Popen[bytes] | None,
    win_job: _WindowsJobScope,
    sentinel_r: int | None = None,
    *,
    ownership_lost: bool = False,
) -> None:
    if sys.platform == "win32":
        win_job.terminate_and_close()
        if proc is not None:
            with contextlib.suppress(OSError):
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5)
        return
    if (
        ownership_lost
        or proc is None
        or proc.returncode is not None
        or not _posix_child_still_owned(proc.pid)
    ):
        _drain_sentinel_pipe(sentinel_r, max_wait=2.0)
        return
    kill_sig = int(getattr(signal, "SIGKILL", signal.SIGTERM))
    try:
        os.killpg(proc.pid, kill_sig)
    except (ProcessLookupError, PermissionError, OSError):
        if _posix_child_still_owned(proc.pid):
            with contextlib.suppress(OSError):
                proc.kill()
    _drain_sentinel_pipe(sentinel_r, max_wait=2.0)
    _reap_owned_posix_child(proc, [False])


class JobLedger:
    """Concurrent-safe SQLite-WAL ledger for outer-loop scripted jobs and artifacts."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = (db_path or default_jobs_db_path()).resolve()
        self.logs_dir = self.db_path.parent / "job-logs"
        self._init_schema()

    def _connect(self) -> contextlib.AbstractContextManager[sqlite3.Connection]:
        return _connect_job_db(self.db_path)

    def _init_schema(self) -> None:
        _init_schema_db(self.db_path)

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
            if cur.rowcount > 0:
                return True
            existing = conn.execute(
                "SELECT 1 FROM job_artifacts WHERE job_id = ? AND kind = ? AND ref = ?",
                (clean_job, clean_kind, clean_ref),
            ).fetchone()
            return existing is not None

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
        return [_row_to_artifact(r) for r in rows]

    def get_job(self, job_id: str) -> JobRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return _row_to_job(row) if row is not None else None

    def list_jobs(self, *, limit: int = 50) -> list[JobRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY started_at DESC LIMIT ?", (max(1, limit),)
            ).fetchall()
        return [_row_to_job(r) for r in rows]

    _row_to_job = staticmethod(_row_to_job)

    def _update_pid(self, job_id: str, pid: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE jobs SET pid = ? WHERE job_id = ?", (pid, job_id))

    def _mark_settling(self, job_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET settling = 1 WHERE job_id = ? AND status = 'running'",
                (job_id,),
            )

    def _active_lock_path(self, job_id: str) -> Path:
        return self.logs_dir / f"{job_id}.active.lock"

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
        current = existing_job
        lock_path = self._active_lock_path(current.job_id)
        while current.status == "running" and current.ended_at is None:
            recovered = self._recover_from_receipt(current)
            if recovered is not None:
                current = recovered
                break
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                current = JobRecord(
                    job_id=current.job_id,
                    name=current.name,
                    command=current.command,
                    cwd=current.cwd,
                    parent_claim_ref=current.parent_claim_ref,
                    status="timed_out",
                    pid=current.pid,
                    returncode=124,
                    stdout_path=current.stdout_path,
                    stderr_path=current.stderr_path,
                    started_at=current.started_at,
                    ended_at=None,
                    idempotency_key=current.idempotency_key,
                    owner_pid=current.owner_pid,
                    settling=current.settling,
                )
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
            lock_state = _ActiveJobLock.probe_state(current.job_id, lock_path)
            if lock_state == "held":
                dead_owner_since = None
                dead_owner_polls = 0
                poll_sleep = min(0.20, poll_sleep * 1.6)
                continue
            refreshed_after = self.get_job(current.job_id)
            if refreshed_after is not None:
                current = refreshed_after
            if current.status != "running" or current.ended_at is not None:
                break
            recovered_late = self._recover_from_receipt(current)
            if recovered_late is not None:
                current = recovered_late
                break
            child_alive = current.pid is not None and _probe_wait_pid(
                current.pid, ps_alive_until
            )
            if child_alive:
                dead_owner_since = None
                dead_owner_polls = 0
                poll_sleep = min(0.20, poll_sleep * 1.6)
                continue
            if lock_state == "missing":
                owner_alive = (
                    _probe_wait_pid(current.owner_pid, ps_alive_until)
                    if current.owner_pid is not None
                    else False
                )
                if owner_alive:
                    dead_owner_since = None
                    dead_owner_polls = 0
                    poll_sleep = min(0.20, poll_sleep * 1.6)
                    continue
                poll_sleep = 0.05
                now = time.monotonic()
                if dead_owner_since is None:
                    dead_owner_since = now
                dead_owner_polls += 1
                if dead_owner_polls < 2 or (now - dead_owner_since) < 0.12:
                    continue
            with contextlib.suppress(OSError, sqlite3.Error):
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE jobs SET status = 'failed', ended_at = ? "
                        "WHERE job_id = ? AND status = 'running'",
                        (_utc_now_iso(), current.job_id),
                    )
            with contextlib.suppress(OSError):
                lock_path.unlink(missing_ok=True)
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
        active_outer_job = base_env.get(CE_JOB_ID, "").strip()
        if active_outer_job:
            raise ValueError(
                f"Nested job run inside active CE_JOB_ID={active_outer_job!r} is unsupported; "
                "use record-artifact from child commands instead"
            )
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

        active_lock = _ActiveJobLock.acquire(job_id, self._active_lock_path(job_id))
        claimed_new = False
        terminal_persisted = False
        existing_job: JobRecord | None = None
        try:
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
                active_lock.release(remove_file=True)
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
            gate_w: int | None = None
            err_r: int | None = None
            posix_released = False
            ownership_lost: list[bool] = [False]
            win_job = _WindowsJobScope(0)
            try:
                _require_posix_sigchld_default()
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
                            self._mark_settling(job_id)
                            win_job.terminate_and_close()
                            status = "succeeded" if rc == 0 else "failed"
                        except subprocess.TimeoutExpired:
                            _terminate_process_scope(proc, win_job)
                            rc = 124
                            status = "timed_out"
                    else:
                        sentinel_r, sentinel_w = os.pipe()
                        gate_r, gate_w = os.pipe()
                        err_r, err_w = os.pipe()
                        os.set_inheritable(sentinel_w, True)
                        os.set_inheritable(gate_r, True)
                        os.set_inheritable(err_w, True)
                        try:
                            proc = subprocess.Popen(
                                [
                                    sys.executable,
                                    "-c",
                                    _POSIX_GATE_TRAMPOLINE,
                                    str(gate_r),
                                    str(err_w),
                                    *command,
                                ],
                                cwd=work_dir,
                                env=child_env,
                                stdin=subprocess.DEVNULL,
                                stdout=out_fh,
                                stderr=err_fh,
                                start_new_session=True,
                                pass_fds=(sentinel_w, gate_r, err_w),
                            )
                        finally:
                            for child_fd in (sentinel_w, gate_r, err_w):
                                with contextlib.suppress(OSError):
                                    os.close(child_fd)
                            sentinel_w = None
                        self._update_pid(job_id, proc.pid)
                        os.write(gate_w, b"1")
                        os.close(gate_w)
                        gate_w = None
                        posix_released = True
                        exec_err = os.read(err_r, 4096)
                        os.close(err_r)
                        err_r = None
                        if exec_err:
                            _reap_owned_posix_child(proc, ownership_lost)
                            code_str, _, msg = exec_err.decode("utf-8", errors="replace").partition(":")
                            err_no = int(code_str) if code_str.isdigit() else 2
                            raise OSError(err_no, msg or "execvp failed", command[0])
                        try:
                            rc = _wait_and_settle_posix_scope(
                                proc,
                                sentinel_r,
                                timeout=timeout,
                                command=command,
                                ownership_lost=ownership_lost,
                                on_settling=lambda: self._mark_settling(job_id),
                            )
                            status = (
                                "succeeded"
                                if (not ownership_lost[0] and rc == 0)
                                else "failed"
                            )
                        except subprocess.TimeoutExpired:
                            _terminate_process_scope(
                                proc,
                                win_job,
                                sentinel_r=sentinel_r,
                                ownership_lost=ownership_lost[0],
                            )
                            rc = 124
                            status = "timed_out"
            except BaseException:
                if gate_w is not None:
                    with contextlib.suppress(OSError):
                        os.close(gate_w)
                    gate_w = None
                cleanup_failed = False
                try:
                    _terminate_process_scope(
                        proc, win_job, sentinel_r=sentinel_r, ownership_lost=ownership_lost[0]
                    )
                except BaseException:
                    cleanup_failed = True
                    raise
                finally:
                    win_job.close()
                    if sys.platform != "win32" and proc is not None and not posix_released:
                        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                            proc.wait(timeout=2)
                    child_still_running = (
                        cleanup_failed
                        and proc is not None
                        and proc.poll() is None
                        and (ownership_lost[0] or pid_is_alive(proc.pid))
                    )
                    if not child_still_running:
                        err_ended = _utc_now_iso()
                        self._write_outcome_receipt(job_id, "failed", rc, err_ended)
                        terminal_persisted = self._outcome_receipt_path(job_id).is_file()
                        with contextlib.suppress(Exception):
                            self._finalize_job_row(job_id, "failed", rc, err_ended)
                            terminal_persisted = True
                raise
            finally:
                for leftover_fd in (gate_w, err_r, sentinel_w, sentinel_r):
                    if leftover_fd is not None:
                        with contextlib.suppress(OSError):
                            os.close(leftover_fd)
                win_job.close()

            ended_ts = _utc_now_iso()
            self._write_outcome_receipt(job_id, status, rc, ended_ts)
            terminal_persisted = self._outcome_receipt_path(job_id).is_file()
            self._finalize_job_row(job_id, status, rc, ended_ts)
            terminal_persisted = True
            final_job = self.get_job(job_id)
            assert final_job is not None
            return final_job, self.list_artifacts(job_id=job_id)
        finally:
            active_lock.release(remove_file=(not claimed_new or terminal_persisted))

    def collect(self, job_id: str, *, max_bytes: int = 32768) -> dict[str, object]:
        job = self.get_job(job_id)
        if job is None:
            raise KeyError(f"Unknown job_id: {job_id}")
        return {
            "ok": job.status == "succeeded",
            "job": job.to_dict(),
            "stdout": _tail_log_text(job.stdout_path, max_bytes),
            "stderr": _tail_log_text(job.stderr_path, max_bytes),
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

