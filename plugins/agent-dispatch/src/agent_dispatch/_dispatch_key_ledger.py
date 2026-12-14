"""Persistent OS-locked SQLite-WAL idempotency ledger and reconciliation for ``agent-dispatch``."""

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

HistoryLookupState = Literal["found", "absent", "truncated", "error"]
RequestMatchState = Literal["match", "mismatch", "unreadable"]

_LOCK_MUTEX = threading.Lock()
_ACTIVE_KEYS: set[str] = set()
_HELD_MUTEX = threading.Lock()
_HELD_LOCKS: dict[str, _ActiveKeyLock] = {}

_TERMINAL_STATUSES = "submitted,completed,abandoned,dead_letter"
_TERMINAL_SCAN_LIMIT = 500


def _lock_fd_nb(fd: int) -> None:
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


def _ensure_private_dir(path: Path) -> None:
    missing: list[Path] = []
    cur = path
    while not cur.exists():
        missing.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        for d in reversed(missing):
            with contextlib.suppress(OSError):
                os.chmod(d, 0o700)


def _tighten_sqlite_perms(db_path: Path) -> None:
    if sys.platform == "win32":
        return
    for candidate in (
        db_path,
        Path(f"{db_path}-wal"),
        Path(f"{db_path}-shm"),
    ):
        if candidate.exists():
            with contextlib.suppress(OSError):
                os.chmod(candidate, 0o600)


class _ActiveKeyLock:
    """Process-scoped OS file lock held across an in-flight ``--key`` create."""

    def __init__(self, key_id: str, fd: int) -> None:
        self._key_id = key_id
        self._fd: int | None = fd

    @classmethod
    def acquire(cls, key_id: str, lock_file: Path) -> _ActiveKeyLock:
        with _LOCK_MUTEX:
            if key_id in _ACTIVE_KEYS:
                raise OSError(f"dispatch key {key_id} already active in process")
            _ACTIVE_KEYS.add(key_id)
        fd: int | None = None
        try:
            _ensure_private_dir(lock_file.parent)
            fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
            _lock_fd_nb(fd)
            return cls(key_id, fd)
        except BaseException:
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
            with _LOCK_MUTEX:
                _ACTIVE_KEYS.discard(key_id)
            raise

    def release(self) -> None:
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            _unlock_fd(fd)
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)
            with _LOCK_MUTEX:
                _ACTIVE_KEYS.discard(self._key_id)


def _default_receipts_db_path() -> Path:
    durable = os.environ.get("COPILOT_EXTENSIONS_DURABLE_HOME", "").strip()
    if durable:
        return Path(durable) / "agent-dispatch" / "cli-idempotency.sqlite3"
    agent_home = os.environ.get("AGENT_HOME", "").strip()
    if agent_home:
        return Path(agent_home) / ".agent-dispatch" / "cli-idempotency.sqlite3"
    return Path.home() / ".copilot-extensions" / "agent-dispatch" / "cli-idempotency.sqlite3"


