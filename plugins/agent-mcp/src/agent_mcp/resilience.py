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
import hashlib
import json
import logging
import math
import os
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .home import default_home_dir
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
from .resilience_config import (
    CatalogCacheSpec as CatalogCacheSpec,
)
from .resilience_config import (
    parse_catalog_cache as parse_catalog_cache,
)
from .resilience_config import (
    parse_retry_read_only_tools as parse_retry_read_only_tools,
)
from .resilience_config import (
    parse_upstream_idle_timeout as parse_upstream_idle_timeout,
)
from .resilience_config import (
    validate_stdio_resilience as validate_stdio_resilience,
)
from .transports.base import Transport

if TYPE_CHECKING:
    from .config import BridgeConfig

log = logging.getLogger("agent-mcp.resilience")

_SNAPSHOT_SCHEMA_VERSION = 1
_PAGE_LIMIT = 100
_READ_ONLY_METHODS = frozenset({
    "ping",
    "tools/list",
    "resources/list",
    "resources/templates/list",
    "prompts/list",
})


# ---------------------------------------------------------------------------
# Persisted catalog snapshot store
# ---------------------------------------------------------------------------


def _default_snapshot_path(cfg: BridgeConfig) -> Path:
    """Derive a stable cache path from non-secret static server identity."""
    identity = {
        "name": cfg.name or "",
        "command": list(cfg.server.command),
        "npm": cfg.server.npm or "",
        "npm_args": list(cfg.server.npm_args),
        "env_keys": sorted(cfg.server.env.keys()),
    }
    digest = hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:24]
    return default_home_dir() / "catalog-cache" / f"{digest}.json"


