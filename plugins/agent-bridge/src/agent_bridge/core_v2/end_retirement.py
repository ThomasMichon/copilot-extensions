"""Durable V2 retirement fence understood by old and new transport readers."""

from __future__ import annotations

import json
import sqlite3
import time
import contextlib
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, cast

from .end_observer import ObserverBundle
from .store_identity import nonwaiting_store, owner_read_blocks, verify_open_store

if TYPE_CHECKING:
    from .actor import SessionActor
    from .actor_types import SessionSnapshot
    from .facade import CoreV2SessionFacade
    from .session_view import CoreV2SessionRecord, SessionRegistryStore
    from .transports import HostRegistration

_FENCE = "exact_end_transport_fence"
_DELETING = f"CASE WHEN json_valid(metadata_json) THEN json_extract(metadata_json, '$.{_FENCE}.phase') END = 'deleting'"
REGISTRY_RETIREMENT_PREDICATE = (
    "CASE WHEN json_valid(metadata_json) THEN "
    f"json_type(metadata_json) != 'object' OR json_type(metadata_json, '$.{_FENCE}') IS NOT NULL "
    "OR json_type(metadata_json, '$.target.remote_acp.unsupported_contract') IS NOT NULL "
    "ELSE 1 END"
)
REGISTRY_RETIREMENT_ROWS = f"FROM v2_sessions INDEXED BY idx_v2_end_blocking WHERE {REGISTRY_RETIREMENT_PREDICATE}"
REGISTRY_RETIREMENT_SELECT = f"SELECT 1 {REGISTRY_RETIREMENT_ROWS} LIMIT 1"
_UNSUPPORTED_TARGET = {
    "type": "remote-acp",
    "remote_acp": {"unsupported_contract": "exact_end_retirement"},
}


@dataclass(frozen=True)
class EndFence:
    phase: str
    revision: int
    receipt: tuple[str, str] | None
    observer: ObserverBundle | None = None


class UnqualifiedEndFence(ValueError):
    """Unreadable retirement evidence must remain fenced, never inferred absent."""


def end_stop_scope(session_id: str, *, internal: bool) -> str:
    return f"unkeyed-end:{session_id}" if internal else f"session:{session_id}"


def recorded_stop_registration(raw: object, sid: str, launch_id: str | None) -> HostRegistration:
    from .transports import HostRegistration, TransportUnavailableError

    if type(raw) is not dict:
        raise TransportUnavailableError("session-end-target-unconfirmed")
    try:
        original = HostRegistration(**raw)
    except TypeError as exc:
        raise TransportUnavailableError("session-end-target-unconfirmed") from exc
    if (
        original.session_id != sid or original.launch_id != launch_id
        or type(original.launch_id) is not str or not original.launch_id
        or type(original.host_pid) is not int or original.host_pid <= 1
        or (original.host_start_ticks is not None and type(original.host_start_ticks) is not int)
        or (original.boot_id is not None and type(original.boot_id) is not str)
        or (original.pidns is not None and type(original.pidns) is not str)
    ):
        raise TransportUnavailableError("session-end-target-unconfirmed")
    return original


def sync_record(
    facade: CoreV2SessionFacade, snap: SessionSnapshot, acp_session_id: str | None,
    background_recovery_enabled: bool | None, preserve_ownership: bool,
) -> None:
    from .adopted_reconcile import sync_effective_state
    from .session_view import STATE_TO_STATUS
    from .transports import TransportUnavailableError

    sid, state = snap.session_id, sync_effective_state(facade, snap)
    preserve_ownership = preserve_ownership or bool(
        getattr(facade._engine.get_actor(sid), "_preserve_end_ownership", False)
    )
    status = STATE_TO_STATUS[state].value

    def update_registry() -> None:
        facade._registry.update_runtime(
            sid, state=state, launch_id=snap.launch_id, last_acked=snap.last_acked,
            acp_session_id=acp_session_id, background_recovery_enabled=background_recovery_enabled,
        )

    if preserve_ownership and (store := facade._engine._store).end_writer_route is not None:
        db = facade._legacy_db()
        if db is None:
            raise TransportUnavailableError("session-end-retirement-store-unconfirmed")
        with db._runtime_transaction(write=True, membership=True) as conn, registry_nowait(facade._registry), store.end_writer_admission():
            update_registry()
            conn.execute(
                "UPDATE sessions SET status=?,pid=NULL,acp_session_id=COALESCE(?,acp_session_id),updated_at=? WHERE id=?",
                (status, acp_session_id, time.time(), sid),
            )
        return
    update_registry()
    facade._sync_legacy_db_status(sid, status, acp_session_id=acp_session_id, preserve_ownership=preserve_ownership)


