"""Offline ``events.jsonl`` rotation for inactive Copilot sessions.

Copilot CLI rotates a session's ``events.jsonl`` only from inside a running
process whose environment sets ``COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES``,
and only after it commits a batch of events. Sessions that grew large before
that variable was set stay oversized until they are resumed and used again.

This module finds idle, unowned sessions whose ``events.jsonl`` meets a size
threshold and asks the runtime itself to rotate them: it starts a headless
``copilot --acp --stdio`` with the rotation threshold set, loads the session,
and re-selects the session's current model. That records a small model event
without calling a model, and the runtime's own rotation then moves the history
to ``events.<n>.jsonl``. The log format stays owned by the runtime.

Sessions are skipped whenever a live owner might hold them: a locked
``inuse.<pid>.hold``, a live ``inuse.<pid>.lock`` owner, a detected open
writer, or a recent write.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_logger import _peer_launch
from agent_logger.sync.events_prune import session_is_idle

ROTATION_ENV = "COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES"
DEFAULT_THRESHOLD_BYTES = 100 * 1024 * 1024
DEFAULT_MIN_IDLE_SECONDS = 1800.0
DEFAULT_TIMEOUT_SECONDS = 300.0
ROTATION_WAIT_SECONDS = 30.0

_INUSE_RE = re.compile(r"^inuse\.(\d+)\.(lock|hold)$")
_ROTATED_RE = re.compile(r"^events\.\d+\.jsonl$")
_DEFERRAL_RE = re.compile(r'Session journal rotation did not complete \{"error":"(.*?)"\}')

AcpRunner = Callable[[str, str, int, float, Path], "str | None"]


@dataclass
class RotateResult:
    session_id: str
    events_path: str
    original_bytes: int
    status: str
    reason: str = ""
    final_bytes: int | None = None
    new_rotated_files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "events_path": self.events_path,
            "original_bytes": self.original_bytes,
            "final_bytes": self.final_bytes,
            "status": self.status,
            "reason": self.reason,
            "new_rotated_files": self.new_rotated_files,
        }


@dataclass
class RotateSummary:
    threshold_bytes: int
    dry_run: bool
    scanned: int = 0
    skipped_small: int = 0
    skipped_active: int = 0
    candidates: int = 0
    rotated: int = 0
    declined: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    failed: list[str] = field(default_factory=list)
    results: list[RotateResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "threshold_bytes": self.threshold_bytes,
            "dry_run": self.dry_run,
            "scanned": self.scanned,
            "skipped_small": self.skipped_small,
            "skipped_active": self.skipped_active,
            "candidates": self.candidates,
            "rotated": self.rotated,
            "declined": self.declined,
            "bytes_before": self.bytes_before,
            "bytes_after": self.bytes_after,
            "failed": self.failed,
            "results": [r.to_dict() for r in self.results],
        }


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            # Access denied still means the process exists.
            return bool(ctypes.get_last_error() == 5)
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return bool(code.value == 259)
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _hold_in_use(path: Path) -> bool:
    """Return ``True`` when another process holds ``path`` open or locked."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.restype = wintypes.HANDLE
        handle = kernel32.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)
        if handle == wintypes.HANDLE(-1).value:
            # 2/3: the file vanished, so nothing holds it.
            return bool(ctypes.get_last_error() not in (2, 3))
        kernel32.CloseHandle(handle)
        return False
    import fcntl

    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def session_in_use(session_dir: Path) -> str | None:
    """Return why ``session_dir`` may be owned by a live process, else ``None``."""
    try:
        names = sorted(os.listdir(session_dir))
    except OSError as exc:
        return f"unreadable: {exc}"
    for name in names:
        match = _INUSE_RE.match(name)
        if not match:
            continue
        pid, kind = int(match.group(1)), match.group(2)
        if kind == "hold" and _hold_in_use(session_dir / name):
            return f"hold-locked:{pid}"
        if kind == "lock" and _pid_alive(pid):
            return f"owner-alive:{pid}"
    return None


def rotated_files(session_dir: Path) -> set[str]:
    try:
        return {n for n in os.listdir(session_dir) if _ROTATED_RE.match(n)}
    except OSError:
        return set()


def session_cwd(session_dir: Path) -> str | None:
    """Read the session's recorded working directory from ``workspace.yaml``."""
    try:
        text = (session_dir / "workspace.yaml").read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("cwd:"):
            value = line[4:].strip().strip("'\"")
            return value or None
    return None


def resolve_copilot() -> str | None:
    return shutil.which("copilot")


