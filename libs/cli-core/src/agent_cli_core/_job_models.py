"""Data models and path resolution for ``agent_cli_core.jobs``."""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

CE_PARENT_CLAIM_REF = "CE_PARENT_CLAIM_REF"
CE_JOB_ID = "CE_JOB_ID"

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_ACTIVE_IN_PROCESS_LOCK = threading.Lock()
_ACTIVE_IN_PROCESS_JOBS: set[str] = set()
_RETAINED_WIN_JOBS_LOCK = threading.Lock()
_RETAINED_WIN_JOBS: dict[str, _WindowsJobScope] = {}
_RETAINED_WIN_META: dict[
    str, tuple[_ActiveJobLock | None, Callable[[], None] | None]
] = {}


def _lock_fd_nonblocking(fd: int) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        return
    try:
        import fcntl
    except ModuleNotFoundError:
        msvcrt_mod = __import__("msvcrt")
        msvcrt_mod.locking(fd, msvcrt_mod.LK_NBLCK, 1)
        return
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_fd(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return
    try:
        import fcntl
    except ModuleNotFoundError:
        msvcrt_mod = __import__("msvcrt")
        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt_mod.locking(fd, msvcrt_mod.LK_UNLCK, 1)
        return
    with contextlib.suppress(OSError):
        fcntl.flock(fd, fcntl.LOCK_UN)


class _ActiveJobLock:
    """OS-backed exclusive file lock held across an active ``run_command`` attempt."""

    def __init__(self, job_id: str, path: Path, fd: int | None) -> None:
        self._job_id = job_id
        self._path = path
        self._fd = fd

    @classmethod
    def acquire(cls, job_id: str, path: Path) -> _ActiveJobLock:
        _ensure_private_dir(path.parent, created_only=False)
        if sys.platform != "win32" and os.name != "nt":
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
        else:
            fd = os.open(path, os.O_RDWR | os.O_CREAT)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, b"1")
            _lock_fd_nonblocking(fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        with _ACTIVE_IN_PROCESS_LOCK:
            _ACTIVE_IN_PROCESS_JOBS.add(job_id)
        return cls(job_id, path, fd)

    def transfer_to_retained(self) -> _ActiveJobLock:
        fd = self._fd
        self._fd = None
        with _ACTIVE_IN_PROCESS_LOCK:
            _ACTIVE_IN_PROCESS_JOBS.discard(self._job_id)
        return _ActiveJobLock(self._job_id, self._path, fd)

    def release(self, *, remove_file: bool = False) -> None:
        fd = self._fd
        self._fd = None
        with _ACTIVE_IN_PROCESS_LOCK:
            _ACTIVE_IN_PROCESS_JOBS.discard(self._job_id)
        if fd is not None:
            try:
                _unlock_fd(fd)
            finally:
                with contextlib.suppress(OSError):
                    os.close(fd)
        if remove_file:
            with contextlib.suppress(OSError):
                self._path.unlink(missing_ok=True)

    @staticmethod
    def probe_state(job_id: str, path: Path) -> str:
        """Return ``'held'``, ``'abandoned'``, or ``'missing'`` without stealing active locks."""
        with _ACTIVE_IN_PROCESS_LOCK:
            if job_id in _ACTIVE_IN_PROCESS_JOBS:
                return "held"
        try:
            fd = os.open(path, os.O_RDWR)
        except FileNotFoundError:
            return "missing"
        except OSError:
            return "held"
        try:
            try:
                _lock_fd_nonblocking(fd)
            except OSError:
                return "held"
            _unlock_fd(fd)
            return "abandoned"
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)


