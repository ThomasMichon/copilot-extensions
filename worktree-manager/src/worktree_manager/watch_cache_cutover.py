"""Upgrade-restart cutover for resident ``terminal watch-cache`` daemons.

Two complementary paths ensure a resident ``worktree-manager terminal watch-cache``
daemon never stays pinned to an older installed version after an upgrade:

1. **Upgrade-time cutover** (:func:`cutover_watch_caches_after_update`): invoked from
   ``bootstrap_activation`` right after activating a new versioned runtime slot.
   Discovers any running ``watch-cache`` processes launched from an older slot
   under the same runtime root, spawns one replacement on the newly active slot
   (preserving exact CLI flags) via ``spawn_daemon``, confirms liveness, and
   terminates the superseded older-slot PIDs.
2. **Self-detecting version-drift cutover** (:func:`maybe_cutover_self`): checked
   periodically inside :func:`terminal_bridge_cache.watch_title_cache` when
   running from a versioned slot. If ``current_version(root)`` moved to another
   complete slot (or a live replacement already claimed the per-project marker),
   the stale process hands off cleanly (or yields immediately) and exits 0.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from agent_procutil import spawn_daemon
from agent_procutil.daemon_instances import DaemonInstanceSpec

from . import mux_daemon_process, watch_cache_process
from .mux_file_lock import _try_lock_file_once, _unlock_file

logger = logging.getLogger(__name__)

DEFAULT_UPGRADE_CHECK_INTERVAL_S = 15.0
DEFAULT_ACTIVATION_GRACE_S = 60.0
DEFAULT_READY_TIMEOUT_S = 5.0
DEFAULT_READY_POLL_S = 0.1
_WATCH_CACHE_STATE_DIRNAME = "watch-cache"

pid_is_alive = watch_cache_process.pid_is_alive
process_birth_identity = watch_cache_process.process_birth_identity
_terminate_pid_if_identity = watch_cache_process.terminate_pid_if_identity
build_watch_cache_args = watch_cache_process.build_watch_cache_args
parse_watch_cache_cmdline = watch_cache_process.parse_watch_cache_cmdline
extract_slot_version_from_cmdline = watch_cache_process.extract_slot_version_from_cmdline
_read_proc_environ = watch_cache_process.read_proc_environ
_read_proc_environ_home = watch_cache_process.read_proc_environ_home
slot_supports_ready_marker = watch_cache_process.slot_supports_ready_marker
_with_explicit_out_arg = watch_cache_process.with_explicit_out_arg
_resolve_out_path = watch_cache_process.resolve_out_path
_list_watch_cache_processes = watch_cache_process.list_watch_cache_processes

ACTIVATING_FROM_ENV_VAR = "WORKTREE_MANAGER_WATCH_CACHE_ACTIVATING_FROM"


class WatchCacheCutoverError(RuntimeError):
    """Raised when spawning or confirming a replacement ``watch-cache`` fails."""


def watch_cache_key(project: str, out_path: Path | None) -> str:
    """Stable short key scoping one resident ``watch-cache`` instance."""
    norm_project = project.strip()
    norm_out = str(out_path.expanduser().resolve()) if out_path is not None else ""
    raw = f"{norm_project}\0{norm_out}".encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:16]


def _state_dir(root: Path) -> Path:
    return root / _WATCH_CACHE_STATE_DIRNAME


def marker_path(root: Path, key: str) -> Path:
    return _state_dir(root) / f"{key}.json"


def cutover_lock_path(root: Path, key: str) -> Path:
    return _state_dir(root) / f"{key}.cutover.lock"


def auto_open_state_path(root: Path, key: str) -> Path:
    return _state_dir(root) / f"{key}.auto-open.json"


def save_auto_open_state(
    root: Path,
    key: str,
    *,
    last_open_targets: Mapping[tuple[str, str], bool],
    user_closed_targets: Mapping[tuple[str, str], Any],
    now_mono: float | None = None,
    now_wall: float | None = None,
) -> None:
    """Persist ``--auto-open`` suppression and open-tab records for upgrade continuity."""
    path = auto_open_state_path(root, key)
    mono = time.monotonic() if now_mono is None else float(now_mono)
    wall = time.time() if now_wall is None else float(now_wall)
    open_list = [
        {"origin": origin, "wt_id": wt_id, "is_local": bool(is_local)}
        for (origin, wt_id), is_local in sorted(last_open_targets.items())
    ]
    closed_list: list[dict[str, Any]] = []
    for (origin, wt_id), raw_rec in sorted(user_closed_targets.items()):
        if isinstance(raw_rec, tuple) and len(raw_rec) == 2 and isinstance(raw_rec[0], bool):
            is_local = raw_rec[0]
            closed_mono = float(raw_rec[1]) if isinstance(raw_rec[1], (int, float)) else None
        else:
            is_local = bool(raw_rec)
            closed_mono = None
        closed_epoch = (wall - max(0.0, mono - closed_mono)) if closed_mono is not None else None
        closed_list.append({
            "origin": origin,
            "wt_id": wt_id,
            "is_local": is_local,
            "closed_at_epoch": closed_epoch,
        })
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "saved_at_epoch": wall, "last_open": open_list, "user_closed": closed_list}
        tmp = path.with_suffix(f".json.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        return


def load_auto_open_state(
    root: Path,
    key: str,
    *,
    close_cooldown_s: float,
    now_mono: float | None = None,
    now_wall: float | None = None,
) -> tuple[dict[tuple[str, str], bool], dict[tuple[str, str], Any]]:
    """Restore ``--auto-open`` suppression records mapped onto the current monotonic clock."""
    path = auto_open_state_path(root, key)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, {}
    if not isinstance(raw, dict):
        return {}, {}
    mono = time.monotonic() if now_mono is None else float(now_mono)
    wall = time.time() if now_wall is None else float(now_wall)
    cooldown = max(0.0, float(close_cooldown_s))
    last_open: dict[tuple[str, str], bool] = {}
    for item in raw.get("last_open") or []:
        if isinstance(item, dict) and isinstance(item.get("origin"), str) and isinstance(item.get("wt_id"), str):
            last_open[(item["origin"], item["wt_id"])] = bool(item.get("is_local", True))
    user_closed: dict[tuple[str, str], Any] = {}
    for item in raw.get("user_closed") or []:
        if not (isinstance(item, dict) and isinstance(item.get("origin"), str) and isinstance(item.get("wt_id"), str)):
            continue
        is_local = bool(item.get("is_local", True))
        epoch = item.get("closed_at_epoch")
        if isinstance(epoch, (int, float)):
            age_s = max(0.0, wall - float(epoch))
            if cooldown > 0.0 and age_s >= cooldown:
                continue
            user_closed[(item["origin"], item["wt_id"])] = (is_local, mono - age_s)
        else:
            user_closed[(item["origin"], item["wt_id"])] = is_local
    return last_open, user_closed


def read_watch_cache_marker(root: Path, key: str) -> dict[str, Any] | None:
    path = marker_path(root, key)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def record_watch_cache_marker(
    root: Path,
    key: str,
    *,
    pid: int,
    version: str,
    watch_args: Sequence[str],
    out_path: Path | None = None,
    agent_worktrees_home: str | None = None,
    start_time: str | None = None,
    ready: bool = True,
) -> None:
    path = marker_path(root, key)
    resolved_root = mux_daemon_process.selected_root(root)
    birth = start_time if start_time is not None else process_birth_identity(pid)
    if not birth:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "pid": int(pid),
            "start_time": str(birth),
            "version": str(version),
            "root": str(resolved_root),
            "key": str(key),
            "ready": bool(ready),
            "args": list(watch_args),
            "recorded_at": time.time(),
        }
        if out_path is not None:
            payload["out_path"] = str(out_path.expanduser().resolve())
        if agent_worktrees_home is not None:
            payload["agent_worktrees_home"] = str(agent_worktrees_home)
        tmp = path.with_suffix(f".json.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        return


def _marker_is_live_owner(
    marker: Mapping[str, Any] | None,
    *,
    root: Path,
    key: str,
    expected_version: str | None = None,
    expected_source_home: str | None = None,
    exclude_pid: int | None = None,
    is_alive_fn: Callable[[int], bool] = pid_is_alive,
    start_time_fn: Callable[[int], str | None] = process_birth_identity,
) -> tuple[int, str, str] | None:
    """Validate that *marker* represents a ready, live watcher owning *(root, key)*."""
    if marker is None or marker.get("ready") is not True:
        return None
    pid = marker.get("pid")
    version = marker.get("version")
    recorded_birth = marker.get("start_time")
    recorded_root = marker.get("root")
    recorded_key = marker.get("key")
    if (
        type(pid) is not int
        or pid <= 0
        or (exclude_pid is not None and pid == exclude_pid)
        or not isinstance(version, str)
        or not version
        or not isinstance(recorded_birth, str)
        or not recorded_birth
        or not isinstance(recorded_root, str)
        or recorded_key != key
    ):
        return None
    resolved_root = mux_daemon_process.selected_root(root)
    if os.path.normcase(os.path.abspath(recorded_root)) != os.path.normcase(str(resolved_root)):
        return None
    if expected_version is not None and version != expected_version:
        return None
    if expected_source_home is not None:
        recorded_source = marker.get("agent_worktrees_home")
        if not isinstance(recorded_source, str) or recorded_source != expected_source_home:
            return None
    if not is_alive_fn(pid):
        return None
    live_birth = start_time_fn(pid)
    if live_birth is None or live_birth != recorded_birth:
        return None
    return pid, version, recorded_birth


def wait_for_child_ready(
    root: Path,
    key: str,
    *,
    expected_pid: int,
    expected_version: str,
    expected_start_time: str,
    expected_source_home: str | None = None,
    timeout_s: float = DEFAULT_READY_TIMEOUT_S,
    poll_s: float = DEFAULT_READY_POLL_S,
    is_alive_fn: Callable[[int], bool] = pid_is_alive,
    start_time_fn: Callable[[int], str | None] = process_birth_identity,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Wait until the spawned child publishes a ready marker matching its exact birth identity."""
    deadline = time.monotonic() + max(0.05, float(timeout_s))
    step = max(0.01, float(poll_s))
    while True:
        if not is_alive_fn(expected_pid):
            return False
        live_birth = start_time_fn(expected_pid)
        if live_birth is None or live_birth != expected_start_time:
            return False
        owner = _marker_is_live_owner(
            read_watch_cache_marker(root, key),
            root=root,
            key=key,
            expected_version=expected_version,
            expected_source_home=expected_source_home,
            is_alive_fn=is_alive_fn,
            start_time_fn=start_time_fn,
        )
        if owner is not None and owner[0] == expected_pid and owner[2] == expected_start_time:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        sleep_fn(min(step, remaining))


