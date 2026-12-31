"""Physical-generation selection and owner-authenticated MCP self-retirement."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any


ADVERTISED_ROOT_ENV = "AGENT_MCP_ADVERTISED_RUNTIME_ROOT"
_advertised_roots: dict[Path, str] = {}


def same_directory(first: Path, second: Path) -> bool:
    """Plain and ``\\\\?\\`` extended spellings name the same installation root."""
    # A relative spelling would match through the process CWD; never accept it.
    if not (first.is_absolute() and second.is_absolute()):
        return False
    try:
        return first.resolve() == second.resolve() or os.path.samefile(first, second)
    except (OSError, RuntimeError, ValueError):
        return False


def _capture_advertised_root(physical: Path) -> None:
    """Bind an authenticated incumbent-compatible spelling without altering physical custody."""
    requested = os.environ.pop(ADVERTISED_ROOT_ENV, None)
    if isinstance(requested, str) and requested and same_directory(Path(requested), physical):
        _advertised_roots[physical] = requested
    else:
        _advertised_roots.pop(physical, None)


def advertised_runtime_root(server: Any) -> str | None:
    """Return the advertised installation identity separately from the physical path."""
    runtime_root = getattr(server, "_runtime_root", None)
    if runtime_root is None:
        return None
    root_path = Path(runtime_root)
    advertised = _advertised_roots.get(root_path)
    if advertised is not None and same_directory(Path(advertised), root_path):
        return advertised
    return str(runtime_root)


def installed_generation(version: str | None) -> tuple[Path | None, str | None]:
    """Resolve the installed selector root without confusing it with MCP data."""
    from agent_procutil._daemon_instance_identity import runtime_slot_paths

    from .source_build import is_source_build_version

    layout = runtime_slot_paths(Path(sys.prefix))
    if layout is not None and layout[0] == version and is_source_build_version(version):
        physical = Path(layout[2])
        _capture_advertised_root(physical)
        return physical, version
    if layout is not None and Path(sys.prefix).name == ".venv":
        from .cutover import ControlError, _installed_slot

        try:
            installed = _installed_slot(require_selected=False)
        except ControlError:
            pass
        else:
            physical = Path(installed[2])
            _capture_advertised_root(physical)
            return physical, installed[0]
    os.environ.pop(ADVERTISED_ROOT_ENV, None)
    return None, version


def generation_selected(server: Any) -> bool:
    """Refuse an unselected physical generation before resident startup."""
    if server._runtime_root is None:
        return True
    try:
        selected: str = (server._runtime_root / "current-version").read_text(
            encoding="utf-8-sig",
        ).strip()
    except (OSError, UnicodeError):
        return False
    return bool(selected == server._version)


def control_ping_reply(server: Any) -> dict[str, Any]:
    return {
        "ok": True, "pong": True, "draining": server._draining,
        "attached": server._attached, "sessions": server.pool.size,
        "pid": os.getpid(), "version": server._version,
        "runtime_root": advertised_runtime_root(server),
        "data_socket": str(server.socket_path),
        "ready": server._server is not None and server._server.is_serving()
        and not server._closing and not server._draining,
    }


@contextlib.contextmanager
def startup_transaction(server: Any) -> Iterator[bool]:
    """Serialize fixed-handle startup with the existing application cutover owner."""
    if server._runtime_root is None or server._passive:
        yield generation_selected(server)
        return
    from zdd import CutoverLock, CutoverLockedError

    with contextlib.ExitStack() as transaction:
        try:
            transaction.enter_context(CutoverLock(server.socket_path.parent))
        except CutoverLockedError:
            yield False
        else:
            yield generation_selected(server)


def publish_control_route(server: Any, *, bind: str, port: int) -> Any:
    from zdd import routing

    if server._runtime_root is not None:
        return routing.publish_active_with_previous_guarded(
            server._config_dir(), bind=bind, port=port,
            pid=os.getpid(), version=server._version, demote_existing=True,
            require_expected_active=False,
            refuse_current=lambda _raw: (
                None if generation_selected(server)
                else "MCP startup slot is not the selected generation"
            ),
        )
    return routing.publish_active(
        server._config_dir(), bind=bind, port=port,
        pid=os.getpid(), version=server._version, demote_existing=True,
    )


def data_handle_matches(fixed: Path, data_socket: Path) -> bool:
    """Observe the committed fixed handle without changing its owner."""
    from . import serve

    if data_socket.parent != fixed.parent:
        return False
    try:
        if serve._HAS_AF_UNIX:
            if fixed == data_socket:
                return fixed.is_socket()
            return fixed.is_symlink() and fixed.resolve(strict=True) == data_socket.resolve(
                strict=True,
            )
        incoming = serve._read_endpoint(data_socket)
        return bool(
            incoming and isinstance(incoming.get("token"), str) and incoming["token"]
            and serve._read_endpoint(fixed) == incoming
        )
    except (OSError, RuntimeError):
        return False


def _owner_reply(fixed: Path, endpoint: Any) -> dict[str, Any] | None:
    """Read installation identity only from the authenticated live native owner."""
    from zdd.diagnostics import process_start_time

    from . import serve
    from .cutover import control_request

    if (
        endpoint is None or not endpoint.pid
        or not endpoint.process_start_time or endpoint.client_host not in {"127.0.0.1", "::1"}
        or process_start_time(endpoint.pid) != endpoint.process_start_time
    ):
        return None
    try:
        token = serve._control_token_path(fixed.parent, endpoint.pid).read_text(
            encoding="utf-8",
        ).strip()
        reply = control_request(
            endpoint.client_host, endpoint.port, token, {"op": "ping"}, timeout=0.25,
        )
        if not (
            reply.get("ok") is True and reply.get("pong") is True
            and reply.get("pid") == endpoint.pid and reply.get("version") == endpoint.version
        ):
            return None
        return reply
    except (OSError, ValueError, KeyError, TypeError):
        return None


def installation_matches(reply: Any, root: Path) -> bool:
    identity = reply.get("runtime_root") if isinstance(reply, dict) else None
    return isinstance(identity, str) and same_directory(Path(identity), root)


def require_installation_owner(fixed: Path, endpoint: Any, root: Path) -> dict[str, Any]:
    from .cutover import ControlError

    reply = _owner_reply(fixed, endpoint)
    if reply is None or not installation_matches(reply, root):
        raise ControlError("MCP serving installation identity is unavailable or foreign")
    return reply


def incumbent_owner(
    fixed: Path, previous: Any, physical_version: str, *, runtime_root: Path, deadline: float,
) -> tuple[dict[str, Any] | None, str | None]:
    """Authenticate any live incumbent once; return ``(reusable, advertised_root)``."""
    from zdd.diagnostics import process_start_time

    if (
        previous is None or previous.pid is None
        or process_start_time(previous.pid) != previous.process_start_time
    ):
        return None, None
    reply = require_installation_owner(fixed, previous, runtime_root)
    advertised = reply.get("runtime_root")
    incumbent_root = advertised if isinstance(advertised, str) else None
    reusable = ready_owner(
        fixed, previous, physical_version, runtime_root=runtime_root, deadline=deadline,
        owner_reply=reply,
    )
    return reusable, incumbent_root


def ready_owner(
    fixed: Path, endpoint: Any, version: str, *, runtime_root: Path, deadline: float,
    owner_reply: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Qualify the exact installation, native generation and authenticated handle."""
    from zdd import routing
    from zdd.diagnostics import process_start_time

    from .cutover import source_data_owner

    if endpoint is None or process_start_time(endpoint.pid) != endpoint.process_start_time:
        return None
    reply = (
        owner_reply if owner_reply is not None
        else require_installation_owner(fixed, endpoint, runtime_root)
    )
    if (
        endpoint.version != version
        or reply.get("ready") is not True or reply.get("draining")
    ):
        return None
    try:
        data_socket = Path(reply["data_socket"])

        def refuse_current(_raw: dict[str, Any] | None) -> str | None:
            if (
                process_start_time(endpoint.pid) != endpoint.process_start_time
                or not data_handle_matches(fixed, data_socket)
                or source_data_owner(fixed) != endpoint.pid
            ):
                return "MCP ready data owner changed during qualification"
            return None

        routing.validate_active(
            fixed.parent, endpoint, refuse_current=refuse_current, lock_deadline=deadline,
        )
        return {
            "ok": True, "pid": endpoint.pid, "version": version,
            "data_socket": str(data_socket), "runtime_root": str(runtime_root),
        }
    except (OSError, ValueError, KeyError, TypeError, routing.ActivePublicationRefused):
        return None


