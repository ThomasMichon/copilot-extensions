"""Attach read-only registered observations to existing live session responses."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .models import LiveSessionInfo
from .registered_turn import RegisteredTurnInfo, RegisteredTurns, inbox_depths

if TYPE_CHECKING:
    from .db import Database


def observed_infos(
    db: Database, rows: list[dict[str, Any]], store: Any,
    to_info: Callable[[dict[str, Any]], LiveSessionInfo],
) -> list[LiveSessionInfo]:
    now = time.time()
    depths = inbox_depths(db, rows, now=now)
    provider = getattr(store, "registered_turns", None)
    result = []
    for row in rows:
        depth = depths.get(row["session_id"])
        observation = (
            provider.read(row, now=now, depth=depth) if isinstance(provider, RegisteredTurns)
            else RegisteredTurnInfo(undelivered_inbox_depth=depth)
        )
        result.append(to_info(row).model_copy(update={"turn_observation": observation}))
    return result
