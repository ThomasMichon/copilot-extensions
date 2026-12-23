"""One-shot upstream MCP client: connect, initialize, list/call, exit.

The bridge (:mod:`agent_mcp.bridge`) keeps a long-lived stdio session that
proxies a *client's* JSON-RPC traffic to one upstream. The **materialize** and
**call** verbs need the opposite shape: drive the upstream *ourselves* for a
single, stateless interaction -- fetch the tool catalog, or invoke one tool --
then tear down.

:class:`OneShotSession` reuses the same transport + auth-injector stack as the
bridge (so http/sse/stdio and credential injection all behave identically), adds
the MCP ``initialize`` handshake the bridge normally relays from its client, and
exposes two calls: :meth:`list_tools` and :meth:`call_tool`. It is the execution
substrate under ``agent-mcp call`` and the introspection step of
``agent-mcp materialize``.

There is deliberately **no per-call daemon** here: a one-shot connect avoids the
per-session ``uv run``/``npx`` cold-start that a resident MCP server pays, while
still being a live stdio/http session (a future ``agent-mcp serve`` can hold the
connection warm; the stubs fall back to this path when it is absent).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from . import __version__
from . import protocol as proto
from .auth import build_injector
from .auth.base import (
    CREDENTIAL_UNAVAILABLE_DATA,
    CredentialUnavailableError,
    is_credential_unavailable,
)
from .config import BridgeConfig, ToolFilter
from .decorators import build_decorators
from .decorators._catalog import fetch_all_tools
from .decorators.base import BridgeContext
from .pipeline import Pipeline, UpstreamClient
from .routing_errors import RoutingError
from .transports import AdmissionTimeoutError, Transport, build_transport

if TYPE_CHECKING:
    from .auth import AuthInjector
    from .routing import RoutedCore

log = logging.getLogger("agent-mcp.client")

# The client identity stamped on the legacy ``initialize`` and on every modern
# request's ``_meta`` (``io.modelcontextprotocol/clientInfo``).
CLIENT_INFO = {"name": "agent-mcp", "version": __version__}

# Legacy handshake revision, retained as a module constant for backward
# compatibility. Era selection now lives in :mod:`agent_mcp.protocol`: a
# one-shot negotiates modern (per-request ``_meta``) vs. legacy (``initialize``)
# based on the bridge's ``server.protocol`` and a ``server/discover`` probe.
PROTOCOL_VERSION = proto.LEGACY


class UpstreamError(RuntimeError):
    """An upstream returned a JSON-RPC error (carries the error mapping)."""

    def __init__(self, message: str, *, code: int | None = None,
                 data: object | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


def filter_tools(tools: list[dict[str, Any]], flt: ToolFilter) -> list[dict[str, Any]]:
    """Apply the bridge config's allow/deny filter to a raw tool list."""
    if not flt.active:
        return list(tools)
    kept = []
    for t in tools:
        name = t.get("name", "") if isinstance(t, dict) else ""
        if tool_visible(name, flt):
            kept.append(t)
    return kept


def tool_visible(name: str, flt: ToolFilter) -> bool:
    """Whether ``name`` survives the bridge's top-level tool filter."""
    if not flt.active:
        return True
    import fnmatch

    if flt.deny and any(fnmatch.fnmatchcase(name, pattern) for pattern in flt.deny):
        return False
    return not flt.allow or any(
        fnmatch.fnmatchcase(name, pattern) for pattern in flt.allow
    )


