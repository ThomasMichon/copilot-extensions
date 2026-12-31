"""Manager-owned Picker liveness roots for the resident status monitor.

This ports ``agent_worktrees.monitor_roots`` into Worktree Manager so the
production Picker can own its own monitor-root lifecycle without calling back
into underscore-prefixed engine helpers. The on-disk schema intentionally stays
compatible with the engine-side reader: ``status-monitor-roots.d/picker-*.json``
containing the same provable-liveness payload fields.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, cast

from agent_procutil import spawn_daemon
from agent_procutil.daemon_instances import DaemonInstanceSpec

from . import context
from .. import agent_plugin_runtime
from .. import engine_client
from ..manager_config import automatic_maintenance_enabled
from ..mux_daemon_process import scrub_session_credentials, selected_root

#: The agent-worktrees status monitor prunes ``picker-*.json`` roots older
#: than its own 30s threshold and idle-exits without one, so the writer
#: cadence must stay well inside that reader's window. Raising it needs the
#: engine-side reader raised first and deployed everywhere (readers before
#: writers), or a mixed install would flap the monitor between exit and
#: respawn.
_PICKER_HEARTBEAT_INTERVAL = 10.0
_PICKER_STALE_AFTER = 30.0
_LOCK_SCHEMA = 1
ENGINE_SLOT_TTL_S = 60.0
ENGINE_SLOT_MISS_TTL_S = 10.0


def _resolve_engine_slot() -> Path | None:
    return agent_plugin_runtime.resolve_installed_plugin_slot(
        "agent-worktrees", allow_shared_application=True,
    )


def _runtime_home_for(slot: Path | None) -> Path | None:
    if slot is not None:
        return slot.parent.parent
    legacy = agent_plugin_runtime.legacy_plugin_root("agent-worktrees")
    try:
        return legacy if agent_plugin_runtime.read_install_footprint(legacy.parent) == "legacy" else None
    except (OSError, ValueError):
        return None


def _engine_prefix_for(slot: Path | None) -> str | None:
    if slot is None:
        return None
    python = agent_plugin_runtime._slot_python(slot)
    return os.path.realpath(python.parent.parent) if python is not None else None


def _root_marker_signature(root: Path | None) -> tuple[int, int, int] | None:
    if root is None:
        return None
    try:
        stat = (root / "current-version").stat()
    except OSError:
        return None
    return (stat.st_ino, stat.st_size, stat.st_mtime_ns)


def _marker_signature(slot: Path | None) -> tuple[int, int, int] | None:
    return None if slot is None else _root_marker_signature(slot.parent.parent)


class EngineSlotCache:
    """Heartbeat-lifetime memo of the installed agent-worktrees slot.

    Resolving the slot evaluates installation policy, reads version markers
    and probes candidate slots; the Picker heartbeat used to repeat that
    twice on every tick. A version cutover rewrites the install root's
    ``current-version`` marker, so every use re-stats that marker and the
    slot directory and re-resolves immediately when either changed. A
    selection is cached only when the same root's marker was unchanged across
    the resolution itself, so a cutover landing mid-resolution is never paired
    with the new marker; the first resolution (no known root yet) is used but
    re-resolved on the next call. The TTL only bounds rarer changes that leave
    the marker alone (installation policy), and :meth:`refresh` lets a caller
    force a fresh answer before acting on a mismatch.
    """

    def __init__(
        self,
        resolve: Callable[[], Path | None] = _resolve_engine_slot,
        *,
        ttl_s: float = ENGINE_SLOT_TTL_S,
        miss_ttl_s: float = ENGINE_SLOT_MISS_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._resolve = resolve
        self._ttl_s = ttl_s
        self._miss_ttl_s = miss_ttl_s
        self._clock = clock
        self._slot: Path | None = None
        self._prefix: str | None = None
        self._marker: tuple[int, int, int] | None = None
        self._resolved_at: float | None = None

    def _fresh(self, now: float) -> bool:
        if self._resolved_at is None:
            return False
        slot = self._slot
        ttl = self._miss_ttl_s if slot is None else self._ttl_s
        if now - self._resolved_at >= ttl:
            return False
        return slot is None or (slot.is_dir() and _marker_signature(slot) == self._marker)

    def refresh(self) -> tuple[Path | None, str | None]:
        prior_root = None if self._slot is None else self._slot.parent.parent
        before = _root_marker_signature(prior_root)
        slot = self._resolve()
        self._slot = slot
        self._prefix = _engine_prefix_for(slot)
        self._marker = _marker_signature(slot)
        verified = slot is None or (
            slot.parent.parent == prior_root
            and before is not None
            and before == self._marker
        )
        self._resolved_at = self._clock() if verified else None
        return slot, self._prefix

    def __call__(self) -> tuple[Path | None, str | None]:
        if self._fresh(self._clock()):
            return self._slot, self._prefix
        return self.refresh()


def _engine_runtime_home() -> Path | None:
    return _runtime_home_for(_resolve_engine_slot())


def _roots_dir() -> Path | None:
    root = _engine_runtime_home()
    return None if root is None else root / "status-monitor-roots.d"


def _status_monitor_lock_path() -> Path | None:
    root = _engine_runtime_home()
    return None if root is None else root / "status-monitor.lock"


def _current_engine_prefix() -> str | None:
    return _engine_prefix_for(_resolve_engine_slot())


def status_monitor_enabled() -> bool:
    """Whether the resident coalescing monitor is active.

    Always True in normal operation -- mandatory infrastructure, not an
    operator-facing opt-out. Mirrors ``agent_worktrees.status_monitor_
    runtime._status_monitor_enabled``'s own gating exactly: the env var is
    TEST/DEBUG-ONLY, honored only when ``PYTEST_CURRENT_TEST`` is set.
    """
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    return os.environ.get("AGENT_WORKTREES_STATUS_MONITOR", "").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _caller_has_mux() -> bool:
    return bool(shutil.which("psmux") or shutil.which("tmux"))


def _monitor_lock_satisfies_current_runtime(
    data: dict[str, Any] | None, *, current_prefix: Callable[[], str | None] | None = None,
) -> bool:
    if not (_lock_is_live(data) and isinstance(data, dict)):
        return False
    if data.get("mux") is False and _caller_has_mux():
        return False
    prefix = (current_prefix or _current_engine_prefix)()
    other_prefix = data.get("prefix")
    if prefix and isinstance(other_prefix, str) and other_prefix:
        return os.path.realpath(other_prefix) == os.path.realpath(prefix)
    return True


def _spawn_status_monitor(base: list[str]) -> bool:
    if not automatic_maintenance_enabled():
        return False
    env = scrub_session_credentials(engine_client._engine_environment())
    for key in ("COPILOT_AGENT_SESSION_ID", "WORKTREE_PROJECT", engine_client.ENGINE_ARGV_ENV):
        env.pop(key, None)
    home = _engine_runtime_home()
    if home is None:
        return False
    root = selected_root(home)
    try:
        spawn_daemon(
            [*base, "status-monitor"], cwd=root, env=env,
            log_path=root / "picker-status-monitor.log", console_children=True,
            instance=DaemonInstanceSpec(
                "agent-worktrees-status-monitor", root, Path(__file__).resolve(),
            ),
        )
        return True
    except Exception:
        return False


def _cached_monitor_satisfies(slot_cache: EngineSlotCache) -> bool:
    slot, prefix = slot_cache()
    root = _runtime_home_for(slot)
    data = None if root is None else _read_lock(root / "status-monitor.lock")
    if _monitor_lock_satisfies_current_runtime(data, current_prefix=lambda: prefix):
        return True
    # Never spawn on a memoized answer: re-resolve so a replacement decision
    # always compares against the runtime selected right now.
    fresh_slot, fresh_prefix = slot_cache.refresh()
    if fresh_slot == slot and fresh_prefix == prefix:
        return False
    root = _runtime_home_for(fresh_slot)
    data = None if root is None else _read_lock(root / "status-monitor.lock")
    return _monitor_lock_satisfies_current_runtime(data, current_prefix=lambda: fresh_prefix)


def ensure_status_monitor_running(*, slot_cache: EngineSlotCache | None = None) -> bool:
    if not automatic_maintenance_enabled() or not status_monitor_enabled():
        return False
    if slot_cache is not None:
        if _cached_monitor_satisfies(slot_cache):
            return True
    else:
        lock = _status_monitor_lock_path()
        if lock is not None and _monitor_lock_satisfies_current_runtime(_read_lock(lock)):
            return True
    try:
        base = engine_client.engine_base_command()
    except engine_client.EngineError:  # e.g. held past a footprint migration's fence
        return False
    if not base:
        return False
    return _spawn_status_monitor(base)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        windows_ctypes = cast(Any, ctypes)
        kernel32 = windows_ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if handle:
            kernel32.CloseHandle(handle)
            return True
        error = windows_ctypes.get_last_error()
        return bool(error == 5)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _process_start_time(pid: int) -> str | None:
    if pid <= 0:
        return None
    if os.name == "nt":
        return _start_time_windows(pid)
    return _start_time_posix(pid)


def _start_time_windows(pid: int) -> str | None:
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32 = cast(Any, ctypes).WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        creation = wintypes.FILETIME()
        exit_ = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        ok = kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_),
            ctypes.byref(kernel),
            ctypes.byref(user),
        )
        if not ok:
            return None
        ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        return str(ticks)
    except OSError:
        return None
    finally:
        kernel32.CloseHandle(handle)


def _start_time_posix(pid: int) -> str | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(errors="ignore")
    except OSError:
        return None
    rparen = stat.rfind(")")
    if rparen == -1:
        return None
    rest = stat[rparen + 1 :].split()
    if len(rest) < 20:
        return None
    token = rest[19]
    return token if token.isdigit() else None


def _write_lock(path: Path, *, pid: int | None = None, extra: dict[str, Any] | None = None) -> bool:
    owner = os.getpid() if pid is None else pid
    payload: dict[str, Any] = {
        "schema": _LOCK_SCHEMA,
        "pid": owner,
        "start_time": _process_start_time(owner),
        "created_at": time.time(),
    }
    if extra:
        payload.update(extra)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            os.replace(tmp, str(path))
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return False
        return True
    except OSError:
        return False


def _read_lock(path: Path) -> dict[str, Any] | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _lock_is_live(data: dict[str, Any] | None) -> bool:
    if not isinstance(data, dict):
        return False
    pid = data.get("pid")
    if not isinstance(pid, int) or not _pid_alive(pid):
        return False
    recorded = data.get("start_time")
    if not recorded:
        return True
    current = _process_start_time(pid)
    if current is None:
        return True
    return str(recorded) == str(current)


def _remove_lock(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


class PickerHeartbeat:
    """Provable-liveness Picker registration refreshed while its TUI is open."""

    def __init__(
        self,
        project: str,
        *,
        interval: float = _PICKER_HEARTBEAT_INTERVAL,
        ensure_monitor: Callable[[], bool] | None = None,
    ) -> None:
        self.project = project
        self.interval = interval
        roots = _roots_dir()
        if roots is None:
            raise RuntimeError("The selected Worktrees installation cannot register a Picker heartbeat")
        token = uuid.uuid4().hex[:12]
        self.path = roots / f"picker-{os.getpid()}-{token}.json"
        self._ensure_monitor = ensure_monitor
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _write(self) -> bool:
        if not automatic_maintenance_enabled():
            return False
        return _write_lock(self.path, extra={"kind": "picker", "project": self.project})

    def _ensure(self) -> None:
        if self._ensure_monitor is None or not automatic_maintenance_enabled():
            return
        try:
            self._ensure_monitor()
        except Exception:
            pass

    def start(self) -> bool:
        if not automatic_maintenance_enabled():
            return False
        if not self._write():
            return False
        self._ensure()
        self._thread = threading.Thread(
            target=self._run,
            name="status-monitor-picker-heartbeat",
            daemon=True,
        )
        self._thread.start()
        return True

    def _run(self) -> None:
        try:
            while not self._stop.wait(self.interval):
                self._write()
                self._ensure()
        finally:
            if self._stop.is_set():
                _remove_lock(self.path)

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        _remove_lock(self.path)


def live_picker_projects(*, now: float | None = None, stale_after: float = _PICKER_STALE_AFTER) -> set[str]:
    now = time.time() if now is None else now
    projects: set[str] = set()
    roots = _roots_dir()
    if roots is None:
        return projects
    try:
        paths = list(roots.glob("picker-*.json"))
    except OSError:
        return projects
    for path in paths:
        data = _read_lock(path)
        project = data.get("project") if isinstance(data, dict) else None
        created_at = data.get("created_at") if isinstance(data, dict) else None
        try:
            fresh = now - float(cast(Any, created_at)) <= stale_after
        except (TypeError, ValueError):
            fresh = False
        if (
            isinstance(data, dict)
            and data.get("kind") == "picker"
            and isinstance(project, str)
            and project
            and fresh
            and _lock_is_live(data)
        ):
            projects.add(project)
            continue
        _remove_lock(path)
    return projects


def start_picker_monitor_root(project: str | None = None) -> PickerHeartbeat | None:
    if not automatic_maintenance_enabled() or not status_monitor_enabled():
        return None
    try:
        slot_cache = EngineSlotCache()
        root = PickerHeartbeat(
            project or context.project(),
            ensure_monitor=lambda: ensure_status_monitor_running(slot_cache=slot_cache),
        )
        if not root.start():
            return None
        return root
    except Exception:
        return None