def recover_publication(
    layout: tuple[Any, ...], fixed: Path, data_socket: Path, handle: tuple[Any, ...],
    previous: Any, incoming: Any, process: Any, *, deadline: float,
) -> dict[str, Any] | None:
    """Restore only an uncommitted owned route; retain ambiguous or committed owners."""
    from zdd import routing
    from zdd.diagnostics import process_start_time

    from .cutover import ControlError, _require_selected, source_data_owner, source_handle_state

    current_table = routing.read_table(fixed.parent, strict=True) or {}
    current = routing.Endpoint.from_dict(current_table.get("active", {}))
    if data_handle_matches(fixed, data_socket):
        if current == incoming:
            result = ready_owner(
                fixed, incoming, incoming.version,
                runtime_root=Path(layout[2]), deadline=deadline,
            )
            _require_selected(layout)
            if result is not None and Path(result["data_socket"]) == data_socket:
                return result
        raise ControlError("MCP data publication committed; exact incoming readiness is unconfirmed")
    if source_handle_state(fixed) != handle:
        raise ControlError("MCP data publication is ambiguous; candidate and newer ownership retained")
    if current != incoming:
        if current == previous:
            return None
        raise ControlError("MCP active ownership changed; candidate and newer ownership retained")

    def refuse_restore(_raw: dict[str, Any] | None) -> str | None:
        _require_selected(layout)
        if source_handle_state(fixed) != handle:
            return "MCP data handle changed before publication recovery"
        if process.poll() is None and process_start_time(process.pid) != incoming.process_start_time:
            return "MCP incoming native identity changed before publication recovery"
        owner = source_data_owner(fixed)
        if owner is not None and (
            previous is None or owner != previous.pid
            or process_start_time(owner) != previous.process_start_time
        ):
            return "MCP previous data listener has unknown or foreign ownership"
        return None

    if previous is None:
        routing.withdraw_active_guarded(
            fixed.parent, expected_active=incoming, refuse_current=refuse_restore,
            lock_deadline=deadline,
        )
    else:
        routing.publish_active_with_previous_guarded(
            fixed.parent, bind=previous.bind, port=previous.port, pid=previous.pid,
            version=previous.version, process_start_time=previous.process_start_time,
            expected_active=incoming, refuse_current=refuse_restore, lock_deadline=deadline,
        )
    return None


