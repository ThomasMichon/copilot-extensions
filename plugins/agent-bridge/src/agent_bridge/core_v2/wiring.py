"""Production wiring helper constructing ``CoreV2SessionFacade`` with ``AcpSessionDriver``."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any

from .acp_driver import AcpSessionDriver
from .engine import SessionEngine
from .facade import CoreV2SessionFacade, TransportFactory
from .reconciler import ConnectedHost
from .session_view import SessionRegistryStore
from .transport_builder import build_venue_transport


def create_core_v2_facade(
    *,
    legacy_manager: Any,
    db_path: Path | str,
    enabled: bool,
    transport_factory: TransportFactory | None = None,
) -> CoreV2SessionFacade:
    """Construct a wired ``CoreV2SessionFacade`` backed by ``AcpSessionDriver``."""
    registry = SessionRegistryStore(db_path)
    facade_box: list[CoreV2SessionFacade] = []

    def _driver_factory(connected: ConnectedHost) -> AcpSessionDriver:
        sid = connected.registration.session_id
        facade = facade_box[0]
        actor = facade.engine.get_actor(sid)
        # Initialize cursor from the actor's current attachment cursor and reset
        # to 0 when the Host launch identity changed (fresh replacement launch).
        record = registry.get(sid)
        launch_changed = (
            record is not None
            and record.launch_id is not None
            and record.launch_id != connected.registration.launch_id
        )
        if launch_changed:
            initial_last_acked = 0
        elif actor is not None:
            initial_last_acked = actor._target().last_acked
        else:
            initial_last_acked = record.last_acked if record is not None else 0

        cfg = facade._acp_driver_config_for(
            sid,
            initial_last_acked=initial_last_acked,
        )

        def _on_transport_lost() -> None:
            if actor is not None:
                with contextlib.suppress(RuntimeError):
                    asyncio.get_running_loop().create_task(
                        actor.on_disconnect("acp-transport-lost")
                    )

        return AcpSessionDriver(
            connected,
            cfg,
            on_transport_lost=_on_transport_lost,
        )

    engine = SessionEngine(db_path, driver_factory=_driver_factory)
    facade = CoreV2SessionFacade(
        legacy_manager=legacy_manager,
        engine=engine,
        registry=registry,
        transport_factory=transport_factory or build_venue_transport,
        enabled=enabled,
    )
    facade_box.append(facade)
    return facade
