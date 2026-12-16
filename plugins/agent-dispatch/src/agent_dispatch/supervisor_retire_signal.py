"""In-band filesystem retirement signal for ``agent-dispatch`` supervisors.

When a supervisor daemon runs in Windows Session 0 (for example, launched by a
``LogonType=S4U`` Scheduled Task or WMI durable broker), a non-elevated
Session-1 updater cannot open the process with ``PROCESS_TERMINATE`` without
triggering UAC. Writing a per-PID retirement request inside the owner-writable
``<install_dir>/run/`` directory lets the running supervisor exit cleanly at
its next wake tick (<=1 s) without cross-session process termination.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Callable, Iterable
from pathlib import Path

RETIRE_SCHEMA = "agent-dispatch.supervisor-retire"
RETIRE_VERSION = 1
_PREFIX = "supervisor-retire-"
_SUFFIX = ".json"
_MAX_AGE_S = 3600.0
_MAX_BYTES = 4096


def retire_signal_path(run_dir: Path, pid: int) -> Path:
    """Return the per-PID retirement request file path under ``run_dir``."""
    return run_dir / f"{_PREFIX}{int(pid)}{_SUFFIX}"


def _is_ordinary_path(path: Path) -> bool:
    try:
        if path.is_symlink() or path.parent.is_symlink():
            return False
    except OSError:
        return False
    return True


def _current_birth_identity(pid: int) -> str | None:
    try:
        from agent_procutil._daemon_instance_identity import birth_identity

        value = birth_identity(pid)
        return value if isinstance(value, str) and value else None
    except Exception:
        return None


def write_retire_request(
    run_dir: Path,
    pid: int,
    *,
    target_birth: str | None = None,
    reason: str = "update",
    now: float | None = None,
) -> Path | None:
    """Atomically publish a retirement request for ``pid`` inside ``run_dir``."""
    if pid <= 0:
        return None
    target = retire_signal_path(run_dir, pid)
    if not _is_ordinary_path(target):
        return None
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    if not _is_ordinary_path(target):
        return None
    payload: dict[str, object] = {
        "schema": RETIRE_SCHEMA,
        "version": RETIRE_VERSION,
        "pid": int(pid),
        "requester_pid": os.getpid(),
        "requested_at": time.time() if now is None else float(now),
        "reason": str(reason or "update")[:128],
    }
    if isinstance(target_birth, str) and target_birth.strip():
        payload["target_birth"] = target_birth.strip()
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=".supervisor-retire-", suffix=".tmp", dir=str(run_dir)
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        return target
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return None


def is_retire_requested(
    run_dir: Path,
    pid: int | None = None,
    *,
    expected_birth: str | None = None,
    now: float | None = None,
    max_age_s: float = _MAX_AGE_S,
) -> bool:
    """Return ``True`` when a fresh, birth-matching retirement request targets ``pid``."""
    target_pid = os.getpid() if pid is None else int(pid)
    if target_pid <= 0:
        return False
    target = retire_signal_path(run_dir, target_pid)
    if not _is_ordinary_path(target):
        return False
    try:
        stat = target.lstat()
        if stat.st_size <= 0 or stat.st_size > _MAX_BYTES:
            return False
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    if (
        not isinstance(raw, dict)
        or raw.get("schema") != RETIRE_SCHEMA
        or raw.get("version") != RETIRE_VERSION
        or raw.get("pid") != target_pid
    ):
        return False
    requested_at = raw.get("requested_at")
    if not isinstance(requested_at, (int, float)):
        return False
    current = time.time() if now is None else float(now)
    if current - float(requested_at) > max_age_s:
        clear_retire_request(run_dir, target_pid)
        return False
    req_birth = raw.get("target_birth")
    if req_birth is not None:
        if not isinstance(req_birth, str) or not req_birth.strip():
            clear_retire_request(run_dir, target_pid)
            return False
        actual_birth = (
            expected_birth if expected_birth is not None else _current_birth_identity(target_pid)
        )
        if not actual_birth or actual_birth != req_birth.strip():
            if actual_birth:
                clear_retire_request(run_dir, target_pid)
            return False
    return True


def wait_with_retire_check(
    run_dir: Path,
    timeout: float,
    *,
    event_wake: object | None,
    sleep: Callable[[float], None],
    slice_s: float = 1.0,
) -> bool:
    """Wait up to ``timeout`` seconds, waking on event or cooperative retirement."""
    wait_fn = getattr(event_wake, "wait", None) if event_wake is not None else None
    if callable(wait_fn):
        if timeout <= slice_s:
            if is_retire_requested(run_dir):
                raise KeyboardInterrupt("supervisor retirement requested")
            return bool(wait_fn(timeout))
        remaining = timeout
        while remaining > 0:
            if is_retire_requested(run_dir):
                raise KeyboardInterrupt("supervisor retirement requested")
            step = min(slice_s, remaining)
            if wait_fn(step):
                return True
            remaining -= step
        return False
    if sleep is time.sleep and timeout > slice_s:
        remaining = timeout
        while remaining > 0:
            if is_retire_requested(run_dir):
                raise KeyboardInterrupt("supervisor retirement requested")
            step = min(slice_s, remaining)
            sleep(step)
            remaining -= step
        return False
    sleep(timeout)
    return False


def consume_retire_request(run_dir: Path, pid: int | None = None) -> bool:
    """Return ``True`` and clear the sentinel when retirement is requested for ``pid``."""
    if not is_retire_requested(run_dir, pid):
        return False
    clear_retire_request(run_dir, pid)
    return True


def clear_retire_request(run_dir: Path, pid: int | None = None) -> None:
    """Best-effort remove the retirement request file for ``pid``."""
    target_pid = os.getpid() if pid is None else int(pid)
    if target_pid <= 0:
        return
    target = retire_signal_path(run_dir, target_pid)
    if not _is_ordinary_path(target):
        return
    try:
        target.unlink(missing_ok=True)
    except OSError:
        pass


def request_graceful_retirement(
    run_dir: Path,
    pids: Iterable[int],
    *,
    is_alive: Callable[[int], bool],
    target_births: dict[int, str] | None = None,
    timeout_s: float = 8.0,
    poll_s: float = 0.1,
    reason: str = "update",
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> set[int]:
    """Signal ``pids`` via birth-bound retirement sentinels and wait for self-exit.

    Returns the subset of ``pids`` confirmed exited before ``timeout_s`` elapsed.
    Sentinels are always cleaned up on exit or timeout so stale files never
    linger for recycled PIDs.
    """
    targets = sorted({int(pid) for pid in pids if int(pid) > 0 and int(pid) != os.getpid()})
    if not targets:
        return set()

    births = target_births or {}
    signaled: list[int] = []
    for pid in targets:
        if write_retire_request(
            run_dir, pid, target_birth=births.get(pid), reason=reason
        ) is not None:
            signaled.append(pid)
    if not signaled:
        return set()

    exited: set[int] = set()
    deadline = monotonic() + max(0.0, timeout_s)
    try:
        while len(exited) < len(signaled):
            for pid in signaled:
                if pid not in exited and not is_alive(pid):
                    exited.add(pid)
                    clear_retire_request(run_dir, pid)
            if len(exited) >= len(signaled):
                break
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            sleep(min(poll_s, remaining))
    finally:
        for pid in signaled:
            clear_retire_request(run_dir, pid)
    return exited
