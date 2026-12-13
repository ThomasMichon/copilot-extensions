"""Scoped SQLite-WAL idempotency store for ``agent-pull-requests --key`` mutations."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal

ReconcileResult = tuple[
    Literal["applied", "not_applied", "uncertain"],
    dict[str, Any] | str | None,
]
ReconcileFn = Callable[[], ReconcileResult]

_ACTIVE_LOCK_MUTEX = threading.Lock()
_ACTIVE_LOCK_KEYS: set[str] = set()
_HELD_LOCKS_MUTEX = threading.Lock()
_HELD_TOKEN_LOCKS: dict[str, _ActiveIdempotencyLock] = {}


def _lock_fd_nonblocking(fd: int) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_fd(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    with contextlib.suppress(OSError):
        fcntl.flock(fd, fcntl.LOCK_UN)


class _ActiveIdempotencyLock:
    """OS-backed exclusive file lock + in-process token guard for live callers."""

    def __init__(self, lock_key: str, path: Path, fd: int | None) -> None:
        self._lock_key = lock_key
        self._path = path
        self._fd = fd

    @classmethod
    def acquire(cls, lock_key: str, path: Path) -> _ActiveIdempotencyLock:
        with _ACTIVE_LOCK_MUTEX:
            if lock_key in _ACTIVE_LOCK_KEYS:
                raise BlockingIOError("idempotency lock held in current process")
            path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_RDWR | os.O_CREAT
            fd = os.open(path, flags, 0o600) if os.name != "nt" else os.open(path, flags)
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, b"1")
                _lock_fd_nonblocking(fd)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.close(fd)
                raise
            _ACTIVE_LOCK_KEYS.add(lock_key)
            return cls(lock_key, path, fd)

    def release(self, *, remove_file: bool = False) -> None:
        with _ACTIVE_LOCK_MUTEX:
            fd = self._fd
            self._fd = None
            _ACTIVE_LOCK_KEYS.discard(self._lock_key)
            if fd is not None:
                try:
                    _unlock_fd(fd)
                finally:
                    with contextlib.suppress(OSError):
                        os.close(fd)
            if remove_file:
                with contextlib.suppress(OSError):
                    self._path.unlink(missing_ok=True)

    @staticmethod
    def probe_state(lock_key: str, path: Path) -> str:
        with _ACTIVE_LOCK_MUTEX:
            if lock_key in _ACTIVE_LOCK_KEYS:
                return "held"
            try:
                fd = os.open(path, os.O_RDWR)
            except FileNotFoundError:
                return "missing"
            except OSError:
                return "held"
            try:
                try:
                    _lock_fd_nonblocking(fd)
                except OSError:
                    return "held"
                _unlock_fd(fd)
                return "abandoned"
            finally:
                with contextlib.suppress(OSError):
                    os.close(fd)


def _store_token_lock(token: str, lock: _ActiveIdempotencyLock) -> None:
    with _HELD_LOCKS_MUTEX:
        _HELD_TOKEN_LOCKS[token] = lock


def _release_token_lock(token: str, *, remove_file: bool = False) -> None:
    with _HELD_LOCKS_MUTEX:
        held = _HELD_TOKEN_LOCKS.pop(token, None)
    if held is not None:
        held.release(remove_file=remove_file)


class IdempotencyLedger:
    """Scoped SQLite-WAL idempotency store with live-caller lock and reconciliation."""

    def __init__(self, db_path: Path | None = None) -> None:
        if db_path is None:
            from .watch_daemon import state_dir

            db_path = state_dir() / "idempotency.sqlite3"
        self._db_path = db_path

    def _lock_identity(self, scope: str, clean_key: str) -> tuple[str, Path]:
        digest = hashlib.sha256(
            f"{self._db_path.resolve()}\0{scope}\0{clean_key}".encode()
        ).hexdigest()[:32]
        return digest, self._db_path.parent / "idempotency-locks" / f"{digest}.lock"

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
            "owner_pid INTEGER NOT NULL DEFAULT 0, "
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
        if "owner_pid" not in cols:
            conn.execute(
                "ALTER TABLE mutation_receipts "
                "ADD COLUMN owner_pid INTEGER NOT NULL DEFAULT 0"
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

    def get_state(self, scope: str, idem_key: str) -> str | None:
        clean_key = idem_key.strip()
        if not clean_key:
            return None
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT state FROM mutation_receipts WHERE scope = ? AND idem_key = ?",
                (scope, clean_key),
            ).fetchone()
        return str(row[0]) if row is not None else None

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
        reconcile_fn: ReconcileFn | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically reserve ``(scope, idem_key)``, wait on live peers, or reconcile."""
        clean_key = idem_key.strip()
        if not clean_key:
            return "", None
        lock_id, lock_path = self._lock_identity(scope, clean_key)
        deadline = time.monotonic() + wait_timeout
        while True:
            with contextlib.closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT payload_sha256, state, response_json FROM mutation_receipts "
                    "WHERE scope = ? AND idem_key = ?",
                    (scope, clean_key),
                ).fetchone()
            if row is not None:
                stored_hash, state, raw_json = str(row[0]), str(row[1]), str(row[2])
                if stored_hash != payload_sha256:
                    raise ValueError(
                        f"idempotency --key {clean_key!r} was already used for {scope} "
                        "with different parameters"
                    )
                if state == "completed":
                    replay = self._format_replay(scope, raw_json)
                    if replay is not None:
                        return "", replay

            try:
                active_lock = _ActiveIdempotencyLock.acquire(lock_id, lock_path)
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"concurrent mutation with --key {clean_key!r} is still in progress"
                    ) from None
                time.sleep(0.05)
                continue

            needs_reconcile = False
            prior_detail = ""
            try:
                now = time.time()
                with contextlib.closing(self._connect()) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        row = conn.execute(
                            "SELECT payload_sha256, state, response_json "
                            "FROM mutation_receipts WHERE scope = ? AND idem_key = ?",
                            (scope, clean_key),
                        ).fetchone()
                        if row is None:
                            token = uuid.uuid4().hex
                            conn.execute(
                                "INSERT INTO mutation_receipts "
                                "(scope, idem_key, payload_sha256, state, owner_token, "
                                "owner_pid, response_json, recorded_at) "
                                "VALUES (?, ?, ?, 'reserved', ?, ?, '{}', ?)",
                                (scope, clean_key, payload_sha256, token, os.getpid(), now),
                            )
                            conn.execute("COMMIT")
                            _store_token_lock(token, active_lock)
                            return token, None
                        stored_hash, state, raw_json = (
                            str(row[0]),
                            str(row[1]),
                            str(row[2]),
                        )
                        if stored_hash != payload_sha256:
                            conn.execute("COMMIT")
                            active_lock.release()
                            raise ValueError(
                                f"idempotency --key {clean_key!r} was already used "
                                f"for {scope} with different parameters"
                            )
                        if state == "completed":
                            conn.execute("COMMIT")
                            active_lock.release(remove_file=True)
                            replay = self._format_replay(scope, raw_json)
                            if replay is not None:
                                return "", replay
                        if state == "reserved":
                            token = uuid.uuid4().hex
                            conn.execute(
                                "UPDATE mutation_receipts "
                                "SET owner_token = ?, owner_pid = ?, recorded_at = ? "
                                "WHERE scope = ? AND idem_key = ? AND state = 'reserved'",
                                (token, os.getpid(), now, scope, clean_key),
                            )
                            conn.execute("COMMIT")
                            _store_token_lock(token, active_lock)
                            return token, None
                        conn.execute("COMMIT")
                        needs_reconcile = True
                        with contextlib.suppress(ValueError, TypeError):
                            parsed_err = json.loads(raw_json)
                            if isinstance(parsed_err, dict):
                                prior_detail = str(parsed_err.get("error") or "")
                    except Exception:
                        with contextlib.suppress(sqlite3.Error):
                            conn.execute("ROLLBACK")
                        raise

                if needs_reconcile:
                    outcome = (
                        reconcile_fn()
                        if reconcile_fn is not None
                        else (
                            "uncertain",
                            prior_detail
                            or (
                                f"previous mutation with --key {clean_key!r} left an "
                                "unconfirmed outcome; reconcile provider state before retrying"
                            ),
                        )
                    )
                    kind, info = outcome
                    if kind == "applied" and isinstance(info, dict):
                        serialized = json.dumps(dict(info), sort_keys=True)
                        with contextlib.closing(self._connect()) as conn:
                            conn.execute("BEGIN IMMEDIATE")
                            try:
                                conn.execute(
                                    "UPDATE mutation_receipts "
                                    "SET state = 'completed', owner_token = '', "
                                    "response_json = ?, recorded_at = ? "
                                    "WHERE scope = ? AND idem_key = ?",
                                    (serialized, time.time(), scope, clean_key),
                                )
                                conn.execute("COMMIT")
                            except Exception:
                                with contextlib.suppress(sqlite3.Error):
                                    conn.execute("ROLLBACK")
                                raise
                        active_lock.release(remove_file=True)
                        replay = self._format_replay(scope, serialized)
                        if replay is not None:
                            return "", replay
                    if kind == "not_applied":
                        token = uuid.uuid4().hex
                        with contextlib.closing(self._connect()) as conn:
                            conn.execute("BEGIN IMMEDIATE")
                            try:
                                conn.execute(
                                    "UPDATE mutation_receipts "
                                    "SET state = 'reserved', owner_token = ?, "
                                    "owner_pid = ?, response_json = '{}', recorded_at = ? "
                                    "WHERE scope = ? AND idem_key = ?",
                                    (token, os.getpid(), time.time(), scope, clean_key),
                                )
                                conn.execute("COMMIT")
                            except Exception:
                                with contextlib.suppress(sqlite3.Error):
                                    conn.execute("ROLLBACK")
                                raise
                        _store_token_lock(token, active_lock)
                        return token, None
                    err_msg = (
                        str(info)
                        if isinstance(info, str) and info
                        else (
                            f"previous mutation with --key {clean_key!r} left an "
                            "unconfirmed outcome; reconcile provider state before retrying"
                        )
                    )
                    err_json = json.dumps({"error": err_msg}, sort_keys=True)
                    with contextlib.closing(self._connect()) as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        try:
                            conn.execute(
                                "UPDATE mutation_receipts "
                                "SET state = 'uncertain', owner_token = '', "
                                "response_json = ?, recorded_at = ? "
                                "WHERE scope = ? AND idem_key = ? AND state != 'completed'",
                                (err_json, time.time(), scope, clean_key),
                            )
                            conn.execute("COMMIT")
                        except Exception:
                            with contextlib.suppress(sqlite3.Error):
                                conn.execute("ROLLBACK")
                            raise
                    active_lock.release()
                    raise RuntimeError(err_msg)
            except BaseException:
                with _HELD_LOCKS_MUTEX:
                    still_unassigned = active_lock not in _HELD_TOKEN_LOCKS.values()
                if still_unassigned:
                    active_lock.release()
                raise

    def mark_dispatched(self, scope: str, idem_key: str, owner_token: str) -> None:
        clean_key = idem_key.strip()
        if not clean_key or not owner_token:
            return
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "UPDATE mutation_receipts "
                    "SET state = 'dispatched', recorded_at = ? "
                    "WHERE scope = ? AND idem_key = ? AND owner_token = ?",
                    (time.time(), scope, clean_key, owner_token),
                )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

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
        try:
            with contextlib.closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        "UPDATE mutation_receipts "
                        "SET state = 'completed', owner_token = '', "
                        "response_json = ?, recorded_at = ? "
                        "WHERE scope = ? AND idem_key = ? AND owner_token = ?",
                        (serialized, time.time(), scope, clean_key, owner_token),
                    )
                    if cur.rowcount != 1:
                        conn.execute("ROLLBACK")
                        raise RuntimeError(
                            f"idempotency reservation token for --key {clean_key!r} "
                            "is no longer valid"
                        )
                    conn.execute("COMMIT")
                except Exception:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK")
                    raise
        finally:
            _release_token_lock(owner_token, remove_file=True)

    def mark_uncertain(
        self, scope: str, idem_key: str, owner_token: str, detail: str = ""
    ) -> None:
        """Retain the reservation when provider dispatch failed without proving not-attempted."""
        clean_key = idem_key.strip()
        if not clean_key or not owner_token:
            return
        err_json = json.dumps({"error": detail}, sort_keys=True)
        try:
            with contextlib.closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        "UPDATE mutation_receipts "
                        "SET state = 'uncertain', owner_token = '', "
                        "response_json = ?, recorded_at = ? "
                        "WHERE scope = ? AND idem_key = ? AND owner_token = ? "
                        "AND state != 'completed'",
                        (err_json, time.time(), scope, clean_key, owner_token),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK")
                    raise
        finally:
            _release_token_lock(owner_token, remove_file=False)

    def release_not_attempted(self, scope: str, idem_key: str, owner_token: str) -> None:
        """Delete a reservation ONLY when confirmed that no provider write was attempted."""
        clean_key = idem_key.strip()
        if not clean_key or not owner_token:
            return
        try:
            with contextlib.closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        "DELETE FROM mutation_receipts "
                        "WHERE scope = ? AND idem_key = ? AND owner_token = ? "
                        "AND state IN ('reserved', 'dispatched', 'pending')",
                        (scope, clean_key, owner_token),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK")
                    raise
        finally:
            _release_token_lock(owner_token, remove_file=True)

    def release_failed(self, scope: str, idem_key: str, owner_token: str) -> None:
        """Alias for confirmed pre-dispatch cleanup."""
        self.release_not_attempted(scope, idem_key, owner_token)


