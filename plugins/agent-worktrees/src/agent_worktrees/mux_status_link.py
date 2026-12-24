"""Resident client for Worktree Manager's ``mux-status-v1`` sink.

`agent-worktrees` remains the sole status-data authority, but once a live mux
session is Manager-owned the resident monitor stops writing ``set-option``
itself and instead hands the already-rendered option payload to Worktree
Manager's mux companion daemon. This module owns only that small loopback JSON
client seam; it deliberately does not import ``worktree_manager`` in-process.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from agent_procutil import no_window_kwargs, owned_process, spawn_sync_in_kill_on_close_job
from work_coalescing_singleton import client as wcs_client
from zdd import routing

from . import control_plane_providers

if TYPE_CHECKING:
    from .mux_link import ManagedMuxCache

KIND = "mux-status-v1"
REQUEST_DEADLINE_S = 5.0
_ROUTING_DIRNAME = "mux-daemon-routing"
_TOKEN_FILENAME = "mux-daemon.token"
_startup_after: dict[tuple[tuple[str, ...], str], float] = {}
_startup_lock = threading.Lock()
_now = time.monotonic
_ManagerSelection = tuple[Path, control_plane_providers._ControlPlaneProviderManifest | None, str]
_scan_selection: ContextVar[list[_ManagerSelection] | None] = ContextVar("mux_manager_scan_selection", default=None)
_serving_selection: tuple[float, tuple[object, ...], _ManagerSelection] | None = None
_SERVING_SELECTION_TTL = 15.0


class _WorktreeIdResolver(Protocol):
    def __call__(self, path: str, /, *, project: str) -> str: ...


def _absolute_install_root(root: Path) -> bool:
    return root.is_absolute() and root != Path(root.anchor)


def _selected_manager(
    root: Path,
) -> tuple[control_plane_providers._ControlPlaneProviderManifest | None, str]:
    from . import manager_launch_cli

    manifest, diagnostic = manager_launch_cli._control_plane_provider_selection(
        directory=control_plane_providers._machine_control_plane_providers_dir(),
        allow_unavailable_application=True,
    )
    if (
        manifest is None and diagnostic == "Selected control-plane provider 'worktree-manager' is not registered."
        and not control_plane_providers._application_layout_selected() and _manager_endpoint(root) is not None
    ):
        return None, ""
    if manifest is not None and manifest.provider != "worktree-manager":
        return None, "selected-provider-does-not-own-manager-mux"
    if not diagnostic and (
        not _absolute_install_root(root)
        or manifest is not None and not manifest.binding_unavailable and not Path(manifest.command[0]).is_absolute()
    ):
        return None, "selected-manager-identity-unavailable"
    if manifest is not None and not manifest.layout_bound:
        registered = Path(manifest.provider_root)
        if not _absolute_install_root(registered):
            return None, "selected-manager-identity-unavailable"
        try:
            if registered.resolve() != root.resolve():
                return None, "selected-manager-root-conflict"
        except (OSError, RuntimeError, ValueError):
            return None, "selected-manager-identity-unavailable"
    return manifest, diagnostic


def _default_root() -> Path:
    return control_plane_providers._registered_manager_root()


def _bound_profile_endpoint(root: Path, manifest: control_plane_providers._ControlPlaneProviderManifest) -> Path:
    from .manager_launcher_ownership import require_application_binstub

    layout = control_plane_providers._manager_layout_root()
    if layout == root or not (
        manifest.layout_bound and manifest.binding_unavailable
        and control_plane_providers._application_layout_selected()
        and control_plane_providers._binstub_ignores_application_pin(root)
    ):
        return root
    try:
        require_application_binstub(control_plane_providers._application_binstub_path(), (layout,))
    except (OSError, ValueError):
        return root
    return layout if _manager_endpoint(layout) is not None else root


@contextmanager
def manager_mux_scan() -> Iterator[None]:
    token = _scan_selection.set([])
    try:
        yield
    finally:
        _scan_selection.reset(token)


def _selection_stamp(root: Path) -> tuple[object, ...] | None:
    directory = control_plane_providers._machine_control_plane_providers_dir()
    layout = control_plane_providers._manager_layout_root()
    launcher = control_plane_providers._application_binstub_path()
    entries: list[object] = [
        root, layout, directory, os.environ.get("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER"),
    ]
    try:
        for path in (directory, root / "current-version", layout / "current-version", launcher,
                     *sorted(directory.glob("*.json"))):
            try:
                info = path.lstat()
            except FileNotFoundError:
                entries.append((path, None))
                continue
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                return None
            entries.append((path, info.st_dev, info.st_ino, info.st_mode, info.st_size,
                            info.st_mtime_ns, info.st_ctime_ns))
    except OSError:
        return None
    return tuple(entries)


def _mux_selection() -> _ManagerSelection:
    global _serving_selection
    cached = _scan_selection.get()
    if cached:
        return cached[0]
    root = _default_root()
    stamp = (_selection_stamp(root)
             if cached is not None and control_plane_providers._application_layout_selected() else None)
    recent = _serving_selection
    now = _now()
    if stamp is not None and recent is not None and now < recent[0] and stamp == recent[1]:
        result = recent[2]
    else:
        manifest, diagnostic = _selected_manager(root)
        if manifest is not None and not diagnostic and (bound := _bound_profile_endpoint(root, manifest)) != root:
            # The live endpoint does not authorize starting a different Manager.
            root, manifest = bound, None
        result = (root, manifest, diagnostic)
        if stamp is not None:
            _serving_selection = (
                (now + _SERVING_SELECTION_TTL, stamp, result)
                if manifest is not None and manifest.layout_bound and not manifest.binding_unavailable and not diagnostic
                else None
            )
    if cached is not None:
        cached.append(result)
    return result


def lock_path(root: Path | None = None) -> Path:
    return (root if root is not None else _default_root()) / "mux-daemon.lock"


def routing_dir(root: Path | None = None) -> Path:
    return (root if root is not None else _default_root()) / _ROUTING_DIRNAME


def control_token_path(root: Path | None = None) -> Path:
    return (root if root is not None else _default_root()) / _TOKEN_FILENAME


def load_control_token(root: Path | None = None) -> str | None:
    path = control_token_path(root)
    try:
        token = path.read_text(encoding="utf-8").strip()
        if token:
            return token
    except OSError:
        pass
    return None


def read_lock_data(path: Path | None = None) -> dict[str, Any] | None:
    target = path if path is not None else lock_path()
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def endpoint_from_rendezvous(data: dict[str, Any] | None) -> tuple[str, int, str] | None:
    if not isinstance(data, dict):
        return None
    endpoint = data.get("manager_mux_endpoint")
    token = data.get("manager_mux_token")
    if not isinstance(endpoint, str) or not isinstance(token, str) or not token:
        return None
    host, _, port_s = endpoint.partition(":")
    if not host or not port_s:
        return None
    try:
        port = int(port_s)
    except ValueError:
        return None
    if not 0 < port < 65536:
        return None
    return host, port, token


def status_push_key(payload: dict[str, Any]) -> str:
    project = payload.get("project")
    worktree_id = payload.get("worktree_id")
    rendered_at = payload.get("rendered_at")
    values = payload.get("values")
    if not isinstance(project, str) or not project:
        raise ValueError("mux-status-v1 payload missing 'project'")
    if not isinstance(worktree_id, str) or not worktree_id:
        raise ValueError("mux-status-v1 payload missing 'worktree_id'")
    if not isinstance(rendered_at, str) or not rendered_at:
        raise ValueError("mux-status-v1 payload missing 'rendered_at'")
    if not isinstance(values, dict):
        raise ValueError("mux-status-v1 payload missing 'values'")
    values_digest = json.dumps(values, sort_keys=True, separators=(",", ":"))
    fence = json.dumps(
        {field: payload[field] for field in (
            "mapping_revision", "mux_session", "session_incarnation",
        ) if field in payload},
        sort_keys=True, separators=(",", ":"),
    )
    return (
        f"{len(project)}:{project}:{len(worktree_id)}:{worktree_id}:"
        f"{rendered_at}:{values_digest}:{fence}"
    )


def push_status_via_daemon(
    payload: dict[str, Any],
    *,
    lock_data: dict[str, Any] | None = None,
    request_deadline_s: float = REQUEST_DEADLINE_S,
) -> dict[str, Any]:
    root, _, diagnostic = _mux_selection()
    if diagnostic:
        return {"applied": False, "reason": diagnostic}
    return _push_via_daemon(
        KIND, status_push_key(payload), payload,
        root=root, lock_data=lock_data, request_deadline_s=request_deadline_s,
    )


def push_discovery_via_daemon(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Start only an already-selected Manager, on positive attributable demand."""
    root, manifest, diagnostic = _mux_selection()
    if diagnostic:
        return {"applied": False, "reason": diagnostic}
    if (
        manifest is None and _manager_endpoint(root) is None
        and not lock_path(root).exists() and not control_token_path(root).exists()
    ):
        try:
            (root / "current-version").lstat()
        except FileNotFoundError:
            pass
        except OSError:
            return {"applied": False, "reason": "selected-manager-identity-unavailable"}
        else:
            return {"applied": False, "reason": "selected-manager-registration-unavailable"}
        return None
    if manifest is not None and not manifest.binding_unavailable and not _endpoint_available(root):
        if not (
            isinstance(payload.get("attached_clients"), int)
            and not isinstance(payload["attached_clients"], bool)
            and payload["attached_clients"] > 0
            and all(isinstance(payload.get(field), str) and payload[field] for field in (
                "project", "worktree_id", "worktree_path", "mux_session", "session_incarnation",
            ))
            and payload["mux_session"] == "wt-" + payload["worktree_id"].replace(".", "_")
        ):
            return {"applied": False, "reason": "no-attributable-connected-demand"}
        live, diagnostic = _selected_manager(root)
        if diagnostic or live != manifest or _default_root() != root:
            return {"applied": False, "reason": diagnostic or "selected-manager-binding-changed"}
        startup = _ensure_selected_manager(manifest, root)
        if not startup["applied"]:
            return startup
    key = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    result = _push_via_daemon("mux-discover-v1", key, payload, root=root, request_deadline_s=2.0)
    if not result.get("applied") and not result.get("reason"):
        return {"applied": False, "reason": "manager-discovery-rejected"}
    return result