class DispatchKeyLedger:
    """SQLite-WAL idempotency ledger for ``agent-dispatch create --key <k>``."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = (db_path or _default_receipts_db_path()).resolve()
        self._locks_dir = self._db_path.parent / "key-locks"
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        _ensure_private_dir(self._db_path.parent)
        conn = sqlite3.connect(str(self._db_path), timeout=30.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        _tighten_sqlite_perms(self._db_path)
        return conn

    def _init_db(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dispatch_key_receipts (
                    scope TEXT NOT NULL,
                    idem_key TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'completed',
                    owner_token TEXT NOT NULL DEFAULT '',
                    response_json TEXT NOT NULL,
                    recorded_at REAL NOT NULL,
                    PRIMARY KEY (scope, idem_key)
                )
                """
            )
        _tighten_sqlite_perms(self._db_path)

    @staticmethod
    def fingerprint(params: Mapping[str, object]) -> str:
        raw = json.dumps(dict(params), sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def _lock_path(self, scope: str, clean_key: str) -> tuple[str, Path]:
        digest = hashlib.sha256(f"{scope}\0{clean_key}".encode()).hexdigest()[:32]
        return f"{self._db_path}:{digest}", self._locks_dir / f"{digest}.lock"

    def lookup(self, scope: str, idem_key: str, fp: str) -> dict[str, Any] | None:
        clean_key = idem_key.strip()
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT payload_sha256, state, response_json FROM dispatch_key_receipts "
                "WHERE scope = ? AND idem_key = ?",
                (scope, clean_key),
            ).fetchone()
        if row is None:
            return None
        stored_fp, state, raw_json = str(row[0]), str(row[1]), str(row[2])
        if stored_fp != fp:
            raise ValueError(
                f"idempotency --key {clean_key!r} was already used for {scope} "
                "with different parameters"
            )
        if state != "completed":
            return None
        parsed = json.loads(raw_json)
        return {**parsed, "created": False, "replayed": True} if isinstance(parsed, dict) else None

    def acquire_or_wait(
        self,
        scope: str,
        idem_key: str,
        fp: str,
        *,
        reconcile_fn: Callable[[], ReconcileResult] | None = None,
        wait_timeout: float = 30.0,
    ) -> tuple[str, dict[str, Any] | None]:
        clean_key = idem_key.strip()
        lock_id, lock_file = self._lock_path(scope, clean_key)
        deadline = time.monotonic() + wait_timeout
        while True:
            cached = self.lookup(scope, clean_key, fp)
            if cached is not None:
                return "", cached
            try:
                active_lock = _ActiveKeyLock.acquire(lock_id, lock_file)
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"concurrent create with --key {clean_key!r} is still in progress"
                    ) from None
                time.sleep(0.05)
                continue
            try:
                now = time.time()
                needs_reconcile = False
                with contextlib.closing(self._connect()) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        row = conn.execute(
                            "SELECT payload_sha256, state, response_json "
                            "FROM dispatch_key_receipts WHERE scope = ? AND idem_key = ?",
                            (scope, clean_key),
                        ).fetchone()
                        if row is None:
                            token = uuid.uuid4().hex
                            conn.execute(
                                "INSERT INTO dispatch_key_receipts "
                                "(scope, idem_key, payload_sha256, state, owner_token, "
                                "response_json, recorded_at) "
                                "VALUES (?, ?, ?, 'reserved', ?, '{}', ?)",
                                (scope, clean_key, fp, token, now),
                            )
                            conn.execute("COMMIT")
                            with _HELD_MUTEX:
                                _HELD_LOCKS[token] = active_lock
                            return token, None
                        stored_fp, state, raw_json = str(row[0]), str(row[1]), str(row[2])
                        if stored_fp != fp:
                            conn.execute("COMMIT")
                            active_lock.release()
                            raise ValueError(
                                f"idempotency --key {clean_key!r} was already used "
                                f"for {scope} with different parameters"
                            )
                        if state == "completed":
                            conn.execute("COMMIT")
                            active_lock.release()
                            parsed = json.loads(raw_json)
                            if isinstance(parsed, dict):
                                return "", {**parsed, "created": False, "replayed": True}
                        if state == "reserved":
                            token = uuid.uuid4().hex
                            conn.execute(
                                "UPDATE dispatch_key_receipts "
                                "SET owner_token = ?, recorded_at = ? "
                                "WHERE scope = ? AND idem_key = ? AND state = 'reserved'",
                                (token, now, scope, clean_key),
                            )
                            conn.execute("COMMIT")
                            with _HELD_MUTEX:
                                _HELD_LOCKS[token] = active_lock
                            return token, None
                        conn.execute("COMMIT")
                        needs_reconcile = True
                    except Exception:
                        with contextlib.suppress(sqlite3.Error):
                            conn.execute("ROLLBACK")
                        raise

                if needs_reconcile:
                    outcome: ReconcileResult = (
                        reconcile_fn()
                        if reconcile_fn is not None
                        else ("uncertain", "previous --key outcome is unconfirmed")
                    )
                    kind, info = outcome
                    if kind == "applied" and isinstance(info, dict):
                        serialized = json.dumps(info, sort_keys=True)
                        with contextlib.closing(self._connect()) as conn:
                            conn.execute("BEGIN IMMEDIATE")
                            conn.execute(
                                "UPDATE dispatch_key_receipts "
                                "SET state = 'completed', owner_token = '', "
                                "response_json = ?, recorded_at = ? "
                                "WHERE scope = ? AND idem_key = ?",
                                (serialized, time.time(), scope, clean_key),
                            )
                            conn.execute("COMMIT")
                        active_lock.release()
                        return "", {**info, "created": False, "replayed": True}
                    if kind == "not_applied":
                        token = uuid.uuid4().hex
                        with contextlib.closing(self._connect()) as conn:
                            conn.execute("BEGIN IMMEDIATE")
                            conn.execute(
                                "UPDATE dispatch_key_receipts "
                                "SET state = 'reserved', owner_token = ?, "
                                "response_json = '{}', recorded_at = ? "
                                "WHERE scope = ? AND idem_key = ?",
                                (token, time.time(), scope, clean_key),
                            )
                            conn.execute("COMMIT")
                        with _HELD_MUTEX:
                            _HELD_LOCKS[token] = active_lock
                        return token, None
                    active_lock.release()
                    raise RuntimeError(
                        str(info)
                        if isinstance(info, str) and info
                        else f"previous --key {clean_key!r} attempt left an unconfirmed outcome"
                    )
            except BaseException:
                with _HELD_MUTEX:
                    unassigned = active_lock not in _HELD_LOCKS.values()
                if unassigned:
                    active_lock.release()
                raise

    def mark_dispatched(self, scope: str, idem_key: str, token: str) -> None:
        if not token:
            return
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE dispatch_key_receipts SET state = 'dispatched', recorded_at = ? "
                "WHERE scope = ? AND idem_key = ? AND owner_token = ?",
                (time.time(), scope, idem_key.strip(), token),
            )
            conn.execute("COMMIT")

    def complete(self, scope: str, idem_key: str, token: str, response: Mapping[str, Any]) -> None:
        if not token:
            return
        serialized = json.dumps(dict(response), sort_keys=True)
        try:
            with contextlib.closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE dispatch_key_receipts "
                    "SET state = 'completed', owner_token = '', response_json = ?, "
                    "recorded_at = ? WHERE scope = ? AND idem_key = ? AND owner_token = ?",
                    (serialized, time.time(), scope, idem_key.strip(), token),
                )
                if cur.rowcount != 1:
                    conn.execute("ROLLBACK")
                    raise RuntimeError("dispatch idempotency reservation token is no longer valid")
                conn.execute("COMMIT")
        finally:
            self._drop_lock(token)

    def mark_uncertain(self, scope: str, idem_key: str, token: str, detail: str) -> None:
        if not token:
            return
        err_json = json.dumps({"error": detail}, sort_keys=True)
        try:
            with contextlib.closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE dispatch_key_receipts "
                    "SET state = 'uncertain', owner_token = '', response_json = ?, "
                    "recorded_at = ? WHERE scope = ? AND idem_key = ? AND owner_token = ? "
                    "AND state != 'completed'",
                    (err_json, time.time(), scope, idem_key.strip(), token),
                )
                conn.execute("COMMIT")
        finally:
            self._drop_lock(token)

    def release_uncommitted(self, scope: str, idem_key: str, token: str) -> None:
        if not token:
            return
        try:
            with contextlib.closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "DELETE FROM dispatch_key_receipts "
                    "WHERE scope = ? AND idem_key = ? AND owner_token = ? "
                    "AND state IN ('reserved', 'dispatched')",
                    (scope, idem_key.strip(), token),
                )
                conn.execute("COMMIT")
        finally:
            self._drop_lock(token)

    def release_not_attempted(self, scope: str, idem_key: str, token: str) -> None:
        self.release_uncommitted(scope, idem_key, token)

    @staticmethod
    def _drop_lock(token: str) -> None:
        with _HELD_MUTEX:
            held = _HELD_LOCKS.pop(token, None)
        if held is not None:
            held.release()


