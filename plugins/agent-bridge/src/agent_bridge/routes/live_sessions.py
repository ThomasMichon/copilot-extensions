"""Live interactive-session registry endpoints -- /api/v1/live-sessions/*.

A live *interactive* Copilot CLI session is not owned by the bridge: the
bundled agent-bridge extension registers the session here so the bridge can
represent and (later) message it. Distinct from ``/api/v1/sessions`` (which
holds bridge-spawned ACP sessions). Liveness is heartbeat-based -- the
extension re-POSTs periodically to refresh ``updated_at``; an ungraceful exit
is reaped by staleness rather than relying on a clean deregister.
"""

from __future__ import annotations

import asyncio as asyncio
from collections.abc import AsyncIterator
import json
import sqlite3
import time
from typing import TYPE_CHECKING, Any, cast

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from ..live_event_models import QualifiedLiveSessionRegistration
from ..live_registration_info import (
    live_liveness,
    parse_progress as _parse_progress,
    parse_venue as _parse_venue,
    to_info as _to_info,
)
from ..models import (
    AckMessagesRequest,
    AckMessagesResult,
    CliModeReservationInfo,
    CreateCliModeReservationRequest,
    DelegatedResultSnapshot,
    IngestLiveEventsRequest,
    IngestLiveEventsResult,
    LiveMessage,
    LiveMessageListResponse,
    LiveMessageReceipt,
    LiveProgressRequest,
    LiveSessionInfo,
    LiveSessionListResponse,
    SendMessageRequest,
    SendMessageResult,
)
from ..events import EventLog
from ..bridge_runtime_activity import read_live_infos
from ..live_controls import (
    CLAIMED_CONTROL_GRACE_SECONDS,
    CONTROL_MAX_AGE_SECONDS,
    SET_MODE_CONTROL,
    SET_MODE_READY_CONTROL,
    ControlAckRequest,
    SetModeRequest,
    SetModeResult,
)
from .. import live_backfill as _backfill
from ..live_message_receipts import admission_evidence, record_consumption
from ..plugin_readiness import (
    READINESS_CONTROL, PluginReadinessError, PluginReadinessRequest,
    PluginReadinessResult, wait_plugin_readiness,
)
from ..live_representation import (
    progress_from_events,
    await_turn_reply,
    build_progress_snapshot,
    translate_reconnect_cursor,
)
from ..result_tokens import retarget, ResultHistoryChangedError, ResultTokenError
from ..native_result_snapshot import build_represented_result_snapshot
from ..result_snapshot import (
    DEFAULT_MAX_ITEMS,
    DEFAULT_MAX_TEXT_CHARS,
    MAX_MAX_ITEMS,
    MAX_MAX_TEXT_CHARS,
    expand_represented_result_ref,
)
from .sessions import _sse_event_stream
from .live_message_receipts import router as receipt_router
from .live_session_shutdown import (
    _live_registration_changed, _live_sync_projection,
    _require_finite as _require_finite_start, finish_live_session,
    router as shutdown_router, wake_federation,
)
from .live_result_target import LiveResultTarget, resolve_registration_target
from .pending_queue import router as pending_queue_router
from . import live_startup_controls
from ..live_exact_end_state import claim_live_controls_fenced, live_end_fence_active, raise_if_live_end_fenced, record_live_subagent_events, register_live_session_fenced

_live_liveness = live_liveness

if TYPE_CHECKING:
    from ..db import Database
    from ..live_representation import LiveEventStore

router = APIRouter(prefix="/api/v1/live-sessions", tags=["live-sessions"])
router.include_router(receipt_router)
router.include_router(shutdown_router)
router.include_router(pending_queue_router, prefix="")


class _RepresentedSession:
    """Minimal object satisfying ``_sse_event_stream``'s duck-typed access.

    The SSE helper only reads ``.session_id`` and ``.event_log`` (subscriber
    tracking is skipped when ``mgr=None``), so a represented live session needs
    no bridge ``Session`` -- keeping it off the ACP-owned ``SessionManager``.
    With a ``store``, ``event_log`` is re-resolved on every read, so a stream
    follows its session's log when a session-id change merges it into another.
    """

    def __init__(self, session_id: str, event_log: EventLog,
                 store: LiveEventStore | None = None) -> None:
        from ..live_representation import MergeFollowingLog

        self.session_id = session_id
        self._log = event_log
        # One view per stream: it carries the stream's cursor across a merge.
        self._view = MergeFollowingLog(store, session_id, event_log) if store is not None else None

    @property
    def event_log(self) -> EventLog:
        return self._view if self._view is not None else self._log  # type: ignore[return-value]


def _db(request: Request) -> Database:
    db = getattr(request.app.state, "db", None)
    if db is None:
        raise HTTPException(status_code=503, detail="database not ready")
    return cast("Database", db)


