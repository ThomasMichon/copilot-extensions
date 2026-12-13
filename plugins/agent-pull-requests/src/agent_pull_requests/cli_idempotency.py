"""Scoped SQLite-WAL idempotency store for ``agent-pull-requests --key`` mutations."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import sqlite3
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any


class IdempotencyLedger:
    """Scoped SQLite-WAL idempotency store with atomic pre-dispatch reservation."""

    def __init__(self, db_path: Path | None = None) -> None:
        if db_path is None:
            from .watch_daemon import state_dir

            db_path = state_dir() / "idempotency.sqlite3"
        self._db_path = db_path

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS mutation_receipts ("
            "scope TEXT NOT NULL, "
            "idem_key TEXT NOT NULL, "
            "payload_sha256 TEXT NOT NULL, "
            "state TEXT NOT NULL DEFAULT 'completed', "
            "owner_token TEXT NOT NULL DEFAULT '', "
            "response_json TEXT NOT NULL, "
            "recorded_at REAL NOT NULL, "
            "PRIMARY KEY (scope, idem_key))"
        )
        cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(mutation_receipts)").fetchall()
        }
        if "state" not in cols:
            conn.execute(
                "ALTER TABLE mutation_receipts "
                "ADD COLUMN state TEXT NOT NULL DEFAULT 'completed'"
            )
        if "owner_token" not in cols:
            conn.execute(
                "ALTER TABLE mutation_receipts "
                "ADD COLUMN owner_token TEXT NOT NULL DEFAULT ''"
            )
        return conn

    @staticmethod
    def fingerprint(payload: Mapping[str, object]) -> str:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _format_replay(scope: str, raw_json: str) -> dict[str, Any] | None:
        parsed = json.loads(raw_json)
        if not isinstance(parsed, dict):
            return None
        replay = dict(parsed)
        replay["replayed"] = True
        if "created" in replay or scope.startswith("create:"):
            replay["created"] = False
        return replay

    def lookup(
        self, scope: str, idem_key: str, payload_sha256: str
    ) -> dict[str, Any] | None:
        clean_key = idem_key.strip()
        if not clean_key:
            return None
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT payload_sha256, state, response_json FROM mutation_receipts "
                "WHERE scope = ? AND idem_key = ?",
                (scope, clean_key),
            ).fetchone()
        if row is None:
            return None
        stored_hash, state, raw_json = str(row[0]), str(row[1]), str(row[2])
        if stored_hash != payload_sha256:
            raise ValueError(
                f"idempotency --key {clean_key!r} was already used for {scope} "
                "with different parameters"
            )
        if state != "completed":
            return None
        return self._format_replay(scope, raw_json)

    def acquire_or_wait(
        self,
        scope: str,
        idem_key: str,
        payload_sha256: str,
        *,
        wait_timeout: float = 30.0,
        stale_after: float = 120.0,
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically reserve ``(scope, idem_key)`` or wait for an in-flight peer."""
        clean_key = idem_key.strip()
        if not clean_key:
            return "", None
        deadline = time.monotonic() + wait_timeout
        while True:
            now = time.time()
            with contextlib.closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(
                        "SELECT payload_sha256, state, response_json, recorded_at "
                        "FROM mutation_receipts WHERE scope = ? AND idem_key = ?",
                        (scope, clean_key),
                    ).fetchone()
                    if row is None:
                        token = uuid.uuid4().hex
                        conn.execute(
                            "INSERT INTO mutation_receipts "
                            "(scope, idem_key, payload_sha256, state, owner_token, "
                            "response_json, recorded_at) "
                            "VALUES (?, ?, ?, 'pending', ?, '{}', ?)",
                            (scope, clean_key, payload_sha256, token, now),
                        )
                        conn.execute("COMMIT")
                        return token, None
                    stored_hash, state, raw_json, rec_at = (
                        str(row[0]),
                        str(row[1]),
                        str(row[2]),
                        float(row[3]),
                    )
                    if stored_hash != payload_sha256:
                        conn.execute("COMMIT")
                        raise ValueError(
                            f"idempotency --key {clean_key!r} was already used for {scope} "
                            "with different parameters"
                        )
                    if state == "completed":
                        conn.execute("COMMIT")
                        replay = self._format_replay(scope, raw_json)
                        if replay is not None:
                            return "", replay
                    if state == "pending" and (now - rec_at) >= stale_after:
                        token = uuid.uuid4().hex
                        conn.execute(
                            "UPDATE mutation_receipts "
                            "SET owner_token = ?, recorded_at = ? "
                            "WHERE scope = ? AND idem_key = ? AND state = 'pending'",
                            (token, now, scope, clean_key),
                        )
                        conn.execute("COMMIT")
                        return token, None
                    conn.execute("COMMIT")
                except Exception:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK")
                    raise
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"concurrent mutation with --key {clean_key!r} is still in progress"
                )
            time.sleep(0.05)

    def complete(
        self,
        scope: str,
        idem_key: str,
        owner_token: str,
        response: Mapping[str, Any],
    ) -> None:
        clean_key = idem_key.strip()
        if not clean_key or not owner_token:
            return
        serialized = json.dumps(dict(response), sort_keys=True)
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "UPDATE mutation_receipts "
                    "SET state = 'completed', response_json = ?, recorded_at = ? "
                    "WHERE scope = ? AND idem_key = ? AND owner_token = ?",
                    (serialized, time.time(), scope, clean_key, owner_token),
                )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

    def release_failed(self, scope: str, idem_key: str, owner_token: str) -> None:
        clean_key = idem_key.strip()
        if not clean_key or not owner_token:
            return
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "DELETE FROM mutation_receipts "
                    "WHERE scope = ? AND idem_key = ? AND owner_token = ? "
                    "AND state = 'pending'",
                    (scope, clean_key, owner_token),
                )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise


