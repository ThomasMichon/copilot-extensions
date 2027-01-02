"""Start the selected generation and independently retire its central predecessor."""
from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
import importlib.util
import logging
import os
from pathlib import Path
import socket
import sys
import time
from types import ModuleType
from typing import Any

from fastapi import FastAPI

from zdd import diagnostics, routing
from zdd.routing import Endpoint

from .serving_reconcile import ServingReconcileError

log = logging.getLogger("agent-bridge")
# Fresh Windows .venv slots can exceed 90s under heavy concurrent CPU load when
# importing FastAPI/uvicorn and publishing active.json; 150s covers cold Windows
# startup while staying cleanly inside the declared 360s start callback budget.
_POSIX_SOURCE_START_TIMEOUT_S = 90.0
_WINDOWS_SOURCE_START_TIMEOUT_S = 150.0


def default_source_start_timeout() -> float:
    """Return the platform source-start readiness budget inside the start callback cap."""
    return (
        _WINDOWS_SOURCE_START_TIMEOUT_S
        if sys.platform == "win32"
        else _POSIX_SOURCE_START_TIMEOUT_S
    )


DEFAULT_SOURCE_START_TIMEOUT_S = default_source_start_timeout()
_ENSURE_LOCK_RENEW_INTERVAL_S = 5.0


def _renew_ensure_lock(core: ModuleType, fd: int) -> None:
    """Refresh the single-flight lock mtime while the holder awaits startup."""
    lock_path = getattr(core, "_ENSURE_LOCK", None)
    if not isinstance(lock_path, (str, os.PathLike)):
        return
    try:
        if Path(lock_path).read_text(encoding="utf-8").strip() != str(os.getpid()):
            return
        if os.utime in getattr(os, "supports_fd", ()):
            if os.path.samestat(os.fstat(fd), os.stat(lock_path)):
                os.utime(fd, None)
            return
        os.utime(lock_path, None)
    except OSError:
        pass


async def complete_source_start(
    app: FastAPI, published: asyncio.Event, initial_recovery_task: asyncio.Task[Any] | None,
) -> None:
    """Publish a ready frontend, then bound central retirement and adopt resources."""
    from . import __version__, lifecycle_hooks
    from .app import _retire_previous_daemon
    from .app_lifecycle import settled_thread_call
    from .app_supersession import exact_end_reattach_options
    from .config import config_dir
    from .db import Database
    from .elevated import is_subdaemon
    from .install_paths import install_dir
    from .relay_recovery import adopt_relay_after_exit, mark_relay_pending
    from .retirement_store import bind_runtime_retirement_store
    from .routing_state import (
        ForwardedRouteRefused,
        skip_forwarded_daemon_start,
    )
    from .runtime_version import record_startup_version

    server = app.state.uvicorn_server
    try:
        while not getattr(app.state, "shutting_down", False) and not server.should_exit:
            _check_selection(install_dir(), __version__)
            if app.state.ready and server.started:
                break
            await asyncio.sleep(.1)
        else:
            return
        mark_relay_pending(app)
        if isinstance(db := getattr(app.state, "db", None), Database):
            await settled_thread_call(bind_runtime_retirement_store, db, app.state.bound_port, app.state.session_manager)
        current, previous = await settled_thread_call(
            _publish_selected_route,
            install_dir(),
            config_dir(),
            bind=app.state.config.bind,
            port=app.state.bound_port,
            pid=os.getpid(),
            version=__version__,
            source_retirement_db=Path(app.state.config.db_path).expanduser(),
        )
        if not is_subdaemon():
            await settled_thread_call(
                record_startup_version, app.state.session_manager,
                published=current, stage=False, write_without_generation=True,
            )
        app.state.lifecycle_started = lifecycle_hooks.record_start(
            config_dir(), __version__, app.state.bound_port,
        )
        app.state.cold_recovery_ready = previous is None
        app.state.cold_predecessor = previous
        reattach_options = exact_end_reattach_options(app, app.state.session_manager, current)
        app.state.source_exact_end_reattach_options = reattach_options
        published.set()
        if previous is not None:
            await _retire_previous_daemon(
                app, previous, current, initial_recovery_task=initial_recovery_task,
            )
        table = await settled_thread_call(routing.read_table, config_dir())
        if not isinstance(table, dict) or table.get("active") != current.to_dict():
            return
        if app.state.cold_recovery_ready:
            await adopt_relay_after_exit(app)
        if previous is not None:
            if app.state.cold_recovery_ready and not app.state.shutting_down:
                try:
                    await app.state.session_manager.reattach_session_hosts(
                        recover_cold=False, recover_exact_ends=True, **reattach_options,
                    )
                except Exception:
                    log.warning("Post-retirement Session Host reattach deferred", exc_info=True)
    except asyncio.CancelledError:
        raise
    except ForwardedRouteRefused as exc:
        skip_forwarded_daemon_start(app, exc)
    except Exception:
        app.state.readiness_error = "source startup failed"
        log.exception("Selected source startup failed; stopping this candidate")
        server.should_exit = True