def _store(request: Request) -> LiveEventStore:
    store = getattr(request.app.state, "live_event_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="live event store not ready")
    return cast("LiveEventStore", store)


def _result_history(request: Request, session_id: str) -> tuple[EventLog | None, dict[str, tuple[str, dict[int, int]]]]:
    """The log and its merge map from one snapshot (see ``snapshot``); a merge
    still copying events is a retryable 503, never a stale-history answer."""
    from ..live_representation import MergePendingError

    try:
        return _store(request).snapshot(session_id)
    except MergePendingError as exc:
        raise HTTPException(
            status_code=503, headers={"Retry-After": "1"},
            detail="represented history is merging (a session-id change); retry shortly",
        ) from exc


def _resolve_registration(db: Database, ref: str) -> dict[str, Any] | None:
    return resolve_registration_target(db, ref)[0]


@router.post("", response_model=LiveSessionInfo)
async def register_live_session(
    body: QualifiedLiveSessionRegistration, request: Request
) -> LiveSessionInfo:
    """Register or refresh the lease for a live interactive CLI session."""
    return await asyncio.shield(_register_and_rebind(body, request))


async def _register_and_rebind(body: QualifiedLiveSessionRegistration, request: Request) -> LiveSessionInfo:
    bf = _backfill.backfill(request.app.state)
    async with bf.registration(body.session_id, body.worktree_id):
        ready = asyncio.Event()
        try:
            return await _register_with_fold_receipt(body, request, bf, ready)
        finally:
            bf.finish_folds(ready)


async def _register_with_fold_receipt(
    body: QualifiedLiveSessionRegistration, request: Request, bf: _backfill.HistoryBackfill, ready: asyncio.Event,
) -> LiveSessionInfo:
    from ..ordinary_resume_gates import cached_local_worktree_head
    from ..placement_locality import sync_resolver_locality
    from ..live_producer_events import ProducerFold

    _require_finite_start(body.process_started_at)
    raise_if_live_end_fenced(session_id=body.session_id, worktree_id=body.worktree_id)
    db = _db(request)
    now = time.time()
    local_host = sync_resolver_locality(db, getattr(request.app.state, "resolver", None))
    producer_folds: list[ProducerFold] = []
    store = getattr(request.app.state, "live_event_store", None)
    prev_row = db.get_live_session(body.session_id)
    prev_head = _backfill.latest_id(store, body.session_id) if store is not None else 0
    try:
        status = await asyncio.to_thread(
            register_live_session_fenced, db, body.session_id,
            machine=body.machine, cwd=body.cwd, worktree_id=body.worktree_id,
            repo=body.repo, branch=body.branch, pid=body.pid, role=body.role,
            driven_by=body.driven_by,
            venue=body.venue.model_dump_json() if body.venue is not None else None,
            process_started_at=body.process_started_at,
            clear_targeting_metadata=body.clear_targeting_metadata, local_machine=local_host,
            head_lookup=lambda wid: cached_local_worktree_head(request.app.state, wid), now=now,
            producer_folds=producer_folds,
            preparing_fold=(lambda fold: bf.preparing_fold(fold, ready)) if store is not None else None,
        )
    except sqlite3.IntegrityError as exc:
        if "acquisition launch fence held" not in str(exc):
            raise
        raise HTTPException(
            status_code=409,
            detail={"reason": "launch_gate_held", "session_id": body.session_id, "worktree_id": body.worktree_id},
        ) from exc
    if status != "live":
        raise HTTPException(
            status_code=409,
            detail={"reason": status, "session_id": body.session_id, "worktree_id": body.worktree_id},
        )
    row = db.get_live_session(body.session_id) if producer_folds else await bf.registration_row(db, body.session_id)
    if row is None:  # pragma: no cover -- write-then-read on the same connection
        raise HTTPException(status_code=500, detail="registration not persisted")
    if store is not None:
        for fold in producer_folds:
            if fold.destination.matches(row):
                bf.complete_fold(db, store, fold, ready)
                row = db.get_live_session(body.session_id) or row
        for alias_id in db.live_session_aliases_to(row["session_id"]):
            store.alias(alias_id, row["session_id"])
    bf.finish_folds(ready)
    row = _backfill.on_registration(request, row, body) or row
    wake_federation(request, sync=_live_registration_changed(prev_row, row), events=(store is not None and _backfill.latest_id(store, row["session_id"]) != prev_head))
    return _to_info(row)


# -- CLI-mode Session Host reservations (agent-bridge-cli-mode-sessions) -----
#
# An explicit, operator-initiated allocation made *before* a muxed, interactive
# CLI process starts (§allocate-before-launch, §opt-in-not-ambient-default).
# A later live-session registration for the same worktree_id atomically claims
# it (see ``register_live_session`` above); nothing here changes the ordinary
# registration flow's behavior when no reservation was ever created.


@router.post(
    "/cli-mode-reservations/{worktree_id}", response_model=CliModeReservationInfo
)
async def create_cli_mode_reservation(
    worktree_id: str, body: CreateCliModeReservationRequest, request: Request
) -> CliModeReservationInfo:
    db = _db(request)
    if body.worktree_id != worktree_id:
        raise HTTPException(
            status_code=400,
            detail="worktree_id path segment and body must match",
        )
    raise_if_live_end_fenced(worktree_id=worktree_id)
    now = time.time()
    reservation_id = db.create_cli_mode_reservation(
        worktree_id, now=now, ttl_seconds=body.ttl_seconds,
        venue=body.venue.model_dump_json() if body.venue else None,
    )
    if reservation_id is None:
        # One-host-per-cwd-lane (§one-host-per-cwd-lane): a not-yet-expired
        # reservation already holds this worktree.
        raise HTTPException(
            status_code=409,
            detail={"reason": "reservation_active", "worktree_id": worktree_id},
        )
    row = db.get_cli_mode_reservation(worktree_id)
    if row is None:  # pragma: no cover -- write-then-read on the same connection
        raise HTTPException(status_code=500, detail="reservation not persisted")
    return _reservation_info(row)


def _reservation_info(row: dict[str, Any]) -> CliModeReservationInfo:
    return CliModeReservationInfo(**{**row, "venue": _parse_venue(row.get("venue"))})


@router.get(
    "/cli-mode-reservations/{worktree_id}", response_model=CliModeReservationInfo
)
async def get_cli_mode_reservation(
    worktree_id: str, request: Request
) -> CliModeReservationInfo:
    db = _db(request)
    row = db.get_cli_mode_reservation(worktree_id)
    if row is None:
        raise HTTPException(status_code=404, detail="no reservation for worktree")
    return _reservation_info(row)


@router.delete("/cli-mode-reservations/{worktree_id}")
async def release_cli_mode_reservation(
    worktree_id: str,
    request: Request,
    reservation_id: str | None = None,
    unclaimed_only: bool = False,
) -> dict[str, int]:
    """Release a reservation; with ``?reservation_id=`` only that exact one
    (compare-and-delete), never a newer reservation created since. With
    ``?unclaimed_only=true``, atomically leave already-claimed reservations
    intact."""
    db = _db(request)
    removed = db.release_cli_mode_reservation(
        worktree_id, reservation_id=reservation_id, unclaimed_only=unclaimed_only,
    )
    return {"removed": removed}


@router.get("", response_model=LiveSessionListResponse)
async def list_live_sessions(
    request: Request,
    worktree_id: str | None = None,
    include_dead: bool = False,
) -> LiveSessionListResponse:
    """List registered live interactive CLI sessions (optionally by worktree).

    Hides terminal ``expired`` / ``taken-over`` rows by default (they self-clean
    via the reaper's purge, #3144); pass ``?include_dead=true`` to see them.
    ``wedged`` sessions (process alive, heartbeat stalled, #3145) are shown.
    """
    db = _db(request)
    rows = db.list_live_sessions(worktree_id=worktree_id, include_dead=include_dead)
    return LiveSessionListResponse(live_sessions=await read_live_infos(request.app.state, rows, _to_info))


@router.get("/resolve", response_model=LiveSessionInfo)
async def resolve_live_session(handle: str, request: Request, qualified_peer: bool = False) -> LiveSessionInfo:
    """Resolve exact IDs or fresh handles with passive canonical owner scope.

    This literal route precedes ``/{session_id}``; no lifecycle effect is added.
    """
    _db(request)
    from ..bridge_inventory import BridgeSelectionError
    from ..represented_scope import resolve_registration

    try:
        row = resolve_registration(
            request.app.state, handle, now=time.time(), qualified_peer=qualified_peer,
        )
    except BridgeSelectionError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.reason) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if row is None:
        raise HTTPException(
            status_code=404, detail="no live session for handle"
        )
    return (await read_live_infos(request.app.state, [row], _to_info))[0]