def _valid_tools_result(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    tools = value.get("tools")
    if not isinstance(tools, list):
        return False
    return all(isinstance(t, dict) and isinstance(t.get("name"), str) for t in tools)


class CatalogSnapshotStore:
    """Best-effort atomic on-disk store for ``initialize`` and ``tools/list``."""

    def __init__(self, cfg: BridgeConfig) -> None:
        raw_path = cfg.server.catalog_cache.path
        if raw_path:
            p = Path(raw_path).expanduser()
            if not p.is_absolute() and cfg.source_path is not None:
                p = cfg.source_path.parent / p
            self.path = p
        else:
            self.path = _default_snapshot_path(cfg)
        self.ttl = cfg.server.catalog_cache.ttl

    def load(self) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Return ``(initialize_result, tools_result)`` if valid and unexpired."""
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None, None
        if not isinstance(raw, dict) or raw.get("schema_version") != _SNAPSHOT_SCHEMA_VERSION:
            return None, None
        updated_at = raw.get("updated_at")
        if not isinstance(updated_at, (int, float)) or not math.isfinite(updated_at):
            return None, None
        if self.ttl > 0 and (time.time() - float(updated_at)) > self.ttl:
            return None, None
        init_res = raw.get("initialize_result")
        if not isinstance(init_res, dict):
            init_res = None
        tools_res = raw.get("tools_result")
        if not _valid_tools_result(tools_res):
            tools_res = None
        return init_res, tools_res

    def save(
        self,
        initialize_result: dict[str, Any] | None,
        tools_result: dict[str, Any] | None,
    ) -> None:
        """Atomically persist the latest cached snapshot (best-effort)."""
        if initialize_result is None and tools_result is None:
            return
        payload = {
            "schema_version": _SNAPSHOT_SCHEMA_VERSION,
            "updated_at": time.time(),
            "initialize_result": initialize_result,
            "tools_result": tools_result,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".catalog-", suffix=".tmp", dir=str(self.path.parent)
            )
            try:
                if os.name != "nt":
                    with contextlib.suppress(OSError):
                        os.chmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, separators=(",", ":"))
                os.replace(tmp_name, self.path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
                raise
        except OSError as exc:
            log.warning("failed to persist catalog snapshot %s: %s", self.path, exc)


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
        self._epoch = 0
        self._in_flight = 0
        self._last_activity = 0.0
        self._idle_handle: asyncio.TimerHandle | None = None
        self._idle_reap_task: asyncio.Task[None] | None = None
        self._closing = False

        # Recorded client handshake for replay on fresh upstream spawns.
        self._client_init_params: dict[str, Any] | None = None
        self._client_initialized: dict[str, Any] | None = None
        self._handshake_epoch = -1

        # Cached initialize + tools/list responses and readOnlyHint index.
        self._cached_init_result: dict[str, Any] | None = None
        self._cached_tools_result: dict[str, Any] | None = None
        self._tool_annotations: dict[str, dict[str, Any]] = {}
        self._store: CatalogSnapshotStore | None = (
            CatalogSnapshotStore(cfg) if cfg.server.catalog_cache.enabled else None
        )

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

    def _arm_idle_timer(self) -> None:
        self._cancel_idle_timer()
        timeout = self.cfg.server.upstream_idle_timeout
        if timeout <= 0 or self._closing or not self._is_connected() or self._in_flight > 0:
            return
        loop = asyncio.get_running_loop()
        expected_epoch = self._epoch

        def _trigger() -> None:
            self._idle_handle = None
            if self._closing or self._in_flight > 0 or self._epoch != expected_epoch:
                return
            self._idle_reap_task = asyncio.create_task(self._reap_idle_upstream(expected_epoch))

        self._idle_handle = loop.call_later(timeout, _trigger)

    async def _reap_idle_upstream(self, expected_epoch: int) -> None:
        timeout = self.cfg.server.upstream_idle_timeout
        async with self._connect_lock:
            if (
                self._closing
                or self._in_flight > 0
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
            self._store.save(self._cached_init_result, self._cached_tools_result)

    async def _update_tools_cache(
        self, tools_result: dict[str, Any], *, emit_if_changed: bool
    ) -> None:
        if not _valid_tools_result(tools_result):
            return
        prev_json = _normalized_tools_json(self._cached_tools_result)
        new_copy = copy.deepcopy(tools_result)
        new_json = _normalized_tools_json(new_copy)
        self._cached_tools_result = new_copy
        self._index_tool_annotations(new_copy)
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
        ann = self._tool_annotations.get(name)
        return isinstance(ann, dict) and ann.get("readOnlyHint") is True

    async def start(self) -> None:
        """Load persisted cache (if configured) and optionally start upstream."""
        if self._store is not None:
            init_res, tools_res = self._store.load()
            self._cached_init_result = init_res
            self._cached_tools_result = tools_res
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

    async def _send_bounded(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        mid = msg.get("id")
        try:
            return await asyncio.wait_for(self.client.request(msg), timeout=self.cfg.timeout)
        except (TimeoutError, asyncio.TimeoutError):
            if mid is not None:
                self.client.cancel_pending(mid)
            raise

    async def _replay_handshake(self) -> None:
        if self._client_init_params is None:
            return
        init_req = {
            "jsonrpc": "2.0",
            "id": self.client.new_id(),
            "method": "initialize",
            "params": copy.deepcopy(self._client_init_params),
        }
        resp = await self._send_bounded(init_req)
        if not isinstance(resp, dict) or "result" not in resp:
            err = resp.get("error") if isinstance(resp, dict) else resp
            raise RuntimeError(f"upstream initialize replay failed: {err}")
        self._handshake_epoch = self._epoch
        if isinstance(resp["result"], dict):
            self._cached_init_result = copy.deepcopy(resp["result"])
            self._persist_snapshot()
        if self._client_initialized is not None:
            await self.client.request(copy.deepcopy(self._client_initialized))

    async def _refresh_catalog(self) -> None:
        """Best-effort catalog refresh after reconnect; emits list_changed on diff."""
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        last_result: dict[str, Any] | None = None
        for _ in range(_PAGE_LIMIT):
            params: dict[str, Any] = {"cursor": cursor} if cursor else {}
            req = {
                "jsonrpc": "2.0",
                "id": self.client.new_id(),
                "method": "tools/list",
                "params": params,
            }
            try:
                resp = await self._send_bounded(req)
            except Exception as exc:
                log.debug("catalog refresh after reconnect skipped: %s", exc)
                return
            if not isinstance(resp, dict) or not isinstance(resp.get("result"), dict):
                return
            res = resp["result"]
            page = res.get("tools")
            if not isinstance(page, list):
                return
            tools.extend(t for t in page if isinstance(t, dict))
            last_result = res
            cursor = res.get("nextCursor")
            if not cursor:
                break
        if last_result is None:
            return
        merged = {k: v for k, v in last_result.items() if k != "nextCursor"}
        merged["tools"] = tools
        await self._update_tools_cache(merged, emit_if_changed=True)

    def _should_refresh_catalog(self) -> bool:
        if self._cached_tools_result is not None or self._store is not None:
            return True
        if isinstance(self._cached_init_result, dict):
            caps = self._cached_init_result.get("capabilities")
            if isinstance(caps, dict) and "tools" in caps:
                return True
        return False

    async def _ensure_connected(
        self, *, failed_epoch: int | None = None, skip_handshake: bool = False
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
            await self.transport.aclose()
            try:
                await asyncio.wait_for(self.transport.start(), timeout=self.cfg.timeout)
            except (TimeoutError, asyncio.TimeoutError) as exc:
                raise RuntimeError(
                    f"upstream transport did not start within {self.cfg.timeout}s"
                ) from exc

            self._epoch += 1
            reconnected = self._epoch > 1 or self._cached_tools_result is not None
            try:
                if not skip_handshake and self._client_init_params is not None:
                    await self._replay_handshake()
            except Exception:
                await self.transport.aclose()
                raise

            self._touch_activity()
            if not skip_handshake and reconnected and self._should_refresh_catalog():
                await self._refresh_catalog()
            self._arm_idle_timer()

    async def _handle_initialize(self, msg: dict[str, Any]) -> dict[str, Any]:
        params = msg.get("params")
        self._client_init_params = copy.deepcopy(params) if isinstance(params, dict) else {}

        if (
            self.cfg.server.lazy
            and not self._is_connected()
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
                self._cached_init_result = copy.deepcopy(resp["result"])
                self._persist_snapshot()
                self._touch_activity()
            if isinstance(resp, dict):
                return resp
            return error_response(msg, "invalid initialize reply")
        except Exception as exc:
            if self._reconnect_enabled and self._cached_init_result is not None:
                log.warning(
                    "upstream initialize failed (%s); serving cached initialize result",
                    exc,
                )
                return result_response(msg, copy.deepcopy(self._cached_init_result))
            return error_response(msg, f"upstream initialize failed: {exc}")

    async def _handle_tools_list(self, msg: dict[str, Any]) -> dict[str, Any]:
        params = msg.get("params")
        cursor = params.get("cursor") if isinstance(params, dict) else None
        if not cursor and not self._is_connected() and self._cached_tools_result is not None:
            return result_response(msg, copy.deepcopy(self._cached_tools_result))

        resp = await self._dispatch_upstream(msg, allow_midflight_retry=True)
        if isinstance(resp, dict) and isinstance(resp.get("result"), dict):
            res = resp["result"]
            if not cursor and not res.get("nextCursor"):
                await self._update_tools_cache(res, emit_if_changed=False)
            return resp
        if not cursor and self._cached_tools_result is not None:
            return result_response(msg, copy.deepcopy(self._cached_tools_result))
        return resp

    async def _dispatch_upstream(
        self, msg: dict[str, Any], *, allow_midflight_retry: bool
    ) -> dict[str, Any]:
        needs_connect = not self._is_connected() or (
            self._client_init_params is not None and self._handshake_epoch != self._epoch
        )
        if needs_connect:
            try:
                await self._ensure_connected()
            except Exception as exc:
                return error_response(msg, f"upstream reconnect failed: {exc}")

        for attempt in (0, 1):
            gen = self._epoch
            self._in_flight += 1
            self._cancel_idle_timer()
            try:
                resp = await self._send_bounded(msg)
                self._touch_activity()
                if isinstance(resp, dict):
                    return resp
                return error_response(msg, "empty upstream reply")
            except UpstreamDisconnectedError as exc:
                if attempt == 0 and allow_midflight_retry and self._reconnect_enabled:
                    log.info(
                        "upstream disconnected mid-flight; "
                        "reconnecting and retrying read-only call"
                    )
                    try:
                        await self._ensure_connected(failed_epoch=gen)
                    except Exception as rexc:
                        return error_response(
                            msg,
                            f"upstream reconnect failed after mid-flight disconnect: {rexc}",
                        )
                    continue
                if not allow_midflight_retry:
                    tool = _tool_call_name(msg)
                    if tool:
                        return error_response(
                            msg,
                            f"upstream disconnected mid-flight while executing '{tool}'; "
                            f"request was not replayed because it is not marked read-only ({exc})",
                        )
                    return error_response(
                        msg,
                        f"upstream disconnected mid-flight; request was not replayed ({exc})",
                    )
                return error_response(msg, f"upstream disconnected: {exc}")
            except (TimeoutError, asyncio.TimeoutError):
                return error_response(
                    msg, f"upstream request timed out after {self.cfg.timeout}s"
                )
            finally:
                self._in_flight -= 1
                if self._in_flight == 0:
                    self._arm_idle_timer()

        return error_response(msg, "upstream request failed after reconnect retry")

    async def handle(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Pipeline ``core`` entry point for every client->upstream message."""
        method = msg.get("method")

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
            if self._is_connected():
                with contextlib.suppress(UpstreamDisconnectedError, OSError, RuntimeError):
                    await self.client.request(msg)
            else:
                log.debug("dropping notification '%s' while upstream is disconnected", method)
            return None

        return await self._dispatch_upstream(
            msg, allow_midflight_retry=self._is_retryable_request(msg)
        )

    async def aclose(self) -> None:
        """Cancel idle-reap timers before transport teardown."""
        self._closing = True
        self._cancel_idle_timer()
        if self._idle_reap_task is not None and not self._idle_reap_task.done():
            self._idle_reap_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._idle_reap_task
        self._idle_reap_task = None