class OneShotSession:
    """Drive one upstream MCP for a single stateless interaction.

    Usage::

        async with OneShotSession(cfg) as sess:
            tools = await sess.list_tools()
            result = await sess.call_tool("create_issue", {"title": "x"})

    A ``transport`` may be injected (tests, or a pre-built connection); otherwise
    it is constructed from ``cfg`` exactly as the bridge would.

    ``on_stage``, when given, is called with a short stage name (``"auth"``,
    ``"transport-connect"``, ``"handshake"``, ``"ready"``) as each connection
    layer is *entered* -- not necessarily completed, since a failure inside a
    layer raises before the next stage name is reached. :attr:`stage` always
    holds the last-entered stage name, so a caller that catches an exception
    from ``__aenter__`` can read ``session.stage`` to learn which connectivity
    layer actually failed (used by ``agent-mcp diagnose``).

    An ``injector`` may also be supplied so a caller that retries opens (the
    ``serve`` warm pool) keeps one injector -- and so its credential-failure
    cooldown -- across sessions instead of re-running a failing source on every
    attempt. :attr:`injector` exposes the one in use after ``__aenter__``.
    """

    def __init__(
        self,
        cfg: BridgeConfig,
        *,
        transport: Transport | None = None,
        injector: AuthInjector | None = None,
        on_stage: Callable[[str], None] | None = None,
    ) -> None:
        self.cfg = cfg
        self._transport = transport
        self._injector = injector
        self._client: UpstreamClient | None = None
        self._ctx: BridgeContext | None = None
        self._pipeline: Pipeline | None = None
        self._server_info: dict[str, Any] = {}
        # Negotiated era: ``_modern`` True once we've settled on a per-request
        # metadata revision; ``_protocol_version`` is the concrete revision we
        # then stamp on / speak.
        self._modern: bool = False
        self._protocol_version: str = proto.LEGACY
        self._on_stage = on_stage
        self.stage: str = "init"
        self._router: RoutedCore | None = None

    @property
    def injector(self) -> AuthInjector | None:
        """The auth injector this session built or was given (``None`` if routed/unopened)."""
        return self._injector

    def _set_stage(self, name: str) -> None:
        self.stage = name
        if self._on_stage is not None:
            self._on_stage(name)

    async def __aenter__(self) -> OneShotSession:
        if self.cfg.routing is not None:
            from .routing import RoutedCore

            if self._transport is not None:
                raise ValueError("routed sessions cannot use one unqualified transport")
            self._router = RoutedCore(self.cfg)
            self._ctx = BridgeContext(
                new_id=self._router.new_id, emit_to_client=lambda _m: None)
            self._pipeline = Pipeline(
                build_decorators(self.cfg, self._ctx), self._router.handle)
            self._set_stage("ready")
            return self
        self._set_stage("auth")
        injector = self._injector or build_injector(self.cfg)
        self._injector = injector
        self._set_stage("transport-connect")
        transport = self._transport or build_transport(self.cfg, injector)
        self._transport = transport
        client = UpstreamClient(transport)
        # We drive the upstream ourselves; server-initiated notifications during a
        # one-shot (e.g. list_changed) have no client to reach -- drop them.
        client.on_unsolicited(lambda _msg: None)
        self._client = client
        self._ctx = BridgeContext(new_id=client.new_id, emit_to_client=lambda _m: None)
        # `call_tool` routes through the SAME `decorators:` pipeline the
        # long-lived bridge runs -- a one-shot (`agent-mcp call`, and the
        # introspection step of `materialize`) must honor `gate`/`input_gate`/
        # `transform`/etc. too, not just the legacy top-level `tools:` filter
        # (still checked separately below). The pipeline's `core` is this same
        # bounded `_request` + `_prepare`, so a decorator's own upstream calls
        # (e.g. `gate`'s preflight) get the identical timeout/era handling as
        # a direct call.
        self._pipeline = Pipeline(
            build_decorators(self.cfg, self._ctx),
            core=self._pipeline_core,
        )

        try:
            # ``_negotiate`` already bounds each individual JSON-RPC request via
            # ``_request``'s ``cfg.timeout`` -- but ``transport.start()`` itself
            # (subprocess spawn, auth-injector command, pipe setup) had no bound
            # at all. A hung/slow spawn there (observed live: an upstream launch
            # that never even forked a child) left __aenter__ suspended forever.
            # Since a resident ``serve`` daemon opens sessions while holding a
            # per-bridge lock (WarmPool), one such hang doesn't just fail one
            # call -- it wedges every subsequent call to that bridge
            # permanently, with no way to recover short of restarting the
            # daemon (see the downstream tracker). Bound just this step under the
            # same ``cfg.timeout`` already used for individual requests --
            # deliberately *not* wrapping ``_negotiate()`` here too, since that
            # would race the outer bound against the inner per-request bound
            # ``_negotiate`` already applies and could swallow its more
            # specific "did not respond" error under a generic one.
            await asyncio.wait_for(transport.start(), timeout=self.cfg.timeout)
            self._set_stage("handshake")
            await self._negotiate()
            self._set_stage("ready")
        except BaseException as exc:
            # __aexit__ is not called when __aenter__ raises, so tear the
            # transport down here or a spawned upstream child would leak.
            await self._teardown()
            if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
                raise UpstreamError(
                    f"upstream transport did not start within {self.cfg.timeout}s"
                ) from exc
            raise
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self._teardown()

    async def _teardown(self) -> None:
        pipeline, router, client, transport = (
            self._pipeline, self._router, self._client, self._transport,
        )
        try:
            if pipeline is not None:
                await pipeline.aclose()
        finally:
            try:
                if router is not None:
                    await router.aclose()
            finally:
                if client is not None:
                    client.fail_pending("one-shot session closing")
                if transport is not None:
                    try:
                        await transport.end_input()
                    finally:
                        await transport.aclose()

    async def force_close_transport(self) -> None:
        """Close/reap the owned transport or router targets directly after a timed-out teardown."""
        if self._client is not None:
            self._client.fail_pending("one-shot session force-closing")
        if self._router is not None:
            router_any: Any = self._router
            sessions = list(router_any._sessions.values())
            router_any._sessions.clear()
            router_any._session_configs.clear()
            if sessions:
                await asyncio.gather(
                    *(s.force_close_transport() for s in sessions),
                    return_exceptions=True,
                )
        if self._transport is not None:
            await self._transport.aclose()

    async def _negotiate(self) -> None:
        """Settle the upstream's protocol era before any list/call.

        ``server.protocol`` forces an era when set (``modern``/``legacy`` or an
        explicit revision); otherwise (``auto``) we probe with
        ``server/discover`` and fall back to the legacy ``initialize`` handshake
        on any non-modern outcome, per the spec's stdio/HTTP fallback rules.
        """
        forced = self.cfg.server.forced_version()
        if forced is not None:
            if proto.is_modern(forced):
                self._enter_modern(forced)
            else:
                await self._legacy_initialize(forced)
            return
        await self._auto_negotiate()

    async def _auto_negotiate(self) -> None:
        """Probe with ``server/discover``; fall back to ``initialize`` on legacy.

        Three outcomes (spec): a ``DiscoverResult`` -> modern; a recognized
        ``UnsupportedProtocolVersionError`` -> modern (pick a version it lists);
        any other error **or a timeout** -> legacy, fall back to the handshake.
        The fallback must not be keyed to one error code.
        """
        req = {
            "jsonrpc": "2.0",
            "id": self._need_client().new_id(),
            "method": "server/discover",
            "params": {"_meta": proto.client_meta(proto.MODERN, CLIENT_INFO)},
        }
        try:
            resp = await self._request(req)
        except UpstreamError:
            # No response within the timeout -> treat as a legacy server.
            await self._legacy_initialize(proto.LEGACY)
            return

        if isinstance(resp, dict) and self._is_discover_result(resp.get("result")):
            result = resp["result"]
            version = self._pick_version(result.get("supportedVersions"))
            meta = result.get("_meta") or {}
            info = meta.get(proto.META_SERVER_INFO)
            if isinstance(info, dict):
                self._server_info = info
            self._enter_modern(version)
            return

        if isinstance(resp, dict) and proto.is_unsupported_version_error(resp):
            data = (resp.get("error") or {}).get("data") or {}
            version = self._pick_version(data.get("supported"))
            self._enter_modern(version)
            return

        # Any other outcome -- a JSON-RPC error (e.g. a legacy HTTP server's 400
        # rejecting the modern MCP-Protocol-Version header, or a 404/parse error),
        # or an empty/ill-formed result a legacy stdio server returns for the
        # unknown ``server/discover`` method -- means the server is legacy. Fall
        # back to the ``initialize`` handshake. This is an expected negotiation
        # outcome, not an error (the transport logs the probe rejection at debug).
        log.debug("server/discover did not yield a DiscoverResult -- "
                  "falling back to the legacy initialize handshake")
        await self._legacy_initialize(proto.LEGACY)

    @staticmethod
    def _is_discover_result(result: object) -> bool:
        """Whether a ``server/discover`` result is a well-formed ``DiscoverResult``.

        Requires the ``supportedVersions`` list: a legacy server that answers the
        unknown method with an empty ``{}`` result must **not** be mistaken for a
        modern one (that would skip the handshake and lose ``serverInfo``).
        """
        return isinstance(result, dict) and isinstance(
            result.get("supportedVersions"), list)

    def _pick_version(self, supported: object) -> str:
        """Choose a mutually supported version from a server's advertised list.

        Prefers our own newest-first :data:`SUPPORTED_VERSIONS` order; falls back
        to the server's first entry, then to :data:`MODERN` when nothing overlaps
        (we probed modern, so proceed optimistically).
        """
        server_versions = [v for v in supported if isinstance(v, str)] \
            if isinstance(supported, list) else []
        for ours in proto.SUPPORTED_VERSIONS:
            if ours in server_versions:
                return ours
        return server_versions[0] if server_versions else proto.MODERN

    def _enter_modern(self, version: str) -> None:
        """Record that the upstream speaks modern ``version`` (no handshake)."""
        self._modern = True
        self._protocol_version = version
        log.debug("upstream negotiated modern protocol %s", version)

    async def _legacy_initialize(self, version: str) -> None:
        """Run the legacy ``initialize`` / ``notifications/initialized`` handshake."""
        self._modern = False
        self._protocol_version = version
        client = self._need_client()
        init_req = {
            "jsonrpc": "2.0",
            "id": client.new_id(),
            "method": "initialize",
            "params": {
                "protocolVersion": version,
                "capabilities": {},
                "clientInfo": CLIENT_INFO,
            },
        }
        resp = await self._request(init_req)
        if isinstance(resp, dict):
            if "error" in resp:
                _raise_error(resp["error"], context="initialize")
            result = resp.get("result")
            if isinstance(result, dict):
                self._server_info = result.get("serverInfo") or {}
        # The initialized notification has no id and expects no reply.
        await self._request({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _prepare(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Adapt a copy to the upstream era without changing caller metadata."""
        msg = dict(msg)
        params = msg.get("params")
        if isinstance(params, dict):
            params = dict(params)
            msg["params"] = params
            meta = params.get("_meta")
            if isinstance(meta, dict):
                meta = dict(meta)
                params["_meta"] = meta
                if not self._modern:
                    # Downstream wire metadata must not select this upstream's HTTP era.
                    for key in (
                        proto.META_PROTOCOL_VERSION,
                        proto.META_CLIENT_INFO,
                        proto.META_CLIENT_CAPABILITIES,
                    ):
                        meta.pop(key, None)
        if self._modern:
            proto.inject_client_meta(msg, self._protocol_version, CLIENT_INFO)
        return msg

    def _need_client(self) -> UpstreamClient:
        if self._client is None:
            raise RuntimeError("OneShotSession used outside its async context")
        return self._client

    async def _pipeline_core(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """The ``Next``-shaped upstream core for :attr:`_pipeline` -- identical
        request stamping/timeout handling as a direct :meth:`_request`, so a
        decorator's own upstream calls (e.g. ``gate``'s preflight) behave the
        same as ``call_tool``'s own outer request."""
        return await self._request(self._prepare(msg))

    def _need_pipeline(self) -> Pipeline:
        if self._pipeline is None:
            raise RuntimeError("OneShotSession used outside its async context")
        return self._pipeline

    async def _request(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Send one upstream request under a bounded timeout.

        Unlike the long-lived bridge, a one-shot must never block forever on a
        dead or silent upstream (a crashed stdio child, a hung endpoint). A
        request that carries an ``id`` is bounded by ``cfg.timeout``; a
        notification (no reply expected) is sent without waiting.

        Credentials are primed *before* that deadline starts: credential
        sources carry their own timeouts (equal to ``cfg.timeout`` by default),
        so acquiring inside the request deadline would cancel a hung source just
        before it could time out and record why -- surfacing a generic upstream
        timeout and bypassing the negative cache on the next request. Waiting to
        *start* priming (queued behind another request on the same transport)
        is not acquisition: it shares ``cfg.timeout`` with the send, so a queued
        request still fails within its deadline.

        A credential failure (while priming, or the transport's locally tagged
        refusal to send anonymously) raises :class:`UpstreamError` carrying the
        cause, so callers that read only ``result`` -- e.g. ``tools/list``
        pagination -- cannot mistake it for an empty upstream answer.
        """
        client = self._need_client()
        if msg.get("id") is None:
            return await client.request(msg)
        method = str(msg.get("method", "request"))
        timed_out = f"{method}: upstream did not respond within {self.cfg.timeout}s"
        waited = 0.0
        if self._transport is not None:
            try:
                waited = await self._transport.prime_credentials(
                    admission_timeout=self.cfg.timeout)
            except AdmissionTimeoutError as exc:
                raise UpstreamError(timed_out) from exc
            except CredentialUnavailableError as exc:
                # Same sanitized cause (and tag) as the transport's refusal to
                # send, so a first failure reads like its negatively cached retries.
                log.error("not sending %s upstream: %s", method, exc)
                raise UpstreamError(f"{method}: {exc}", code=-32603,
                                    data=dict(CREDENTIAL_UNAVAILABLE_DATA)) from exc
            except Exception as exc:
                log.error("upstream send failed: %s", exc)
                if isinstance(exc, RoutingError):  # keep its routed contract code/data
                    raise UpstreamError(f"{method}: {exc}", code=exc.code,
                                        data=exc.data) from exc
                raise UpstreamError(f"{method}: upstream send failed: {exc}", code=-32603,
                                    data=dict(CREDENTIAL_UNAVAILABLE_DATA)) from exc
        try:
            resp = await asyncio.wait_for(client.request(msg),
                                          timeout=max(self.cfg.timeout - waited, 0.0))
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise UpstreamError(timed_out) from exc
        if isinstance(resp, dict) and is_credential_unavailable(resp.get("error")):
            _raise_error(resp["error"], context=method)
        return resp

    async def _paginated_request(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """The ``Next``-shaped callable handed to :func:`fetch_all_tools`."""
        return await self._request(self._prepare(msg))

    @property
    def server_info(self) -> dict[str, Any]:
        """The upstream's ``serverInfo`` from initialize/discover (may be empty)."""
        return self._server_info

    @property
    def protocol_version(self) -> str:
        """The negotiated upstream protocol revision."""
        return self._protocol_version

    @property
    def is_modern(self) -> bool:
        """Whether the upstream negotiated a modern (per-request metadata) era."""
        return self._modern

    async def list_tools(self) -> list[dict[str, Any]]:
        """Fetch the full (paginated) upstream catalog, honoring the tool filter."""
        if self._router is not None:
            return await self._routed_tools()
        self._need_client()
        if self._ctx is None:
            raise RuntimeError("OneShotSession used outside its async context")
        tools = await fetch_all_tools(self._paginated_request, self._ctx)
        return filter_tools(tools, self.cfg.tools)

    async def list_tools_checked(self) -> list[dict[str, Any]]:
        """Like :meth:`list_tools`, but raises :class:`UpstreamError` on any
        malformed or error ``tools/list`` response instead of silently
        truncating the catalog.

        :func:`agent_mcp.decorators._catalog.fetch_all_tools` treats *any*
        response missing a well-formed top-level ``result`` -- a genuine
        upstream JSON-RPC ``error``, a non-dict response, or a ``result`` that
        isn't a mapping -- as "no more pages" and returns whatever it already
        collected (possibly an empty list); only the transport's locally tagged
        credential-unavailable error is raised instead. That's the right
        lenient default for a live decorator (``defer``/``code-mode``)
        mid-session, but it
        means a caller that needs to know the catalog fetch itself *failed*
        (``agent-mcp diagnose``) cannot tell a healthy empty catalog from a
        broken one via :meth:`list_tools` alone. This variant duplicates the
        same bounded pagination loop, treating every one of those shapes as a
        hard failure rather than an early, silent stop.
        """
        if self._router is not None:
            return await self._routed_tools()
        client = self._need_client()
        if self._ctx is None:
            raise RuntimeError("OneShotSession used outside its async context")
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(100):  # same safety bound as fetch_all_tools' _PAGE_LIMIT
            params: dict[str, str] = {"cursor": cursor} if cursor else {}
            req = {"jsonrpc": "2.0", "id": client.new_id(), "method": "tools/list",
                   "params": params}
            resp = await self._paginated_request(req)
            if isinstance(resp, dict) and "error" in resp:
                _raise_error(resp["error"], context="tools/list")
            if not isinstance(resp, dict) or not isinstance(resp.get("result"), dict):
                raise UpstreamError(
                    f"tools/list: malformed response (expected a 'result' "
                    f"object, got {resp!r})"
                )
            result = resp["result"]
            page = result.get("tools")
            if not isinstance(page, list):
                raise UpstreamError(
                    f"tools/list: malformed response (expected 'result.tools' "
                    f"to be a list, got {page!r})"
                )
            for entry in page:
                if not isinstance(entry, dict):
                    raise UpstreamError(
                        f"tools/list: malformed response (expected every "
                        f"'result.tools' entry to be an object, got {entry!r})"
                    )
                tools.append(entry)
            cursor = result.get("nextCursor")
            if not cursor:
                break
        if cursor and self.cfg.routed_target:
            raise UpstreamError("routing compatibility error: catalog pagination exceeds bound")
        return filter_tools(tools, self.cfg.tools)

    async def _routed_tools(self) -> list[dict[str, Any]]:
        if self._router is None:
            raise RuntimeError("OneShotSession is not routed")
        try:
            return filter_tools(await self._router.catalog(), self.cfg.tools)
        except RoutingError as exc:
            raise UpstreamError(str(exc), code=exc.code, data=exc.data) from exc

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Invoke one tool; return the ``tools/call`` result mapping.

        Raises :class:`UpstreamError` on a JSON-RPC error. A tool that reports a
        semantic failure via ``isError`` is returned normally (the caller decides
        the exit code) -- only a protocol-level error raises.
        """
        new_id = self._router.new_id if self._router is not None else self._need_client().new_id
        pipeline = self._need_pipeline()
        if not tool_visible(name, self.cfg.tools):
            raise UpstreamError(
                f"tools/call '{name}': blocked by bridge tools filter",
                code=-32601,
            )
        req = {
            "jsonrpc": "2.0",
            "id": new_id(),
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        }
        resp = await pipeline.handle(req)
        if not isinstance(resp, dict):
            raise UpstreamError(f"no response for tools/call '{name}'")
        if "error" in resp:
            _raise_error(resp["error"], context=f"tools/call '{name}'")
        result = resp.get("result")
        if not isinstance(result, dict):
            raise UpstreamError(f"malformed tools/call result for '{name}'")
        return result


def _raise_error(error: object, *, context: str) -> None:
    if isinstance(error, dict):
        msg = str(error.get("message") or "upstream error")
        raise UpstreamError(f"{context}: {msg}", code=error.get("code"),
                            data=error.get("data"))
    raise UpstreamError(f"{context}: {error}")


def result_text(result: dict[str, Any]) -> str:
    """Concatenate the text ``content`` blocks of a ``tools/call`` result.

    Raw passthrough: the upstream's text content verbatim, joined by newlines.
    Non-text blocks (images, resources) are skipped here -- see
    :func:`result_structured` for the structured channel.
    """
    parts: list[str] = []
    for block in result.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text", "")))
    return "\n".join(parts)


def result_structured(result: dict[str, Any]) -> object | None:
    """The upstream-advertised structured output, if any (never synthesized).

    Returns ``structuredContent`` when the tool provides it; otherwise ``None``.
    We never guess a JSON shape -- structure appears only when the upstream
    itself emits it.
    """
    sc = result.get("structuredContent")
    return sc if sc is not None else None


def result_is_error(result: dict[str, Any]) -> bool:
    """Whether the tool reported a semantic failure (``isError: true``)."""
    return bool(result.get("isError"))
