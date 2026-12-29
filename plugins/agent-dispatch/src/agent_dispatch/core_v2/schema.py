"""Schema creation and retained-history migration for ``agent-dispatch`` core_v2."""

from __future__ import annotations

import sqlite3
import time

DESIRED_DEDUP_INDEX_SQL = (
    "CREATE UNIQUE INDEX idx_tasks_dedup ON tasks(repo, dedup_key) "
    "WHERE dedup_key IS NOT NULL AND status IN "
    "('proposed','queued','claimed','started','suspended')"
)

_REQUIRED_TASK_COLUMNS: tuple[tuple[str, str], ...] = (
    ("repo", "TEXT NOT NULL DEFAULT '(legacy)'"),
    ("dedup_key", "TEXT"),
    ("status", "TEXT NOT NULL DEFAULT 'queued'"),
    ("prompt", "TEXT NOT NULL DEFAULT ''"),
    ("payload", "TEXT NOT NULL DEFAULT '{}'"),
    ("result", "TEXT"),
    ("target", "TEXT"),
    ("owner", "TEXT"),
    ("lease_until", "REAL"),
    ("require_verification", "INTEGER NOT NULL DEFAULT 0"),
    ("attempt", "INTEGER NOT NULL DEFAULT 0"),
    ("created_at", "REAL NOT NULL DEFAULT 0"),
    ("updated_at", "REAL NOT NULL DEFAULT 0"),
    ("not_before", "REAL NOT NULL DEFAULT 0"),
    ("pending_dedup_key", "TEXT"),
    ("pending_worktree_id", "TEXT"),
    ("pending_launch_attempted", "INTEGER NOT NULL DEFAULT 0"),
    ("pending_launch_prompt", "TEXT"),
    ("pending_launch_copilot_args", "TEXT"),
    ("pending_launch_worktree_dir", "TEXT"),
    ("failure_count", "INTEGER NOT NULL DEFAULT 0"),
    ("execution_project", "TEXT"),
    ("execution_key", "TEXT"),
    ("title", "TEXT NOT NULL DEFAULT ''"),
    ("labels", "TEXT NOT NULL DEFAULT '[]'"),
    ("source", "TEXT"),
    ("exclusive_key", "TEXT"),
    ("evaluator_ref", "TEXT"),
    ("suspended_at", "REAL"),
    ("round_started_at", "REAL"),
    ("suspend_reason", "TEXT"),
    ("claimed_at", "REAL"),
    ("pending_delivery_key", "TEXT"),
    ("pending_delivery_prompt", "TEXT"),
    ("pending_delivery_inbox_ids", "TEXT"),
    ("parked_at", "REAL"),
    ("recovery_prompt", "TEXT"),
    ("resume_started_at", "REAL"),
    ("pickup_confirmed_at", "REAL"),
    ("core_v2_managed", "INTEGER NOT NULL DEFAULT 0"),
    ("target_machine", "TEXT"),
    ("pending_closeout_delivery_key", "TEXT"),
    ("pending_closeout_delivery_prompt", "TEXT"),
    ("pending_closeout_delivery_inbox_ids", "TEXT"),
    ("hold_reason", "TEXT"),
    ("monitor_kind", "TEXT"),
    ("monitor_not_before", "REAL"),
)


def _add_column_if_missing(
    conn: sqlite3.Connection,
    table: str,
    col_name: str,
    col_decl: str,
    existing_cols: set[str],
) -> None:
    if col_name in existing_cols:
        return
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_decl}")
    except sqlite3.OperationalError as exc:
        if "duplicate column name" not in str(exc).lower():
            raise