def lookup_historical_or_live_dedup(
    client: Any,
    clean_key: str,
    *,
    repo: str,
    title_hint: str | None = None,
) -> tuple[HistoryLookupState, dict[str, Any] | None]:
    """Locate any live or terminal task matching ``(repo, clean_key)``.

    Prefers the coordinator's exact all-state ``/tasks/dedup-history`` endpoint,
    falling back to ``lookup_dedup`` + terminal scan on older coordinators and
    reporting ``truncated`` or ``error`` rather than treating incomplete reads as absence.
    """
    hist_fn = getattr(client, "lookup_dedup_history", None)
    if callable(hist_fn):
        try:
            hist_rows = hist_fn(clean_key, repo=repo)
        except Exception:
            return "error", None
        if isinstance(hist_rows, list):
            if not hist_rows:
                return "absent", None
            first_h = hist_rows[0]
            get_fn = getattr(client, "get", None)
            if (
                callable(get_fn)
                and isinstance(first_h, Mapping)
                and first_h.get("id")
                and (
                    "prompt" not in first_h
                    or (first_h.get("status") == "queued" and "spawn_reservation" not in first_h)
                )
            ):
                with contextlib.suppress(Exception):
                    fetched = get_fn(str(first_h["id"]))
                    if isinstance(fetched, dict):
                        return "found", fetched
            return ("found", dict(first_h)) if isinstance(first_h, Mapping) else ("error", None)

    http = getattr(client, "_http", None)
    unwrap = getattr(client, "_unwrap", None)
    if http is not None and callable(unwrap):
        try:
            resp = http.get("/tasks/dedup-history", params={"repo": repo, "dedup_key": clean_key})
            if getattr(resp, "status_code", 0) != 404:
                rows_all = unwrap(resp)
                if isinstance(rows_all, list):
                    if not rows_all:
                        return "absent", None
                    first_all = rows_all[0]
                    get_fn = getattr(client, "get", None)
                    if (
                        callable(get_fn)
                        and isinstance(first_all, Mapping)
                        and first_all.get("id")
                        and (
                            "prompt" not in first_all
                            or (
                                first_all.get("status") == "queued"
                                and "spawn_reservation" not in first_all
                            )
                        )
                    ):
                        with contextlib.suppress(Exception):
                            fetched = get_fn(str(first_all["id"]))
                            if isinstance(fetched, dict):
                                return "found", fetched
                    return (
                        ("found", dict(first_all))
                        if isinstance(first_all, Mapping)
                        else ("error", None)
                    )
        except Exception:
            return "error", None

    try:
        live_rows = client.lookup_dedup(clean_key, repo=repo)
    except Exception:
        return "error", None
    if live_rows:
        first = live_rows[0]
        get_fn = getattr(client, "get", None)
        if callable(get_fn) and first.get("id") and "prompt" not in first:
            with contextlib.suppress(Exception):
                fetched = get_fn(str(first["id"]))
                if isinstance(fetched, dict):
                    return "found", fetched
        return "found", dict(first)

    list_fn = getattr(client, "list", None)
    if not callable(list_fn):
        return "absent", None

    try:
        terminal_rows = list_fn(
            repo=repo,
            status=_TERMINAL_STATUSES,
            category="all",
            limit=_TERMINAL_SCAN_LIMIT,
        )
    except Exception:
        try:
            terminal_rows = list_fn(
                repo=repo, status=_TERMINAL_STATUSES, limit=_TERMINAL_SCAN_LIMIT
            )
        except Exception:
            return "error", None

    if isinstance(terminal_rows, list):
        for row in terminal_rows:
            if isinstance(row, Mapping) and row.get("dedup_key") == clean_key:
                get_fn = getattr(client, "get", None)
                if callable(get_fn) and row.get("id") and "prompt" not in row:
                    with contextlib.suppress(Exception):
                        fetched = get_fn(str(row["id"]))
                        if isinstance(fetched, dict):
                            return "found", fetched
                return "found", dict(row)
        if len(terminal_rows) < _TERMINAL_SCAN_LIMIT:
            return "absent", None

    find_fn = getattr(client, "find", None)
    if title_hint and callable(find_fn):
        try:
            matched = find_fn(title_hint, repo=repo, category="all", limit=_TERMINAL_SCAN_LIMIT)
        except Exception:
            return "error", None
        if isinstance(matched, list):
            for row in matched:
                if isinstance(row, Mapping) and row.get("dedup_key") == clean_key:
                    return "found", dict(row)
    return "truncated", None


