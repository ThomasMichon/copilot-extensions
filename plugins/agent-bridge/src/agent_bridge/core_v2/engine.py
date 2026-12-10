"""Multi-session engine orchestrating ``SessionActor`` instances for ``core_v2``."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from .operations import AsyncOperationCoordinator, OperationStore
from .reconciler import RegistrationReconciler
from .transports import VenueTransport

if TYPE_CHECKING:
    from .actor import DriverFactory, SessionActor, SessionSnapshot, SessionState


class SessionEngine:
    """Simplified multi-session coordinator fitting behind the SessionManager seam."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        driver_factory: DriverFactory,
        reconciler: RegistrationReconciler | None = None,
    ) -> None:
        self._store = OperationStore(db_path)
        self._coordinator = AsyncOperationCoordinator(self._store)
        self._reconciler = reconciler or RegistrationReconciler()
        self._driver_factory = driver_factory
        self._actors: dict[str, SessionActor] = {}
        self._closing = False
        self._store_closed = False

    def register_session(
        self,
        *,
        session_id: str,
        transport: VenueTransport,
        secret_hex: str,
        launch_id: str | None = None,
        last_acked: int = 0,
        initial_state: SessionState | None = None,
        reconnect_initial_backoff_s: float = 0.5,
        reconnect_max_backoff_s: float = 15.0,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        on_reconnected: Callable[[str], None] | None = None,
    ) -> SessionActor:
        """Register or return the existing ``SessionActor`` for ``session_id``."""
        from .actor import SessionActor, SessionState

        if self._closing:
            raise RuntimeError("SessionEngine is shutting down")
        existing = self._actors.get(session_id)
        if existing is not None:
            return existing
        eff_state = SessionState.STOPPED if initial_state is None else initial_state
        actor = SessionActor(
            session_id=session_id,
            transport=transport,
            coordinator=self._coordinator,
            reconciler=self._reconciler,
            driver_factory=self._driver_factory,
            secret_hex=secret_hex,
            launch_id=launch_id,
            last_acked=last_acked,
            initial_state=eff_state,
            reconnect_initial_backoff_s=reconnect_initial_backoff_s,
            reconnect_max_backoff_s=reconnect_max_backoff_s,
            sleep_fn=sleep_fn,
            on_reconnected=on_reconnected,
        )
        self._actors[session_id] = actor
        return actor

    def unregister_session(self, session_id: str) -> None:
        """Remove a retired session actor from the engine registry."""
        self._actors.pop(session_id, None)

    def get_actor(self, session_id: str) -> SessionActor | None:
        return self._actors.get(session_id)

    def get_snapshot(self, session_id: str) -> SessionSnapshot | None:
        actor = self._actors.get(session_id)
        return actor.snapshot() if actor is not None else None

    def list_snapshots(self) -> list[SessionSnapshot]:
        return [actor.snapshot() for actor in self._actors.values()]

    async def shutdown(self) -> None:
        """Shut down all actors (preserving remote Hosts), drain coordinator, and close SQLite.

        Always drains reconciler pending tunnels, coordinator tasks/workers, and
        SQLite before surfacing any actor tunnel-cleanup error. Retryable when an
        actor's driver close fails on the first attempt.
        """
        self._closing = True
        actors = list(self._actors.values())
        actor_errors: list[BaseException] = []
        try:
            if actors:
                results = await asyncio.gather(
                    *(a.shutdown() for a in actors), return_exceptions=True
                )
                actor_errors = [r for r in results if isinstance(r, BaseException)]
        finally:
            await self._coordinator.shutdown()
            await self._reconciler.close_pending_tunnels()
            if not self._store_closed:
                self._store.close()
                self._store_closed = True
        if actor_errors:
            raise actor_errors[0]
