"""O(1) local concurrency, exact-head, and liveness guards for fast launch/resume.

Keeps worktree launch and exact-head ``--resume`` on a seconds-scale local
critical path without full process-table scans, host-wide mux inventory sweeps,
or synchronous status-monitor RPC waits.

Documented lock acquisition order (deadlock-free across all callers):
  1. Per-worktree launch fence (``<state_root>/.launch-fences/<worktree_id>.lock``)
  2. Per-session kernel file lease (``<state_root>/.session-locks/<sha256>.lock``)
  (The YAML record mutex ``<record>.lock`` is acquired strictly inside short
   in-process record reads/writes and never held across child subprocesses.)
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import time
from typing import Any, Literal

from agent_procutil import no_window_kwargs
from single_instance_lease import AlreadyRunningError, SingleInstance

from . import locks, session_liveness, sessions, tracking

MAX_SESSION_PROBES = 16
_NOTIFIER_LOG_MAX_BYTES = 256 * 1024
_TERMINAL_STATUSES = frozenset({"finalizing", "complete", "completed", "finalized", "archived"})
_RESUMABLE_STATUSES = frozenset({"complete", "completed", "finalized"})

REFUSAL_MESSAGES: dict[str, str] = {
    "worktree-status-terminal": (
        "Launch refused: worktree entered a terminal lifecycle state before execution."
    ),
    "opaque-execution-leg": (
        "Launch refused: worktree uses an unrecognized execution-leg or backend schema."
    ),
    "pending-handoff-active": (
        "Launch refused: a pending handoff is active on this worktree."
    ),
    "retained-head-mismatch": (
        "Launch refused: retained head session identity changed before execution."
    ),
    "retained-session-missing": (
        "Launch refused: retained session state directory is missing or unreadable."
    ),
    "live-session-holder": (
        "Launch refused: a live Copilot process already holds this session."
    ),
    "session-liveness-unknown": (
        "Launch refused: native session liveness could not be confirmed; failing closed."
    ),
    "session-probe-budget-exceeded": (
        "Launch refused: registered session count exceeds the bounded fast-launch probe budget."
    ),
    "mux-session-already-live": (
        "Launch refused: another live multiplexer session already occupies this worktree."
    ),
    "mux-probe-unavailable": (
        "Launch refused: multiplexer presence could not be confirmed; failing closed."
    ),
    "launch-fence-busy": (
        "Launch refused: another launch or resume currently holds this worktree or session lock."
    ),
    "admission-phase-timeout": (
        "Launch refused: startup admission timed out before confirmation."
    ),
    "coordinator-exited": (
        "Launch refused: session host exited before startup admission completed."
    ),
}


class FastLaunchRefusal(ValueError):
    """Structured pre-spawn refusal with an allowlisted, sanitized operator message."""

    def __init__(self, code: str) -> None:
        if code not in REFUSAL_MESSAGES:
            raise ValueError(f"Unknown fast-launch refusal code: {code!r}")
        self.code = code
        self.message = REFUSAL_MESSAGES[code]
        super().__init__(self.message)


def allowlisted_refusal_message(code: str) -> str:
    """Map an allowlisted refusal code to its fixed sanitized operator message."""
    return REFUSAL_MESSAGES.get(code, "Launch refused: startup admission was not confirmed.")


def _session_lock_name(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest() + ".lock"


@contextmanager
def session_lease(
    state_root: Path, session_id: str, *, timeout: float = 5.0,
) -> Iterator[None]:
    """Acquire the O(1) per-session kernel file lease closing Copilot TOCTOU races."""
    lock_dir = state_root / ".session-locks"
    lease = SingleInstance(
        lock_dir, service="worktree session launch", lock_name=_session_lock_name(session_id),
    )
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        try:
            lease.acquire()
            break
        except AlreadyRunningError as exc:
            if time.monotonic() >= deadline:
                raise FastLaunchRefusal("launch-fence-busy") from exc
            time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
    try:
        yield
    finally:
        lease.release()


@contextmanager
def worktree_launch_fence(
    record_path: Path, *, timeout: float = 5.0,
) -> Iterator[None]:
    """Acquire the O(1) per-worktree launch serialization lock (distinct from YAML record lock)."""
    lock_dir = record_path.parent / ".launch-fences"
    lease = SingleInstance(
        lock_dir, service="worktree launch fence", lock_name=record_path.stem + ".lock",
    )
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        try:
            lease.acquire()
            break
        except AlreadyRunningError as exc:
            if time.monotonic() >= deadline:
                raise FastLaunchRefusal("launch-fence-busy") from exc
            time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
    try:
        yield
    finally:
        lease.release()


@contextmanager
def launch_fences(
    record_path: Path, session_id: str | None = None, *, timeout: float = 5.0,
) -> Iterator[None]:
    """Acquire per-worktree launch fence then optional per-session lease in fixed order."""
    with ExitStack() as stack:
        stack.enter_context(worktree_launch_fence(record_path, timeout=timeout))
        if session_id:
            stack.enter_context(session_lease(record_path.parent, session_id, timeout=timeout))
        yield


def probe_session_liveness_o1(
    session_id: str, *, allow_absent: bool = False,
) -> Literal["live", "dead", "absent", "unknown"]:
    """O(1) single-session lock check without any process-table scan."""
    if not session_id or "/" in session_id or "\\" in session_id or session_id in {".", ".."}:
        return "unknown"
    if not allow_absent:
        return session_liveness.session_liveness(session_id)
    try:
        sdir = sessions._session_state_dir() / session_id
        if not sdir.exists():
            return "absent"
        if not sdir.is_dir() or sessions._is_detached_session(sdir):
            return "unknown"
        with os.scandir(sdir) as entries:
            lock_names = [
                entry.name for entry in entries
                if entry.name.startswith("inuse.") and entry.name.endswith(".lock")
            ]
    except OSError:
        return "unknown"

    unknown = False
    for name in lock_names:
        match = re.fullmatch(r"inuse\.([1-9][0-9]*)\.lock", name)
        if match is None:
            unknown = True
            continue
        pid = int(match.group(1))
        state = session_liveness.lock_pid_state(pid, lock_path=sdir / name)
        if state is True:
            return "live"
        if state is None:
            unknown = True
    return "unknown" if unknown else "dead"


def _psmux_pid_entry(pid_path: Path) -> tuple[int, str] | None:
    """Parse a PSMux .pid rendezvous file (``<pid>:<birth>``) without process sweeps."""
    try:
        raw = pid_path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    match = re.fullmatch(r"([1-9][0-9]*):([1-9][0-9]*)", raw)
    if match is None:
        return None
    return int(match.group(1)), match.group(2)


def verified_caller_own_pane(worktree_id: str, *, pane: str | None = None) -> str | None:
    """Return the caller's mux pane ID only if its hosting mux session matches ``worktree_id``."""
    resolved_pane = (
        pane if pane is not None else (os.environ.get("PSMUX_PANE") or os.environ.get("TMUX_PANE") or "")
    ).strip()
    if not resolved_pane:
        return None
    expected = sessions.mux_session_name(worktree_id)
    for key in ("PSMUX_SESSION", "PSMUX_TARGET_SESSION"):
        caller_session = os.environ.get(key, "").strip()
        if caller_session:
            return resolved_pane if caller_session == expected else None
    if platform.system() != "Windows":
        # Native POSIX tmux pane IDs are unique across all sessions on the server.
        return resolved_pane
    tmux_env = os.environ.get("TMUX", "").strip()
    parts = tmux_env.split(",") if tmux_env else []
    if len(parts) >= 2 and parts[1].isascii() and parts[1].isdigit() and not parts[1].startswith("0"):
        caller_pid = int(parts[1])
        try:
            from agent_remote_driver.mux_observation import _data_dir, _namespace

            root = _data_dir()
            namespace = _namespace()
            base = f"{namespace}__{expected}" if namespace else expected
            entry = _psmux_pid_entry(root / f"{base}.pid")
            if (
                entry is not None
                and entry[0] == caller_pid
                and locks.process_start_time(caller_pid) == entry[1]
            ):
                return resolved_pane
        except Exception:
            return None
    return None