def _validate_and_fingerprint_native(
    args: argparse.Namespace, launch: list[str]
) -> tuple[str, str, dict[str, Any]]:
    from .native_author import (
        anchor_caller_path,
        capability,
        claimant_run_kwargs,
        config_options,
    )

    run_kwargs = claimant_run_kwargs(args)
    has_claimant = bool(run_kwargs)
    config_opts = config_options(args)
    config_sha256 = ""
    raw_cfg = getattr(args, "config", None)
    if raw_cfg is not None:
        config_sha256 = hashlib.sha256(Path(raw_cfg).resolve().read_bytes()).hexdigest()

    if args.command == "create":
        if not str(args.head or "").strip():
            raise ValueError("native create requires a nonempty pushed head branch")
        if args.base is not None:
            raise ValueError(
                "native create uses the target's configured base; --base is not supported"
            )
        workspace = getattr(args, "source_workspace", None)
        expected = getattr(args, "expected_head", None)
        if bool(workspace) != bool(expected):
            raise ValueError("--source-workspace and --expected-head must be supplied together")
        req_op = (
            "qualified-create"
            if (workspace or getattr(args, "body_file", None) or config_opts)
            else None
        )
    else:
        if args.method_explicit or args.delete_branch or args.auto:
            raise ValueError(
                "native merge uses the target's merge policy; "
                "--squash, --merge, --rebase, --auto and --delete-branch are not supported"
            )
        if type(args.number) is not int or args.number < 1:
            raise ValueError("--number must be positive")
        req_op = None

    caps = capability(args, launch, req_op)
    provider = caps.get("provider")
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError(
            "Selected Worktrees runtime did not identify a target provider for --key binding"
        )
    target_meta: dict[str, object] = {
        key: caps[key]
        for key in (
            "provider",
            "repo",
            "api_base",
            "endpoint",
            "host",
            "account",
            "organization",
            "project",
            "target_id",
        )
        if key in caps and caps[key] is not None
    }
    cmd0 = Path(launch[0]) if launch else None
    resolved_cmd0 = str(cmd0.resolve()) if cmd0 is not None and cmd0.exists() else ""
    cmd0_sha256 = ""
    if cmd0 is not None and cmd0.is_file() and cmd0.stat().st_size <= 1_048_576:
        cmd0_sha256 = hashlib.sha256(cmd0.read_bytes()).hexdigest()
    owner_cwd = str(Path(str(run_kwargs.get("cwd") or Path.cwd())).resolve())
    owner_target_id = IdempotencyLedger.fingerprint(
        {
            "launch": [resolved_cmd0, *launch[1:]] if resolved_cmd0 else list(launch),
            "launch_sha256": cmd0_sha256,
            "owner_cwd": owner_cwd,
            "target": target_meta,
        }
    )

    claimant_resolved = (
        str(Path(args.claimant_dir).resolve())
        if getattr(args, "claimant_dir", None) is not None
        else ""
    )
    if args.command == "create":
        body_file_hash = ""
        bf = getattr(args, "body_file", None)
        if isinstance(bf, str) and bf:
            anchored_bf = Path(anchor_caller_path(bf, has_claimant_dir=has_claimant))
            body_file_hash = hashlib.sha256(anchored_bf.read_bytes()).hexdigest()
        anchored_ws = (
            anchor_caller_path(args.source_workspace, has_claimant_dir=has_claimant)
            if getattr(args, "source_workspace", None)
            else ""
        )
        scope = f"create:native:{owner_target_id}"
        fp = IdempotencyLedger.fingerprint(
            {
                "owner_target_id": owner_target_id,
                "repo": args.repo,
                "head": args.head,
                "base": args.base,
                "title": args.title,
                "body": args.body,
                "body_file_sha256": body_file_hash,
                "allow_mentions": bool(getattr(args, "allow_mentions", False)),
                "draft": bool(args.draft),
                "claimant_dir": claimant_resolved,
                "source_workspace": anchored_ws,
                "expected_head": str(getattr(args, "expected_head", "") or ""),
                "config_sha256": config_sha256,
            }
        )
    else:
        scope = f"merge:native:{owner_target_id}:{args.number}"
        fp = IdempotencyLedger.fingerprint(
            {
                "owner_target_id": owner_target_id,
                "repo": args.repo,
                "number": args.number,
                "consent": bool(getattr(args, "consent", False)),
                "method": getattr(args, "method", "squash"),
                "method_explicit": bool(getattr(args, "method_explicit", False)),
                "auto": bool(getattr(args, "auto", False)),
                "delete_branch": bool(getattr(args, "delete_branch", False)),
                "claimant_dir": claimant_resolved,
                "config_sha256": config_sha256,
            }
        )
    return scope, fp, run_kwargs