def _marker_binding_for_pid(root: Path, pid: int, birth: str | None) -> tuple[Path | None, str | None]:
    """Look up recorded ``(out_path, agent_worktrees_home)`` from any marker owned by ``(pid, birth)``."""
    sdir = _state_dir(root)
    if not sdir.is_dir():
        return None, None
    for candidate in sdir.glob("*.json"):
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("pid") != pid:
            continue
        if birth is not None and data.get("start_time") != birth:
            continue
        recorded_out = data.get("out_path")
        out_p = Path(recorded_out).expanduser().resolve() if isinstance(recorded_out, str) and recorded_out.strip() else None
        recorded_aw = data.get("agent_worktrees_home")
        aw_home = recorded_aw if isinstance(recorded_aw, str) else None
        return out_p, aw_home
    return None, None


def _resolve_env_path(raw: Path | str, *, cwd: Path | None) -> tuple[Path | None, bool]:
    """Resolve an environment-supplied path using the incumbent's *cwd* when relative."""
    expanded = Path(raw).expanduser()
    if expanded.is_absolute():
        return expanded.resolve(), True
    if cwd is None:
        return None, False
    return (cwd / expanded).resolve(), True


def _canonical_default_cache_path(project: str, *, var_kind: str, base_dir: Path) -> Path:
    """Reconstruct ``default_title_cache_path`` without consulting the installer's ``os.environ``."""
    safe_project = project.strip()
    if var_kind == "wm_home":
        return (base_dir / "terminal-bridge-cache" / f"{safe_project}.json").resolve()
    return (base_dir / ".worktree-manager" / "terminal-bridge-cache" / f"{safe_project}.json").resolve()


