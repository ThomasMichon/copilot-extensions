"""Synchronous session drain transitions and their ordinary-mode watchdog."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, cast

from .session_manager import log

if TYPE_CHECKING:
    from .session_manager import SessionManager


def drain_gate_changed() -> dict[str, Any]:
    return {"drained": False, "clean": False, "forced": False, "reason": "drain_gate_changed"}


class _SessionDrainGateMixin:
    _draining: bool
    _draining_since: float | None
    _drain_watchdog: asyncio.Task[None] | None
    _drain_private: bool
    _drain_auto_release_s: float
    _drain_warn_interval_s: float

    @contextmanager
    def start_admission(self) -> Iterator[None]:
        """Count request-owned preparation before a session exists."""
        from .session_manager import DaemonDrainingError

        if self.is_draining:
            raise DaemonDrainingError("session")
        self._active_acquisitions = getattr(self, "_active_acquisitions", 0) + 1
        try:
            yield
        finally:
            self._active_acquisitions -= 1

    @property
    def is_draining(self) -> bool:
        """True once drain() has begun -- new sessions/turns are refused."""
        return self._draining

    @property
    def drain_gate_revision(self) -> int:
        return getattr(self, "_drain_gate_revision", 0)

    def ordinary_drain_gate_matches(self, revision: int) -> bool:
        return self._draining and not self._drain_private and self.drain_gate_revision == revision

    def set_draining(
        self, value: bool, *, reason: str | None = None, source: str | None = None,
    ) -> None:
        """Change the ordinary gate and its auto-release watchdog, idempotently."""
        if self._drain_private:
            raise RuntimeError("private drain requires receiver-bound control")
        value = bool(value)
        if value == self._draining:
            return
        self._change_drain_gate(value, reason=reason, source=source)
        if value:
            self._arm_drain_watchdog()
        else:
            self._cancel_drain_watchdog()

    def set_private_draining(self, value: bool) -> None:
        """Change only the gate under a receiver's synchronous routing fence.

        No watchdog may later undrain outside that authority. An existing
        ordinary drain/watchdog must be settled by its owner before this path.
        """
        if (
            type(value) is not bool or self._drain_watchdog is not None
            or (self._draining and not self._drain_private)
        ):
            raise RuntimeError("ordinary drain conflicts with private control")
        self._drain_private = value
        self._change_drain_gate(value, source="private-route-control")

    def _change_drain_gate(
        self, value: bool, *, reason: str | None = None, source: str | None = None,
    ) -> None:
        if value == self._draining:
            return
        self._draining = value
        self._drain_gate_revision = self.drain_gate_revision + 1
        db = getattr(self, "_db", None) or getattr(self, "db", None)
        wakeup = getattr(db, "live_inbox_wakeup", None)
        if wakeup is not None:
            if value:
                wakeup.notify_all()
            else:
                wakeup.reopen()
        if value:
            self._draining_since = time.time()
            self._drain_reason = reason
            self._drain_source = source
            log.info(
                "Drain gate OPENED (source=%s reason=%s) -- refusing new "
                "sessions/turns; reads and teardown still served",
                source or "?", reason or "?",
            )
        else:
            held = (
                time.time() - self._draining_since
                if self._draining_since is not None else 0.0
            )
            log.info(
                "Drain gate RELEASED (source=%s) after %.0fs -- accepting new "
                "work", source or "?", held,
            )
            self._draining_since = None
            self._drain_reason = None
            self._drain_source = None

    def drain_status(self) -> dict[str, Any]:
        """Snapshot gate provenance and the ordinary watchdog's auto-release."""
        self = cast("SessionManager", self)
        now = time.time()
        since = self._draining_since
        held = (now - since) if since is not None else None
        auto_at = (
            since + self._drain_auto_release_s
            if since is not None and self._drain_auto_release_s > 0
            and self._drain_watchdog is not None
            and not self._drain_private else None
        )
        return {
            "draining": self._draining,
            "since": (
                datetime.fromtimestamp(since, tz=timezone.utc).isoformat()
                if since is not None else None
            ),
            "held_s": round(held, 1) if held is not None else None,
            "reason": self._drain_reason,
            "source": self._drain_source,
            "auto_release_at": (
                datetime.fromtimestamp(auto_at, tz=timezone.utc).isoformat()
                if auto_at is not None else None
            ),
            "live_host_count": self.live_host_count,
        }

    def _arm_drain_watchdog(self) -> None:
        """Start the bounded-drain watchdog if an event loop is running."""
        self._cancel_drain_watchdog()
        if self._drain_auto_release_s <= 0:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._drain_watchdog = loop.create_task(self._drain_watchdog_loop())

    def _cancel_drain_watchdog(self) -> None:
        wd = self._drain_watchdog
        self._drain_watchdog = None
        if wd is not None and not wd.done():
            wd.cancel()

    async def _drain_watchdog_loop(self) -> None:
        """Bound ordinary drains; private controls never arm this task."""
        interval = max(1.0, self._drain_warn_interval_s)
        deadline = (
            (self._draining_since or time.time()) + self._drain_auto_release_s
        )
        try:
            while self._draining:
                await asyncio.sleep(interval)
                if not self._draining:
                    return
                held = (
                    time.time() - self._draining_since
                    if self._draining_since is not None else 0.0
                )
                if time.time() >= deadline:
                    log.warning(
                        "Drain gate open %.0fs (source=%s reason=%s) with no "
                        "handoff completing -- auto-releasing to self-heal (a "
                        "cutover likely aborted)",
                        held, self._drain_source or "?",
                        self._drain_reason or "?",
                    )
                    self.set_draining(False, source="watchdog-auto-release")
                    return
                log.warning(
                    "Still draining after %.0fs (source=%s reason=%s); "
                    "auto-release at %.0fs",
                    held, self._drain_source or "?", self._drain_reason or "?",
                    self._drain_auto_release_s,
                )
        except asyncio.CancelledError:
            return
