"""HTTP (Streamable HTTP + SSE) upstream transport.

A Streamable HTTP + SSE upstream transport for the MCP bridge:
the bearer/header is supplied by the configured :class:`AuthInjector` rather than
hardcoded to a single auth command. Requests are serialized (one in flight at a
time) and a ``401`` triggers one auth refresh + retry.

The transport is **dual-era**, classified per message from the request body
(:mod:`agent_mcp.protocol`): a request that carries a modern
``params._meta.io.modelcontextprotocol/protocolVersion`` is a *modern*
(``2026-07-28``) request -- its metadata is mirrored into the ``MCP-Protocol-Version``,
``Mcp-Method`` and ``Mcp-Name`` headers and no session is used; a request without
it is *legacy* -- the ``Mcp-Session-Id`` header is captured from the response and
replayed on subsequent requests. Because each message is classified
independently, a client that probes modern then falls back to a legacy
``initialize`` on the same transport works transparently.

Uses the standard library (``urllib``) on a worker thread to avoid adding an
HTTP dependency; the bridge is single-flight so blocking I/O off the event loop
via :func:`asyncio.to_thread` is sufficient. Connections race dual-stack
address families (:mod:`.happy_eyeballs`) rather than using ``urlopen``'s
default opener directly -- a black-holed IPv6 route would otherwise block
every request for the full ``cfg.timeout`` before (maybe) falling back to
IPv4 (confirmed live, the downstream tracker).
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.request
from collections.abc import Awaitable
from typing import Any, TypeVar

from .. import protocol as proto
from ..auth.base import (
    CREDENTIAL_UNAVAILABLE_DATA,
    AuthInjector,
    CredentialUnavailableError,
    describe_acquisition_error,
)
from ..config import BridgeConfig
from ..routing_errors import RoutingError
from .base import AdmissionTimeoutError, Transport
from .happy_eyeballs import build_opener
from .sse import parse_sse_events

log = logging.getLogger("agent-mcp.http")

_T = TypeVar("_T")

#: One opener shared by every transport instance -- it holds no per-endpoint
#: state (its handlers build a fresh connection per request, same as
#: ``urlopen``'s default opener), so a single module-level instance is safe
#: to reuse and avoids rebuilding the handler chain on every POST.
_opener = build_opener()


class HttpTransport(Transport):
    """Wrap a remote Streamable HTTP MCP endpoint."""

    def __init__(self, cfg: BridgeConfig, injector: AuthInjector) -> None:
        super().__init__(cfg, injector)
        self._url = cfg.server.url or ""
        # Secret ``${name}`` placeholders in the URL are resolved lazily on first
        # send (spawn/connect time), never at construction -- so config load,
        # ``validate`` and ``status`` never touch the credential source. No
        # ``url_secrets`` => nothing to resolve.
        self._url_resolved = not bool(cfg.server.url_secrets)
        self._session_id: str | None = None
        self._lock = asyncio.Lock()
        # Configured (non-``none``) auth is required: never send a request
        # without the credential the bridge was configured to carry.
        self._auth_kind = next(
            (a.kind for a in cfg.auths if a.normalized_kind != "none"), None,
        )

    async def _ensure_url_resolved(self) -> None:
        """Resolve any ``${name}`` URL secret placeholders once, before first use."""
        if self._url_resolved:
            return
        from ..auth.url_secrets import resolve_url  # local import: avoid cycle
        self._url = await resolve_url(self.cfg)
        self._url_resolved = True

    async def prime_credentials(self, *, admission_timeout: float | None = None) -> float:
        # Warm (URL resolved; credential cached or negatively cached): nothing
        # to prime, so don't queue on the lock -- a request waiting here would
        # wait outside its own deadline.
        if self._url_resolved and not self.injector.needs_priming():
            return 0.0
        loop = asyncio.get_running_loop()
        started = loop.time()
        # Same single-flight lock as ``send``: concurrent primes must not run
        # the credential source (or URL secret lookup) more than once. Only
        # admission is bounded here; acquisition stays bounded by the
        # credential source's own timeouts.
        try:
            await asyncio.wait_for(self._lock.acquire(), admission_timeout)
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise AdmissionTimeoutError(
                f"credential priming did not start within {admission_timeout}s"
            ) from exc
        waited = loop.time() - started
        try:
            await self._ensure_url_resolved()
            await self._guard_acquisition(self.injector.prime())
        finally:
            self._lock.release()
        return waited

    async def _guard_acquisition(self, acquisition: Awaitable[_T]) -> _T:
        """Await a credential acquisition, reporting a raising source as unavailable.

        A source that raises (e.g. a credential command that is not executable)
        fails like one that produced nothing: a :class:`CredentialUnavailableError`
        with the injector's sanitized reason, so the first failure and the
        negatively cached retries report the same cause and never leak the
        exception's own text (which can name a secret-bearing path).
        Routed-contract failures keep their own code and data.
        """
        try:
            return await acquisition
        except (CredentialUnavailableError, RoutingError):
            raise
        except Exception as exc:
            if not self._auth_kind:
                raise
            raise self._unavailable(
                getattr(self.injector, "last_failure", None)
                or describe_acquisition_error(exc)) from exc

    def _unavailable(self, reason: str) -> CredentialUnavailableError:
        return CredentialUnavailableError(
            f"credential unavailable for '{self._auth_kind}' auth: {reason}")

    async def _base_headers(self, msg: dict[str, Any]) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        headers.update(self.cfg.headers)
        auth_headers = await self._guard_acquisition(self.injector.headers())
        if self._auth_kind and (not auth_headers or not all(auth_headers.values())):
            raise self._unavailable(
                getattr(self.injector, "last_failure", None) or "no credential acquired")
        headers.update(auth_headers)
        version = proto.request_protocol_version(msg)
        if version is not None:
            # Modern: mirror the request's metadata into HTTP headers so gateways
            # can route/authorize without parsing the body. Protocol-level
            # sessions are retired in this era, so no ``Mcp-Session-Id``.
            headers.update(proto.http_metadata_headers(msg, version))
        elif self._session_id:
            # Legacy: replay the session id captured from the handshake response.
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    def _post(self, headers: dict[str, str], body: bytes) -> tuple[int, dict[str, str], str]:
        req = urllib.request.Request(self._url, data=body, headers=headers, method="POST")
        try:
            with _opener.open(req, timeout=self.cfg.timeout) as resp:
                text = resp.read().decode("utf-8", errors="replace")
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, text
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, text

    async def send(self, msg: dict[str, Any]) -> None:
        async with self._lock:
            await self._send_locked(msg)

    async def _send_locked(self, msg: dict[str, Any], *, retried: bool = False) -> None:
        await self._ensure_url_resolved()
        try:
            headers = await self._base_headers(msg)
        except CredentialUnavailableError as exc:
            # Never fall back to an anonymous request: upstream would answer an
            # opaque 401 that hides the real (credential-source) failure.
            log.error("not sending request upstream: %s", exc)
            await self._error(msg, str(exc), data=dict(CREDENTIAL_UNAVAILABLE_DATA))
            return
        body = json.dumps(msg).encode("utf-8")
        try:
            status, resp_headers, text = await asyncio.to_thread(self._post, headers, body)
        except (TimeoutError, urllib.error.URLError, OSError) as exc:
            log.error("upstream POST failed: %s", exc)
            await self._error(msg, f"HTTP error: {exc}")
            return

        sid = resp_headers.get("mcp-session-id")
        if sid:
            self._session_id = sid

        if status == 401 and not retried:
            log.info("401 from upstream -- refreshing credential and retrying")
            await self.injector.invalidate()
            await self._send_locked(msg, retried=True)
            return

        if status == 202:  # notification accepted, no body
            return

        if status >= 400:
            # A 4xx on the ``server/discover`` **negotiation probe** is the
            # expected "this upstream is legacy" signal: a legacy Streamable-HTTP
            # MCP rejects the modern ``MCP-Protocol-Version`` header (ADO, for
            # one, answers 400 "header value not supported"), and the one-shot
            # client's ``auto`` negotiation falls back to the ``initialize``
            # handshake. Log that at debug so a dual-era connection to a legacy
            # server doesn't spew an error on every call; keep ERROR for a 4xx on
            # a real request (a genuine failure the caller needs to see). Set
            # ``server.protocol: legacy`` to skip the probe entirely.
            if msg.get("method") == "server/discover":
                log.debug("server/discover probe rejected (HTTP %s) -- "
                          "treating upstream as legacy", status)
            else:
                log.error("upstream HTTP %s: %s", status, text[:200])
            await self._error(msg, f"HTTP {status}")
            return

        await self._dispatch_body(resp_headers.get("content-type", ""), text)

    async def _dispatch_body(self, content_type: str, text: str) -> None:
        if "text/event-stream" in content_type:
            for evt in parse_sse_events(text):
                obj = _safe_json(evt.data)
                if obj is not None:
                    await self._emit_message(obj)
        elif text.strip():
            obj = _safe_json(text)
            if obj is not None:
                await self._emit_message(obj)

    async def _error(self, msg: dict[str, Any], message: str, *,
                     data: dict[str, Any] | None = None) -> None:
        mid = msg.get("id")
        if mid is None:
            return
        error: dict[str, Any] = {"code": -32603, "message": message}
        if data is not None:
            error["data"] = data
        await self._emit_message({"jsonrpc": "2.0", "id": mid, "error": error})


def _safe_json(text: str) -> dict[str, Any] | None:
    try:
        obj: dict[str, Any] | None = json.loads(text)
        return obj
    except json.JSONDecodeError:
        log.warning("non-JSON upstream payload: %s", text[:200])
        return None