def canonicalize_selector_list(values: list[str] | tuple[str, ...] | None) -> list[str]:
    """Apply coordinator ``repo:`` remote canonicalization to selector tokens."""
    from .identity import canonicalize_remote

    out: list[str] = []
    for tok in values or ():
        if not isinstance(tok, str):
            continue
        if tok.startswith("repo:"):
            canon = canonicalize_remote(tok.removeprefix("repo:"))
            if canon:
                out.append(f"repo:{canon}")
                continue
        out.append(tok)
    return out


def canonicalize_exclusive_key(raw: object) -> str | None:
    if raw is None:
        return None
    cleaned = str(raw).strip()
    return cleaned or None


def _compare_creation_mode(
    existing: Mapping[str, Any],
    req: Mapping[str, Any],
    *,
    client: Any = None,
) -> RequestMatchState:
    del client
    req_proposed = bool(req.get("proposed", False))
    req_claim = bool(req.get("claim", False))
    req_claim_as = req.get("claim_as") or None
    req_supersede = bool(req.get("supersede_exclusive_key", False))
    req_spawn = bool(req.get("spawn", False))

    ci = existing.get("creation_intent")
    if not isinstance(ci, Mapping):
        if str(existing.get("status") or "") == "proposed" and not req_proposed:
            return "mismatch"
        return "unreadable"

    if bool(ci.get("proposed", False)) != req_proposed:
        return "mismatch"
    if bool(ci.get("claim", False)) != req_claim:
        return "mismatch"
    if (ci.get("claim_as") or None) != req_claim_as:
        return "mismatch"
    if bool(ci.get("supersede_exclusive_key", False)) != req_supersede:
        return "mismatch"
    if bool(ci.get("spawn", False)) != req_spawn:
        return "mismatch"
    if (ci.get("spawn_config") or None) != (req.get("spawn_config") or None):
        return "mismatch"
    stored_fp = ci.get("request_fingerprint")
    if isinstance(stored_fp, str) and stored_fp:
        if stored_fp != DispatchKeyLedger.fingerprint(req):
            return "mismatch"
    return "match"


