"""Accepted Vault connections and their native requests share server custody."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

if TYPE_CHECKING:
    from .service import VaultService

T = TypeVar("T")
Message = dict[str, Any]


class Closable(Protocol):
    def close(self) -> None: ...


class ClosingServer(Closable, Protocol):
    async def wait_closed(self) -> None: ...


class ClientHandler(Protocol):
    def __call__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
        service: VaultService, transport: str = "unknown", *,
        _connections: VaultConnections | None = None,
    ) -> Coroutine[Any, Any, None]: ...


log = logging.getLogger(__name__)


def is_cooperative_probe(request: Message) -> bool:
    return (
        request.get("action") == "ping" and request.get("health_only") is True
        and request.get("cooperative_readiness") is True
    )


async def settle_owned(awaitable: Awaitable[T]) -> T:
    """Defer cancellation until owned work has actually settled."""
    future = asyncio.ensure_future(awaitable)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(future)
            break
        except asyncio.CancelledError:
            if future.cancelled():
                raise
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    return result


CLIENT_DRAIN_TIMEOUT = 5.0
CLIENT_CLOSE_TIMEOUT = 2.0


def _abort_writer(writer: asyncio.StreamWriter) -> None:
    transport = getattr(writer, "transport", None)
    abort = getattr(transport, "abort", None)
    if callable(abort):
        with contextlib.suppress(Exception):
            abort()


async def drain_client(
    writer: asyncio.StreamWriter, *, timeout: float | None = None,
) -> None:
    """Drain a client reply with a bounded timeout so dead peers cannot wedge shutdown."""
    limit = CLIENT_DRAIN_TIMEOUT if timeout is None else timeout
    try:
        await asyncio.wait_for(writer.drain(), timeout=limit)
    except (TimeoutError, asyncio.TimeoutError):
        _abort_writer(writer)
        raise


async def close_client(
    writer: asyncio.StreamWriter, *, timeout: float | None = None,
) -> None:
    """Close a client stream and abort its transport if wait_closed stalls."""
    limit = CLIENT_CLOSE_TIMEOUT if timeout is None else timeout
    writer.close()
    try:
        await settle_owned(asyncio.wait_for(writer.wait_closed(), timeout=limit))
    except (TimeoutError, asyncio.TimeoutError):
        _abort_writer(writer)
        with contextlib.suppress(Exception):
            log.warning("Vault client close did not settle within %ss; aborting transport", limit)
    except Exception:
        pass


class VaultConnections:
    SERVER_CLOSE_GRACE = 2.0
    # Health-only pings and diagnostics get their own small pool so they still
    # answer when credential requests occupy every shared executor worker.
    CONTROL_WORKERS = 2

    def __init__(self, service: VaultService, handler: ClientHandler) -> None:
        self.service = service
        self.handler = handler
        self.closing = False
        self.clients: dict[asyncio.Task[None], asyncio.StreamWriter] = {}
        self.busy: set[asyncio.StreamWriter] = set()
        self.workers: set[asyncio.Future[Any]] = set()
        self.work: set[asyncio.Future[Any]] = set()
        self.control = ThreadPoolExecutor(
            max_workers=self.CONTROL_WORKERS, thread_name_prefix="vault-control",
        )

    @staticmethod
    def _is_control(request: Message) -> bool:
        action = request.get("action")
        return action == "diagnostics" or (
            action == "ping" and request.get("health_only") is True and not is_cooperative_probe(request)
        )

    def callback(
        self, transport: str,
    ) -> Callable[[asyncio.StreamReader, asyncio.StreamWriter], None]:
        return partial(self.accept, transport=transport)

    def accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, transport: str,
    ) -> None:
        task = asyncio.create_task(
            self.handler(reader, writer, self.service, transport, _connections=self)
        )
        self.clients[task] = writer
        task.add_done_callback(self._finished)
        if self.closing or self.service._shutdown:
            writer.close()

    def _finished(self, task: asyncio.Task[None]) -> None:
        writer = self.clients.pop(task)
        self.busy.discard(writer)

    def request(
        self, writer: asyncio.StreamWriter, request: Message, peer: str, transport: str,
    ) -> asyncio.Future[Message] | None:
        if self.closing or self.service._shutdown:
            return None
        credential_work = is_cooperative_probe(request) or request.get("action") not in {
            "ping", "stop", "handoff-export",
        }
        if credential_work and not self.service._runtime_can_work:
            response: asyncio.Future[Message] = asyncio.get_running_loop().create_future()
            response.set_result({"ok": False, "error": "service_transition", "retryable": True})
            return response
        self.busy.add(writer)
        executor = self.control if self._is_control(request) else None
        worker = asyncio.get_running_loop().run_in_executor(
            executor, self.service._handle_admitted_request, request, peer, transport
        )
        self.workers.add(worker)
        worker.add_done_callback(self.workers.discard)
        if credential_work:
            self.work.add(worker)
            worker.add_done_callback(self.work.discard)
        return worker

    async def close(
        self, servers: Sequence[ClosingServer], pipe_servers: Sequence[Closable],
        cleanup: Callable[[], None],
    ) -> None:
        self.closing = True
        first_error: BaseException | None = None

        def remember(error: BaseException) -> None:
            nonlocal first_error
            if first_error is None:
                first_error = error
                with contextlib.suppress(BaseException):
                    log.warning(
                        "Vault closure failed (%s); retaining admission until settled",
                        type(error).__name__,
                    )

        pending: list[Closable] = [
            *servers, *pipe_servers,
            *(writer for writer in self.clients.values() if writer not in self.busy),
        ]
        while pending:
            failed: list[Closable] = []
            for target in pending:
                try:
                    target.close()
                except BaseException as error:
                    remember(error)
                    failed.append(target)
            pending = failed
            if pending:
                # A failed intake close is unknown, not proof intake has stopped.
                await asyncio.sleep(0.05)

        while self.clients or self.workers:
            await asyncio.gather(*self.clients, *self.workers, return_exceptions=True)
        # Every control request has settled; idle control threads exit promptly.
        self.control.shutdown(wait=False)

        pending_servers = list(servers)
        while pending_servers:
            waits = {asyncio.ensure_future(server.wait_closed()): server for server in pending_servers}
            done, stalled = await asyncio.wait(waits, timeout=self.SERVER_CLOSE_GRACE)
            for future in stalled:
                future.cancel()
            if stalled:
                # Every tracked client and worker has settled, so a server still
                # waiting here is holding only asyncio's untracked connection
                # count (e.g. after a peer reset). It must not block cleanup.
                with contextlib.suppress(BaseException):
                    log.warning(
                        "Vault server close did not settle within %ss; continuing cleanup",
                        self.SERVER_CLOSE_GRACE,
                    )
            failed_servers = []
            for future in done:
                failure = None if future.cancelled() else future.exception()
                if future.cancelled() or failure is not None:
                    remember(failure or asyncio.CancelledError())
                    failed_servers.append(waits[future])
            pending_servers = failed_servers
            if pending_servers:
                await asyncio.sleep(0.05)

        while True:
            try:
                cleanup()
                break
            except BaseException as error:
                remember(error)
                await asyncio.sleep(0.05)
        if first_error is not None:
            raise first_error
