"""Schema, validation, and PowerShell-safe JSON helpers for the Fleet Steward SQLite ledger."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

SCHEMA_VERSION = 2
DEFAULT_DB_PATH = Path.home() / ".fleet-steward" / "ledger.sqlite3"
DEFAULT_CHECKPOINT_MAX_BYTES = 2000
DEFAULT_TRACKER_MAX_BYTES = 15360
DEFAULT_GUIDANCE_MAX_AGE_S = 14400  # 4 hours
DEFAULT_SYNC_MAX_AGE_S = 3600  # 1 hour

VALID_CHARTER_KINDS = ("completion", "standing", "exploratory", "unknown")
VALID_ROOT_SOURCES = (
    "operator-defined verbatim",
    "agent-stated",
    "monitor draft",
    "missing",
)
VALID_DISPOSITIONS = (
    "running",
    "required_wait",
    "productive_wait",
    "waste",
    "dormant",
    "finalized",
    "unobserved",
    "unknown",
)
VALID_TRIAGE_STATUSES = (
    "unreviewed",
    "aligned",
    "parked-resteer",
    "parked-superseded",
    "parked-closeout",
)
DISPOSITION_PRIORITY: dict[str, int] = {
    "waste": 0,
    "required_wait": 1,
    "running": 2,
    "productive_wait": 3,
    "unknown": 4,
    "unobserved": 5,
    "dormant": 6,
    "finalized": 7,
}
VALID_GRANT_KINDS = ("grant", "hold", "exclusion", "directive")
VALID_GRANT_STATUSES = ("active", "superseded", "lifted", "expired")
VALID_THREAD_KINDS = (
    "main",
    "self-improvement",
    "charter",
    "steer-followup",
    "side-quest",
    "one-shot",
)
VALID_THREAD_STATUSES = ("open", "waiting", "blocked", "closed")
VALID_DELIVERY_STAGES = (
    "pending",
    "admitted",
    "sdk_accepted",
    "consumed",
    "adopted",
    "failed",
    "unknown",
)
VALID_STEER_STATUSES = ("open", "adopted", "superseded", "escalated", "closed")
VALID_CHARTER_MODES = (
    "read-only",
    "recurring-observation",
    "recurring-steering",
)
VALID_CHARTER_POSTURES = ("conservative", "relentless")
VALID_HOST_COVERAGE_STATUSES = ("read", "gap", "paused")
VALID_DEP_KINDS = ("worktree", "pr", "time", "promotion", "operator", "external")
VALID_DEP_STATUSES = ("open", "satisfied", "waived")

_SHORT_ID_RE = re.compile(r"([0-9a-fA-F]{4})$")


class LedgerError(Exception):
    """Domain or validation error raised by ledger operations."""

    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def derive_short_id(worktree_id: str) -> str:
    """Extract the trailing 4-hex segment if present, else last hyphen segment."""
    match = _SHORT_ID_RE.search(worktree_id.strip())
    if match:
        return match.group(1).lower()
    parts = [p for p in worktree_id.strip().split("-") if p]
    return parts[-1].lower() if parts else worktree_id.strip().lower()


def resolve_db_path(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env_path = os.environ.get("FLEET_STEWARD_LEDGER_DB")
    if env_path:
        return Path(env_path).expanduser()
    return DEFAULT_DB_PATH


def validate_choice(name: str, value: str, allowed: tuple[str, ...]) -> str:
    if value not in allowed:
        raise LedgerError(
            f"Invalid {name} {value!r}; expected one of: {', '.join(allowed)}",
            exit_code=2,
        )
    return value


def parse_json_arg(name: str, raw: str, expected_type: type[Any]) -> Any:
    """Parse a JSON CLI argument, also accepting ``-`` (stdin) or ``@<path>``.

    Supporting ``@file`` and ``-`` avoids shell quote-stripping issues (such as
    Windows ``cmd.exe`` wrapper shims stripping double quotes from inline JSON).
    """
    text = raw
    if raw == "-":
        text = sys.stdin.read()
    elif raw.startswith("@") and len(raw) > 1:
        file_path = Path(raw[1:]).expanduser()
        try:
            text = file_path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise LedgerError(
                f"Failed to read JSON file for {name} ({file_path}): {exc}",
                exit_code=2,
            ) from exc
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LedgerError(f"Invalid JSON for {name}: {exc}", exit_code=2) from exc
    if not isinstance(parsed, expected_type):
        raise LedgerError(
            f"Expected JSON {expected_type.__name__} for {name}, got {type(parsed).__name__}",
            exit_code=2,
        )
    return parsed


def _ensure_schema(conn: sqlite3.Connection) -> None:
    import time

    conn.execute("PRAGMA busy_timeout = 5000")
    for attempt in range(20):
        try:
            mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            if mode != "wal":
                conn.execute("PRAGMA journal_mode = WAL")
            break
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == 19:
                raise
            time.sleep(0.05)
    conn.execute("PRAGMA foreign_keys = ON")

    expected_tables = {
        "schema_meta",
        "charter",
        "worktrees",
        "grants_holds",
        "threads",
        "steers",
        "sweeps",
        "worktree_dependencies",
    }
    expected_indexes = {
        "idx_worktrees_short_id_lower",
        "idx_worktrees_updated_at",
        "idx_worktrees_last_delta_at",
        "idx_threads_updated_at",
        "idx_grants_holds_updated_at",
        "idx_steers_sent_at",
        "idx_steers_adopted_at",
        "idx_worktree_deps_wt_status",
        "idx_worktree_deps_kind_ref_status",
    }
    existing_tables = {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    if expected_tables <= existing_tables:
        wt_cols = {
            str(r["name"])
            for r in conn.execute("PRAGMA table_info(worktrees)").fetchall()
        }
        has_version = (
            conn.execute("SELECT 1 FROM schema_meta WHERE key = 'version'").fetchone() is not None
        )
        existing_indexes = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
        }
        if "triage_status" in wt_cols and has_version and expected_indexes <= existing_indexes:
            return

    ddl_statements = (
        """
        CREATE TABLE IF NOT EXISTS schema_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS charter (
            owner_worktree_id TEXT PRIMARY KEY,
            mode TEXT NOT NULL,
            posture TEXT NOT NULL DEFAULT 'conservative',
            wake_handle TEXT NOT NULL DEFAULT '',
            cadence_confidence TEXT NOT NULL DEFAULT '15m',
            cadence_active TEXT NOT NULL DEFAULT '30m',
            cadence_parked TEXT NOT NULL DEFAULT '2h',
            charter_json TEXT NOT NULL DEFAULT '{}',
            revision INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS worktrees (
            worktree_id TEXT PRIMARY KEY,
            short_id TEXT NOT NULL,
            host TEXT NOT NULL,
            project TEXT NOT NULL DEFAULT '',
            charter_kind TEXT NOT NULL DEFAULT 'unknown',
            root_goal TEXT NOT NULL DEFAULT '',
            root_source TEXT NOT NULL DEFAULT 'missing',
            effort_ref TEXT NOT NULL DEFAULT '',
            delivery_bar TEXT NOT NULL DEFAULT '',
            disposition TEXT NOT NULL DEFAULT 'unknown',
            triage_status TEXT NOT NULL DEFAULT 'unreviewed',
            wait_class TEXT NOT NULL DEFAULT '',
            blocker TEXT NOT NULL DEFAULT '',
            active_prs_json TEXT NOT NULL DEFAULT '[]',
            last_delta_at TEXT,
            last_rampup_cursor TEXT,
            brief TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_worktrees_short_id
            ON worktrees (short_id)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_worktrees_short_id_lower
            ON worktrees (lower(short_id))
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_worktrees_host_disp
            ON worktrees (host, disposition)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_worktrees_updated_at
            ON worktrees (updated_at)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_worktrees_last_delta_at
            ON worktrees (last_delta_at)
        """,
        """
        CREATE TABLE IF NOT EXISTS grants_holds (
            id TEXT PRIMARY KEY,
            target_or_class TEXT NOT NULL,
            kind TEXT NOT NULL,
            verbatim_text TEXT NOT NULL,
            origin_ref TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            superseded_by TEXT
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_grants_holds_status_target
            ON grants_holds (status, target_or_class)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_grants_holds_updated_at
            ON grants_holds (updated_at)
        """,
        """
        CREATE TABLE IF NOT EXISTS threads (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            origin TEXT NOT NULL,
            owner TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            next_check TEXT NOT NULL DEFAULT '',
            exit_criterion TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_threads_status
            ON threads (status)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_threads_updated_at
            ON threads (updated_at)
        """,
        """
        CREATE TABLE IF NOT EXISTS steers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            worktree_id TEXT NOT NULL,
            issue_key TEXT NOT NULL,
            msg_id TEXT NOT NULL DEFAULT '',
            sent_at TEXT NOT NULL,
            delivery_stage TEXT NOT NULL DEFAULT 'pending',
            adopted_at TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            summary TEXT NOT NULL DEFAULT '',
            revisit_at TEXT
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_steers_worktree_status
            ON steers (worktree_id, status)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_steers_dedup
            ON steers (worktree_id, issue_key, status)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_steers_sent_at
            ON steers (sent_at)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_steers_adopted_at
            ON steers (adopted_at)
        """,
        """
        CREATE TABLE IF NOT EXISTS sweeps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            at TEXT NOT NULL,
            host_coverage_json TEXT NOT NULL DEFAULT '{}',
            deltas_json TEXT NOT NULL DEFAULT '[]',
            healthy_streak INTEGER NOT NULL DEFAULT 0,
            coverage_gaps_count INTEGER NOT NULL DEFAULT 0,
            waste_count INTEGER NOT NULL DEFAULT 0,
            cadence TEXT NOT NULL DEFAULT '15m'
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS worktree_dependencies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            worktree_id TEXT NOT NULL,
            dep_kind TEXT NOT NULL,
            dep_ref TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL,
            resolved_at TEXT,
            resolution_note TEXT NOT NULL DEFAULT '',
            UNIQUE(worktree_id, dep_kind, dep_ref)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_worktree_deps_wt_status
            ON worktree_dependencies (worktree_id, status)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_worktree_deps_kind_ref_status
            ON worktree_dependencies (dep_kind, dep_ref, status)
        """,
    )

    conn.execute("BEGIN IMMEDIATE")
    try:
        for stmt in ddl_statements:
            conn.execute(stmt)
        wt_cols = {
            str(r["name"])
            for r in conn.execute("PRAGMA table_info(worktrees)").fetchall()
        }
        if "triage_status" not in wt_cols:
            conn.execute(
                "ALTER TABLE worktrees ADD COLUMN triage_status TEXT NOT NULL DEFAULT 'unreviewed'"
            )
        row = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'version'"
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO schema_meta (key, value) VALUES ('version', ?)",
                (str(SCHEMA_VERSION),),
            )
        elif str(row["value"]) != str(SCHEMA_VERSION):
            conn.execute(
                "UPDATE schema_meta SET value = ? WHERE key = 'version'",
                (str(SCHEMA_VERSION),),
            )
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def open_ledger(
    db_path: Path,
    create_parent: bool = True,
    *,
    must_exist: bool = False,
) -> sqlite3.Connection:
    if must_exist:
        uri = f"{db_path.resolve().as_uri()}?mode=rw"
        try:
            conn = sqlite3.connect(uri, timeout=5.0, uri=True)
        except sqlite3.Error as exc:
            raise LedgerError(
                f"Unable to open ledger database {db_path}: {exc}",
                exit_code=1,
            ) from exc
    else:
        if create_parent:
            db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        _ensure_schema(conn)
    except Exception:
        conn.close()
        raise
    return conn


def get_active_charter_row(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """Return the deterministically ordered active charter row, or None."""
    meta = conn.execute(
        "SELECT value FROM schema_meta WHERE key = 'active_charter_owner'"
    ).fetchone()
    if meta is not None and meta["value"]:
        row = conn.execute(
            "SELECT * FROM charter WHERE owner_worktree_id = ?", (meta["value"],)
        ).fetchone()
        if row is not None:
            return cast(sqlite3.Row, row)
    fallback = conn.execute(
        "SELECT * FROM charter ORDER BY updated_at DESC, revision DESC, owner_worktree_id DESC LIMIT 1"
    ).fetchone()
    return cast(sqlite3.Row, fallback) if fallback is not None else None


def row_to_worktree(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    try:
        data["active_prs"] = json.loads(data.pop("active_prs_json") or "[]")
    except json.JSONDecodeError:
        data["active_prs"] = []
    return data


def resolve_worktree_row(conn: sqlite3.Connection, ref: str) -> sqlite3.Row:
    ref_clean = ref.strip()
    exact = conn.execute(
        "SELECT * FROM worktrees WHERE worktree_id = ?", (ref_clean,)
    ).fetchone()
    if exact is not None:
        return cast(sqlite3.Row, exact)
    matches = conn.execute(
        "SELECT * FROM worktrees WHERE lower(short_id) = lower(?)", (ref_clean,)
    ).fetchall()
    if len(matches) == 1:
        return cast(sqlite3.Row, matches[0])
    if len(matches) > 1:
        ids = ", ".join(str(m["worktree_id"]) for m in matches)
        raise LedgerError(
            f"Ambiguous worktree reference {ref_clean!r}; matches: {ids}",
            exit_code=2,
        )
    raise LedgerError(f"Worktree not found: {ref_clean!r}", exit_code=1)


def canonicalize_worktree_ref(conn: sqlite3.Connection, ref: str) -> str:
    """Resolve *ref* to its canonical ``worktree_id`` when present in ``worktrees``."""
    ref_clean = ref.strip()
    exact = conn.execute(
        "SELECT worktree_id FROM worktrees WHERE worktree_id = ?", (ref_clean,)
    ).fetchone()
    if exact is not None:
        return str(exact["worktree_id"])
    matches = conn.execute(
        "SELECT worktree_id FROM worktrees WHERE lower(short_id) = lower(?)",
        (ref_clean,),
    ).fetchall()
    if len(matches) == 1:
        return str(matches[0]["worktree_id"])
    if len(matches) > 1:
        ids = ", ".join(str(m["worktree_id"]) for m in matches)
        raise LedgerError(
            f"Ambiguous worktree reference {ref_clean!r}; matches: {ids}",
            exit_code=2,
        )
    return ref_clean
