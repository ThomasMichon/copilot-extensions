"""Resilient on-demand stdio upstream reconnect, catalog caching, and idle reap.

Wraps a restartable :class:`~agent_mcp.transports.stdio.StdioTransport` and
:class:`~agent_mcp.pipeline.UpstreamClient` as the ``core`` of a
:class:`~agent_mcp.pipeline.Pipeline` when opt-in resilience settings are
configured on ``server``:

* ``server.reconnect: "on-demand"`` -- keep the client-facing bridge alive when
  the stdio child exits unexpectedly, answer ``ping`` and cached ``tools/list``
  locally without spawning, and transparently respawn + replay the client's
  ``initialize`` / ``notifications/initialized`` handshake on the next real
  request.
* ``server.lazy: true`` -- defer spawning the stdio child until the first
  request that actually requires a live upstream.
* ``server.upstream_idle_timeout`` -- cleanly reap an idle stdio child after N
  seconds with no in-flight work while keeping the client-facing bridge alive.
* ``server.catalog_cache`` -- optionally persist ``initialize`` and
  ``tools/list`` snapshots to disk so cold starts or offline periods serve the
  last known tool catalog, refreshing and emitting
  ``notifications/tools/list_changed`` when tools change upon reconnect.
* ``server.retry_read_only_tools`` -- allowlist of tool-name patterns safe to
  retry once after a mid-flight disconnect (in addition to MCP
  ``annotations.readOnlyHint: true``). Mutating or unannotated calls are never
  replayed after dispatch.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import fnmatch
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from . import protocol as _proto
from .pipeline import (
    UpstreamClient,
    UpstreamDisconnectedError,
    error_response,
    is_notification,
    result_response,
)
from .resilience_config import (
    RECONNECT_MODES as RECONNECT_MODES,
)
from .resilience_store import (
    CatalogSnapshotStore as CatalogSnapshotStore,
)
from .resilience_store import (
    has_dynamic_auth as _has_dynamic_auth,
)
from .resilience_store import (
    valid_tools_result as _valid_tools_result,
)
from .transports.base import Transport

if TYPE_CHECKING:
    from .config import BridgeConfig

log = logging.getLogger("agent-mcp.resilience")

_PAGE_LIMIT = 100
_MAX_CATALOG_REFRESH_SECONDS = 15.0
_READ_ONLY_METHODS = frozenset({
    "ping",
    "tools/list",
    "resources/list",
    "resources/templates/list",
    "prompts/list",
})


# ---------------------------------------------------------------------------
# Resilient stdio core
# ---------------------------------------------------------------------------


def _tool_call_name(msg: dict[str, Any]) -> str | None:
    if msg.get("method") != "tools/call":
        return None
    params = msg.get("params")
    if not isinstance(params, dict):
        return None
    name = params.get("name")
    return name if isinstance(name, str) else None


def _normalized_tools_json(tools_result: dict[str, Any] | None) -> str | None:
    if not isinstance(tools_result, dict) or not isinstance(tools_result.get("tools"), list):
        return None
    return json.dumps(tools_result["tools"], sort_keys=True, separators=(",", ":"))


def _extract_protocol_meta(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Extract ``io.modelcontextprotocol/*`` keys from ``msg.params._meta``."""
    params = msg.get("params")
    if not isinstance(params, dict):
        return None
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        return None
    extracted = {
        k: copy.deepcopy(v)
        for k, v in meta.items()
        if isinstance(k, str) and k.startswith(_proto.META_PREFIX)
    }
    return extracted or None