def bind_existing_keyed_task(
    client: Any,
    *,
    repo: str,
    idem_key: str,
    task_id: str,
    request_fingerprint: str,
) -> dict[str, Any] | None:
    """Atomically register an adopted existing task in coordinator ``keyed_create_requests``."""
    bind_fn = getattr(client, "bind_keyed_create", None)
    if callable(bind_fn):
        res = bind_fn(
            repo=repo,
            dedup_key=idem_key,
            task_id=task_id,
            request_fingerprint=request_fingerprint,
        )
        return dict(res) if isinstance(res, Mapping) else None
    http = getattr(client, "_http", None)
    unwrap = getattr(client, "_unwrap", None)
    if http is None or not callable(unwrap):
        return None
    resp = http.post(
        "/tasks/keyed-bind",
        json={
            "repo": repo,
            "dedup_key": idem_key,
            "task_id": task_id,
            "request_fingerprint": request_fingerprint,
        },
    )
    bound = unwrap(resp)
    return dict(bound) if isinstance(bound, Mapping) else None


def compare_normalized_create_request(
    existing: Mapping[str, Any],
    req: Mapping[str, Any],
    *,
    client: Any = None,
) -> RequestMatchState:
    """Compare an existing task against ``req``, honoring stored ``request_fingerprint`` first."""
    ci = existing.get("creation_intent")
    if isinstance(ci, Mapping):
        stored_fp = ci.get("request_fingerprint")
        if isinstance(stored_fp, str) and stored_fp:
            return "match" if stored_fp == DispatchKeyLedger.fingerprint(req) else "mismatch"
    mode_cmp = _compare_creation_mode(existing, req, client=client)
    if mode_cmp != "match":
        return mode_cmp
    if str(existing.get("title") or "") != str(req.get("title") or ""):
        return "mismatch"
    if str(existing.get("prompt") or "") != str(req.get("prompt") or ""):
        return "mismatch"
    if str(existing.get("category") or "work") != str(req.get("category") or "work"):
        return "mismatch"
    if str(existing.get("execution_mode") or "legacy") != str(
        req.get("execution_mode") or "legacy"
    ):
        return "mismatch"
    for sel_field in ("requires", "excludes"):
        ex_sel = canonicalize_selector_list(list(existing.get(sel_field) or []))
        req_sel = canonicalize_selector_list(list(req.get(sel_field) or []))
        if ex_sel != req_sel:
            return "mismatch"
    if list(existing.get("labels") or []) != list(req.get("labels") or []):
        return "mismatch"
    if dict(existing.get("affinity") or {}) != dict(req.get("affinity") or {}):
        return "mismatch"
    if canonicalize_exclusive_key(existing.get("exclusive_key")) != canonicalize_exclusive_key(
        req.get("exclusive_key")
    ):
        return "mismatch"
    for opt_field in (
        "target_machine",
        "target_worktree",
        "target_repo",
        "source",
        "origin_ref",
        "evaluator_ref",
        "standing_parent_id",
        "goal",
        "done_criteria",
    ):
        if (existing.get(opt_field) or None) != (req.get(opt_field) or None):
            return "mismatch"
    if bool(existing.get("require_verification", False)) != bool(
        req.get("require_verification", False)
    ):
        return "mismatch"
    ex_nb = float(existing.get("not_before") or 0.0)
    req_nb = float(req.get("not_before") or 0.0)
    if abs(ex_nb - req_nb) > 1e-6:
        return "mismatch"

    ex_ref = existing.get("payload_ref") or None
    req_ref = req.get("payload_ref") or None
    req_inline = req.get("payload_inline")
    spilled_inline = (
        req_ref is None
        and isinstance(req_inline, str)
        and isinstance(ex_ref, str)
        and ex_ref.startswith("blob:")
    )
    if not spilled_inline and ex_ref != req_ref:
        return "mismatch"

    has_payload = bool(
        existing.get("has_payload")
        or existing.get("payload_inline") is not None
        or (req_ref is None and isinstance(ex_ref, str) and ex_ref.startswith("blob:"))
    )
    if req_inline is None:
        return "mismatch" if has_payload else "match"
    if "payload_inline" in existing and existing.get("payload_inline") is not None:
        return "match" if str(existing.get("payload_inline")) == str(req_inline) else "mismatch"
    if spilled_inline and isinstance(ex_ref, str):
        expected_blob = "blob:" + hashlib.sha256(str(req_inline).encode("utf-8")).hexdigest()
        if ex_ref != expected_blob:
            return "mismatch"
    if not has_payload:
        return "mismatch"
    payload_fn = getattr(client, "payload", None)
    if not callable(payload_fn) or not existing.get("id"):
        return "unreadable"
    try:
        fetched_payload = payload_fn(str(existing["id"]))
    except Exception:
        return "unreadable"
    if not isinstance(fetched_payload, Mapping) or "payload" not in fetched_payload:
        return "unreadable"
    return "match" if str(fetched_payload.get("payload") or "") == str(req_inline) else "mismatch"


