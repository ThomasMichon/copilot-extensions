"""Transport abstraction (upstream side of the bridge).

A transport owns the connection to one upstream MCP server and moves JSON-RPC
messages in both directions:

* the bridge calls :meth:`send` to forward a client->server message;
* the transport calls the registered ``on_message`` callback for each
  server->client message it receives.

This bidirectional, streaming model fits both a request/response HTTP server
(events arrive in the POST response) and a long-lived stdio child (messages
arrive asynchronously on the child's stdout).
"""

from __future__ import annotations

import abc
from collections.abc import Awaitable, Callable
from typing import Any

from ..auth.base import AuthInjector
from ..config import BridgeConfig

MessageHandler = Callable[[dict[str, Any]], Awaitable[None] | None]
DisconnectHandler = Callable[[str], Awaitable[None] | None]


class AdmissionTimeoutError(TimeoutError):
    """Credential priming could not start before the caller's deadline."""


class Transport(abc.ABC):
    """Owns the upstream MCP connection for one bridge."""

    def __init__(self, cfg: BridgeConfig, injector: AuthInjector) -> None:
        self.cfg = cfg
        self.injector = injector
        self._emit: MessageHandler | None = None
        self._disconnect: DisconnectHandler | None = None

    @property
    def is_connected(self) -> bool:
        """Whether the upstream connection is currently live (True for stateless)."""
        return True

    def on_message(self, handler: MessageHandler) -> None:
        """Register the callback for server->client messages."""
        self._emit = handler

    def on_disconnect(self, handler: DisconnectHandler) -> None:
        """Register the callback invoked when a stateful upstream disconnects."""
        self._disconnect = handler

    async def _emit_message(self, msg: dict[str, Any]) -> None:
        if self._emit is None:
            return
        result = self._emit(msg)
        if result is not None:
            await result

    async def _emit_disconnect(self, reason: str) -> None:
        if self._disconnect is None:
            return
        result = self._disconnect(reason)
        if result is not None:
            await result

    async def start(self) -> None:
        """Establish the upstream connection (no-op for stateless transports)."""
        return None

    async def prime_credentials(self, *, admission_timeout: float | None = None) -> float:
        """Acquire (and cache) upstream credentials before a bounded request.

        Callers that impose their own deadline on a request prime first, so a
        slow credential source is bounded by the injector's own timeouts and
        failure tracking rather than cancelled mid-acquisition by an
        equal-length request deadline.

        Waiting to *start* priming (e.g. queueing behind another in-flight
        request) is not acquisition: it is bounded by ``admission_timeout``
        (raising :class:`AdmissionTimeoutError`) and the seconds spent waiting
        are returned so the caller can deduct them from its own deadline.

        No-op by default: only transports that attach credentials to every
        request (HTTP) override this. Stdio and CLI transports acquire at
        child spawn and handle requests that never reach a child (e.g. CLI
        discovery answered locally) or fall back to the ambient environment,
        so priming them here would add latency or fail requests needlessly.
        """
        return 0.0

    @abc.abstractmethod
    async def send(self, msg: dict[str, Any]) -> None:
        """Forward a client->server JSON-RPC message upstream."""

    async def end_input(self) -> None:
        """Signal that no more client messages will be sent (client stdin EOF).

        Transports that wrap a child should propagate EOF and let in-flight
        server output drain before :meth:`aclose`. No-op for stateless transports.
        """
        return None

    async def aclose(self) -> None:
        """Tear down the upstream connection."""
        return None
