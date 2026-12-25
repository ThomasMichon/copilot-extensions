"""Worktree-level "slow chat" steering cards in the SQLite TaskQueue.

Elevates agent-dispatch's task-scoped steering model to worktree scope so any
worktree agent (standing charter or interactive, with or without a held task)
can post at most one active steering request to its worktree, declare whether
it is ``suspended_idle`` or ``background_working``, preserve guarded operator
drafts, accept CAS-fenced answers, and consume receipts cleanly.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .identity import canonicalize_remote
from .queue_records import TaskError
from .steering import SteeringError, build_card, validate_steer_fields
from .steering_fields import field_list_problem

WORKTREE_STEER_POSTURES = frozenset({"suspended_idle", "background_working"})
WORKTREE_STEER_STATUSES = frozenset(
    {"awaiting_steer", "answered", "consumed", "withdrawn", "superseded"}
)
_MAX_WORKTREE_ID = 256
_MAX_MACHINE = 128
_MAX_SENDER = 256
_MAX_FIELDS_BYTES = 65536
_BUSY_TIMEOUT_MS = 5000


def ensure_worktree_steer_schema(conn: sqlite3.Connection) -> None:
    """Create the ``worktree_steers`` table and indexes idempotently."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS worktree_steers ("
        "  id TEXT PRIMARY KEY,"
        "  worktree_id TEXT NOT NULL,"
        "  machine TEXT NOT NULL DEFAULT '',"
        "  repo TEXT NOT NULL,"
        "  task_id TEXT,"
        "  sender TEXT NOT NULL DEFAULT '',"
        "  posture TEXT NOT NULL,"
        "  status TEXT NOT NULL,"
        "  card_json TEXT NOT NULL,"
        "  steering_revision TEXT NOT NULL,"
        "  post_request_id TEXT,"
        "  post_fingerprint TEXT,"
        "  draft_json TEXT,"
        "  draft_revision INTEGER NOT NULL DEFAULT 0,"
        "  draft_updated_at REAL,"
        "  answer_json TEXT,"
        "  answer_sender TEXT,"
        "  answer_request_id TEXT,"
        "  answer_fingerprint TEXT,"
        "  answer_wake_requested INTEGER,"
        "  answered_at REAL,"
        "  consumed_at REAL,"
        "  consumed_by TEXT,"
        "  consume_request_id TEXT,"
        "  consume_fingerprint TEXT,"
        "  withdraw_reason TEXT,"
        "  withdraw_request_id TEXT,"
        "  withdraw_fingerprint TEXT,"
        "  created_at REAL NOT NULL,"
        "  updated_at REAL NOT NULL"
        ")"
    )
    existing_cols = {r["name"] for r in conn.execute("PRAGMA table_info(worktree_steers)")}
    for col, decl in (
        ("post_request_id", "TEXT"),
        ("post_fingerprint", "TEXT"),
        ("answer_wake_requested", "INTEGER"),
        ("consume_request_id", "TEXT"),
        ("consume_fingerprint", "TEXT"),
        ("withdraw_request_id", "TEXT"),
        ("withdraw_fingerprint", "TEXT"),
    ):
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE worktree_steers ADD COLUMN {col} {decl}")
    # Ensure project/repo-scoped indexes replace any pre-scoped index layout.
    for idx_name, desired_sql in (
        (
            "idx_worktree_steers_active",
            "CREATE UNIQUE INDEX idx_worktree_steers_active "
            "ON worktree_steers(repo, machine, worktree_id) "
            "WHERE status = 'awaiting_steer'",
        ),
        (
            "idx_worktree_steers_post_request",
            "CREATE UNIQUE INDEX idx_worktree_steers_post_request "
            "ON worktree_steers(repo, machine, worktree_id, post_request_id) "
            "WHERE post_request_id IS NOT NULL",
        ),
        (
            "idx_worktree_steers_request",
            "CREATE UNIQUE INDEX idx_worktree_steers_request "
            "ON worktree_steers(repo, machine, worktree_id, answer_request_id) "
            "WHERE answer_request_id IS NOT NULL",
        ),
        (
            "idx_worktree_steers_consume_request",
            "CREATE UNIQUE INDEX idx_worktree_steers_consume_request "
            "ON worktree_steers(repo, machine, worktree_id, consume_request_id) "
            "WHERE consume_request_id IS NOT NULL",
        ),
        (
            "idx_worktree_steers_withdraw_request",
            "CREATE UNIQUE INDEX idx_worktree_steers_withdraw_request "
            "ON worktree_steers(repo, machine, worktree_id, withdraw_request_id) "
            "WHERE withdraw_request_id IS NOT NULL",
        ),
        (
            "idx_worktree_steers_lookup",
            "CREATE INDEX idx_worktree_steers_lookup "
            "ON worktree_steers(repo, machine, worktree_id, updated_at DESC)",
        ),
    ):
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
            (idx_name,),
        ).fetchone()
        current = " ".join(str(row["sql"] or "").split()) if row else ""
        if current != " ".join(desired_sql.split()):
            conn.execute(f"DROP INDEX IF EXISTS {idx_name}")
            conn.execute(desired_sql)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_worktree_steers_status_updated "
        "ON worktree_steers(status, updated_at DESC)"
    )


