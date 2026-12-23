"""Warm upstream session pool for the ``agent-mcp serve`` resident tier.

:class:`WarmPool` keeps one :class:`~agent_mcp.client.OneShotSession` open per
bridge config, reused across requests; :mod:`agent_mcp.serve` fronts it over
local IPC and re-exports it for backward compatibility.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from .auth import AuthInjector
from .auth import base as _auth_base
from .client import OneShotSession, UpstreamError, filter_tools, tool_visible
from .config import BridgeConfig

log = logging.getLogger("agent-mcp.serve")

_DEFAULT_IDLE_TIMEOUT = 300.0  # evict a warm session unused this long
_DEFAULT_EVICT_TIMEOUT = 5.0  # max wait for an active lease to drain on evict
_DEFAULT_CLOSE_TIMEOUT = 5.0  # max wait for upstream __aexit__ before dropping


class _WarmEntry:
    """One warm upstream session plus its serialization lock + idle clock."""

    __slots__ = ("active", "idle", "last_used", "lock", "session")

    def __init__(self, session: OneShotSession) -> None:
        self.session = session
        self.lock = asyncio.Lock()
        self.last_used = time.monotonic()
        self.active = 0
        self.idle = asyncio.Event()
        self.idle.set()


class WarmPool:
    """A pool of warm :class:`OneShotSession`s keyed by bridge config path.

    Single-server calls are serialized. Routed calls lease a live entry while
    the routing core isolates per-target execution; distinct targets can overlap.
    Config replacement and eviction wait boundedly for active leases to drain.
    """

    def __init__(self, *, idle_timeout: float = _DEFAULT_IDLE_TIMEOUT,
                 evict_timeout: float = _DEFAULT_EVICT_TIMEOUT,
                 close_timeout: float = _DEFAULT_CLOSE_TIMEOUT) -> None:
        self._entries: dict[str, _WarmEntry] = {}
        self._key_locks: dict[str, asyncio.Lock] = {}
        self._idle_timeout = idle_timeout
        self._evict_timeout = evict_timeout
        self._close_timeout = close_timeout
        self._guard = asyncio.Lock()  # guards the open/evict of the entry map
        self._opening = 0
        self._opening_sessions: dict[str, OneShotSession] = {}
        self._closing = False
        # Injector of the last failed open per key, so an immediate retry for
        # the same config reuses its credential-failure cooldown instead of
        # re-running a failing credential source on every pool admission.
        self._failed_opens: dict[str, tuple[BridgeConfig, AuthInjector, float]] = {}

    async def _key_lock(self, key: str) -> asyncio.Lock:
        async with self._guard:
            return self._key_locks.setdefault(key, asyncio.Lock())

    async def _entry_for_locked(self, key: str, cfg: BridgeConfig) -> _WarmEntry:
        """Select/open a config-matched entry while the key lock is held."""
        async with self._guard:
            if self._closing:
                raise UpstreamError("warm pool is closing; no new work admitted")
            entry = self._entries.get(key)
        if entry is not None and entry.session.cfg != cfg:
            await self._evict_locked(key, entry)
            log.info("warm session replaced after config change: %s", key)
            entry = None
        if entry is None:
            session = OneShotSession(cfg, injector=self._retry_injector(key, cfg))
            async with self._guard:
                if self._closing:
                    raise UpstreamError("warm pool is closing; no new work admitted")
                self._opening += 1
                self._opening_sessions[key] = session
            try:
                await session.__aenter__()
                entry = _WarmEntry(session)
                async with self._guard:
                    self._opening_sessions.pop(key, None)
                    if self._closing:
                        late_close = True
                    else:
                        self._entries[key] = entry
                        late_close = False
                if late_close:
                    await session.force_close_transport()
                    raise UpstreamError("warm pool is closing; no new work admitted")
            except BaseException:
                async with self._guard:
                    self._opening_sessions.pop(key, None)
                injector = session.injector
                if injector is not None and cfg.routing is None:
                    self._failed_opens[key] = (cfg, injector, time.monotonic())
                raise
            finally:
                async with self._guard:
                    self._opening -= 1
            log.info("warm session opened: %s", key)
        return entry

    def _retry_injector(self, key: str, cfg: BridgeConfig) -> AuthInjector | None:
        """The last failed open's injector for ``key``, if still in its cooldown.

        Bounded to the injector's negative-cache window so a later open (e.g.
        after idle eviction) still starts from fresh credentials.
        """
        held = self._failed_opens.pop(key, None)
        if held is None:
            return None
        held_cfg, injector, failed_at = held
        if held_cfg != cfg or time.monotonic() - failed_at >= _auth_base.NEGATIVE_CACHE_SECONDS:
            return None
        return injector

    async def call(self, key: str, cfg: BridgeConfig, tool: str,
                   arguments: dict[str, Any]) -> dict[str, Any]:
        if not tool_visible(tool, cfg.tools):
            raise UpstreamError(
                f"tools/call '{tool}': blocked by bridge tools filter",
                code=-32601,
            )
        key_lock = await self._key_lock(key)
        if cfg.routing is not None:
            async with key_lock:
                entry = await self._entry_for_locked(key, cfg)
                entry.active += 1
                entry.idle.clear()
                entry.last_used = time.monotonic()
            failed = False
            try:
                return await entry.session.call_tool(tool, arguments)
            except UpstreamError:
                raise
            except Exception:
                failed = True
                raise
            finally:
                entry.active -= 1
                entry.last_used = time.monotonic()
                if not entry.active:
                    entry.idle.set()
                if failed:
                    async with key_lock:
                        await self._evict_locked(key, entry)
        async with key_lock:
            entry = await self._entry_for_locked(key, cfg)
            entry.last_used = time.monotonic()
            try:
                return await entry.session.call_tool(tool, arguments)
            except UpstreamError:
                # A protocol/tool-level error is a normal result path -- the
                # session is still healthy, keep it warm.
                raise
            except Exception:
                # A transport-level failure likely means the upstream died;
                # evict so the next call reopens a fresh session.
                await self._evict_locked(key, entry)
                raise

    async def list(self, key: str, cfg: BridgeConfig) -> list[dict[str, Any]]:
        key_lock = await self._key_lock(key)
        async with key_lock:
            entry = await self._entry_for_locked(key, cfg)
            entry.last_used = time.monotonic()
            try:
                return filter_tools(await entry.session.list_tools(), cfg.tools)
            except UpstreamError:
                raise
            except Exception:
                await self._evict_locked(key, entry)
                raise

    async def _evict_locked(
        self, key: str, expected: _WarmEntry | None = None, *, force: bool = False,
    ) -> None:
        """Evict the current entry while the per-key lock is held.

        Normal eviction (config replacement, idle sweep, transport error) waits
        naturally for healthy active leases to drain. Explicit shutdown
        (``force=True``) bounds the lease wait with ``self._evict_timeout`` and
        force-closes transports if ``__aexit__`` hangs.
        """
        async with self._guard:
            entry = self._entries.get(key)
            if expected is not None and entry is not expected:
                return
        if entry is None:
            return
        if not entry.idle.is_set():
            if force and self._evict_timeout > 0:
                idle_task = asyncio.create_task(entry.idle.wait())
                _, idle_pending = await asyncio.wait(
                    {idle_task}, timeout=self._evict_timeout,
                )
                if idle_pending:
                    idle_task.cancel()
                    log.warning("warm session %s did not drain within %.1fs; forcing close",
                                key, self._evict_timeout)
            else:
                await entry.idle.wait()
        close_task = asyncio.create_task(entry.session.__aexit__(None, None, None))
        c_done, c_pending = await asyncio.wait(
            {close_task}, timeout=self._close_timeout if self._close_timeout > 0 else None,
        )
        if c_pending:
            close_task.cancel()
            log.warning("warm session %s close timed out after %.1fs; force-closing transport",
                        key, self._close_timeout)
            force_fn = getattr(entry.session, "force_close_transport", None)
            if callable(force_fn):
                ft = asyncio.create_task(force_fn())
                await asyncio.wait({ft}, timeout=1.0)
                if not ft.done():
                    ft.cancel()
        else:
            for t in c_done:
                exc = t.exception() if not t.cancelled() else None
                if exc is not None:
                    log.warning("warm session %s close failed (%s); dropping entry", key, exc)
        async with self._guard:
            if self._entries.get(key) is entry:
                self._entries.pop(key)
        log.info("warm session closed: %s", key)

    async def _evict(self, key: str) -> None:
        key_lock = await self._key_lock(key)
        async with key_lock:
            await self._evict_locked(key)

    async def sweep_idle(self) -> None:
        now = time.monotonic()
        stale = [
            key for key, e in list(self._entries.items())
            if not e.active and now - e.last_used > self._idle_timeout
        ]
        for key in stale:
            try:
                await self._evict(key)
            except Exception as exc:
                log.warning("warm pool sweep failed for %s: %s", key, exc)

    async def _close_key_bounded(self, key: str) -> None:
        """Evict ``key`` during shutdown, escalating even if its key lock is held."""
        key_lock = await self._key_lock(key)
        acq = asyncio.create_task(key_lock.acquire())
        _, pending = await asyncio.wait(
            {acq}, timeout=self._evict_timeout if self._evict_timeout > 0 else None,
        )
        if not pending and not acq.cancelled() and acq.exception() is None:
            try:
                await self._evict_locked(key, force=True)
            finally:
                key_lock.release()
            return
        acq.cancel()
        log.warning("warm session %s lock held past %.1fs during close_all; force-closing transport",
                    key, self._evict_timeout)
        async with self._guard:
            entry = self._entries.pop(key, None)
            opening_sess = self._opening_sessions.pop(key, None)
        targets = [
            s for s in (entry.session if entry is not None else None, opening_sess)
            if s is not None
        ]
        for sess in targets:
            force_fn = getattr(sess, "force_close_transport", None)
            if callable(force_fn):
                ft = asyncio.create_task(force_fn())
                await asyncio.wait({ft}, timeout=1.0)
                if not ft.done():
                    ft.cancel()

    async def close_all(self) -> None:
        async with self._guard:
            self._closing = True
            # Keys precede upstream startup, so their locks also drain opens
            # that have not yet registered an entry.
            keys = list(self._key_locks)
        if keys:
            await asyncio.gather(
                *(self._close_key_bounded(key) for key in keys),
                return_exceptions=True,
            )

    def close_budget(self) -> float:
        """Total bounded time needed for ``close_all()`` including lock wait and escalation."""
        drain = max(0.0, self._evict_timeout)
        close = max(0.0, self._close_timeout)
        return (2.0 * drain) + close + 2.0

    @property
    def size(self) -> int:
        return len(self._entries) + self._opening
