"""Persistent OS-locked SQLite-WAL idempotency ledger and live observer for ``agent-bridge``."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal, TextIO

BridgeReconcileResult = tuple[
    Literal["applied", "not_applied", "retry_via_receiver", "uncertain"],
    dict[str, Any] | str | None,
]

_LOCK_MUTEX = threading.Lock()
_ACTIVE_KEYS: set[str] = set()
_HELD_MUTEX = threading.Lock()
_HELD_LOCKS: dict[str, _ActiveBridgeLock] = {}

NON_ADMISSION_EXIT_CODES: frozenset[int] = frozenset({2, 3, 65, 69, 75})
NON_ADMISSION_OUTCOMES: frozenset[str] = frozenset(
    {
        "refused_invalid",
        "refused_busy",
        "refused_unavailable",
        "refused_conflict",
        "not_admitted",
    }
)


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


class _ActiveBridgeLock:
    """Process-scoped OS file lock held across an in-flight keyed ``send``."""

    def __init__(self, key_id: str, fd: int) -> None:
        self._key_id = key_id
        self._fd: int | None = fd

    @classmethod
    def acquire(cls, key_id: str, lock_file: Path) -> _ActiveBridgeLock:
        with _LOCK_MUTEX:
            if key_id in _ACTIVE_KEYS:
                raise OSError(f"bridge key {key_id} already active in process")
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
        return Path(durable) / "agent-bridge" / "cli-idempotency.sqlite3"
    agent_home = os.environ.get("AGENT_HOME", "").strip()
    if agent_home:
        return Path(agent_home) / ".agent-bridge" / "cli-idempotency.sqlite3"
    return Path.home() / ".copilot-extensions" / "agent-bridge" / "cli-idempotency.sqlite3"


class BridgeKeyLedger:
    """SQLite-WAL idempotency ledger for ``agent-bridge send --key <k>``."""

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
                CREATE TABLE IF NOT EXISTS bridge_key_receipts (
                    scope TEXT NOT NULL,
                    idem_key TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'completed',
                    owner_token TEXT NOT NULL DEFAULT '',
                    response_json TEXT NOT NULL,
                    recorded_at REAL NOT NULL,
                    admission_identity_json TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (scope, idem_key)
                )
                """
            )
            cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(bridge_key_receipts)").fetchall()
            }
            if "admission_identity_json" not in cols:
                conn.execute(
                    "ALTER TABLE bridge_key_receipts "
                    "ADD COLUMN admission_identity_json TEXT NOT NULL DEFAULT ''"
                )
        _tighten_sqlite_perms(self._db_path)

    def get_admission_identity(self, scope: str, idem_key: str) -> dict[str, Any] | None:
        clean_key = idem_key.strip()
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT admission_identity_json FROM bridge_key_receipts "
                "WHERE scope = ? AND idem_key = ?",
                (scope, clean_key),
            ).fetchone()
        if row is None or not row[0]:
            return None
        with contextlib.suppress(ValueError, TypeError):
            parsed = json.loads(str(row[0]))
            if isinstance(parsed, dict) and parsed:
                return parsed
        return None

    def record_admission_identity(
        self,
        scope: str,
        idem_key: str,
        token: str,
        identity: Mapping[str, Any],
    ) -> None:
        if not token or not identity:
            return
        serialized = json.dumps(dict(identity), sort_keys=True)
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE bridge_key_receipts "
                "SET admission_identity_json = ?, recorded_at = ? "
                "WHERE scope = ? AND idem_key = ? AND owner_token = ?",
                (serialized, time.time(), scope, idem_key.strip(), token),
            )
            conn.execute("COMMIT")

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
                "SELECT payload_sha256, state, response_json FROM bridge_key_receipts "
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
        return {**parsed, "replayed": True} if isinstance(parsed, dict) else None

    def acquire_or_wait(
        self,
        scope: str,
        idem_key: str,
        fp: str,
        *,
        reconcile_fn: Callable[[], BridgeReconcileResult] | None = None,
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
                active_lock = _ActiveBridgeLock.acquire(lock_id, lock_file)
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"concurrent send with --key {clean_key!r} is still in progress"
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
                            "FROM bridge_key_receipts WHERE scope = ? AND idem_key = ?",
                            (scope, clean_key),
                        ).fetchone()
                        if row is None:
                            token = uuid.uuid4().hex
                            conn.execute(
                                "INSERT INTO bridge_key_receipts "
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
                                return "", {**parsed, "replayed": True}
                        if state == "reserved":
                            token = uuid.uuid4().hex
                            conn.execute(
                                "UPDATE bridge_key_receipts "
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
                    outcome: BridgeReconcileResult = (
                        reconcile_fn()
                        if reconcile_fn is not None
                        else (
                            "uncertain",
                            f"previous send with --key {clean_key!r} left an unconfirmed outcome",
                        )
                    )
                    kind, info = outcome
                    if kind == "applied" and isinstance(info, dict):
                        serialized = json.dumps(info, sort_keys=True)
                        with contextlib.closing(self._connect()) as conn:
                            conn.execute("BEGIN IMMEDIATE")
                            conn.execute(
                                "UPDATE bridge_key_receipts "
                                "SET state = 'completed', owner_token = '', "
                                "response_json = ?, recorded_at = ? "
                                "WHERE scope = ? AND idem_key = ?",
                                (serialized, time.time(), scope, clean_key),
                            )
                            conn.execute("COMMIT")
                        active_lock.release()
                        return "", {**info, "replayed": True}
                    if kind in ("not_applied", "retry_via_receiver"):
                        token = uuid.uuid4().hex
                        clear_identity = kind == "not_applied"
                        with contextlib.closing(self._connect()) as conn:
                            conn.execute("BEGIN IMMEDIATE")
                            if clear_identity:
                                conn.execute(
                                    "UPDATE bridge_key_receipts "
                                    "SET state = 'reserved', owner_token = ?, "
                                    "response_json = '{}', admission_identity_json = '', "
                                    "recorded_at = ? WHERE scope = ? AND idem_key = ?",
                                    (token, time.time(), scope, clean_key),
                                )
                            else:
                                conn.execute(
                                    "UPDATE bridge_key_receipts "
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
                        else (
                            f"previous send with --key {clean_key!r} left an unconfirmed "
                            "outcome on an unkeyed target"
                        )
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
                "UPDATE bridge_key_receipts SET state = 'dispatched', recorded_at = ? "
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
                    "UPDATE bridge_key_receipts "
                    "SET state = 'completed', owner_token = '', response_json = ?, "
                    "recorded_at = ? WHERE scope = ? AND idem_key = ? AND owner_token = ?",
                    (serialized, time.time(), scope, idem_key.strip(), token),
                )
                if cur.rowcount != 1:
                    conn.execute("ROLLBACK")
                    raise RuntimeError("bridge idempotency reservation token is no longer valid")
                conn.execute("COMMIT")
        finally:
            self._drop_lock(token)

    def release_uncommitted(
        self,
        scope: str,
        idem_key: str,
        token: str,
        *,
        preserve_identity: bool = False,
    ) -> None:
        """Delete an uncommitted reservation (``reserved`` or ``dispatched``) on non-admission."""
        if not token:
            return
        try:
            with contextlib.closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                if preserve_identity:
                    conn.execute(
                        "UPDATE bridge_key_receipts "
                        "SET state = 'reserved', owner_token = '', response_json = '{}', "
                        "recorded_at = ? WHERE scope = ? AND idem_key = ? AND owner_token = ? "
                        "AND state IN ('reserved', 'dispatched')",
                        (time.time(), scope, idem_key.strip(), token),
                    )
                else:
                    conn.execute(
                        "DELETE FROM bridge_key_receipts "
                        "WHERE scope = ? AND idem_key = ? AND owner_token = ? "
                        "AND state IN ('reserved', 'dispatched')",
                        (scope, idem_key.strip(), token),
                    )
                conn.execute("COMMIT")
        finally:
            self._drop_lock(token)

    def release_not_attempted(self, scope: str, idem_key: str, token: str) -> None:
        self.release_uncommitted(scope, idem_key, token)

    def mark_uncertain(self, scope: str, idem_key: str, token: str, detail: str) -> None:
        if not token:
            return
        err_json = json.dumps({"error": detail}, sort_keys=True)
        try:
            with contextlib.closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE bridge_key_receipts "
                    "SET state = 'uncertain', owner_token = '', response_json = ?, "
                    "recorded_at = ? WHERE scope = ? AND idem_key = ? AND owner_token = ? "
                    "AND state != 'completed'",
                    (err_json, time.time(), scope, idem_key.strip(), token),
                )
                conn.execute("COMMIT")
        finally:
            self._drop_lock(token)

    @staticmethod
    def _drop_lock(token: str) -> None:
        with _HELD_MUTEX:
            held = _HELD_LOCKS.pop(token, None)
        if held is not None:
            held.release()


class LiveStdoutObserver(io.TextIOBase):
    """Pass-through stream forwarding live chunks immediately while retaining bounded JSON text."""

    def __init__(self, underlying: TextIO, *, max_capture_chars: int = 65536) -> None:
        self._underlying = underlying
        self._max_chars = max_capture_chars
        self._chunks: list[str] = []
        self._captured = 0
        self._overflowed = False

    def write(self, s: str) -> int:
        written = self._underlying.write(s)
        self._underlying.flush()
        if not self._overflowed and s:
            if self._captured + len(s) <= self._max_chars:
                self._chunks.append(s)
                self._captured += len(s)
            else:
                self._overflowed = True
                self._chunks.clear()
        return written

    def flush(self) -> None:
        self._underlying.flush()

    def isatty(self) -> bool:
        return bool(getattr(self._underlying, "isatty", lambda: False)())

    @property
    def buffer(self) -> Any:
        return getattr(self._underlying, "buffer", None)

    def parsed_json_dict(self) -> dict[str, Any] | None:
        if self._overflowed or not self._chunks:
            return None
        raw = "".join(self._chunks).strip()
        if not raw.startswith("{"):
            return None
        with contextlib.suppress(ValueError, TypeError):
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        return None