class _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", ctypes.c_uint32),
        ("TotalProcesses", ctypes.c_uint32),
        ("ActiveProcesses", ctypes.c_uint32),
        ("TotalTerminatedProcesses", ctypes.c_uint32),
    ]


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
        self._lock = threading.RLock()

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
        with self._lock:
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
                raise OSError(
                    "AssignProcessToJobObject failed; refusing to resume uncontained child"
                )

    def resume(self, proc: subprocess.Popen[bytes]) -> None:
        if sys.platform != "win32":
            return
        with self._lock:
            windll = getattr(ctypes, "windll", None)
            proc_h = int(getattr(proc, "_handle", 0) or 0)
            if not proc_h or windll is None:
                raise OSError("Missing Windows process handle for child resume")
            ntstatus = int(windll.ntdll.NtResumeProcess(ctypes.c_void_p(proc_h)))
            if ntstatus != 0:
                raise OSError(f"NtResumeProcess failed (ntstatus=0x{ntstatus & 0xFFFFFFFF:08x})")

    def terminate_and_close(self, timeout_seconds: float = 5.0) -> None:
        with self._lock:
            windll = getattr(ctypes, "windll", None)
            if not self._handle or sys.platform != "win32" or windll is None:
                return
            k32 = windll.kernel32
            h = ctypes.c_void_p(self._handle)
            if not k32.TerminateJobObject(h, 1):
                raise OSError("TerminateJobObject failed while settling Windows Job scope")
            deadline = time.monotonic() + max(0.05, timeout_seconds)
            while True:
                accounting = _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
                returned = ctypes.c_uint32()
                if not k32.QueryInformationJobObject(
                    h,
                    _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
                    ctypes.byref(accounting),
                    ctypes.sizeof(accounting),
                    ctypes.byref(returned),
                ):
                    raise OSError(
                        "QueryInformationJobObject failed while settling Windows Job scope"
                    )
                if int(returned.value) != ctypes.sizeof(accounting):
                    raise OSError(
                        "QueryInformationJobObject returned an unexpected accounting size"
                    )
                if int(accounting.ActiveProcesses) == 0:
                    if not k32.CloseHandle(h):
                        raise OSError(
                            "CloseHandle failed after confirming empty Windows Job scope"
                        )
                    self._handle = 0
                    return
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("Windows Job still has active processes after termination")
                time.sleep(min(0.02, rem))

    def active_processes(self) -> int | None:
        with self._lock:
            if not self._handle or sys.platform != "win32":
                return 0
            windll = getattr(ctypes, "windll", None)
            if windll is None:
                return None
            accounting = _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
            returned = ctypes.c_uint32()
            ok = windll.kernel32.QueryInformationJobObject(
                ctypes.c_void_p(self._handle),
                _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
                ctypes.byref(accounting),
                ctypes.sizeof(accounting),
                ctypes.byref(returned),
            )
            if not ok or int(returned.value) != ctypes.sizeof(accounting):
                return None
            return int(accounting.ActiveProcesses)

    def close_if_empty(self) -> bool:
        with self._lock:
            if not self._handle or sys.platform != "win32":
                return True
            windll = getattr(ctypes, "windll", None)
            if self.active_processes() != 0 or windll is None:
                return False
            if not windll.kernel32.CloseHandle(ctypes.c_void_p(self._handle)):
                return False
            self._handle = 0
            return True

    def close(self) -> None:
        with self._lock:
            windll = getattr(ctypes, "windll", None)
            if not self._handle or sys.platform != "win32" or windll is None:
                return
            h = ctypes.c_void_p(self._handle)
            self._handle = 0
            windll.kernel32.CloseHandle(h)


def _retain_windows_job(
    job_id: str,
    win_job: _WindowsJobScope,
    *,
    retained_lock: _ActiveJobLock | None = None,
    on_settled: Callable[[], None] | None = None,
) -> None:
    if not win_job._handle:
        if retained_lock is not None:
            retained_lock.release(remove_file=True)
        return
    prev: _WindowsJobScope | None = None
    prev_lock: _ActiveJobLock | None = None
    with _RETAINED_WIN_JOBS_LOCK:
        prev = _RETAINED_WIN_JOBS.get(job_id)
        prev_meta = _RETAINED_WIN_META.pop(job_id, (None, None))
        prev_lock = prev_meta[0]
        _RETAINED_WIN_JOBS[job_id] = win_job
        _RETAINED_WIN_META[job_id] = (retained_lock, on_settled)
    if prev is not None and prev is not win_job:
        prev.close_if_empty()
    if prev_lock is not None and prev_lock is not retained_lock:
        prev_lock.release(remove_file=False)
    windll = getattr(ctypes, "windll", None)
    if sys.platform == "win32" and isinstance(windll, ctypes.LibraryLoader):
        def _bg_settle() -> None:
            while True:
                time.sleep(0.05)
                state = _probe_retained_windows_job(job_id, retry_terminate=True)
                if state is not True:
                    return

        threading.Thread(target=_bg_settle, daemon=True).start()


