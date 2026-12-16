"""Schema, validation, and PowerShell-safe JSON helpers for the host maintainer SQLite ledger."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
import os
import re
import socket
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
DEFAULT_DB_DIR = Path.home() / ".copilot-extensions" / "maintainer"
DEFAULT_CHECKPOINT_MAX_BYTES = 2048
DEFAULT_SUMMARY_MAX_BYTES = 15360
DEFAULT_LEDGER_MAX_BYTES = 32768
ROLLING_WINDOW_RUNS = 20
FLAKY_FAILURE_RATE_THRESHOLD = 0.15
MIN_INTERVAL_FLOOR_S = 60

VALID_LAYERS = ("base", "harness", "knowledge")
VALID_OS_GATES = ("all", "windows", "linux", "wsl", "macos")
VALID_CHECK_MODES = ("read-only", "grant-gated")
VALID_TIERS = (1, 2, 3)
VALID_CHECK_STATUSES = ("pass", "fail", "unknown", "skipped", "not_applicable")
VALID_ACTION_STATUSES = ("open", "dispatched", "mitigated", "resolved", "transferred")
OPEN_ACTION_STATUSES = ("open", "dispatched", "mitigated")
VALID_COMMISSION_STATUSES = ("unassigned", "requested", "assigned", "in_progress", "fixed", "waived")
VALID_SEVERITIES = ("low", "medium", "high", "critical")
VALID_GRANT_KINDS = ("grant", "hold", "exclusion", "directive")
VALID_GRANT_STATUSES = ("active", "superseded", "lifted", "expired")

_HOST_SANITIZE_RE = re.compile(r"[^a-z0-9._-]+")
_CHECK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")


class LedgerError(Exception):
    """Domain or validation error raised by host maintainer ledger operations."""

    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def parse_iso_utc(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise LedgerError(f"Invalid ISO-8601 timestamp {raw!r}: {exc}", exit_code=2) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def sanitize_host(host: str | None) -> str:
    candidate = (host or socket.gethostname() or "default").strip().lower()
    cleaned = _HOST_SANITIZE_RE.sub("-", candidate).strip("-.")
    return cleaned or "default"


def resolve_db_path(explicit: str | None, host: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env_path = os.environ.get("HOST_MAINTAINER_LEDGER_DB")
    if env_path:
        return Path(env_path).expanduser()
    return DEFAULT_DB_DIR / f"{sanitize_host(host)}.sqlite3"


def validate_choice(name: str, value: Any, allowed: tuple[Any, ...]) -> Any:
    if value not in allowed:
        rendered = ", ".join(str(x) for x in allowed)
        raise LedgerError(f"Invalid {name} {value!r}; expected one of: {rendered}", exit_code=2)
    return value


def validate_check_id(check_id: str) -> str:
    cleaned = check_id.strip()
    if not _CHECK_ID_RE.match(cleaned):
        raise LedgerError(
            f"Invalid check_id {check_id!r}; expected lowercase alphanumeric with '_', '.', or '-'",
            exit_code=2,
        )
    return cleaned


def parse_json_arg(
    name: str, raw: str, expected_type: type[Any] | tuple[type[Any], ...]
) -> Any:
    """Parse a JSON CLI argument, accepting inline JSON, ``@<path>``, or ``-`` (stdin).

    Accepting ``@<path>`` and ``-`` avoids shell quote-stripping issues on Windows.
    """
    text = raw
    if raw == "-":
        text = sys.stdin.read()
    elif raw.startswith("@") and len(raw) > 1:
        file_path = Path(raw[1:]).expanduser()
        try:
            text = file_path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise LedgerError(
                f"Failed to read JSON file for {name} ({file_path}): {exc}",
                exit_code=2,
            ) from exc
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LedgerError(f"Invalid JSON for {name}: {exc}", exit_code=2) from exc
    if not isinstance(parsed, expected_type):
        expected_label = (
            " or ".join(t.__name__ for t in expected_type)
            if isinstance(expected_type, tuple)
            else expected_type.__name__
        )
        raise LedgerError(
            f"Expected JSON {expected_label} for {name}, got {type(parsed).__name__}",
            exit_code=2,
        )
    return parsed


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS schema_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS charter (
            host TEXT PRIMARY KEY,
            owner_worktree_id TEXT NOT NULL,
            layers_json TEXT NOT NULL DEFAULT '[]',
            base_cadence TEXT NOT NULL DEFAULT '1h',
            wake_handle TEXT NOT NULL DEFAULT '',
            charter_ref TEXT NOT NULL DEFAULT '',
            revision INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL
        );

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
        );

        CREATE INDEX IF NOT EXISTS idx_grants_holds_status_target
            ON grants_holds (status, target_or_class);

        CREATE TABLE IF NOT EXISTS checks (
            check_id TEXT PRIMARY KEY,
            layer TEXT NOT NULL,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            plugin_gate TEXT,
            os_gate TEXT NOT NULL DEFAULT 'all',
            mode TEXT NOT NULL DEFAULT 'read-only',
            tier INTEGER NOT NULL DEFAULT 2,
            base_interval_s INTEGER NOT NULL,
            current_interval_s INTEGER NOT NULL,
            min_interval_s INTEGER NOT NULL,
            max_interval_s INTEGER NOT NULL,
            consecutive_passes INTEGER NOT NULL DEFAULT 0,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            recovery_hold_remaining INTEGER NOT NULL DEFAULT 0,
            rolling_failure_rate REAL NOT NULL DEFAULT 0.0,
            enabled INTEGER NOT NULL DEFAULT 1,
            not_applicable_reason TEXT NOT NULL DEFAULT '',
            last_status TEXT,
            last_run_at TEXT,
            last_failed_at TEXT,
            next_due_at TEXT,
            last_evidence TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_checks_tier_due
            ON checks (enabled, tier, next_due_at);

        CREATE TABLE IF NOT EXISTS sweeps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            at TEXT NOT NULL,
            host TEXT NOT NULL,
            checks_due INTEGER NOT NULL DEFAULT 0,
            checks_run INTEGER NOT NULL DEFAULT 0,
            checks_passed INTEGER NOT NULL DEFAULT 0,
            checks_failed INTEGER NOT NULL DEFAULT 0,
            checks_unknown INTEGER NOT NULL DEFAULT 0,
            open_action_items INTEGER NOT NULL DEFAULT 0,
            healthy_streak INTEGER NOT NULL DEFAULT 0,
            coverage_gaps_count INTEGER NOT NULL DEFAULT 0,
            summary TEXT NOT NULL DEFAULT ''
        );

        CREATE INDEX IF NOT EXISTS idx_sweeps_at
            ON sweeps (at DESC, id DESC);

        CREATE TABLE IF NOT EXISTS action_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            check_id TEXT NOT NULL REFERENCES checks(check_id) ON DELETE CASCADE,
            symptom_key TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            severity TEXT NOT NULL DEFAULT 'medium',
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            resolved_at TEXT,
            issue_url TEXT NOT NULL DEFAULT '',
            dispatch_task_id TEXT NOT NULL DEFAULT '',
            notified_at TEXT,
            owner TEXT NOT NULL DEFAULT '',
            assigned_agent TEXT NOT NULL DEFAULT '',
            commission_status TEXT NOT NULL DEFAULT 'unassigned',
            evidence_ref TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            transferred_to TEXT NOT NULL DEFAULT ''
        );

        CREATE UNIQUE INDEX IF NOT EXISTS idx_action_items_open_dedup
            ON action_items (check_id, symptom_key)
            WHERE status IN ('open', 'dispatched', 'mitigated');

        CREATE INDEX IF NOT EXISTS idx_action_items_status
            ON action_items (status, check_id);

        CREATE TABLE IF NOT EXISTS check_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sweep_id INTEGER REFERENCES sweeps(id) ON DELETE SET NULL,
            check_id TEXT NOT NULL REFERENCES checks(check_id) ON DELETE CASCADE,
            run_at TEXT NOT NULL,
            status TEXT NOT NULL,
            duration_ms INTEGER NOT NULL DEFAULT 0,
            summary TEXT NOT NULL DEFAULT '',
            evidence_ref TEXT NOT NULL DEFAULT '',
            action_item_id INTEGER REFERENCES action_items(id) ON DELETE SET NULL
        );

        CREATE INDEX IF NOT EXISTS idx_check_runs_check_run_at
            ON check_runs (check_id, run_at DESC, id DESC);
        """
    )
    row = conn.execute(
        "SELECT value FROM schema_meta WHERE key = 'schema_version'"
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO schema_meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
    else:
        existing = int(row["value"])
        if existing > SCHEMA_VERSION:
            raise LedgerError(
                f"Ledger schema version {existing} is newer than supported version {SCHEMA_VERSION}",
                exit_code=1,
            )
    conn.commit()


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run statements inside a single ``BEGIN IMMEDIATE`` write transaction."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        if conn.in_transaction:
            conn.execute("COMMIT")


@contextmanager
def read_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run read queries inside one consistent WAL snapshot transaction."""
    conn.execute("BEGIN")
    try:
        yield conn
    finally:
        if conn.in_transaction:
            conn.execute("COMMIT")


def open_ledger(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    _ensure_schema(conn)
    return conn


def row_to_charter(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "host": row["host"],
        "owner_worktree_id": row["owner_worktree_id"],
        "layers": json.loads(row["layers_json"]),
        "base_cadence": row["base_cadence"],
        "wake_handle": row["wake_handle"],
        "charter_ref": row["charter_ref"],
        "revision": row["revision"],
        "updated_at": row["updated_at"],
    }


def row_to_grant(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "target_or_class": row["target_or_class"],
        "kind": row["kind"],
        "verbatim_text": row["verbatim_text"],
        "origin_ref": row["origin_ref"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "status": row["status"],
        "superseded_by": row["superseded_by"],
    }


def row_to_check(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "check_id": row["check_id"],
        "layer": row["layer"],
        "name": row["name"],
        "description": row["description"],
        "plugin_gate": row["plugin_gate"],
        "os_gate": row["os_gate"],
        "mode": row["mode"],
        "tier": row["tier"],
        "base_interval_s": row["base_interval_s"],
        "current_interval_s": row["current_interval_s"],
        "min_interval_s": row["min_interval_s"],
        "max_interval_s": row["max_interval_s"],
        "consecutive_passes": row["consecutive_passes"],
        "consecutive_failures": row["consecutive_failures"],
        "recovery_hold_remaining": row["recovery_hold_remaining"],
        "rolling_failure_rate": row["rolling_failure_rate"],
        "enabled": bool(row["enabled"]),
        "not_applicable_reason": row["not_applicable_reason"],
        "last_status": row["last_status"],
        "last_run_at": row["last_run_at"],
        "last_failed_at": row["last_failed_at"],
        "next_due_at": row["next_due_at"],
        "last_evidence": row["last_evidence"],
        "updated_at": row["updated_at"],
    }


def row_to_check_run(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "sweep_id": row["sweep_id"],
        "check_id": row["check_id"],
        "run_at": row["run_at"],
        "status": row["status"],
        "duration_ms": row["duration_ms"],
        "summary": row["summary"],
        "evidence_ref": row["evidence_ref"],
        "action_item_id": row["action_item_id"],
    }


def row_to_action_item(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "check_id": row["check_id"],
        "symptom_key": row["symptom_key"],
        "status": row["status"],
        "severity": row["severity"],
        "first_seen_at": row["first_seen_at"],
        "last_seen_at": row["last_seen_at"],
        "resolved_at": row["resolved_at"],
        "issue_url": row["issue_url"],
        "dispatch_task_id": row["dispatch_task_id"],
        "notified_at": row["notified_at"],
        "owner": row["owner"],
        "assigned_agent": row["assigned_agent"],
        "commission_status": row["commission_status"],
        "evidence_ref": row["evidence_ref"],
        "notes": row["notes"],
        "transferred_to": row["transferred_to"],
    }


def row_to_sweep(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "at": row["at"],
        "host": row["host"],
        "checks_due": row["checks_due"],
        "checks_run": row["checks_run"],
        "checks_passed": row["checks_passed"],
        "checks_failed": row["checks_failed"],
        "checks_unknown": row["checks_unknown"],
        "open_action_items": row["open_action_items"],
        "healthy_streak": row["healthy_streak"],
        "coverage_gaps_count": row["coverage_gaps_count"],
        "summary": row["summary"],
    }