def _resolve_incumbent_bindings(
    project: str,
    raw_out: Path | None,
    *,
    root: Path,
    pid: int,
    birth: str | None,
    cwd: Path | None,
    env_override: Mapping[str, Any] | Path | tuple[str, Path] | None = None,
    env_override_provided: bool = False,
    env_reader: Callable[[int], Mapping[str, Any] | None] | None = None,
) -> tuple[Path | None, str | None, str | None]:
    """Resolve ``(out_path, agent_worktrees_home, skip_reason)`` for a discovered watcher.

    Fails closed (returns a non-None ``skip_reason``) whenever the cache destination
    or snapshot source binding cannot be reconstructed faithfully without borrowing
    the installer's environment or working directory.
    """
    from .terminal_bridge_cache import default_title_cache_path

    marker_out, marker_aw = _marker_binding_for_pid(root, pid, birth)
    env_loaded = False
    env_info: Mapping[str, Any] | None = None

    def _get_env() -> Mapping[str, Any] | None:
        nonlocal env_loaded, env_info
        if env_loaded:
            return env_info
        env_loaded = True
        if env_override_provided:
            if isinstance(env_override, Mapping):
                env_info = env_override
            elif isinstance(env_override, tuple):
                kind, path = env_override
                env_info = {"home_kind": kind, "home_path": path, "agent_worktrees_home": ""}
            elif env_override is not None:
                env_info = {"home_kind": "home", "home_path": env_override, "agent_worktrees_home": ""}
            else:
                env_info = {
                    "home_kind": "default",
                    "home_path": default_title_cache_path(project).expanduser().resolve(),
                    "agent_worktrees_home": "",
                }
            return env_info
        reader = env_reader if env_reader is not None else _read_proc_environ
        env_info = reader(pid)
        return env_info

    # 1. Resolve output cache destination.
    resolved_out: Path | None
    if raw_out is not None:
        resolved_out, ok_out = _resolve_out_path(raw_out, cwd=cwd)
        if not ok_out or resolved_out is None:
            return None, None, "unresolvable-relative-out"
    elif marker_out is not None:
        resolved_out = marker_out
    else:
        info = _get_env()
        if info is None:
            return None, None, "unresolvable-cache-destination"
        home_kind = info.get("home_kind")
        home_path = info.get("home_path")
        if home_kind == "default" and isinstance(home_path, Path):
            resolved_out = home_path
        elif home_kind in {"wm_home", "home"} and home_path is not None:
            base_dir, ok_base = _resolve_env_path(home_path, cwd=cwd)
            if not ok_base or base_dir is None:
                return None, None, "unresolvable-cache-destination"
            resolved_out = _canonical_default_cache_path(project, var_kind=str(home_kind), base_dir=base_dir)
        else:
            return None, None, "unresolvable-cache-destination"

    # 2. Resolve snapshot source binding (AGENT_WORKTREES_HOME override or explicit default "").
    if marker_aw is not None:
        resolved_aw = marker_aw
    else:
        info = _get_env()
        if info is None or not isinstance(info.get("agent_worktrees_home"), str):
            return None, None, "unresolvable-source-binding"
        raw_aw = info["agent_worktrees_home"].strip()
        if not raw_aw:
            resolved_aw = ""
        else:
            aw_path, ok_aw = _resolve_env_path(raw_aw, cwd=cwd)
            if not ok_aw or aw_path is None:
                return None, None, "unresolvable-source-binding"
            resolved_aw = str(aw_path)

    return resolved_out, resolved_aw, None


