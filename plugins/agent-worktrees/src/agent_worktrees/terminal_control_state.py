"""Transactional SQLite persistence for terminal-control associations and receipts.

Uses per-record SQLite WAL transactions so overlapping monitor generations
never overwrite each other's pane associations or operation receipts, and
binds pane associations to the terminal backend's incarnation.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

DEFAULT_RECEIPT_TTL_S = 300.0
MAX_OPEN_RECEIPTS = 256


class TerminalControlStateStore:
    """Cross-process SQLite store for pane->worktree associations and open receipts."""

    def __init__(
        self,
        path: Path | None,
        *,
        receipt_ttl_s: float = DEFAULT_RECEIPT_TTL_S,
        max_receipts: int = MAX_OPEN_RECEIPTS,
    ) -> None:
        self.path = path
        self.receipt_ttl_s = max(1.0, float(receipt_ttl_s))
        self.max_receipts = max(1, int(max_receipts))

    def _connect(self) -> sqlite3.Connection | None:
        if self.path is None:
            return None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.path), timeout=5.0, isolation_level=None)
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS pane_associations ("
                "incarnation TEXT NOT NULL, "
                "pane_id INTEGER NOT NULL, "
                "worktree_id TEXT NOT NULL, "
                "PRIMARY KEY (incarnation, pane_id))"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS open_receipts ("
                "operation_key TEXT PRIMARY KEY, "
                "ts REAL NOT NULL, "
                "status TEXT NOT NULL, "
                "incarnation TEXT NOT NULL, "
                "payload_json TEXT NOT NULL)"
            )
            return conn
        except (sqlite3.Error, OSError):
            return None

    def set_pane_association(self, incarnation: str, pane_id: int, worktree_id: str) -> None:
        conn = self._connect()
        if conn is None:
            return
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT OR REPLACE INTO pane_associations(incarnation, pane_id, worktree_id) "
                    "VALUES (?, ?, ?)",
                    (incarnation, pane_id, worktree_id),
                )
        except sqlite3.Error:
            pass
        finally:
            conn.close()

    def remove_pane_association(self, incarnation: str, pane_id: int) -> None:
        conn = self._connect()
        if conn is None:
            return
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "DELETE FROM pane_associations WHERE incarnation = ? AND pane_id = ?",
                    (incarnation, pane_id),
                )
        except sqlite3.Error:
            pass
        finally:
            conn.close()

    def list_pane_associations(self, incarnation: str) -> dict[int, str]:
        conn = self._connect()
        if conn is None:
            return {}
        try:
            rows = conn.execute(
                "SELECT pane_id, worktree_id FROM pane_associations WHERE incarnation = ?",
                (incarnation,),
            ).fetchall()
            return {int(pid): str(wt) for pid, wt in rows}
        except sqlite3.Error:
            return {}
        finally:
            conn.close()

    def prune_pane_associations(
        self,
        incarnation: str,
        stale_candidates: Mapping[int, str],
    ) -> None:
        """Delete stale associations only if their stored worktree_id is unchanged."""
        if not stale_candidates:
            return
        conn = self._connect()
        if conn is None:
            return
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                # Discard any rows from prior incarnations first.
                conn.execute("DELETE FROM pane_associations WHERE incarnation != ?", (incarnation,))
                for pid, wt in stale_candidates.items():
                    conn.execute(
                        "DELETE FROM pane_associations WHERE incarnation = ? AND pane_id = ? AND worktree_id = ?",
                        (incarnation, pid, wt),
                    )
        except sqlite3.Error:
            pass
        finally:
            conn.close()

    def get_receipt(
        self,
        operation_key: str,
        *,
        incarnation: str,
        now_wall: float | None = None,
    ) -> dict[str, Any] | None:
        conn = self._connect()
        if conn is None:
            return None
        now = time.time() if now_wall is None else now_wall
        try:
            row = conn.execute(
                "SELECT ts, status, incarnation, payload_json FROM open_receipts WHERE operation_key = ?",
                (operation_key,),
            ).fetchone()
            if row is None:
                return None
            ts, status, stored_inc, payload_json = float(row[0]), str(row[1]), str(row[2]), str(row[3])
            if now - ts > self.receipt_ttl_s or stored_inc != incarnation:
                return None
            decoded = json.loads(payload_json)
            if not isinstance(decoded, dict):
                return None
            return {"ts": ts, "status": status, "incarnation": stored_inc, **decoded}
        except (sqlite3.Error, ValueError):
            return None
        finally:
            conn.close()

    def put_receipt(
        self,
        operation_key: str,
        *,
        incarnation: str,
        status: str,
        payload: Mapping[str, Any],
        now_wall: float | None = None,
    ) -> None:
        conn = self._connect()
        if conn is None:
            return
        now = time.time() if now_wall is None else now_wall
        encoded = json.dumps(dict(payload), separators=(",", ":"), ensure_ascii=False)
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "DELETE FROM open_receipts WHERE ts < ? OR incarnation != ?",
                    (now - self.receipt_ttl_s, incarnation),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO open_receipts(operation_key, ts, status, incarnation, payload_json) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (operation_key, now, status, incarnation, encoded),
                )
                conn.execute(
                    "DELETE FROM open_receipts WHERE operation_key IN ("
                    "SELECT operation_key FROM open_receipts ORDER BY ts DESC LIMIT -1 OFFSET ?)",
                    (self.max_receipts,),
                )
        except sqlite3.Error:
            pass
        finally:
            conn.close()