@router.get("/result-target", response_model=LiveResultTarget)
def resolve_live_result_target(handle: str, request: Request) -> LiveResultTarget:
    """Resolve an exact session or readable live/wedged worktree target."""
    row, inspection_id = resolve_registration_target(_db(request), handle)
    if row is None:
        raise HTTPException(
            status_code=404, detail="no represented result target for handle"
        )
    return LiveResultTarget(
        **_to_info(row).model_dump(), message_inspection_session_id=inspection_id,
    )


@router.get("/{session_id}", response_model=LiveSessionInfo)
async def get_live_session(session_id: str, request: Request) -> LiveSessionInfo:
    """Fetch a single registered live interactive CLI session."""
    db = _db(request)
    row = db.get_live_session(session_id)
    if row is None:
        raise HTTPException(status_code=404, detail="live session not found")
    return (await read_live_infos(request.app.state, [row], _to_info))[0]


@router.get(
    "/{session_ref}/result",
    response_model=DelegatedResultSnapshot,
)
def get_live_result_snapshot(
    session_ref: str,
    request: Request,
    position: str | None = Query(default=None, max_length=2048),
    max_items: int = Query(default=DEFAULT_MAX_ITEMS, ge=1, le=MAX_MAX_ITEMS),
    max_text_chars: int = Query(
        default=DEFAULT_MAX_TEXT_CHARS, ge=256, le=MAX_MAX_TEXT_CHARS
    ),
    native_only: bool = Query(default=False),
) -> DelegatedResultSnapshot:
    """Return a bounded reduced-fidelity result for a represented session."""
    db = _db(request)
    row = _resolve_registration(db, session_ref)
    if row is None:
        raise HTTPException(status_code=404, detail="live session not found")
    log, history = _result_history(request, row["session_id"])
    retired_ids = frozenset(db.live_session_aliases_to(row["session_id"]))
    position = retarget(position, history)
    if log is None:
        log = EventLog(
            session_id=row["session_id"],
            worktree_id=row.get("worktree_id"),
            telemetry_source="represented",
        )
    try:
        return build_represented_result_snapshot(
            db=db,
            registration=_to_info(row).model_dump(mode="json"),
            event_log=log,
            requested_ref=session_ref,
            position=position,
            max_items=max_items,
            max_text_chars=max_text_chars,
            retired_ids=retired_ids,
            inbox=db.inspect_live_inbox(row["session_id"], max_items + 1),
            native_only=native_only,
        )
    except ResultHistoryChangedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ResultTokenError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/{session_ref}/result/detail")