def _probe_retained_windows_job(job_id: str, *, retry_terminate: bool = False) -> bool | None:
    with _RETAINED_WIN_JOBS_LOCK:
        win_job = _RETAINED_WIN_JOBS.get(job_id)
    if win_job is None:
        return None
    with win_job._lock:
        if retry_terminate and win_job._handle:
            with contextlib.suppress(OSError, TimeoutError):
                win_job.terminate_and_close(timeout_seconds=0.05)
        if win_job._handle == 0 or win_job.close_if_empty():
            popped_meta: tuple[_ActiveJobLock | None, Callable[[], None] | None] = (None, None)
            popped = False
            with _RETAINED_WIN_JOBS_LOCK:
                if _RETAINED_WIN_JOBS.get(job_id) is win_job:
                    _RETAINED_WIN_JOBS.pop(job_id, None)
                    popped_meta = _RETAINED_WIN_META.pop(job_id, (None, None))
                    popped = True
            if popped:
                ret_lock, settled_cb = popped_meta
                if settled_cb is not None:
                    with contextlib.suppress(Exception):
                        settled_cb()
                if ret_lock is not None:
                    ret_lock.release(remove_file=True)
            return False
        return True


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


def _enable_wal_with_retry(conn: sqlite3.Connection, timeout_s: float = 5.0) -> None:
    """Activate WAL mode, retrying transient ``SQLITE_BUSY`` / ``SQLITE_PROTOCOL``."""
    deadline = time.monotonic() + timeout_s
    delay = 0.01
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            err_code = getattr(exc, "sqlite_errorcode", None)
            msg = str(exc).lower()
            is_busy = (
                err_code in {5, 6, 15}
                or "locked" in msg
                or "busy" in msg
                or "protocol" in msg
            )
            rem = deadline - time.monotonic()
            if not is_busy or rem <= 0:
                raise
            time.sleep(min(delay, rem))
            delay = min(0.10, delay * 1.6)


@contextlib.contextmanager
def _schema_init_lock(db_path: Path, timeout_s: float = 10.0) -> Iterator[None]:
    _ensure_private_dir(db_path.parent, created_only=True)
    lock_file = Path(f"{db_path}.init.lock")
    if sys.platform != "win32" and os.name != "nt":
        fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o600)
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)
    else:
        fd = os.open(lock_file, os.O_RDWR | os.O_CREAT)
    deadline = time.monotonic() + timeout_s
    delay = 0.005
    try:
        while True:
            try:
                _lock_fd_nonblocking(fd)
                break
            except OSError:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                time.sleep(min(delay, rem))
                delay = min(0.05, delay * 1.5)
        yield
    finally:
        try:
            _unlock_fd(fd)
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)


