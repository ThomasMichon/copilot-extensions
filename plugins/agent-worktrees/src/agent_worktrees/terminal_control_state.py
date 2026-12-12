"""Transactional SQLite receipt store for keyed ``terminal-control`` operations.

Uses ``BEGIN IMMEDIATE`` + ``INSERT OR IGNORE`` so overlapping monitor
generations atomically claim each namespaced ``operation_key`` across processes
before performing a mutating pane operation, never evicting unresolved
(``pending``/``unknown``) receipts and failing closed if persistence is
unavailable.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

DEFAULT_RECEIPT_TTL_S = 300.0
MAX_OPERATION_RECEIPTS = 256


class ReceiptStoreUnavailable(RuntimeError):
    """Raised when persistent receipt storage cannot be opened or written."""


class TerminalControlStateStore:
    """Cross-process SQLite receipt store for idempotent ``open``/``close`` operations."""

    def __init__(
        self,
        path: Path | None,
        *,
        receipt_ttl_s: float = DEFAULT_RECEIPT_TTL_S,
        max_receipts: int = MAX_OPERATION_RECEIPTS,
    ) -> None:
        self.path = path
        self.receipt_ttl_s = max(1.0, float(receipt_ttl_s))
        self.max_receipts = max(1, int(max_receipts))

    @staticmethod
    def _sqlite_timeout_s(deadline: float | None) -> float:
        if deadline is None:
            return 5.0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ReceiptStoreUnavailable("operation deadline exhausted before acquiring receipt store lock")
        return max(0.05, min(5.0, remaining))

    def _connect(self, *, deadline: float | None = None) -> sqlite3.Connection:
        if self.path is None:
            raise ReceiptStoreUnavailable("no persistent receipt store configured")
        timeout_s = self._sqlite_timeout_s(deadline)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.path), timeout=timeout_s, isolation_level=None)
            conn.execute(f"PRAGMA busy_timeout = {max(50, int(timeout_s * 1000))}")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS operation_receipts ("
                "operation_key TEXT PRIMARY KEY, "
                "ts REAL NOT NULL, "
                "status TEXT NOT NULL, "
                "payload_json TEXT NOT NULL)"
            )
            return conn
        except (sqlite3.Error, OSError) as exc:
            raise ReceiptStoreUnavailable(f"failed to open terminal receipt store: {exc}") from exc

    def claim_key(
        self,
        operation_key: str,
        *,
        request_fingerprint: Mapping[str, Any] | None = None,
        now_wall: float | None = None,
        deadline: float | None = None,
    ) -> tuple[bool, dict[str, Any] | None]:
        """Atomically claim *operation_key* across processes.

        Returns ``(True, None)`` when this caller won the claim and owns the
        operation, or ``(False, existing_record)`` when another caller already
        claimed or resolved *operation_key*. Never evicts unresolved rows or
        completed ``close:`` tombstones.
        """
        now = time.time() if now_wall is None else now_wall
        initial_payload = (
            json.dumps({"request_fingerprint": dict(request_fingerprint)}, separators=(",", ":"), ensure_ascii=False)
            if request_fingerprint is not None else "{}"
        )
        conn = self._connect(deadline=deadline)
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                # Only expire resolved open receipts; never drop unresolved rows or close tombstones.
                conn.execute(
                    "DELETE FROM operation_receipts WHERE status = 'resolved' "
                    "AND operation_key NOT LIKE 'close:%' AND ts < ?",
                    (now - self.receipt_ttl_s,),
                )
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO operation_receipts(operation_key, ts, status, payload_json) "
                    "VALUES (?, ?, 'pending', ?)",
                    (operation_key, now, initial_payload),
                )
                if cursor.rowcount == 1:
                    return True, None
                row = conn.execute(
                    "SELECT ts, status, payload_json FROM operation_receipts WHERE operation_key = ?",
                    (operation_key,),
                ).fetchone()
            if row is None:
                raise ReceiptStoreUnavailable("operation_key disappeared during claim")
            decoded = json.loads(str(row[2]))
            return False, {
                "ts": float(row[0]),
                "status": str(row[1]),
                **(decoded if isinstance(decoded, dict) else {}),
            }
        except (sqlite3.Error, ValueError) as exc:
            raise ReceiptStoreUnavailable(f"failed to claim operation_key: {exc}") from exc
        finally:
            conn.close()

    def release_unattempted(self, operation_key: str, *, deadline: float | None = None) -> None:
        """Delete a ``pending`` claim that failed before invoking the backend."""
        if self.path is None:
            return
        try:
            conn = self._connect(deadline=deadline)
        except ReceiptStoreUnavailable:
            return
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "DELETE FROM operation_receipts WHERE operation_key = ? AND status = 'pending'",
                    (operation_key,),
                )
        except sqlite3.Error:
            pass
        finally:
            conn.close()

    def finalize_key(
        self,
        operation_key: str,
        *,
        status: str,
        payload: Mapping[str, Any],
        now_wall: float | None = None,
        deadline: float | None = None,
    ) -> None:
        """Record the terminal outcome (``resolved`` or ``unknown``) of a claimed key."""
        now = time.time() if now_wall is None else now_wall
        encoded = json.dumps(dict(payload), separators=(",", ":"), ensure_ascii=False)
        conn = self._connect(deadline=deadline)
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT OR REPLACE INTO operation_receipts(operation_key, ts, status, payload_json) "
                    "VALUES (?, ?, ?, ?)",
                    (operation_key, now, status, encoded),
                )
                # Evict oldest resolved open receipts past cap, preserving unresolved rows and close tombstones.
                conn.execute(
                    "DELETE FROM operation_receipts WHERE status = 'resolved' "
                    "AND operation_key NOT LIKE 'close:%' AND operation_key IN ("
                    "SELECT operation_key FROM operation_receipts WHERE status = 'resolved' "
                    "AND operation_key NOT LIKE 'close:%' ORDER BY ts DESC LIMIT -1 OFFSET ?)",
                    (self.max_receipts,),
                )
        except sqlite3.Error as exc:
            raise ReceiptStoreUnavailable(f"failed to finalize operation_key: {exc}") from exc
        finally:
            conn.close()
