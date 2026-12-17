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
            is_alive_fn=is_alive_fn,
            start_time_fn=start_time_fn,
        )
        if owner is not None and owner[0] == expected_pid and owner[2] == expected_start_time:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        sleep_fn(min(step, remaining))


def _marker_out_path_for_pid(root: Path, pid: int, birth: str | None) -> Path | None:
    """Look up an explicit recorded ``out_path`` from any marker owned by ``(pid, birth)``."""
    sdir = _state_dir(root)
    if not sdir.is_dir():
        return None
    for candidate in sdir.glob("*.json"):
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("pid") != pid:
            continue
        if birth is not None and data.get("start_time") != birth:
            continue
        recorded = data.get("out_path")
        if isinstance(recorded, str) and recorded.strip():
            return Path(recorded).expanduser().resolve()
    return None


def _canonical_default_cache_path(project: str, *, var_kind: str, base_dir: Path) -> Path:
    """Reconstruct ``default_title_cache_path`` without consulting the installer's ``os.environ``."""
    safe_project = project.strip()
    if var_kind == "wm_home":
        return (base_dir.expanduser().resolve() / "terminal-bridge-cache" / f"{safe_project}.json").resolve()
    return (base_dir.expanduser().resolve() / ".worktree-manager" / "terminal-bridge-cache" / f"{safe_project}.json").resolve()


def _resolve_effective_out_path(
    project: str,
    raw_out: Path | None,
    *,
    root: Path,
    pid: int,
    birth: str | None,
    cwd: Path | None,
    env_home: Path | tuple[str, Path] | None = None,
    env_home_provided: bool = False,
    env_reader: Callable[[int], tuple[str | None, Path | None, bool]] | None = None,
) -> tuple[Path | None, bool]:
    """Resolve the concrete cache file path for a discovered ``watch-cache`` process."""
    from .terminal_bridge_cache import default_title_cache_path

    if raw_out is not None:
        return _resolve_out_path(raw_out, cwd=cwd)
    recorded = _marker_out_path_for_pid(root, pid, birth)
    if recorded is not None:
        return recorded, True
    if env_home_provided:
        if isinstance(env_home, tuple):
            kind, path = env_home
            return _canonical_default_cache_path(project, var_kind=kind, base_dir=path), True
        if env_home is not None:
            return _canonical_default_cache_path(project, var_kind="home", base_dir=env_home), True
        return default_title_cache_path(project).expanduser().resolve(), True
    reader = env_reader if env_reader is not None else _read_proc_environ_home
    var_kind, proc_path, readable = reader(pid)
    if not readable or var_kind is None or proc_path is None:
        return None, False
    return _canonical_default_cache_path(project, var_kind=var_kind, base_dir=proc_path), True


def spawn_watch_cache_slot(
    *,
    root: Path,
    slot: Path,
    watch_args: Sequence[str],
    activating_from: str | None = None,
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
        else (lambda r, s, a: spawn_watch_cache_slot(root=r, slot=s, watch_args=a))
    )
    wait_fn = ready_waiter if ready_waiter is not None else wait_for_child_ready

    def _do_handoff() -> dict[str, Any] | None:
        fresh_owner = _marker_is_live_owner(
            read_watch_cache_marker(resolved_root, key),
            root=resolved_root,
            key=key,
            expected_version=selected,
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
            | tuple[int, str, str | None, Path | None, Path | tuple[str, Path] | None]
        ],
    ] | None = None,
    spawner: Callable[[Path, Path, Sequence[str]], int | None] | None = None,
    terminator: Callable[[int, str | None], bool] | None = None,
    is_alive_fn: Callable[[int], bool] = pid_is_alive,
    start_time_fn: Callable[[int], str | None] = process_birth_identity,
    ready_waiter: Callable[..., bool] | None = None,
    ready_timeout_s: float = DEFAULT_READY_TIMEOUT_S,
    env_reader: Callable[[int], tuple[str | None, Path | None, bool]] | None = None,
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
    spawn_fn = (
        spawner
        if spawner is not None
        else (lambda r, s, a: spawn_watch_cache_slot(root=r, slot=s, watch_args=a, activating_from=activating_from))
    )
    term_fn = (
        terminator
        if terminator is not None
        else (lambda pid, birth: _terminate_pid_if_identity(pid, expected_start_time=birth, start_time_fn=start_time_fn))
    )
    wait_fn = ready_waiter if ready_waiter is not None else wait_for_child_ready

    stale_groups: dict[str, dict[str, Any]] = {}
    live_on_target: dict[str, tuple[int, str | None]] = {}
    skipped_unresolvable: list[dict[str, Any]] = []

    for entry in lister():
        env_home_provided = False
        proc_env_home: Path | tuple[str, Path] | None = None
        if len(entry) == 2:
            pid, cmdline = entry
            proc_birth = start_time_fn(pid)
            proc_cwd: Path | None = None
        elif len(entry) == 4:
            pid, cmdline, proc_birth, proc_cwd = entry
        else:
            pid, cmdline, proc_birth, proc_cwd, proc_env_home = entry
            env_home_provided = True
        if pid == os.getpid():
            continue
        proc_ver = extract_slot_version_from_cmdline(cmdline, root=resolved_root)
        if not proc_ver:
            continue
        parsed = parse_watch_cache_cmdline(cmdline)
        if parsed is None:
            continue
        project, raw_out, raw_args = parsed
        resolved_out, resolvable = _resolve_effective_out_path(
            project,
            raw_out,
            root=resolved_root,
            pid=pid,
            birth=proc_birth,
            cwd=proc_cwd,
            env_home=proc_env_home,
            env_home_provided=env_home_provided,
            env_reader=env_reader,
        )
        if not resolvable or resolved_out is None:
            reason = "unresolvable-relative-out" if raw_out is not None else "unresolvable-cache-destination"
            skipped_unresolvable.append({"pid": pid, "project": project, "reason": reason})
            continue
        watch_args = _with_explicit_out_arg(raw_args, resolved_out)
        key = watch_cache_key(project, resolved_out)
        if proc_ver == target_version:
            live_on_target[key] = (pid, proc_birth)
            continue
        grp = stale_groups.setdefault(
            key,
            {
                "project": project,
                "out_path": resolved_out,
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
            replacement_pid: int | None = None
            census = live_on_target.get(k)
            if census is not None:
                c_pid, c_birth = census
                if c_birth and is_alive_fn(c_pid) and start_time_fn(c_pid) == c_birth:
                    if wait_fn(
                        resolved_root,
                        k,
                        expected_pid=c_pid,
                        expected_version=target_version,
                        expected_start_time=c_birth,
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
                    is_alive_fn=is_alive_fn,
                    start_time_fn=start_time_fn,
                )
                if owner is not None:
                    replacement_pid = owner[0]
            spawned = False
            if replacement_pid is None:
                try:
                    candidate_pid = spawn_fn(resolved_root, slot, g["watch_args"])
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
