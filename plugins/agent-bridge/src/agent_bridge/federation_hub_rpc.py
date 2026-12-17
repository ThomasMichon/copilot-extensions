"""Persistent spoke connection registry and multiplexed RPC router for Hub mode."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .federation_wire import RpcRequestFrame, RpcResponseFrame


class SpokeDisconnectedError(RuntimeError):
    """Raised when an RPC targets a spoke with no active persistent link."""

    def __init__(self, spoke_id: str, detail: str = "") -> None:
        self.spoke_id = spoke_id
        super().__init__(detail or f"Spoke {spoke_id!r} is not connected")


class FederationRpcTimeoutError(TimeoutError):
    """Raised when a spoke fails to answer an RPC within its deadline."""

    def __init__(self, spoke_id: str, rpc_id: str, timeout_s: float) -> None:
        self.spoke_id = spoke_id
        self.rpc_id = rpc_id
        self.timeout_s = timeout_s
        super().__init__(
            f"RPC {rpc_id} to spoke {spoke_id!r} timed out after {timeout_s:.1f}s"
        )


@dataclass
class SpokeConnection:
    """An active outbound link (WebSocket or SSE command channel) from a spoke."""

    spoke_id: str
    epoch: str
    send_frame: Callable[[dict[str, Any]], Awaitable[None]]
    on_drop: Callable[[], None] | None = None
    on_close: Callable[[], None] | None = None


class FederationRpcRouter:
    """Route caller interactive operations over spokes' persistent links."""

    def __init__(self, *, default_timeout_s: float = 60.0) -> None:
        self.default_timeout_s = default_timeout_s
        self._connections: dict[str, SpokeConnection] = {}
        self._pending: dict[str, tuple[str, asyncio.Future[RpcResponseFrame]]] = {}
        self._sse_queues: dict[str, tuple[str, asyncio.Queue[dict[str, Any] | None]]] = {}

    def register_connection(
        self,
        spoke_id: str,
        epoch: str,
        send_frame: Callable[[dict[str, Any]], Awaitable[None]],
        *,
        on_drop: Callable[[], None] | None = None,
        on_close: Callable[[], None] | None = None,
    ) -> SpokeConnection:
        """Bind the active link for *spoke_id*, superseding any older link."""
        conn = SpokeConnection(
            spoke_id=spoke_id,
            epoch=epoch,
            send_frame=send_frame,
            on_drop=on_drop,
            on_close=on_close,
        )
        previous = self._connections.get(spoke_id)
        self._connections[spoke_id] = conn
        if previous is not None:
            # Settle in-flight RPCs on EVERY replacement (including same-epoch
            # reconnects) because ingress rejects replies arriving on the
            # superseded link.
            self._fail_pending_for_spoke(
                spoke_id, f"Spoke {spoke_id!r} replaced its active link"
            )
            if previous.on_close is not None:
                previous.on_close()
        return conn

    def unregister_connection(self, spoke_id: str, *, connection: SpokeConnection) -> bool:
        """Unregister *connection* only if it is still the active link for *spoke_id*."""
        current = self._connections.get(spoke_id)
        if current is not connection:
            return False
        self._connections.pop(spoke_id, None)
        self._fail_pending_for_spoke(spoke_id, f"Spoke {spoke_id!r} disconnected")
        if connection.on_drop is not None:
            connection.on_drop()
        return True

    def _signal_queue_close(self, queue: asyncio.Queue[dict[str, Any] | None]) -> None:
        while queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        queue.put_nowait(None)

    def invalidate_stale_epoch(self, spoke_id: str, new_epoch: str) -> bool:
        """Drop any active RPC link and pending RPCs bound to an older epoch."""
        current = self._connections.get(spoke_id)
        if current is None or current.epoch == new_epoch:
            return False
        self._connections.pop(spoke_id, None)
        sse_entry = self._sse_queues.get(spoke_id)
        if sse_entry is not None and sse_entry[0] != new_epoch:
            self._sse_queues.pop(spoke_id, None)
            self._signal_queue_close(sse_entry[1])
        self._fail_pending_for_spoke(
            spoke_id, f"Spoke {spoke_id!r} replaced epoch {current.epoch} with {new_epoch}"
        )
        if current.on_drop is not None:
            current.on_drop()
        return True

    def open_sse_command_channel(
        self, spoke_id: str, epoch: str, *, maxsize: int = 64
    ) -> tuple[SpokeConnection, asyncio.Queue[dict[str, Any] | None]]:
        """Open a bounded SSE fallback command channel and register it as the spoke's RPC link."""
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=maxsize)
        previous = self._sse_queues.get(spoke_id)
        if previous is not None:
            self._signal_queue_close(previous[1])
        self._sse_queues[spoke_id] = (epoch, queue)

        async def _enqueue(frame: dict[str, Any]) -> None:
            await queue.put(frame)

        def _on_drop() -> None:
            current = self._sse_queues.get(spoke_id)
            if current is not None and current[1] is queue:
                self._sse_queues.pop(spoke_id, None)
            self._signal_queue_close(queue)

        conn = self.register_connection(spoke_id, epoch, _enqueue, on_drop=_on_drop)
        return conn, queue

    def is_pending_rpc(self, rpc_id: str) -> bool:
        """True when *rpc_id* still has an active awaiting caller (not timed out)."""
        entry = self._pending.get(rpc_id)
        return entry is not None and not entry[1].done()

    def close_sse_command_channel(
        self,
        spoke_id: str,
        *,
        connection: SpokeConnection,
        queue: asyncio.Queue[dict[str, Any] | None],
    ) -> None:
        current = self._sse_queues.get(spoke_id)
        if current is not None and current[1] is queue:
            self._sse_queues.pop(spoke_id, None)
        self.unregister_connection(spoke_id, connection=connection)

    def has_active_connection(self, spoke_id: str) -> bool:
        return spoke_id in self._connections

    def is_current_connection(self, spoke_id: str, connection: SpokeConnection) -> bool:
        return self._connections.get(spoke_id) is connection

    def _fail_pending_for_spoke(self, spoke_id: str, detail: str) -> None:
        for rpc_id, (owner, fut) in list(self._pending.items()):
            if owner == spoke_id:
                self._pending.pop(rpc_id, None)
                if not fut.done():
                    fut.set_exception(SpokeDisconnectedError(spoke_id, detail))

    def complete_rpc(self, spoke_id: str, response: RpcResponseFrame) -> bool:
        """Complete an in-flight RPC if *spoke_id* owns *response.rpc_id*."""
        entry = self._pending.get(response.rpc_id)
        if entry is None:
            return False
        owner, fut = entry
        if owner != spoke_id:
            return False
        self._pending.pop(response.rpc_id, None)
        if not fut.done():
            fut.set_result(response)
        return True

    async def dispatch_rpc(
        self,
        spoke_id: str,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: Any = None,
        timeout_s: float | None = None,
    ) -> RpcResponseFrame:
        """Send one interactive RPC over *spoke_id*'s persistent link and await reply."""
        conn = self._connections.get(spoke_id)
        if conn is None:
            raise SpokeDisconnectedError(spoke_id)

        effective_timeout = self.default_timeout_s if timeout_s is None else timeout_s
        rpc_id = f"rpc-{secrets.token_hex(12)}"
        frame = RpcRequestFrame(
            rpc_id=rpc_id,
            method=method,  # type: ignore[arg-type]
            path=path,
            query=dict(query or {}),
            body=body,
            timeout_s=effective_timeout,
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + effective_timeout
        fut: asyncio.Future[RpcResponseFrame] = loop.create_future()
        self._pending[rpc_id] = (spoke_id, fut)
        try:
            send_budget = max(0.0, deadline - loop.time())
            try:
                await asyncio.wait_for(
                    conn.send_frame(frame.model_dump(mode="json")),
                    timeout=send_budget,
                )
            except asyncio.TimeoutError as exc:
                self.unregister_connection(spoke_id, connection=conn)
                raise FederationRpcTimeoutError(spoke_id, rpc_id, effective_timeout) from exc
            except Exception as exc:
                self.unregister_connection(spoke_id, connection=conn)
                raise SpokeDisconnectedError(
                    spoke_id, f"Failed to send RPC to spoke {spoke_id!r}: {exc}"
                ) from exc
            wait_budget = max(0.0, deadline - loop.time())
            try:
                return await asyncio.wait_for(fut, timeout=wait_budget)
            except asyncio.TimeoutError as exc:
                raise FederationRpcTimeoutError(spoke_id, rpc_id, effective_timeout) from exc
        finally:
            self._pending.pop(rpc_id, None)
            if not fut.done():
                fut.cancel()

    def shutdown(self) -> None:
        """Fail all in-flight RPCs and close SSE fallback queues on hub shutdown."""
        for _epoch, queue in list(self._sse_queues.values()):
            self._signal_queue_close(queue)
        self._sse_queues.clear()
        for spoke_id in list(self._connections):
            self._fail_pending_for_spoke(spoke_id, "Federation hub shutting down")
        self._connections.clear()