async def verify_end_replay_absence(
    facade: CoreV2SessionFacade, record: CoreV2SessionRecord, actor: SessionActor, *,
    lineage: str | None, stop_sequence: int, never_launched: bool,
) -> None:
    from .actor_types import SessionState
    from .session_lineage import last_launch, require_resolved_launch_origin, retained_launch_birth
    from .transports import TransportUnavailableError

    registry = facade._registry
    sid = record.session_id
    original = None
    if lineage is not None:
        original = await facade._engine._coordinator._run_store(retained_launch_birth, registry, record, lineage)
        if original is None:
            raise TransportUnavailableError("session-end-retained-process-unconfirmed")
    await actor._verify_unbound_end_absence(remember=False, original=original, never_launched=never_launched)
    with registry._lock:
        latest = facade._require_record(sid)
        require_resolved_launch_origin(registry, sid)
        latest_lineage = last_launch(registry, sid)
        if (
            latest_lineage != lineage or facade._engine.get_actor(sid) is not actor or facade._is_starting(sid, actor=actor)
            or facade._stop_seqs().get(sid, 0) != stop_sequence or latest.launch_id is not None
            or latest.created_at != record.created_at or latest.venue_id != record.venue_id
            or (never_launched and latest.state is not SessionState.DISCONNECTED)
        ):
            raise TransportUnavailableError("session-end-launch-changed")
        if never_launched:
            actor._last_reattach_absent = True


def deleting_records(store: SessionRegistryStore) -> list[CoreV2SessionRecord]:
    uri = store._db_path.absolute().as_uri() + "?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=.25)) as reader:
        reader.row_factory = sqlite3.Row
        rows = reader.execute(f"SELECT * FROM v2_sessions WHERE {_DELETING}").fetchall()
    return [record for row in rows if (record := store._row_to_record(row)).exact_end_phase == "deleting"]


def init_end_retirement_index(conn: sqlite3.Connection) -> None:
    conn.execute(f"CREATE INDEX IF NOT EXISTS idx_v2_end_deleting ON v2_sessions(session_id) WHERE {_DELETING}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_v2_end_blocking ON v2_sessions(session_id) "
        f"WHERE {REGISTRY_RETIREMENT_PREDICATE}"
    )


def registry_retirement_blocked(store: SessionRegistryStore) -> bool:
    """Check durable retirement without materializing session history on the route lock."""
    return owner_read_blocks(
        store._conn, store._lock, store._db_path, store.owner_store_identity,
        REGISTRY_RETIREMENT_SELECT,
    )


def wake_released_end_drains(facade: CoreV2SessionFacade, sid: str, *, released: bool = False) -> None:
    pending: set[str] = facade.__dict__.setdefault("_released_end_drains", set())
    if released:
        pending.add(sid)
    if sid not in pending or facade.__dict__.get("_exact_end_fence_counts", {}).get(sid) or facade._is_stopping(sid):
        return
    try:
        if not facade._closed and not facade._end_assignment_held(sid):
            facade._schedule_pending_drain(sid)
            facade._schedule_managed_message_drain(sid)
    except (OSError, sqlite3.Error):
        return
    pending.discard(sid)