def _psmux_pid_live(pid_path: Path) -> bool | None:
    """Single-PID liveness check for a PSMux .pid rendezvous file without process sweeps."""
    try:
        raw = pid_path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return False
    except (OSError, UnicodeDecodeError):
        return None
    match = re.fullmatch(r"([1-9][0-9]*):([1-9][0-9]*)", raw)
    if match is None:
        return None
    pid = int(match.group(1))
    recorded_birth = match.group(2)
    current_birth = locks.process_start_time(pid)
    if current_birth is None:
        return False if not locks.pid_alive(pid) else None
    return current_birth == recorded_birth


def probe_single_mux_session_o1(
    worktree_id: str, *, timeout: float = 1.0,
) -> tuple[Literal["present", "absent", "unknown"], str | None]:
    """O(1) single-session mux presence and active pane without host-wide inventory sweeps."""
    sess_name = sessions.mux_session_name(worktree_id)
    if platform.system() == "Windows":
        from agent_remote_driver.mux_observation import _data_dir, _namespace, observe_psmux

        try:
            root = _data_dir()
            namespace = _namespace()
            base = f"{namespace}__{sess_name}" if namespace else sess_name
            port_file = root / f"{base}.port"
            pid_file = root / f"{base}.pid"
            if not port_file.exists():
                pid_state = _psmux_pid_live(pid_file)
                if pid_state is False:
                    return "absent", None
                # Live or unreadable .pid without .port may be a server mid-startup.
                return "unknown", None
            obs = observe_psmux(
                sess_name, timeout=min(max(timeout, 0.1), 5.0),
                data_dir=root, namespace=namespace,
                _inventory=lambda: {},
            )
            if obs.status == "present":
                active = [pane.pane_id for pane in obs.panes if pane.active and not pane.dead]
                return "present", active[0] if len(active) == 1 else None
            if obs.status == "absent":
                # Confirm the target's .pid file does not point to a live or uncertain server
                # before accepting an absent result from an unreachable endpoint.
                return ("absent", None) if _psmux_pid_live(pid_file) is False else ("unknown", None)
            return "unknown", None
        except Exception:
            return "unknown", None

    # POSIX tmux: exact single-session query
    try:
        result = subprocess.run(
            ["tmux", "display-message", "-t", f"={sess_name}", "-p", "#{pane_id}"],
            capture_output=True, text=True, timeout=timeout, **no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown", None
    if result.returncode == 0:
        pane = result.stdout.strip()
        return "present", pane if pane.startswith("%") else None
    stderr = result.stderr.lower()
    if any(marker in stderr for marker in ("can't find session", "no server running", "error connecting")):
        return "absent", None
    return "unknown", None


def _status_refused(
    status: str, planned_status: str | None, *, kind: str | None = None,
) -> bool:
    if status not in _TERMINAL_STATUSES:
        return False
    if kind in tracking.MANAGED_KINDS:
        return True
    return not (planned_status == status and status in _RESUMABLE_STATUSES)


def check_fast_cold_admission(
    record: tracking.WorktreeRecord,
    *,
    planned_status: str | None = None,
    native_resume_session: str | None = None,
    target_session_id: str | None = None,
    own_pane: str | None = None,
    require_cold_stop: bool = True,
    mux_timeout: float = 1.0,
) -> None:
    """Fast O(1) pre-spawn cold/resume guard failing closed on conflict or uncertainty."""
    if _status_refused(record.status, planned_status, kind=getattr(record, "kind", None)):
        raise FastLaunchRefusal("worktree-status-terminal")
    if (
        getattr(record, "execution_leg_opaque", False)
        or getattr(record, "session_backend_opaque", False)
    ):
        raise FastLaunchRefusal("opaque-execution-leg")
    if record.pending_handoffs:
        raise FastLaunchRefusal("pending-handoff-active")

    all_ids: list[str] = []
    seen: set[str] = set()
    for entry in getattr(record, "sessions", None) or ():
        sid = getattr(entry, "session_id", None)
        if not isinstance(sid, str) or not sid or sid in seen:
            continue
        seen.add(sid)
        all_ids.append(sid)

    probed: set[str] = set()
    if native_resume_session is not None:
        if record.resolved_head_session != native_resume_session:
            raise FastLaunchRefusal("retained-head-mismatch")
        resume_state = probe_session_liveness_o1(native_resume_session, allow_absent=False)
        probed.add(native_resume_session)
        if resume_state == "live":
            raise FastLaunchRefusal("live-session-holder")
        if resume_state == "absent":
            raise FastLaunchRefusal("retained-session-missing")
        if resume_state != "dead":
            raise FastLaunchRefusal("session-liveness-unknown")

    # Check every registered session's lock directory so an older concluded entry
    # whose Copilot is still running is never omitted; bound actual lock-bearing
    # probes to MAX_SESSION_PROBES and fail closed if exceeded.
    lock_probes = 0
    state_root = sessions._session_state_dir()
    for sid in all_ids:
        if sid in probed:
            continue
        sdir = state_root / sid
        try:
            if not sdir.exists():
                probed.add(sid)
                continue
            if not sdir.is_dir() or sessions._is_detached_session(sdir):
                raise FastLaunchRefusal("session-liveness-unknown")
            with os.scandir(sdir) as entries:
                has_lock = any(
                    e.name.startswith("inuse.") and e.name.endswith(".lock")
                    for e in entries
                )
        except OSError as exc:
            raise FastLaunchRefusal("session-liveness-unknown") from exc
        if not has_lock:
            probed.add(sid)
            continue
        lock_probes += 1
        if lock_probes > MAX_SESSION_PROBES:
            raise FastLaunchRefusal("session-probe-budget-exceeded")
        state = probe_session_liveness_o1(sid, allow_absent=True)
        probed.add(sid)
        if state == "live":
            raise FastLaunchRefusal("live-session-holder")
        if state == "unknown":
            raise FastLaunchRefusal("session-liveness-unknown")

    if target_session_id and target_session_id not in probed:
        # Always probe an otherwise-unchecked target session (absent dir allowed for new UUID).
        target_state = probe_session_liveness_o1(target_session_id, allow_absent=True)
        if target_state == "live":
            raise FastLaunchRefusal("live-session-holder")
        if target_state == "unknown":
            raise FastLaunchRefusal("session-liveness-unknown")

    if platform.system() == "Windows" and getattr(record, "worktree_id", ""):
        from . import dead_pane_guards

        try:
            with dead_pane_guards.worktree_bridge_claim_guard(record.worktree_id, timeout=1.0):
                bridge_err = dead_pane_guards.check_worktree_bridge_claims(record.worktree_id)
        except (TimeoutError, OSError) as exc:
            raise FastLaunchRefusal("session-liveness-unknown") from exc
        if bridge_err == "active-bridge-owner":
            raise FastLaunchRefusal("live-session-holder")
        if bridge_err is not None:
            raise FastLaunchRefusal("session-liveness-unknown")

    if require_cold_stop:
        mux_status, active_pane = probe_single_mux_session_o1(
            record.worktree_id, timeout=mux_timeout,
        )
        if mux_status == "unknown":
            raise FastLaunchRefusal("mux-probe-unavailable")
        if mux_status == "present":
            caller_session = (
                os.environ.get("PSMUX_SESSION", "").strip()
                or os.environ.get("PSMUX_TARGET_SESSION", "").strip()
            )
            if (
                not own_pane
                or active_pane != own_pane
                or (caller_session and caller_session != sessions.mux_session_name(record.worktree_id))
            ):
                raise FastLaunchRefusal("mux-session-already-live")


def wait_for_native_ownership(
    session_id: str,
    *,
    coordinator_pid: int,
    state_file: Path | None = None,
    timeout: float = 5.0,
) -> tuple[bool, int | None]:
    """Wait until the spawned attempt proves live native session ownership.

    Never treats process creation or ``native_starting`` alone as ownership:
    requires either a live Copilot lock in ``session-state/<session_id>`` or a
    bound ``running`` headed state file with a live child PID.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if not locks.pid_alive(coordinator_pid):
            return False, None
        if state_file is not None and state_file.is_file():
            try:
                data = json.loads(state_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = None
            if isinstance(data, dict) and data.get("state") == "running":
                child_pid = data.get("child_pid")
                child_birth = data.get("child_process_start_time")
                if isinstance(child_pid, int) and not isinstance(child_pid, bool) and child_pid > 0:
                    expected_birth = child_birth if isinstance(child_birth, (str, int)) else None
                    if session_liveness.lock_pid_state(child_pid, expected_birth=expected_birth) is True:
                        return True, child_pid
        if probe_session_liveness_o1(session_id, allow_absent=True) == "live":
            return True, None
        if time.monotonic() >= deadline:
            return False, None
        time.sleep(0.025)


def windows_snapshot_exe_name(pid: int) -> str | None:
    """Look up a Windows PID's executable basename via Toolhelp32 without OpenProcess."""
    import ctypes
    from ctypes import wintypes

    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _ProcessEntry32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    try:
        kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
        kernel32.Process32NextW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
    except (AttributeError, OSError):
        return None
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return None
    try:
        entry = _ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
        if not kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            return None
        while True:
            if int(entry.th32ProcessID) == pid:
                return Path(entry.szExeFile).name.casefold()
            if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                return ""
    finally:
        kernel32.CloseHandle(snap)


def windows_handle_creation_filetime(
    kernel32: Any, handle: Any, pid: int,
) -> tuple[bool, int | None]:
    """Return ``(probe_supported, filetime_100ns)`` for an already-open Windows handle."""
    import ctypes
    from ctypes import wintypes

    get_times = getattr(kernel32, "GetProcessTimes", None)
    if get_times is not None:
        created, exited, kernel, user = (
            wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(),
        )
        try:
            get_times.argtypes = [
                wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
            ]
            get_times.restype = wintypes.BOOL
        except AttributeError:
            pass
        if not get_times(
            handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user),
        ):
            return True, None
        filetime = (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
        return (True, filetime if filetime > 0 else None)
    raw_start = locks.process_start_time(pid)
    if isinstance(raw_start, str) and raw_start.isdigit():
        return True, int(raw_start)
    return False, None


def fast_cold_refusal_message(
    record: tracking.WorktreeRecord,
    *,
    planned_status: str | None = None,
    native_resume_session: str | None = None,
    own_pane: str | None = None,
) -> str | None:
    """Return a sanitized refusal message if fast cold admission fails, else None."""
    try:
        check_fast_cold_admission(
            record,
            planned_status=planned_status,
            native_resume_session=native_resume_session,
            own_pane=own_pane,
            require_cold_stop=True,
        )
    except FastLaunchRefusal as exc:
        return exc.message
    return None


def record_async_notifier_failure(
    state_dir: Path, *, phase: str, worktree_id: str, error: str,
) -> None:
    """Append a bounded, observable record when an off-path DB/notifier update fails."""
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        log_path = state_dir / "launch-notifier-errors.jsonl"
        if log_path.exists() and log_path.stat().st_size > _NOTIFIER_LOG_MAX_BYTES:
            try:
                log_path.replace(state_dir / "launch-notifier-errors.prev.jsonl")
            except OSError:
                pass
        compact = " ".join(error.split())[:256]
        entry: dict[str, Any] = {
            "at": datetime.now(timezone.utc).isoformat(),
            "phase": phase,
            "worktree_id": worktree_id,
            "error": compact,
        }
        with log_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, separators=(",", ":")) + "\n")
    except OSError:
        pass
