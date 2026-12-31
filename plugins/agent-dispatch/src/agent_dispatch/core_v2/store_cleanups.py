"""Deferred workspace and session cleanup queue mixin for ``TaskStoreV2``."""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, cast

from .admission import row_machine_matches
from .models import build_label_filter_sql

if TYPE_CHECKING:
    from .store import TaskStoreV2


class _StoreCleanupsMixin:
    """Deferred workspace, keyed-workspace, and Bridge session teardown queues."""

    def enqueue_workspace_cleanup(
        self,
        worktree_id: str,
        *,
        task_id: str,
        repo: str | None = None,
        target: str | None = None,
        now: float | None = None,
    ) -> None:
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute(
                "INSERT OR IGNORE INTO v2_workspace_cleanups "
                "(worktree_id, task_id, repo, target, created_at) VALUES (?, ?, ?, ?, ?)",
                (worktree_id, task_id, repo, target, ts),
            )

    def enqueue_unadopted_workspace_cleanup(
        self,
        worktree_id: str,
        *,
        task_id: str,
        repo: str | None = None,
        target: str | None = None,
        now: float | None = None,
    ) -> bool:
        """Atomically enqueue a rejected workspace allocation ONLY if unadopted by any active row."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                in_att = store._conn.execute(
                    "SELECT 1 FROM task_attachments "
                    "WHERE worktree_id = ? AND detached_at IS NULL LIMIT 1",
                    (worktree_id,),
                ).fetchone()
                in_pending = store._conn.execute(
                    "SELECT 1 FROM tasks WHERE pending_worktree_id = ? LIMIT 1",
                    (worktree_id,),
                ).fetchone()
                if in_att is not None or in_pending is not None:
                    store._conn.execute("COMMIT")
                    return False
                store._conn.execute(
                    "INSERT OR IGNORE INTO v2_workspace_cleanups "
                    "(worktree_id, task_id, repo, target, created_at) VALUES (?, ?, ?, ?, ?)",
                    (worktree_id, task_id, repo, target, ts),
                )
                store._conn.execute("COMMIT")
                return True
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def list_workspace_cleanups_with_repo(
        self,
        *,
        repo: str | None = None,
        target: str | None = None,
        machine: str | None = None,
        labels: Sequence[str] | None = None,
        reject_labels: Sequence[str] | None = None,
        allow_owner: str | None = None,
    ) -> list[tuple[str, str, str | None]]:
        store = cast("TaskStoreV2", self)
        label_sql, label_params = build_label_filter_sql(
            labels,
            reject_labels=reject_labels,
            allow_owner=allow_owner,
            table_alias="t",
            require_task_row=True,
        )
        with store._lock:
            rows = store._conn.execute(
                "SELECT wc.worktree_id, wc.task_id, "
                "COALESCE(t.execution_project, wc.repo, t.repo) AS eff_repo, "
                "t.target_machine AS target_machine "
                "FROM v2_workspace_cleanups wc "
                "LEFT JOIN tasks t ON t.id = wc.task_id "
                "WHERE (? IS NULL OR COALESCE(t.repo, wc.repo) = ?) "
                "AND (? IS NULL OR COALESCE(wc.target, t.target) IS NULL "
                "     OR COALESCE(wc.target, t.target) = ?) "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM v2_session_cleanups sc "
                "  WHERE sc.task_id = wc.task_id AND sc.blocks_claim = 1"
                ") "
                f"{label_sql} "
                "ORDER BY wc.created_at ASC",
                (repo, repo, target, target, *label_params),
            ).fetchall()
            return [
                (
                    str(r["worktree_id"]),
                    str(r["task_id"]),
                    str(r["eff_repo"]) if r["eff_repo"] is not None else None,
                )
                for r in rows
                if machine is None or row_machine_matches(r["target_machine"], machine)
            ]

    def list_workspace_key_cleanups_with_repo(
        self,
        *,
        repo: str | None = None,
        target: str | None = None,
        machine: str | None = None,
        labels: Sequence[str] | None = None,
        reject_labels: Sequence[str] | None = None,
        allow_owner: str | None = None,
    ) -> list[tuple[str, str, str | None]]:
        store = cast("TaskStoreV2", self)
        label_sql, label_params = build_label_filter_sql(
            labels,
            reject_labels=reject_labels,
            allow_owner=allow_owner,
            table_alias="t",
            require_task_row=True,
        )
        with store._lock:
            rows = store._conn.execute(
                "SELECT wc.dedup_key, wc.task_id, "
                "COALESCE(t.execution_project, wc.repo, t.repo) AS eff_repo, "
                "t.target_machine AS target_machine "
                "FROM v2_workspace_key_cleanups wc "
                "LEFT JOIN tasks t ON t.id = wc.task_id "
                "WHERE (? IS NULL OR COALESCE(t.repo, wc.repo) = ?) "
                "AND (? IS NULL OR COALESCE(wc.target, t.target) IS NULL "
                "     OR COALESCE(wc.target, t.target) = ?) "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM v2_session_cleanups sc "
                "  WHERE sc.task_id = wc.task_id AND sc.blocks_claim = 1"
                ") "
                f"{label_sql} "
                "ORDER BY wc.created_at ASC",
                (repo, repo, target, target, *label_params),
            ).fetchall()
            return [
                (
                    str(r["dedup_key"]),
                    str(r["task_id"]),
                    str(r["eff_repo"]) if r["eff_repo"] is not None else None,
                )
                for r in rows
                if machine is None or row_machine_matches(r["target_machine"], machine)
            ]

    def list_workspace_cleanups(
        self,
        *,
        repo: str | None = None,
        target: str | None = None,
    ) -> list[tuple[str, str]]:
        store = cast("TaskStoreV2", self)
        with store._lock:
            rows = store._conn.execute(
                "SELECT wc.worktree_id, wc.task_id "
                "FROM v2_workspace_cleanups wc "
                "LEFT JOIN tasks t ON t.id = wc.task_id "
                "WHERE (? IS NULL OR COALESCE(wc.repo, t.repo) = ?) "
                "AND (? IS NULL OR COALESCE(wc.target, t.target) IS NULL "
                "     OR COALESCE(wc.target, t.target) = ?) "
                "ORDER BY wc.created_at ASC",
                (repo, repo, target, target),
            ).fetchall()
            return [(str(r["worktree_id"]), str(r["task_id"])) for r in rows]

    def complete_workspace_cleanup(self, worktree_id: str) -> bool:
        store = cast("TaskStoreV2", self)
        with store._lock:
            cur = store._conn.execute(
                "DELETE FROM v2_workspace_cleanups WHERE worktree_id = ?",
                (worktree_id,),
            )
            return cur.rowcount > 0

    def enqueue_session_cleanup(
        self,
        dedup_key: str,
        *,
        task_id: str,
        bridge_session_id: str | None = None,
        repo: str | None = None,
        target: str | None = None,
        now: float | None = None,
    ) -> None:
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute(
                "INSERT OR IGNORE INTO v2_session_cleanups "
                "(dedup_key, task_id, bridge_session_id, repo, target, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (dedup_key, task_id, bridge_session_id, repo, target, ts),
            )

    def list_session_cleanups(
        self,
        *,
        repo: str | None = None,
        target: str | None = None,
        machine: str | None = None,
        labels: Sequence[str] | None = None,
        reject_labels: Sequence[str] | None = None,
        allow_owner: str | None = None,
    ) -> list[tuple[str, str, str | None]]:
        store = cast("TaskStoreV2", self)
        label_sql, label_params = build_label_filter_sql(
            labels,
            reject_labels=reject_labels,
            allow_owner=allow_owner,
            table_alias="t",
            require_task_row=True,
        )
        with store._lock:
            rows = store._conn.execute(
                "SELECT sc.dedup_key, sc.task_id, sc.bridge_session_id, "
                "t.target_machine AS target_machine "
                "FROM v2_session_cleanups sc "
                "LEFT JOIN tasks t ON t.id = sc.task_id "
                "WHERE (? IS NULL OR COALESCE(sc.repo, t.repo) = ?) "
                "AND (? IS NULL OR COALESCE(sc.target, t.target) IS NULL "
                "     OR COALESCE(sc.target, t.target) = ?) "
                f"{label_sql} "
                "ORDER BY sc.created_at ASC",
                (repo, repo, target, target, *label_params),
            ).fetchall()
            return [
                (
                    str(r["dedup_key"]),
                    str(r["task_id"]),
                    str(r["bridge_session_id"]) if r["bridge_session_id"] is not None else None,
                )
                for r in rows
                if machine is None or row_machine_matches(r["target_machine"], machine)
            ]

    def complete_session_cleanup(self, dedup_key: str) -> bool:
        store = cast("TaskStoreV2", self)
        with store._lock:
            cur = store._conn.execute(
                "DELETE FROM v2_session_cleanups WHERE dedup_key = ?",
                (dedup_key,),
            )
            return cur.rowcount > 0

    def complete_session_cleanup_for_session(self, task_id: str, bridge_session_id: str) -> int:
        """Delete any pending session-cleanup obligations resolved for ``(task_id, bridge_session_id)``."""
        store = cast("TaskStoreV2", self)
        with store._lock:
            cur = store._conn.execute(
                "DELETE FROM v2_session_cleanups WHERE task_id = ? AND bridge_session_id = ?",
                (task_id, bridge_session_id),
            )
            return int(cur.rowcount)

    def get_session_cleanup_request(self, dedup_key: str) -> dict[str, Any] | None:
        """Return retained creation-request metadata for a keyed session cleanup, if recorded."""
        store = cast("TaskStoreV2", self)
        with store._lock:
            row = store._conn.execute(
                "SELECT sc.request_json, sc.repo, sc.created_at, t.execution_project "
                "FROM v2_session_cleanups sc "
                "LEFT JOIN tasks t ON t.id = sc.task_id "
                "WHERE sc.dedup_key = ?",
                (dedup_key,),
            ).fetchone()
            if row is None:
                return None
            parsed: dict[str, Any] = {}
            if row["request_json"]:
                try:
                    loaded = json.loads(str(row["request_json"]))
                    if isinstance(loaded, dict):
                        parsed = loaded
                except ValueError:
                    parsed = {}
            if row["execution_project"]:
                parsed["repo"] = str(row["execution_project"])
            elif row["repo"] and "repo" not in parsed:
                parsed["repo"] = str(row["repo"])
            parsed["_created_at"] = float(row["created_at"] or 0.0)
            return parsed

    def list_workspace_key_cleanups(
        self,
        *,
        repo: str | None = None,
        target: str | None = None,
    ) -> list[tuple[str, str]]:
        store = cast("TaskStoreV2", self)
        with store._lock:
            rows = store._conn.execute(
                "SELECT wc.dedup_key, wc.task_id "
                "FROM v2_workspace_key_cleanups wc "
                "LEFT JOIN tasks t ON t.id = wc.task_id "
                "WHERE (? IS NULL OR COALESCE(wc.repo, t.repo) = ?) "
                "AND (? IS NULL OR COALESCE(wc.target, t.target) IS NULL "
                "     OR COALESCE(wc.target, t.target) = ?) "
                "ORDER BY wc.created_at ASC",
                (repo, repo, target, target),
            ).fetchall()
            return [(str(r["dedup_key"]), str(r["task_id"])) for r in rows]

    def complete_workspace_key_cleanup(self, dedup_key: str) -> bool:
        store = cast("TaskStoreV2", self)
        with store._lock:
            cur = store._conn.execute(
                "DELETE FROM v2_workspace_key_cleanups WHERE dedup_key = ?",
                (dedup_key,),
            )
            return cur.rowcount > 0
