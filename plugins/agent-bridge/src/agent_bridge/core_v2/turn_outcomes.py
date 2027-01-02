"""Legacy-store custody for terminal outcomes awaiting Core registry admission."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .store_identity import verify_open_store
from .transports import TransportUnavailableError

if TYPE_CHECKING:
    from agent_bridge.db import Database

    from .session_view import CoreV2SessionRecord, SessionRegistryStore


@dataclass(frozen=True)
class TurnOutcome:
    status: str
    response_text: str
    thought_text: str
    stop_reason: str
    tool_calls: list[dict[str, Any]] | None = None


@dataclass(frozen=True)
class TurnBinding:
    session_created_at: float
    venue_id: str
    turn_created_at: float
    prompt: str


def bind_turn(registry: SessionRegistryStore, session_id: str, turn_index: int) -> TurnBinding | None:
    with registry._lock:
        row = registry._conn.execute(
            "SELECT s.created_at,s.venue_id,t.created_at,t.prompt FROM v2_turns t "
            "JOIN v2_sessions s USING (session_id) WHERE t.session_id=? AND t.turn_index=?",
            (session_id, turn_index),
        ).fetchone()
    return TurnBinding(row[0], row[1], row[2], row[3]) if row is not None else None


def retain_turn_outcome(
    db: Database, session_id: str, turn_index: int, binding: TurnBinding, outcome: TurnOutcome,
) -> None:
    with db._write_connection(nowait=True) as conn:
        original_sync = int(conn.execute("PRAGMA synchronous").fetchone()[0])
        conn.execute("PRAGMA synchronous=FULL")
        try:
            conn.execute("BEGIN IMMEDIATE")
            if verify_open_store(db.owner_database_identity, db.db_path) is None:
                raise TransportUnavailableError("session-turn-outcome-store-unconfirmed")
            prior = conn.execute(
                "SELECT session_created_at,venue_id,turn_created_at,status FROM core_v2_turn_outcomes "
                "WHERE session_id=? AND turn_index=?", (session_id, turn_index),
            ).fetchone()
            receipt = (binding.session_created_at, binding.venue_id, binding.turn_created_at, outcome.status)
            if prior is not None:
                if tuple(prior) != receipt:
                    raise TransportUnavailableError("session-turn-outcome-conflict")
            else:
                row = conn.execute(
                    "INSERT INTO turns (session_id,turn_index,prompt,started_at,response_text,"
                    "thought_text,stop_reason,tool_calls_json,completed_at) VALUES (?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(session_id,turn_index) DO UPDATE SET response_text=excluded.response_text, "
                    "thought_text=excluded.thought_text,stop_reason=excluded.stop_reason, "
                    "tool_calls_json=excluded.tool_calls_json,completed_at=excluded.completed_at "
                    "WHERE turns.prompt=excluded.prompt",
                    (
                        session_id, turn_index, binding.prompt, binding.turn_created_at,
                        outcome.response_text, outcome.thought_text, outcome.stop_reason,
                        json.dumps(outcome.tool_calls or []), time.time(),
                    ),
                )
                if row.rowcount != 1:
                    raise TransportUnavailableError("session-turn-outcome-conflict")
                conn.execute("INSERT INTO core_v2_turn_outcomes VALUES (?,?,?,?,?,?)", (session_id, turn_index, *receipt))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.execute(f"PRAGMA synchronous={original_sync}")


def retained_turn_status(
    db: Database, record: CoreV2SessionRecord, turn: dict[str, Any],
) -> str | None:
    matches = db.execute_read(
        "SELECT o.status FROM core_v2_turn_outcomes o JOIN turns t USING(session_id,turn_index) "
        "WHERE o.session_id=? AND o.turn_index=? AND o.session_created_at=? AND o.venue_id=? "
        "AND o.turn_created_at=? AND t.prompt=? AND t.completed_at IS NOT NULL",
        (
            record.session_id, turn["turn_index"], record.created_at, record.venue_id,
            turn["created_at"], turn["prompt"],
        ),
    )
    return str(matches[0]["status"]) if matches else None


def release_uncommitted_turn_on(
    conn: sqlite3.Connection, session_id: str, turn_index: int, dedup_key: str | None,
) -> None:
    """Release only a pending receipt reservation inside the caller's registry transaction."""
    removed = conn.execute(
        "DELETE FROM v2_turns WHERE session_id=? AND turn_index=? AND status='pending_receipt'",
        (session_id, turn_index),
    )
    if removed.rowcount:
        if dedup_key is not None:
            conn.execute("DELETE FROM v2_turn_keys WHERE session_id=? AND dedup_key=?", (session_id, dedup_key))
        conn.execute(
            "UPDATE v2_sessions SET turn_count=turn_count-1 WHERE session_id=? AND turn_count=?",
            (session_id, turn_index + 1),
        )