async def read_end_stop_witness(
    facade: CoreV2SessionFacade, sid: str, key: str | None, *, internal: bool,
) -> tuple[str | None, bool]:
    from .operations import OperationStatus
    from .transports import TransportUnavailableError

    if key is None:
        return None, False
    coordinator = facade._engine._coordinator
    scope = end_stop_scope(sid, internal=internal)
    receipt = await coordinator._run_store(coordinator._store.get, scope=scope, dedup_key=key)
    if (
        receipt is None or receipt.kind != "end-stop"
        or receipt.status is not OperationStatus.PENDING or receipt.result is None
    ):
        return None, False
    local_teardown = "local_teardown" in receipt.result
    raw = receipt.result.get("local_teardown" if local_teardown else "attempted")
    if type(raw) is dict and type(raw.get("launch_id")) is str:
        return cast(str, raw["launch_id"]), local_teardown
    if local_teardown and raw is None:
        return None, True
    if not local_teardown and "attempted" not in receipt.result and type(receipt.result.get("preparing")) is str:
        return None, False
    raise TransportUnavailableError("session-end-target-unconfirmed")


def discard_caller_end_metadata(metadata: dict[str, Any]) -> None:
    metadata.pop(_FENCE, None)


def _decode(raw: str) -> tuple[dict[str, Any], EndFence | None]:
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise UnqualifiedEndFence("Invalid exact-end retirement metadata") from exc
    if not isinstance(value, dict):
        raise UnqualifiedEndFence("Invalid exact-end retirement metadata")
    meta = value
    if meta.get("target") != _UNSUPPORTED_TARGET:
        return meta, None
    fence = meta.pop(_FENCE, None)
    if not isinstance(fence, dict) or set(fence) - {"observer"} != {
        "phase", "revision", "receipt", "target",
    }:
        raise UnqualifiedEndFence("Invalid exact-end retirement fence")
    phase, revision, receipt = fence["phase"], fence["revision"], fence.get("receipt")
    if (
        phase not in ("stopping", "deleting") or type(revision) is not int or revision <= 0
        or (fence["target"] is not None and not isinstance(fence["target"], dict))
        or (receipt is not None and (
            type(receipt) is not list or len(receipt) != 2
            or not all(type(part) is str and part for part in receipt)
        ))
    ):
        raise UnqualifiedEndFence("Invalid exact-end retirement fence")
    meta["target"] = fence["target"]
    owner = (receipt[0], receipt[1]) if receipt is not None else None
    try:
        observer = ObserverBundle.decode(fence["observer"]) if "observer" in fence else None
    except ValueError as exc:
        raise UnqualifiedEndFence("Invalid exact-end retirement observer") from exc
    return meta, EndFence(phase, revision, owner, observer)


def decode_metadata(raw: str) -> tuple[dict[str, Any], str | None]:
    try:
        meta, fence = _decode(raw)
    except UnqualifiedEndFence:
        return {"target": _UNSUPPORTED_TARGET.copy()}, "unqualified"
    return meta, fence.phase if fence is not None else None


def read_fence(store: SessionRegistryStore, session_id: str) -> EndFence | None:
    with store._lock:
        return _read_fence(store._conn, session_id)


def _read_fence(conn: sqlite3.Connection, session_id: str) -> EndFence | None:
    row = conn.execute("SELECT metadata_json FROM v2_sessions WHERE session_id=?", (session_id,)).fetchone()
    return _decode(row[0])[1] if row is not None else None


def registry_nowait(store: SessionRegistryStore) -> contextlib.AbstractContextManager[None]:
    return nonwaiting_store(store._conn, store._lock)