def _core() -> ModuleType:
    from . import __main__ as core

    return core


def _check_selection(root: Path, version: str) -> None:
    try:
        selected = (root / "current-version").read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError) as exc:
        raise ServingReconcileError("selected source runtime marker is unavailable") from exc
    if selected != version:
        raise ServingReconcileError("executing source runtime is no longer selected")


@contextmanager
def _publication_lease_for(root: Path) -> Iterator[None]:
    """Serialize route publication with installer selector rollback when leases exist."""
    slot = Path(sys.prefix).parent if Path(sys.prefix).name == ".venv" else Path(sys.prefix)
    candidates = (
        slot / "runtime" / "versioned_runtime_leases.py",
        slot / ".runtime-bootstrap" / "versioned_runtime_leases.py",
        root / "scripts" / "versioned_runtime_leases.py",
    )
    leases_path = next((path for path in candidates if path.is_file()), None)
    if leases_path is None:
        yield
        return
    spec = importlib.util.spec_from_file_location("_bridge_source_start_leases", leases_path)
    if spec is None or spec.loader is None:
        yield
        return
    leases = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(leases)
    with leases._publication_lease(root):
        yield


def _executing_slot_version(root: Path, fallback: str) -> str:
    """Return this process's physical ``versions/<slot>`` name under *root*, or *fallback*."""
    slot = Path(sys.prefix).parent if Path(sys.prefix).name == ".venv" else Path(sys.prefix)
    if slot.parent.name == "versions":
        try:
            if slot.parent.parent.samefile(root):
                return slot.name
        except OSError:
            pass
    return fallback


def _normalized_ordinary_version(value: str) -> str:
    """Normalize PEP 440 prerelease separators while keeping local suffixes exact."""
    import re

    base, plus, local = value.strip().partition("+")
    normalized = re.sub(r"[-_](?=(?:dev|post)\d+$)", ".", base, flags=re.IGNORECASE)
    normalized = re.sub(r"[-_.](?=(?:rc|a|b)\d+$)", "", normalized, flags=re.IGNORECASE).lower()
    return f"{normalized}+{local}" if plus else normalized


def _usable_slot_python(root: Path, name: str) -> Path | None:
    import json

    if not name or "/" in name or "\\" in name or name in (".", "..") or Path(name).name != name:
        return None
    slot = Path(sys.prefix).parent if Path(sys.prefix).name == ".venv" else Path(sys.prefix)
    for candidate in (
        slot / "runtime" / "versioned_runtime.py",
        slot / ".runtime-bootstrap" / "versioned_runtime.py",
        root / "scripts" / "versioned_runtime.py",
    ):
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location("_bridge_versioned_runtime_check", candidate)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                try:
                    py = mod.slot_python(root, name)
                    return py if mod.is_complete(root, name) and isinstance(py, Path) and py.is_file() else None
                except OSError:
                    return None
    target = root / "versions" / name
    marker = target / ".install-complete.json"
    rel_py = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    if not target.is_dir() or not marker.is_file():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version") == name:
            return next((p for p in (target / ".venv" / rel_py, target / rel_py) if p.is_file()), None)
    except (OSError, UnicodeError, ValueError):
        pass
    return None