def spawn_watch_cache_slot(
    *,
    root: Path,
    slot: Path,
    watch_args: Sequence[str],
    activating_from: str | None = None,
    agent_worktrees_home: str | None = None,
) -> int | None:
    """Spawn a detached, headless ``terminal watch-cache`` on the constructed target *slot*."""
    from .self_install import _runtime_installer

    resolved_root = mux_daemon_process.selected_root(root)
    runtime = _runtime_installer().runtime
    selected_python = runtime.slot_python(resolved_root, slot.name)
    bootstrap = slot / ".runtime-bootstrap" / "runtime_launcher.py"
    if not runtime.is_complete(resolved_root, slot.name) or selected_python is None or not bootstrap.is_file():
        return None
    python, extra_env = mux_daemon_process.direct_daemon_python(str(selected_python))
    argv = [
        python,
        "-I", "-S", "-B", "-X", "utf8", str(bootstrap),
        "-m", "worktree_manager",
        "terminal", "watch-cache",
        *watch_args,
    ]
    env = mux_daemon_process.scrub_session_credentials(dict(os.environ))
    env["WORKTREE_MANAGER_ROOT"] = str(resolved_root)
    for name in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__", ACTIVATING_FROM_ENV_VAR):
        env.pop(name, None)
    if activating_from:
        env[ACTIVATING_FROM_ENV_VAR] = activating_from
    if agent_worktrees_home is not None:
        if agent_worktrees_home:
            env["AGENT_WORKTREES_HOME"] = agent_worktrees_home
        else:
            env.pop("AGENT_WORKTREES_HOME", None)
    env.update(extra_env)
    handle = spawn_daemon(
        argv,
        cwd=resolved_root,
        env=env,
        log_path=resolved_root / "watch-cache.log",
        console_children=True,
        instance=DaemonInstanceSpec("worktree-manager-watch-cache", resolved_root, Path(__file__).resolve()),
    )
    pid = getattr(handle, "pid", None)
    poll = getattr(handle, "poll", None)
    if type(pid) is not int or pid <= 0:
        return None
    if callable(poll) and poll() is not None:
        return None
    return pid