@contextlib.contextmanager
def isolated_registry_writer(
    store: SessionRegistryStore, *, owner_nowait: bool = True,
) -> Iterator[sqlite3.Connection]:
    from .transports import TransportUnavailableError

    def verify_owner() -> None:
        if verify_open_store(store.owner_store_identity, store._db_path) is None:
            raise TransportUnavailableError("session-end-retirement-store-unconfirmed")

    verify_owner()
    uri = store._db_path.absolute().as_uri() + "?mode=rw"
    with contextlib.closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=0)) as writer:
        verify_owner()
        writer.row_factory = sqlite3.Row
        if writer.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            raise TransportUnavailableError("session-end-retirement-store-unconfirmed")
        if not owner_nowait:
            yield writer
            return
        # WAL readers keep using the owner connection; its synchronous writers
        # must fail promptly during retirement's cross-store transaction.
        if not store._lock.acquire(blocking=False):
            raise sqlite3.OperationalError("retirement store is busy")
        try:
            if not store._isolated_writers:
                store._owner_busy_timeout = int(store._conn.execute("PRAGMA busy_timeout").fetchone()[0])
                store._conn.execute("PRAGMA busy_timeout=0")
            store._isolated_writers += 1
        finally:
            store._lock.release()
        try:
            yield writer
        finally:
            with store._lock:
                store._isolated_writers -= 1
                if not store._isolated_writers:
                    store._conn.execute(f"PRAGMA busy_timeout={store._owner_busy_timeout}")


def commit_turn_status(store: SessionRegistryStore, session_id: str, turn_index: int, status: str) -> bool:
    from .transports import TransportUnavailableError

    with isolated_registry_writer(store, owner_nowait=False) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
                if verify_open_store(store.owner_store_identity, store._db_path) is None:
                    raise TransportUnavailableError("session-turn-store-unconfirmed")
                updated = store._write_turn_status(writer, session_id, turn_index, status)
                if not updated and writer.execute(
                    "SELECT 1 FROM v2_sessions WHERE session_id=?", (session_id,),
                ).fetchone() is not None:
                    raise TransportUnavailableError("session-turn-settlement-unconfirmed")
                writer.commit()
                return updated
        except BaseException:
                writer.rollback()
                raise


def clear_end_queues(facade: CoreV2SessionFacade, sid: str, invalidate: Callable[[], None]) -> int:
    from agent_bridge.managed_messages import removed
    from .transports import TransportUnavailableError

    registry, operations = facade._registry, facade._engine._store
    if operations.end_writer_route is None:
        cleared = registry.clear_pending_prompts(sid) + facade._clear_legacy_managed_queue(sid)
        invalidate()
        return cleared
    db = facade._legacy_db()
    if db is None:
        raise TransportUnavailableError("session-end-retirement-store-unconfirmed")
    with contextlib.ExitStack() as guard, db._runtime_transaction(write=True, full_sync=True) as legacy:
        guard.enter_context(registry_nowait(registry))
        guard.enter_context(operations.end_writer_admission())
        cleared = registry.clear_pending_prompts(sid)
        removed(legacy, sid)
        cleared += int(legacy.execute("DELETE FROM pending_prompts WHERE session_id=?", (sid,)).rowcount or 0)
        invalidate()
        return cleared


def retain_end_worktree(
    facade: CoreV2SessionFacade, session_id: str, *, receipt: tuple[str, str] | None,
) -> int:
    from .driver_transport import DriverRemoteVenueTransport

    db = facade._legacy_db()
    registry = facade._registry
    record = registry.get(session_id)
    if db is None or record is None or not callable(getattr(db, "retain_worktree_for_exact_end", None)):
        return 0
    if record.exact_end_phase == "deleting" and db.get_session(session_id) is None:
        return 0
    facade._ensure_db_session_row(db, record, session_id)
    store = facade._engine._store
    transport = facade._transports.get(session_id)
    observer = transport.end_observer if isinstance(transport, DriverRemoteVenueTransport) else None
    newly_fenced = False
    revision: int | None = None

    def prepare() -> int:
        nonlocal newly_fenced, revision
        newly_fenced = read_fence(registry, session_id) is None
        revision = persist_fence(registry, session_id, "stopping", receipt=receipt, observer=observer)
        return revision

    @contextlib.contextmanager
    def write_guard() -> Iterator[None]:
        with registry_nowait(registry), store.end_writer_admission():
            yield

    try:
        if store.end_writer_route is None:
            return int(db.retain_worktree_for_exact_end(session_id, revision=prepare()))
        return int(db.retain_worktree_for_exact_end(session_id, prepare=prepare, write_guard=write_guard))
    except Exception:
        if newly_fenced and revision is not None:
            with contextlib.suppress(Exception), write_guard():
                if not db.exact_end_worktree_held(session_id):
                    persist_fence(registry, session_id, None, expected_revision=revision)
        raise


