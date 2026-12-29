"""Read metadata-only undelivered input depth for the existing live registry."""

from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING, Any

from .live_message_schema import PREDICATE

if TYPE_CHECKING:
    from .db import Database


def registry_inbox_depths(db: Database, rows: list[dict[str, Any]]) -> dict[str, int]:
    identities = {
        row["session_id"]: (row.get("pid"), row.get("process_started_at"), row["registered_at"])
        for row in rows if row.get("status") == "live"
    }
    if not identities:
        return {}
    # Use a grouped metadata-only read; the queue and registration remain unchanged.
    try:
        counts = db.execute_read(
            "SELECT s.session_id,s.pid,s.process_started_at,s.registered_at,count(m.id) "
            "FROM live_sessions AS s LEFT JOIN "
            f"(SELECT id, session_id FROM live_messages WHERE delivered_at IS NULL AND {PREDICATE}) AS m "
            "ON m.session_id=s.session_id "
            "WHERE s.status='live' AND s.session_id IN (SELECT value FROM json_each(?)) "
            "GROUP BY s.session_id",
            (json.dumps(list(identities)),),
        )
    except sqlite3.Error:
        return {}
    return {
        str(row[0]): int(row[4]) for row in counts if tuple(row)[1:4] == identities.get(row[0])
    }