def _acp_environment(threshold_bytes: int, copilot_home: Path) -> dict[str, str]:
    env = dict(os.environ)
    env[ROTATION_ENV] = str(threshold_bytes)
    # Load the session from the scanned store, not an ambient COPILOT_HOME.
    # Absolute, because ACP runs with the session workspace as its cwd.
    env["COPILOT_HOME"] = os.path.abspath(copilot_home)
    # Plugins would otherwise run their session hooks against the loaded session.
    env["COPILOT_PLUGIN_DIR_ONLY"] = "true"
    env["COPILOT_AUTO_UPDATE"] = "false"
    return env


class AcpError(RuntimeError):
    pass


_CREATE_SUSPENDED = 0x00000004
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9


class _ProcessTree:
    """Start a process whose descendants are terminated with it.

    Windows starts the process suspended inside a kill-on-close Job so no
    descendant escapes before assignment; POSIX starts a new process group.
    """

    def __init__(self) -> None:
        self._job: int | None = None
        # POSIX: whether the unreaped group leader still pins our group ID.
        self._custody = False

    def popen(self, args: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        if sys.platform == "win32":
            flags = int(kwargs.pop("creationflags", 0)) | _CREATE_SUSPENDED
            proc = subprocess.Popen(args, creationflags=flags, **kwargs)
            try:
                self._job = _win_job_for(proc)
            except OSError:
                proc.kill()
                proc.wait()
                raise
            return proc
        if signal.getsignal(getattr(signal, "SIGCHLD")) == signal.SIG_IGN:
            # The kernel would auto-reap the leader, freeing its PID (our group
            # ID) for reuse before kill() could retire the group safely.
            raise AcpError("SIGCHLD is ignored; cannot keep custody of the copilot group")
        proc = subprocess.Popen(args, start_new_session=True, **kwargs)
        self._custody = True
        return proc

    def wait_exit(self, proc: subprocess.Popen[bytes], timeout: float) -> None:
        """Wait up to ``timeout`` for ``proc`` to exit without reaping it on POSIX.

        Reaping the group leader before :meth:`kill` would free its PID, which
        is also the process-group ID, so ``killpg`` could reach a reused group.
        ``WNOWAIT`` keeps the leader a zombie until :meth:`kill` reaps it.
        """
        if sys.platform == "win32":
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=timeout)
            return
        exited = self._exit_observer(proc)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                if exited():
                    return
            except (ChildProcessError, RuntimeError):
                # Someone else reaped the leader: its PID may already be reused.
                self._custody = False
                return
            time.sleep(0.05)

    def _custody_confirmed(self, proc: subprocess.Popen[bytes]) -> bool:
        """Re-observe the unreaped leader before signaling its group ID."""
        if not self._custody:
            return False
        try:
            self._exit_observer(proc)()
        except (ChildProcessError, RuntimeError):
            self._custody = False
        return self._custody

    @staticmethod
    def _exit_observer(proc: subprocess.Popen[bytes]) -> Callable[[], bool]:
        """Return a non-reaping exit probe for ``proc``'s POSIX group leader."""
        waitid = getattr(os, "waitid", None)
        if waitid is not None:
            flags = getattr(os, "WEXITED") | getattr(os, "WNOHANG") | getattr(os, "WNOWAIT")

            def posix_exited() -> bool:
                return waitid(getattr(os, "P_PID"), proc.pid, flags) is not None

            return posix_exited
        if sys.platform == "darwin":
            # Some macOS Python builds omit os.waitid; probe the native call.
            from agent_procutil._darwin_caller_owned import observe_unreaped

            def darwin_exited() -> bool:
                return observe_unreaped(proc) is not None

            return darwin_exited
        return lambda: False

    def kill(self, proc: subprocess.Popen[bytes]) -> None:
        """Terminate ``proc`` and every remaining descendant."""
        if sys.platform == "win32":
            job, self._job = self._job, None
            if job is not None:
                _win_close_job(job)
            with contextlib.suppress(OSError):
                proc.kill()
        elif self._custody_confirmed(proc):
            # The leader is still unreaped here, so its PID still names our group.
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=10)