def withdraw_end_worktree(facade: CoreV2SessionFacade, sid: str, revision: int) -> bool:
    db = facade._legacy_db()
    if db is None or not callable(getattr(db, "withdraw_exact_end_worktree_hold", None)):
        return False
    store = facade._engine._store
    guard = store.end_writer_admission
    db.withdraw_exact_end_worktree_hold(sid, revision, **({"write_guard": guard} if store.end_writer_route else {}))
    with registry_nowait(facade._registry), guard():
        if db.exact_end_worktree_held(sid):
            return False
        persist_fence(facade._registry, sid, None, expected_revision=revision)
        return True


def commit_end_retirement(
    facade: CoreV2SessionFacade, record: CoreV2SessionRecord, *,
    deadline: float | None = None, admit: Callable[[], None] | None = None,
    deleted: Callable[[], None] | None = None,
) -> None:
    """Commit only the durable retirement; the loop owner retires its live objects."""
    from agent_bridge.db_end_retirement import _HOLD_PATH, retirement_held_sql
    from .transports import TransportUnavailableError

    sid = record.session_id
    db = facade._legacy_db()
    registry, operations = facade._registry, facade._engine._store
    routed = operations.end_writer_route is not None

    def require_current(conn: sqlite3.Connection) -> None:
        if verify_open_store(registry.owner_store_identity, registry._db_path) is None:
            raise TransportUnavailableError("session-end-retirement-store-unconfirmed")
        current = conn.execute(
            "SELECT created_at,venue_id,launch_id FROM v2_sessions WHERE session_id=?", (sid,),
        ).fetchone()
        if (
            current is None or current["created_at"] != record.created_at
            or current["venue_id"] != record.venue_id or current["launch_id"] is not None
        ):
            raise TransportUnavailableError("session-end-launch-changed")

    def remove_registry(*, prior_fence: bool) -> None:
        with isolated_registry_writer(registry) as writer:
            def authorize() -> None:
                require_current(writer)
                if prior_fence:
                    fence = _read_fence(writer, sid)
                    if fence is None or fence.phase != "deleting":
                        raise TransportUnavailableError("session-end-retirement-incomplete")
                elif admit is not None:
                    admit()

            delete_registry_session(writer, sid, before_write=authorize)

    if db is None or not callable(getattr(db, "delete_session", None)):
        if routed:
            raise TransportUnavailableError("session-end-retirement-store-unconfirmed")
        remove_registry(prior_fence=False)
        if deleted is not None:
            deleted()
        return

    @contextlib.contextmanager
    def write_guard() -> Iterator[None]:
        with operations.end_writer_admission():
            if (
                verify_open_store(db.owner_database_identity, db.db_path) is None
                or verify_open_store(registry.owner_store_identity, registry._db_path) is None
                or verify_open_store(operations.owner_store_identity, operations._db_path) is None
            ):
                raise TransportUnavailableError("session-end-retirement-store-unconfirmed")
            yield

    settled = False

    def prepare(legacy: sqlite3.Connection) -> bool:
        nonlocal settled
        row = legacy.execute(
            f"SELECT CASE WHEN {retirement_held_sql()} THEN json_extract(s.config_json,?) END "
            "FROM sessions s WHERE s.id=?",
            (_HOLD_PATH, sid),
        ).fetchone()
        with isolated_registry_writer(registry) as writer:
            if row is None and writer.execute(
                "SELECT 1 FROM v2_ended_sessions WHERE session_id=? "
                "AND NOT EXISTS (SELECT 1 FROM v2_sessions WHERE session_id=?)", (sid, sid),
            ).fetchone() is not None:
                settled = True
                if deleted is not None:
                    deleted()
                return False

            def authorize() -> None:
                require_current(writer)
                if routed:
                    fence = _read_fence(writer, sid)
                    if fence is None or (fence.phase != "deleting" if row is None else row[0] != fence.revision):
                        raise TransportUnavailableError("session-end-retirement-custody-unconfirmed")
                if admit is not None:
                    admit()

            _persist_fence_on(writer, sid, "deleting", before_write=authorize)
        return True

    db.delete_session(
        sid, release_ownership=True, write_guard=write_guard, prepare_retirement=prepare,
        retirement_deadline=deadline, retirement_committed=deleted,
    )
    if settled:
        return
    if not routed:
        remove_registry(prior_fence=True)
        return
    with db._write_connection(nowait=deadline is not None) as legacy:
        legacy.execute("BEGIN IMMEDIATE")
        try:
            with write_guard():
                if legacy.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone() is not None:
                    raise TransportUnavailableError("session-end-retirement-incomplete")
                remove_registry(prior_fence=True)
        finally:
            legacy.rollback()