def ready_replacement(server: Any) -> bool:
    """Observe the selected ready native owner and its committed data handle."""
    if server._runtime_root is None:
        return False
    from zdd import routing
    from zdd.diagnostics import process_start_time

    from . import serve
    from .cutover import ControlError, control_request, source_fixed_socket

    try:
        selected = (server._runtime_root / "current-version").read_text(
            encoding="utf-8-sig",
        ).strip()
        table = routing.read_table(server._config_dir(), strict=True)
        endpoint = routing.Endpoint.from_dict(table.get("active", {})) if table else None
        if (
            endpoint is None or not endpoint.pid or endpoint.pid == os.getpid()
            or endpoint.version != selected or not endpoint.process_start_time
            or process_start_time(endpoint.pid) != endpoint.process_start_time
            or endpoint.client_host not in {"127.0.0.1", "::1"}
        ):
            return False
        token = serve._control_token_path(server._config_dir(), endpoint.pid).read_text(
            encoding="utf-8",
        ).strip()
        reply = control_request(
            endpoint.client_host, endpoint.port, token, {"op": "ping"}, timeout=0.25,
        )
        if not (
            reply.get("ok") is True and reply.get("pong") is True
            and reply.get("ready") is True
            and not reply.get("draining") and reply.get("pid") == endpoint.pid
            and reply.get("version") == selected
            and installation_matches(reply, server._runtime_root)
        ):
            return False
        data_socket = Path(reply["data_socket"])
        if data_socket.parent != server.socket_path.parent:
            return False
        fixed = source_fixed_socket()
        if serve._HAS_AF_UNIX:
            data_ready = fixed.is_symlink() and fixed.resolve() == data_socket.resolve()
        else:
            incoming = serve._read_endpoint(data_socket)
            data_ready = incoming is not None and serve._read_endpoint(fixed) == incoming
        current = routing.read_table(server._config_dir(), strict=True)
        return bool(
            data_ready and current
            and routing.Endpoint.from_dict(current.get("active", {})) == endpoint
            and process_start_time(endpoint.pid) == endpoint.process_start_time
            and (server._runtime_root / "current-version").read_text(
                encoding="utf-8-sig",
            ).strip() == selected
        )
    except (OSError, UnicodeError, ValueError, KeyError, TypeError, ControlError):
        return False


async def inspect_replacement(server: Any) -> bool:
    """Keep native inspection inside resident custody through cancellation."""
    if server._runtime_root is None:
        return False
    from .ipc import _join_cleanup

    readiness = asyncio.create_task(asyncio.to_thread(server._ready_replacement))
    try:
        return bool(await asyncio.shield(readiness))
    except asyncio.CancelledError:
        await _join_cleanup(readiness)
        raise