def _init_schema_db(db_path: Path) -> None:
    with _schema_init_lock(db_path):
        if sys.platform != "win32" and os.name != "nt" and not db_path.is_dir():
            fd = os.open(db_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                with contextlib.suppress(OSError):
                    os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=10000")
            _enable_wal_with_retry(conn, timeout_s=10.0)
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("BEGIN IMMEDIATE")
            try:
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
                        settling INTEGER NOT NULL DEFAULT 0,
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
                cols = {
                    str(r["name"]) for r in conn.execute("PRAGMA table_info(jobs)").fetchall()
                }
                if "idempotency_key" not in cols:
                    conn.execute("ALTER TABLE jobs ADD COLUMN idempotency_key TEXT")
                if "owner_pid" not in cols:
                    conn.execute("ALTER TABLE jobs ADD COLUMN owner_pid INTEGER")
                if "settling" not in cols:
                    conn.execute(
                        "ALTER TABLE jobs ADD COLUMN settling INTEGER NOT NULL DEFAULT 0"
                    )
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
                conn.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
            if sys.platform != "win32" and os.name != "nt":
                for suffix in ("-wal", "-shm"):
                    sidecar = Path(f"{db_path}{suffix}")
                    if sidecar.is_file():
                        with contextlib.suppress(OSError):
                            os.chmod(sidecar, 0o600)
        finally:
            conn.close()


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
    settling: bool = False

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


@contextlib.contextmanager
def _connect_job_db(db_path: Path) -> Iterator[sqlite3.Connection]:
    _ensure_private_dir(db_path.parent, created_only=True)
    if sys.platform != "win32" and os.name != "nt" and not db_path.is_dir():
        fd = os.open(db_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        _enable_wal_with_retry(conn, timeout_s=5.0)
        conn.execute("PRAGMA synchronous=NORMAL")
        if sys.platform != "win32" and os.name != "nt":
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{db_path}{suffix}")
                if sidecar.is_file():
                    with contextlib.suppress(OSError):
                        os.chmod(sidecar, 0o600)
        with conn:
            yield conn
    finally:
        conn.close()


def _row_to_artifact(row: sqlite3.Row) -> JobArtifact:
    try:
        parsed_meta = json.loads(str(row["metadata_json"]))
    except ValueError:
        parsed_meta = {}
    return JobArtifact(
        artifact_id=int(row["artifact_id"]),
        job_id=str(row["job_id"]),
        parent_claim_ref=str(row["parent_claim_ref"]),
        kind=str(row["kind"]),
        ref=str(row["ref"]),
        metadata=parsed_meta if isinstance(parsed_meta, dict) else {},
        created_at=str(row["created_at"]),
    )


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
        settling=bool(
            int(row["settling"])
            if "settling" in row.keys() and row["settling"] is not None
            else 0
        ),
    )


def _tail_log_text(path_str: str, max_bytes: int) -> str:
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


_POSIX_GATE_TRAMPOLINE = (
    "import json, os, sys\n"
    "gf, ef = int(sys.argv[1]), int(sys.argv[2])\n"
    "os.set_inheritable(ef, False)\n"
    "chunks = []\n"
    "while True:\n"
    "    part = os.read(gf, 65536)\n"
    "    if not part:\n"
    "        break\n"
    "    chunks.append(part)\n"
    "os.close(gf)\n"
    "raw = b''.join(chunks)\n"
    "if not raw.startswith(b'1'):\n"
    "    raise SystemExit(125)\n"
    "target_env = json.loads(raw[1:].decode('ascii'))\n"
    "try:\n"
    "    os.execvpe(sys.argv[3], sys.argv[3:], target_env)\n"
    "except OSError as exc:\n"
    "    os.write(ef, f'{exc.errno or 2}:{exc.strerror or str(exc)}'.encode('utf-8'))\n"
    "    raise SystemExit(127)\n"
)


def _write_receipt_atomic(
    logs_dir: Path, path: Path, status: str, rc: int | None, ended_at: str
) -> None:
    tmp = path.with_suffix(".json.tmp")
    with contextlib.suppress(OSError):
        _ensure_private_dir(logs_dir, created_only=False)
        payload = json.dumps(
            {"status": status, "returncode": rc, "ended_at": ended_at},
            ensure_ascii=False,
        ).encode("utf-8")
        with _open_private_wb(tmp) as fh:
            fh.write(payload)
        os.replace(tmp, path)


def _parse_receipt_file(receipt_path: Path) -> tuple[str, int | None, str] | None:
    try:
        raw = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("status"), str):
        return None
    rec_status = str(raw["status"])
    raw_rc = raw.get("returncode")
    rec_rc = int(raw_rc) if isinstance(raw_rc, int) and not isinstance(raw_rc, bool) else None
    rec_ended = str(raw.get("ended_at") or _utc_now_iso())
    return rec_status, rec_rc, rec_ended


def _insert_artifact_row(
    conn: sqlite3.Connection,
    job_id: str,
    kind: str,
    ref: str,
    parent_claim_ref: str,
    metadata: Mapping[str, object] | None,
) -> bool:
    clean_job = job_id.strip()
    clean_kind = kind.strip()
    clean_ref = ref.strip()
    if not clean_job or not clean_kind or not clean_ref:
        return False
    meta_json = json.dumps(dict(metadata or {}), sort_keys=True, ensure_ascii=False)
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO job_artifacts (
            job_id, parent_claim_ref, kind, ref, metadata_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (clean_job, parent_claim_ref.strip(), clean_kind, clean_ref, meta_json, _utc_now_iso()),
    )
    if cur.rowcount > 0:
        return True
    existing = conn.execute(
        "SELECT 1 FROM job_artifacts WHERE job_id = ? AND kind = ? AND ref = ?",
        (clean_job, clean_kind, clean_ref),
    ).fetchone()
    return existing is not None


def _query_artifact_rows(
    conn: sqlite3.Connection,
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
    rows = conn.execute(
        f"SELECT * FROM job_artifacts {where} ORDER BY artifact_id ASC", params
    ).fetchall()
    return [_row_to_artifact(r) for r in rows]

