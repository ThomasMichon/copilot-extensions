"""Database maintenance helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from .db import Database


class _MaintenanceMixin:
    """Garbage collection and size-management helpers."""

    def gc_retained_relationship_session_ids(self) -> set[str]:
        """Keep original handles until relationship or recovery settlement."""
        db = cast("Database", self)
        retained = {
            row["id"] for row in db.execute_read(
                f"SELECT id FROM sessions WHERE ({db._retained_recovery_held_predicate()})"
            )
        }
        if not db.execute_read(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='remote_acp_relationships'"
        ):
            return retained
        return retained | {
            row["session_id"] for row in db.execute_read(
                "SELECT session_id FROM remote_acp_relationships WHERE phase != 'closed'"
            )
        }

    def gc_eligible_session_ids(
        self, statuses: list[str], cutoff_ts: float
    ) -> list[str]:
        """Return ids of sessions in ``statuses`` last updated before ``cutoff_ts``.

        Used by the GC sweep to find terminal/disconnected sessions whose
        relay metadata is past the retention window, excluding relationships
        that still need their original handle for recovery or settlement.
        """
        if not statuses:
            return []
        db = cast("Database", self)
        placeholders = ",".join("?" for _ in statuses)
        rows = db.execute_read(
            f"SELECT id, target_json FROM sessions WHERE status IN ({placeholders}) "
            "AND runtime_custody_json IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM turns WHERE turns.session_id=sessions.id "
            "AND turns.runtime_custody_json IS NOT NULL) "
            "AND NOT (sessions.status != 'ended' "
            "AND (sessions.successor_id IS NULL "
            "OR COALESCE(json_valid(sessions.config_json) = 1 "
            "AND json_extract(sessions.config_json, '$.placement_reactivated') = 1, 0)) "
            "AND ("
            "COALESCE(json_valid(sessions.config_json) = 1 "
            "AND json_extract(sessions.config_json, '$.placement_assigned') = 1, 0) "
            "OR (sessions.target_type = 'local' AND ("
            "COALESCE(sessions.target_dir, '') NOT IN ('', '.') "
            "OR COALESCE(json_valid(sessions.target_json) = 1 "
            "AND (json_extract(sessions.target_json, '$.worktree_id') IS NOT NULL "
            "OR COALESCE(json_extract(sessions.target_json, '$.explicit_cwd'), 0) != 0 "
            "OR (json_extract(sessions.target_json, '$.type') = 'local' "
            "AND COALESCE(json_extract(sessions.target_json, '$.project'), '') = '' "
            "AND COALESCE(json_extract(sessions.target_json, '$.cwd'), '') != '')), 0))) "
            "OR EXISTS (SELECT 1 FROM worktree_ownership wo "
            "WHERE wo.session_id = sessions.id))) "
            f"AND NOT ({db._retained_recovery_held_predicate()}) "
            "AND updated_at < ? ORDER BY updated_at",
            (*statuses, cutoff_ts),
        )
        retained = self.gc_retained_relationship_session_ids()
        eligible: list[str] = []
        for r in rows:
            if r["id"] in retained:
                continue
            if self._is_core_v2_target_json(r["target_json"]):
                continue
            eligible.append(r["id"])
        return eligible

    @staticmethod
    def _is_core_v2_target_json(raw: object) -> bool:
        if not isinstance(raw, str) or "_core_v2_owned" not in raw:
            return False
        import json

        try:
            parsed = json.loads(raw)
        except ValueError:
            return False
        venue = parsed.get("venue") if isinstance(parsed, dict) else None
        from .subtree_targeting import is_genuine_core_v2_venue

        return is_genuine_core_v2_venue(venue)

    def gc_status_summary(self, statuses: list[str]) -> dict[str, float | int | None]:
        """Summarize the retained population for the configured GC statuses."""
        if not statuses:
            return {
                "count": 0,
                "oldest_updated_at": None,
                "newest_updated_at": None,
            }
        db = cast("Database", self)
        placeholders = ",".join("?" for _ in statuses)
        rows = db.execute_read(
            f"SELECT COUNT(*) AS n, MIN(updated_at) AS oldest_updated_at, "
            f"MAX(updated_at) AS newest_updated_at FROM sessions "
            f"WHERE status IN ({placeholders})",
            tuple(statuses),
        )
        row = rows[0] if rows else None
        return {
            "count": int(row["n"]) if row and row["n"] is not None else 0,
            "oldest_updated_at": row["oldest_updated_at"] if row else None,
            "newest_updated_at": row["newest_updated_at"] if row else None,
        }

    def db_size_info(self) -> dict[str, int]:
        """Return page/byte stats for the DB file (drives the VACUUM decision)."""
        db = cast("Database", self)
        conn = db._get_conn()
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
        return {
            "page_size": page_size,
            "page_count": page_count,
            "freelist_count": freelist,
            "total_bytes": page_size * page_count,
            "free_bytes": page_size * freelist,
        }

    def vacuum(self) -> None:
        """Checkpoint the WAL and VACUUM, returning freed pages to the OS.

        Runs under the write lock so no write interleaves. VACUUM rewrites
        the file; the scratch space it needs is ~the *live* content size
        (tiny when the DB is mostly freelist), so it succeeds even on a
        nearly-full disk. VACUUM cannot run inside an open transaction, so we
        commit any pending one first.
        """
        db = cast("Database", self)
        db.flush()
        conn = db._get_conn()
        with db._write_lock:
            if conn.in_transaction:
                conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("VACUUM")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