if sys.platform == "win32":
    from ctypes import wintypes

    class _IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )]

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _ntdll.NtResumeProcess.restype = ctypes.c_long
    _ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]

    def _win_close_job(job: int) -> None:
        _kernel32.CloseHandle(job)

    def _win_job_for(proc: subprocess.Popen[bytes]) -> int:
        """Assign suspended ``proc`` to a kill-on-close Job, then resume it."""
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            limits = _ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            handle = int(getattr(proc, "_handle"))
            if not _kernel32.SetInformationJobObject(
                job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(limits), ctypes.sizeof(limits),
            ) or not _kernel32.AssignProcessToJobObject(job, handle):
                raise ctypes.WinError(ctypes.get_last_error())
            if _ntdll.NtResumeProcess(handle) < 0:
                raise OSError("could not resume the copilot process")
        except BaseException:
            _kernel32.CloseHandle(job)
            raise
        return int(job)


class _AcpClient:
    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self._proc = proc
        self._next_id = 0
        self._responses: queue.Queue[dict[str, Any]] = queue.Queue()
        self._stderr: deque[str] = deque(maxlen=20)
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _send(self, message: dict[str, Any]) -> None:
        if self._proc.stdin is None:
            raise AcpError("copilot stdin is unavailable")
        self._proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        self._proc.stdin.flush()

    def _read_stdout(self) -> None:
        for raw in self._proc.stdout or ():
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            if "method" in message and "id" in message:
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "error": {"code": -32601, "message": "not supported"},
                    }
                )
            elif "id" in message:
                self._responses.put(message)
        self._responses.put({"closed": True})

    def _read_stderr(self) -> None:
        for raw in self._proc.stderr or ():
            self._stderr.append(raw.decode("utf-8", "replace").rstrip())

    def stderr_tail(self) -> str:
        return " | ".join(self._stderr)

    def request(self, method: str, params: dict[str, Any], deadline: float) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AcpError(f"{method}: timed out")
            try:
                message = self._responses.get(timeout=remaining)
            except queue.Empty:
                raise AcpError(f"{method}: timed out") from None
            if message.get("closed"):
                raise AcpError(f"{method}: copilot exited ({self.stderr_tail()})")
            if message.get("id") != request_id:
                continue
            if "error" in message:
                raise AcpError(f"{method}: {message['error']}")
            result = message.get("result")
            return result if isinstance(result, dict) else {}


def _current_model(load_result: dict[str, Any]) -> str | None:
    models = load_result.get("models")
    if isinstance(models, dict):
        current = models.get("currentModelId")
        if isinstance(current, str) and current:
            return current
    return None


def _deferral_reason(log_dir: Path) -> str | None:
    """Return the runtime's logged reason for declining a rotation, if any."""
    reason = None
    for log_file in sorted(log_dir.glob("*.log")):
        try:
            text = log_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in _DEFERRAL_RE.finditer(text):
            reason = match.group(1)
    return reason


def run_acp_rotation(
    session_id: str, cwd: str, threshold_bytes: int, timeout: float, copilot_home: Path
) -> str | None:
    """Load ``session_id`` in a headless ACP server and re-select its model.

    Returns the runtime's reason when it logged that it declined to rotate.
    """
    copilot = resolve_copilot()
    if copilot is None:
        raise AcpError("copilot executable not found on PATH")
    with tempfile.TemporaryDirectory(prefix="agent-logger-rotate-") as log_dir:
        _drive_acp(copilot, session_id, cwd, threshold_bytes, timeout, log_dir, copilot_home)
        return _deferral_reason(Path(log_dir))


def _drive_acp(
    copilot: str,
    session_id: str,
    cwd: str,
    threshold_bytes: int,
    timeout: float,
    log_dir: str,
    copilot_home: Path,
) -> None:
    deadline = time.monotonic() + timeout
    tree = _ProcessTree()
    proc = tree.popen(
        [
            copilot,
            "--acp",
            "--stdio",
            "--no-auto-update",
            "--disable-builtin-mcps",
            "--log-dir",
            log_dir,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        env=_acp_environment(threshold_bytes, copilot_home),
        **_peer_launch.no_window_kwargs(),
    )
    try:
        client = _AcpClient(proc)
        client.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientInfo": {"name": "agent-logger-rotate-events", "version": "1"},
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                    "_meta": {"github.com/copilot": {"interactive": False}},
                },
            },
            deadline,
        )
        loaded = client.request(
            "session/load",
            {"sessionId": session_id, "cwd": cwd, "mcpServers": []},
            deadline,
        )
        model = _current_model(loaded)
        if model is None:
            raise AcpError("session/load did not report a current model")
        client.request("session/set_model", {"sessionId": session_id, "modelId": model}, deadline)
    finally:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        try:
            tree.wait_exit(proc, max(5.0, min(30.0, deadline - time.monotonic())))
        finally:
            # Copilot runs in its own session/group, so an interrupt here never
            # reaches it; retire the group even when the wait is cancelled.
            tree.kill(proc)


