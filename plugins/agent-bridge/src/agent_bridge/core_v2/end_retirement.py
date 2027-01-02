"""Durable V2 retirement fence understood by old and new transport readers."""

from __future__ import annotations

import json
import sqlite3
import time
import contextlib
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, cast

from .end_observer import ObserverBundle
from .store_identity import owner_read_blocks

if TYPE_CHECKING:
    from .actor import SessionActor
    from .facade import CoreV2SessionFacade
    from .session_view import CoreV2SessionRecord, SessionRegistryStore

_FENCE = "exact_end_transport_fence"
_DELETING = f"CASE WHEN json_valid(metadata_json) THEN json_extract(metadata_json, '$.{_FENCE}.phase') END = 'deleting'"
_BLOCKING = (
    "CASE WHEN json_valid(metadata_json) THEN "
    f"json_type(metadata_json) != 'object' OR json_type(metadata_json, '$.{_FENCE}') IS NOT NULL "
    "OR json_type(metadata_json, '$.target.remote_acp.unsupported_contract') IS NOT NULL "
    "ELSE 1 END"
)
REGISTRY_RETIREMENT_ROWS = f"FROM v2_sessions INDEXED BY idx_v2_end_blocking WHERE {_BLOCKING}"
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
    conn.execute(f"CREATE INDEX IF NOT EXISTS idx_v2_end_blocking ON v2_sessions(session_id) WHERE {_BLOCKING}")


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
        row = store._conn.execute(
            "SELECT metadata_json FROM v2_sessions WHERE session_id=?", (session_id,),
        ).fetchone()
        return _decode(row[0])[1] if row is not None else None


def retain_end_worktree(
    facade: CoreV2SessionFacade, session_id: str, *, receipt: tuple[str, str] | None,
) -> int:
    from agent_bridge.db_end_retirement import exact_end_writer_admission
    from .driver_transport import DriverRemoteVenueTransport

    db = facade._legacy_db()
    registry = facade._registry
    record = registry.get(session_id)
    if db is None or record is None or not callable(getattr(db, "retain_worktree_for_exact_end", None)):
        return 0
    if record.exact_end_phase == "deleting" and db.get_session(session_id) is None:
        return 0
    facade._ensure_db_session_row(db, record, session_id)
    route = facade._engine._store.end_writer_route
    transport = facade._transports.get(session_id)
    observer = transport.end_observer if isinstance(transport, DriverRemoteVenueTransport) else None
    newly_fenced = False
    revision: int | None = None

    def prepare() -> int:
        nonlocal newly_fenced, revision
        with exact_end_writer_admission(route):
            newly_fenced = read_fence(registry, session_id) is None
            revision = persist_fence(registry, session_id, "stopping", receipt=receipt, observer=observer)
        return revision

    try:
        if route is None:
            return int(db.retain_worktree_for_exact_end(session_id, revision=prepare()))
        return int(db.retain_worktree_for_exact_end(session_id, prepare=prepare))
    except Exception:
        if newly_fenced and revision is not None:
            with contextlib.suppress(Exception):
                if not db.exact_end_worktree_held(session_id):
                    persist_fence(registry, session_id, None, expected_revision=revision)
        raise


def persist_fence(
    store: SessionRegistryStore, session_id: str, phase: str | None, *,
    receipt: tuple[str, str] | None = None, expected_revision: int | None = None,
    observer: ObserverBundle | None = None,
) -> int:
    with store._lock:
        conn = store._conn
        previous_sync = int(conn.execute("PRAGMA synchronous").fetchone()[0])
        conn.execute("PRAGMA synchronous=FULL")
        try:
            conn.execute("BEGIN IMMEDIATE")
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