def _manager_endpoint(
    root: Path, lock_data: dict[str, Any] | None = None,
) -> tuple[str, int, str] | None:
    if not _absolute_install_root(root):
        return None
    route = routing.read_active_endpoint(routing_dir(root))
    token = load_control_token(root)
    if route is not None and token is not None:
        return route.client_host, route.port, token
    return endpoint_from_rendezvous(
        lock_data if lock_data is not None else read_lock_data(lock_path(root))
    )


def _endpoint_available(root: Path) -> bool:
    endpoint = _manager_endpoint(root)
    if endpoint is None:
        return False
    host, port, token = endpoint
    client_id = wcs_client.new_client_id()
    try:
        wcs_client.subscribe(host, port, token, client_id, timeout=1.0)
        return True
    except wcs_client.DaemonUnavailable:
        return False
    finally:
        wcs_client.release(host, port, token, client_id, timeout=1.0)


def _invoke_manager_ensure(
    manifest: control_plane_providers._ControlPlaneProviderManifest, root: Path,
) -> bool:
    from . import manager_launch_cli

    env = manager_launch_cli._launch_probe_env()
    env["WORKTREE_MANAGER_ROOT"] = str(root)
    env["WORKTREE_MANAGER_ENGINE_ARGV"] = json.dumps(
        manager_launch_cli._agent_worktrees_launch_command(None),
    )
    posix = sys.platform != "win32"
    if posix:
        owned_process._require_posix_execution_support()
    argv = [*manifest.command, "mux-daemon", "ensure"]
    spawn_kwargs: dict[str, Any] = {**no_window_kwargs()}
    if posix:
        spawn_kwargs["start_new_session"] = True
    proc, job = spawn_sync_in_kill_on_close_job(
        argv, require_job=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        cwd=str(root), env=env, **spawn_kwargs,
    )
    try:
        if posix:
            owned_process._communicate_unreaped(
                proc, input_text=None, deadline=_now() + 10.0, argv=argv, timeout=10.0,
            )
        else:
            proc.wait(timeout=10.0)
    finally:
        if posix:
            owned_process._retire_posix_group(proc)
        elif job is not None:
            job.close()
        elif proc.poll() is None:
            proc.kill()
        exit_code = proc.wait(timeout=5.0)
    return exit_code == 0