def run_keyed_native_mutation(
    args: argparse.Namespace,
    launch: list[str],
    mutate_fn: Callable[[argparse.Namespace, list[str]], tuple[int, dict[str, Any]]],
) -> tuple[int, dict[str, Any]]:
    """Wrap native ``create`` / ``merge`` with ``IdempotencyLedger`` when ``--key`` is set."""
    from .cli_convergence import convergence_enabled, record_created_pr_artifact

    raw_key = str(getattr(args, "key", "") or "").strip()
    if not raw_key:
        code, payload = mutate_fn(args, launch)
        if args.command == "create" and code == 0 and not payload.get("error"):
            record_created_pr_artifact(
                str(payload["repo"]), int(payload["number"]), str(payload["url"])
            )
        return code, payload
    if not convergence_enabled():
        raise ValueError("--key on native PR commands is disabled by killswitch")
    is_dry = bool(getattr(args, "dry_run", False))
    body_file_hash = ""
    bf = getattr(args, "body_file", None)
    if isinstance(bf, str) and bf:
        from .native_author import anchor_caller_path

        has_claimant = getattr(args, "claimant_dir", None) is not None
        anchored = Path(anchor_caller_path(bf, has_claimant_dir=has_claimant))
        body_file_hash = hashlib.sha256(anchored.read_bytes()).hexdigest()
    if args.command == "create":
        scope = f"create:native:{args.repo.casefold()}"
        fp = IdempotencyLedger.fingerprint(
            {
                "repo": args.repo,
                "head": args.head,
                "title": args.title,
                "body": args.body,
                "body_file_sha256": body_file_hash,
                "draft": bool(args.draft),
                "claimant_dir": str(getattr(args, "claimant_dir", "") or ""),
                "source_workspace": str(getattr(args, "source_workspace", "") or ""),
                "expected_head": str(getattr(args, "expected_head", "") or ""),
            }
        )
    else:
        scope = f"merge:native:{args.repo.casefold()}:{args.number}"
        fp = IdempotencyLedger.fingerprint(
            {
                "repo": args.repo,
                "number": args.number,
                "consent": bool(getattr(args, "consent", False)),
                "claimant_dir": str(getattr(args, "claimant_dir", "") or ""),
            }
        )
    ledger = IdempotencyLedger()
    if is_dry:
        ledger.lookup(scope, raw_key, fp)
        return mutate_fn(args, launch)
    token, replay = ledger.acquire_or_wait(scope, raw_key, fp)
    if replay is not None:
        return 0, replay
    try:
        code, payload = mutate_fn(args, launch)
    except Exception:
        ledger.release_failed(scope, raw_key, token)
        raise
    if code == 0 and not payload.get("error"):
        if args.command == "create":
            record_created_pr_artifact(
                str(payload["repo"]), int(payload["number"]), str(payload["url"])
            )
            stored = {**payload, "created": True}
        else:
            stored = payload
        ledger.complete(scope, raw_key, token, stored)
    else:
        ledger.release_failed(scope, raw_key, token)
    return code, payload
