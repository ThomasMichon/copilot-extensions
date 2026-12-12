"""Atomic claiming, withdrawal and inspection of extension controls."""

from __future__ import annotations
import json
from .owner_membership_signal import commit as commit_membership

from typing import Any

from .db_live_session_aliases import CANONICAL_SESSION_SQL as _CANON, MESSAGE_TARGET_SQL
from .runtime_custody import RuntimeCustodyError
from .db_operations import DatabaseOperations


class LiveControlsMixin(DatabaseOperations):
    def claim_live_controls(
        self, session_id: str, now: float, max_age: float, *, readiness_only: bool = False,
        questions_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Claim a session's pending controls for its extension to apply.

        One transaction selects the unclaimed controls and stamps
        ``claimed_at``, so each control goes to exactly one poll, and a
        claimed control can no longer be withdrawn by its requester's timeout
        (see :meth:`withdraw_live_control`). Controls older than ``max_age``
        are expired instead: their requester is gone (e.g. the daemon
        restarted mid-wait), so they must never apply late.
        """
        from .live_questions import QUESTION_CONTROL

        selected = (
            f"kind = '{QUESTION_CONTROL}'" if questions_only else
            "kind = 'control:plugin-readiness'" if readiness_only else
            f"kind LIKE 'control:%' AND kind != '{QUESTION_CONTROL}'"
        )
        canon_rows = self.execute_read(f"SELECT {_CANON}", (session_id, session_id))
        canon_sid = canon_rows[0][0] if canon_rows else session_id
        if not self.execute_read(
            f"SELECT 1 FROM live_messages WHERE session_id=? AND {selected} "
            "AND disposition_json IS NULL "
            "AND ((delivered_at IS NULL AND claimed_at IS NULL) "
            "OR runtime_custody_json IS NOT NULL OR handoff_json IS NOT NULL) LIMIT 1",
            (canon_sid,),
        ):
            return []
        with self._write_lock:
            conn = self._get_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                session_id = conn.execute(
                    f"SELECT {_CANON}", (session_id, session_id)
                ).fetchone()[0]
                if conn.execute(
                    f"SELECT 1 FROM live_messages WHERE session_id=? AND {selected} "
                    "AND disposition_json IS NULL "
                    "AND (runtime_custody_json IS NOT NULL OR handoff_json IS NOT NULL) LIMIT 1",
                    (session_id,),
                ).fetchone() is not None:
                    raise RuntimeCustodyError(
                        "Associated controls require qualified control handoff admission"
                    )
                conn.execute(
                    "UPDATE live_messages SET delivered_at=?, outcome='expired' "
                    f"WHERE session_id=? AND {selected} "
                    "AND disposition_json IS NULL "
                    "AND delivered_at IS NULL AND claimed_at IS NULL AND created_at < ?",
                    (now, session_id, now - max_age),
                )
                rows = [dict(r) for r in conn.execute(
                    "SELECT * FROM live_messages WHERE session_id=? "
                    f"AND {selected} AND delivered_at IS NULL "
                    "AND disposition_json IS NULL "
                    "AND claimed_at IS NULL ORDER BY id ASC",
                    (session_id,),
                ).fetchall()]
                if rows:
                    placeholders = ",".join("?" for _ in rows)
                    conn.execute(
                        f"UPDATE live_messages SET claimed_at=? WHERE id IN ({placeholders})",
                        (now, *(r["id"] for r in rows)),
                    )
                commit_membership(conn, membership=False)
            except Exception:
                conn.rollback()
                raise
        return rows

    def withdraw_live_control(self, session_id: str, control_id: int, now: float) -> bool:
        """Withdraw a control nobody has claimed yet; True when withdrawn.

        False means the extension already claimed it (it may be applying it
        now) or it already has an outcome -- the requester must then report
        that outcome, or that the change is in flight, never "not applied".
        """
        cur = self.execute_write(
            "UPDATE live_messages SET delivered_at=?, outcome='withdrawn' "
            f"WHERE session_id={_CANON} AND id=? AND kind LIKE 'control:%' "
            "AND delivered_at IS NULL AND claimed_at IS NULL "
            "AND disposition_json IS NULL "
            "AND runtime_custody_json IS NULL AND handoff_json IS NULL",
            (now, session_id, session_id, control_id),
        )
        return cur.rowcount == 1

    def live_control_state(
        self, session_id: str, control_id: int, *, include_body: bool = False,
    ) -> dict[str, Any] | None:
        """A control's ``claimed_at`` and ``outcome`` (``None`` if unknown)."""
        columns = "claimed_at, outcome, disposition_json, kind, body" if include_body else "claimed_at, outcome, disposition_json"
        rows = self.execute_read(
            f"SELECT {columns} FROM live_messages "
            f"WHERE session_id={MESSAGE_TARGET_SQL} AND id=? AND kind LIKE 'control:%'",
            (session_id, session_id, session_id, control_id),
        )
        if not rows:
            return None
        result = dict(rows[0])
        if result.get("disposition_json") is None:
            result.pop("disposition_json", None)
        elif json.loads(result["disposition_json"])["state"] == "rejected":
            result["outcome"] = "rejected"
        return result
