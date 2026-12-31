"""Settlement and bounded orphan healing for ``ordinary-resume:*:cli`` launch gates."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from .db_core import LIVE_SESSION_STALE_SECONDS

log = logging.getLogger("agent-bridge")


def _has_table(conn: Any, table_name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone() is not None


def cached_local_worktree_head(state: Any, worktree_id: str | None) -> str | None:
    """Return the unique fresh, complete cached local owner head for ``worktree_id``."""
    if not worktree_id:
        return None
    cache = getattr(state, "worktree_discovery_cache", None)
    resolver = getattr(state, "resolver", None)
    if cache is None or resolver is None:
        return None
    refresh = getattr(cache, "_refresh", None)
    if refresh is None or not callable(getattr(refresh, "metadata", None)):
        return None
    raw_meta = refresh.metadata()
    source_meta = raw_meta.get("sources") if isinstance(raw_meta, dict) else None
    if not isinstance(source_meta, dict):
        return None
    from .bridge_observations import local_machine
    from .routes.worktree_refresh import worktree_sources

    machine = local_machine(resolver)
    if not machine:
        return None
    configured = worktree_sources(resolver)
    heads: set[str] = set()
    for name, entries in cache.get_all().items():
        obs = source_meta.get(name)
        if not (
            isinstance(obs, dict)
            and obs.get("freshness") == "fresh"
            and obs.get("completeness") == "complete"
        ):
            continue
        config = configured.get(name)
        if (
            config is None
            or not getattr(config, "project", None)
            or not getattr(config, "worktree_discovery", False)
            or getattr(config, "host", None)
            or getattr(config, "provider", None)
        ):
            continue
        for entry in entries:
            if (
                entry.id == worktree_id
                and entry.machine.casefold() == machine.casefold()
                and isinstance(entry.last_session_id, str)
                and entry.last_session_id
            ):
                heads.add(entry.last_session_id)
    return next(iter(heads)) if len(heads) == 1 else None


def clear_orphaned_ordinary_resume_gate(
    conn: Any,
    worktree_id: str,
    cur_sid: str,
    now: float,
    *,
    expected_head_session_id: str | None = None,
    head_lookup: Callable[[str], str | None] | None = None,
) -> None:
    """Clear a proven-obsolete ``ordinary-resume:*:cli`` launch gate in-tx.

    Ordinary CLI resume retains its gate if its 30s confirmation loop times out,
    so a late-arriving target session can still register. Once that target
    session has already claimed the reservation and exited, or the workspace's
    authoritative head has moved on with no active reservation or nonterminal
    acquisition attempt on the worktree, keeping the old gate would permanently
    block successor sessions.
    """
    if not _has_table(conn, "acquisition_launch_gates"):
        return
    gate = conn.execute(
        "SELECT delivery_id, mode, native_session_id FROM acquisition_launch_gates "
        "WHERE worktree_id=?",
        (worktree_id,),
    ).fetchone()
    if gate is None or gate["mode"] != "cli":
        return
    delivery_id = gate["delivery_id"]
    gated_native = gate["native_session_id"]
    if (
        not isinstance(delivery_id, str)
        or not delivery_id.startswith("ordinary-resume:")
        or not isinstance(gated_native, str)
        or not gated_native
        or gated_native == cur_sid
    ):
        return
    fresh_gated = conn.execute(
        "SELECT 1 FROM live_sessions WHERE session_id=? AND status='live' AND updated_at>=?",
        (gated_native, now - LIVE_SESSION_STALE_SECONDS),
    ).fetchone()
    if fresh_gated is not None:
        return
    res_row = conn.execute(
        "SELECT claimed_by_session_id, expires_at FROM cli_mode_reservations "
        "WHERE worktree_id=?",
        (worktree_id,),
    ).fetchone()
    claimed_by_gated = (
        res_row is not None and res_row["claimed_by_session_id"] == gated_native
    )
    unclaimed_active = (
        res_row is not None
        and res_row["claimed_by_session_id"] is None
        and (res_row["expires_at"] or 0.0) > now
    )
    active_attempt = False
    if _has_table(conn, "acquisition_attempts"):
        active_attempt = conn.execute(
            "SELECT 1 FROM acquisition_attempts WHERE (delivery_id=? OR worktree_id=?) "
            "AND state NOT IN ('completed', 'refused', 'failed', 'cancelled')",
            (delivery_id, worktree_id),
        ).fetchone() is not None
    superseded_by_owner = False
    if not claimed_by_gated and not unclaimed_active and not active_attempt:
        owner_head = (
            expected_head_session_id
            if expected_head_session_id is not None
            else (head_lookup(worktree_id) if head_lookup is not None else None)
        )
        superseded_by_owner = isinstance(owner_head, str) and owner_head == cur_sid
    if not (claimed_by_gated or superseded_by_owner):
        return
    conn.execute(
        "DELETE FROM acquisition_launch_gates WHERE worktree_id=? AND delivery_id=?",
        (worktree_id, delivery_id),
    )
    conn.execute(
        "DELETE FROM cli_mode_reservations WHERE worktree_id=? AND claimed_by_session_id=?",
        (worktree_id, gated_native),
    )
    log.warning(
        "Cleared orphaned ordinary-resume CLI launch gate on %s (prior=%s, successor=%s, reason=%s)",
        worktree_id,
        gated_native,
        cur_sid,
        "reservation_already_claimed" if claimed_by_gated else "owner_head_superseded",
    )


def release_satisfied_ordinary_resume_gate(
    conn: Any,
    worktree_id: str,
    cur_sid: str,
    now: float,
) -> None:
    """Release an ``ordinary-resume:*:cli`` gate once its exact native registers fresh."""
    if abs(time.time() - now) >= LIVE_SESSION_STALE_SECONDS:
        return
    if not _has_table(conn, "acquisition_launch_gates"):
        return
    deleted = conn.execute(
        "DELETE FROM acquisition_launch_gates "
        "WHERE worktree_id=? AND mode='cli' "
        "AND delivery_id LIKE 'ordinary-resume:%' AND native_session_id=?",
        (worktree_id, cur_sid),
    ).rowcount
    if deleted:
        conn.execute(
            "DELETE FROM cli_mode_reservations WHERE worktree_id=? AND claimed_by_session_id=?",
            (worktree_id, cur_sid),
        )