def get_live_result_detail(
    session_ref: str,
    request: Request,
    ref: str = Query(max_length=2048),
) -> dict[str, Any]:
    """Resolve a process-lifetime represented result detail reference."""
    db = _db(request)
    row = _resolve_registration(db, session_ref)
    if row is None:
        raise HTTPException(status_code=404, detail="live session not found")
    # The log and its merge map from one snapshot: a merge still copying
    # events would otherwise leave a valid reference with no map (409).
    log, history = _result_history(request, row["session_id"])
    if log is None:
        raise HTTPException(
            status_code=404,
            detail="represented event history is no longer available",
        )
    ref = retarget(ref, history) or ref
    try:
        return expand_represented_result_ref(
            event_log=log,
            session_id=row["session_id"],
            token=ref,
            retired_ids=frozenset(db.live_session_aliases_to(row["session_id"])),
        )
    except ResultHistoryChangedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ResultTokenError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        detail = str(exc.args[0]) if exc.args else "Result detail is unavailable"
        raise HTTPException(status_code=404, detail=detail) from exc


@router.post("/{session_id}/progress", response_model=LiveSessionInfo)
async def record_live_progress(
    session_id: str, body: LiveProgressRequest, request: Request
) -> LiveSessionInfo:
    """Record an operator-driven session's progress beat (Phase 7 Slice 7c).

    The live-session analogue of the dispatched-task progress beat: a bounded,
    latest-only status line the agent emits (via a tool call) when the extension
    nudges it. ``session_id`` may be an exact id or a **worktree handle**, so the
    agent can address itself the same way peers do. 404 if it resolves to no live
    session. Every field is hard-capped so the beat stays a status line.
    """
    db = _db(request)
    now = time.time()
    row = db.resolve_live_session(session_id, now=now)
    if row is None:
        row = db.get_live_session(session_id)
    if row is None:
        raise HTTPException(status_code=404, detail="live session not found")
    snapshot = build_progress_snapshot(
        body.summary, phase=body.phase, blocker=body.blocker, pr=body.pr, ts=now
    )
    db.update_live_progress(
        row["session_id"],
        latest_progress=json.dumps(snapshot, separators=(",", ":")),
        now=now,
    )
    wake_federation(request, sync=True)
    updated = db.get_live_session(row["session_id"])
    return _to_info(updated if updated is not None else row)


@router.delete("/{session_id}")
async def deregister_live_session(
    session_id: str, request: Request,
    pid: int | None = Query(default=None),
    process_started_at: float | None = Query(default=None),
) -> dict[str, Any]:
    """Deregister a live interactive CLI session (best-effort on session exit)."""
    return finish_live_session(
        request,
        session_id,
        pid=pid,
        process_started_at=process_started_at,
        reason="deregister",
        source="extension",
    )