def _with_cutover_lock(root: Path, key: str, fn: Callable[[], dict[str, Any] | None]) -> dict[str, Any] | None:
    lock_file = cutover_lock_path(root, key)
    try:
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_file, "a+b")
    except OSError:
        return None
    try:
        if not _try_lock_file_once(fh):
            return None
        try:
            return fn()
        finally:
            try:
                _unlock_file(fh)
            except OSError:
                pass
    finally:
        fh.close()


def maybe_cutover_self(
    *,
    root: Path,
    running_version: str,
    project: str,
    out_path: Path | None,
    watch_args: Sequence[str],
    agent_worktrees_home: str | None = None,
    pending_activation_prev: str | None = None,
    pending_activation_deadline: float | None = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    version_reader: Callable[[Path], str | None] | None = None,
    spawner: Callable[[Path, Path, Sequence[str]], int | None] | None = None,
    is_alive_fn: Callable[[int], bool] = pid_is_alive,
    start_time_fn: Callable[[int], str | None] = process_birth_identity,
    ready_waiter: Callable[..., bool] | None = None,
    ready_timeout_s: float = DEFAULT_READY_TIMEOUT_S,
    slot_supports_ready_fn: Callable[[Path], bool] = slot_supports_ready_marker,
    sleep_fn: Callable[[float], None] = time.sleep,
    my_pid: int | None = None,
) -> dict[str, Any] | None:
    """Check if a newer runtime version is selected (or already active) and hand off cleanly.

    Returns a cutover outcome dict when this process should exit cleanly, ``None``
    when no upgrade is pending (or another cutover holds the lock), and raises
    :class:`WatchCacheCutoverError` on spawn or startup-acknowledgement failure so
    the caller backs off instead of retrying every tick or retiring prematurely.
    """
    from .self_install import current_version

    self_pid = os.getpid() if my_pid is None else my_pid
    resolved_root = mux_daemon_process.selected_root(root)
    resolved_out = out_path.expanduser().resolve() if out_path is not None else None
    key = watch_cache_key(project, resolved_out)
    read_ver = version_reader if version_reader is not None else current_version
    selected = read_ver(resolved_root)

    # Never yield or hand off when this process already matches the selected version,
    # or during a bounded pre-publication activation grace window before the selector
    # advances past the previous version we were launched to replace.
    if not selected or selected == running_version:
        return None
    if (
        pending_activation_prev is not None
        and selected == pending_activation_prev
        and pending_activation_deadline is not None
        and monotonic_fn() < pending_activation_deadline
    ):
        return None

    # Yield immediately if a verified ready replacement on the selected version already superseded us.
    live_owner = _marker_is_live_owner(
        read_watch_cache_marker(resolved_root, key),
        root=resolved_root,
        key=key,
        expected_version=selected,
        expected_source_home=agent_worktrees_home,
        exclude_pid=self_pid,
        is_alive_fn=is_alive_fn,
        start_time_fn=start_time_fn,
    )
    if live_owner is not None:
        return {
            "action": "superseded",
            "from_version": running_version,
            "to_version": live_owner[1],
            "replacement_pid": live_owner[0],
        }

    target_slot = resolved_root / "versions" / selected
    spawn_fn = (
        spawner
        if spawner is not None
        else (
            lambda r, s, a: spawn_watch_cache_slot(
                root=r, slot=s, watch_args=a, agent_worktrees_home=agent_worktrees_home,
            )
        )
    )
    wait_fn = ready_waiter if ready_waiter is not None else wait_for_child_ready

    def _do_handoff() -> dict[str, Any] | None:
        fresh_owner = _marker_is_live_owner(
            read_watch_cache_marker(resolved_root, key),
            root=resolved_root,
            key=key,
            expected_version=selected,
            expected_source_home=agent_worktrees_home,
            exclude_pid=self_pid,
            is_alive_fn=is_alive_fn,
            start_time_fn=start_time_fn,
        )
        if fresh_owner is not None:
            return {
                "action": "superseded",
                "from_version": running_version,
                "to_version": selected,
                "replacement_pid": fresh_owner[0],
            }
        try:
            new_pid = spawn_fn(resolved_root, target_slot, watch_args)
        except Exception as exc:  # noqa: BLE001
            raise WatchCacheCutoverError(f"watch-cache spawn for {selected} failed: {exc}") from exc
        if type(new_pid) is not int or new_pid <= 0 or not is_alive_fn(new_pid):
            raise WatchCacheCutoverError(f"watch-cache replacement for {selected} did not stay alive")
        child_birth = start_time_fn(new_pid)
        if not child_birth:
            raise WatchCacheCutoverError(f"could not capture birth identity for replacement pid {new_pid}")
        if slot_supports_ready_fn(target_slot):
            ready = wait_fn(
                resolved_root,
                key,
                expected_pid=new_pid,
                expected_version=selected,
                expected_start_time=child_birth,
                expected_source_home=agent_worktrees_home,
                timeout_s=ready_timeout_s,
                is_alive_fn=is_alive_fn,
                start_time_fn=start_time_fn,
            )
            if not ready:
                _terminate_pid_if_identity(new_pid, expected_start_time=child_birth, start_time_fn=start_time_fn)
                raise WatchCacheCutoverError(
                    f"watch-cache replacement pid {new_pid} for {selected} did not publish ready acknowledgement"
                )
        else:
            # Compatibility path for rollback to a pre-marker slot: verify the replacement
            # stays alive with its original birth identity across a short stabilization window.
            sleep_fn(min(0.25, max(0.01, ready_timeout_s)))
            if not is_alive_fn(new_pid) or start_time_fn(new_pid) != child_birth:
                raise WatchCacheCutoverError(
                    f"legacy watch-cache replacement pid {new_pid} for {selected} exited during startup"
                )
            record_watch_cache_marker(
                resolved_root,
                key,
                pid=new_pid,
                version=selected,
                watch_args=watch_args,
                out_path=resolved_out,
                agent_worktrees_home=agent_worktrees_home,
                start_time=child_birth,
                ready=True,
            )
        return {
            "action": "cutover",
            "from_version": running_version,
            "to_version": selected,
            "replacement_pid": new_pid,
        }

    return _with_cutover_lock(resolved_root, key, _do_handoff)


