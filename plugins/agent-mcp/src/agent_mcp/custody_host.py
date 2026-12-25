"""Shared retained streams; backend selection never depends on keeper currency."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from agent_procutil.daemon_instances import daemon_entrypoint

from . import execution_context, sockio
from .config import load_config
from .custody_connector import BackendConnector, selection_signature
from .custody_contract import CONTRACT, host_descriptor, supports
from .custody_intake import ClientIntake
from .custody_session import CustodySession
from .custody_wire import MAX_FRAME
from .ipc import _join_cleanup
from .request_context import CONTEXT_VERSION, request_root
from .serve import Server

log = logging.getLogger("agent-mcp.custody")
_RETRY_SECONDS = 30
_Signature = tuple[str, tuple[int, int, int] | None]


@dataclass(eq=False)
class HostedSession:
    owner: Any
    connector: BackendConnector
    writer: asyncio.StreamWriter
    generation: str | None = None
    signature: _Signature | None = None
    adopted_signature: _Signature | None = None
    migration: asyncio.Task[None] | None = None
    retry_at: float = 0
    closing: bool = False


class CustodyHost(Server):
    """One installation's shared custody provider, not a current-code service.

    The installation and backend handle must come from qualified adoption, not
    from a client's request. No ordinary CLI or installer selects this class
    yet. Only actually equivalent stdio contexts are eligible.
    """

    def __init__(
        self, socket_path: str | Path, backend_handle: str | Path,
        runtime_root: str | Path, **options: Any,
    ) -> None:
        root = Path(runtime_root)
        if not root.is_absolute() or not root.is_dir():
            raise ValueError("custody requires an existing absolute installation root")
        socket_path = sockio.absolute_handle(socket_path)
        backend_handle = sockio.absolute_handle(backend_handle)
        if Path(socket_path).parent.resolve() == Path(backend_handle).parent.resolve():
            raise ValueError("custody and backend require separate publication namespaces")
        super().__init__(socket_path, lease_service="agent-mcp-custody", **options)
        self.installation = root.resolve()
        self.backend_handle = backend_handle
        # This process preserves connections. Its old physical generation must
        # neither veto current backend admission nor publish a central route.
        self._runtime_root = None
        self.sessions: set[HostedSession] = set()

    async def _start_control_listener(self) -> None:
        return None

    def _authenticated(self, request: dict[str, Any]) -> bool:
        token = request.get("token")
        return self._token is None or (
            isinstance(token, str) and hmac.compare_digest(token, self._token)
        )

    async def _dispatch(self, request: Any) -> dict[str, Any]:
        if not isinstance(request, dict) or not self._authenticated(request):
            return {"ok": False, "error": "unauthorized"}
        self._touch()
        if request.get("op") == "ping":
            return {
                "ok": True, "pong": True, "custody_host": host_descriptor(),
                "configuration_context": CONTEXT_VERSION,
                "execution_context": execution_context.descriptor(),
                "installation_root": str(self.installation),
                "attached": self._attached, "draining": self._draining,
                "ready": self._server is not None and self._server.is_serving(),
            }
        return {"ok": False, "error": "custody supports attach and ping only"}

    def _configuration(self, request: dict[str, Any]) -> Any:
        from .source_serving import same_directory

        installation_root = request.get("installation_root")
        if (
            not supports(request.get("custody"))
            or not isinstance(installation_root, str)
            or not same_directory(Path(installation_root), self.installation)
            or not isinstance(request.get("bridge"), str) or not request["bridge"]
            or not isinstance(request.get("execution_context"), dict)
        ):
            raise execution_context.SharingUnavailable("custody adoption identity is required")
        return execution_context.load_config(
            request["bridge"], request, load_config, repository_root=request_root(request),
        )

    def _selection(self) -> _Signature:
        return selection_signature(self.installation, self.backend_handle)

    async def _migrate(self, entry: HostedSession) -> None:
        try:
            await entry.owner.handover(entry.connector)
            entry.generation = entry.connector.generation
            entry.adopted_signature = entry.connector.signature
        except Exception:
            entry.retry_at = time.monotonic() + _RETRY_SECONDS
            log.warning("custody backend handover incomplete; no replay")
            if entry.owner.state.uncertain:
                entry.writer.close()

    def inspect_sessions(self) -> None:
        """Schedule independent handovers; never wait for one client's mutation."""
        for entry in tuple(self.sessions):
            if entry.owner.state.uncertain:
                entry.writer.close()
        try:
            signature = self._selection()
        except (OSError, ValueError):
            return
        for entry in tuple(self.sessions):
            if entry.owner.state.uncertain:
                continue
            if entry.closing or (entry.migration is not None and not entry.migration.done()):
                continue
            if signature == entry.adopted_signature:
                continue
            if signature == entry.signature and time.monotonic() < entry.retry_at:
                continue
            entry.signature = signature
            entry.migration = asyncio.create_task(self._migrate(entry))

    async def _sweep_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(1)
                self.inspect_sessions()
                self._maybe_idle_evict()
        except asyncio.CancelledError:
            pass

    async def _settle(self, entry: HostedSession) -> None:
        entry.closing = True
        if entry.migration is not None:
            await asyncio.gather(entry.migration, return_exceptions=True)
        try:
            await entry.owner.close()
        except Exception:
            log.warning("custody client teardown incomplete; accepted effects may be unknown")

    async def _run_session(
        self, request: dict[str, Any], reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> None:
        if not self._authenticated(request):
            await self._send(writer, {"ok": False, "error": "unauthorized"})
            return
        try:
            required_mode = request.get("checkpoint_trace_bookkeeping", 0)
            if type(required_mode) is not int or required_mode not in (0, 1):
                raise execution_context.SharingUnavailable("required checkpoint identity mode is invalid")
            cfg = self._configuration(request)
            connector = BackendConnector(
                self.backend_handle, request["bridge"], self.installation, cfg,
            )
        except Exception as exc:
            await self._send(writer, execution_context.config_failure(exc))
            return

        write_lock = asyncio.Lock()
        attached = False

        async def sink(message: dict[str, Any]) -> None:
            wire = (json.dumps(message, allow_nan=False) + "\n").encode()
            if len(wire) > MAX_FRAME:
                raise ValueError("client output frame exceeds its byte budget")
            async with write_lock:
                writer.write(wire)
                await writer.drain()

        async def ready() -> None:
            nonlocal attached
            reply = {"ok": True, "attached": True, "custody": CONTRACT}
            if required_mode:
                reply.update(
                    custody=host_descriptor(),
                    checkpoint_trace_bookkeeping=owner.binding.trace_bookkeeping,
                )
            await self._send(writer, reply)
            attached = True

        owner: Any = cast(Any, CustodySession)(
            cfg, sink, required_trace_bookkeeping=required_mode,
        )
        entry = HostedSession(owner, connector, writer)
        self._attached += 1
        self._touch()
        try:
            await owner.start(connector, ready=ready)
            entry.generation = connector.generation
            entry.adopted_signature = connector.signature
            self.sessions.add(entry)
            await cast(Any, ClientIntake)(owner, reader, on_eof=owner.client_eof).run()
        except Exception as exc:
            if not attached:
                await self._send(writer, execution_context.config_failure(exc))
            else:
                log.warning("custody client stream ended without replay")
        finally:
            owner.client_eof()
            try:
                await _join_cleanup(asyncio.create_task(self._settle(entry)))
            finally:
                self.sessions.discard(entry)
                self._attached -= 1
                self._touch()


def main(argv: Sequence[str] | None = None) -> int:
    """Explicit internal provider entrypoint; does not alter current selection."""
    import argparse

    parser = argparse.ArgumentParser(description="Shared MCP connection custody")
    parser.add_argument("--socket", required=True)
    parser.add_argument("--backend", required=True)
    parser.add_argument("--runtime-root", required=True)
    args = parser.parse_args(argv)
    return _run_host(
        sockio.absolute_handle(args.socket), sockio.absolute_handle(args.backend),
        args.runtime_root,
    )


@daemon_entrypoint(
    "agent-mcp-custody", source=__file__, purpose="production",
    runtime_root=lambda socket_path, backend_handle, runtime_root: str(Path(socket_path).parent),
)
def _run_host(socket_path: str, backend_handle: str, runtime_root: str) -> int:
    from . import __version__

    server = CustodyHost(socket_path, backend_handle, runtime_root, version=__version__)
    asyncio.run(server.serve_forever())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