@router.post("/{session_id}/events", response_model=IngestLiveEventsResult, response_model_exclude_none=True)
async def ingest_live_events(
    session_id: str, body: IngestLiveEventsRequest, request: Request, replay: bool = False
) -> IngestLiveEventsResult:
    """Translate and retain SDK events from a registered session's extension."""
    db = _db(request)
    bf = _backfill.backfill(request.app.state)
    registration = await bf.registration_row(db, session_id)
    if registration is None:
        raise HTTPException(status_code=404, detail="live session not found")
    ingress_session_id = session_id
    session_id = registration["session_id"]
    prev_proj = _live_sync_projection(registration)
    store = _store(request)
    raw = [e.model_dump() for e in body.events]
    from ..live_producer_events import ProducerPin
    from ..live_turn_state import (
        apply_live_turn_state,
        apply_replayed_turn_state,
        is_subagent_event,
        snapshot_seen_ids,
    )
    pin = None
    if body.producer is not None:
        pin = ProducerPin.from_registration(registration)
        if pin is None or (pin.pid, pin.process_started_at) != (
            body.producer.pid, body.producer.process_started_at,
        ):
            raise HTTPException(status_code=409, detail="event producer no longer owns this registration")
        if replay and ingress_session_id != session_id:
            return IngestLiveEventsResult(
                session_id=session_id, ingested=0,
                last_id=_backfill.latest_id(store, session_id), replay_accepted=False,
            )

    already_seen = (
        snapshot_seen_ids(store, session_id)
        | bf.held_event_ids(session_id)
        if not replay
        else frozenset()
    )

    def current(original: ProducerPin, release_id: str) -> bool:
        selected = original.renamed(db, release_id)
        return selected is not None and selected.matches(db.get_live_session_exact(release_id))

    admission = _backfill.IngestAdmission(ingress_session_id != session_id, body.history_gap and not replay)
    if pin is not None and admission.history_gap:
        store.producer_turn_evidence.apply(db, pin, [], replay=False, folding=bf.folding, lost_history=True)
    def observe(original: ProducerPin, release_id: str, accepted_events: list[dict[str, Any]],
                held_live: dict[str, dict[str, Any]] | None, history_missing: bool) -> None:
        if admission.capturing and original == pin and release_id == session_id:
            admission.accepted = accepted_events
        selected = original.renamed(db, release_id)
        if selected is not None:
            store.producer_turn_evidence.apply(
                db, selected, accepted_events, replay=replay, folding=bf.folding, held_live=held_live,
                alias_only=admission.alias_only, lost_history=(
                    history_missing or (replay and body.replay_complete is not True)),
            )

    ingested, accepted = _backfill.ingest(
        request, registration, raw, replay=replay, pin=pin, current=current, observed=observe, admission=admission,
        deferred=(lambda: pin.defer_activity(db, raw, already_seen))
        if pin is not None and ingress_session_id == session_id else None,
    )
    admission.capturing = False
    if pin is not None and not current(pin, session_id):
        destination = await bf.finish_ingest(db, pin, admission, raw, already_seen) if not replay else None
        if destination is None:
            raise HTTPException(status_code=409, detail="event producer no longer owns this registration")
        record_consumption(db, ingress_session_id, raw)
        wake_federation(request, sync=True, events=ingested > 0)
        return IngestLiveEventsResult(session_id=destination.session_id, ingested=ingested,
                                      last_id=_backfill.latest_id(store, destination.session_id))
    if pin is not None and not replay and raw and ingress_session_id == session_id:
        pin.renew_lease(db, time.time())
    record_consumption(db, ingress_session_id, raw)
    if replay:
        if pin is None:
            apply_replayed_turn_state(db, store, session_id, registration, raw, accepted=accepted)
        cur_proj = _live_sync_projection(db.get_live_session(session_id))
        wake_federation(request, sync=(bool(accepted) and cur_proj != prev_proj), events=ingested > 0)
        return IngestLiveEventsResult(session_id=session_id, ingested=ingested,
                                      last_id=_backfill.latest_id(store, session_id), replay_accepted=accepted)
    record_live_subagent_events(session_id, raw, already_seen=already_seen)
    if pin is not None and ingress_session_id != session_id:
        cur_proj = _live_sync_projection(db.get_live_session(session_id))
        wake_federation(request, sync=(cur_proj != prev_proj), events=ingested > 0)
        return IngestLiveEventsResult(
            session_id=session_id, ingested=ingested, last_id=_backfill.latest_id(store, session_id),
        )
    from ..status_producers import represented
    represented(db, session_id, raw)
    if pin is None:
        apply_live_turn_state(
            db, store, session_id, raw, now=time.time(), already_seen=already_seen
        )
    log = store.get(session_id)
    if pin is None and log is not None and any(
        ev["type"] == "tool.execution_start" and not is_subagent_event(ev) for ev in raw
    ) and log.active_tool_call(include_nested=False) is not None:
        legacy_pin = ProducerPin.from_registration(registration)
        if legacy_pin is not None and ingress_session_id == session_id:
            store.producer_turn_evidence.note_legacy_open_tool(db, legacy_pin, folding=bf.folding)
    beat = progress_from_events(
        raw, _parse_progress(registration.get("latest_progress")), ts=time.time(),
    )
    if beat is not None:
        db.update_live_progress(
            session_id, latest_progress=json.dumps(beat, separators=(",", ":")),
            now=time.time(),
        )
    cur_proj = _live_sync_projection(db.get_live_session(session_id))
    wake_federation(request, sync=(cur_proj != prev_proj), events=ingested > 0)
    last_id = log.latest_id if log is not None else 0
    return IngestLiveEventsResult(
        session_id=session_id, ingested=ingested, last_id=last_id
    )


