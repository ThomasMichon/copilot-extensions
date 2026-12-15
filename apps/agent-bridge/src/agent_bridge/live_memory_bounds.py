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
MAX_RAW_INPUT_KEY_CHARS = 256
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
        items = list(value.items())[:MAX_RAW_INPUT_ITEMS]
        # Reserve in-limit keys so a truncated oversized key never collides with
        # a later normal key in the same mapping.
        reserved = {
            str(k) for k, _v in items if len(str(k)) <= MAX_RAW_INPUT_KEY_CHARS
        }
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(items):
            raw_key = str(k)
            if len(raw_key) > MAX_RAW_INPUT_KEY_CHARS or raw_key in out:
                seq = idx
                while True:
                    suffix = f"~{seq}\u2026"
                    key = raw_key[: MAX_RAW_INPUT_KEY_CHARS - len(suffix)] + suffix
                    if key not in out and key not in reserved:
                        break
                    seq += 1
            else:
                key = raw_key
            out[key] = bound_raw_input(v, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [
            bound_raw_input(item, depth=depth + 1)
            for item in value[:MAX_RAW_INPUT_ITEMS]
        ]
    return bound_text(str(value), max_chars=MAX_RAW_INPUT_STR_CHARS)


def snapshot_store_prune_candidates(store: Any) -> dict[str, tuple[Any, int]]:
    """Capture current LiveEventStore keys with their log identity and touch generation."""
    with store._lock:
        return {
            sid: (log, store._key_gen.get(sid, 0))
            for sid, log in store._logs.items()
        }


def prune_store_orphans(
    store: Any,
    active_session_ids: set[str],
    *,
    candidates: dict[str, tuple[Any, int]] | None = None,
) -> int:
    """Drop in-memory logs whose session registrations were purged.

    When ``candidates`` (taken before querying durable registrations) is
    supplied, only keys present in that snapshot with unchanged log identity
    and touch generation are removed, preventing a concurrent registration or
    revival from losing events.
    """
    with store._lock:
        stale: list[str] = []
        for sid, log in store._logs.items():
            if sid in active_session_ids:
                continue
            if candidates is not None:
                expected = candidates.get(sid)
                if expected is None or expected != (log, store._key_gen.get(sid, 0)):
                    continue
            stale.append(sid)
        removed = 0
        for sid in stale:
            if store._drop_locked(sid):
                removed += 1
        return removed


async def prune_orphaned_live_state(db: Any, app_state: Any) -> int:
    """Drop in-memory event logs and backfill records for purged live sessions.

    Snapshots pruning candidates BEFORE reading durable registrations on the
    worker thread so a session that registers, revives, or ingests events
    concurrently across the ``await`` boundary is never dropped.
    """
    live_store = getattr(app_state, "live_event_store", None)
    backfill_reg = getattr(app_state, "history_backfill", None)
    if live_store is None and backfill_reg is None:
        return 0
    store_candidates = (
        live_store.snapshot_prune_candidates() if live_store is not None else None
    )
    backfill_candidates = (
        backfill_reg.snapshot_prune_candidates() if backfill_reg is not None else None
    )
    if not store_candidates and not backfill_candidates:
        return 0
    retained_ids = await asyncio.to_thread(db.active_live_session_and_alias_ids)
    pruned = (
        live_store.prune_orphans(retained_ids, candidates=store_candidates)
        if live_store is not None and store_candidates
        else 0
    )
    if backfill_reg is not None and backfill_candidates:
        backfill_reg.prune_orphans(retained_ids, candidates=backfill_candidates)
    if pruned:
        log.info(
            "Live-session reaper pruned %d orphaned in-memory event log(s)",
            pruned,
        )
    return int(pruned)