def _slot_is_usable(root: Path, name: str) -> bool:
    return _usable_slot_python(root, name) is not None


def _effective_ordinary_selection(root: Path) -> str | None:
    selector_path = root / "current-version"
    selected = ""
    if selector_path.is_file():
        try:
            selected = selector_path.read_text(encoding="utf-8-sig").strip()
        except (OSError, UnicodeError) as exc:
            raise ServingReconcileError("selected runtime marker is unavailable") from exc
    versions_dir = root / "versions"
    lkg_path = root / "last-known-good"
    if (
        versions_dir.is_dir()
        and (not selected or not _slot_is_usable(root, selected))
        and lkg_path.is_file()
    ):
        try:
            lkg = lkg_path.read_text(encoding="utf-8-sig").strip()
        except (OSError, UnicodeError):
            lkg = ""
        if lkg and _slot_is_usable(root, lkg):
            return lkg
    return selected or None


def resolve_selected_slot_python(root: Path, *, fallback: str | None = None) -> str:
    """Return the usable selected slot's Python or the caller's interpreter."""
    try:
        selected = _effective_ordinary_selection(root)
    except ServingReconcileError:
        selected = None
    python = _usable_slot_python(root, selected) if selected else None
    return str(python) if python is not None else fallback or sys.executable


def _ordinary_selection_skew(root: Path, version: str) -> str | None:
    effective = _effective_ordinary_selection(root)
    if effective is None:
        return None
    running = _executing_slot_version(root, version)
    if running != effective and _normalized_ordinary_version(running) != _normalized_ordinary_version(effective):
        return effective
    return None


def _check_ordinary_selection(root: Path, version: str) -> None:
    """Validate running slot against canonical selection (including LKG fallback)."""
    if _ordinary_selection_skew(root, version) is not None:
        raise ServingReconcileError("executing runtime is no longer selected")


def _publish_selected_route(
    root: Path,
    cfg_dir: Path,
    *,
    bind: str,
    port: int,
    pid: int,
    version: str,
    source_retirement_db: Path,
    require_selector: bool = True,
) -> tuple[Endpoint, Endpoint | None]:
    """Verify selection and publish ``active.json`` under the root publication lease."""
    from .db_end_retirement import source_retirement_admission
    from .routing_state import publish_daemon_route_unless_forwarded

    with _publication_lease_for(root):
        if require_selector:
            _check_selection(root, version)
        else:
            _check_ordinary_selection(root, version)
        with source_retirement_admission(source_retirement_db) as held:
            return publish_daemon_route_unless_forwarded(
                cfg_dir, bind=bind, port=port, pid=pid, version=version, source_retirement_held=held,
                source_retirement_db=source_retirement_db,
            )


def _selected_endpoint(core: ModuleType, version: str) -> Endpoint | None:
    endpoint: Endpoint | None = core._active_endpoint()
    if (
        endpoint is None or endpoint.version != version
        or type(endpoint.pid) is not int or endpoint.pid <= 0
        or not endpoint.process_start_time
        or diagnostics.process_start_time(endpoint.pid) != endpoint.process_start_time
    ):
        return None
    return endpoint


def _healthy_selected(
    core: ModuleType, version: str, *, pid: int | None = None, port: int | None = None,
) -> tuple[Endpoint, dict[str, Any]] | None:
    endpoint = _selected_endpoint(core, version)
    if endpoint is None or endpoint.pid is None or (
        pid is not None and endpoint.pid != pid
        or port is not None and endpoint.port != port
    ):
        return None
    body = _healthy_endpoint(core, endpoint)
    return (endpoint, body) if body is not None else None


