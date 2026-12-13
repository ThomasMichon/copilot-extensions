"""Coordinator-hosted HTTP MCP endpoint.

A nearly 1:1 MCP surface **served by the coordinator itself** (mounted at
``/mcp``), so any MCP client that can reach the coordinator over HTTP -- e.g. an
``agent-mcp`` bridge on another host -- gets the dispatch tools without a local
``agent-dispatch`` install. It complements the *local* stdio shim
(:mod:`agent_dispatch.mcp_server`): the stdio shim resolves identity from the
caller's CWD, whereas this server-side surface takes the caller's
``machine``/``worktree`` identity from a **request header**
(``X-Agent-Machine`` / ``X-Agent-Worktree``) or an **explicit tool argument**.

Tools operate directly on the :class:`~agent_dispatch.queue.TaskQueue` and
publish the same ``task.*`` events to the coordinator's :class:`EventBus` as the
REST routes, so subscribers see MCP-driven changes identically.

Requires the optional ``mcp`` extra; the coordinator mounts this only when it is
importable (otherwise the REST API still serves).
"""

# NOTE: no ``from __future__ import annotations`` here on purpose -- MCPServer
# evaluates each tool's annotations in the function's *module* globals, which
# can't see ``Context`` imported locally inside ``build_coordinator_mcp``. Real
# (non-stringized) annotations resolve at def-time via the enclosing scope.

import json
import secrets
from dataclasses import asdict
from typing import Annotated, Any, Callable, cast

from pydantic import PlainValidator, StrictInt, WithJsonSchema
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from . import telemetry
from .control_authority import ControlTokenLike, as_control_authority
from .events import EventBus
from .identity import canonicalize_remote
from .queue import TaskQueue
from .queue_common import (
    CompletionOutcome,
    StructuredResult,
    Task,
    worker_id_for,
)
from .queue_producer_fences import ProducerFenceError, ProducerScopeValidationError
from .queue_records import TaskError

MACHINE_HEADER = "x-agent-machine"
WORKTREE_HEADER = "x-agent-worktree"
REPO_HEADER = "x-agent-repo"

#: Mirrors ``coordinator_tasks.py``'s own ``_NO_TELEMETRY_EVENT_TYPES``:
#: event types that run periodically for every live task without ever
#: transitioning its state -- excluded from this transport's own ``_emit``
#: telemetry side effect so a configured spool doesn't accumulate
#: misleading high-volume ``kind: state_transition`` records for them. The
#: bus publish (the actual wake every ``--subscribe`` relay/poller needs)
#: still fires unconditionally. (``mcp_http.py`` only has the heartbeat
#: tool, not a periodic activity-update one, so this set is narrower than
#: the HTTP transport's own.)
_NO_TELEMETRY_EVENT_TYPES = frozenset({"task.heartbeat"})


def _bearer_credential(authorization: str) -> str | None:
    parts = authorization.split(None, 1)
    if len(parts) != 2 or parts[0].casefold() != "bearer" or not parts[1]:
        return None
    return parts[1]


def _validate_mcp_structured_result(value: Any) -> StructuredResult:
    if not isinstance(value, (dict, list)):
        raise ValueError("result must be a JSON object or array")
    return value


McpStructuredResult = Annotated[
    StructuredResult,
    PlainValidator(_validate_mcp_structured_result),
    WithJsonSchema({"anyOf": [{"type": "object"}, {"type": "array"}]}),
]


def _headers_of(ctx: Any) -> dict[str, str]:
    req = getattr(getattr(ctx, "request_context", None), "request", None)
    return dict(req.headers) if req is not None else {}


def _bulk_task_dict(task: Task) -> dict[str, Any]:
    result = asdict(task)
    result.pop("result")
    return result


def _event_task_dict(task: dict[str, Any]) -> dict[str, Any]:
    result = dict(task)
    result["has_result"] = result.pop("result", None) is not None or bool(
        result.get("has_result")
    )
    return result


