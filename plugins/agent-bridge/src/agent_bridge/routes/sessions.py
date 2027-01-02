"""Session API endpoints -- /api/v1/sessions/*."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import TYPE_CHECKING, Any, Literal, cast

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from .. import elevated
from ..container_fleet_context import container_fleet_context, retain_fleet_context
from ..attention_wait import (
    AttentionHistoryChangedError,
    AttentionTokenError,
    attention_position_session_id,
    evaluate_owned_attention,
)
from ..models import (
    AttentionReason,
    AttentionWaitResponse,
    CursorAckRequest,
    CursorInfo,
    DelegatedResultSnapshot,
    ResyncSessionResponse,
    SessionInfo,
    SessionListResponse,
    StartSessionResponse,
)
from ..result_snapshot import (
    DEFAULT_MAX_ITEMS,
    DEFAULT_MAX_TEXT_CHARS,
    MAX_MAX_ITEMS,
    MAX_MAX_TEXT_CHARS,
    expand_owned_result_ref,
)
from ..session_manager import (
    DaemonDrainingError,
    ProviderTargetRefreshError,
    SessionBusyError,
    SessionConflictError,
)
from ..result_tokens import ResultHistoryChangedError, ResultTokenError
from ..result_identity import ResultIdentityChangedError
from ..native_result_snapshot import build_owned_result_snapshot
from ..session_status import SessionStatus
from ..session_start_models import StartSessionRequest
from ..transport import SpawnTarget
from ..remote_acp_config import is_remote_address
from ..session_start_selection import find_reusable_caller_session as _find_reusable_session
from ..worktree_head import resolve_head
from ..preference_requests import apply_request_preferences, reused_preference_source
from ..dispatch_origin import inspect as inspect_dispatch_origin
from ..persisted_session_views import persisted_session_info as _persisted_session_info
from ..subtree_targeting import session_isolation_readback as _isolation_readback
from ..pending_stop import StopUnconfirmedError
from ._start_refusals import LocalLaunchPreparationError, start_refusal
from .event_pages import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT, events_before_page, rows_to_events as _rows_to_events
from .prompts import (  # noqa: F401 -- preserved public route imports
    clear_pending_queue,
    get_pending_queue,
    remove_pending_prompt,
    router as prompt_router,
    submit_native_bound_prompt,
    submit_prompt,
)
from .answers import (  # noqa: F401 -- preserved public route imports
    answer_ask_user, answer_permission, router as answer_router,
)
from .relationships import (  # noqa: F401 -- preserved public route imports
    inspect_relationship, relationship_verification, start_remote_session,
    router as relationship_router,
)
from .session_resume import (  # noqa: F401 -- preserved public route imports
    inspect_retained_recovery, resume_session, router as resume_router,
)

if TYPE_CHECKING:
    from ..session_manager import Session, SessionManager

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/sessions", tags=["sessions"])
router.include_router(prompt_router)
router.include_router(answer_router)
router.include_router(relationship_router)
router.include_router(resume_router)

# Sentinel cursor key for callers with no caller_id -- keeps delivery_cursors'
# primary key non-null while giving anonymous callers a shared resume point.
_CURSOR_DEFAULT_KEY = "__default__"


def _cursor_key(caller_id: str | None) -> str:
    """Normalize a caller_id into a non-null delivery_cursors key."""
    return caller_id if caller_id else _CURSOR_DEFAULT_KEY


def _controlled_cursor_key(caller_id: str | None) -> str:
    """Require a distinct caller identity for continuity-qualified delivery."""
    if not caller_id:
        raise HTTPException(
            status_code=422,
            detail="controlled cursor operations require caller_id",
        )
    if caller_id == _CURSOR_DEFAULT_KEY:
        raise HTTPException(
            status_code=422,
            detail="caller_id is reserved for legacy anonymous delivery",
        )
    return caller_id


def _resolve_result_session(mgr: SessionManager, ref: str) -> Session | None:
    """Resolve an owned session or authoritative worktree handle."""
    session = mgr.get_session(ref)
    if session is not None:
        return session
    ownership = mgr.db.get_worktree_ownership(ref)
    candidates = [
        item for item in mgr.list_sessions()
        if item.target.worktree_id == ref
    ]
    if ownership:
        owned = mgr.get_session(ownership.get("session_id") or "")
        if owned is not None and owned.status in {
            SessionStatus.RUNNING,
            SessionStatus.IDLE,
        }:
            return owned
    live_session_id = mgr.db.current_represented_session_for_worktree(
        ref, now=time.time()
    )
    if live_session_id:
        raise HTTPException(
            status_code=409,
            detail=(
                "The authoritative worktree head is a represented session; "
                "use the represented result surface or the result CLI's "
                "automatic target selection"
            ),
        )
    if ownership is None and not candidates:
        return None

    candidate_rows = {
        item.session_id: mgr.db.get_session(item.session_id) or {}
        for item in candidates
    }
    lineage_heads = [
        item
        for item in candidates
        if not candidate_rows[item.session_id].get("successor_id")
    ]
    if len(lineage_heads) == 1:
        return lineage_heads[0]
    if len(candidates) == 1:
        return candidates[0]

    # Multiple unlinked owned candidates: consult the ground-layer
    # authority only for this exceptional case.
    head = resolve_head(ref)
    if head.tracked:
        if not head.head_session:
            raise HTTPException(
                status_code=409,
                detail="The worktree has no current authoritative session head",
            )
        session = mgr.get_session(head.head_session)
        if session is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "The authoritative worktree head is a represented session; "
                    "use the represented result surface or the result CLI's "
                    "automatic target selection"
                ),
            )
        return session
    raise HTTPException(
        status_code=409,
        detail=(
            "The authoritative owned session head could not be resolved "
            "without guessing"
        ),
    )


def _tool_progress_sse(active: dict[str, Any], now: float) -> str:
    """Frame an in-flight tool call as a cursor-neutral SSE *comment*.

    ``active`` is :meth:`EventLog.active_tool_call`'s return value. The
    line is an SSE comment (``: tool_progress <json>``), not an
    ``event:``/``data:`` block -- invisible to spec-compliant
    ``EventSource`` consumers, and cannot carry an ``id:``. Pure transport
    liveness, telling a watcher what the remote is doing without injecting
    a synthetic event into the durable, replayable event stream. Only the
    CLI renderer parses it; HTTP consumers ignore it for free.
    """
    progress = dict(active)
    started = progress.pop("started_at", None)
    if started is not None:
        progress["elapsed_s"] = max(0.0, now - started)
    # JSON is single-line (newlines escaped), so the comment stays one line.
    payload = json.dumps(progress)
    return f": tool_progress {payload}\n\n"


_TERMINAL_STATUSES = frozenset({SessionStatus.STOPPED, SessionStatus.ENDED, SessionStatus.FAILED})


def _control_sse(code: str, message: str, **details: Any) -> str:
    """Frame a cursor-neutral subscription control signal."""
    payload = {
        "code": code,
        "message": message,
        "action": "full_reconcile",
        **details,
    }
    return (
        "event: bridge_control\n"
        f"data: {json.dumps(payload, separators=(',', ':'))}\n\n"
    )


async def _sse_event_stream(  # noqa: ANN001
    session: Any,
    start: int,
    *,
    server: Any,
    is_disconnected: Callable[[], Awaitable[bool]] | None,
    mgr: Any = None,
    signal_gaps: bool = False,
    expected_continuity_id: str | None = None,
    heartbeat_interval: float = 30.0,
) -> AsyncIterator[str]:
    """The SSE event generator for ``GET /{id}/events`` (extracted for testing).

    Streams durable events past ``start``; on each quiet ``wait_for_events``
    return it emits a liveness beat (tool-progress or heartbeat). It
    **closes promptly on daemon shutdown or client disconnect**: it races
    the (up to 30s) event wait against a fine poll of uvicorn's
    ``server.should_exit`` -- without this a long-lived stream pins
    graceful shutdown open until systemd's TimeoutStopSec SIGKILL (#1789).
    While live it counts as an active **subscriber** (#1826) via
    ``mgr.add_subscriber``/``remove_subscriber`` so the idle reaper never
    reaps a session someone is watching. The decrement is in a ``finally``.
    """
    cursor = start
    # Direct calls may pass FastAPI's Query default; only a real string names a continuity.
    expected_continuity_id = expected_continuity_id if isinstance(expected_continuity_id, str) else None
    # A read-only stream naming a continuity is fenced too, but keeps id-less status frames.
    check_continuity = signal_gaps or expected_continuity_id is not None
    continuity_id = (
        getattr(session.event_log, "continuity_id", None)
        if check_continuity
        else None
    )
    if (
        check_continuity
        and expected_continuity_id is not None
        and expected_continuity_id != continuity_id
    ):
        yield _control_sse(
            "cursor_invalidated",
            "the authoritative event log continuity changed",
            prior_continuity_id=expected_continuity_id,
            continuity_id=continuity_id,
        )
        return

    if mgr is not None:
        # Count on this exact object: the registry may already hold a replacement.
        session.subscriber_count += 1
    reported_status = getattr(getattr(session, "status", None), "value", None)
    seen_refresh = getattr(session, "refreshed_status", None)

    def _status_notice(delivered: list[Any]) -> str | None:
        # An inherited refresh's status (e.g. ENDED) need not have a durable event. Report only a
        # status a refresh applied, once caught up; id-less frames stay off cursor-controlled streams.
        nonlocal reported_status, seen_refresh
        for e in delivered:
            if e.event == "session_state_changed" and e.data.get("status"):
                reported_status = e.data["status"]
        refreshed = getattr(session, "refreshed_status", None)
        if signal_gaps or refreshed is None or refreshed == seen_refresh or session.event_log.latest_id > cursor:
            return None
        seen_refresh, status = refreshed, refreshed[1]
        if status not in _TERMINAL_STATUSES or status is not session.status or status.value == reported_status:
            return None
        reported_status = status.value
        return f"event: session_status\ndata: {json.dumps({'data': {'status': status.value}})}\n\n"

    def _shutting_down() -> bool:
        return bool(server is not None and getattr(server, "should_exit", False))

    async def _closing() -> bool:
        if _shutting_down():
            return True
        if is_disconnected is not None:
            with contextlib.suppress(Exception):
                if await is_disconnected():
                    return True
        return False

    try:
        while True:
            if await _closing():
                return
            wait_snapshot = getattr(
                session.event_log, "wait_for_events_snapshot", None
            )
            if callable(wait_snapshot):
                wait_task = asyncio.ensure_future(
                    wait_snapshot(cursor, timeout=heartbeat_interval)
                )
            else:
                wait_task = asyncio.ensure_future(
                    session.event_log.wait_for_events(
                        cursor, timeout=heartbeat_interval
                    )
                )
            while True:
                done, _pending = await asyncio.wait({wait_task}, timeout=0.5)
                if done:
                    break
                if await _closing():
                    wait_task.cancel()
                    with contextlib.suppress(BaseException):
                        await wait_task
                    return
            wait_result = wait_task.result()
            if getattr(session.event_log, "source_unavailable", False) is True:
                yield _control_sse("source_unavailable", "the inherited event source is no longer available")
                return
            if (
                isinstance(wait_result, tuple)
                and len(wait_result) == 2
            ):
                current_continuity_id, events = wait_result
            else:
                events = wait_result
                current_continuity_id = (
                    getattr(session.event_log, "continuity_id", None)
                    if check_continuity
                    else None
                )
            if check_continuity and current_continuity_id != continuity_id:
                if continuity_id is None and cursor == 0 and events:
                    continuity_id = current_continuity_id
                else:
                    yield _control_sse(
                        "cursor_invalidated",
                        "the authoritative event log was rebuilt",
                        prior_continuity_id=continuity_id,
                        continuity_id=current_continuity_id,
                    )
                    return
            if events:
                if check_continuity and events[0].id != cursor + 1:
                    yield _control_sse(
                        "replay_gap",
                        "the authoritative event stream is not contiguous",
                        after=cursor,
                        next_event_id=events[0].id,
                        continuity_id=continuity_id,
                    )
                    return
                for evt in events:
                    if check_continuity:
                        current_continuity_id = getattr(
                            session.event_log, "continuity_id", None
                        )
                        if current_continuity_id != continuity_id:
                            yield _control_sse(
                                "cursor_invalidated",
                                "the authoritative event log was rebuilt",
                                prior_continuity_id=continuity_id,
                                continuity_id=current_continuity_id,
                            )
                            return
                        if evt.id != cursor + 1:
                            yield _control_sse(
                                "replay_gap",
                                "the authoritative event stream is not contiguous",
                                after=cursor,
                                next_event_id=evt.id,
                                continuity_id=continuity_id,
                            )
                            return
                    event_payload = {
                        "event": evt.event,
                        "data": evt.data,
                        "timestamp": evt.timestamp,
                    }
                    if check_continuity:
                        event_payload["continuity_id"] = continuity_id
                    data = json.dumps(event_payload)
                    yield f"id: {evt.id}\nevent: {evt.event}\ndata: {data}\n\n"
                    cursor = evt.id
            if notice := _status_notice(events):
                yield notice
            if events or notice:
                continue
            # Quiet period -- cursor-neutral liveness beat.
            active = session.event_log.active_tool_call()
            if active:
                yield _tool_progress_sse(active, time.time())
            else:
                yield ": heartbeat\n\n"
    finally:
        if mgr is not None:
            session.subscriber_count = max(0, session.subscriber_count - 1)
            if session.subscriber_count == 0:
                session.touch()


def _session_info(s: Session, manager: SessionManager | None = None) -> SessionInfo:
    """Convert an internal Session to the public SessionInfo model."""
    from datetime import datetime, timezone
    from ..managed_turn_activity import managed_turn_activity
    from ..remote_relationships import inspection
    from ..session_activity import evaluate_session_quiescence

    status, at_rest, liveness = s.public_state()
    q = evaluate_session_quiescence(s, manager)
    is_stopping = bool(getattr(s, "stopping", False) or s.status == SessionStatus.STOPPING or getattr(s, "_stop_settling", False) or getattr(s, "_stopping_count", 0) > 0)
    return SessionInfo(
        **managed_turn_activity(s, status, q, stopping=is_stopping),
        session_id=s.session_id, name=s.name, agent_name=s.agent_name,
        caller_id=s.caller_id, caller_session_id=getattr(s, "caller_session_id", None),
        acp_session_id=s.acp_session_id, durable_session_id=s.acp_session_id or s.session_id,
        target_dir=s.target.cwd, **_isolation_readback(s.target),
        target_type=cast(Literal["local", "ssh", "command", "remote-acp"], s.target.type),
        target_host=s.target.host, project=getattr(s.target, "project", None), worktree_id=s.target.worktree_id,
        dispatch_origin=inspect_dispatch_origin(manager.db.get_session(s.session_id)) if manager else None,
        elevated=s.target.elevated, read_only=False,
        remote_relationship=(inspection(manager, s) if manager is not None and s.target.type == "remote-acp" else None),
        status=SessionStatus.IDLE if is_stopping else status, stopping=is_stopping, resume_queued=bool(getattr(s, "resume_queued", False)), client_running=bool(getattr(s.client, "is_running", False)), pid=s.pid,
        turn_count=s.turn_count, context_size=s.context_size, context_used=s.context_used, context_pct=s.context_pct,
        usage_model=s.usage_model,
        last_usage_at=(datetime.fromtimestamp(s.last_usage_at, tz=timezone.utc).isoformat() if s.last_usage_at else None),
        created_at=datetime.fromtimestamp(s.created_at, tz=timezone.utc),
        updated_at=datetime.fromtimestamp(s.updated_at, tz=timezone.utc),
        last_output_at=(datetime.fromtimestamp(s.last_output_at, tz=timezone.utc).isoformat() if s.last_output_at else None),
        last_heartbeat_at=(datetime.fromtimestamp(s.last_heartbeat_at, tz=timezone.utc).isoformat() if s.last_heartbeat_at else None),
        liveness=liveness, at_rest=at_rest,
        active_background_tasks=q.active_background_tasks, active_background_shells=q.active_background_shells,
        active_schedules=q.active_schedules, active_subscriptions=q.active_subscriptions,
        reattach_pending=q.reattach_pending, quiescent=q.quiescent, busy_reasons=q.busy_reasons,
    )


# Session states considered "alive"/reusable for caller affinity. Terminal
# states are excluded -- reusing one would hand back a no-process session.
def _enforce_worktree_head_guard(
    worktree_id: str, mgr: SessionManager | None = None, *, allow_active_anchor: bool = False,
    head_cache: dict[str, Any] | None = None,
) -> None:
    """Refuse a create into a worktree with an active head or pending handoff."""
    from ..worktree_head import resolve_head

    head = head_cache.get(worktree_id) if head_cache is not None else None
    if head is None:
        head = resolve_head(worktree_id)
        if head_cache is not None: head_cache[worktree_id] = head
    if not head.occupied and not head.pending_handoff:
        return
    pending = head.pending_handoff
    if not pending and head.active and allow_active_anchor:
        return
    if not pending and head.active and head.head_session and mgr is not None:
        from ..placement_admission import known_worktree_session_ids

        if head.head_session not in known_worktree_session_ids(mgr, worktree_id):
            log.warning(
                "worktree %s head guard: asserted head session %s is absent from agent-bridge; permitting create",
                worktree_id, head.head_session,
            )
            return
    raise HTTPException(
        status_code=409,
        detail={
            "reason": (
                "worktree_head_pending" if pending
                else "worktree_head_active"
            ),
            "worktree_id": worktree_id,
            "head_session": head.head_session,
            "head_state": head.state,
            "message": (
                (
                    f"Worktree {worktree_id} has a pending handoff; starting "
                    "another session could race the intended successor. "
                    "Consume or explicitly supersede the handoff, or take "
                    "over per 'override' below."
                )
                if pending else
                (
                    f"Worktree {worktree_id} already has a current session "
                    f"({head.head_session}); starting a new one would run in "
                    "parallel with it. Resolve the incumbent first (reuse / "
                    "handoff / sunset), or take over per 'override' below."
                )
            ),
            "choices": [
                {
                    "action": "reuse",
                    "preferred": True,
                    "description": (
                        "Continue the existing session in-context (resume it) "
                        "rather than creating a new one -- the worktree is "
                        "already yours to take responsibility for."
                    ),
                },
                {
                    "action": "handoff",
                    "description": (
                        "If context is high, have the current session produce a "
                        "handoff, conclude it, then create a fresh session in "
                        "this worktree seeded with that handoff."
                    ),
                },
                {
                    "action": "sunset",
                    "description": (
                        "If the current session is finished/irrelevant, drive it "
                        "to conclusion (finalize); once concluded, a fresh "
                        "create is permitted."
                    ),
                },
            ],
            "override": f"agent-bridge resume {worktree_id} --force",
        },
    )


@router.post("/workspace-creations", response_model=StartSessionResponse)
async def create_workspace(req: StartSessionRequest, request: Request) -> StartSessionResponse:
    if req.creation_key is None:
        raise HTTPException(status_code=422, detail="workspace-creations requires creation_key")
    return await start_session(req, request)


@router.post("", response_model=StartSessionResponse, status_code=201)
async def start_session(req: StartSessionRequest, request: Request) -> StartSessionResponse:
    mgr: SessionManager = request.app.state.session_manager
    try:
        with mgr.start_admission():
            return await _start_session_admitted(req, request)
    except DaemonDrainingError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


async def _start_session_admitted(req: StartSessionRequest, request: Request) -> StartSessionResponse:
    mgr: SessionManager = request.app.state.session_manager
    resolver = getattr(request.app.state, "resolver", None)
    agent_name = req.agent
    if agent_name and not getattr(request.app.state, "ready", True):
        raise HTTPException(
            status_code=503,
            detail="agent-bridge is initializing; retry shortly",
        )
    if agent_name and resolver:
        canonicalize = getattr(resolver, "canonical_agent_name", None)
        if callable(canonicalize):
            canonical = canonicalize(agent_name)
            if isinstance(canonical, str) and canonical:
                agent_name = canonical

    if req.parity_fault:
        from ..protocol import FAILED_ACP_HANDSHAKE_FAULT

        if req.parity_fault != FAILED_ACP_HANDSHAKE_FAULT:
            raise HTTPException(status_code=400, detail="unsupported parity fault")
        if (
            not req.force_new
            or not req.agent
            or not (req.caller_id or "").startswith("venue-parity:")
        ):
            raise HTTPException(
                status_code=403,
                detail="parity start faults require an explicit force-new "
                "venue-parity caller and a named remote target",
            )
        active = [
            session.session_id
            for session in mgr.list_sessions()
            if session.status not in {
                SessionStatus.FAILED,
                SessionStatus.ENDED,
                SessionStatus.STOPPED,
            }
        ]
        if active:
            raise HTTPException(
                status_code=409,
                detail="parity start fault refuses another active managed "
                f"session: {active[0]}",
            )

    if agent_name and is_remote_address(agent_name):
        if req.worktree_writer is not None or req.dispatch_origin is not None:
            raise HTTPException(422, "retained creation writer or dispatch origin requires a local ACP target")
        return await start_remote_session(mgr, req, agent_name)
    if req.remote_session_id is not None:
        raise HTTPException(422, "remote_session_id requires a configured remote ACP target")

    # Caller-affinity reuse: if the caller supplies a caller_id (e.g. a
    # Neuron-Forge worktree GUID) and an alive session already exists for
    # that (agent, caller_id) pair, return it instead of spawning a new
    # one -- makes create idempotent for HTTP consumers. Pass force_new
    # to opt out.
    if req.caller_id and not req.force_new and req.creation_key is None:
        existing = _find_reusable_session(mgr, agent_name, req.caller_id)
        if existing is not None:
            from ..subtree_targeting import check_reusable_session_boundaries
            conflict = check_reusable_session_boundaries(existing, req)
            if conflict is not None:
                raise HTTPException(409, conflict)
            existing_source = reused_preference_source(req, existing)
            return StartSessionResponse(
                session_id=existing.session_id,
                preference_source=existing_source,
                name=existing.name,
                status=existing.status, caller_session_id=getattr(existing, "caller_session_id", None),
                **_isolation_readback(existing.target),
            )

    # Session-lifecycle head guard (agent-fabric
    # `single-current-session-per-worktree`). Creating a session into an
    # existing worktree whose ground-layer head is still `active` would
    # silently spawn a second, parallel session -- refuse it: reuse
    # (preferred), hand off, or sunset the incumbent (`create` has no
    # break-glass; the sole take-over mechanism is `resume ... --force`,
    # agent-bridge-cold-resume Phase 3). Head is *derived* from
    # agent-worktrees; fails open if unreadable. Sibling of
    # `resume_worktree`'s `live_cli_holds_worktree` liveness guard.
    route_head_cache: dict[str, Any] = {}
    if req.worktree_id and req.creation_key is None:
        from ..singleton_anchor import repo_name_from_anchor_key
        await asyncio.to_thread(
            _enforce_worktree_head_guard, req.worktree_id, mgr, head_cache=route_head_cache,
            allow_active_anchor=bool(req.anchor_direct and req.anchor_break_glass == "additional-anchor" and repo_name_from_anchor_key(req.worktree_id)),
        )

    if agent_name:
        if not resolver:
            raise HTTPException(status_code=500, detail="No agent resolver configured -- topology not loaded")
        from ..placement_admission import PlacementAdmissionError
        from ..placement_locality import preflight_anchor_target_before_resolve
        try:
            await preflight_anchor_target_before_resolve(req, agent_name, resolver)
        except PlacementAdmissionError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from exc
        try:
            async with container_fleet_context(agent_name, req):
                target = await resolver.resolve_async(
                    agent_name, sender_repo=req.sender_repo,
                    activate=req.worktree_writer is None and req.dispatch_origin is None,
                    **({"allow_elevation": False} if req.dispatch_origin is not None else {}),
                )
                target = retain_fleet_context(agent_name, target)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except RuntimeError as exc:
            # Provider readiness refusal (e.g. agent-containers not ready, #7708).
            raise HTTPException(status_code=409, detail=str(exc))
        except Exception as exc:
            from ..agent_registry import AmbiguousAgentError
            if isinstance(exc, AmbiguousAgentError):
                raise HTTPException(status_code=409, detail=str(exc))
            raise
        # Session roll: reuse existing worktree instead of creating a new one
        if req.worktree_id:
            target.worktree_id = req.worktree_id
        if req.target_dir:
            target.cwd = req.target_dir
            target.explicit_cwd = True
    else:
        target = SpawnTarget(
            type="local",
            cwd=req.target_dir or ".",
            explicit_cwd=bool(req.target_dir),
        )
    if req.subdir is not None or req.plugin_policy is not None:
        from .. import subtree_targeting

        try:
            subtree_targeting.apply_to_spawn_target(
                target, subdir=req.subdir, plugin_policy=req.plugin_policy,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if req.parity_fault:
        is_remote = (
            isinstance(target.container, dict)
            and bool(target.container.get("name"))
        ) or (
            isinstance(target.codespace, dict)
            and bool(target.codespace.get("name"))
        )
        if not is_remote:
            raise HTTPException(
                status_code=400,
                detail="failed ACP handshake parity requires a structured "
                "container or CodeSpace target",
            )

    request_env, source = apply_request_preferences(req, request.app.state, target)
    from ..placement_admission import PlacementAdmissionError
    from ..placement_locality import enforce_anchor_policy_async
    from ..workspace_creation import start_request
    try:
        allow_additional_anchor, placement_anchor_dir = await enforce_anchor_policy_async(
            req, target, resolver, mgr, agent_name=agent_name, head_cache=route_head_cache,
        )
    except PlacementAdmissionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from exc
    creation = await start_request(
        req, mgr, target, agent_name=agent_name, env=request_env, source=source,
        placement_anchor_dir=placement_anchor_dir, allow_additional_anchor=allow_additional_anchor,
    )
    if creation is not None:
        return creation
    try:
        session = await mgr.start_session(
            target, agent_name=agent_name, caller_id=req.caller_id,
            caller_session_id=req.caller_session_id, mcp_servers=req.mcp_servers,
            copilot_args=req.copilot_args, env_overrides=request_env or None,
            caller_owner_ref=req.caller_owner_ref, model=req.model, effort=req.effort,
            parity_fault=req.parity_fault, placement_anchor_dir=placement_anchor_dir,
            allow_additional_anchor=allow_additional_anchor,
            placement_guarded=target.type == "local",
        )
    except PlacementAdmissionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from exc
    except (DaemonDrainingError, LocalLaunchPreparationError) as exc:
        raise start_refusal(exc, agent_name=agent_name, target_dir=target.cwd, log=log) from exc
    except SessionConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "session_conflict", "message": str(exc),
                "existing_session_id": exc.existing_session_id, "agent_name": exc.agent_name,
            },
        )

    parity_fault_result = None
    if req.parity_fault:
        parity_fault_result = await mgr.finalize_parity_fault_start(
            session,
            req.parity_fault,
        )

    return StartSessionResponse(
        session_id=session.session_id,
        preference_source=source,
        name=session.name,
        status=session.status,
        parity_fault_result=parity_fault_result, caller_session_id=getattr(session, "caller_session_id", None),
        **_isolation_readback(session.target),
    )


@router.get("", response_model=SessionListResponse)
async def list_sessions(request: Request, status: str | None = None) -> SessionListResponse:
    mgr: SessionManager = request.app.state.session_manager
    status = status or None
    primary_sessions = mgr.list_sessions()
    infos = [_session_info(session, mgr) for session in primary_sessions]
    if status is not None:
        infos = [info for info in infos if info.status.value == status]

    # Elevated sessions live in a separate daemon/database; the primary
    # daemon remains their discovery surface after it idle-exits. Rows
    # already represented by a primary relay session are omitted.
    if not elevated.is_subdaemon():
        rows = await asyncio.to_thread(elevated.persisted_session_rows)
        if rows:
            daemon_running = await asyncio.to_thread(
                elevated.is_up, timeout=0.2
            )
            represented = {
                info.acp_session_id for info in infos if info.acp_session_id
            }
            represented.update(info.session_id for info in infos)
            for row in rows:
                if row["id"] in represented:
                    continue
                info = _persisted_session_info(
                    row, daemon_running=daemon_running
                )
                if status is None or info.status.value == status:
                    infos.append(info)

    infos.sort(key=lambda info: info.updated_at, reverse=True)
    return SessionListResponse(sessions=infos)


@router.get("/{session_id}", response_model=SessionInfo)
async def get_session(session_id: str, request: Request, worktree_writer: bool = False) -> Any:
    from ..creation_writer_inspection import session_info

    return await session_info(session_id, request, _session_info, worktree_writer=worktree_writer)


@router.get("/{session_id}/transcript")
async def get_session_transcript(
    session_id: str, request: Request, tail: int | None = Query(default=None, ge=1, le=5000),
) -> dict[str, Any]:
    """Return a bare session's rendered transcript (live ledger first, else cold store)."""
    mgr: SessionManager = request.app.state.session_manager
    session = mgr.get_session(session_id)
    if session is not None:
        status, at_rest, _liveness = session.public_state()
        rows = (
            mgr.db.get_events_before(session.session_id, 2_147_483_647, tail)
            if tail is not None
            else mgr.db.get_events_range(session.session_id, 0, None)
        )
        return {
            "session_id": session.session_id,
            "events": _rows_to_events(rows),
            "meta": {
                "worktree_id": session.target.worktree_id, "status": status.value,
                "read_only": False, "at_rest": at_rest,
            },
        }
    cold = await mgr.fetch_cold_store_session(session_id)
    if cold is None:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    return {
        "session_id": session_id,
        "events": list(cold.events[-tail:] if tail is not None else cold.events),
        "meta": {
            "worktree_id": cold.worktree_id, "status": cold.status,
            "read_only": True, "at_rest": True,
        },
    }


@router.get("/{session_id}/usage")
async def get_session_usage(session_id: str, request: Request) -> Any:
    """Return the full context window usage snapshot for a session."""
    mgr: SessionManager = request.app.state.session_manager
    session = mgr.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    from datetime import datetime, timezone

    status, at_rest, _liveness = session.public_state()
    return {
        "session_id": session.session_id,
        "context_size": session.context_size,
        "context_used": session.context_used,
        "context_pct": session.context_pct,
        "usage_model": session.usage_model,
        "last_usage_at": (
            datetime.fromtimestamp(session.last_usage_at, tz=timezone.utc).isoformat()
            if session.last_usage_at else None
        ),
        "turn_count": session.turn_count,
        "status": status.value,
        "at_rest": at_rest,
    }


@router.get("/{session_id}/status")
async def get_session_status(
    session_id: str, request: Request, caller_id: str | None = None
) -> Any:
    """Compact, single-screen status for a dispatch.

    Returns session state, turn count, delivery-cursor position vs head,
    and the *in-flight tool call with elapsed time* -- otherwise only
    emitted as a cursor-neutral SSE ``: tool_progress`` comment (invisible
    to ``read``), so a watcher could not tell a busy from a hung agent
    without dumping the whole feed (#46.1).
    """
    import time as _time
    from datetime import datetime, timezone

    from ..core_v2.facade_ops import session_for_status
    from ..session_inspection import inspect_session
    from ..session_activity import evaluate_session_quiescence

    mgr: SessionManager = request.app.state.session_manager
    session = session_for_status(mgr, session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    inspection = await inspect_session(session)
    status, at_rest, _liveness = session.public_state()
    active = session.event_log.active_tool_call() if session.event_log else None
    if active and active.get("started_at") is not None:
        active = {**active, "elapsed_s": max(0.0, _time.time() - active["started_at"])}

    head_id, last_acked = await asyncio.to_thread(
        lambda: (mgr.db.get_max_event_id(session_id), mgr.db.get_cursor(_cursor_key(caller_id), session_id)),
    )

    q = evaluate_session_quiescence(session, mgr)
    is_stopping = bool(getattr(session, "stopping", False) or session.status == SessionStatus.STOPPING or getattr(session, "_stop_settling", False) or getattr(session, "_stopping_count", 0) > 0)
    return {
        "session_id": session.session_id, "name": session.name, "agent_name": session.agent_name,
        "caller_id": session.caller_id, "caller_session_id": getattr(session, "caller_session_id", None),
        "target_dir": session.target.cwd, **_isolation_readback(session.target),
        "status": status.value, "at_rest": at_rest, "stopping": is_stopping,
        "resume_queued": bool(getattr(session, "resume_queued", False)),
        "client_running": bool(session.client and session.client.is_running),
        "turn_count": session.turn_count, "context_pct": session.context_pct, "usage_model": session.usage_model,
        "head_id": head_id, "last_acked_id": last_acked, "behind": max(0, head_id - last_acked),
        "active_tool": active,
        "active_background_tasks": q.active_background_tasks, "active_background_shells": q.active_background_shells,
        "active_schedules": q.active_schedules, "active_subscriptions": q.active_subscriptions,
        "reattach_pending": q.reattach_pending, "quiescent": q.quiescent, "busy_reasons": q.busy_reasons,
        "pending_ask_user": (
            session.client.pending_ask_user() if session.client else []
        ),
        "progress": dict(session.progress),
        "inspection": inspection,
        "liveness": inspection["liveness"],
        "last_output_at": inspection["last_output_at"],
        "last_heartbeat_at": inspection["last_heartbeat_at"],
        "updated_at": datetime.fromtimestamp(session.updated_at, tz=timezone.utc).isoformat(),
    }


@router.get(
    "/{session_ref}/result",
    response_model=DelegatedResultSnapshot,
)
def get_result_snapshot(
    session_ref: str,
    request: Request,
    position: str | None = Query(default=None, max_length=2048),
    max_items: int = Query(default=DEFAULT_MAX_ITEMS, ge=1, le=MAX_MAX_ITEMS),
    max_text_chars: int = Query(
        default=DEFAULT_MAX_TEXT_CHARS, ge=256, le=MAX_MAX_TEXT_CHARS
    ),
    native_only: bool = Query(default=False),
) -> DelegatedResultSnapshot:
    """Return a bounded, cursor-neutral result snapshot for an owned session."""
    mgr: SessionManager = request.app.state.session_manager
    session = _resolve_result_session(mgr, session_ref)
    if session is None:
        raise HTTPException(
            status_code=404,
            detail=f"Session or worktree {session_ref} not found",
        )
    if session.event_log is None:
        raise HTTPException(
            status_code=409,
            detail="Session history is not loaded in the active bridge generation",
        )
    try:
        return build_owned_result_snapshot(
            db=mgr.db,
            session=session,
            requested_ref=session_ref,
            position=position,
            max_items=max_items,
            max_text_chars=max_text_chars,
            native_only=native_only,
        )
    except ResultIdentityChangedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ResultTokenError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/{session_ref}/result/detail")
def get_result_detail(
    session_ref: str,
    request: Request,
    ref: str = Query(max_length=2048),
) -> Any:
    """Resolve an opaque result detail reference without moving a cursor."""
    mgr: SessionManager = request.app.state.session_manager
    session = _resolve_result_session(mgr, session_ref)
    if session is None:
        raise HTTPException(
            status_code=404,
            detail=f"Session or worktree {session_ref} not found",
        )
    if session.event_log is None:
        raise HTTPException(
            status_code=409,
            detail="Session history is not loaded in the active bridge generation",
        )
    try:
        return expand_owned_result_ref(
            db=mgr.db,
            event_log=session.event_log,
            session_id=session.session_id,
            token=ref,
        )
    except ResultHistoryChangedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ResultTokenError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        detail = str(exc.args[0]) if exc.args else "Result detail is unavailable"
        raise HTTPException(status_code=404, detail=detail) from exc


@router.get(
    "/{session_ref}/attention",
    response_model=AttentionWaitResponse,
)
async def wait_for_attention(
    session_ref: str,
    request: Request,
    reason: list[AttentionReason] = Query(min_length=1),
    position: str | None = Query(default=None, max_length=2048),
    timeout_seconds: float = Query(default=30.0, ge=0.0, le=30.0),
) -> AttentionWaitResponse:
    """Wait for the earliest selected durable attention boundary."""
    mgr: SessionManager = request.app.state.session_manager
    try:
        if position is None:
            session = _resolve_result_session(mgr, session_ref)
        else:
            observed_session_id = attention_position_session_id(position)
            session = mgr.get_session(observed_session_id)
            if (
                session is not None
                and session_ref != session.target.worktree_id
            ):
                requested_session = _resolve_result_session(mgr, session_ref)
                if (
                    requested_session is None
                    or requested_session.session_id != session.session_id
                ):
                    raise AttentionTokenError(
                        "attention position targets a different delegate"
                    )
    except AttentionTokenError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if session is None:
        raise HTTPException(
            status_code=404,
            detail=f"Session or worktree {session_ref} not found",
        )
    if session.event_log is None:
        raise HTTPException(
            status_code=409,
            detail="Session history is not loaded in the active bridge generation",
        )

    deadline = time.monotonic() + timeout_seconds
    while True:
        if session.event_log.source_unavailable:
            raise HTTPException(
                status_code=410,
                detail={"code": "source_unavailable", "message": "The inherited event source is gone"},
            )
        after = session.event_log.latest_id
        try:
            result = evaluate_owned_attention(
                db=mgr.db,
                session=session,
                requested_ref=session_ref,
                reasons=reason,
                position=position,
            )
        except AttentionHistoryChangedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except AttentionTokenError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if result.settled or result.identity.successor_id:
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return result
        await session.event_log.wait_for_events(
            after, timeout=min(remaining, 30.0)
        )


@router.post("/{session_id}/resync", response_model=ResyncSessionResponse)
async def resync_session(session_id: str, request: Request) -> ResyncSessionResponse:
    """Rebuild a session's event log from the agent's authoritative replay.

    Heals logs truncated by a mid-session disconnect. Reattaches the ACP
    session and leaves it IDLE, ready for prompts.
    """
    mgr: SessionManager = request.app.state.session_manager
    try:
        count = await mgr.resync_session(session_id)
    except DaemonDrainingError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ProviderTargetRefreshError as exc:
        raise HTTPException(
            status_code=502,
            detail=exc.public_message,
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    session = mgr.get_session(session_id)
    latest_id = (
        session.event_log.latest_id
        if session and session.event_log
        else count
    )
    return ResyncSessionResponse(
        event_count=count,
        latest_id=latest_id,
        status=session.status if session else SessionStatus.IDLE,
    )


@router.get("/{session_id}/events")
async def get_events(
    session_id: str,
    request: Request,
    after: int | None = None,
    caller_id: str | None = None,
    controlled: bool = False,
    continuity_id: str | None = Query(
        default=None, min_length=1, max_length=128
    ),
    transient: bool = False,
    before: int | None = Query(default=None, ge=1),
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
) -> Any:
    """SSE event stream with durable event IDs.

    Resume semantics:

    - ``?after=<id>`` -- explicit start point (back-compat).
    - omitted ``after`` + ``caller_id`` -- resume from the last acked cursor.
    - omitted ``after`` + no caller_id -- start from the beginning (0).

    The stream never advances the delivery cursor itself; the client acks
    delivered events via ``POST /{id}/cursor`` after flushing them, so
    delivery confirmation (not server-side production) drives the cursor.

    ``?before=<id>[&limit=<n>]`` returns a JSON page (:func:`events_before_page`).
    """
    mgr: SessionManager = request.app.state.session_manager
    session = mgr.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    if isinstance(before, int):  # direct callers see unresolved Query defaults
        streaming_args = after is not None or controlled or transient
        return events_before_page(session, mgr.db, before, limit, streaming_args, continuity_id)
    controlled_caller_id = (
        _controlled_cursor_key(caller_id) if controlled else None
    )
    if not session.event_log:
        raise HTTPException(status_code=500, detail="No event log for session")

    cursor_state = None
    current_continuity_id = None
    if controlled:
        assert controlled_caller_id is not None
        if transient and (after is None or continuity_id is None):
            raise HTTPException(
                status_code=422,
                detail=(
                    "transient controlled resume requires after and continuity_id"
                ),
            )
        cursor_state = mgr.db.get_controlled_cursor_state(
            controlled_caller_id, session_id
        )
        invalidation = cursor_state.get("invalidation")
        if invalidation:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "cursor_invalidated",
                    "message": "the caller cursor was invalidated by an event-log rebuild",
                    "action": "full_reconcile",
                    **invalidation,
                },
            )
        current_continuity_id = cursor_state["continuity_id"]
        if (
            continuity_id is not None
            and continuity_id != current_continuity_id
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "cursor_invalidated",
                    "message": "the authoritative event log continuity changed",
                    "action": "full_reconcile",
                    "prior_continuity_id": continuity_id,
                    "continuity_id": current_continuity_id,
                },
            )

    if after is None:
        start = (
            cursor_state["last_acked_id"]
            if cursor_state is not None
            else mgr.db.get_cursor(_cursor_key(caller_id), session_id)
        )
    else:
        start = after
    if controlled:
        assert cursor_state is not None
        durable_cursor = int(cursor_state["last_acked_id"])
        transient_resume = (
            transient
            and after is not None
            and after >= durable_cursor
            and continuity_id == current_continuity_id
        )
        if after is not None and after != durable_cursor and not transient_resume:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "cursor_mismatch",
                    "message": "the requested start does not match the durable caller cursor",
                    "action": "full_reconcile",
                    "requested_after": after,
                    "last_acked_id": durable_cursor,
                },
            )
        head_id = int(cursor_state["head_id"])
        if start > head_id:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "replay_gap",
                    "message": "the durable caller cursor is beyond the authoritative event head",
                    "action": "full_reconcile",
                    "last_acked_id": start,
                    "head_id": head_id,
                },
            )
        mgr.db.ensure_cursor(
            _cursor_key(caller_id), session_id, time.time()
        )

    server = getattr(request.app.state, "uvicorn_server", None)
    return StreamingResponse(
        _sse_event_stream(session, start, server=server,
                          is_disconnected=getattr(request, "is_disconnected", None),
                          mgr=mgr,
                          signal_gaps=controlled,
                          expected_continuity_id=(
                              current_continuity_id
                              if controlled
                              else continuity_id
                          ),
                          heartbeat_interval=5.0 if controlled else 30.0),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/{session_id}/events/range")
async def get_events_range(
    session_id: str, request: Request, start: int = 0, end: int | None = None,
    limit: int | None = Query(default=None, ge=1, le=MAX_PAGE_LIMIT),
    max_bytes: int | None = Query(default=None, ge=1),
) -> Any:
    """Random-access historical read of events by id range (inclusive).

    Returns ``start <= id <= end``, bounded by ``limit``/``max_bytes`` (then ``has_more``).
    Touches no delivery cursor: re-reads consumed content without moving the resume point.
    """
    mgr: SessionManager = request.app.state.session_manager
    session = mgr.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    rows, more = mgr.db.get_events_range_bounded(
        session.session_id, start, end, limit=limit, max_bytes=max_bytes
    )
    page = {"session_id": session.session_id, "events": _rows_to_events(rows)}
    return {**page, "has_more": True} if more else page


@router.get("/{session_id}/cursor", response_model=CursorInfo)
async def get_cursor(
    session_id: str, request: Request, caller_id: str | None = None,
) -> CursorInfo:
    """Return a caller's current delivery-cursor position for a session."""
    mgr: SessionManager = request.app.state.session_manager
    session = mgr.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    state = mgr.db.get_controlled_cursor_state(
        _cursor_key(caller_id), session_id
    )
    return CursorInfo(
        session_id=session_id,
        caller_id=caller_id,
        last_acked_id=state["last_acked_id"],
        head_id=state["head_id"],
        continuity_id=state["continuity_id"],
        cursor_registered=state["registered"],
        invalidation=state["invalidation"],
    )


@router.post("/{session_id}/cursor", response_model=CursorInfo)
async def ack_cursor(
    session_id: str, req: CursorAckRequest, request: Request
) -> CursorInfo:
    """Acknowledge delivery up to ``last_id`` for a caller (monotonic).

    The stored cursor never regresses, so duplicate/out-of-order acks are
    safe. The effective cursor after the ack is returned.
    """
    mgr: SessionManager = request.app.state.session_manager
    session = mgr.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    if req.continuity_id is None:
        effective = mgr.db.set_cursor(
            _cursor_key(req.caller_id),
            session_id,
            req.last_id,
            time.time(),
        )
        state = mgr.db.get_controlled_cursor_state(
            _cursor_key(req.caller_id), session_id
        )
        return CursorInfo(
            session_id=session_id,
            caller_id=req.caller_id,
            last_acked_id=effective,
            head_id=state["head_id"],
            continuity_id=state["continuity_id"],
            cursor_registered=True,
            invalidation=state["invalidation"],
        )

    result = mgr.db.acknowledge_controlled_cursor(
        _controlled_cursor_key(req.caller_id),
        session_id,
        req.last_id,
        time.time(),
        continuity_id=req.continuity_id,
    )
    if not result["accepted"]:
        code = result["code"]
        raise HTTPException(
            status_code=409,
            detail={
                "code": code,
                "message": (
                    "the acknowledgement names a replaced event log"
                    if code == "cursor_invalidated"
                    else "the acknowledgement is beyond the event head"
                ),
                "action": "full_reconcile",
                "prior_continuity_id": req.continuity_id,
                "continuity_id": result["continuity_id"],
                "head_id": result["head_id"],
                **(result["invalidation"] or {}),
            },
        )
    effective = result["last_acked_id"]
    return CursorInfo(
        session_id=session_id,
        caller_id=req.caller_id,
        last_acked_id=effective,
        head_id=result["head_id"],
        continuity_id=result["continuity_id"],
        cursor_registered=True,
    )


@router.post("/{session_id}/stop", status_code=204)
async def stop_session(
    session_id: str, request: Request, force: bool = False, reap_host: bool = False, if_quiescent: bool = False,
) -> None:
    """Stop a session, preserving state for resume.

    ``reap_host=true`` frees the Session-Host child immediately while staying
    resumable via ``load_session`` replay. ``if_quiescent=true`` (with
    ``force=false``) refuses with HTTP 409 unless the session is turn-idle and
    holds zero async obligations (background tasks/shells, schedules, status
    subscriptions, queued prompts, or unsettled adopted/reattach turns).
    """
    mgr: SessionManager = request.app.state.session_manager
    try:
        if if_quiescent:
            await mgr.stop_session(session_id, force=force, reap_host=reap_host, if_quiescent=True)
        else:
            await mgr.stop_session(session_id, force=force, reap_host=reap_host)
    except SessionBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.post("/{session_id}/parity/interrupt-relays")
async def interrupt_relays_for_parity(
    session_id: str,
    request: Request,
    timeout: float = 90.0,
) -> Any:
    """Interrupt one harness-owned relay and wait for its supervisor to heal."""
    mgr: SessionManager = request.app.state.session_manager
    try:
        return await mgr.interrupt_relays_for_parity(
            session_id,
            timeout=timeout,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except (TimeoutError, asyncio.TimeoutError) as exc:
        raise HTTPException(status_code=504, detail=str(exc))


@router.post("/{session_id}/parity/recreate-container")
async def recreate_container_for_parity(
    session_id: str,
    request: Request,
    timeout: float = 600.0,
) -> Any:
    """Recreate one harness-owned container and return its replacement."""
    mgr: SessionManager = request.app.state.session_manager
    try:
        return await mgr.recreate_container_for_parity(
            session_id,
            timeout=timeout,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except (TimeoutError, asyncio.TimeoutError) as exc:
        raise HTTPException(status_code=504, detail=str(exc))


@router.post("/{session_id}/interrupt", response_model=SessionInfo)
async def interrupt_turn(session_id: str, request: Request) -> SessionInfo:
    """Interrupt the in-flight turn (a no-op if none), leaving the session alive and idle.

    Unlike ``/stop`` and ``DELETE``, it only cancels the current turn (ACP
    session/cancel). 409 while a Session Host may run a turn no client reattached.
    """
    mgr: SessionManager = request.app.state.session_manager
    try:
        session = await mgr.interrupt_turn(session_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    except StopUnconfirmedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _session_info(session, mgr)


@router.post("/{session_id}/handoff", response_model=SessionInfo)
async def handoff_session(
    session_id: str,
    request: Request,
    reason: str | None = None,
    seed: bool = True,
) -> SessionInfo:
    """Hand a hosted session off to a fresh successor in the SAME worktree.

    The bridge-native analogue of an interactive context handoff: the
    retiring child authors a continuation brief, a successor is spawned
    in the same worktree/agent/caller, a ``session_handoff`` event
    announces the changeover, and the predecessor retires (STOPPED,
    resumable). Returns the **successor** to follow the baton. ``reason``
    is an optional free-form label (default ``context-pressure``);
    ``seed=false`` skips seeding the successor's opening turn.

    Errors: 404 (no such session), 409 (single-checkout agent or mid-turn),
    502 (successor failed to spawn -- predecessor retained), 503 (draining).
    """
    mgr: SessionManager = request.app.state.session_manager
    try:
        successor = await mgr.handoff_session(session_id, reason=reason, seed=seed)
    except DaemonDrainingError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return _session_info(successor, mgr)


@router.delete("/{session_id}", status_code=204)
async def end_session(
    session_id: str,
    request: Request,
    force: bool = False,
    if_idle: bool = False,
) -> None:
    mgr: SessionManager = request.app.state.session_manager
    try:
        if if_idle:
            await mgr.end_session_if_idle(session_id, force=force)
        else:
            await mgr.end_session(session_id, force=force)
    except SessionBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
from .attention_current import router as _current_attention  # noqa: E402 -- avoids an import cycle
router.include_router(_current_attention)