def _clean_repo(raw: str | None) -> str:
    canon = canonicalize_remote(raw)
    if not canon:
        raise TaskError("repo (canonical project/repository lane) is required")
    return canon


def _clean_worktree_id(raw: str) -> str:
    val = (raw or "").strip()
    if (
        not val
        or val in {".", ".."}
        or len(val) > _MAX_WORKTREE_ID
        or any(ord(ch) < 32 for ch in val)
        or "/" in val
        or "\\" in val
    ):
        raise TaskError(
            "worktree_id must be a non-empty identifier without slashes or control chars"
        )
    return val


def _clean_machine(raw: str | None) -> str:
    val = (raw or "").strip()
    if not val or len(val) > _MAX_MACHINE or any(ord(ch) < 32 for ch in val):
        raise TaskError("machine is required and must be bounded non-empty text")
    return val


def _clean_sender(raw: str | None) -> str:
    val = (raw or "").strip()
    if len(val) > _MAX_SENDER or any(ord(ch) < 32 for ch in val):
        raise TaskError("sender must be bounded text without control characters")
    return val


def _encode_fields(fields: dict[str, Any]) -> str:
    if not isinstance(fields, dict):
        raise TaskError("fields must be a JSON object")
    try:
        encoded = json.dumps(fields, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise TaskError("fields must contain finite JSON values") from exc
    if len(encoded.encode("utf-8")) > _MAX_FIELDS_BYTES:
        raise TaskError(f"fields exceed {_MAX_FIELDS_BYTES}-byte limit")
    return encoded


def _submit_fingerprint(
    *,
    fields_json: str,
    sender: str,
    expected_revision: str,
    wake: bool,
) -> str:
    material = json.dumps(
        {
            "fields": fields_json,
            "sender": sender,
            "expected_revision": expected_revision,
            "wake": bool(wake),
        },
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _post_fingerprint(
    *,
    normalized_card: dict[str, Any],
    posture: str,
    repo: str,
    task_id: str | None,
    sender: str,
    supersede: bool,
) -> str:
    card_without_ts = {k: v for k, v in normalized_card.items() if k != "ts"}
    material = json.dumps(
        {
            "card": card_without_ts,
            "posture": posture,
            "repo": repo,
            "task_id": task_id,
            "sender": sender,
            "supersede": bool(supersede),
        },
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _take_fingerprint(
    *, consumer: str, steer_id: str | None = None, expected_revision: str | None = None,
) -> str:
    request = {"consumer": consumer}
    if steer_id is not None and expected_revision is not None:
        request.update(steer_id=steer_id, expected_revision=expected_revision)
    material = json.dumps(
        request,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _withdraw_fingerprint(*, expected_revision: str, reason: str) -> str:
    material = json.dumps(
        {"expected_revision": expected_revision, "reason": reason},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    card = json.loads(row["card_json"])
    draft = json.loads(row["draft_json"]) if row["draft_json"] is not None else None
    answer = json.loads(row["answer_json"]) if row["answer_json"] is not None else None
    wake_raw = row["answer_wake_requested"]
    wake_requested = bool(wake_raw) if wake_raw is not None else None
    wake_status: str | None = None
    if wake_requested is not None:
        wake_status = "unsupported" if wake_requested else "skipped"
    return {
        "id": row["id"],
        "worktree_id": row["worktree_id"],
        "machine": row["machine"],
        "repo": row["repo"],
        "task_id": row["task_id"],
        "sender": row["sender"],
        "posture": row["posture"],
        "status": row["status"],
        "card": card,
        "steering_revision": row["steering_revision"],
        "post_request_id": row["post_request_id"],
        "card_draft": draft,
        "card_draft_revision": int(row["draft_revision"]),
        "draft_updated_at": row["draft_updated_at"],
        "answer": answer,
        "answer_sender": row["answer_sender"],
        "answer_request_id": row["answer_request_id"],
        "answered_at": row["answered_at"],
        "wake_requested": wake_requested,
        "woken": False if wake_requested is not None else None,
        "wake_status": wake_status,
        "consumed_at": row["consumed_at"],
        "consumed_by": row["consumed_by"],
        "consume_request_id": row["consume_request_id"],
        "withdraw_reason": row["withdraw_reason"],
        "withdraw_request_id": row["withdraw_request_id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _validate_card(card: dict[str, Any], ts: float) -> dict[str, Any]:
    if not isinstance(card, dict):
        raise TaskError("card must be a JSON object")
    req_input = card.get("request_input")
    if req_input is not None:
        problem = field_list_problem(req_input)
        if problem:
            raise TaskError(f"invalid card request_input: {problem}")
    normalized = build_card(
        title=card.get("title") if isinstance(card.get("title"), str) else None,
        status=card.get("status") if isinstance(card.get("status"), str) else None,
        link=card.get("link") if isinstance(card.get("link"), str) else None,
        body=card.get("body") if isinstance(card.get("body"), str) else None,
        request_input=req_input if isinstance(req_input, list) else None,
        ts=ts,
    )
    if (
        not normalized.get("title")
        and not normalized.get("body")
        and not normalized.get("request_input")
    ):
        raise TaskError("steering card must provide at least a title, body, or request_input")
    return normalized


class WorktreeSteerStore:
    """WAL-backed SQLite store for worktree-level at-most-one steering cards."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self._migrate()

    @staticmethod
    def _now(now: float | None = None) -> float:
        return time.time() if now is None else float(now)

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=_BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA journal_mode=WAL")
            yield conn
            if conn.in_transaction:
                conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def _migrate(self) -> None:
        with self._connect() as conn:
            ensure_worktree_steer_schema(conn)

    def post_worktree_steer(
        self,
        worktree_id: str,
        *,
        repo: str,
        machine: str,
        card: dict[str, Any],
        posture: str = "suspended_idle",
        task_id: str | None = None,
        sender: str = "",
        supersede: bool = False,
        request_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Post an active steering request to ``(repo, machine, worktree_id)``.

        Enforces at most one active ``awaiting_steer`` request per project-
        qualified worktree identity. When an active request already exists,
        raises :class:`TaskError` unless ``supersede=True``, in which case the
        previous request is atomically marked ``superseded`` in the same
        transaction. Passing a stable ``request_id`` makes retries after lost
        HTTP responses idempotent before any supersession occurs so intervening
        operator drafts are never stranded on a superseded card.
        """
        wid = _clean_worktree_id(worktree_id)
        canon_repo = _clean_repo(repo)
        mach = _clean_machine(machine)
        snd = _clean_sender(sender)
        if posture not in WORKTREE_STEER_POSTURES:
            raise TaskError(
                f"invalid posture {posture!r}; expected one of {sorted(WORKTREE_STEER_POSTURES)}"
            )
        clean_task_id = task_id.strip() if isinstance(task_id, str) and task_id.strip() else None
        clean_req_id = (
            request_id.strip() if isinstance(request_id, str) and request_id.strip() else None
        )

        ts = self._now(now)
        normalized_card = _validate_card(card, ts)
        card_json = json.dumps(normalized_card, separators=(",", ":"), allow_nan=False)
        post_fp = _post_fingerprint(
            normalized_card=normalized_card,
            posture=posture,
            repo=canon_repo,
            task_id=clean_task_id,
            sender=snd,
            supersede=supersede,
        )
        steer_id = f"wsteer-{uuid.uuid4().hex[:16]}"
        rev = uuid.uuid4().hex

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if clean_req_id is not None:
                prior = conn.execute(
                    "SELECT * FROM worktree_steers "
                    "WHERE repo = ? AND machine = ? AND worktree_id = ? "
                    "  AND post_request_id = ?",
                    (canon_repo, mach, wid, clean_req_id),
                ).fetchone()
                if prior is not None:
                    if prior["post_fingerprint"] != post_fp:
                        raise TaskError(
                            f"request_id {clean_req_id!r} already used for a different post"
                        )
                    out = _row_to_dict(prior)
                    out["idempotent_replay"] = True
                    return out

            existing = conn.execute(
                "SELECT id FROM worktree_steers "
                "WHERE repo = ? AND machine = ? AND worktree_id = ? "
                "  AND status = 'awaiting_steer'",
                (canon_repo, mach, wid),
            ).fetchone()
            if existing is not None:
                if not supersede:
                    raise TaskError(
                        f"worktree {wid!r} already has an active steering request "
                        f"({existing['id']}); pass supersede=True or withdraw it first"
                    )
                conn.execute(
                    "UPDATE worktree_steers "
                    "SET status = 'superseded', steering_revision = ?, updated_at = ? "
                    "WHERE id = ?",
                    (uuid.uuid4().hex, ts, existing["id"]),
                )
            conn.execute(
                "INSERT INTO worktree_steers ("
                "  id, worktree_id, machine, repo, task_id, sender, posture, status,"
                "  card_json, steering_revision, post_request_id, post_fingerprint,"
                "  draft_revision, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, 'awaiting_steer', ?, ?, ?, ?, 0, ?, ?)",
                (
                    steer_id,
                    wid,
                    mach,
                    canon_repo,
                    clean_task_id,
                    snd,
                    posture,
                    card_json,
                    rev,
                    clean_req_id,
                    post_fp,
                    ts,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM worktree_steers WHERE id = ?", (steer_id,)
            ).fetchone()
            out = _row_to_dict(row)
            out["idempotent_replay"] = False
            return out

    def get_worktree_steer(
        self,
        worktree_id: str,
        *,
        repo: str,
        machine: str,
        steer_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Return the active (or latest, or exact ``steer_id``) card for a project worktree."""
        wid = _clean_worktree_id(worktree_id)
        canon_repo = _clean_repo(repo)
        mach = _clean_machine(machine)
        with self._connect() as conn:
            if steer_id:
                row = conn.execute(
                    "SELECT * FROM worktree_steers "
                    "WHERE id = ? AND repo = ? AND worktree_id = ? AND machine = ?",
                    (steer_id, canon_repo, wid, mach),
                ).fetchone()
                return _row_to_dict(row) if row is not None else None
            row = conn.execute(
                "SELECT * FROM worktree_steers "
                "WHERE repo = ? AND machine = ? AND worktree_id = ? "
                "  AND status = 'awaiting_steer' "
                "LIMIT 1",
                (canon_repo, mach, wid),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT * FROM worktree_steers "
                    "WHERE repo = ? AND machine = ? AND worktree_id = ? "
                    "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
                    (canon_repo, mach, wid),
                ).fetchone()
            return _row_to_dict(row) if row is not None else None

    def list_worktree_steers(
        self,
        *,
        status: str | None = "awaiting_steer",
        machine: str | None = None,
        repo: str | None = None,
        worktree_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """List worktree steering requests filtered by status/machine/repo/worktree."""
        status_filter: str | None = None
        if status and status != "all":
            if status not in WORKTREE_STEER_STATUSES:
                raise TaskError(f"unknown worktree steer status {status!r}")
            status_filter = status
        machine_filter = _clean_machine(machine) if machine is not None else None
        repo_filter: str | None = None
        if repo is not None and repo.strip():
            canon = canonicalize_remote(repo)
            if not canon:
                raise TaskError("invalid repo filter")
            repo_filter = canon
        wt_filter = (
            _clean_worktree_id(worktree_id)
            if worktree_id is not None and worktree_id.strip()
            else None
        )
        bounded = max(1, min(int(limit), 500))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM worktree_steers "
                "WHERE (? IS NULL OR status = ?) "
                "  AND (? IS NULL OR machine = ?) "
                "  AND (? IS NULL OR repo = ?) "
                "  AND (? IS NULL OR worktree_id = ?) "
                "ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (
                    status_filter,
                    status_filter,
                    machine_filter,
                    machine_filter,
                    repo_filter,
                    repo_filter,
                    wt_filter,
                    wt_filter,
                    bounded,
                ),
            ).fetchall()
            return [_row_to_dict(r) for r in rows]

    def save_worktree_steer_draft(
        self,
        worktree_id: str,
        *,
        repo: str,
        machine: str,
        fields: dict[str, Any],
        expected_revision: str,
        expected_draft_revision: int,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Save an operator's in-progress draft fenced by both revisions."""
        wid = _clean_worktree_id(worktree_id)
        canon_repo = _clean_repo(repo)
        mach = _clean_machine(machine)
        if not isinstance(expected_revision, str) or not expected_revision.strip():
            raise TaskError("expected_revision is required to save a worktree steer draft")
        if type(expected_draft_revision) is not int or expected_draft_revision < 0:
            raise TaskError("expected_draft_revision must be a non-negative integer")
        encoded = _encode_fields(fields)
        ts = self._now(now)

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM worktree_steers "
                "WHERE repo = ? AND machine = ? AND worktree_id = ? "
                "  AND status = 'awaiting_steer'",
                (canon_repo, mach, wid),
            ).fetchone()
            if row is None:
                raise TaskError(f"no active steering request for worktree {wid!r}")
            if row["steering_revision"] != expected_revision:
                raise TaskError(
                    "steering_revision changed; refresh worktree steering card before saving draft"
                )
            if int(row["draft_revision"]) != expected_draft_revision:
                raise TaskError(
                    "card_draft_revision changed; refresh worktree steering draft before saving"
                )
            next_draft_rev = expected_draft_revision + 1
            conn.execute(
                "UPDATE worktree_steers "
                "SET draft_json = ?, draft_revision = ?, draft_updated_at = ?, updated_at = ? "
                "WHERE id = ?",
                (encoded, next_draft_rev, ts, ts, row["id"]),
            )
            updated = conn.execute(
                "SELECT * FROM worktree_steers WHERE id = ?", (row["id"],)
            ).fetchone()
            return _row_to_dict(updated)

    def clear_worktree_steer_draft(
        self,
        worktree_id: str,
        *,
        repo: str,
        machine: str,
        expected_revision: str,
        expected_draft_revision: int,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Clear a saved operator draft fenced by both revisions."""
        wid = _clean_worktree_id(worktree_id)
        canon_repo = _clean_repo(repo)
        mach = _clean_machine(machine)
        if not isinstance(expected_revision, str) or not expected_revision.strip():
            raise TaskError("expected_revision is required to clear a worktree steer draft")
        if type(expected_draft_revision) is not int or expected_draft_revision < 0:
            raise TaskError("expected_draft_revision must be a non-negative integer")
        ts = self._now(now)

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM worktree_steers "
                "WHERE repo = ? AND machine = ? AND worktree_id = ? "
                "  AND status = 'awaiting_steer'",
                (canon_repo, mach, wid),
            ).fetchone()
            if row is None:
                raise TaskError(f"no active steering request for worktree {wid!r}")
            if row["steering_revision"] != expected_revision:
                raise TaskError(
                    "steering_revision changed; refresh worktree steering card before clearing"
                )
            if int(row["draft_revision"]) != expected_draft_revision:
                raise TaskError(
                    "card_draft_revision changed; refresh worktree steering draft before clearing"
                )
            next_draft_rev = expected_draft_revision + 1
            conn.execute(
                "UPDATE worktree_steers "
                "SET draft_json = NULL, draft_revision = ?, draft_updated_at = NULL, "
                "    updated_at = ? "
                "WHERE id = ?",
                (next_draft_rev, ts, row["id"]),
            )
            updated = conn.execute(
                "SELECT * FROM worktree_steers WHERE id = ?", (row["id"],)
            ).fetchone()
            return _row_to_dict(updated)

    def submit_worktree_steer(
        self,
        worktree_id: str,
        *,
        repo: str,
        machine: str,
        fields: dict[str, Any],
        expected_revision: str,
        sender: str = "",
        request_id: str | None = None,
        wake: bool = True,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Submit a CAS-fenced operator response to an active worktree steering card."""
        wid = _clean_worktree_id(worktree_id)
        canon_repo = _clean_repo(repo)
        mach = _clean_machine(machine)
        snd = _clean_sender(sender)
        if not isinstance(expected_revision, str) or not expected_revision.strip():
            raise TaskError("expected_revision is required to submit a worktree steer response")
        clean_req_id = (
            request_id.strip() if isinstance(request_id, str) and request_id.strip() else None
        )
        encoded = _encode_fields(fields)
        fp = _submit_fingerprint(
            fields_json=encoded,
            sender=snd,
            expected_revision=expected_revision,
            wake=wake,
        )
        ts = self._now(now)

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if clean_req_id is not None:
                prior = conn.execute(
                    "SELECT * FROM worktree_steers "
                    "WHERE repo = ? AND machine = ? AND worktree_id = ? "
                    "  AND answer_request_id = ?",
                    (canon_repo, mach, wid, clean_req_id),
                ).fetchone()
                if prior is not None:
                    if prior["answer_fingerprint"] != fp:
                        raise TaskError(
                            f"request_id {clean_req_id!r} already used for a different submission"
                        )
                    out = _row_to_dict(prior)
                    out["idempotent_replay"] = True
                    return out

            row = conn.execute(
                "SELECT * FROM worktree_steers "
                "WHERE repo = ? AND machine = ? AND worktree_id = ? "
                "  AND status = 'awaiting_steer'",
                (canon_repo, mach, wid),
            ).fetchone()
            if row is None:
                raise TaskError(f"no active steering request for worktree {wid!r}")
            if row["steering_revision"] != expected_revision:
                raise TaskError(
                    "steering_revision changed; refresh worktree steering card before submitting"
                )
            card = json.loads(row["card_json"])
            try:
                validate_steer_fields(fields, card.get("request_input"))
            except SteeringError as exc:
                raise TaskError(str(exc)) from exc

            new_rev = uuid.uuid4().hex
            conn.execute(
                "UPDATE worktree_steers "
                "SET status = 'answered', steering_revision = ?, "
                "    draft_json = NULL, draft_updated_at = NULL, "
                "    answer_json = ?, answer_sender = ?, answer_request_id = ?, "
                "    answer_fingerprint = ?, answer_wake_requested = ?, "
                "    answered_at = ?, updated_at = ? "
                "WHERE id = ?",
                (new_rev, encoded, snd, clean_req_id, fp, int(bool(wake)), ts, ts, row["id"]),
            )
            updated = conn.execute(
                "SELECT * FROM worktree_steers WHERE id = ?", (row["id"],)
            ).fetchone()
            out = _row_to_dict(updated)
            out["idempotent_replay"] = False
            return out

    def take_worktree_steer(
        self,
        worktree_id: str,
        *,
        repo: str,
        machine: str,
        consumer: str = "",
        request_id: str | None = None,
        steer_id: str | None = None,
        expected_revision: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Consume the latest answered steering response for ``(repo, machine, worktree_id)``.

        Passing a stable ``request_id`` makes retries after lost HTTP responses
        idempotent: a matching retry returns the originally consumed answer
        instead of consuming a different answered card or returning 404.
        """
        wid = _clean_worktree_id(worktree_id)
        canon_repo = _clean_repo(repo)
        mach = _clean_machine(machine)
        cons = _clean_sender(consumer)
        clean_req_id = (
            request_id.strip() if isinstance(request_id, str) and request_id.strip() else None
        )
        exact = steer_id is not None or expected_revision is not None
        if exact and (
            not isinstance(steer_id, str) or not 1 <= len(steer_id) <= 128
            or not isinstance(expected_revision, str) or not 1 <= len(expected_revision) <= 128
            or clean_req_id is None
        ):
            raise TaskError("exact worktree steering take requires card, revision and request identities")
        take_fp = _take_fingerprint(
            consumer=cons, steer_id=steer_id, expected_revision=expected_revision,
        )
        ts = self._now(now)

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if clean_req_id is not None:
                prior = conn.execute(
                    "SELECT * FROM worktree_steers "
                    "WHERE repo = ? AND machine = ? AND worktree_id = ? "
                    "  AND consume_request_id = ?",
                    (canon_repo, mach, wid, clean_req_id),
                ).fetchone()
                if prior is not None:
                    if prior["consume_fingerprint"] != take_fp:
                        raise TaskError(
                            f"request_id {clean_req_id!r} already used for a different take"
                        )
                    out = _row_to_dict(prior)
                    out["idempotent_replay"] = True
                    return out

            if exact:
                row = conn.execute(
                    "SELECT * FROM worktree_steers WHERE id = ? AND repo = ? "
                    "AND machine = ? AND worktree_id = ? AND status = 'answered'",
                    (steer_id, canon_repo, mach, wid),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM worktree_steers "
                    "WHERE repo = ? AND machine = ? AND worktree_id = ? AND status = 'answered' "
                    "ORDER BY answered_at DESC, rowid DESC LIMIT 1",
                    (canon_repo, mach, wid),
                ).fetchone()
            if row is None:
                raise TaskError(f"no answered steering response for worktree {wid!r}")
            if exact and row["steering_revision"] != expected_revision:
                raise TaskError("steering_revision changed; do not consume a different answer")
            new_rev = uuid.uuid4().hex
            conn.execute(
                "UPDATE worktree_steers "
                "SET status = 'consumed', steering_revision = ?, "
                "    consumed_at = ?, consumed_by = ?, "
                "    consume_request_id = ?, consume_fingerprint = ?, updated_at = ? "
                "WHERE id = ?",
                (new_rev, ts, cons, clean_req_id, take_fp, ts, row["id"]),
            )
            updated = conn.execute(
                "SELECT * FROM worktree_steers WHERE id = ?", (row["id"],)
            ).fetchone()
            out = _row_to_dict(updated)
            out["idempotent_replay"] = False
            return out

    def withdraw_worktree_steer(
        self,
        worktree_id: str,
        *,
        repo: str,
        machine: str,
        expected_revision: str,
        reason: str = "",
        request_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Withdraw an active ``awaiting_steer`` request fenced by ``expected_revision``.

        Requires ``expected_revision`` and supports fingerprint-bound
        ``request_id`` replay before selecting any active card so retrying a
        lost withdrawal response can never cancel a replacement card.
        """
        wid = _clean_worktree_id(worktree_id)
        canon_repo = _clean_repo(repo)
        mach = _clean_machine(machine)
        if not isinstance(expected_revision, str) or not expected_revision.strip():
            raise TaskError("expected_revision is required to withdraw a worktree steering card")
        clean_reason = (reason or "").strip()[:500]
        clean_req_id = (
            request_id.strip() if isinstance(request_id, str) and request_id.strip() else None
        )
        wd_fp = _withdraw_fingerprint(
            expected_revision=expected_revision,
            reason=clean_reason,
        )
        ts = self._now(now)

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if clean_req_id is not None:
                prior = conn.execute(
                    "SELECT * FROM worktree_steers "
                    "WHERE repo = ? AND machine = ? AND worktree_id = ? "
                    "  AND withdraw_request_id = ?",
                    (canon_repo, mach, wid, clean_req_id),
                ).fetchone()
                if prior is not None:
                    if prior["withdraw_fingerprint"] != wd_fp:
                        raise TaskError(
                            f"request_id {clean_req_id!r} already used for a different withdrawal"
                        )
                    out = _row_to_dict(prior)
                    out["idempotent_replay"] = True
                    return out

            row = conn.execute(
                "SELECT * FROM worktree_steers "
                "WHERE repo = ? AND machine = ? AND worktree_id = ? "
                "  AND status = 'awaiting_steer'",
                (canon_repo, mach, wid),
            ).fetchone()
            if row is None:
                raise TaskError(f"no active steering request for worktree {wid!r}")
            if row["steering_revision"] != expected_revision:
                raise TaskError(
                    "steering_revision changed; refresh worktree steering card before withdrawing"
                )
            new_rev = uuid.uuid4().hex
            conn.execute(
                "UPDATE worktree_steers "
                "SET status = 'withdrawn', steering_revision = ?, "
                "    withdraw_reason = ?, withdraw_request_id = ?, "
                "    withdraw_fingerprint = ?, updated_at = ? "
                "WHERE id = ?",
                (new_rev, clean_reason, clean_req_id, wd_fp, ts, row["id"]),
            )
            updated = conn.execute(
                "SELECT * FROM worktree_steers WHERE id = ?", (row["id"],)
            ).fetchone()
            out = _row_to_dict(updated)
            out["idempotent_replay"] = False
            return out