def build_coordinator_mcp(
    queue: TaskQueue,
    bus: EventBus,
    *,
    control_token: ControlTokenLike = None,
    drain_gate: Any = None,
) -> Any:
    """Build the MCPServer the coordinator mounts at ``/mcp``.

    Raises ``RuntimeError`` (via import failure) if the ``mcp`` extra is absent;
    the caller treats that as "don't mount the MCP endpoint".

    Returns the ``MCPServer`` itself (not its ASGI app): mcp 2.0 moved the
    transport options onto ``streamable_http_app()`` and drives the streamable
    session manager via ``server.session_manager.run()``, both of which the
    coordinator needs off this object.
    """
    from mcp.server.mcpserver import Context, MCPServer

    # mcp 2.0: stateless/streamable-path options moved off the constructor onto
    # streamable_http_app() (see coordinator.create_app).
    mcp = MCPServer("agent-dispatch-coordinator")

    def _emit(event_type: str, task: dict[str, Any]) -> None:
        event_task = _event_task_dict(task)
        bus.publish({"type": event_type, "task": event_task})
        # Generic telemetry seam (no-op unless a consumer registered a sink).
        # Skip it for periodic, non-state-transition event types (e.g. a
        # heartbeat lease extension) -- see `_NO_TELEMETRY_EVENT_TYPES`.
        if event_type not in _NO_TELEMETRY_EVENT_TYPES:
            telemetry.emit_for(bus, telemetry.task_lifecycle_event(event_type, event_task))

    def _emit_producer_event(event_type: str, detail: dict[str, object]) -> None:
        bus.publish({"type": event_type, "producer_fence": detail})
        telemetry.emit_for(bus, telemetry.producer_fence_event(event_type, detail))

    authority = as_control_authority(control_token)

    def _control_error(ctx: Context) -> dict[str, object] | None:
        control = authority.current() if authority.configured else None
        if control is None:
            return {
                "code": "producer_control_unavailable",
                "operation": "transition",
                "reason": (
                    "control_authority_temporarily_unavailable" if authority.configured
                    else "control_authority_not_configured"
                ),
                "message": (
                    "control authority temporarily unavailable" if authority.configured
                    else "managed producer transitions require a configured control token"
                ),
                "retryable": authority.configured,
            }
        credential = _bearer_credential(
            _headers_of(ctx).get("authorization", "")
        )
        if credential is None or not secrets.compare_digest(credential, control):
            return {
                "code": "producer_control_forbidden",
                "operation": "transition",
                "reason": "invalid_control_authority",
                "message": "invalid or missing producer control bearer",
                "retryable": False,
            }
        return None

    def _mutate(op: Callable[[], Task | CompletionOutcome], event_type: str | None) -> dict[str, Any]:
        """Run a queue mutation; map TaskError to an error dict; emit on success."""
        try:
            mutation = op()
            if isinstance(mutation, CompletionOutcome):
                event_type = mutation.event_type
                mutation = mutation.task
            result = asdict(mutation)
        except TaskError as exc:
            return {"error": str(exc)}
        if event_type in ("task.submitted", "task.completed", "task.abandoned"):
            # Shared terminal-transition hook, mirroring coordinator_tasks.py's
            # own _guard: MCP calls queue.complete_with_outcome/abandon
            # directly (in-process), bypassing the HTTP routes entirely, so
            # that hook alone doesn't cover this transport -- this is the
            # matching one for MCP callers.
            from . import handoff_claim_release

            handoff_claim_release.release_if_handoff(
                result, cancel_pending=event_type == "task.abandoned", queue=queue,
            )
        if event_type is not None:
            _emit(event_type, result)
        return result

    def _identity(
        ctx: Context, machine: str | None, worktree: str | None
    ) -> tuple[str | None, str | None]:
        if machine and worktree:
            return machine, worktree
        h = _headers_of(ctx)
        return (machine or h.get(MACHINE_HEADER), worktree or h.get(WORKTREE_HEADER))

    def _repo(ctx: Context, repo: str | None) -> str | None:
        """Resolve the lane key from an explicit arg or the ``X-Agent-Repo``
        header, canonicalized. Server-side we do *not* map local names (the
        caller's registry lives on its own device), so the caller sends a
        remote URL (the agent-mcp bridge injects the header, like identity)."""
        raw = repo or _headers_of(ctx).get(REPO_HEADER)
        return canonicalize_remote(raw)

    # -- producers -----------------------------------------------------------

    @mcp.tool(name="dispatch_create")
    def create(
        ctx: Context,
        title: str,
        repo: str | None = None,
        prompt: str = "",
        category: str = "work",
        execution_mode: str = "legacy",
        payload: str | None = None,
        payload_ref: str | None = None,
        requires: list[str] | None = None,
        excludes: list[str] | None = None,
        affinity: dict[str, str] | None = None,
        labels: list[str] | None = None,
        target_machine: str | None = None,
        target_worktree: str | None = None,
        target_repo: str | None = None,
        source: str | None = None,
        origin_ref: str | None = None,
        evaluator_ref: str | None = None,
        require_verification: bool = False,
        exclusive_key: str | None = None,
        supersede_exclusive_key: bool = False,
        dedup_key: str | None = None,
        producer_scope: dict[str, str] | None = None,
        producer_id: str | None = None,
        producer_generation: StrictInt | None = None,
        producer_capability: str | None = None,
        producer_request_id: str | None = None,
        goal: str | None = None,
        done_criteria: str | None = None,
        not_before: float = 0.0,
        proposed: bool = False,
    ) -> dict[str, Any]:
        """Enqueue a task (``proposed=True`` for an unclaimable draft).

        ``repo`` is the **lane** (a remote URL, or the ``X-Agent-Repo`` header);
        it is required -- tasks stay in their producing repo's lane. ``payload``
        is inline Markdown; a large one spills to a content-addressed blob.
        ``sweep``/``find`` before ``create`` to avoid duplicates.

        ``goal`` + ``done_criteria`` make the task a **durable, resumable goal**
        (the *resumable-goal* feature): a worker loops toward ``goal`` and
        completes only once ``done_criteria`` are met, resuming from the
        accumulated progress log. Omit both for a plain one-shot task.
        """
        lane = _repo(ctx, repo)
        if not lane:
            return {"error": "no repo (lane): send X-Agent-Repo or pass repo=<remote URL>"}
        make = queue.propose_outcome if proposed else queue.create_outcome
        try:
            outcome = make(
                title,
                repo=lane,
                category=category,
                execution_mode=execution_mode,
                prompt=prompt,
                payload_inline=payload,
                payload_ref=payload_ref,
                requires=requires or [],
                excludes=excludes or [],
                affinity=affinity or {},
                labels=labels or [],
                target_machine=target_machine,
                target_worktree=target_worktree,
                target_repo=target_repo,
                source=source,
                origin_ref=origin_ref,
                evaluator_ref=evaluator_ref,
                require_verification=require_verification,
                exclusive_key=exclusive_key,
                supersede_exclusive_key=supersede_exclusive_key,
                dedup_key=dedup_key,
                producer_scope=producer_scope,
                producer_id=producer_id,
                producer_generation=producer_generation,
                producer_capability=producer_capability,
                producer_request_id=producer_request_id,
                goal=goal,
                done_criteria=done_criteria,
                not_before=not_before,
            )
        except ProducerScopeValidationError as exc:
            detail = exc.detail(operation="create")
            _emit_producer_event(
                "task.create_rejected",
                {key: value for key, value in detail.items() if key != "message"},
            )
            return {"error": detail}
        except ProducerFenceError as exc:
            detail = exc.detail(operation="create")
            _emit_producer_event(
                "task.create_rejected", exc.event(operation="create")
            )
            return {"error": detail}
        except TaskError as exc:
            return {"error": str(exc)}
        result = asdict(outcome.task)
        if outcome.event_type is not None:
            _emit(outcome.event_type, result)
        return result

    @mcp.tool(name="dispatch_producer_scope_status")
    def producer_scope_status(
        ctx: Context, source: str, repo: str | None = None
    ) -> dict[str, Any]:
        """Inspect one exact repo+source creation fence."""
        lane = _repo(ctx, repo)
        if not lane:
            return {
                "error": {
                    "code": "producer_request_invalid",
                    "operation": "status",
                    "reason": "missing_scope_repo",
                    "message": "no repo (lane): send X-Agent-Repo or pass repo",
                    "retryable": False,
                }
            }
        try:
            return asdict(queue.producer_scope_status(lane, source))
        except ProducerScopeValidationError as exc:
            return {"error": exc.detail(operation="status")}

    @mcp.tool(name="dispatch_producer_scope_handoff")
    def producer_scope_handoff(
        ctx: Context,
        source: str,
        producer_id: str,
        expected_generation: StrictInt,
        repo: str | None = None,
        required_label: str | None = None,
    ) -> dict[str, Any]:
        """Retire N and activate N+1 for one selected producer."""
        control_error = _control_error(ctx)
        if control_error is not None:
            _emit_producer_event(
                "producer_scope.transition_rejected",
                {
                    key: value
                    for key, value in control_error.items()
                    if key != "message"
                },
            )
            return {"error": control_error}
        lane = _repo(ctx, repo)
        if not lane:
            return {
                "error": {
                    "code": "producer_request_invalid",
                    "operation": "transition",
                    "reason": "missing_scope_repo",
                    "message": "no repo (lane): send X-Agent-Repo or pass repo",
                    "retryable": False,
                }
            }
        try:
            transition = queue.handoff_producer_scope(
                lane,
                source,
                producer_id=producer_id,
                expected_generation=expected_generation,
                required_label=required_label,
            )
        except ProducerScopeValidationError as exc:
            detail = exc.detail(operation="transition")
            _emit_producer_event(
                "producer_scope.transition_rejected",
                {key: value for key, value in detail.items() if key != "message"},
            )
            return {"error": detail}
        except ProducerFenceError as exc:
            _emit_producer_event(
                "producer_scope.transition_rejected",
                exc.event(operation="transition"),
            )
            return {"error": exc.detail(operation="transition")}
        state = transition.state
        transition_detail: dict[str, object] = {
            "repo": state.scope["repo"],
            "source": state.scope["source"],
            "from_generation": expected_generation,
            "to_generation": state.current_generation,
            "active_producer": state.active_producer,
            "replayed": transition.replayed,
        }
        if state.required_label is not None:
            transition_detail["required_label"] = state.required_label
        _emit_producer_event("producer_scope.transitioned", transition_detail)
        return transition.as_dict()

    @mcp.tool(name="dispatch_approve")
    def approve(task_id: str) -> dict[str, Any]:
        """Move a ``proposed`` task to ``queued`` (makes it claimable)."""
        return _mutate(lambda: queue.approve(task_id), "task.approved")

    # -- browse --------------------------------------------------------------

    @mcp.tool(name="dispatch_find")
    def find(ctx: Context, query: str, limit: int = 50, repo: str | None = None,
             category: str | None = None) -> list[dict[str, Any]]:
        """Substring-search task titles/prompts in the lane -- a quick dedup probe."""
        return [
            _bulk_task_dict(t)
            for t in queue.find(query, repo=_repo(ctx, repo), limit=limit, category=category)
        ]

    @mcp.tool(name="dispatch_sweep")
    def sweep(ctx: Context, limit: int = 500, repo: str | None = None,
              category: str | None = None) -> list[dict[str, Any]]:
        """The dedup corpus for the lane: every non-abandoned task, newest first."""
        return [
            _bulk_task_dict(t)
            for t in queue.sweep(repo=_repo(ctx, repo), limit=limit, category=category)
        ]

    # -- recipes -------------------------------------------------------------

    @mcp.tool(name="dispatch_recipe_list")
    def recipe_list() -> list[dict[str, Any]]:
        """List the built-in loop recipes (reviewer / conflict-resolution /
        goal-driven) with their parameters, suspend-on events, and resolution."""
        from .recipes import list_recipes

        return [
            {
                "name": r.name,
                "summary": r.summary,
                "params": [
                    {
                        "name": p.name,
                        "required": p.required,
                        "default": p.default,
                        "description": p.description,
                    }
                    for p in r.params
                ],
                "suspend_on": list(r.suspend_on),
                "resolution": r.resolution,
            }
            for r in list_recipes()
        ]

    @mcp.tool(name="dispatch_recipe_render")
    def recipe_render(name: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        """Render a recipe with parameters into the fields of a task (creates
        nothing) -- inspect what ``dispatch_recipe_kick`` would enqueue."""
        from .recipes import RecipeError, render_recipe

        try:
            return render_recipe(name, params or {}).to_dict()
        except RecipeError as exc:
            return {"error": str(exc)}

    @mcp.tool(name="dispatch_recipe_kick")
    def recipe_kick(
        ctx: Context,
        name: str,
        params: dict[str, str] | None = None,
        repo: str | None = None,
        dedup_key: str | None = None,
        labels: list[str] | None = None,
        target_machine: str | None = None,
        target_worktree: str | None = None,
        target_repo: str | None = None,
        proposed: bool = False,
    ) -> dict[str, Any]:
        """Carve an ad-hoc task from a recipe (the no-wrapper-service path).

        Renders the recipe and enqueues it, deriving a reserved-work
        ``dedup_key`` from the recipe + params so re-kicking the same target
        **collides rather than forking**. Extra ``labels`` are merged with the
        recipe's own (e.g. route the task onto a supervisor pool with
        ``["general"]``). Enqueues only; embodying a worker to drive the loop is
        the supervisor/host's job (as with ``create``)."""
        from .recipes import RecipeError, dedup_key_for, exclusive_key_for, render_recipe, verification_options

        try:
            rendered = render_recipe(name, params or {})
        except RecipeError as exc:
            return {"error": str(exc)}
        lane = _repo(ctx, repo)
        if not lane:
            return {"error": "no repo (lane): send X-Agent-Repo or pass repo=<remote URL>"}
        merged_labels = list(dict.fromkeys([*rendered.labels, *(labels or [])]))
        make = queue.propose if proposed else queue.create
        verification: dict[str, Any] = verification_options(rendered)
        task = make(
            rendered.title,
            repo=lane,
            prompt=rendered.prompt,
            requires=list(rendered.requires),
            labels=merged_labels,
            dedup_key=dedup_key or dedup_key_for(rendered),
            exclusive_key=exclusive_key_for(rendered),
            **verification,
            goal=rendered.goal,
            done_criteria=rendered.done_criteria,
            source="recipe",
            origin_ref=rendered.recipe,
            target_machine=target_machine,
            target_worktree=target_worktree,
            target_repo=target_repo,
        )
        result = asdict(task)
        _emit("task.proposed" if proposed else "task.created", result)
        return result

    @mcp.tool(name="dispatch_emitter_side_load")
    def emitter_side_load(registration_id: str, change_ref: str) -> dict[str, Any]:
        """Run one registered emitter's on-demand path on the coordinator host."""
        from .producers.emitter import EmitterError, run_side_load
        from . import remote_dispatch

        registration = queue.get_registration(registration_id)
        if registration is None:
            return {"error": f"no such registration {registration_id!r}"}
        remote_machine = registration.machine
        if remote_machine is not None and remote_dispatch.is_peer_machine(remote_machine):
            try:
                completed = remote_dispatch.browse_remote(
                    remote_machine,
                    [
                        "agent-dispatch",
                        "emitter",
                        "side-load",
                        registration_id,
                        change_ref,
                        "--env",
                        registration.env,
                    ],
                    timeout=120,
                )
            except remote_dispatch.RemoteDispatchUnavailable as exc:
                return {"error": str(exc)}
            if completed.returncode != 0:
                return {
                    "error": remote_dispatch.diagnose_remote_failure(
                        remote_machine,
                        completed.returncode,
                        completed.stderr,
                    )
                }
            try:
                return cast(dict[str, Any], json.loads(completed.stdout))
            except ValueError as exc:
                return {"error": f"remote side-load returned invalid JSON: {exc}"}

        class _QueueClient:
            def create(self, title: str, **fields: Any) -> dict[str, Any]:
                from .queue_emitter_steer import resolve_task_candidate_digest

                proposed = bool(fields.pop("proposed", False))
                track_digest = bool(fields.get("track_candidate_digest", False))
                outcome = (
                    queue.propose_outcome(title, **fields)
                    if proposed
                    else queue.create_outcome(title, **fields)
                )
                result = asdict(outcome.task)
                if outcome.event_type is not None:
                    _emit(outcome.event_type, result)
                if not track_digest:
                    result.pop("candidate_digest", None)
                    result.pop("candidate_revision", None)
                    return result
                digest, unavailable = resolve_task_candidate_digest(queue, outcome.task)
                extra: dict[str, Any] = {
                    "create_disposition": outcome.disposition,
                    "candidate_digest": digest,
                    "candidate_revision": outcome.task.candidate_revision,
                }
                if unavailable:
                    extra["candidate_digest_unavailable"] = True
                if outcome.observation_already_recorded:
                    extra["observation_already_recorded"] = True
                return {**result, **extra}

            def emitter_steer(
                self,
                task_id: str,
                *,
                fields: dict[str, Any],
                idempotency_key: str,
                expected_candidate_digest: str,
                expected_candidate_revision: int,
                expected_repo: str,
                expected_source: str,
                expected_origin_ref: str,
                expected_dedup_key: str,
                sender: str | None = None,
                message: str | None = None,
                prompt: str | None = None,
                payload_inline: str | None = None,
                payload_ref: str | None = None,
            ) -> dict[str, Any]:
                from contextlib import nullcontext
                from .steering import steer_wake_message

                normalized_msg = steer_wake_message(task_id, message)
                ctx_mgr = drain_gate.track_claim() if drain_gate is not None else nullcontext()
                with ctx_mgr:
                    if drain_gate is not None and drain_gate.draining:
                        raise TaskError("coordinator is draining; retry after cutover")
                    outcome = queue.submit_emitter_steer_outcome(
                        task_id,
                        fields=fields,
                        idempotency_key=idempotency_key,
                        expected_candidate_digest=expected_candidate_digest,
                        expected_candidate_revision=expected_candidate_revision,
                        expected_repo=expected_repo,
                        expected_source=expected_source,
                        expected_origin_ref=expected_origin_ref,
                        expected_dedup_key=expected_dedup_key,
                        sender=sender,
                        wake_message=normalized_msg,
                        prompt=prompt,
                        payload_inline=payload_inline,
                        payload_ref=payload_ref,
                    )
                result = asdict(outcome.task)
                if outcome.event_type is not None:
                    _emit(outcome.event_type, result)
                return result

        try:
            return run_side_load(
                _QueueClient(),
                asdict(registration),
                change_ref,
                current_machine=remote_dispatch.local_machine(),
                current_env=registration.env,
            )
        except EmitterError as exc:
            return {"error": str(exc)}

    @mcp.tool(name="dispatch_list")
    def list_tasks(
        ctx: Context,
        status: str | None = None,
        target_machine: str | None = None,
        target_repo: str | None = None,
        label: str | None = None,
        limit: int = 200,
        repo: str | None = None,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        """List tasks in the lane, optionally filtered by status/machine/repo/label."""
        return [
            _bulk_task_dict(t)
            for t in queue.list(
                repo=_repo(ctx, repo),
                status=status,
                target_machine=target_machine,
                target_repo=target_repo,
                label=label,
                category=category,
                limit=limit,
            )
        ]

    @mcp.tool(name="dispatch_show")
    def show(task_id: str) -> dict[str, Any]:
        """Return one task's full record."""
        task = queue.get(task_id)
        return asdict(task) if task else {"error": f"no such task {task_id!r}"}

    @mcp.tool(name="dispatch_events")
    def events(task_id: str) -> list[dict[str, Any]]:
        """Return a task's append-only audit trail."""
        return queue.events(task_id)

    @mcp.tool(name="dispatch_wakes")
    def wakes(task_id: str) -> list[dict[str, Any]]:
        """Return a task's durable wake outbox operations."""
        return [asdict(wake) for wake in queue.list_wakes(task_id)]

    @mcp.tool(name="dispatch_payload")
    def payload(task_id: str) -> dict[str, Any]:
        """Return a task's resolved payload (inline text or blob content)."""
        task = queue.get(task_id)
        if task is None:
            return {"error": f"no such task {task_id!r}"}
        return {
            "task_id": task.id,
            "ref": task.payload_ref,
            "inline": task.payload_inline is not None,
            "payload": queue.read_payload(task),
        }

    @mcp.tool(name="dispatch_result")
    def result(task_id: str) -> dict[str, Any]:
        """Return a task's structured completion result."""
        task = queue.get(task_id)
        if task is None:
            return {"error": f"no such task {task_id!r}"}
        return {
            "task_id": task.id,
            "ref": task.result_ref,
            "result": queue.read_result(task),
        }

    # -- identity-bearing ----------------------------------------------------

    @mcp.tool(name="dispatch_worktree_status")
    def worktree_status(
        ctx: Context,
        machine: str | None = None,
        worktree: str | None = None,
        repo: str | None = None,
    ) -> dict[str, Any]:
        """This worktree's inbox: tasks targeted at + owned by its identity.

        Identity comes from ``X-Agent-Machine``/``X-Agent-Worktree`` headers and
        the lane from ``X-Agent-Repo`` unless the arguments override them.
        """
        machine, worktree = _identity(ctx, machine, worktree)
        if not machine or not worktree:
            return {"error": "no identity: send X-Agent-Machine/X-Agent-Worktree or pass args"}
        lane = _repo(ctx, repo)
        inbox = queue.mine(machine, worktree, repo=lane)
        return {
            "machine": machine,
            "worktree": worktree,
            "repo": lane,
            **{k: [_bulk_task_dict(t) for t in v] for k, v in inbox.items()},
        }

    @mcp.tool(name="dispatch_claim")
    def claim(
        ctx: Context,
        capabilities: list[str] | None = None,
        task_id: str | None = None,
        lease_seconds: int | None = None,
        machine: str | None = None,
        worktree: str | None = None,
        repo: str | None = None,
        all_repos: bool = False,
        assignment_workspace: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Atomically lease one eligible task (identity + lane via header or args).

        The claim honors the repo lane and targeting: only tasks in this repo's
        lane that are untargeted or targeted at this identity are eligible.
        Returns the claimed task, or ``None``.
        """
        machine, worktree = _identity(ctx, machine, worktree)
        if not machine or not worktree:
            return {"error": "no identity: send X-Agent-Machine/X-Agent-Worktree or pass args"}
        lane = None if all_repos else _repo(ctx, repo)
        if all_repos and repo:
            return {
                "error": {
                    "code": "claim_scope_invalid",
                    "message": "claim accepts repo or all_repos=true, not both",
                }
            }
        if not all_repos and not lane:
            return {
                "error": {
                    "code": "claim_scope_required",
                    "message": "claim requires X-Agent-Repo, repo, or explicit all_repos=true",
                }
            }
        try:
            from .assignment_workspace import AssignmentWorkspace
            outcome = queue.claim_outcome(
                worker_id_for(machine, worktree),
                capabilities or [],
                repo=lane,
                machine=machine,
                worktree=worktree,
                task_id=task_id,
                lease_seconds=lease_seconds,
                **({"assignment_workspace": AssignmentWorkspace.from_dict(assignment_workspace)}
                   if assignment_workspace is not None else {}),
            )
        except TaskError as exc:
            return {"error": str(exc)}
        for rejection in outcome.producer_rejections:
            _emit_producer_event("producer.claim_rejected", rejection)
        task = outcome.task
        if task is None:
            return None
        result = asdict(task)
        _emit("task.claimed", result)
        return result

    # -- lifecycle -----------------------------------------------------------

    @mcp.tool(name="dispatch_start")
    def start(task_id: str, worker_id: str) -> dict[str, Any]:
        """Mark a claimed task ``started``."""
        from .coordinator import _resolve_owner_session_id

        owner_session_id = _resolve_owner_session_id(worker_id)
        return _mutate(
            lambda: queue.start(task_id, worker_id, owner_session_id=owner_session_id),
            "task.started",
        )

    @mcp.tool(name="dispatch_yield")
    def yield_task(task_id: str, worker_id: str, note: str | None = None) -> dict[str, Any]:
        """Return a held task to ``queued`` with a note (recoverable snag)."""
        return _mutate(lambda: queue.yield_task(task_id, worker_id, note=note), "task.yielded")

    @mcp.tool(name="dispatch_suspend")
    def suspend(task_id: str, worker_id: str, reason: str) -> dict[str, Any]:
        """Park a started task as owner-preserving, dormant ``suspended`` work."""
        return _mutate(
            lambda: queue.suspend(task_id, worker_id, reason=reason),
            "task.suspended",
        )

    @mcp.tool(name="dispatch_resume")
    def resume(
        task_id: str,
        worker_id: str,
        wake: bool = True,
        message: str | None = None,
    ) -> dict[str, Any]:
        """Resume a suspended task under the same owner and optionally wake it."""
        wake_message = message or (
            f"Task {task_id} has been resumed. Continue toward its goal "
            "from the durable progress already recorded."
        )
        task = _mutate(
            lambda: queue.resume(
                task_id,
                worker_id,
                wake_requested=wake,
                wake_message=wake_message,
            ),
            "task.resumed",
        )
        return {
            **task,
            "resume_woken": None,
            "resume_wake_status": (
                task.get("wake_status") if wake else "not_requested"
            ),
        }

    @mcp.tool(name="dispatch_release")
    def release(
        task_id: str,
        worker_id: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Release a suspended task to ``queued`` for replacement embodiment."""
        return _mutate(
            lambda: queue.release_suspended(
                task_id, worker_id, reason=reason
            ),
            "task.released",
        )

    @mcp.tool(name="dispatch_complete")
    def complete(
        task_id: str,
        worker_id: str,
        result_ref: str | None = None,
        result: McpStructuredResult = None,  # type: ignore[assignment]
    ) -> dict[str, Any]:
        """Complete a task.

        Omit ``result`` for no structured result; explicit JSON null is invalid.
        """
        if result is not None:
            result = _validate_mcp_structured_result(result)
        return _mutate(
            lambda: queue.complete_with_outcome(
                task_id, worker_id, result_ref=result_ref, result=result
            ),
            None,
        )

    @mcp.tool(name="dispatch_abandon")
    def abandon(
        task_id: str, worker_id: str | None = None, permit: bool = False, reason: str | None = None
    ) -> dict[str, Any]:
        """Terminally abandon a task -- requires ``permit=True`` (permission-gated)."""
        return _mutate(
            lambda: queue.abandon_with_outcome(
                task_id, worker_id=worker_id, permitted=permit, reason=reason
            ),
            None,
        )

    @mcp.tool(name="dispatch_heartbeat")
    def heartbeat(task_id: str, worker_id: str) -> dict[str, Any]:
        """Extend the lease on a held task during long work."""
        return _mutate(lambda: queue.heartbeat(task_id, worker_id), "task.heartbeat")

    @mcp.tool(name="dispatch_detach")
    def detach(task_id: str) -> dict[str, Any]:
        """Demote a hard worktree pin to a soft affinity (portability)."""
        return _mutate(lambda: queue.detach(task_id), "task.detached")

    @mcp.tool(name="dispatch_recover")
    def recover() -> dict[str, Any]:
        """Force a liveness GC pass (requeue tasks whose owner is confirmed gone)."""
        counts = queue.reconcile_liveness()
        # Matches the HTTP /recover route's own event: this call bypasses
        # _mutate entirely (no single task/CompletionOutcome to route
        # through it), so publish directly -- a content-free wake signal
        # for the agent-dispatch relay's `--subscribe` fast path.
        bus.publish({"type": "task.recovered", **counts})
        return {"recovered": counts["requeued"], **counts}

    @mcp.tool(name="dispatch_rearm_spawn")
    def rearm_spawn(
        task_id: str,
        permit: bool = False,
        reason: str | None = None,
        min_failures: int = 3,
    ) -> dict[str, Any]:
        """Atomically rearm a queued task's dead-lettered spawn history."""
        try:
            result = queue.rearm_spawn(
                task_id,
                permitted=permit,
                reason=reason,
                min_failures=min_failures,
            )
        except TaskError as exc:
            return {"error": str(exc)}
        bus.publish({"type": "spawn.rearmed", "rearm": result})
        return result

    from .mcp_task_recovery_http import register_task_recovery_tools

    register_task_recovery_tools(
        mcp, queue, bus, control_error=_control_error,
        legacy_reset=lambda task_id, **fields: _mutate(
            lambda: queue.reset(task_id, **fields), "task.reset",
        ),
    )
    return mcp


def bearer_guard_middleware(
    token: str | None, control_token: ControlTokenLike = None
) -> type[BaseHTTPMiddleware]:
    """A middleware factory that accepts ordinary or control bearer auth."""
    import asyncio

    from starlette.responses import JSONResponse

    authority = as_control_authority(control_token)

    class _Guard(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
            credential = _bearer_credential(
                request.headers.get("authorization", "")
            )
            if credential is not None and token and secrets.compare_digest(credential, token):
                return await call_next(request)
            if credential is not None and authority.configured:
                # Resolved on demand off the event loop (a fetch may shell out).
                control = authority.peek() or await asyncio.to_thread(authority.current)
                if control is None:
                    return JSONResponse(
                        {"detail": "control authority temporarily unavailable"}, status_code=503,
                    )
                if secrets.compare_digest(credential, control):
                    return await call_next(request)
            return JSONResponse({"detail": "invalid or missing bearer token"}, status_code=401)

    return _Guard


# re-exported for the coordinator without importing mcp at module load
__all__ = ["bearer_guard_middleware", "build_coordinator_mcp"]
