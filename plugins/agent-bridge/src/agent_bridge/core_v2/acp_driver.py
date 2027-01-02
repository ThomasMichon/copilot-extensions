"""ACP ``SessionDriver`` adapter over a ``core_v2`` ``ConnectedHost``.

Bridges a reconciled Copilot Driver SessionHost attachment
(``far_side_client.Attachment``) into ``AcpClient`` through
``session_host.acp_adapter.open_acp_streams`` while tracking the monotonically
increasing ``last_acked`` cursor and routing transport loss / child exit
callbacks cleanly to ``SessionActor``.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from agent_bridge.session_host.acp_adapter import AcpStreams, open_acp_streams
from agent_bridge.turn_admission import PromptSendDropped, SendGate, _send_gate

from .reconciler import ConnectedHost

log = logging.getLogger("agent-bridge.core-v2.acp-driver")


class _CallbackSendGate(SendGate):
    """Keep the Core V2 cancellation and SQLite fences at the final send boundary."""

    def __init__(
        self,
        session_id: str,
        cancelled_check: Callable[[], bool] | None,
        on_dispatch: Callable[[], None] | None,
        dispatch_gate: asyncio.Lock | None,
    ) -> None:
        self._session_id = session_id
        self._cancelled_check = cancelled_check
        self._on_dispatch = on_dispatch
        self._dispatch_gate = dispatch_gate
        self.closed = False
        self.spent = False

    def check(self) -> None:
        self.spent = True
        if self.closed or (self._cancelled_check is not None and self._cancelled_check()):
            self.closed = True
            raise PromptSendDropped(
                f"Session {self._session_id} turn was interrupted before its prompt was sent"
            )
        if self._on_dispatch is not None:
            cb = self._on_dispatch
            self._on_dispatch = None
            cb()

    async def admit(self) -> None:
        if self._dispatch_gate is None:
            self.check()
        else:
            async with self._dispatch_gate:
                self.check()

AcpClientFactory = Callable[..., Any]
StreamsOpener = Callable[..., Awaitable[AcpStreams]]


@dataclass(frozen=True)
class AcpDriverConfig:
    """Configuration for driving one ACP conversation over a ``ConnectedHost``."""

    cwd: str
    acp_session_id: str | None = None
    mcp_servers: tuple[dict[str, Any], ...] | None = None
    on_acp_event: Callable[[str, dict[str, Any]], None] | None = None
    on_acp_session_id: Callable[[str], None] | None = None
    on_before_adopt_streams: Callable[[Any], None] | None = None
    on_untracked_turn: Callable[[Any], int | None] | None = None
    permission_callback: Any | None = None
    auto_approve: bool = True
    model_override: str | None = None
    effort_override: str | None = None
    suppress_replay: bool = True
    initial_last_acked: int = 0
    default_adopt: bool = False
    controller_cwd: str | None = None
    remote_venue: bool = False
    acp_defaults_target: Any = None
    caller_session_id: str | None = None
    caller_affinity_id: str | None = None


class _TrackingHostClient:
    """Proxy over ``SessionHostClient`` that tracks the highest ACKed frame seq."""

    def __init__(self, inner: Any, *, initial_acked: int = 0) -> None:
        self._inner = inner
        self.last_acked = max(0, int(initial_acked))

    @property
    def child_alive(self) -> bool:
        return bool(getattr(self._inner, "child_alive", True))

    @property
    def child_exit_code(self) -> int:
        return int(getattr(self._inner, "child_exit_code", 0))

    async def frames(self) -> AsyncIterator[tuple[int, bytes]]:
        async for seq, data in self._inner.frames():
            yield int(seq), data

    async def ack(self, seq: int) -> None:
        await self._inner.ack(seq)
        if seq > self.last_acked:
            self.last_acked = int(seq)

    async def write(self, data: bytes) -> None:
        await self._inner.write(data)


def _default_acp_client_factory(
    *,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
    permission_callback: Any | None = None,
    auto_approve: bool = True,
    model_override: str | None = None,
    effort_override: str | None = None,
    repo_root: str | os.PathLike[str] | None = None,
    caller_preferences: dict[str, str] | None = None,
) -> Any:
    from agent_bridge.acp_client import AcpClient

    client = AcpClient(
        on_event=on_event,
        on_permission=permission_callback,
        model_override=model_override,
        effort_override=effort_override,
        repo_root=repo_root,
        caller_preferences=caller_preferences,
    )
    client.auto_approve = bool(auto_approve)
    return client


class AcpSessionDriver:
    """``SessionDriver`` implementation over a ``ConnectedHost`` and ``AcpClient``."""

    def __init__(
        self,
        connected: ConnectedHost,
        config: AcpDriverConfig,
        *,
        acp_client_factory: AcpClientFactory | None = None,
        streams_opener: StreamsOpener = open_acp_streams,
        on_transport_lost: Callable[[], None] | None = None,
        on_child_exit: Callable[[int], None] | None = None,
    ) -> None:
        self._connected = connected
        self._config = config
        self._acp_client_factory = acp_client_factory or _default_acp_client_factory
        self._streams_opener = streams_opener
        self._on_transport_lost = on_transport_lost
        self._on_child_exit = on_child_exit

        raw_client = getattr(connected.attachment, "client", connected.attachment)
        self._tracking = _TrackingHostClient(
            raw_client,
            initial_acked=config.initial_last_acked,
        )
        self._acp_session_id: str | None = config.acp_session_id
        self._permission_callback: Any | None = config.permission_callback
        self._auto_approve: bool = config.auto_approve
        self._child_exit_code: int | None = None
        self._transport_lost_seen = False
        self._child_exit_forwarded_to: Any = None
        self._transport_lost_forwarded_to: Any = None
        self._streams: AcpStreams | None = None
        self._acp_client: Any = None
        self._readback_stream_binding: tuple[object, object, object, object] | None = None
        self._connecting_client: Any = None
        self._active_send_gate: _CallbackSendGate | None = None
        self._connect_lock = asyncio.Lock()
        self._closed = False
        self._client_closed = False
        self._streams_closed = False
        self._host_closed = False

    def set_permission_callback(
        self,
        permission_callback: Any | None,
        *,
        auto_approve: bool | None = None,
    ) -> None:
        """Rebind the permission callback (and auto-approve posture) on live or future clients."""
        self._permission_callback = permission_callback
        if auto_approve is not None:
            self._auto_approve = bool(auto_approve)
        elif permission_callback is not None:
            self._auto_approve = True
        for client in (self._acp_client, self._connecting_client):
            if client is not None:
                client._on_permission = permission_callback
                client.auto_approve = self._auto_approve

    @property
    def last_acked(self) -> int:
        return self._tracking.last_acked

    @property
    def acp_session_id(self) -> str | None:
        return self._acp_session_id

    @property
    def acp_client(self) -> Any:
        return self._acp_client

    @property
    def child_exit_code(self) -> int | None:
        return self._child_exit_code

    @property
    def transport_lost(self) -> bool:
        return self._transport_lost_seen

    def _forward_transport_lost(self, client: Any) -> None:
        if client is None or self._transport_lost_forwarded_to is client:
            return
        mark_lost = getattr(client, "mark_transport_lost", None)
        if callable(mark_lost):
            self._transport_lost_forwarded_to = client
            try:
                mark_lost()
            except Exception:
                log.debug("acp client mark_transport_lost raised", exc_info=True)

    def _forward_child_exit(self, client: Any, exit_code: int) -> None:
        if client is None or self._child_exit_forwarded_to is client:
            return
        mark_exited = getattr(client, "mark_host_child_exited", None)
        if callable(mark_exited):
            self._child_exit_forwarded_to = client
            try:
                mark_exited(int(exit_code))
            except Exception:
                log.debug("acp client mark_host_child_exited raised", exc_info=True)

    def _handle_transport_lost(self) -> None:
        if self._closed:
            return
        self._transport_lost_seen = True
        self._forward_transport_lost(self._acp_client or self._connecting_client)
        if self._on_transport_lost is not None:
            try:
                self._on_transport_lost()
            except Exception:
                log.debug("on_transport_lost callback raised", exc_info=True)

    def _handle_child_exit(self, exit_code: int) -> None:
        code = int(exit_code)
        self._child_exit_code = code
        self._forward_child_exit(self._acp_client or self._connecting_client, code)
        if self._on_child_exit is not None:
            try:
                self._on_child_exit(code)
            except Exception:
                log.debug("on_child_exit callback raised", exc_info=True)

    async def connect(
        self,
        *,
        adopt: bool = False,
        suppress_replay: bool | None = None,
    ) -> str:
        """Initialize ACP streams and create, load, or adopt the ACP conversation idempotently."""
        async with self._connect_lock:
            if self._closed:
                raise RuntimeError("AcpSessionDriver is closed")
            if (
                self._acp_client is not None
                and self._streams is not None
                and not self._client_closed
                and not self._streams_closed
                and self._acp_session_id is not None
            ):
                return self._acp_session_id

            # Finish tearing down any partial resources retained from an earlier failed connect
            # before allocating replacements so resources are never orphaned or leaked.
            if self._acp_client is not None and not self._client_closed:
                await self._acp_client.shutdown()
                self._acp_client = None
                self._client_closed = True
            if self._streams is not None and not self._streams_closed:
                await self._streams.aclose()
                self._streams = None
                self._streams_closed = True

            streams: AcpStreams | None = None
            client: Any = None
            eff_suppress_replay = (
                self._config.suppress_replay if suppress_replay is None else bool(suppress_replay)
            )
            try:
                streams = await self._streams_opener(
                    self._tracking,
                    start_from=self._tracking.last_acked,
                    auto_ack=True,
                )
                streams.on_transport_lost = self._handle_transport_lost
                streams.on_child_exit = self._handle_child_exit

                from agent_bridge.acp_defaults import prepare_driver_acp_options

                preserving_existing = bool(adopt and self._acp_session_id is not None)
                acp_options = (
                    {}
                    if preserving_existing
                    else await prepare_driver_acp_options(self._config, self._acp_client_factory)
                )
                client = self._acp_client_factory(
                    on_event=self._config.on_acp_event,
                    permission_callback=self._permission_callback,
                    auto_approve=self._auto_approve,
                    model_override=self._config.model_override,
                    effort_override=self._config.effort_override,
                    **acp_options,
                )
                self._connecting_client = client
                if self._config.on_untracked_turn is not None:
                    set_rec = getattr(client, "set_untracked_turn_recorder", None)
                    if callable(set_rec):
                        set_rec(self._config.on_untracked_turn)
                hello = getattr(self._connected.attachment, "hello", None)
                if self._acp_session_id is not None:
                    from agent_bridge.acp_turn_continuity import (
                        allocate_reattach_request_id,
                        probe_host_next_request_id,
                    )

                    if adopt:
                        adopt_fn = getattr(client, "adopt_session", None)
                        if callable(adopt_fn):
                            adopt_fn(self._acp_session_id)
                        if self._config.on_before_adopt_streams is not None:
                            self._config.on_before_adopt_streams(client)
                            setattr(client, "_activity_restored_pre_stream", True)
                    seed_fn = getattr(client, "seed_reattach_request_id", None)
                    if callable(seed_fn):
                        att_client = getattr(
                            self._connected.attachment, "client", self._connected.attachment,
                        )
                        host_next_id = await probe_host_next_request_id(att_client)
                        raw_max_seq = getattr(hello, "max_seq", 0)
                        floor = (int(raw_max_seq) + 1) if type(raw_max_seq) is int and raw_max_seq >= 0 else 0
                        seed_fn(allocate_reattach_request_id(host_next_id, floor=floor))
                child_pid = getattr(hello, "child_pid", None)
                await client.start_streams(
                    streams.reader,
                    streams.writer,
                    child_pid=child_pid if isinstance(child_pid, int) and child_pid > 0 else None,
                )
                # Replay any exit/drop that arrived before client was bound.
                if self._child_exit_code is not None:
                    self._forward_child_exit(client, self._child_exit_code)
                if self._transport_lost_seen:
                    self._forward_transport_lost(client)

                mcp_list = (
                    list(self._config.mcp_servers)
                    if self._config.mcp_servers is not None
                    else None
                )
                if self._acp_session_id is not None:
                    adopt_fn = getattr(client, "adopt_session", None)
                    if adopt and callable(adopt_fn):
                        adopt_fn(self._acp_session_id)
                        client.adopted_hosted_turn = True
                    else:
                        await client.load_session(
                            cwd=self._config.cwd,
                            session_id=self._acp_session_id,
                            suppress_replay=eff_suppress_replay,
                            mcp_servers=mcp_list,
                        )
                else:
                    created_id = await client.new_session(
                        cwd=self._config.cwd,
                        mcp_servers=mcp_list,
                    )
                    if not isinstance(created_id, str) or not created_id.strip():
                        raise RuntimeError("ACP new_session returned an empty session ID")
                    self._acp_session_id = created_id
                    if self._config.on_acp_session_id is not None:
                        self._config.on_acp_session_id(created_id)

                if self._closed:
                    raise RuntimeError("AcpSessionDriver closed during connect")
                self._streams = streams
                self._acp_client = client
                self._readback_stream_binding = (client, streams.reader, streams.writer, getattr(client, "_connection", None))
                self._connecting_client = None
                self._client_closed = False
                self._streams_closed = False
                if self._child_exit_code is not None:
                    self._forward_child_exit(client, self._child_exit_code)
                if self._transport_lost_seen:
                    self._forward_transport_lost(client)
                return self._acp_session_id
            except BaseException as exc:
                self._connecting_client = None
                cleanup_errors: list[BaseException] = []
                if client is not None:
                    try:
                        await client.shutdown()
                    except Exception as ce:
                        self._acp_client = client
                        self._client_closed = False
                        cleanup_errors.append(ce)
                if streams is not None:
                    try:
                        await streams.aclose()
                    except Exception as se:
                        self._streams = streams
                        self._streams_closed = False
                        cleanup_errors.append(se)
                if cleanup_errors:
                    raise RuntimeError(
                        f"ACP connect failed ({exc}) and cleanup failed ({cleanup_errors[0]})"
                    ) from exc
                raise

    async def run_turn(
        self,
        prompt: str,
        *,
        dedup_key: str | None = None,
        cancelled_check: Callable[[], bool] | None = None,
        on_dispatch: Callable[[], None] | None = None,
        dispatch_gate: asyncio.Lock | None = None,
    ) -> dict[str, Any]:
        """Connect (if needed) and execute one ACP prompt turn."""
        if cancelled_check is not None and cancelled_check():
            return {
                "stop_reason": "interrupted",
                "acp_session_id": self._acp_session_id,
                "last_acked": self.last_acked,
            }
        acp_sid = await self.connect(adopt=self._config.default_adopt)
        if cancelled_check is not None and cancelled_check():
            return {
                "stop_reason": "interrupted",
                "acp_session_id": acp_sid,
                "last_acked": self.last_acked,
            }
        client = self._acp_client
        if client is None:
            raise RuntimeError("AcpSessionDriver is not connected")
        gate = _CallbackSendGate(
            self._connected.registration.session_id,
            cancelled_check,
            on_dispatch,
            dispatch_gate,
        )
        token = _send_gate.set(gate)
        prev_gate = self._active_send_gate
        self._active_send_gate = gate
        try:
            try:
                raw = await client.send_prompt(prompt)
            except PromptSendDropped:
                return {
                    "stop_reason": "interrupted",
                    "acp_session_id": acp_sid,
                    "last_acked": self.last_acked,
                }
        finally:
            if self._active_send_gate is gate:
                self._active_send_gate = prev_gate
            _send_gate.reset(token)
        if not gate.spent and on_dispatch is not None and not gate.closed:
            await gate.admit()
        result: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {"result": raw}
        result.setdefault("acp_session_id", acp_sid)
        result["last_acked"] = self.last_acked
        if dedup_key is not None:
            result.setdefault("dedup_key", dedup_key)
        return result

    async def interrupt(self, *, force: bool = False) -> None:
        """Cancel an in-flight ACP prompt turn without killing the SessionHost."""
        gate = self._active_send_gate
        if gate is not None:
            gate.closed = True
        client = self._acp_client
        if client is None:
            return
        cancel = getattr(client, "cancel_prompt", None)
        if callable(cancel):
            if force:
                import inspect

                if "force" in inspect.signature(cancel).parameters:
                    await cancel(force=True)
                    return
            await cancel()

    async def close(self) -> None:
        """Detach ACP client, close stream relays, and close the ``ConnectedHost`` idempotently.

        Host-mode ``AcpClient.shutdown()`` detaches only; the detached SessionHost
        and its child keep running across bridge restarts. Any failing step stays
        marked unclosed so a subsequent retry finishes cleanup cleanly.
        """
        self._closed = True
        first_error: BaseException | None = None
        if self._acp_client is not None and not self._client_closed:
            try:
                await self._acp_client.shutdown()
                self._client_closed = True
            except Exception as exc:
                first_error = exc
        if self._streams is not None and not self._streams_closed:
            try:
                await self._streams.aclose()
                self._streams_closed = True
            except Exception as exc:
                if first_error is None:
                    first_error = exc
        if not self._host_closed:
            try:
                await self._connected.close()
                self._host_closed = True
            except Exception as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error