@router.get("/{session_id}/events")
async def stream_live_events(
    session_id: str, request: Request, after: int | None = None,
    continuity_id: str | None = None,
) -> StreamingResponse:
    """SSE stream of a represented live session's translated events.

    Reuses the exact same ``_sse_event_stream`` helper the ACP sessions use, so
    NF's existing ``EventSource`` consumer reads a represented session
    identically to a bridge-owned one -- read-only: there is no turn/stop/cursor
    surface here, and permission events arrive unanswerable. Starts from
    ``?after=<id>`` (default 0 = the whole in-memory tail).

    ``X-Agent-Bridge-Continuity`` names the log the ids are numbered on, and an
    in-band ``continuity`` event names the new one when the stream follows a
    session-id change into a merged log. A reconnect that passes that name back
    as ``?continuity_id=`` has its ``after`` translated to the merged numbering.
    """
    db = _db(request)
    registration = db.get_live_session(session_id)
    if registration is None:
        raise HTTPException(status_code=404, detail="live session not found")
    session_id = registration["session_id"]
    store = _store(request)
    log = store.get_or_create(
        session_id, worktree_id=registration.get("worktree_id")
    )
    start = translate_reconnect_cursor(store, log, continuity_id, after or 0)
    shim = _RepresentedSession(session_id=session_id, event_log=log, store=store)
    server = getattr(request.app.state, "uvicorn_server", None)
    # One snapshot for the header and the announcer: an empty log gains its
    # continuity with its first event, which must then be announced in-band.
    initial_continuity = log.continuity_id

    async def _announcing_continuity(stream: AsyncIterator[str]) -> AsyncIterator[str]:
        announced = initial_continuity
        async for chunk in stream:
            following = getattr(shim.event_log, "followed_continuity_id", announced)
            if following and following != announced:
                note = {"continuity_id": following}
                moved = getattr(shim.event_log, "translated_cursor", None)
                if moved is not None:
                    note["after"] = moved  # the reader's cursor, renumbered with it
                elif announced is None:
                    note["after"] = start  # an empty log's first event: the cursor the header couldn't carry
                announced = following
                yield f"event: continuity\ndata: {json.dumps(note)}\n\n"
            yield chunk
            if "\nevent: session_ended\n" in chunk or chunk.startswith("event: session_ended\n"):
                return

    return StreamingResponse(
        _announcing_continuity(_sse_event_stream(
            shim,
            start,
            server=server,
            is_disconnected=getattr(request, "is_disconnected", None),
            mgr=None,
        )),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            **({"X-Agent-Bridge-Continuity": initial_continuity,
                "X-Agent-Bridge-Cursor": str(start)} if initial_continuity else {}),
        },
    )


def _existing_startup_kind(db: Database, key: str, expectation: PluginReadinessRequest) -> str | None:
    return live_startup_controls.existing_startup_kind(db, key, expectation)