def _wait_for_rotation(session_dir: Path, before: set[str], wait: float) -> set[str]:
    end = time.monotonic() + wait
    while True:
        added = rotated_files(session_dir) - before
        if added or time.monotonic() >= end:
            return added
        time.sleep(0.5)


def rotate_session(
    session_dir: Path,
    *,
    threshold_bytes: int = DEFAULT_THRESHOLD_BYTES,
    min_idle_seconds: float = DEFAULT_MIN_IDLE_SECONDS,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    dry_run: bool = False,
    runner: AcpRunner = run_acp_rotation,
    rotation_wait: float = ROTATION_WAIT_SECONDS,
) -> RotateResult:
    """Rotate one session's ``events.jsonl`` when it is large, idle and unowned."""
    events_path = session_dir / "events.jsonl"
    session_id = session_dir.name
    try:
        size = events_path.stat().st_size
    except OSError:
        return RotateResult(session_id, str(events_path), 0, "skipped", "no-events-log")
    result = RotateResult(session_id, str(events_path), size, "skipped")
    if size < threshold_bytes:
        result.reason = "below-threshold"
        return result
    owner = session_in_use(session_dir)
    if owner is not None:
        result.reason = owner
        return result
    if not session_is_idle(events_path, min_idle_seconds=min_idle_seconds):
        result.reason = "recently-written"
        return result
    if dry_run:
        result.status = "would-rotate"
        return result

    if session_dir.parent.name != "session-state":
        result.status = "failed"
        result.reason = "session is not inside a session-state directory"
        return result
    copilot_home = session_dir.parent.parent
    cwd = session_cwd(session_dir)
    if cwd is None or not Path(cwd).is_dir():
        cwd = str(Path.home())
    before = rotated_files(session_dir)
    try:
        deferral = runner(session_id, cwd, threshold_bytes, timeout, copilot_home)
    except (AcpError, OSError) as exc:
        result.status = "failed"
        result.reason = str(exc)
        return result
    added = _wait_for_rotation(session_dir, before, 0.0 if deferral else rotation_wait)
    try:
        result.final_bytes = events_path.stat().st_size
    except OSError:
        result.final_bytes = None
    result.new_rotated_files = sorted(added)
    if added:
        result.status = "rotated"
    elif deferral:
        result.status = "declined"
        result.reason = deferral
    else:
        result.status = "failed"
        result.reason = "runtime did not rotate the event log"
    return result


def rotate_inactive_sessions(
    session_state_dir: Path,
    *,
    threshold_bytes: int = DEFAULT_THRESHOLD_BYTES,
    min_idle_seconds: float = DEFAULT_MIN_IDLE_SECONDS,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    session_ids: list[str] | None = None,
    limit: int | None = None,
    dry_run: bool = True,
    runner: AcpRunner = run_acp_rotation,
    rotation_wait: float = ROTATION_WAIT_SECONDS,
    verbose: bool = False,
) -> RotateSummary:
    """Scan ``session_state_dir`` and rotate every eligible session log."""
    summary = RotateSummary(threshold_bytes=threshold_bytes, dry_run=dry_run)
    if session_ids:
        dirs = [session_state_dir / sid for sid in session_ids]
    else:
        try:
            dirs = sorted(p for p in session_state_dir.iterdir() if p.is_dir())
        except OSError as exc:
            summary.failed.append(f"unreadable session-state: {exc}")
            return summary
    attempted = 0
    for session_dir in dirs:
        if limit is not None and attempted >= limit:
            break
        summary.scanned += 1
        res = rotate_session(
            session_dir,
            threshold_bytes=threshold_bytes,
            min_idle_seconds=min_idle_seconds,
            timeout=timeout,
            dry_run=dry_run,
            runner=runner,
            rotation_wait=rotation_wait,
        )
        if res.reason in ("below-threshold", "no-events-log"):
            summary.skipped_small += 1
            continue
        summary.results.append(res)
        if res.status == "skipped":
            summary.skipped_active += 1
            continue
        summary.candidates += 1
        attempted += 1
        if res.status == "rotated":
            summary.rotated += 1
            summary.bytes_before += res.original_bytes
            summary.bytes_after += res.final_bytes or 0
        elif res.status == "declined":
            summary.declined += 1
        elif res.status == "failed":
            summary.failed.append(f"{res.session_id}: {res.reason}")
        if verbose:
            print(
                f"rotate-events: {res.session_id}: {res.status}"
                + (f" ({res.reason})" if res.reason else ""),
                file=sys.stderr,
            )
    return summary