def persist_fence(
    store: SessionRegistryStore, session_id: str, phase: str | None, *,
    receipt: tuple[str, str] | None = None, expected_revision: int | None = None,
    observer: ObserverBundle | None = None,
) -> int:
    with store._lock:
        return _persist_fence_on(
            store._conn, session_id, phase, receipt=receipt, expected_revision=expected_revision, observer=observer,
        )


def _persist_fence_on(
    conn: sqlite3.Connection, session_id: str, phase: str | None, *,
    receipt: tuple[str, str] | None = None, expected_revision: int | None = None,
    observer: ObserverBundle | None = None, before_write: Callable[[], None] | None = None,
) -> int:
    previous_sync = int(conn.execute("PRAGMA synchronous").fetchone()[0])
    conn.execute("PRAGMA synchronous=FULL")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if before_write is not None:
                before_write()
            row = conn.execute(
                "SELECT metadata_json FROM v2_sessions WHERE session_id=?", (session_id,),
            ).fetchone()
            if row is None:
                raise KeyError(session_id)
            meta, old = _decode(row[0])
            existing = old.phase if old is not None else None
            revision = old.revision if old is not None else time.time_ns()
            if old is not None and receipt is not None and old.receipt != receipt:
                raise RuntimeError("Retirement fence belongs to another stop")
            if old is not None:
                receipt = old.receipt
                observer = old.observer
            if existing != phase and existing != "deleting" and (
                expected_revision is None
                or (old is not None and old.revision == expected_revision)
            ):
                if phase is not None:
                    # The prior runtime cannot construct a transport for this target.
                    meta[_FENCE] = {
                        "phase": phase, "target": meta.get("target"),
                        "revision": revision, "receipt": receipt,
                    }
                    if observer is not None:
                        meta[_FENCE]["observer"] = asdict(observer)
                    meta["target"] = _UNSUPPORTED_TARGET
                conn.execute(
                    "UPDATE v2_sessions SET metadata_json=? WHERE session_id=?",
                    (json.dumps(meta, separators=(",", ":"), sort_keys=True), session_id),
                )
            conn.commit()
            return revision
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.execute(f"PRAGMA synchronous={previous_sync:d}")


def delete_registry_session(
    conn: sqlite3.Connection, session_id: str, *, before_write: Callable[[], None] | None = None,
) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        if before_write is not None:
            before_write()
        conn.execute(
            "INSERT OR REPLACE INTO v2_ended_sessions (session_id, ended_at) VALUES (?, ?)",
            (session_id, time.time()),
        )
        for table in ("v2_pending_prompts", "v2_turns", "v2_turn_keys", "v2_sessions"):
            conn.execute(f"DELETE FROM {table} WHERE session_id = ?", (session_id,))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