def _ensure_selected_manager(
    manifest: control_plane_providers._ControlPlaneProviderManifest, root: Path,
) -> dict[str, Any]:
    key = (manifest.command, str(root))
    with _startup_lock:
        if _now() < _startup_after.get(key, 0.0):
            return {"applied": False, "reason": "manager-startup-deferred"}
        _startup_after[key] = float("inf")
    try:
        try:
            started = _invoke_manager_ensure(manifest, root)
        except (OSError, subprocess.TimeoutExpired, RuntimeError):
            started = False
        return {"applied": True} if started else {"applied": False, "reason": "manager-startup-failed"}
    finally:
        with _startup_lock:
            _startup_after[key] = _now() + 20.0


def _push_via_daemon(
    kind: str,
    key: str,
    payload: dict[str, Any],
    *,
    root: Path | None = None,
    lock_data: dict[str, Any] | None = None,
    request_deadline_s: float = REQUEST_DEADLINE_S,
) -> dict[str, Any]:
    endpoint = _manager_endpoint(root if root is not None else _default_root(), lock_data)
    if endpoint is None:
        return {"applied": False, "reason": "daemon-unavailable"}
    host, port, token = endpoint
    client_id = wcs_client.new_client_id()
    try:
        return wcs_client.request(
            host,
            port,
            token,
            kind=kind,
            key=key,
            payload=payload,
            request_deadline_s=request_deadline_s,
            client_id=client_id,
        )
    except wcs_client.DaemonUnavailable:
        return {"applied": False, "reason": "daemon-unavailable"}
    finally:
        wcs_client.release(host, port, token, client_id, timeout=request_deadline_s)