class ResilientStdioCore:
    """Pipeline core adding on-demand reconnect, caching, and idle reap."""

    def __init__(
        self,
        cfg: BridgeConfig,
        transport: Transport,
        client: UpstreamClient,
        *,
        emit_to_client: Callable[[dict[str, Any]], Awaitable[None] | None],
    ) -> None:
        self.cfg = cfg
        self.transport = transport
        self.client = client
        self._emit_to_client = emit_to_client
        self._connect_lock = asyncio.Lock()
        self._connect_task: asyncio.Task[None] | None = None
        self._epoch = 0
        self._in_flight = 0
        self._last_activity = 0.0
        self._idle_handle: asyncio.TimerHandle | None = None
        self._idle_reap_task: asyncio.Task[None] | None = None
        self._closing = False

        # Recorded client handshake and negotiated protocol revision for replay.
        self._client_init_params: dict[str, Any] | None = None
        self._client_initialized: dict[str, Any] | None = None
        self._negotiated_protocol_version: str | None = None
        self._last_protocol_meta: dict[str, Any] | None = None
        self._handshake_epoch = -1
        # Rewrite server-initiated request IDs per child epoch so a delayed
        # client response for a retired child cannot collide with a reused ID
        # from a replacement child.
        self._server_request_seq = 0
        self._server_request_map: dict[str, tuple[int, Any]] = {}
        self._client_wire_ids: dict[Any, str] = {}

        # Intercept unsolicited upstream messages to tag server-initiated requests.
        self.client.on_unsolicited(self._on_unsolicited_from_upstream)

        # Cached initialize + tools/list responses and epoch-bound readOnlyHint index.
        self._cached_init_result: dict[str, Any] | None = None
        self._cached_tools_result: dict[str, Any] | None = None
        self._tools_updated_at: float | None = None
        self._tool_annotations: dict[str, dict[str, Any]] = {}
        self._annotations_epoch = -1
        self._catalog_invalidation_seq = 0
        self._store: CatalogSnapshotStore | None = None
        if cfg.server.catalog_cache.enabled:
            if _has_dynamic_auth(cfg) and not cfg.server.catalog_cache.path:
                log.debug(
                    "skipping automatic persisted catalog cache for dynamic auth "
                    "without explicit catalog_cache.path"
                )
            else:
                self._store = CatalogSnapshotStore(cfg)

    async def _on_unsolicited_from_upstream(self, msg: dict[str, Any]) -> None:
        out = msg
        method = msg.get("method")
        if "method" in msg and msg.get("id") is not None:
            self._server_request_seq += 1
            wrapped_id = f"amcp-srv-{self._epoch}-{self._server_request_seq}"
            self._server_request_map[wrapped_id] = (self._epoch, msg["id"])
            self._cancel_idle_timer()
            out = {**msg, "id": wrapped_id}
        elif method == "notifications/tools/list_changed":
            # Invalidate cached readOnlyHint retry trust until tools/list is
            # freshly fetched after this notification.
            self._catalog_invalidation_seq += 1
            self._annotations_epoch = -1
        elif method == "notifications/cancelled":
            params = msg.get("params")
            if isinstance(params, dict) and "requestId" in params:
                orig_id = params["requestId"]
                match = next(
                    (
                        wid
                        for wid, (ep, oid) in self._server_request_map.items()
                        if ep == self._epoch and oid == orig_id
                    ),
                    None,
                )
                if match is not None:
                    self._server_request_map.pop(match, None)
                    out = {**msg, "params": {**params, "requestId": match}}
                    if not self._server_request_map and self._in_flight == 0:
                        self._arm_idle_timer()
                else:
                    return
        res = self._emit_to_client(out)
        if res is not None:
            await res

    @property
    def _reconnect_enabled(self) -> bool:
        return self.cfg.server.reconnect == "on-demand"

    def _is_connected(self) -> bool:
        return self.transport.is_connected

    def _touch_activity(self) -> None:
        self._last_activity = time.monotonic()

    def _cancel_idle_timer(self) -> None:
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None

    def _has_active_work(self) -> bool:
        return self._in_flight > 0 or bool(self._server_request_map)

    def _arm_idle_timer(self) -> None:
        self._cancel_idle_timer()
        timeout = self.cfg.server.upstream_idle_timeout
        if timeout <= 0 or self._closing or not self._is_connected() or self._has_active_work():
            return
        loop = asyncio.get_running_loop()
        expected_epoch = self._epoch

        def _trigger() -> None:
            self._idle_handle = None
            if self._closing or self._has_active_work() or self._epoch != expected_epoch:
                return
            self._idle_reap_task = asyncio.create_task(self._reap_idle_upstream(expected_epoch))

        self._idle_handle = loop.call_later(timeout, _trigger)

    async def _reap_idle_upstream(self, expected_epoch: int) -> None:
        timeout = self.cfg.server.upstream_idle_timeout
        async with self._connect_lock:
            if (
                self._closing
                or self._has_active_work()
                or self._epoch != expected_epoch
                or not self._is_connected()
            ):
                return
            elapsed = time.monotonic() - self._last_activity
            if elapsed < timeout - 0.01:
                self._arm_idle_timer()
                return
            log.info(
                "upstream '%s' idle for %.1fs; closing child (bridge stays alive)",
                self.cfg.name or self.cfg.server.launch_desc,
                elapsed,
            )
            await self.transport.aclose()

    def _index_tool_annotations(self, tools_result: dict[str, Any] | None) -> None:
        self._tool_annotations.clear()
        if not isinstance(tools_result, dict):
            return
        tools = tools_result.get("tools")
        if not isinstance(tools, list):
            return
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            name = tool.get("name")
            ann = tool.get("annotations")
            if isinstance(name, str) and isinstance(ann, dict):
                self._tool_annotations[name] = dict(ann)

    def _persist_snapshot(self) -> None:
        if self._store is not None:
            self._store.save(
                self._cached_init_result,
                self._cached_tools_result,
                tools_updated_at=self._tools_updated_at,
            )

    async def _update_tools_cache(
        self,
        tools_result: dict[str, Any],
        *,
        emit_if_changed: bool,
        invalidation_seq: int | None = None,
    ) -> None:
        if not _valid_tools_result(tools_result):
            return
        prev_json = _normalized_tools_json(self._cached_tools_result)
        new_copy = copy.deepcopy(tools_result)
        new_json = _normalized_tools_json(new_copy)
        self._cached_tools_result = new_copy
        self._tools_updated_at = time.time()
        self._index_tool_annotations(new_copy)
        if invalidation_seq is None or invalidation_seq == self._catalog_invalidation_seq:
            self._annotations_epoch = self._epoch
        else:
            self._annotations_epoch = -1
        self._persist_snapshot()
        if emit_if_changed and prev_json is not None and new_json != prev_json:
            res = self._emit_to_client(
                {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
            )
            if res is not None:
                await res

    def _is_retryable_request(self, msg: dict[str, Any]) -> bool:
        method = msg.get("method")
        if method in _READ_ONLY_METHODS:
            return True
        if method != "tools/call":
            return False
        name = _tool_call_name(msg)
        if not name:
            return False
        if any(
            fnmatch.fnmatchcase(name, pat)
            for pat in self.cfg.server.retry_read_only_tools
        ):
            return True
        if self._annotations_epoch != self._epoch:
            return False
        ann = self._tool_annotations.get(name)
        return isinstance(ann, dict) and ann.get("readOnlyHint") is True

    async def start(self) -> None:
        """Load persisted cache (if configured) and optionally start upstream."""
        if self._store is not None:
            init_res, tools_res, tools_ts = self._store.load()
            self._cached_init_result = init_res
            if isinstance(init_res, dict) and isinstance(init_res.get("protocolVersion"), str):
                self._negotiated_protocol_version = init_res["protocolVersion"]
            self._cached_tools_result = tools_res
            self._tools_updated_at = tools_ts
            self._index_tool_annotations(tools_res)

        if self.cfg.server.lazy:
            return

        try:
            await asyncio.wait_for(self.transport.start(), timeout=self.cfg.timeout)
        except (TimeoutError, asyncio.TimeoutError) as exc:
            if not self._reconnect_enabled:
                raise RuntimeError(
                    f"upstream transport did not start within {self.cfg.timeout}s"
                ) from exc
            log.warning(
                "initial upstream start timed out after %gs; "
                "staying alive for on-demand reconnect",
                self.cfg.timeout,
            )
            return
        except Exception as exc:
            if not self._reconnect_enabled:
                raise
            log.warning(
                "initial upstream start failed (%s); staying alive for on-demand reconnect",
                exc,
            )
            return

        self._epoch += 1
        self._touch_activity()
        self._arm_idle_timer()

    async def _send_bounded(
        self,
        msg: dict[str, Any],
        *,
        timeout: float | None = None,
        track_client_cancel: bool = True,
    ) -> dict[str, Any] | None:
        limit = self.cfg.timeout if timeout is None else timeout
        orig_id = msg.get("id")
        if "method" not in msg or orig_id is None:
            return await asyncio.wait_for(self.client.request(msg), timeout=limit)
        wire_id = self.client.new_id()
        wire_msg = {**msg, "id": wire_id}
        if track_client_cancel:
            self._client_wire_ids[orig_id] = wire_id
        try:
            resp = await asyncio.wait_for(self.client.request(wire_msg), timeout=limit)
        except (TimeoutError, asyncio.TimeoutError):
            self.client.cancel_pending(wire_id)
            raise
        finally:
            if track_client_cancel and self._client_wire_ids.get(orig_id) == wire_id:
                self._client_wire_ids.pop(orig_id, None)
        if isinstance(resp, dict):
            return {**resp, "id": orig_id}
        return resp

    async def _replay_handshake(self) -> None:
        if self._client_init_params is None:
            return
        init_req = {
            "jsonrpc": "2.0",
            "id": self.client.new_id(),
            "method": "initialize",
            "params": copy.deepcopy(self._client_init_params),
        }
        resp = await self._send_bounded(init_req, track_client_cancel=False)
        if not isinstance(resp, dict) or not isinstance(resp.get("result"), dict):
            err = resp.get("error") if isinstance(resp, dict) else resp
            raise RuntimeError(f"upstream initialize replay failed: {err}")
        replayed_result = resp["result"]
        replayed_ver = replayed_result.get("protocolVersion")
        if (
            self._negotiated_protocol_version is not None
            and isinstance(replayed_ver, str)
            and replayed_ver != self._negotiated_protocol_version
        ):
            raise RuntimeError(
                "upstream protocolVersion changed across reconnect "
                f"(expected {self._negotiated_protocol_version!r}, got {replayed_ver!r}); "
                "transparent continuation is unsafe"
            )
        if self._negotiated_protocol_version is None and isinstance(replayed_ver, str):
            self._negotiated_protocol_version = replayed_ver
        self._cached_init_result = copy.deepcopy(replayed_result)
        self._persist_snapshot()
        if self._client_initialized is not None:
            await self._send_bounded(copy.deepcopy(self._client_initialized))
        self._handshake_epoch = self._epoch

    async def _fetch_complete_catalog(
        self,
        *,
        first_page: dict[str, Any] | None = None,
        protocol_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Collect a complete paginated ``tools/list`` snapshot under one deadline."""
        budget = min(self.cfg.timeout, _MAX_CATALOG_REFRESH_SECONDS)
        deadline = time.monotonic() + budget
        meta = protocol_meta if protocol_meta is not None else self._last_protocol_meta

        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        last_result: dict[str, Any] | None = None
        pages_left = _PAGE_LIMIT

        if first_page is not None:
            page = first_page.get("tools")
            if not isinstance(page, list):
                return None
            tools.extend(t for t in page if isinstance(t, dict))
            last_result = first_page
            raw_cursor = first_page.get("nextCursor")
            cursor = raw_cursor if isinstance(raw_cursor, str) and raw_cursor else None
            pages_left -= 1
            if not cursor:
                merged = {k: v for k, v in last_result.items() if k != "nextCursor"}
                merged["tools"] = tools
                return merged

        for _ in range(pages_left):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                log.warning(
                    "catalog refresh exceeded %.1fs total budget; retaining previous snapshot",
                    budget,
                )
                return None
            params: dict[str, Any] = {"cursor": cursor} if cursor else {}
            if meta:
                params["_meta"] = copy.deepcopy(meta)
            req = {
                "jsonrpc": "2.0",
                "id": self.client.new_id(),
                "method": "tools/list",
                "params": params,
            }
            try:
                resp = await self._send_bounded(
                    req, timeout=remaining, track_client_cancel=False
                )
            except Exception as exc:
                log.debug("catalog refresh page failed; retaining previous snapshot: %s", exc)
                return None
            if not isinstance(resp, dict) or not isinstance(resp.get("result"), dict):
                return None
            res = resp["result"]
            page = res.get("tools")
            if not isinstance(page, list):
                return None
            tools.extend(t for t in page if isinstance(t, dict))
            last_result = res
            raw_cursor = res.get("nextCursor")
            cursor = raw_cursor if isinstance(raw_cursor, str) and raw_cursor else None
            if not cursor:
                merged = {k: v for k, v in last_result.items() if k != "nextCursor"}
                merged["tools"] = tools
                return merged

        log.warning("catalog refresh exceeded %d pages; retaining previous snapshot", _PAGE_LIMIT)
        return None

    async def _refresh_catalog(self, *, protocol_meta: dict[str, Any] | None = None) -> None:
        """Best-effort bounded catalog refresh after reconnect; emits list_changed on diff."""
        seq_before = self._catalog_invalidation_seq
        merged = await self._fetch_complete_catalog(protocol_meta=protocol_meta)
        if merged is not None:
            await self._update_tools_cache(
                merged, emit_if_changed=True, invalidation_seq=seq_before
            )

    def _should_refresh_catalog(self) -> bool:
        if self._cached_tools_result is not None or self._store is not None:
            return True
        if isinstance(self._cached_init_result, dict):
            caps = self._cached_init_result.get("capabilities")
            if isinstance(caps, dict) and "tools" in caps:
                return True
        return False

    async def _run_connect_attempt(
        self,
        *,
        failed_epoch: int | None,
        skip_handshake: bool,
        protocol_meta: dict[str, Any] | None,
    ) -> None:
        async with self._connect_lock:
            if self._closing:
                raise RuntimeError("bridge session is closing")
            already_live = self._is_connected() and (
                failed_epoch is None or self._epoch != failed_epoch
            )
            if already_live:
                if (
                    not skip_handshake
                    and self._client_init_params is not None
                    and self._handshake_epoch != self._epoch
                ):
                    await self._replay_handshake()
                return

            if not self._reconnect_enabled and self._epoch > 0:
                raise RuntimeError("upstream disconnected and server.reconnect is 'none'")

            self._cancel_idle_timer()
            # Settle any old-generation pending futures before cancelling the
            # old reader task so waiting callers never leak into the new epoch.
            self.client.abort_pending("upstream transport reconnecting")
            await self.transport.aclose()
            try:
                await asyncio.wait_for(self.transport.start(), timeout=self.cfg.timeout)
            except (TimeoutError, asyncio.TimeoutError) as exc:
                raise RuntimeError(
                    f"upstream transport did not start within {self.cfg.timeout}s"
                ) from exc

            self._epoch += 1
            self._catalog_invalidation_seq += 1
            self._annotations_epoch = -1
            self._server_request_map.clear()
            reconnected = self._epoch > 1 or self._cached_tools_result is not None
            try:
                if not skip_handshake and self._client_init_params is not None:
                    await self._replay_handshake()
            except Exception:
                self.client.abort_pending("upstream handshake replay failed")
                await self.transport.aclose()
                raise

            self._touch_activity()
            if not skip_handshake and reconnected and self._should_refresh_catalog():
                await self._refresh_catalog(protocol_meta=protocol_meta)
            self._arm_idle_timer()

    async def _ensure_connected(
        self,
        *,
        failed_epoch: int | None = None,
        skip_handshake: bool = False,
        protocol_meta: dict[str, Any] | None = None,
    ) -> None:
        # Single-flight coalescing: concurrent callers share the in-progress
        # attempt's outcome (both success and failure) instead of serially
        # launching N failing spawns during an outage.
        in_flight = self._connect_task
        if in_flight is not None and not in_flight.done():
            await asyncio.shield(in_flight)
            return

        if (
            self._is_connected()
            and (failed_epoch is None or self._epoch != failed_epoch)
            and (
                skip_handshake
                or self._client_init_params is None
                or self._handshake_epoch == self._epoch
            )
        ):
            return

        task = asyncio.create_task(
            self._run_connect_attempt(
                failed_epoch=failed_epoch,
                skip_handshake=skip_handshake,
                protocol_meta=protocol_meta,
            )
        )

        def _on_connect_done(done_task: asyncio.Task[None]) -> None:
            if self._connect_task is done_task:
                self._connect_task = None
            if not done_task.cancelled():
                done_task.exception()

        task.add_done_callback(_on_connect_done)
        self._connect_task = task
        await asyncio.shield(task)

    def _cached_init_compatible(self, client_params: dict[str, Any] | None) -> bool:
        """Whether ``_cached_init_result`` matches the client's requested protocol."""
        if self._cached_init_result is None:
            return False
        req_ver = client_params.get("protocolVersion") if isinstance(client_params, dict) else None
        cached_ver = self._cached_init_result.get("protocolVersion")
        if isinstance(req_ver, str) and req_ver and isinstance(cached_ver, str) and cached_ver:
            return req_ver == cached_ver
        return True

    async def _handle_initialize(self, msg: dict[str, Any]) -> dict[str, Any]:
        params = msg.get("params")
        self._client_init_params = copy.deepcopy(params) if isinstance(params, dict) else {}

        if (
            self.cfg.server.lazy
            and not self._is_connected()
            and self._cached_init_compatible(self._client_init_params)
            and self._cached_init_result is not None
        ):
            return result_response(msg, copy.deepcopy(self._cached_init_result))

        try:
            await self._ensure_connected(skip_handshake=True)
            resp: dict[str, Any] | None = None
            for attempt in (0, 1):
                gen = self._epoch
                self._in_flight += 1
                self._cancel_idle_timer()
                try:
                    resp = await self._send_bounded(msg)
                    break
                except UpstreamDisconnectedError:
                    if attempt == 0 and self._reconnect_enabled:
                        await self._ensure_connected(failed_epoch=gen, skip_handshake=True)
                        continue
                    raise
                finally:
                    self._in_flight -= 1
                    if self._in_flight == 0:
                        self._arm_idle_timer()
            if isinstance(resp, dict) and isinstance(resp.get("result"), dict):
                self._handshake_epoch = self._epoch
                init_result = resp["result"]
                if isinstance(init_result.get("protocolVersion"), str):
                    self._negotiated_protocol_version = init_result["protocolVersion"]
                self._cached_init_result = copy.deepcopy(init_result)
                self._persist_snapshot()
                self._touch_activity()
            if isinstance(resp, dict):
                return resp
            return error_response(msg, "invalid initialize reply")
        except Exception as exc:
            if self._reconnect_enabled and self._cached_init_compatible(
                self._client_init_params
            ):
                cached = self._cached_init_result
                if cached is not None:
                    log.warning(
                        "upstream initialize failed (%s); serving cached initialize result",
                        exc,
                    )
                    return result_response(msg, copy.deepcopy(cached))
            return error_response(msg, f"upstream initialize failed: {exc}")

    async def _handle_tools_list(self, msg: dict[str, Any]) -> dict[str, Any]:
        params = msg.get("params")
        cursor = params.get("cursor") if isinstance(params, dict) else None
        meta = _extract_protocol_meta(msg)
        if not cursor and not self._is_connected() and self._cached_tools_result is not None:
            return result_response(msg, copy.deepcopy(self._cached_tools_result))

        seq_before = self._catalog_invalidation_seq
        resp, transport_failed = await self._dispatch_upstream_ex(
            msg, allow_midflight_retry=True
        )
        if isinstance(resp, dict) and isinstance(resp.get("result"), dict):
            res = resp["result"]
            if not cursor:
                if not res.get("nextCursor"):
                    await self._update_tools_cache(
                        res, emit_if_changed=False, invalidation_seq=seq_before
                    )
                else:
                    self._in_flight += 1
                    self._cancel_idle_timer()
                    try:
                        merged = await self._fetch_complete_catalog(
                            first_page=res, protocol_meta=meta
                        )
                    finally:
                        self._in_flight -= 1
                        if self._in_flight == 0:
                            self._arm_idle_timer()
                    if merged is not None:
                        await self._update_tools_cache(
                            merged, emit_if_changed=False, invalidation_seq=seq_before
                        )
                        return result_response(msg, copy.deepcopy(merged))
            return resp
        if not cursor and transport_failed and self._cached_tools_result is not None:
            return result_response(msg, copy.deepcopy(self._cached_tools_result))
        return resp

    async def _dispatch_upstream(
        self, msg: dict[str, Any], *, allow_midflight_retry: bool | None = None
    ) -> dict[str, Any]:
        resp, _ = await self._dispatch_upstream_ex(
            msg, allow_midflight_retry=allow_midflight_retry
        )
        return resp

    async def _dispatch_upstream_ex(
        self, msg: dict[str, Any], *, allow_midflight_retry: bool | None = None
    ) -> tuple[dict[str, Any], bool]:
        """Dispatch ``msg`` upstream; returns ``(response, transport_failed)``."""
        meta = _extract_protocol_meta(msg)
        needs_connect = (
            not self._is_connected()
            or (self._connect_task is not None and not self._connect_task.done())
            or (self._client_init_params is not None and self._handshake_epoch != self._epoch)
        )
        if needs_connect:
            try:
                await self._ensure_connected(protocol_meta=meta)
            except Exception as exc:
                return error_response(msg, f"upstream reconnect failed: {exc}"), True

        for attempt in (0, 1):
            gen = self._epoch
            # Capture retry eligibility BEFORE sending so a concurrent catalog
            # refresh cannot retroactively authorize replay of an originally
            # mutating call.
            retryable_before_send = (
                allow_midflight_retry
                if allow_midflight_retry is not None
                else self._is_retryable_request(msg)
            )
            self._in_flight += 1
            self._cancel_idle_timer()
            try:
                resp = await self._send_bounded(msg)
                self._touch_activity()
                if isinstance(resp, dict):
                    return resp, False
                return error_response(msg, "empty upstream reply"), True
            except UpstreamDisconnectedError as exc:
                can_retry = retryable_before_send and (
                    allow_midflight_retry
                    if allow_midflight_retry is not None
                    else self._is_retryable_request(msg)
                )
                if attempt == 0 and can_retry and self._reconnect_enabled:
                    log.info(
                        "upstream disconnected mid-flight; "
                        "reconnecting and retrying read-only call"
                    )
                    try:
                        await self._ensure_connected(failed_epoch=gen, protocol_meta=meta)
                    except Exception as rexc:
                        return (
                            error_response(
                                msg,
                                f"upstream reconnect failed after mid-flight disconnect: {rexc}",
                            ),
                            True,
                        )
                    # Re-check retry permission against the newly refreshed
                    # catalog before replaying (explicit allowlists still win).
                    if allow_midflight_retry is None and not self._is_retryable_request(msg):
                        tool = _tool_call_name(msg)
                        return (
                            error_response(
                                msg,
                                "upstream disconnected mid-flight while executing "
                                f"'{tool or ''}'; request was not replayed because it is "
                                f"no longer read-only after reconnect ({exc})",
                            ),
                            True,
                        )
                    continue
                if not can_retry:
                    tool = _tool_call_name(msg)
                    if tool:
                        return (
                            error_response(
                                msg,
                                f"upstream disconnected mid-flight while executing '{tool}'; "
                                "request was not replayed because it is not marked read-only "
                                f"({exc})",
                            ),
                            True,
                        )
                    return (
                        error_response(
                            msg,
                            f"upstream disconnected mid-flight; request was not replayed ({exc})",
                        ),
                        True,
                    )
                return error_response(msg, f"upstream disconnected: {exc}"), True
            except (TimeoutError, asyncio.TimeoutError):
                return (
                    error_response(
                        msg, f"upstream request timed out after {self.cfg.timeout}s"
                    ),
                    True,
                )
            finally:
                self._in_flight -= 1
                if self._in_flight == 0:
                    self._arm_idle_timer()

        return error_response(msg, "upstream request failed after reconnect retry"), True

    async def handle(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Pipeline ``core`` entry point for every client->upstream message."""
        method = msg.get("method")
        meta = _extract_protocol_meta(msg)
        if meta is not None:
            self._last_protocol_meta = meta

        if method == "ping" and msg.get("id") is not None:
            if self._reconnect_enabled or not self._is_connected():
                return result_response(msg, {})
            return await self._dispatch_upstream(msg, allow_midflight_retry=True)

        if method == "initialize" and msg.get("id") is not None:
            return await self._handle_initialize(msg)

        if method == "notifications/initialized" and is_notification(msg):
            self._client_initialized = copy.deepcopy(msg)
            if self._is_connected() and self._handshake_epoch == self._epoch:
                with contextlib.suppress(UpstreamDisconnectedError, OSError, RuntimeError):
                    await self.client.request(msg)
            return None

        if method == "tools/list" and msg.get("id") is not None:
            return await self._handle_tools_list(msg)

        if is_notification(msg) or "method" not in msg:
            forward_msg = msg
            if method == "notifications/cancelled":
                params = msg.get("params")
                if isinstance(params, dict) and "requestId" in params:
                    mapped_wire = self._client_wire_ids.get(params["requestId"])
                    if mapped_wire is None:
                        return None
                    forward_msg = {**msg, "params": {**params, "requestId": mapped_wire}}
                else:
                    return None
            elif "method" not in msg and msg.get("id") is not None:
                cid = msg.get("id")
                mapped = self._server_request_map.pop(cid, None) if isinstance(cid, str) else None
                if mapped is None or mapped[0] != self._epoch:
                    log.debug(
                        "dropping stale client response id=%r (mapped=%r, current=%r)",
                        cid,
                        mapped,
                        self._epoch,
                    )
                    return None
                forward_msg = {**msg, "id": mapped[1]}
            if self._is_connected():
                with contextlib.suppress(
                    UpstreamDisconnectedError, OSError, RuntimeError, TimeoutError
                ):
                    await self._send_bounded(forward_msg)
                    self._touch_activity()
                if not self._has_active_work():
                    self._arm_idle_timer()
            else:
                log.debug("dropping notification '%s' while upstream is disconnected", method)
            return None

        return await self._dispatch_upstream(msg)

    async def aclose(self) -> None:
        """Stop timers and let in-flight teardown settle cleanly."""
        self._closing = True
        self._cancel_idle_timer()
        # Let an already-running idle-reap finish its transport teardown rather
        # than cancelling it mid-cleanup (which could interrupt reaper.close).
        if self._idle_reap_task is not None and not self._idle_reap_task.done():
            with contextlib.suppress(TimeoutError, asyncio.TimeoutError, Exception):
                await asyncio.wait_for(asyncio.shield(self._idle_reap_task), timeout=5.0)
        if self._connect_task is not None and not self._connect_task.done():
            self._connect_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._connect_task
        self._idle_reap_task = None
        self._connect_task = None