def migrate_core_v2_schema(conn: sqlite3.Connection) -> None:
    """Create or upgrade core_v2 tables atomically while preserving retained historical rows.

    Existing ``agent-dispatch`` databases that already hold multiple completed,
    abandoned, dead_letter, or unverified-submitted rows sharing ``(repo, dedup_key)``
    migrate cleanly without dropping or rejecting any row. All discovery, ALTERs,
    backfills, and index updates execute inside a ``BEGIN IMMEDIATE`` transaction so
    concurrent supervisor startups never race on schema initialization.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                repo TEXT NOT NULL DEFAULT '(legacy)',
                dedup_key TEXT,
                status TEXT NOT NULL DEFAULT 'queued',
                prompt TEXT NOT NULL DEFAULT '',
                payload TEXT NOT NULL DEFAULT '{}',
                result TEXT,
                target TEXT,
                owner TEXT,
                lease_until REAL,
                require_verification INTEGER NOT NULL DEFAULT 0,
                attempt INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT 0,
                not_before REAL NOT NULL DEFAULT 0,
                pending_dedup_key TEXT,
                pending_worktree_id TEXT,
                pending_launch_attempted INTEGER NOT NULL DEFAULT 0,
                pending_launch_prompt TEXT,
                pending_launch_copilot_args TEXT,
                pending_launch_worktree_dir TEXT,
                failure_count INTEGER NOT NULL DEFAULT 0,
                execution_project TEXT,
                execution_key TEXT,
                title TEXT NOT NULL DEFAULT '',
                labels TEXT NOT NULL DEFAULT '[]',
                source TEXT,
                exclusive_key TEXT,
                evaluator_ref TEXT,
                suspended_at REAL,
                round_started_at REAL,
                suspend_reason TEXT,
                claimed_at REAL,
                pending_delivery_key TEXT,
                pending_delivery_prompt TEXT,
                pending_delivery_inbox_ids TEXT,
                parked_at REAL,
                recovery_prompt TEXT,
                resume_started_at REAL,
                pickup_confirmed_at REAL,
                core_v2_managed INTEGER NOT NULL DEFAULT 0,
                target_machine TEXT,
                pending_closeout_delivery_key TEXT,
                pending_closeout_delivery_prompt TEXT,
                pending_closeout_delivery_inbox_ids TEXT,
                hold_reason TEXT,
                monitor_kind TEXT,
                monitor_not_before REAL
            )
            """
        )
        existing_cols = {str(row["name"]) for row in conn.execute("PRAGMA table_info(tasks)")}
        for col_name, col_decl in _REQUIRED_TASK_COLUMNS:
            _add_column_if_missing(conn, "tasks", col_name, col_decl, existing_cols)
        # Preserve V2 ownership across pure-V2 schema upgrades (which already have
        # ``lease_until`` without legacy ``lease_expires_at``), while leaving rows
        # in shared/legacy databases at ``core_v2_managed = 0``.
        if (
            "core_v2_managed" not in existing_cols
            and "lease_until" in existing_cols
            and "lease_expires_at" not in existing_cols
        ):
            conn.execute("UPDATE tasks SET core_v2_managed = 1")
        # Backfill legacy lease, attempt, and placement-pin columns accurately.
        if "lease_expires_at" in existing_cols:
            conn.execute(
                "UPDATE tasks SET lease_until = lease_expires_at "
                "WHERE lease_until IS NULL AND lease_expires_at IS NOT NULL"
            )
        if "attempts" in existing_cols:
            conn.execute(
                "UPDATE tasks SET attempt = attempts "
                "WHERE attempt = 0 AND attempts IS NOT NULL AND attempts > 0"
            )
        # Keep machine placement (`target_machine`) strictly separate from Bridge agent
        # selection (`target`); clear any legacy unowned rows where an earlier migration
        # copied `target_machine` into `target`.
        if "target_machine" in existing_cols:
            conn.execute(
                "UPDATE tasks SET target = NULL "
                "WHERE COALESCE(core_v2_managed, 0) = 0 "
                "AND target_machine IS NOT NULL AND target_machine != '' "
                "AND target = target_machine"
            )
        # Backfill durable round/claim timestamps for pre-upgrade active tasks so
        # timeout enforcement applies immediately after schema migration.
        now_ts = time.time()
        conn.execute(
            "UPDATE tasks SET round_started_at = CASE "
            "  WHEN updated_at > 0 THEN updated_at "
            "  WHEN created_at > 0 THEN created_at "
            "  ELSE ? END "
            "WHERE status = 'started' AND round_started_at IS NULL",
            (now_ts,),
        )
        conn.execute(
            "UPDATE tasks SET claimed_at = CASE "
            "  WHEN updated_at > 0 THEN updated_at "
            "  WHEN created_at > 0 THEN created_at "
            "  ELSE ? END "
            "WHERE status = 'claimed' AND claimed_at IS NULL",
            (now_ts,),
        )

        cur_idx = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_tasks_dedup'"
        ).fetchone()
        cur_sql = " ".join(str(cur_idx["sql"] or "").split()) if cur_idx is not None else ""
        if cur_sql != DESIRED_DEDUP_INDEX_SQL:
            conn.execute("DROP INDEX IF EXISTS idx_tasks_dedup")
            conn.execute(DESIRED_DEDUP_INDEX_SQL)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_repo ON tasks(repo)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_created_at ON tasks(created_at DESC)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_status_created_at"
            " ON tasks(status, created_at DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_repo_created_at ON tasks(repo, created_at DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_repo_status_created_at"
            " ON tasks(repo, status, created_at DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_repo_dedup_created"
            " ON tasks(repo, dedup_key, created_at) WHERE dedup_key IS NOT NULL"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_exclusive ON tasks(exclusive_key) "
            "WHERE exclusive_key IS NOT NULL"
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS task_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                ts REAL NOT NULL,
                from_status TEXT,
                to_status TEXT NOT NULL,
                worker TEXT,
                note TEXT
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_task_events_task ON task_events(task_id, id)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS task_inbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'steer',
                sender TEXT,
                body TEXT NOT NULL,
                created_at REAL NOT NULL,
                consumed_at REAL,
                consumed_by TEXT
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_task_inbox_task_kind "
            "ON task_inbox(task_id, kind, consumed_at)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS task_attachments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                bridge_session_id TEXT,
                worktree_id TEXT,
                attached_at REAL NOT NULL,
                detached_at REAL,
                detach_reason TEXT
            )
            """
        )
        att_cols = {str(row["name"]) for row in conn.execute("PRAGMA table_info(task_attachments)")}
        _add_column_if_missing(conn, "task_attachments", "bridge_session_id", "TEXT", att_cols)
        if "session_id" in att_cols:
            conn.execute(
                "UPDATE task_attachments SET bridge_session_id = session_id "
                "WHERE bridge_session_id IS NULL AND session_id IS NOT NULL"
            )
        _add_column_if_missing(conn, "task_attachments", "detach_reason", "TEXT", att_cols)

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS v2_request_idempotency (
                scope TEXT NOT NULL,
                request_id TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                task_id TEXT NOT NULL,
                response_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL,
                PRIMARY KEY (scope, request_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS v2_workspace_cleanups (
                worktree_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                repo TEXT,
                target TEXT,
                created_at REAL NOT NULL
            )
            """
        )
        wc_cols = {
            str(row["name"]) for row in conn.execute("PRAGMA table_info(v2_workspace_cleanups)")
        }
        _add_column_if_missing(conn, "v2_workspace_cleanups", "repo", "TEXT", wc_cols)
        _add_column_if_missing(conn, "v2_workspace_cleanups", "target", "TEXT", wc_cols)

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS v2_session_cleanups (
                dedup_key TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                bridge_session_id TEXT,
                repo TEXT,
                target TEXT,
                created_at REAL NOT NULL,
                blocks_claim INTEGER NOT NULL DEFAULT 1,
                request_json TEXT
            )
            """
        )
        sc_cols = {
            str(row["name"]) for row in conn.execute("PRAGMA table_info(v2_session_cleanups)")
        }
        _add_column_if_missing(conn, "v2_session_cleanups", "bridge_session_id", "TEXT", sc_cols)
        _add_column_if_missing(
            conn, "v2_session_cleanups", "blocks_claim", "INTEGER NOT NULL DEFAULT 1", sc_cols
        )
        _add_column_if_missing(conn, "v2_session_cleanups", "request_json", "TEXT", sc_cols)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS v2_workspace_key_cleanups (
                dedup_key TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                repo TEXT,
                target TEXT,
                created_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS v2_task_refresh_requests (
                task_id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL,
                attachment_id INTEGER NOT NULL,
                bridge_session_id TEXT NOT NULL,
                worktree_id TEXT,
                attempt INTEGER NOT NULL,
                pass_num INTEGER NOT NULL DEFAULT 1,
                phase TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                requested_at REAL NOT NULL,
                grace_seconds REAL NOT NULL DEFAULT 300.0,
                grace_deadline_at REAL,
                nudge_inbox_id INTEGER,
                nudge_delivered_at REAL,
                acked_at REAL,
                parked_at REAL,
                sync_result_json TEXT,
                resume_inbox_id INTEGER,
                hold_detail TEXT,
                sync_claim_owner TEXT,
                sync_claim_token TEXT,
                sync_claim_expires_at REAL,
                updated_at REAL NOT NULL
            )
            """
        )
        rr_cols = {
            str(row["name"]) for row in conn.execute("PRAGMA table_info(v2_task_refresh_requests)")
        }
        _add_column_if_missing(conn, "v2_task_refresh_requests", "sync_claim_owner", "TEXT", rr_cols)
        _add_column_if_missing(conn, "v2_task_refresh_requests", "sync_claim_token", "TEXT", rr_cols)
        _add_column_if_missing(
            conn, "v2_task_refresh_requests", "sync_claim_expires_at", "REAL", rr_cols
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_v2_task_refresh_phase "
            "ON v2_task_refresh_requests(phase, updated_at)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS v2_supervisor_capabilities (
                supervisor_id TEXT PRIMARY KEY,
                supports_cooperative_refresh INTEGER NOT NULL DEFAULT 0,
                last_lease_until REAL,
                updated_at REAL NOT NULL
            )
            """
        )
        sc_cap_cols = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(v2_supervisor_capabilities)")
        }
        _add_column_if_missing(
            conn, "v2_supervisor_capabilities", "last_lease_until", "REAL", sc_cap_cols
        )
        # When upgrading a shared coordinator DB that already ran an earlier core_v2
        # version (which has ``lease_expires_at`` and no ``core_v2_managed`` yet),
        # backfill identifiable V2 rows without taking over legacy-owned work.
        if (
            "core_v2_managed" not in existing_cols
            and "lease_expires_at" in existing_cols
            and "lease_until" in existing_cols
        ):
            has_spawn_res = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'spawn_reservations' LIMIT 1"
                ).fetchone()
                is not None
            )
            sr_cols = (
                {str(r[1]) for r in conn.execute("PRAGMA table_info(spawn_reservations)")}
                if has_spawn_res
                else set()
            )
            pending_rel = (
                " OR COALESCE(sr.native_release_pending, 0) != 0"
                if "native_release_pending" in sr_cols
                else ""
            )
            no_active_legacy = (
                "AND NOT EXISTS (SELECT 1 FROM spawn_reservations sr "
                " WHERE sr.task_id = tasks.id "
                f"   AND (sr.state IN ('reserving', 'spawned', 'cold', 'releasing'){pending_rel}))"
                if has_spawn_res
                else ""
            )
            v2_signals = [
                "(execution_key IS NOT NULL AND execution_key != '')",
                "(pending_dedup_key IS NOT NULL AND pending_dedup_key != '')",
                "EXISTS (SELECT 1 FROM task_inbox ti WHERE ti.task_id = tasks.id)",
                "EXISTS (SELECT 1 FROM v2_session_cleanups sc WHERE sc.task_id = tasks.id)",
            ]
            conn.execute(
                "UPDATE tasks SET core_v2_managed = 1 "  # noqa: S608
                "WHERE COALESCE(core_v2_managed, 0) = 0 "
                f"{no_active_legacy} "
                f"AND ({' OR '.join(v2_signals)})"
            )
        conn.execute("DROP TRIGGER IF EXISTS trg_v2_terminal_session_cleanup")
        conn.execute(
            """
            CREATE TRIGGER trg_v2_terminal_session_cleanup
            AFTER UPDATE OF status ON tasks
            WHEN NEW.core_v2_managed = 1
              AND (
                NEW.status IN ('completed', 'abandoned', 'dead_letter')
                OR (NEW.status = 'submitted' AND COALESCE(NEW.require_verification, 0) = 0)
              )
            BEGIN
              INSERT OR IGNORE INTO v2_session_cleanups
                (dedup_key, task_id, bridge_session_id, repo, target, created_at, blocks_claim)
              SELECT
                'conclude-stop:' || NEW.id || ':' || a.bridge_session_id,
                NEW.id,
                a.bridge_session_id,
                NEW.repo,
                NEW.target,
                NEW.updated_at,
                1
              FROM task_attachments a
              WHERE a.task_id = NEW.id
                AND a.detached_at IS NULL
                AND a.bridge_session_id IS NOT NULL
                AND a.bridge_session_id != '';
              INSERT OR IGNORE INTO v2_workspace_cleanups
                (worktree_id, task_id, repo, target, created_at)
              SELECT
                NEW.pending_worktree_id,
                NEW.id,
                NEW.repo,
                NEW.target,
                NEW.updated_at
              WHERE NEW.pending_worktree_id IS NOT NULL
                AND NEW.pending_worktree_id != '';
              INSERT OR IGNORE INTO v2_session_cleanups
                (dedup_key, task_id, bridge_session_id, repo, target, created_at,
                 blocks_claim, request_json)
              SELECT
                NEW.pending_dedup_key,
                NEW.id,
                NULL,
                NEW.repo,
                NEW.target,
                NEW.updated_at,
                1,
                json_object(
                  'task_id', NEW.id,
                  'repo', NEW.repo,
                  'target', NEW.target,
                  'worktree_id', NEW.pending_worktree_id
                )
              WHERE NEW.pending_dedup_key IS NOT NULL
                AND NEW.pending_dedup_key != ''
                AND COALESCE(NEW.pending_launch_attempted, 0) != 0
                AND NOT EXISTS (
                  SELECT 1 FROM task_attachments a
                  WHERE a.task_id = NEW.id AND a.detached_at IS NULL
                );
              INSERT OR IGNORE INTO v2_workspace_key_cleanups
                (dedup_key, task_id, repo, target, created_at)
              SELECT
                NEW.pending_dedup_key,
                NEW.id,
                NEW.repo,
                NEW.target,
                NEW.updated_at
              WHERE NEW.pending_dedup_key IS NOT NULL
                AND NEW.pending_dedup_key != ''
                AND (NEW.pending_worktree_id IS NULL OR NEW.pending_worktree_id = '')
                AND NOT EXISTS (
                  SELECT 1 FROM task_attachments a
                  WHERE a.task_id = NEW.id AND a.detached_at IS NULL
                );
              UPDATE tasks
              SET pending_dedup_key = NULL,
                  pending_worktree_id = NULL,
                  pending_launch_attempted = 0,
                  pending_launch_prompt = NULL,
                  pending_launch_copilot_args = NULL,
                  pending_launch_worktree_dir = NULL
              WHERE id = NEW.id
                AND (
                  pending_dedup_key IS NOT NULL
                  OR pending_worktree_id IS NOT NULL
                  OR COALESCE(pending_launch_attempted, 0) != 0
                  OR pending_launch_prompt IS NOT NULL
                  OR pending_launch_copilot_args IS NOT NULL
                  OR pending_launch_worktree_dir IS NOT NULL
                );
            END
            """
        )
        if "owner_session_id" in existing_cols:
            conn.execute("DROP TRIGGER IF EXISTS trg_v2_coordinator_yield_cleanup")
            conn.execute(
                """
                CREATE TRIGGER trg_v2_coordinator_yield_cleanup
                AFTER UPDATE OF owner_session_id ON tasks
                WHEN OLD.core_v2_managed = 1
                  AND OLD.status IN ('claimed', 'started', 'suspended')
                  AND NEW.status = 'queued'
                  AND NEW.owner IS NULL
                  AND NEW.owner_session_id IS NULL
                BEGIN
                  INSERT OR IGNORE INTO v2_session_cleanups
                    (dedup_key, task_id, bridge_session_id, repo, target, created_at, blocks_claim)
                  SELECT
                    'yield-stop:' || NEW.id || ':' || a.bridge_session_id,
                    NEW.id,
                    a.bridge_session_id,
                    NEW.repo,
                    NEW.target,
                    NEW.updated_at,
                    1
                  FROM task_attachments a
                  WHERE a.task_id = NEW.id
                    AND a.detached_at IS NULL
                    AND a.bridge_session_id IS NOT NULL
                    AND a.bridge_session_id != '';
                  INSERT OR IGNORE INTO v2_workspace_cleanups
                    (worktree_id, task_id, repo, target, created_at)
                  SELECT
                    a.worktree_id,
                    NEW.id,
                    NEW.repo,
                    NEW.target,
                    NEW.updated_at
                  FROM task_attachments a
                  WHERE a.task_id = NEW.id
                    AND a.detached_at IS NULL
                    AND a.worktree_id IS NOT NULL
                    AND a.worktree_id != '';
                  INSERT OR IGNORE INTO v2_workspace_cleanups
                    (worktree_id, task_id, repo, target, created_at)
                  SELECT
                    NEW.pending_worktree_id,
                    NEW.id,
                    NEW.repo,
                    NEW.target,
                    NEW.updated_at
                  WHERE NEW.pending_worktree_id IS NOT NULL
                    AND NEW.pending_worktree_id != ''
                    AND NOT EXISTS (
                      SELECT 1 FROM task_attachments a
                      WHERE a.task_id = NEW.id AND a.detached_at IS NULL
                    );
                  INSERT OR IGNORE INTO v2_session_cleanups
                    (dedup_key, task_id, bridge_session_id, repo, target, created_at,
                     blocks_claim, request_json)
                  SELECT
                    NEW.pending_dedup_key,
                    NEW.id,
                    NULL,
                    NEW.repo,
                    NEW.target,
                    NEW.updated_at,
                    CASE WHEN COALESCE(NEW.pending_launch_attempted, 0) != 0 THEN 1 ELSE 0 END,
                    json_object(
                      'task_id', NEW.id,
                      'repo', NEW.repo,
                      'target', NEW.target,
                      'worktree_id', NEW.pending_worktree_id
                    )
                  WHERE NEW.pending_dedup_key IS NOT NULL
                    AND NEW.pending_dedup_key != ''
                    AND NOT EXISTS (
                      SELECT 1 FROM task_attachments a
                      WHERE a.task_id = NEW.id AND a.detached_at IS NULL
                    );
                  INSERT OR IGNORE INTO v2_workspace_key_cleanups
                    (dedup_key, task_id, repo, target, created_at)
                  SELECT
                    NEW.pending_dedup_key,
                    NEW.id,
                    NEW.repo,
                    NEW.target,
                    NEW.updated_at
                  WHERE NEW.pending_dedup_key IS NOT NULL
                    AND NEW.pending_dedup_key != ''
                    AND (NEW.pending_worktree_id IS NULL OR NEW.pending_worktree_id = '')
                    AND NOT EXISTS (
                      SELECT 1 FROM task_attachments a
                      WHERE a.task_id = NEW.id AND a.detached_at IS NULL
                    );
                  UPDATE task_attachments
                  SET detached_at = NEW.updated_at,
                      detach_reason = 'yielded'
                  WHERE task_id = NEW.id
                    AND detached_at IS NULL;
                  UPDATE tasks
                  SET lease_until = NULL,
                      claimed_at = NULL,
                      round_started_at = NULL,
                      resume_started_at = NULL,
                      parked_at = NULL,
                      pickup_confirmed_at = NULL,
                      pending_dedup_key = NULL,
                      pending_worktree_id = NULL,
                      pending_launch_attempted = 0,
                      pending_launch_prompt = NULL,
                      pending_launch_copilot_args = NULL,
                      pending_launch_worktree_dir = NULL,
                      pending_delivery_key = NULL,
                      pending_delivery_prompt = NULL,
                      pending_delivery_inbox_ids = NULL,
                      pending_closeout_delivery_key = NULL,
                      pending_closeout_delivery_prompt = NULL,
                      pending_closeout_delivery_inbox_ids = NULL,
                      execution_key = NULL
                  WHERE id = NEW.id;
                END
                """
            )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
