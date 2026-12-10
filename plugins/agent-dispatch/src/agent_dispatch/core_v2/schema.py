"""Schema creation and retained-history migration for ``agent-dispatch`` core_v2."""

from __future__ import annotations

import sqlite3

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
)


def migrate_core_v2_schema(conn: sqlite3.Connection) -> None:
    """Create or upgrade core_v2 tables while preserving retained historical rows.

    Existing ``agent-dispatch`` databases that already hold multiple completed,
    abandoned, dead_letter, or unverified-submitted rows sharing ``(repo, dedup_key)``
    migrate cleanly without dropping or rejecting any row.
    """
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
            pending_worktree_id TEXT
        )
        """
    )
    existing_cols = {str(row["name"]) for row in conn.execute("PRAGMA table_info(tasks)")}
    for col_name, col_decl in _REQUIRED_TASK_COLUMNS:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {col_name} {col_decl}")
    # Backfill legacy lease and attempt columns so migrated held tasks expire accurately.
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

    cur_idx = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_tasks_dedup'"
    ).fetchone()
    cur_sql = " ".join(str(cur_idx["sql"] or "").split()) if cur_idx is not None else ""
    if cur_sql != DESIRED_DEDUP_INDEX_SQL:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DROP INDEX IF EXISTS idx_tasks_dedup")
            conn.execute(DESIRED_DEDUP_INDEX_SQL)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_repo ON tasks(repo)")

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
    if "bridge_session_id" not in att_cols:
        conn.execute("ALTER TABLE task_attachments ADD COLUMN bridge_session_id TEXT")
        if "session_id" in att_cols:
            conn.execute(
                "UPDATE task_attachments SET bridge_session_id = session_id "
                "WHERE bridge_session_id IS NULL"
            )
    if "detach_reason" not in att_cols:
        conn.execute("ALTER TABLE task_attachments ADD COLUMN detach_reason TEXT")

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
    if "repo" not in wc_cols:
        conn.execute("ALTER TABLE v2_workspace_cleanups ADD COLUMN repo TEXT")
    if "target" not in wc_cols:
        conn.execute("ALTER TABLE v2_workspace_cleanups ADD COLUMN target TEXT")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS v2_session_cleanups (
            dedup_key TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            bridge_session_id TEXT,
            repo TEXT,
            target TEXT,
            created_at REAL NOT NULL
        )
        """
    )
    sc_cols = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info(v2_session_cleanups)")
    }
    if "bridge_session_id" not in sc_cols:
        conn.execute("ALTER TABLE v2_session_cleanups ADD COLUMN bridge_session_id TEXT")
