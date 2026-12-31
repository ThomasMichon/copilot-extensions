"""Coordinator status and event-stream routes."""

from __future__ import annotations

from typing import Any, AsyncIterator

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import StreamingResponse

from . import __version__
from .coordinator_auth import _make_control_auth
from .coordinator_loops import DrainGate, LoopHealth
from .events import EventBus, sse_format
from .queue import TaskQueue
from .control_authority import ControlTokenLike, as_control_authority
from .coordinator_task_recovery import RECOVERY_CONTRACT
from .coordinator_pool_catalog import pool_catalog_contract
from .coordinator_standing import standing_capability
from .delegated_waiter_contract import TRANSITIONS
from .task_relevance_contract import relevance_contract
from .queue_pool_placement import pool_placement_contract
from .queue_spawn_conclusion import CLAIM_HELD_REARM_CAPABILITY


def _slot_descriptor(app_state: Any) -> dict[str, Any]:
    """Render this coordinator's own slot-ownership view for ``/health``."""
    import os as _os

    from zdd import routing
    from zdd.diagnostics import process_start_time

    from .config import routing_dir

    my_pid = _os.getpid()
    try:
        table = routing.read_table(routing_dir()) or {}
    except Exception:
        table = {}
    active = table.get("active") if isinstance(table, dict) else None
    previous = table.get("previous") if isinstance(table, dict) else None
    active_pid = active.get("pid") if isinstance(active, dict) else None
    if (
        not isinstance(active_pid, int)
        or isinstance(active_pid, bool)
        or active_pid <= 0
    ):
        role = "unknown"
    elif active_pid == my_pid:
        role = "active"
    else:
        role = "passive"
    return {
        "pid": my_pid,
        "process_start_time": process_start_time(my_pid),
        "role": role,
        "active": active if isinstance(active, dict) else None,
        "previous": previous if isinstance(previous, dict) else None,
        "self_retire": dict(
            getattr(app_state, "self_retire_status", None)
            or {"enabled": False, "armed": False, "generation": None,
                "superseded": False, "confirms": 0}
        ),
        "abandoned_passive_reap": dict(
            getattr(app_state, "abandoned_passive_reap_status", None)
            or {"enabled": False, "armed": False, "last_outcome": None}
        ),
    }