@router.post("/{session_id}/messages", response_model=SendMessageResult)
async def post_live_message(
    session_id: str, body: SendMessageRequest, request: Request
) -> SendMessageResult:
    """Durably admit an attributed inbox envelope and return its send receipt.

    Optional reply waiting observes this message's root-input consumption
    followed by assistant text and completion. Timeout is not a failed send.
    Capture the represented head before enqueue; SDK acceptance and consumption
    remain distinct stages.
    """
    if body.kind.startswith("control:"):
        raise HTTPException(
            status_code=400,
            detail="control kinds are reserved; use the session's control routes (e.g. /mode)",
        )
    if body.kind.startswith("startup:"):
        raise HTTPException(400, detail="startup kinds require typed Bridge-owned acquisition")
    db = _db(request)
    now = time.time()
    target = db.get_live_session(session_id)
    target_session_id = target["session_id"] if target is not None else session_id
    raise_if_live_end_fenced(session_id=target_session_id, worktree_id=target.get("worktree_id") if target else None)
    message_kind = body.kind
    expected_session_id = body.expected_session_id
    if body.plugin_readiness is not None:
        message_kind, expected_session_id = await live_startup_controls.startup_message(
            db, body, target, session_id,
            existing_kind=_existing_startup_kind, wait_readiness=wait_plugin_readiness,
        )
        now = time.time()

    # Ordinary acceptance records the exact selected conversation, not a lease
    # on its current receiver. Consumer admission independently fences effects.
    after = 0
    if body.wait:
        # Capture the represented head WITHOUT creating a store entry -- a
        # rejected send must not leak a permanent LiveEventStore log for a
        # stale/absent id. get_or_create is deferred until after the enqueue
        # succeeds below.
        existing_log = _store(request).get(target_session_id)
        after = existing_log.latest_id if existing_log is not None else 0

    from .live_inbox import enqueue_message

    message_id, reason = await asyncio.to_thread(
        enqueue_message, request, db, session_id, body, kind=message_kind,
        expected_session_id=expected_session_id, now=now,
    )
    duplicate = reason == "duplicate"
    if duplicate:
        reason = None
    if reason == "not_found":
        raise HTTPException(status_code=404, detail="live session not found")
    if reason == "stale":
        raise HTTPException(
            status_code=409,
            detail=(
                f"live session {target_session_id} is no longer fresh (it ended, was "
                "reaped, or was taken over); refusing delivery"
            ),
        )
    if reason is not None and reason.startswith("superseded:"):
        current = reason.split(":", 1)[1]
        raise HTTPException(
            status_code=409,
            detail=(
                f"live session {session_id} was superseded by {current}; "
                "refusing delivery"
            ),
        )
    if reason is not None and reason.startswith("expected_mismatch:"):
        current = reason.split(":", 1)[1]
        raise HTTPException(
            status_code=409,
            detail=(
                f"expected live session {body.expected_session_id} is not the "
                f"current live registration (current is {current or 'none'}); "
                "refusing delivery"
            ),
        )
    if reason == "idempotency_conflict":
        raise HTTPException(
            status_code=409,
            detail=(
                f"idempotency key {body.idempotency_key!r} is already bound "
                "to a different live-message request"
            ),
        )
    if message_id is None:  # defensive: unreachable when reason is None
        raise HTTPException(status_code=500, detail="enqueue produced no id")
    admitted_receipt, receipt_current = admission_evidence(
        db, session_id, message_id, now, duplicate
    )
    if admitted_receipt:
        target_session_id = admitted_receipt.session_id

    if not body.wait or duplicate or not receipt_current:
        # A duplicate enqueued nothing, so there is no new turn to wait for:
        # waiting would block, or attach an unrelated later turn as its reply.
        return SendMessageResult(
            session_id=target_session_id, message_id=message_id, duplicate=duplicate,
            receipt=admitted_receipt,
            receipt_current=receipt_current,
            receipt_error=None if receipt_current else "live-message receipt is no longer retained",
        )

    store = _store(request)
    registration = db.get_live_session(target_session_id) or {}
    log = existing_log or store.get_or_create(
        target_session_id, worktree_id=registration.get("worktree_id")
    )
    reply = await await_turn_reply(
        log, after=after, timeout=body.wait_timeout, message_id=message_id
    )
    current_receipt = db.live_message_receipt(target_session_id, message_id)
    if current_receipt:
        target_session_id = current_receipt["session_id"]
    return SendMessageResult(
        session_id=target_session_id,
        message_id=message_id,
        duplicate=duplicate,
        replied=bool(reply["replied"]),
        reply=reply["reply"],
        stop_reason=reply["stop_reason"],
        receipt=LiveMessageReceipt(**current_receipt) if current_receipt else admitted_receipt,
        receipt_current=current_receipt is not None,
        receipt_error=None if current_receipt else "live-message receipt is no longer retained",
        reply_correlation="post_consumption_turn",
    )


#: How often ``POST /mode`` checks whether the extension applied the change.
MODE_POLL_SECONDS = 0.25


@router.post("/{session_id}/plugin-readiness", response_model=PluginReadinessResult)
async def plugin_readiness(
    session_id: str, body: PluginReadinessRequest, request: Request,
) -> PluginReadinessResult:
    live_startup_controls.require_original_control_target(_db(request), session_id)
    try:
        return await wait_plugin_readiness(_db(request), session_id, body)
    except PluginReadinessError as exc:
        raise HTTPException(409, detail={"code": "plugins_not_ready", "reason": str(exc)}) from exc


@router.post("/{session_id}/mode", response_model=SetModeResult)
async def set_live_mode(
    session_id: str, body: SetModeRequest, request: Request
) -> SetModeResult:
    """Switch a live session's agent mode, as ``/autopilot on`` or ``/plan``
    would from its own terminal (ACP's ``session/set_mode``).

    The change is queued as a session control that the session's extension
    claims from ``/controls`` (never from ``/messages``, so an extension that
    predates controls can't deliver it as a prompt), applies through the CLI's
    own ``session.rpc.mode.set``, and reports through ``/controls/ack``. The
    claim orders the two sides: at ``wait_timeout`` an unclaimed control is
    withdrawn (``withdrawn``: it never applies later); a claimed one is waited
    on briefly for its outcome, else reported ``in_flight`` (it may still apply).
    """
    return await live_startup_controls.set_live_mode(
        _db(request), session_id, body, wait_readiness=wait_plugin_readiness,
        poll_seconds=MODE_POLL_SECONDS, claimed_grace_seconds=CLAIMED_CONTROL_GRACE_SECONDS,
        mode_control=SET_MODE_CONTROL, ready_mode_control=SET_MODE_READY_CONTROL,
    )