def _healthy_endpoint(
    core: ModuleType, endpoint: Endpoint, *, timeout: float | None = None,
) -> dict[str, Any] | None:
    if endpoint.pid is None:
        return None
    if timeout is None:
        body = core._service_health_on_port(endpoint.port, host=endpoint.client_host)
    else:
        body = core._service_health_on_port(endpoint.port, host=endpoint.client_host, timeout=timeout)
    slot = body.get("slot") if isinstance(body, dict) else None
    if (
        isinstance(body, dict)
        and body.get("version") == endpoint.version
        and body.get("ready") is True
        and body.get("draining") is not True
        and isinstance(slot, dict) and slot.get("pid") == endpoint.pid
        and slot.get("role") == "active" and slot.get("active") == endpoint.to_dict()
        and core._active_endpoint() == endpoint
        and diagnostics.process_start_time(endpoint.pid) == endpoint.process_start_time
    ):
        return body
    return None


def _route_published_for_candidate(
    core: ModuleType,
    version: str,
    pid: int | None,
    *,
    baseline_table: dict[str, Any] | None = None,
    check_baseline: bool = False,
) -> bool:
    """True when the routing table names this candidate or changed since launch."""
    from .config import config_dir

    try:
        endpoint: Endpoint | None = core._active_endpoint()
    except Exception:
        return True
    if endpoint is not None and (
        endpoint.version == version or (pid is not None and endpoint.pid == pid)
    ):
        return True
    try:
        table = routing.read_table(config_dir(), strict=True)
    except Exception:
        return True
    if isinstance(table, dict):
        for key in ("active", "previous"):
            entry = table.get(key)
            if isinstance(entry, dict) and (
                entry.get("version") == version or (pid is not None and entry.get("pid") == pid)
            ):
                return True
    if check_baseline and table != baseline_table:
        return True
    return False


STARTUP_ROLLED_BACK_EXIT_CODE = 78


def start_selected_source(
    *, timeout: float | None = None, selection_root: Path | None = None,
    selection_version: str | None = None,
    definite_exit_holder: list[int] | None = None,
) -> bool:
    from . import __version__
    from .config import config_dir, load_config
    from .install_paths import install_dir
    from .relay_recovery import relay_degraded_reason, wait_for_relay

    core = _core()
    root = selection_root or install_dir()
    selected = selection_version or __version__
    _check_selection(root, selected)
    if core._active_endpoint_is_forward():
        return False
    effective_timeout = default_source_start_timeout() if timeout is None else timeout
    started = time.monotonic()
    deadline = started + effective_timeout

    def verify_relay(
        observed: tuple[Endpoint, dict[str, Any]], *, lock_fd: int | None = None,
    ) -> bool:
        endpoint, health = observed
        reason = relay_degraded_reason(health)
        if reason is not None:
            last_renew = time.monotonic()

            def read_health(timeout: float) -> dict[str, Any] | None:
                nonlocal last_renew
                now = time.monotonic()
                if lock_fd is not None and now - last_renew >= _ENSURE_LOCK_RENEW_INTERVAL_S:
                    _renew_ensure_lock(core, lock_fd)
                    last_renew = now
                _check_selection(root, selected)
                return _healthy_endpoint(core, endpoint, timeout=timeout)

            reason = wait_for_relay(
                reason, read_health, deadline=min(deadline, last_renew + 15.0),
            )
        if reason is None:
            return True
        print(f"agent-bridge: selected source is serving with degraded credential relay ({reason})",
              file=sys.stderr)
        return False

    if (observed := _healthy_selected(core, __version__)) is not None:
        return verify_relay(observed)

    def wait(
        *,
        pid: int | None = None,
        port: int | None = None,
        handle: Any = None,
        lock_fd: int | None = None,
        baseline_table: dict[str, Any] | None = None,
        baseline_valid: bool = False,
    ) -> bool:
        poll = getattr(handle, "poll", None)
        last_renew = started
        while (now := time.monotonic()) < deadline:
            if lock_fd is not None and now - last_renew >= _ENSURE_LOCK_RENEW_INTERVAL_S:
                _renew_ensure_lock(core, lock_fd)
                last_renew = now
            _check_selection(root, selected)
            if core._active_endpoint_is_forward():
                return False
            if (observed := _healthy_selected(core, __version__, pid=pid, port=port)) is not None:
                return verify_relay(observed, lock_fd=lock_fd)
            exit_code = poll() if callable(poll) else None
            if exit_code is not None:
                if (observed := _healthy_selected(core, __version__, pid=pid, port=port)) is not None:
                    return verify_relay(observed, lock_fd=lock_fd)
                elapsed = max(0.0, time.monotonic() - started)
                print(
                    "agent-bridge: selected source generation exited before becoming ready "
                    f"(pid={pid}, port={port}, exit_code={exit_code}, elapsed={elapsed:.1f}s)",
                    file=sys.stderr,
                )
                if (
                    definite_exit_holder is not None
                    and pid is not None
                    and baseline_valid
                    and not _route_published_for_candidate(
                        core, __version__, pid,
                        baseline_table=baseline_table, check_baseline=True,
                    )
                ):
                    definite_exit_holder.append(exit_code)
                return False
            time.sleep(0.25)
        exit_code = poll() if callable(poll) else None
        elapsed = max(0.0, time.monotonic() - started)
        print(
            "agent-bridge: selected source generation did not become ready within "
            f"{effective_timeout:.1f}s (pid={pid}, port={port}, elapsed={elapsed:.1f}s, "
            f"child_exit_code={exit_code})",
            file=sys.stderr,
        )
        return False

    config_dir()
    fd = core._acquire_ensure_lock()
    if fd is None:
        return wait()
    try:
        _check_selection(root, selected)
        if core._active_endpoint_is_forward():
            return False
        if (observed := _healthy_selected(core, __version__)) is not None:
            return verify_relay(observed, lock_fd=fd)
        if _selected_endpoint(core, __version__) is not None:
            return wait(lock_fd=fd)
        cfg = load_config()
        with socket.socket(socket.AF_INET6 if ":" in cfg.bind else socket.AF_INET) as probe:
            probe.bind((cfg.bind or "0.0.0.0", 0))
            port = probe.getsockname()[1]
        _check_selection(root, selected)
        try:
            baseline_table = routing.read_table(config_dir(), strict=True)
            baseline_valid = True
        except Exception:
            baseline_table = None
            baseline_valid = False
        handle = core._launch_bridge_daemon(
            [*core._daemon_launch_argv(), "--port", str(port)],
            display="agent-bridge selected source generation", contained_last_resort=False,
        )
        return wait(
            pid=handle.pid, port=port, handle=handle, lock_fd=fd,
            baseline_table=baseline_table, baseline_valid=baseline_valid,
        )
    finally:
        core._release_ensure_lock(fd)