def _is_native_confirmed_not_attempted(
    command: str, payload: Mapping[str, Any]
) -> bool:
    if payload.get("status") == "not-attempted":
        return True
    actions = payload.get("actions")
    if isinstance(actions, Mapping):
        act = actions.get(command)
        if isinstance(act, Mapping) and act.get("status") == "not-attempted":
            return True
    return False


def _reconcile_native_merge(
    args: argparse.Namespace, launch: list[str]
) -> ReconcileResult:
    if bool(getattr(args, "consent", False)):
        return (
            "uncertain",
            f"previous native merge --consent with --key {args.key!r} left an "
            "unconfirmed outcome; reconcile with native status before retrying",
        )
    from .native_command import run_command
    from .watch_provider import NATIVE_SNAPSHOT_TIMEOUT, fetch_snapshot

    try:
        snap = fetch_snapshot(
            args.repo,
            args.number,
            args.worktrees_command,
            prefix=launch,
            runner=lambda argv: run_command(argv, timeout=NATIVE_SNAPSHOT_TIMEOUT),
            config_file=getattr(args, "config", None),
        )
    except Exception as exc:
        return (
            "uncertain",
            f"previous native merge with --key {args.key!r} left an unconfirmed "
            f"outcome and snapshot reconciliation failed ({exc}); reconcile before retrying",
        )
    if snap.merged:
        return (
            "applied",
            {
                "repo": args.repo,
                "pr": args.number,
                "merged": True,
                "applied": True,
            },
        )
    if snap.pr_state == "open":
        return ("not_applied", None)
    return (
        "uncertain",
        f"PR {args.repo}#{args.number} is closed without merge after an unconfirmed "
        f"--key {args.key!r} attempt; reconcile before retrying",
    )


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
    scope, fp, _ = _validate_and_fingerprint_native(args, launch)
    ledger = IdempotencyLedger()
    if is_dry:
        ledger.lookup(scope, raw_key, fp)
        return mutate_fn(args, launch)
    reconcile_fn: ReconcileFn | None = (
        (lambda: _reconcile_native_merge(args, launch))
        if args.command == "merge"
        else None
    )
    token, replay = ledger.acquire_or_wait(scope, raw_key, fp, reconcile_fn=reconcile_fn)
    if replay is not None:
        return 0, replay
    try:
        ledger.mark_dispatched(scope, raw_key, token)
        code, payload = mutate_fn(args, launch)
    except Exception as exc:
        if "no author operation was attempted" in str(exc):
            ledger.release_not_attempted(scope, raw_key, token)
        else:
            ledger.mark_uncertain(scope, raw_key, token, str(exc))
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
    elif _is_native_confirmed_not_attempted(args.command, payload):
        ledger.release_not_attempted(scope, raw_key, token)
    else:
        ledger.mark_uncertain(
            scope,
            raw_key,
            token,
            str(payload.get("error") or f"native {args.command} exited {code}"),
        )
    return code, payload


