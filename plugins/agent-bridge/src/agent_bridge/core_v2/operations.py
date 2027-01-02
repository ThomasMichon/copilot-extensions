"""Caller-keyed idempotent operation store and in-process duplicate convergence.

Supports the simplified agent-bridge internal core: mutating operations
(create/ensure, prompt submit, resume, stop) carry a caller-supplied
``dedup_key`` scoped to a target or session. Matching retries return the
existing outcome, concurrent identical requests converge on one execution,
and reusing a key with a different command or payload fails explicitly.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, TypeVar

from .store_identity import owner_read_blocks

_T = TypeVar("_T")
OPERATION_RETIREMENT_SELECT = (
    "SELECT 1 FROM v2_operations INDEXED BY idx_v2_end_stop_witness "
    "WHERE kind='end-stop' AND status='pending' AND result_json IS NOT NULL LIMIT 1"
)


class OperationStatus(str, Enum):
    """Lifecycle state of a keyed operation record."""

    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class OperationConflictError(ValueError):
    """Raised when an existing dedup key is reused with a different kind or payload."""

    def __init__(self, *, scope: str, dedup_key: str, existing_kind: str, requested_kind: str) -> None:
        self.scope = scope
        self.dedup_key = dedup_key
        self.existing_kind = existing_kind
        self.requested_kind = requested_kind
        super().__init__(
            f"Operation dedup_key {dedup_key!r} in scope {scope!r} already exists "
            f"with incompatible kind/payload (existing={existing_kind!r}, requested={requested_kind!r})."
        )


@dataclass(frozen=True)
class OperationRecord:
    """Durable record for one caller-keyed operation."""

    scope: str
    dedup_key: str
    kind: str
    payload_hash: str
    status: OperationStatus
    result: dict[str, Any] | None
    error: str | None
    created_at: float
    updated_at: float


@dataclass(frozen=True)
class AcquireResult:
    """Outcome of attempting to acquire execution rights for a dedup key."""

    acquired: bool
    record: OperationRecord


@dataclass(frozen=True)
class ExecuteResult:
    """Outcome of executing or converging on an async keyed operation."""

    executed: bool
    record: OperationRecord


def payload_hash(payload: Any) -> str:
    """Return a deterministic SHA-256 hex digest for a JSON-serializable payload."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def end_binding_scope(operation_scope: str) -> str:
    return f"end-target:{operation_scope}"