def cutover_watch_caches_after_update(
    *,
    root: Path,
    slot: Path,
    process_lister: Callable[
        [],
        Sequence[
            tuple[int, str]
            | tuple[int, str, str | None, Path | None]
            | tuple[int, str, str | None, Path | None, Mapping[str, Any] | Path | tuple[str, Path] | None]
        ],
    ] | None = None,
    spawner: Callable[..., int | None] | None = None,
    terminator: Callable[[int, str | None], bool] | None = None,
    is_alive_fn: Callable[[int], bool] = pid_is_alive,
    start_time_fn: Callable[[int], str | None] = process_birth_identity,
    ready_waiter: Callable[..., bool] | None = None,
    ready_timeout_s: float = DEFAULT_READY_TIMEOUT_S,
    env_reader: Callable[[int], Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Restart any running ``watch-cache`` processes pinned to older slots under *root*."""
    from .self_install import current_version

    resolved_root = mux_daemon_process.selected_root(root)
    target_version = slot.name
    if process_lister is None:
        versions_dir = resolved_root / "versions"
        has_other_slots = versions_dir.is_dir() and any(
            d.is_dir() and d.name != target_version for d in versions_dir.iterdir()
        )
        if not has_other_slots and not _state_dir(resolved_root).is_dir():
            return {"outcome": "noop", "reason": "no-older-slots", "cutovers": []}
    lister = process_lister if process_lister is not None else _list_watch_cache_processes
    pre_sel = current_version(resolved_root)
    activating_from = pre_sel if pre_sel and pre_sel != target_version else None

    def _spawn_with_source(r: Path, s: Path, a: Sequence[str], aw_home: str) -> int | None:
        if spawner is None:
            return spawn_watch_cache_slot(
                root=r, slot=s, watch_args=a, activating_from=activating_from, agent_worktrees_home=aw_home,
            )
        try:
            return spawner(r, s, a, aw_home)
        except TypeError:
            return spawner(r, s, a)

    term_fn = (
        terminator
        if terminator is not None
        else (lambda pid, birth: _terminate_pid_if_identity(pid, expected_start_time=birth, start_time_fn=start_time_fn))
    )
    wait_fn = ready_waiter if ready_waiter is not None else wait_for_child_ready

    stale_groups: dict[str, dict[str, Any]] = {}
    live_on_target: dict[str, tuple[int, str | None, str]] = {}
    skipped_unresolvable: list[dict[str, Any]] = []

    for entry in lister():
        env_override_provided = False
        proc_env_override: Mapping[str, Any] | Path | tuple[str, Path] | None = None
        if len(entry) == 2:
            pid, cmdline = entry
            proc_birth = start_time_fn(pid)
            proc_cwd: Path | None = None
        elif len(entry) == 4:
            pid, cmdline, proc_birth, proc_cwd = entry
        else:
            pid, cmdline, proc_birth, proc_cwd, proc_env_override = entry
            env_override_provided = True
        if pid == os.getpid():
            continue
        proc_ver = extract_slot_version_from_cmdline(cmdline, root=resolved_root)
        if not proc_ver:
            continue
        parsed = parse_watch_cache_cmdline(cmdline)
        if parsed is None:
            continue
        project, raw_out, raw_args = parsed
        resolved_out, resolved_aw, skip_reason = _resolve_incumbent_bindings(
            project,
            raw_out,
            root=resolved_root,
            pid=pid,
            birth=proc_birth,
            cwd=proc_cwd,
            env_override=proc_env_override,
            env_override_provided=env_override_provided,
            env_reader=env_reader,
        )
        if skip_reason is not None or resolved_out is None or resolved_aw is None:
            skipped_unresolvable.append({"pid": pid, "project": project, "reason": skip_reason or "unresolvable"})
            continue
        watch_args = _with_explicit_out_arg(raw_args, resolved_out)
        key = watch_cache_key(project, resolved_out)
        if proc_ver == target_version:
            live_on_target[key] = (pid, proc_birth, resolved_aw)
            continue
        existing = stale_groups.get(key)
        if existing is not None and existing["agent_worktrees_home"] != resolved_aw:
            skipped_unresolvable.append({"pid": pid, "project": project, "reason": "conflicting-source-binding"})
            continue
        grp = stale_groups.setdefault(
            key,
            {
                "project": project,
                "out_path": resolved_out,
                "agent_worktrees_home": resolved_aw,
                "watch_args": watch_args,
                "stale_procs": [],
                "from_versions": set(),
            },
        )
        grp["stale_procs"].append((pid, proc_birth))
        grp["from_versions"].add(proc_ver)

    if not stale_groups:
        return {
            "outcome": "noop",
            "reason": "no-stale-watch-cache",
            "cutovers": [],
            **({"skipped": skipped_unresolvable} if skipped_unresolvable else {}),
        }

    cutovers: list[dict[str, Any]] = []
    for key, grp in stale_groups.items():
        def _run_group(
            k: str = key,
            g: Mapping[str, Any] = grp,
        ) -> dict[str, Any]:
            expected_aw = str(g["agent_worktrees_home"])
            replacement_pid: int | None = None
            census = live_on_target.get(k)
            if census is not None:
                c_pid, c_birth, c_aw = census
                if c_aw == expected_aw and c_birth and is_alive_fn(c_pid) and start_time_fn(c_pid) == c_birth:
                    if wait_fn(
                        resolved_root,
                        k,
                        expected_pid=c_pid,
                        expected_version=target_version,
                        expected_start_time=c_birth,
                        expected_source_home=expected_aw,
                        timeout_s=ready_timeout_s,
                        is_alive_fn=is_alive_fn,
                        start_time_fn=start_time_fn,
                    ):
                        replacement_pid = c_pid
                    elif is_alive_fn(c_pid) and start_time_fn(c_pid) == c_birth:
                        return {
                            "project": g["project"],
                            "action": "error",
                            "reason": "census-replacement-unready",
                            "retired_pids": [],
                        }
            if replacement_pid is None:
                owner = _marker_is_live_owner(
                    read_watch_cache_marker(resolved_root, k),
                    root=resolved_root,
                    key=k,
                    expected_version=target_version,
                    expected_source_home=expected_aw,
                    is_alive_fn=is_alive_fn,
                    start_time_fn=start_time_fn,
                )
                if owner is not None:
                    replacement_pid = owner[0]
            spawned = False
            if replacement_pid is None:
                try:
                    candidate_pid = _spawn_with_source(resolved_root, slot, g["watch_args"], expected_aw)
                except Exception as exc:  # noqa: BLE001
                    return {
                        "project": g["project"],
                        "action": "error",
                        "reason": f"{type(exc).__name__}: {exc}",
                        "retired_pids": [],
                    }
                if type(candidate_pid) is not int or candidate_pid <= 0 or not is_alive_fn(candidate_pid):
                    return {
                        "project": g["project"],
                        "action": "error",
                        "reason": "replacement-not-live",
                        "retired_pids": [],
                    }
                child_birth = start_time_fn(candidate_pid)
                if not child_birth:
                    return {
                        "project": g["project"],
                        "action": "error",
                        "reason": "replacement-identity-unavailable",
                        "retired_pids": [],
                    }
                ready = wait_fn(
                    resolved_root,
                    k,
                    expected_pid=candidate_pid,
                    expected_version=target_version,
                    expected_start_time=child_birth,
                    expected_source_home=expected_aw,
                    timeout_s=ready_timeout_s,
                    is_alive_fn=is_alive_fn,
                    start_time_fn=start_time_fn,
                )
                if not ready:
                    term_fn(candidate_pid, child_birth)
                    return {
                        "project": g["project"],
                        "action": "error",
                        "reason": "replacement-startup-unconfirmed",
                        "retired_pids": [],
                    }
                replacement_pid = candidate_pid
                spawned = True
            retired: list[int] = []
            seen_pids: set[int] = set()
            for old_pid, old_birth in sorted(g["stale_procs"], key=lambda pair: pair[0], reverse=True):
                if old_pid in seen_pids or old_pid == replacement_pid:
                    continue
                seen_pids.add(old_pid)
                if old_birth and term_fn(old_pid, old_birth):
                    retired.append(old_pid)
            return {
                "project": g["project"],
                "action": "cutover" if spawned else "retired-stale",
                "from_versions": sorted(g["from_versions"]),
                "to_version": target_version,
                "replacement_pid": replacement_pid,
                "retired_pids": retired,
            }

        res = _with_cutover_lock(resolved_root, key, _run_group)
        if res is None:
            res = {"project": grp["project"], "action": "skipped", "reason": "cutover-lock-busy"}
        cutovers.append(res)

    any_err = any(c.get("action") == "error" for c in cutovers)
    return {
        "outcome": "partial" if any_err else "cutover",
        "target_version": target_version,
        "cutovers": cutovers,
        **({"skipped": skipped_unresolvable} if skipped_unresolvable else {}),
    }