@router.get("/{session_id}/controls", response_model=LiveMessageListResponse)
async def list_live_controls(
    session_id: str, request: Request, readiness_only: bool = False,
) -> LiveMessageListResponse:
    """Claim pending session controls (a mode change), oldest-first: the
    extension's control poll. Each is returned once; the extension applies it
    and reports the outcome through ``/controls/ack``."""
    db = _db(request)
    row = db.get_live_session(session_id)
    if row is None:
        raise HTTPException(status_code=404, detail="live session not found")
    target_session_id = row["session_id"]
    rows = await asyncio.to_thread(
        claim_live_controls_fenced, db, target_session_id, time.time(), CONTROL_MAX_AGE_SECONDS,
        **({"readiness_only": True} if readiness_only else {}),
    )
    return LiveMessageListResponse(
        messages=[
            LiveMessage(
                id=r["id"], sender=r["sender"], body=r["body"],
                kind=r.get("kind") or SET_MODE_CONTROL, created_at=r["created_at"],
            )
            for r in rows
        ]
    )


@router.post("/{session_id}/controls/ack", response_model=AckMessagesResult)
async def ack_live_controls(
    session_id: str, body: ControlAckRequest, request: Request
) -> AckMessagesResult:
    """Record the outcome of claimed controls (``applied``, else ``rejected``).
    Only controls are settled here, and only once claimed; unlike a message
    ack, it doesn't mark the session busy: a mode change starts no turn."""
    db = _db(request)
    row = db.get_live_session(session_id)
    if row is None:
        raise HTTPException(status_code=404, detail="live session not found")
    target_session_id = row["session_id"]
    if body.plugin_readiness is not None:
        if len(body.ids) != 1:
            raise HTTPException(400, detail="readiness acknowledgment requires one control")
        control = db.live_control_state(target_session_id, body.ids[0], include_body=True)
        if control is None or control.get("kind") != READINESS_CONTROL:
            raise HTTPException(400, detail="not a readiness control")
        expected = json.loads(control["body"])
        if (
            body.plugin_readiness.session_id != expected["expected_session_id"]
            or body.plugin_readiness.selection_digest != expected["selection_digest"]
        ):
            raise HTTPException(409, detail="readiness acknowledgment context changed")
    acked = db.ack_live_messages(
        target_session_id, body.ids, now=time.time(), controls=True,
        outcome=body.plugin_readiness.model_dump_json() if body.plugin_readiness is not None
        else "applied" if body.applied else "rejected",
    )
    return AckMessagesResult(acked=acked)


@router.get("/{session_id}/messages", response_model=LiveMessageListResponse)
async def list_live_messages(
    session_id: str, request: Request, plugin_readiness: bool = False, exact_native: bool = False,
) -> LiveMessageListResponse:
    """Pending (undelivered) messages for a live session, oldest-first.

    This is the extension's inbox **poll**: it drains these, injects each via
    the native session, then acks after observing consumption. 404 if the
    session is not registered.
    """
    db = _db(request)
    row = db.get_live_session(session_id)
    if row is None:
        raise HTTPException(status_code=404, detail="live session not found")
    target_session_id = row["session_id"]
    if live_end_fence_active(target_session_id):
        return LiveMessageListResponse(messages=[])
    rows = db.list_pending_live_messages(
        target_session_id, exact_native=exact_native, plugin_readiness=plugin_readiness,
    )
    messages = []
    for r in rows:
        if r["exact_session"] and not exact_native:
            continue
        readiness = None
        kind = r.get("kind") or "prompt"
        if kind.startswith("startup:prompt:"):
            if not plugin_readiness:
                continue
            readiness = live_startup_controls.startup_readiness(db, target_session_id, kind)
        messages.append(LiveMessage(
                id=r["id"],
                sender=r["sender"],
                body=r["body"],
                reply_to=r.get("reply_to"),
                kind=kind,
                delivery=r.get("delivery") or "queue",
                created_at=r["created_at"],
                plugin_readiness=readiness,
                exact_session=bool(r["exact_session"]),
                original_session_id=r["session_id"] if r["exact_session"] else None,
        ))
    return LiveMessageListResponse(messages=messages)


@router.post("/{session_id}/messages/ack", response_model=AckMessagesResult)
async def ack_live_messages(
    session_id: str, body: AckMessagesRequest, request: Request
) -> AckMessagesResult:
    """Mark delivered messages acked after the extension observes native consumption.

    Idempotent and scoped to ``session_id``: re-acking an already-delivered id
    is a no-op, so a redelivered ack never errors or double-counts.
    """
    from ..legacy_inbox import owns

    db = _db(request)
    row = db.get_live_session(session_id)
    if row is None and not owns(db, session_id, body.ids):
        raise HTTPException(status_code=404, detail="live session not found")
    target_session_id = row["session_id"] if row else session_id
    now = time.time()
    acked = db.ack_live_messages(session_id, body.ids, now=now)
    if acked:
        # An ACK arriving after consumption must not overwrite a later idle
        # boundary. Unconsumed acceptance still reserves the upcoming turn.
        db.mark_live_message_acceptance_busy(target_session_id, body.ids, now)
    return AckMessagesResult(acked=acked)