def publish_managed_session_status(
    *,
    managed_mux_cache: ManagedMuxCache | None,
    project: str | None,
    path: str,
    session_name: str,
    worktree_id: str | None = None,
    values: dict[str, str],
    published: dict[tuple[str, str], str] | None,
    prefix: str,
    token: str,
    resolve_worktree_id: _WorktreeIdResolver,
    before_publish: Callable[[], None] | None = None,
    request_deadline_s: float = REQUEST_DEADLINE_S,
) -> dict[str, bool] | None:
    if managed_mux_cache is None or not project:
        return None
    resolved_worktree_id = worktree_id
    if not resolved_worktree_id:
        try:
            resolved_worktree_id = resolve_worktree_id(path, project=project)
        except Exception:
            return None
    if not resolved_worktree_id:
        return None
    entry = managed_mux_cache.get(project, resolved_worktree_id)
    if not (
        entry
        and entry.get("live")
        and entry.get("mux_session") == session_name
    ):
        return None
    changed_values = {
        option: value
        for option, value in values.items()
        if published is None or published.get((session_name, option)) != value
    }
    if not changed_values:
        return {"handled": True, "applied": True, "context_published": False}
    if before_publish is not None:
        before_publish()
    result = push_status_via_daemon(
        {
            "project": project,
            "worktree_id": resolved_worktree_id,
            "values": changed_values,
            "rendered_at": datetime.now(timezone.utc).isoformat(),
            "monitor_generation": f"{prefix}:{token}",
            "mapping_revision": entry["mapping_revision"],
            "mux_session": entry["mux_session"],
            "session_incarnation": entry.get("session_incarnation") or "",
        },
        request_deadline_s=request_deadline_s,
    )
    if result.get("applied") and published is not None:
        for option, value in changed_values.items():
            published[(session_name, option)] = value
    return {
        "handled": True,
        "applied": bool(result.get("applied")),
        "context_published": bool(result.get("applied")) and "@aw_ctx" in changed_values,
    }