_RECONCILE_CREATE_QUERY = (
    "query($owner: String!, $name: String!, $head: String!) { "
    "repository(owner: $owner, name: $name) { "
    "pullRequests(first: 10, headRefName: $head, states: [OPEN, MERGED], "
    "orderBy: {field: CREATED_AT, direction: DESC}) { "
    "nodes { number url title isDraft headRefName baseRefName state } } } }"
)


def reconcile_github_create(
    repo: str,
    head: str,
    base: str | None,
    *,
    worktree_id: str,
    claimant_dir: Path | None,
    journal_claim: Callable[..., str | None],
    raw_key: str,
) -> ReconcileResult:
    from . import __main__ as main_mod
    from .cli_convergence import record_created_pr_artifact
    from .github_contract import parse_repo_slug

    owner, name = parse_repo_slug(repo)
    gh_args = [
        "api",
        "graphql",
        "-F",
        f"owner={owner}",
        "-F",
        f"name={name}",
        "-F",
        f"head={head}",
        "-f",
        f"query={_RECONCILE_CREATE_QUERY}",
    ]
    try:
        payload = main_mod._run_agent_worktrees_gh(repo, gh_args, timeout=20.0)
        data = payload.get("data")
        repo_node = data.get("repository") if isinstance(data, Mapping) else None
        prs = repo_node.get("pullRequests") if isinstance(repo_node, Mapping) else None
        nodes = prs.get("nodes") if isinstance(prs, Mapping) else None
        if not isinstance(nodes, list):
            raise RuntimeError("missing pullRequests.nodes in reconciliation response")
    except Exception as exc:
        return (
            "uncertain",
            f"previous GitHub create with --key {raw_key!r} left an unconfirmed "
            f"outcome and reconciliation failed ({exc}); check PR status before retrying",
        )
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        if base is not None and str(node.get("baseRefName") or "") != base:
            continue
        num = int(node.get("number") or 0)
        url = str(node.get("url") or "")
        if num <= 0 or not url:
            continue
        claim_note = f"PR #{num} ({repo})"
        claim_err = (
            journal_claim(worktree_id, url, note=claim_note, claimant_dir=claimant_dir)
            if claimant_dir is not None
            else journal_claim(worktree_id, url, note=claim_note)
        )
        record_created_pr_artifact(repo, num, url)
        reconciled: dict[str, Any] = {
            "repo": repo,
            "number": num,
            "url": url,
            "head": str(node.get("headRefName") or head),
            "base": str(node.get("baseRefName") or base or ""),
            "title": str(node.get("title") or ""),
            "draft": bool(node.get("isDraft", False)),
            "claimed_by": worktree_id if claim_err is None else None,
            "created": True,
        }
        return ("applied", reconciled)
    return ("not_applied", None)


def reconcile_github_merge(
    repo: str,
    number: int,
    method: str,
    auto: bool,
    *,
    raw_key: str,
) -> ReconcileResult:
    from . import __main__ as main_mod

    try:
        status = main_mod._github_status(repo, number)
    except Exception as exc:
        return (
            "uncertain",
            f"previous GitHub merge with --key {raw_key!r} left an unconfirmed "
            f"outcome and reconciliation failed ({exc}); check PR status before retrying",
        )
    pr_state = str(status.get("state") or "").lower()
    if bool(status.get("merged")) or pr_state == "merged":
        return (
            "applied",
            {
                "repo": repo,
                "number": number,
                "merged": True,
                "method": method,
                "auto": auto,
                "message": f"reconciled merged PR {repo}#{number}",
            },
        )
    if pr_state == "open" and not auto:
        return ("not_applied", None)
    return (
        "uncertain",
        f"previous GitHub merge with --key {raw_key!r} left PR {repo}#{number} in "
        f"state {pr_state!r}; reconcile before retrying",
    )
