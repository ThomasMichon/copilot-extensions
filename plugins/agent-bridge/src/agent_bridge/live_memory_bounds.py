"""Memory bounds for represented live-session event logs and reap cleanup."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

log = logging.getLogger(__name__)

# Bound on retained in-memory represented events per live session (matches
# live_runtime._MAX_EVENTS so long-lived sessions cannot accumulate unbounded
# heap across thousands of turns).
MAX_REPRESENTED_EVENTS = 4096
# Bounds on represented text and tool-input fields retained in memory.
MAX_REPRESENTED_TEXT_CHARS = 32_768
MAX_RAW_INPUT_STR_CHARS = 4_096
MAX_RAW_INPUT_ITEMS = 64


def bound_text(value: Any, *, max_chars: int = MAX_REPRESENTED_TEXT_CHARS) -> str | None:
    """Coerce a possibly-missing SDK text field to a bounded non-empty str."""
    if isinstance(value, str) and value:
        if len(value) <= max_chars:
            return value
        return value[: max_chars - 1] + "\u2026"
    return None


def bound_raw_input(value: Any, *, depth: int = 0) -> Any:
    """Bound represented tool arguments so huge file writes cannot bloat RAM."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) <= MAX_RAW_INPUT_STR_CHARS:
            return value
        return value[: MAX_RAW_INPUT_STR_CHARS - 1] + "\u2026"
    if depth >= 4:
        return "\u2026"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= MAX_RAW_INPUT_ITEMS:
                break
            out[str(k)] = bound_raw_input(v, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [
            bound_raw_input(item, depth=depth + 1)
            for item in value[:MAX_RAW_INPUT_ITEMS]
        ]
    return bound_text(str(value), max_chars=MAX_RAW_INPUT_STR_CHARS)


async def prune_orphaned_live_state(db: Any, app_state: Any) -> int:
    """Drop in-memory event logs and backfill records for purged live sessions."""
    live_store = getattr(app_state, "live_event_store", None)
    backfill_reg = getattr(app_state, "history_backfill", None)
    if live_store is None and backfill_reg is None:
        return 0
    retained_ids = await asyncio.to_thread(db.active_live_session_and_alias_ids)
    pruned = live_store.prune_orphans(retained_ids) if live_store is not None else 0
    if backfill_reg is not None:
        backfill_reg.prune_orphans(retained_ids)
    if pruned:
        log.info(
            "Live-session reaper pruned %d orphaned in-memory event log(s)",
            pruned,
        )
    return int(pruned)