def start_installed_slot(*, definite_exit_holder: list[int] | None = None) -> bool:
    if os.environ.get("AGENT_BRIDGE_NO_ENSURE") == "1":
        return True
    from importlib.metadata import version

    from agent_procutil._daemon_instance_identity import runtime_slot_paths

    from .install_paths import install_dir
    from .source_build import effective_runtime_version

    prefix = Path(sys.prefix)
    layout = runtime_slot_paths(prefix)
    if layout is None or not Path(__file__).resolve().is_relative_to(prefix.resolve()):
        raise ServingReconcileError("Bridge callback must execute from its installed slot")
    core = _core()
    root = Path(layout[2])
    try:
        same_root = install_dir().samefile(root)
    except OSError as exc:
        raise ServingReconcileError("Bridge callback installation root differs from its slot") from exc
    if not same_root:
        raise ServingReconcileError("Bridge callback installation root differs from its slot")
    package = version("agent-bridge")
    reported = effective_runtime_version(package, prefix=prefix, module_path=Path(__file__))
    normalized_package = package.lower().replace("-", ".").replace("_", ".")
    normalized_slot = layout[0].lower().replace("-", ".").replace("_", ".")
    if reported != layout[0] and normalized_package != normalized_slot:
        raise ServingReconcileError("Bridge callback package and slot generation differ")
    if core._active_endpoint_is_forward():
        return True
    return start_selected_source(
        selection_root=root, selection_version=layout[0],
        definite_exit_holder=definite_exit_holder,
    )


def start_installed_slot_exit_code() -> int:
    definite_exit: list[int] = []
    if start_installed_slot(definite_exit_holder=definite_exit):
        return 0
    return STARTUP_ROLLED_BACK_EXIT_CODE if definite_exit else 1