def register_status_routes(
    app: FastAPI,
    queue: TaskQueue,
    bus: EventBus,
    *,
    control_token: ControlTokenLike = None,
    data_auth_required: bool = False,
    cohort_source_owned: bool = False,
    local_control_ipc: bool = False,
) -> None:
    @app.get("/health")
    def health(request: Request, repo: str | None = None) -> dict[str, Any]:
        from .consumer_telemetry import ConsumerTelemetry, capability
        from .diagnostic_logs import file_logging_status

        consumer = getattr(request.app.state, "consumer_telemetry", None)
        gate: DrainGate = request.app.state.drain_gate
        loop_health: dict[str, LoopHealth] = getattr(
            request.app.state, "loop_health", {}
        )
        runner = getattr(request.app.state, "federation_runner", None)
        return {
            "status": "draining" if gate.draining else "ok",
            "version": __version__,
            "cold_rollback_require_suspended": True,
            "diagnostic_logging": file_logging_status(),
            "consumer_telemetry_contract": capability(),
            "consumer_telemetry": (
                consumer.status() if consumer is not None else ConsumerTelemetry().status()
            ),
            "runtime_config_identity": getattr(request.app.state, "runtime_config_identity", None),
            "runtime_behavior_identity_v1": getattr(request.app.state, "runtime_behavior_identity_v1", None),
            "data_auth_required": data_auth_required,
            "data_token_match_v1": getattr(request.state, "data_token_match_v1", False),
            "draining": gate.draining,
            "subscribers": bus.subscriber_count,
            "backlog": queue.backlog_health(repo=repo),
            "wakes": queue.wake_metrics(),
            "loops": {
                name: health.to_dict() for name, health in loop_health.items()
            },
            "slot": _slot_descriptor(request.app.state),
            # Phase 3a: advertises /events?ready_frame=1 support so a relay
            # client can gate on genuine daemon support before waiting for
            # the frame, rather than assuming every daemon it talks to is new
            # enough (a daemon that doesn't advertise this never receives the
            # request parameter either -- see client.py's stream_events()).
            "events_ready_frame": True,
            "events_keepalive_seconds": 10.0,
            "assignment_intake": runner.assignment_status() if runner is not None else None,
            # Advertises that /tasks/{id}/steer recognizes and dedups a
            # repeated idempotency_key, so a client only retries an ambiguous
            # (connected-but-the-response-timed-out) submission once it has
            # confirmed the coordinator it's actually talking to can safely
            # absorb that retry -- an older coordinator mid zero-downtime
            # update ignores the unrecognized field entirely and would
            # otherwise record a second, duplicate answer (see
            # client_steering.py's steer()).
            "steer_idempotency_key": True,
            "steering_acceptance": 1,
            "steering_request_context": 1,
            "worktree_steering": 1,
            "worktree_steering_exact_take": 1,
            "card_draft_cas": 1,
            "card_draft_scope": 1,
            "task_categories": 1,
            "task_execution_intent": 1,
            "task_creation_intent": 1,
            "exact_dedup_lookup": 1,
            "fenced_hold": 1,
            "handoff_claim_contract": (
                "context-handoff-creator-claim/v1"
                if as_control_authority(control_token).configured else None
            ),
            "pool_catalog_transport": pool_catalog_contract(
                control_token, source_owned=cohort_source_owned,
            ),
            "pool_placement": pool_placement_contract(),
            "task_relationships": {
                "version": 1, "enabled": (
                    queue._relationship_writer is not None
                    or queue._ordinary_relationship_writer is not None
                ),
                "assignment_request": 2, "authority": queue._relationship_authority,
                "scope": (
                    "all" if queue._relationship_writer is not None else "local-ordinary"
                    if queue._ordinary_relationship_writer is not None else None
                ),
            },
            "standing_charters": standing_capability(queue),
            CLAIM_HELD_REARM_CAPABILITY: 1,
            "pool_cohort": {"version": 1, "revision": queue.pool_configured_cohort().revision},
            "task_recovery": RECOVERY_CONTRACT,
            "task_relevance": relevance_contract(
                control_token, local_os_control=local_control_ipc,
            ),
            "pool_starvation": 1,
            "pool_starvation_exact_task": 1,
            "control_readiness": 1,
            "local_os_control": local_control_ipc,
            "delegated_run_waiters": {
                "protocol": "delegated_run_waiters/v1",
                "coordinator_id": queue.run_waiter_coordinator_id(),
                "transitions": sorted(TRANSITIONS), "repo_spaces": 1, "release_exclusive": 1,
            },
        }

    control_readiness_auth = _make_control_auth(
        control_token,
        lambda *_args: None,
        operation="control-readiness",
        rejection_event="control_readiness.rejected",
        code_prefix="control_readiness",
        unavailable_message="control readiness requires configured control authority",
        forbidden_message="control readiness probe requires control authority",
    )

    @app.get("/control-readiness", dependencies=[Depends(control_readiness_auth)])
    def control_readiness(request: Request) -> dict[str, Any]:
        peer = getattr(request.state, "local_os_peer", None)
        body: dict[str, Any] = {
            "schema": "agent-dispatch.control-readiness/v1",
            "ready": True,
            "authorized": True,
            "read_only": True,
            "operation": "control-readiness",
            "auth_mode": "local_os_peer" if peer is not None else "bearer",
        }
        if peer is not None:
            body["transport"] = peer.transport
        return body

    @app.get("/pool-starvation")
    def pool_starvation(
        task_id: str | None = Query(default=None, min_length=1, max_length=128),
    ) -> dict[str, Any]:
        if task_id is None:
            return {"pools": queue.pool_starvation()}
        return {"task_id": task_id, "pools": queue.pool_starvation(task_id=task_id)}

    @app.get("/events")
    async def events_stream(ready_frame: bool = False) -> StreamingResponse:
        async def gen() -> AsyncIterator[str]:
            # Opt-in via the request only (never unconditional): an
            # already-installed old client never sends ``ready_frame=1`` and
            # therefore never receives this frame from any daemon, old or
            # new -- see the design doc's version-skew rationale.
            frame = {"type": "ready"} if ready_frame else None
            async for event in bus.subscribe(ready_frame=frame, keepalive=10.0):
                yield ": keepalive\n\n" if event.get("type") == "keepalive" else sse_format(event)

        return StreamingResponse(gen(), media_type="text/event-stream")
