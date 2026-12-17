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

import ctypes
import hashlib
import json
import logging
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs, spawn_daemon
from agent_procutil.daemon_instances import DaemonInstanceSpec
from zdd import diagnostics

from . import mux_daemon_process
from .mux_file_lock import _try_lock_file_once, _unlock_file

logger = logging.getLogger(__name__)

_WIN_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WIN_STILL_ACTIVE = 259
_WIN_ERROR_INVALID_PARAMETER = 87

DEFAULT_UPGRADE_CHECK_INTERVAL_S = 15.0
DEFAULT_READY_TIMEOUT_S = 5.0
DEFAULT_READY_POLL_S = 0.1
_WATCH_CACHE_STATE_DIRNAME = "watch-cache"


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


def pid_is_alive(pid: int) -> bool:
    """Cross-platform best-effort liveness check (no subprocesses, no console windows)."""
    if type(pid) is not int or pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(_WIN_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return ctypes.get_last_error() != _WIN_ERROR_INVALID_PARAMETER
            try:
                exit_code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return bool(exit_code.value == _WIN_STILL_ACTIVE)
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def process_birth_identity(pid: int) -> str | None:
    """Return an OS process-birth token for *pid*, or ``None`` if unavailable."""
    if type(pid) is not int or pid <= 0:
        return None
    try:
        birth = diagnostics.process_start_time(pid)
    except Exception:  # noqa: BLE001
        return None
    return str(birth) if isinstance(birth, str) and birth.strip() else None


def _terminate_pid_if_identity(
    pid: int,
    *,
    expected_start_time: str | None,
    start_time_fn: Callable[[int], str | None] = process_birth_identity,
) -> bool:
    """Terminate *pid* only when its live OS birth identity matches *expected_start_time*."""
    if type(pid) is not int or pid <= 0 or pid == os.getpid():
        return False
    if not expected_start_time or not expected_start_time.strip():
        return False
    live_birth = start_time_fn(pid)
    if live_birth is None or live_birth != expected_start_time:
        return False
    try:
        result = diagnostics.terminate_pid_if_identity(pid, expected_start_time, exit_timeout=5.0)
    except Exception:  # noqa: BLE001
        return False
    return all(
        result.get(key) is True for key in ("killed", "identity_verified", "exit_confirmed")
    )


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
        payload = {
            "pid": int(pid),
            "start_time": str(birth),
            "version": str(version),
            "root": str(resolved_root),
            "key": str(key),
            "ready": bool(ready),
            "args": list(watch_args),
            "recorded_at": time.time(),
        }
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


def build_watch_cache_args(
    *,
    project: str,
    out_path: Path | None = None,
    interval_s: float = 5.0,
    auto_open: bool = False,
    include_remote: bool = False,
    close_cooldown_s: float = 300.0,
) -> list[str]:
    """Build normalized CLI arguments after ``terminal watch-cache``."""
    argv: list[str] = ["--project", project]
    if out_path is not None:
        argv.extend(["--out", str(out_path)])
    if interval_s != 5.0:
        argv.extend(["--interval", f"{interval_s:g}"])
    if auto_open:
        argv.append("--auto-open")
    if include_remote:
        argv.append("--include-remote")
    if close_cooldown_s != 300.0:
        argv.extend(["--close-cooldown", f"{close_cooldown_s:g}"])
    return argv


def _strip_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'"}:
        return token[1:-1]
    return token


def parse_watch_cache_cmdline(cmdline: str) -> tuple[str, Path | None, list[str]] | None:
    """Extract ``(project, out_path, watch_args)`` from a resident ``watch-cache`` command line.

    Returns ``None`` for non-matching processes, one-shot ``--once`` invocations,
    or malformed/incomplete commands missing ``--project``.
    """
    if not cmdline or "watch-cache" not in cmdline or "worktree_manager" not in cmdline:
        return None
    try:
        tokens = [_strip_quotes(t) for t in shlex.split(cmdline, posix=(os.name != "nt"))]
    except ValueError:
        return None
    idx = -1
    for i in range(len(tokens) - 1):
        if tokens[i] == "terminal" and tokens[i + 1] == "watch-cache":
            idx = i + 2
            break
    if idx < 0:
        return None
    tail = tokens[idx:]
    project: str | None = None
    out_path: Path | None = None
    interval_s = 5.0
    auto_open = False
    include_remote = False
    close_cooldown_s = 300.0
    i = 0
    while i < len(tail):
        tok = tail[i]
        if tok == "--once":
            return None
        if tok in {"--auto-open"}:
            auto_open = True
            i += 1
        elif tok in {"--include-remote"}:
            include_remote = True
            i += 1
        elif tok in {"--json"}:
            i += 1
        elif tok == "--project" and i + 1 < len(tail):
            project = tail[i + 1].strip()
            i += 2
        elif tok.startswith("--project="):
            project = tok.split("=", 1)[1].strip()
            i += 1
        elif tok == "--out" and i + 1 < len(tail):
            out_path = Path(tail[i + 1]).expanduser()
            i += 2
        elif tok.startswith("--out="):
            out_path = Path(tok.split("=", 1)[1]).expanduser()
            i += 1
        elif tok == "--interval" and i + 1 < len(tail):
            try:
                interval_s = float(tail[i + 1])
            except ValueError:
                return None
            i += 2
        elif tok.startswith("--interval="):
            try:
                interval_s = float(tok.split("=", 1)[1])
            except ValueError:
                return None
            i += 1
        elif tok == "--close-cooldown" and i + 1 < len(tail):
            try:
                close_cooldown_s = float(tail[i + 1])
            except ValueError:
                return None
            i += 2
        elif tok.startswith("--close-cooldown="):
            try:
                close_cooldown_s = float(tok.split("=", 1)[1])
            except ValueError:
                return None
            i += 1
        else:
            # Skip unknown option conservatively only if it's a known flag-with-value we don't forward;
            # reject unrecognised flags so we never drop required caller semantics silently.
            return None
    if not project:
        return None
    args = build_watch_cache_args(
        project=project,
        out_path=out_path,
        interval_s=interval_s,
        auto_open=auto_open,
        include_remote=include_remote,
        close_cooldown_s=close_cooldown_s,
    )
    return project, out_path, args


def extract_slot_version_from_cmdline(cmdline: str, *, root: Path) -> str | None:
    """Return the version directory name under ``root/versions/`` referenced by *cmdline*, or ``None``."""
    versions_dir = (root.expanduser().resolve() / "versions")
    versions_norm = os.path.normcase(os.path.abspath(str(versions_dir)))
    if not versions_norm.endswith(os.sep):
        versions_norm += os.sep
    try:
        tokens = [_strip_quotes(t) for t in shlex.split(cmdline, posix=(os.name != "nt"))]
    except ValueError:
        tokens = cmdline.split()
    for raw_tok in tokens:
        cleaned = raw_tok
        if cleaned.startswith("\\\\?\\"):
            cleaned = cleaned[4:]
        if not cleaned:
            continue
        norm_tok = os.path.normcase(cleaned.replace("/", os.sep))
        if norm_tok.startswith(versions_norm):
            remainder = cleaned[len(versions_norm):]
            ver = remainder.split(os.sep, 1)[0].split("/", 1)[0].strip()
            if ver:
                return ver
    return None


def _resolve_out_path(out_path: Path | None, *, cwd: Path | None) -> tuple[Path | None, bool]:
    """Resolve *out_path* to an absolute path using *cwd*; returns ``(path, resolvable)``."""
    if out_path is None:
        return None, True
    expanded = out_path.expanduser()
    if expanded.is_absolute():
        return expanded.resolve(), True
    if cwd is None:
        return None, False
    return (cwd / expanded).resolve(), True


def _list_watch_cache_processes() -> list[tuple[int, str, str | None, Path | None]]:
    """Return ``(pid, cmdline, start_time, cwd)`` tuples for live ``watch-cache`` processes."""
    results: list[tuple[int, str, str | None, Path | None]] = []
    if sys.platform == "win32":
        script = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.CommandLine -and $_.CommandLine -like '*worktree_manager*' "
            "-and $_.CommandLine -like '*watch-cache*' } | "
            "ForEach-Object { @{ pid = [int]$_.ProcessId; cmd = [string]$_.CommandLine } } | "
            "ConvertTo-Json -Compress"
        )
        try:
            proc = subprocess.run(  # noqa: S603
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, timeout=15, check=False, **no_window_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            return []
        raw = (proc.stdout or "").strip()
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
        items = [parsed] if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
        for item in items:
            if isinstance(item, dict) and type(item.get("pid")) is int and isinstance(item.get("cmd"), str):
                pid = item["pid"]
                results.append((pid, item["cmd"], process_birth_identity(pid), None))
        return results

    proc_root = Path("/proc")
    if proc_root.is_dir():
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                raw_bytes = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            parts = [p.decode("utf-8", errors="replace") for p in raw_bytes.split(b"\0") if p]
            if not parts:
                continue
            cmdline = " ".join(shlex.quote(p) for p in parts)
            if "worktree_manager" in cmdline and "watch-cache" in cmdline:
                pid = int(entry.name)
                try:
                    proc_cwd: Path | None = (entry / "cwd").resolve(strict=True)
                except OSError:
                    proc_cwd = None
                results.append((pid, cmdline, process_birth_identity(pid), proc_cwd))
        return results

    try:
        proc = subprocess.run(  # noqa: S603
            ["ps", "-eo", "pid=,args="],
            capture_output=True, text=True, timeout=10, check=False, **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    for line in (proc.stdout or "").splitlines():
        stripped = line.strip()
        if not stripped or "worktree_manager" not in stripped or "watch-cache" not in stripped:
            continue
        pid_s, _, cmd = stripped.partition(" ")
        if pid_s.isdigit() and cmd.strip():
            pid = int(pid_s)
            results.append((pid, cmd.strip(), process_birth_identity(pid), None))
    return results


def spawn_watch_cache_slot(
    *,
    root: Path,
    slot: Path,
    watch_args: Sequence[str],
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
    for name in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"):
        env.pop(name, None)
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
    version_reader: Callable[[Path], str | None] | None = None,
    spawner: Callable[[Path, Path, Sequence[str]], int | None] | None = None,
    is_alive_fn: Callable[[int], bool] = pid_is_alive,
    start_time_fn: Callable[[int], str | None] = process_birth_identity,
    ready_waiter: Callable[..., bool] | None = None,
    ready_timeout_s: float = DEFAULT_READY_TIMEOUT_S,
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

    # Yield immediately if a verified ready replacement on the selected version already superseded us.
    live_owner = _marker_is_live_owner(
        read_watch_cache_marker(resolved_root, key),
        root=resolved_root,
        key=key,
        expected_version=selected if selected and selected != running_version else None,
        exclude_pid=self_pid,
        is_alive_fn=is_alive_fn,
        start_time_fn=start_time_fn,
    )
    if live_owner is not None and live_owner[1] != running_version:
        return {
            "action": "superseded",
            "from_version": running_version,
            "to_version": live_owner[1],
            "replacement_pid": live_owner[0],
        }

    if not selected or selected == running_version:
        return None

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
    process_lister: Callable[[], Sequence[tuple[int, str] | tuple[int, str, str | None, Path | None]]] | None = None,
    spawner: Callable[[Path, Path, Sequence[str]], int | None] | None = None,
    terminator: Callable[[int, str | None], bool] | None = None,
    is_alive_fn: Callable[[int], bool] = pid_is_alive,
    start_time_fn: Callable[[int], str | None] = process_birth_identity,
    ready_waiter: Callable[..., bool] | None = None,
    ready_timeout_s: float = DEFAULT_READY_TIMEOUT_S,
) -> dict[str, Any]:
    """Restart any running ``watch-cache`` processes pinned to older slots under *root*."""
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
    spawn_fn = (
        spawner
        if spawner is not None
        else (lambda r, s, a: spawn_watch_cache_slot(root=r, slot=s, watch_args=a))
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
        if len(entry) == 2:
            pid, cmdline = entry
            proc_birth = start_time_fn(pid)
            proc_cwd: Path | None = None
        else:
            pid, cmdline, proc_birth, proc_cwd = entry
        if pid == os.getpid():
            continue
        proc_ver = extract_slot_version_from_cmdline(cmdline, root=resolved_root)
        if not proc_ver:
            continue
        parsed = parse_watch_cache_cmdline(cmdline)
        if parsed is None:
            continue
        project, raw_out, raw_args = parsed
        resolved_out, resolvable = _resolve_out_path(raw_out, cwd=proc_cwd)
        if not resolvable:
            skipped_unresolvable.append({"pid": pid, "project": project, "reason": "unresolvable-relative-out"})
            continue
        if resolved_out is not None and raw_out is not None and resolved_out != raw_out:
            # Replace the relative --out argument with its resolved absolute path.
            watch_args: list[str] = []
            idx = 0
            while idx < len(raw_args):
                if raw_args[idx] == "--out" and idx + 1 < len(raw_args):
                    watch_args.extend(["--out", str(resolved_out)])
                    idx += 2
                else:
                    watch_args.append(raw_args[idx])
                    idx += 1
        else:
            watch_args = list(raw_args)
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
                    replacement_pid = c_pid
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