def _require_non_empty(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _row_to_record(row: sqlite3.Row) -> OperationRecord:
    raw_result = row["result_json"]
    parsed_result: dict[str, Any] | None = None
    if raw_result is not None:
        loaded = json.loads(raw_result)
        if isinstance(loaded, dict):
            parsed_result = loaded
        elif row["kind"] == "end-stop":
            raise ValueError("Malformed exact-end receipt")
    return OperationRecord(
        scope=str(row["scope"]),
        dedup_key=str(row["dedup_key"]),
        kind=str(row["kind"]),
        payload_hash=str(row["payload_hash"]),
        status=OperationStatus(str(row["status"])),
        result=parsed_result,
        error=str(row["error"]) if row["error"] is not None else None,
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


class OperationStore:
    """Thread-safe SQLite store for `(scope, dedup_key)` idempotency records."""

    _SCHEMA_SQL = """
    CREATE TABLE IF NOT EXISTS v2_operations (
        scope TEXT NOT NULL,
        dedup_key TEXT NOT NULL,
        kind TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        status TEXT NOT NULL,
        result_json TEXT,
        error TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (scope, dedup_key)
    );
    CREATE INDEX IF NOT EXISTS idx_v2_operations_updated_at
        ON v2_operations (updated_at);
    CREATE INDEX IF NOT EXISTS idx_v2_end_stop_witness
        ON v2_operations (scope, status, payload_hash, dedup_key)
        WHERE kind = 'end-stop' AND result_json IS NOT NULL;
    CREATE TABLE IF NOT EXISTS v2_reattach_admission (
        scope TEXT PRIMARY KEY NOT NULL,
        owner TEXT NOT NULL,
        birth_json TEXT NOT NULL
    );
    """

    def __init__(self, db_path: Path | str, *, busy_timeout_ms: int = 5000) -> None:
        from .store_identity import ensure_store_identity, verify_open_store

        self.end_writer_route: Path | None = None
        self.end_writer_port: int | None = None
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._finished_reattach: dict[str, set[str]] = {}
        identity = ensure_store_identity(self._db_path)
        self._conn = sqlite3.connect(
            str(self._db_path),
            timeout=busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._conn.executescript(self._SCHEMA_SQL)
        self.owner_store_identity = verify_open_store(identity, self._db_path)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> OperationStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def acquire(
        self,
        *,
        scope: str,
        dedup_key: str,
        kind: str,
        payload: Any = None,
        retry_failed: bool = False,
        now: float | None = None,
    ) -> AcquireResult:
        """Atomically claim a new `(scope, dedup_key)` or return the existing record.

        Raises ``OperationConflictError`` if the key exists with a different
        ``kind`` or ``payload``. When ``retry_failed`` is true and the stored
        record is ``FAILED``, it transitions back to ``PENDING`` and is acquired.
        """
        _require_non_empty("scope", scope)
        _require_non_empty("dedup_key", dedup_key)
        _require_non_empty("kind", kind)
        digest = payload_hash(payload)
        ts = time.time() if now is None else float(now)

        with self._end_transaction(require_writer=kind == "end-stop", full_sync=False):
            try:
                if kind == "stop" and self._conn.execute(
                    "SELECT 1 FROM v2_operations WHERE scope=? AND dedup_key=? AND kind='end-target'",
                    (end_binding_scope(scope), dedup_key),
                ).fetchone() is not None:
                    raise OperationConflictError(
                        scope=scope, dedup_key=dedup_key, existing_kind="end-stop", requested_kind=kind,
                    )
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO v2_operations
                        (scope, dedup_key, kind, payload_hash, status, result_json, error, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, ?)
                    """,
                    (scope, dedup_key, kind, digest, OperationStatus.PENDING.value, ts, ts),
                )
                if cur.rowcount == 1:
                    self._conn.execute("COMMIT")
                    return AcquireResult(
                        acquired=True,
                        record=OperationRecord(
                            scope=scope,
                            dedup_key=dedup_key,
                            kind=kind,
                            payload_hash=digest,
                            status=OperationStatus.PENDING,
                            result=None,
                            error=None,
                            created_at=ts,
                            updated_at=ts,
                        ),
                    )

                row = self._conn.execute(
                    "SELECT * FROM v2_operations WHERE scope = ? AND dedup_key = ?",
                    (scope, dedup_key),
                ).fetchone()
                if row is None:  # pragma: no cover - guarded by BEGIN IMMEDIATE
                    raise RuntimeError("Operation row vanished inside transaction")
                existing = _row_to_record(row)
                if existing.kind != kind or existing.payload_hash != digest:
                    self._conn.execute("ROLLBACK")
                    raise OperationConflictError(
                        scope=scope,
                        dedup_key=dedup_key,
                        existing_kind=existing.kind,
                        requested_kind=kind,
                    )

                if retry_failed and existing.status is OperationStatus.FAILED:
                    self._conn.execute(
                        """
                        UPDATE v2_operations
                        SET status = ?, result_json = NULL, error = NULL, updated_at = ?
                        WHERE scope = ? AND dedup_key = ?
                        """,
                        (OperationStatus.PENDING.value, ts, scope, dedup_key),
                    )
                    self._conn.execute("COMMIT")
                    return AcquireResult(
                        acquired=True,
                        record=OperationRecord(
                            scope=existing.scope,
                            dedup_key=existing.dedup_key,
                            kind=existing.kind,
                            payload_hash=existing.payload_hash,
                            status=OperationStatus.PENDING,
                            result=None,
                            error=None,
                            created_at=existing.created_at,
                            updated_at=ts,
                        ),
                    )

                self._conn.execute("COMMIT")
                return AcquireResult(acquired=False, record=existing)
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def bind_end_target(self, *, scope: str, dedup_key: str, target: dict[str, Any]) -> OperationRecord:
        """Publish an immutable target and completed binding in one transaction."""
        kind, digest, ts = "end-target", payload_hash(target), time.time()
        _require_non_empty("scope", scope)
        _require_non_empty("dedup_key", dedup_key)
        operation_scope = scope.removeprefix("end-target:")
        if not operation_scope or operation_scope == scope:
            raise ValueError("End binding requires an end-target scope")
        with self._end_transaction(require_writer=True):
            try:
                previous = self._conn.execute(
                    "SELECT kind FROM v2_operations WHERE scope=? AND dedup_key=?", (operation_scope, dedup_key),
                ).fetchone()
                if previous is not None and previous[0] != "end-stop":
                    raise OperationConflictError(
                        scope=operation_scope, dedup_key=dedup_key, existing_kind=str(previous[0]), requested_kind="end-stop",
                    )
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO v2_operations
                        (scope, dedup_key, kind, payload_hash, status, result_json, error, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 'succeeded', ?, NULL, ?, ?)
                    """,
                    (scope, dedup_key, kind, digest, json.dumps(target), ts, ts),
                )
                row = self._conn.execute(
                    "SELECT * FROM v2_operations WHERE scope=? AND dedup_key=?", (scope, dedup_key),
                ).fetchone()
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
        if row is None:
            raise RuntimeError("End target binding vanished")
        return _row_to_record(row)

    def complete(
        self,
        *,
        scope: str,
        dedup_key: str,
        result: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> OperationRecord:
        """Mark an existing operation record as succeeded."""
        ts = time.time() if now is None else float(now)
        encoded = json.dumps(result, sort_keys=True, separators=(",", ":")) if result is not None else None
        return self._transition(
            scope=scope,
            dedup_key=dedup_key,
            status=OperationStatus.SUCCEEDED,
            result_json=encoded,
            error=None,
            ts=ts,
        )

    @contextmanager
    def _full_sync_end_write(self) -> Iterator[None]:
        with self._lock:
            previous_sync = int(self._conn.execute("PRAGMA synchronous").fetchone()[0])
            self._conn.execute("PRAGMA synchronous=FULL")
            try:
                yield
            finally:
                self._conn.execute(f"PRAGMA synchronous={previous_sync:d}")

    def end_writer_admission(self) -> AbstractContextManager[None]:
        from agent_bridge.db_end_retirement import exact_end_writer_admission

        return exact_end_writer_admission(self.end_writer_route, expected_port=self.end_writer_port)

    @contextmanager
    def _end_transaction(self, *, require_writer: bool, full_sync: bool = True) -> Iterator[None]:
        with (self._full_sync_end_write() if full_sync else self._lock), ExitStack() as guard:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if require_writer:
                    guard.enter_context(self.end_writer_admission())
                yield
                if self._conn.in_transaction:
                    self._conn.commit()
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise

    def _write_end_result(
        self, sql: str, args: tuple[Any, ...], *, require_writer: bool = False, route_guard_held: bool = False,
    ) -> bool:
        if require_writer:
            with self._end_transaction(require_writer=True):
                return self._conn.execute(sql, args).rowcount == 1
        if route_guard_held:
            if not self._lock.acquire(blocking=False):
                raise sqlite3.OperationalError("retirement store is busy")
            try:
                timeout = int(self._conn.execute("PRAGMA busy_timeout").fetchone()[0])
                self._conn.execute("PRAGMA busy_timeout=0")
                try:
                    with self._full_sync_end_write():
                        return self._conn.execute(sql, args).rowcount == 1
                finally:
                    self._conn.execute(f"PRAGMA busy_timeout={timeout}")
            finally:
                self._lock.release()
        with self._full_sync_end_write():
            return self._conn.execute(sql, args).rowcount == 1

    def reserve_end_preparation(
        self, *, scope: str, alternate: str, dedup_key: str, owner: str,
        birth: dict[str, object] | None = None, absence_only: bool = False,
    ) -> bool:
        """One process and key own exact-stop preparation for a session."""
        for candidate in (scope, alternate):
            if not self._settle_old_reattach(candidate):
                return False
        return self._write_end_result(
            "UPDATE v2_operations AS op SET result_json=?, updated_at=? "
            "WHERE scope=? AND dedup_key=? AND kind='end-stop' AND status='pending' "
            "AND result_json IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM v2_reattach_admission WHERE scope IN (?, ?)) "
            "AND NOT EXISTS (SELECT 1 FROM v2_operations AS competing "
            "WHERE competing.scope IN (?, ?) AND competing.kind='end-stop' "
            "AND competing.result_json IS NOT NULL AND "
            "(competing.status='pending' OR "
            "(competing.status='succeeded' AND competing.payload_hash=op.payload_hash)))",
            (
                json.dumps({
                    "preparing": owner, "preparer": birth, **({"absence_only": True} if absence_only else {}),
                }), time.time(),
                scope, dedup_key, scope, alternate, scope, alternate,
            ),
            require_writer=True,
        )

    def read_reattach_admission(self, scope: str) -> tuple[str, object] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT owner,birth_json FROM v2_reattach_admission WHERE scope=?", (scope,),
            ).fetchone()
        return (str(row["owner"]), json.loads(row["birth_json"])) if row is not None else None

    def reserve_reattach_admission(
        self, *, scope: str, alternate: str, owner: str, birth: dict[str, object],
    ) -> bool:
        if not self._settle_old_reattach(scope, held_lease=birth.get("lease")):
            return False
        return self._write_end_result(
            "INSERT OR IGNORE INTO v2_reattach_admission (scope,owner,birth_json) SELECT ?,?,? "
            "WHERE NOT EXISTS (SELECT 1 FROM v2_operations WHERE scope IN (?,?) "
            "AND kind='end-stop' AND status='pending' AND result_json IS NOT NULL)",
            (scope, owner, json.dumps(birth), scope, alternate),
        )

    def finish_reattach_admission(self, *, scope: str, owner: str) -> bool:
        with self._lock:
            # Keep local completion even if the first SQLite statement fails.
            self._finished_reattach.setdefault(scope, set()).add(owner)
            return self._clear_reattach_admission(scope=scope, owner=owner)

    def _settle_old_reattach(self, scope: str, *, held_lease: object = None) -> bool:
        from .reattach_lease import reattach_lease_finished
        from .stop_forward_custody import reattach_owner_absent

        with self._lock:
            previous = self.read_reattach_admission(scope)
            if previous is None:
                self._finished_reattach.pop(scope, None)
                return True
            owner, birth = previous
            finished = self._finished_reattach.get(scope)
            if finished is not None:
                finished.intersection_update((owner,))
                if not finished:
                    self._finished_reattach.pop(scope)
            if not finished:
                if isinstance(birth, dict) and (recorded := birth.get("lease")) is not None:
                    if recorded != held_lease and not reattach_lease_finished(
                        self._db_path, self.owner_store_identity, scope, recorded,
                    ):
                        return False
                elif not reattach_owner_absent(birth):
                    return False
            return self._clear_reattach_admission(scope=scope, owner=owner)

    def _clear_reattach_admission(self, *, scope: str, owner: str) -> bool:
        cleared = self._write_end_result(
            "DELETE FROM v2_reattach_admission WHERE scope=? AND owner=?", (scope, owner),
        )
        finished = self._finished_reattach.get(scope)
        if finished is not None:
            finished.discard(owner)
            if not finished:
                self._finished_reattach.pop(scope)
        return cleared

    def retain_end_forward(
        self, *, scope: str, dedup_key: str, owner: str, forward: dict[str, object] | None,
    ) -> bool:
        return self._write_end_result(
            "UPDATE v2_operations SET result_json=json_set(result_json, "
            "'$.forward_pending',json('true'),'$.forward',json(?)), updated_at=? "
            "WHERE scope=? AND dedup_key=? AND kind='end-stop' AND status='pending' "
            "AND json_extract(result_json,'$.preparing')=? AND json_type(result_json,'$.attempted') IS NULL "
            "AND json_type(result_json,'$.recovery') IS NULL AND json_type(result_json,'$.local_teardown') IS NULL",
            (json.dumps(forward), time.time(), scope, dedup_key, owner),
            require_writer=True,
        )

    def transfer_unsent_end_preparation(
        self, *, scope: str, dedup_key: str, owner: str, replacement: str, expected: dict[str, Any],
        birth: dict[str, object] | None = None, route_guard_held: bool = False,
    ) -> bool:
        """Transfer after absence is verified, keeping that proof across recovery owners."""
        return self._write_end_result(
            "UPDATE v2_operations SET result_json=json_set(result_json,"
            "'$.preparing',?,'$.preparer',json(?),'$.recovery',json('true'),"
            "'$.forward_settled',json('true')), updated_at=? "
            "WHERE scope=? AND dedup_key=? AND kind='end-stop' AND status='pending' "
            "AND json_extract(result_json,'$.preparing')=? AND json_type(result_json,'$.attempted') IS NULL "
            "AND json_type(result_json,'$.local_teardown') IS NULL AND json(result_json)=json(?)",
            (replacement, json.dumps(birth), time.time(), scope, dedup_key, owner, json.dumps(expected)),
            require_writer=not route_guard_held, route_guard_held=route_guard_held,
        )

    def clear_end_preparation(self, *, scope: str, dedup_key: str, owner: str, route_guard_held: bool = False) -> bool:
        return self._write_end_result(
            "UPDATE v2_operations SET result_json=NULL, updated_at=? WHERE scope=? AND dedup_key=? "
            "AND kind='end-stop' AND status='pending' AND json_extract(result_json,'$.preparing')=? "
            "AND json_type(result_json,'$.attempted') IS NULL AND json_type(result_json,'$.local_teardown') IS NULL",
            (time.time(), scope, dedup_key, owner),
            require_writer=not route_guard_held, route_guard_held=route_guard_held,
        )

    def has_retirement_witness(self) -> bool:
        """Check committed end custody without waiting on the coordinator's writer."""
        return owner_read_blocks(
            self._conn, self._lock, self._db_path, self.owner_store_identity,
            OPERATION_RETIREMENT_SELECT,
        )

    def pending_end_preparation_scopes(self, scopes: list[str]) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT scope FROM v2_operations WHERE scope IN (SELECT value FROM json_each(?)) "
                "AND kind='end-stop' AND status='pending' AND result_json IS NOT NULL "
                "AND CASE WHEN json_valid(result_json) THEN json_type(result_json,'$.preparing')='text' "
                "AND json_type(result_json,'$.attempted') IS NULL AND json_type(result_json,'$.local_teardown') IS NULL "
                "OR json_type(result_json)!='object' ELSE 1 END",
                (json.dumps(scopes),),
            ).fetchall()
        return {str(row[0]) for row in rows}

    def read_end_preparations(self, scope: str, alternate: str) -> list[OperationRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM v2_operations WHERE scope IN (?, ?) AND kind='end-stop' "
                "AND status='pending' AND result_json IS NOT NULL "
                "AND CASE WHEN json_valid(result_json) THEN json_type(result_json,'$.preparing')='text' "
                "AND json_type(result_json,'$.attempted') IS NULL AND json_type(result_json,'$.local_teardown') IS NULL "
                "OR json_type(result_json)!='object' ELSE 1 END",
                (scope, alternate),
            ).fetchall()
        return [_row_to_record(row) for row in rows]

    def complete_end_stop(
        self, *, scope: str, dedup_key: str, result: dict[str, Any],
        owner: str | None = None, expected: dict[str, Any] | None = None,
    ) -> bool:
        where = " WHERE scope=? AND dedup_key=? AND kind='end-stop' AND status='pending'"
        update = "UPDATE v2_operations SET status='succeeded', result_json=?, updated_at=?"
        args = (json.dumps(result), time.time(), scope, dedup_key)
        if owner is not None:
            return self._write_end_result(
                update + where + " AND json_extract(result_json,'$.preparing')=? "
                "AND json_type(result_json,'$.recovery') IS NULL",
                (*args, owner),
                require_writer=True,
            )
        if expected is not None:
            return self._write_end_result(
                update + where + " AND json(result_json)=json(?)", (*args, json.dumps(expected)), require_writer=True,
            )
        return self._write_end_result(update + where + " AND result_json IS NULL", args, require_writer=True)

    def set_end_stop_attempted(
        self, *, scope: str, dedup_key: str, registration: dict[str, Any] | None,
        forward: dict[str, object] | None = None, owner: str | None = None,
    ) -> None:
        """Durably distinguish an exact stop that may have acted from pre-admission deferral."""
        witness: dict[str, Any] = {"attempted": registration}
        if forward is not None:
            witness["forward"] = forward
        where = " WHERE scope=? AND dedup_key=? AND kind='end-stop' AND status='pending'"
        if owner is None:
            changed = self._write_end_result(
                "UPDATE v2_operations SET result_json=?, updated_at=?" + where + " AND result_json IS NULL",
                (json.dumps(witness) if registration is not None else None, time.time(), scope, dedup_key),
                require_writer=True,
            )
        elif registration is None:
            changed = self._write_end_result(
                "UPDATE v2_operations SET result_json=json_remove(result_json,'$.attempted'), updated_at=?"
                + where + " AND json_extract(result_json,'$.preparing')=?",
                (time.time(), scope, dedup_key, owner),
                require_writer=True,
            )
        else:
            changed = self._write_end_result(
                "UPDATE v2_operations SET result_json=json_patch(result_json,json(?)), updated_at=?"
                + where + " AND json_extract(result_json,'$.preparing')=? "
                "AND json_type(result_json,'$.attempted') IS NULL "
                "AND json_type(result_json,'$.recovery') IS NULL",
                (json.dumps(witness), time.time(), scope, dedup_key, owner),
                require_writer=True,
            )
        if not changed:
            raise RuntimeError("End stop receipt changed before dispatch")

    def mark_end_local_teardown(
        self, *, scope: str, dedup_key: str, owner: str, marker: dict[str, Any],
    ) -> bool:
        """Record absence-only teardown before consuming any durable queued work."""
        encoded = json.dumps(marker)
        where = " WHERE scope=? AND dedup_key=? AND kind='end-stop' AND status='pending'"
        return self._write_end_result(
            "UPDATE v2_operations SET result_json=json_set(result_json,'$.local_teardown',"
            "json_extract(json(?),'$.local_teardown')), updated_at=?"
            + where + " AND json_extract(result_json,'$.preparing')=? "
            "AND json_type(result_json,'$.attempted') IS NULL "
            "AND json_type(result_json,'$.local_teardown') IS NULL "
            "AND json_type(result_json,'$.recovery') IS NULL",
            (encoded, time.time(), scope, dedup_key, owner),
            require_writer=True,
        )

    def recoverable_end_keys(self, keyed_scopes: dict[str, str]) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT op.scope FROM json_each(?) AS wanted JOIN v2_operations AS op "
                "ON op.scope = wanted.key AND op.dedup_key = wanted.value "
                "WHERE op.kind = 'end-stop' AND (op.status = 'succeeded' OR "
                "(op.status = 'pending' AND CASE WHEN json_valid(op.result_json) "
                "THEN json_type(op.result_json, '$.attempted') = 'object' "
                "OR json_type(op.result_json, '$.local_teardown') IN ('object', 'null') ELSE 0 END))",
                (json.dumps(keyed_scopes),),
            ).fetchall()
        return {str(row[0]) for row in rows}

    def competing_end_witnesses(
        self, *, scope: str, alternate: str, dedup_key: str | None, target_hash: str,
    ) -> tuple[bool, bool]:
        """Find another unresolved attempt or a completed stop for this exact launch."""
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(status='pending'), MAX(status='succeeded' AND payload_hash=?) "
                "FROM v2_operations WHERE scope IN (?, ?) AND NOT (scope=? AND dedup_key IS ?) "
                "AND kind='end-stop' AND result_json IS NOT NULL",
                (target_hash, scope, alternate, scope, dedup_key),
            ).fetchone()
        return bool(row[0]), bool(row[1])

    def fail(
        self,
        *,
        scope: str,
        dedup_key: str,
        error: str,
        now: float | None = None,
    ) -> OperationRecord:
        """Mark an existing operation record as failed."""
        _require_non_empty("error", error)
        ts = time.time() if now is None else float(now)
        return self._transition(
            scope=scope,
            dedup_key=dedup_key,
            status=OperationStatus.FAILED,
            result_json=None,
            error=error,
            ts=ts,
        )

    def _transition(
        self,
        *,
        scope: str,
        dedup_key: str,
        status: OperationStatus,
        result_json: str | None,
        error: str | None,
        ts: float,
    ) -> OperationRecord:
        exact = False
        if self.end_writer_route is not None:
            with self._lock:
                exact = self._conn.execute(
                    "SELECT 1 FROM v2_operations WHERE scope=? AND dedup_key=? AND kind='end-stop'",
                    (scope, dedup_key),
                ).fetchone() is not None
        with self._end_transaction(require_writer=exact, full_sync=False):
            try:
                cur = self._conn.execute(
                    """
                    UPDATE v2_operations
                    SET status = ?, result_json = ?, error = ?, updated_at = ?
                    WHERE scope = ? AND dedup_key = ?
                    AND (kind != 'end-stop' OR (? AND status='pending' AND result_json IS NULL))
                    """,
                    (status.value, result_json, error, ts, scope, dedup_key, exact or self.end_writer_route is None),
                )
                if cur.rowcount == 0:
                    protected = self._conn.execute(
                        "SELECT 1 FROM v2_operations WHERE scope=? AND dedup_key=? AND kind='end-stop'",
                        (scope, dedup_key),
                    ).fetchone()
                    self._conn.execute("ROLLBACK")
                    if protected is not None:
                        raise RuntimeError("End stop receipt changed before terminal write")
                    raise KeyError(f"Unknown operation ({scope!r}, {dedup_key!r})")
                row = self._conn.execute(
                    "SELECT * FROM v2_operations WHERE scope = ? AND dedup_key = ?",
                    (scope, dedup_key),
                ).fetchone()
                self._conn.execute("COMMIT")
                assert row is not None
                return _row_to_record(row)
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def get(self, *, scope: str, dedup_key: str) -> OperationRecord | None:
        """Return the operation record for `(scope, dedup_key)`, or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM v2_operations WHERE scope = ? AND dedup_key = ?",
                (scope, dedup_key),
            ).fetchone()
            return _row_to_record(row) if row is not None else None

    def list_scope(self, scope: str, *, status: OperationStatus | None = None) -> list[OperationRecord]:
        """List all recorded operations for a scope, optionally filtered by status."""
        with self._lock:
            if status is None:
                rows = self._conn.execute(
                    "SELECT * FROM v2_operations WHERE scope = ? ORDER BY created_at ASC, dedup_key ASC",
                    (scope,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM v2_operations
                    WHERE scope = ? AND status = ?
                    ORDER BY created_at ASC, dedup_key ASC
                    """,
                    (scope, status.value),
                ).fetchall()
            return [_row_to_record(r) for r in rows]

    def prune(self, *, older_than_seconds: float, now: float | None = None) -> int:
        """Delete terminal (`succeeded`/`failed`) records older than ``older_than_seconds``.

        Pending records are never pruned so interrupted operations remain visible
        for rediscovery.
        """
        if older_than_seconds < 0:
            raise ValueError("older_than_seconds must be non-negative")
        cutoff = (time.time() if now is None else float(now)) - older_than_seconds
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    DELETE FROM v2_operations
                    WHERE status IN (?, ?) AND updated_at < ?
                    """,
                    (OperationStatus.SUCCEEDED.value, OperationStatus.FAILED.value, cutoff),
                )
                self._conn.execute("COMMIT")
                return int(cur.rowcount)
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise


class AsyncOperationCoordinator:
    """In-process async coordinator that converges concurrent duplicate requests.

    When multiple coroutines call :meth:`run` concurrently with the same
    ``(scope, dedup_key)`` and matching payload, only one executes ``fn`` while
    concurrent duplicates await the same task and receive its persisted result.
    If a prior process left the key ``PENDING``, ``run`` returns that pending
    record without re-running ``fn`` so the caller can reconcile via live
    rediscovery.
    """

    def __init__(self, store: OperationStore) -> None:
        self._store = store
        self._in_flight: dict[tuple[str, str], asyncio.Task[OperationRecord]] = {}
        self._register_locks: dict[tuple[str, str], list[Any]] = {}
        self._registrations: set[asyncio.Task[Any]] = set()
        self._end_stop_tasks: set[asyncio.Task[Any]] = set()
        self._store_futures: set[asyncio.Future[Any]] = set()
        self._closing = False

    def _borrow_register_lock(self, key: tuple[str, str]) -> asyncio.Lock:
        entry = self._register_locks.get(key)
        if entry is None:
            lock = asyncio.Lock()
            self._register_locks[key] = [lock, 1]
            return lock
        entry[1] = int(entry[1]) + 1
        lock_obj: asyncio.Lock = entry[0]
        return lock_obj

    def _release_register_lock(self, key: tuple[str, str]) -> None:
        entry = self._register_locks.get(key)
        if entry is None:
            return
        remaining = int(entry[1]) - 1
        if remaining <= 0:
            self._register_locks.pop(key, None)
        else:
            entry[1] = remaining

    async def _run_store(self, func: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
        """Run one SQLite store call on a worker thread and track its future for shutdown drain."""
        loop = asyncio.get_running_loop()
        call = functools.partial(func, *args, **kwargs)
        fut: asyncio.Future[_T] = loop.run_in_executor(None, call)
        self._store_futures.add(fut)
        fut.add_done_callback(self._store_futures.discard)
        return await asyncio.shield(fut)

    async def run(
        self,
        *,
        scope: str,
        dedup_key: str,
        kind: str,
        payload: Any,
        fn: Callable[[], Awaitable[dict[str, Any] | None]],
        retry_failed: bool = False,
        defer_on: tuple[type[Exception], ...] = (),
    ) -> ExecuteResult:
        """Acquire or converge on the key; leave pre-effect ``defer_on`` refusals pending."""
        if self._closing:
            raise RuntimeError("AsyncOperationCoordinator is shutting down")
        key = (scope, dedup_key)

        async def _acquire_and_register() -> tuple[bool, asyncio.Task[OperationRecord] | None, OperationRecord]:
            lock = self._borrow_register_lock(key)
            try:
                async with lock:
                    if self._closing:
                        raise RuntimeError("AsyncOperationCoordinator is shutting down")
                    prior_task = self._in_flight.get(key)
                    acq: AcquireResult = await self._run_store(
                        self._store.acquire,
                        scope=scope,
                        dedup_key=dedup_key,
                        kind=kind,
                        payload=payload,
                        retry_failed=retry_failed,
                    )
                    if not acq.acquired:
                        if acq.record.status is OperationStatus.PENDING:
                            existing_task = self._in_flight.get(key) or prior_task
                            if existing_task is not None:
                                return False, existing_task, acq.record
                        return False, None, acq.record

                    if self._closing:
                        raise RuntimeError("AsyncOperationCoordinator is shutting down")

                    async def _execute() -> OperationRecord:
                        try:
                            result = await fn()
                        except defer_on:
                            raise
                        except Exception as exc:
                            if kind == "end-stop":
                                raise
                            return await self._run_store(
                                self._store.fail,
                                scope=scope,
                                dedup_key=dedup_key,
                                error=f"{type(exc).__name__}: {exc}",
                            )
                        if kind == "end-stop":
                            completed = await self._run_store(
                                self._store.get, scope=scope, dedup_key=dedup_key,
                            )
                            if completed is None or completed.status is not OperationStatus.SUCCEEDED:
                                raise RuntimeError("Exact end did not commit its owned receipt")
                            return completed
                        return await self._run_store(
                            self._store.complete,
                            scope=scope,
                            dedup_key=dedup_key,
                            result=result,
                        )

                    task: asyncio.Task[OperationRecord] = asyncio.create_task(_execute())

                    def _cleanup(done: asyncio.Task[OperationRecord], k: tuple[str, str] = key) -> None:
                        if self._in_flight.get(k) is done:
                            self._in_flight.pop(k, None)
                        # A shielded operation can report a deferred refusal after all callers leave.
                        if not done.cancelled():
                            done.exception()

                    self._in_flight[key] = task
                    task.add_done_callback(_cleanup)
                    return True, task, acq.record
            finally:
                self._release_register_lock(key)

        reg_task: asyncio.Task[tuple[bool, asyncio.Task[OperationRecord] | None, OperationRecord]] = (
            asyncio.create_task(_acquire_and_register())
        )
        self._registrations.add(reg_task)
        reg_task.add_done_callback(self._registrations.discard)
        if kind == "end-stop":
            self._end_stop_tasks.add(reg_task)

            def track_end_execution(done: asyncio.Task[Any]) -> None:
                self._end_stop_tasks.discard(done)
                if not done.cancelled() and done.exception() is None:
                    execution = done.result()[1]
                    if execution is not None and not execution.done():
                        self._end_stop_tasks.add(execution)
                        execution.add_done_callback(self._end_stop_tasks.discard)

            reg_task.add_done_callback(track_end_execution)

        executed, task_to_await, initial_record = await asyncio.shield(reg_task)
        if task_to_await is None:
            return ExecuteResult(executed=False, record=initial_record)

        record = await asyncio.shield(task_to_await)
        return ExecuteResult(executed=executed, record=record)

    def has_pending_end_stop(self) -> bool:
        return bool(self._end_stop_tasks)

    async def shutdown(self) -> None:
        """Close admission, cancel in-flight tasks, and drain all SQLite worker futures."""
        self._closing = True
        while self._registrations or self._in_flight:
            pending: list[asyncio.Task[Any]] = list(self._registrations) + list(self._in_flight.values())
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        while self._store_futures:
            futures = list(self._store_futures)
            await asyncio.gather(*(asyncio.shield(f) for f in futures), return_exceptions=True)
        self._registrations.clear()
        self._in_flight.clear()
        self._register_locks.clear()
        self._end_stop_tasks.clear()