def matches_normalized_create_request(
    existing: Mapping[str, Any],
    req: Mapping[str, Any],
    *,
    client: Any = None,
) -> bool:
    return compare_normalized_create_request(existing, req, client=client) == "match"


def prepare_normalized_create_request(
    args: argparse.Namespace,
    core: Any,
    repo: str,
) -> tuple[dict[str, object] | None, int]:
    """Validate and normalize all creation inputs into one canonical request dictionary."""
    if getattr(args, "execution_mode", "legacy") == "coordination" and getattr(
        args, "spawn", False
    ):
        print("agent-dispatch create: coordination tasks cannot use --spawn", file=sys.stderr)
        return None, 2
    from . import remote_dispatch

    if remote_dispatch.is_cross_machine(args):
        print(
            "agent-dispatch create: --key is not supported with cross-machine --spawn; "
            "enqueue with --target-machine without --spawn or run on the target coordinator",
            file=sys.stderr,
        )
        return None, 2

    payload_inline = getattr(args, "payload_inline", None)
    producer_capability = getattr(args, "producer_capability", None)
    if getattr(args, "remote_create_envelope", None):
        if getattr(args, "payload_file", None) or payload_inline is not None:
            print(
                "agent-dispatch create: --remote-create-envelope cannot be "
                "combined with --payload-file/--payload-inline",
                file=sys.stderr,
            )
            return None, 2
        try:
            envelope = json.loads(core._read_payload_file(args.remote_create_envelope))
        except (OSError, ValueError) as exc:
            print(f"agent-dispatch create: invalid remote create envelope: {exc}", file=sys.stderr)
            return None, 2
        if (
            not isinstance(envelope, dict)
            or set(envelope) != {"payload", "producer_capability"}
            or (envelope["payload"] is not None and not isinstance(envelope["payload"], str))
            or not isinstance(envelope["producer_capability"], str)
            or not envelope["producer_capability"]
        ):
            print(
                "agent-dispatch create: remote create envelope must contain "
                "exactly payload (string or null) and producer_capability (non-empty string)",
                file=sys.stderr,
            )
            return None, 2
        payload_inline = envelope["payload"]
        producer_capability = envelope["producer_capability"]
        args.payload_inline = payload_inline
        args.producer_capability = producer_capability
        args.remote_create_envelope = None
    elif getattr(args, "payload_file", None):
        payload_inline = core._read_payload_file(args.payload_file)
        args.payload_inline = payload_inline
        args.payload_file = None

    claim_as: str | None = None
    if getattr(args, "claim", False):
        claim_as = core._owner_from_identity(args)
        if claim_as is None:
            print(
                "agent-dispatch create --claim: could not resolve this worktree's "
                "identity to claim as; run inside a worktree or pass --machine/--worktree.",
                file=sys.stderr,
            )
            return None, 2

    labels = list(getattr(args, "label", None) or [])
    if getattr(args, "criteria_json", None):
        try:
            criteria = json.loads(args.criteria_json)
        except ValueError as exc:
            print(
                f"agent-dispatch create: --criteria-json must be valid JSON: {exc}",
                file=sys.stderr,
            )
            return None, 2
        if not isinstance(criteria, list) or any(
            not isinstance(item, str) or not item for item in criteria
        ):
            print(
                "agent-dispatch create: --criteria-json must be a JSON array of non-empty strings",
                file=sys.stderr,
            )
            return None, 2
        labels.extend(criteria)

    parse_aff = getattr(core, "_parse_affinity", None)
    affinity = (
        parse_aff(getattr(args, "affinity", None))
        if callable(parse_aff)
        else list(getattr(args, "affinity", None) or [])
    )
    norm_exclusive = canonicalize_exclusive_key(getattr(args, "exclusive_key", None))
    if getattr(args, "supersede_exclusive_key", False) and norm_exclusive is None:
        print(
            "agent-dispatch create: --supersede-exclusive-key requires non-empty --exclusive-key",
            file=sys.stderr,
        )
        return None, 2

    spawn_enabled = bool(getattr(args, "spawn", False) and not getattr(args, "proposed", False))
    spawn_config: dict[str, object] | None = (
        {
            "backend": str(getattr(args, "spawn_backend", None) or "bridge"),
            "agent": str(getattr(args, "spawn_agent", None) or "task-worker"),
            "charter": getattr(args, "spawn_charter", None) or None,
        }
        if spawn_enabled
        else None
    )
    normalized: dict[str, object] = {
        "repo": repo,
        "title": getattr(args, "title", None),
        "prompt": getattr(args, "prompt", None),
        "category": getattr(args, "category", "work") or "work",
        "execution_mode": getattr(args, "execution_mode", "legacy") or "legacy",
        "proposed": bool(getattr(args, "proposed", False)),
        "requires": canonicalize_selector_list(list(getattr(args, "require", None) or [])),
        "excludes": canonicalize_selector_list(list(getattr(args, "exclude", None) or [])),
        "affinity": affinity,
        "labels": labels,
        "payload_ref": getattr(args, "payload_ref", None),
        "payload_inline": payload_inline,
        "target_machine": getattr(args, "target_machine", None),
        "target_worktree": getattr(args, "target_worktree", None),
        "target_repo": getattr(args, "target_repo", None),
        "exclusive_key": norm_exclusive,
        "supersede_exclusive_key": bool(getattr(args, "supersede_exclusive_key", False)),
        "source": getattr(args, "source", None),
        "origin_ref": getattr(args, "origin_ref", None),
        "evaluator_ref": getattr(args, "evaluator_ref", None),
        "require_verification": bool(getattr(args, "require_verification", False)),
        "standing_parent_id": getattr(args, "standing_parent", None),
        "producer_id": getattr(args, "producer_id", None),
        "producer_generation": getattr(args, "producer_generation", None),
        "producer_capability": producer_capability,
        "producer_request_id": getattr(args, "producer_request_id", None),
        "goal": getattr(args, "goal", None),
        "done_criteria": getattr(args, "done_criteria", None),
        "not_before": float(getattr(args, "not_before", None) or 0.0),
        "claim": bool(getattr(args, "claim", False)),
        "claim_as": claim_as,
        "spawn": spawn_enabled,
        "spawn_config": spawn_config,
    }
    return normalized, 0
