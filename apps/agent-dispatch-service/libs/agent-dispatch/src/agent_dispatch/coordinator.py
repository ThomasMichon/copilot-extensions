"""FastAPI coordinator -- the single-writer HTTP front for the task queue.

The coordinator is the *only* writer to the SQLite queue; every other
participant (agents, producers, the CLI) is an HTTP client. This keeps the
atomic-claim guarantees of :class:`~agent_dispatch.queue.TaskQueue` intact with
no cross-host locking. SSE event emission and agent-bridge integration land in a
later slice; this module is the task CRUD + claim/lease API.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import secrets
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

from fastapi import Depends, FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import __version__
from .consumer_telemetry import LEGACY, attach, owning_lifespan
from . import coordinator_loops as _coordinator_loops
from .config import DEFAULT_HANDOFF_FALLBACK_GRACE, DEFAULT_ORPHAN_GRACE
from .control_authority import ControlAuthority, as_control_authority
from .coordinator_auth import _make_auth, install_scope_boundary
from .coordinator_directory import register_directory_routes
from .coordinator_loops import (
    DrainGate,
    LoopHealth,
    _GOVERNANCE_BACKOFF_SECONDS,
    _SELF_RETIRE_FORCE_EXIT_DEFAULT_S,
    _abandoned_passive_reap_settings,
    _attempt_handoff_fallback,
    _find_stale_handoff_tasks,
    _force_exit_after_should_exit,
    _gc_loop as _loops_gc_loop,
    _handoff_fallback_loop as _loops_handoff_fallback_loop,
    _orphan_reap_loop as _loops_orphan_reap_loop,
    _reconcile_handoff_fallback,
    _resolve_owner_session_id,
    _run_supervised_cycle,
    _worktree_status_relay_loop as _loops_worktree_status_relay_loop,
    _self_retire_force_exit_seconds,
    _self_retire_settings,
    _self_update_settings,
    _spawn_self_deploy,
)
from .coordinator_registries import register_registry_routes
from .coordinator_execution_scopes import register_execution_scope_routes
from .coordinator_execution_runtime import coordinator_incarnation, register_execution_runtime_routes
from .coordinator_refresh import register_refresh_routes
from .coordinator_spawn import register_spawn_routes
from .coordinator_status import _slot_descriptor, register_status_routes
from .coordinator_tasks import register_task_routes
from .coordinator_worktree_status import register_worktree_status_routes
from .coordinator_worktree_steering import register_worktree_steering_routes
from .events import EventBus
from .lease import FencingGuard
from .loop_governance import LoopGovernance
from .queue import TaskQueue
from .registrar_discovery import RegistrarSources
from .run_waiter_recovery import recover_run_waiters
from .waiter_maintenance import WaiterMaintenance
from .satellites import FleetDirectory
from .worktree_status_relay import WorktreeStatusRelayStore

log = logging.getLogger("agent-dispatch.coordinator")

__all__ = [
    "DrainGate",
    "LoopHealth",
    "_GOVERNANCE_BACKOFF_SECONDS",
    "_SELF_RETIRE_FORCE_EXIT_DEFAULT_S",
    "_abandoned_passive_reap_settings",
    "_attempt_handoff_fallback",
    "_find_stale_handoff_tasks",
    "_force_exit_after_should_exit",
    "_gc_loop",
    "_handoff_fallback_loop",
    "_orphan_reap_loop",
    "_worktree_status_relay_loop",
    "_reconcile_handoff_fallback",
    "_resolve_owner_session_id",
    "_run_supervised_cycle",
    "_self_retire_force_exit_seconds",
    "_self_retire_settings",
    "_self_update_settings",
    "_slot_descriptor",
    "create_app",
]


async def _gc_loop(*args: Any, **kwargs: Any) -> None:
    return await _loops_gc_loop(
        *args,
        **kwargs,
        run_supervised_cycle=_run_supervised_cycle,
        governance_backoff=_governance_backoff,
    )


async def _orphan_reap_loop(*args: Any, **kwargs: Any) -> None:
    return await _loops_orphan_reap_loop(
        *args,
        **kwargs,
        run_supervised_cycle=_run_supervised_cycle,
        governance_backoff=_governance_backoff,
    )


async def _handoff_fallback_loop(*args: Any, **kwargs: Any) -> None:
    return await _loops_handoff_fallback_loop(
        *args,
        **kwargs,
        run_supervised_cycle=_run_supervised_cycle,
        governance_backoff=_governance_backoff,
    )


async def _worktree_status_relay_loop(*args: Any, **kwargs: Any) -> None:
    return await _loops_worktree_status_relay_loop(
        *args,
        **kwargs,
        run_supervised_cycle=_run_supervised_cycle,
        governance_backoff=_governance_backoff,
    )


async def _governance_backoff(*args: Any, **kwargs: Any) -> bool:
    return await _coordinator_loops._governance_backoff(
        *args,
        **kwargs,
        backoff_seconds=_GOVERNANCE_BACKOFF_SECONDS,
    )


def create_app(
    queue: TaskQueue,
    *,
    token: str | None = None,
    control_token: str | ControlAuthority | None = None,
    sweep_interval: float = 0.0,
    orphan_grace: float = DEFAULT_ORPHAN_GRACE,
    handoff_fallback_enabled: bool = False,
    handoff_fallback_grace: float = DEFAULT_HANDOFF_FALLBACK_GRACE,
    enable_mcp: bool = True,
    wake_interval: float = 0.0,
    verification_interval: float = 0.25,
    wake_deliver: Callable[[str, str, str, str | None, str], bool] | None = None,
    wake_is_active: Callable[[], bool] | None = None,
    wake_max_attempts: int = 8,
    wake_retry_base: float = 1.0,
    replay_consumer_factory: Callable[..., Any] | None = None,
    cohort_sources: RegistrarSources | None = None,
    pool_publication_enabled: bool = False,
    periodic_relevance_interval: float = 0.0,
    consumer_telemetry: Any = LEGACY,
    local_control_ipc: bool = False,
) -> FastAPI:
    """Build the coordinator app over an existing :class:`TaskQueue`.

    When ``sweep_interval > 0`` the coordinator runs a background lease-recovery
    sweep every ``sweep_interval`` seconds so a crashed worker's held task
    automatically returns to ``queued`` without a manual ``recover`` call.

    ``handoff_fallback_enabled`` (opt-in; see ``AGENT_DISPATCH_HANDOFF_FALLBACK``)
    arms the handoff-fallback reconciliation loop on the same cadence -- off by
    default, as this is the coordinator autonomously spawning a real Copilot
    process on a time heuristic.

    When ``enable_mcp`` is set and the ``mcp`` extra is installed, a
    coordinator-hosted MCP endpoint is mounted at ``/mcp`` (identity via
    ``X-Agent-Machine``/``X-Agent-Worktree`` headers or explicit tool args).

    An explicit ``replay_consumer_factory(queue, checkpoint)`` uses this owner's
    existing waiter cadence and drain boundary. It requires active-owner authority
    and enabled waiter maintenance; ordinary server/CLI construction omits it.

    ``cohort_sources`` binds explicit projection to the coordinator's registrar.
    It requires active-route authority. ``pool_publication_enabled`` additionally
    selects whole-cohort maintenance on the existing GC cadence; it defaults off.
    """
    if replay_consumer_factory is not None and (
        not math.isfinite(wake_interval) or wake_interval <= 0 or not callable(wake_is_active)
    ):
        raise ValueError("replay consumer requires waiter maintenance and active-owner authority")
    if cohort_sources is not None and not callable(wake_is_active):
        raise ValueError("configured cohort source requires active-owner authority")
    from .periodic_relevance import validate_periodic_relevance
    # Validate from *configured* authority; the secret resolves per request.
    control_token = as_control_authority(control_token)
    validate_periodic_relevance(
        periodic_relevance_interval, cohort_sources, wake_is_active, control_token,
        local_control_ipc=local_control_ipc,
    )
    if pool_publication_enabled and (
        cohort_sources is None or not control_token.configured
        or not math.isfinite(sweep_interval) or sweep_interval <= 0
    ):
        raise ValueError(
            "pool publication requires the coordinator registrar, configured control authority "
            "and enabled GC cadence"
        )
    direct = control_token.direct_value
    if token is not None and direct is not None and secrets.compare_digest(token, direct):
        raise ValueError("AGENT_DISPATCH_CONTROL_TOKEN must differ from AGENT_DISPATCH_TOKEN")
    control_token.reject_value(token)
    from .client_authority import validate_server_authority

    validate_server_authority()
    bus = EventBus()
    consumer = attach(bus, consumer_telemetry)
    directory = FleetDirectory(fencing_floor=queue.advance_fencing_epoch)
    # FleetDirectory.discover_coordinator() already matches the shape the
    # Rendezvous Protocol expects, so this in-process fencing guard needs no
    # network hop even when nothing else federates -- a fresh standalone
    # queue reports epoch 0 and every
    # fencing check trivially passes, preserving today's non-federated
    # behavior exactly (agent-dispatch-fleet-authority effort, Phase 1).
    fencing_guard = FencingGuard(directory)
    relay = WorktreeStatusRelayStore(
        Path(queue.db_path).parent / "worktree-status-relay.sqlite3"
    )

    coordinator_mcp = None
    mcp_app = None
    if enable_mcp:
        try:
            from .mcp_http import bearer_guard_middleware, build_coordinator_mcp

            coordinator_mcp = build_coordinator_mcp(
                queue, bus, control_token=control_token
            )
            # mcp 2.0: transport options moved off the constructor onto the app
            # factory. streamable_http_path="/" so mounting at "/mcp" yields the
            # endpoint at "/mcp" (not "/mcp/mcp").
            mcp_app = coordinator_mcp.streamable_http_app(
                stateless_http=True, streamable_http_path="/"
            )
            if token:
                mcp_app.add_middleware(
                    bearer_guard_middleware(token, control_token)
                )
        except ImportError:
            log.warning("mcp extra not installed; coordinator /mcp endpoint disabled")
            coordinator_mcp = None
            mcp_app = None

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        loop = asyncio.get_running_loop()
        _app.state.event_loop = loop
        def notify(signal: Callable[[], None]) -> None:
            loop.call_soon_threadsafe(signal)
        bus.bind_loop(loop)
        from . import hibernation_claims
        from .verification_drain import drain_verification_requests
        from .periodic_relevance import PeriodicRelevanceMaintenance
        from .wake import drain_wake_outbox
        from .run_waiter_wake import drain_run_waiter_wakes

        governance = LoopGovernance()
        verification_stop_event = asyncio.Event()
        relevance_maintenance = PeriodicRelevanceMaintenance(
            queue, sources=cohort_sources, bus=bus, interval=periodic_relevance_interval,
            is_active=wake_is_active, gate=_app.state.drain_gate, governance=governance,
        )
        wake_signal: asyncio.Queue[None] = asyncio.Queue(maxsize=1)
        verification_signal: asyncio.Queue[None] = asyncio.Queue(maxsize=1)
        worktree_status_signal: asyncio.Queue[None] = asyncio.Queue(maxsize=1)
        run_waiter_prepare_signal: asyncio.Queue[None] = asyncio.Queue(maxsize=1)
        waiter_maintenance = cast(Any, WaiterMaintenance)(
            queue, lambda: _recover_run_waiters_pass(), run_waiter_prepare_signal,
            gate=_app.state.drain_gate, is_active=wake_is_active,
            replay_factory=replay_consumer_factory,
        )
        _app.state.waiter_maintenance = waiter_maintenance
        if wake_interval > 0 or verification_interval > 0:
            def _signal_wake() -> None:
                if wake_signal.empty():
                    wake_signal.put_nowait(None)

            if wake_interval > 0:
                queue.set_wake_notifier(lambda: notify(_signal_wake))
            def _signal_verification() -> None:
                if verification_signal.empty():
                    verification_signal.put_nowait(None)

            if verification_interval > 0:
                queue.set_verification_notifier(lambda: notify(_signal_verification))
        def _signal_run_waiter_prepare() -> None:
            if run_waiter_prepare_signal.empty():
                run_waiter_prepare_signal.put_nowait(None)

        queue.set_run_waiter_prepare_notifier(
            lambda: notify(_signal_run_waiter_prepare)
        )
        def _signal_worktree_status() -> None:
            if worktree_status_signal.empty():
                worktree_status_signal.put_nowait(None)

        queue.set_owned_transition_notifier(
            lambda: notify(_signal_worktree_status)
        )
        wake_options: dict[str, Any] = {
            "interval": wake_interval,
            "max_attempts": wake_max_attempts,
            "retry_base": wake_retry_base,
            "idle_interval": max(wake_interval, 5.0),
            "wake_signal": wake_signal,
            "execution_incarnation": coordinator_incarnation(app),
        }
        if wake_deliver is not None:
            wake_options["deliver"] = wake_deliver
        if wake_is_active is not None:
            wake_options["is_active"] = wake_is_active
        wake_task = (
            asyncio.create_task(
                drain_wake_outbox(queue, bus, **wake_options)
            )
            if wake_interval > 0
            else None
        )
        verification_task = (
            asyncio.create_task(
                drain_verification_requests(
                    queue,
                    bus,
                    interval=verification_interval,
                    max_attempts=wake_max_attempts,
                    retry_base=wake_retry_base,
                    is_active=wake_is_active,
                    signal=verification_signal,
                    idle_interval=max(verification_interval, 5.0),
                    stop_event=verification_stop_event,
                )
            )
            if verification_interval > 0
            else None
        )
        run_waiter_wake_task = (
            asyncio.create_task(
                drain_run_waiter_wakes(
                    queue,
                    interval=wake_interval,
                    is_active=wake_is_active,
                    release_claim=hibernation_claims.release_hibernation_claim_for_host_worktree,
                    execution_incarnation=coordinator_incarnation(app),
                )
            )
            if wake_interval > 0
            else None
        )
        async def _wake_route_active() -> bool:
            if wake_is_active is None:
                return True
            try:
                return bool(await asyncio.to_thread(wake_is_active))
            except Exception:
                log.warning("run waiter recovery active-route check failed", exc_info=True)
                return False

        async def _recover_run_waiters_pass() -> None:
            from . import companion

            if not await _wake_route_active():
                return
            counts = await asyncio.to_thread(
                recover_run_waiters,
                queue,
                process_exists=companion._process_exists,
                start_token_for_pid=companion.process_start_token,
            )
            if counts.get("recovered"):
                log.warning(
                    "recovered %d task(s) from dead detached run waiters",
                    counts["recovered"],
                )
                bus.publish({"type": "task.run_waiter_recovered", **counts})

        sweeper_health = LoopHealth(name="liveness_gc", base_interval=sweep_interval or 0.0)
        orphan_health = LoopHealth(name="orphan_reap", base_interval=sweep_interval or 0.0)
        handoff_fallback_health = LoopHealth(
            name="handoff_fallback", base_interval=sweep_interval or 0.0
        )
        worktree_status_health = LoopHealth(
            name="worktree_status_relay", base_interval=sweep_interval or 0.0
        )
        _app.state.loop_health = {
            sweeper_health.name: sweeper_health,
            orphan_health.name: orphan_health,
            handoff_fallback_health.name: handoff_fallback_health,
            worktree_status_health.name: worktree_status_health,
        }
        # The existing lifespan-owned loop also maintains diagnostics when task
        # GC is disabled; its disabled branch never reconciles queue state.
        sweeper = asyncio.create_task(
            _gc_loop(
                queue,
                sweep_interval,
                bus,
                health=sweeper_health,
                governance=governance,
                is_active=wake_is_active,
                **({"pool_source": cohort_source} if pool_publication_enabled else {}),
            )
        )
        orphan_reaper = (
            asyncio.create_task(
                _orphan_reap_loop(
                    queue,
                    sweep_interval,
                    bus,
                    orphan_grace=orphan_grace,
                    health=orphan_health,
                    governance=governance,
                    is_active=wake_is_active,
                )
            )
            if sweep_interval and sweep_interval > 0
            else None
        )
        handoff_fallback_reconciler = (
            asyncio.create_task(
                _handoff_fallback_loop(
                    queue,
                    sweep_interval,
                    bus,
                    grace=handoff_fallback_grace,
                    health=handoff_fallback_health,
                    governance=governance,
                    is_active=wake_is_active,
                )
            )
            if handoff_fallback_enabled and sweep_interval and sweep_interval > 0
            else None
        )
        worktree_status_relay = (
            asyncio.create_task(
                _worktree_status_relay_loop(
                    queue,
                    sweep_interval,
                    bus,
                    relay=relay,
                    signal=worktree_status_signal,
                    health=worktree_status_health,
                    governance=governance,
                    is_active=wake_is_active,
                )
            )
            if sweep_interval and sweep_interval > 0
            else None
        )
        # Self-retire on supersession (owner-liveness tether). A coordinator that
        # has been *demoted* -- a newer generation flipped the routing table and
        # now serves clients -- drains to its safe cutover point and exits on its
        # own instead of lingering as a stranded ``serve --passive`` process (the
        # observed leak: a demoted generation persisting after its successor took
        # over). The "owner" tracked here is the single active routing generation,
        # with the periodic liveness GC as a backstop.
        #
        # DEFAULT-ON (opt-out): armed unless ``AGENT_DISPATCH_SELF_RETIRE`` is
        # explicitly falsy; when disabled, the loop is never created. The loop
        # **self-gates on active-ness**:
        # its startup phase waits until the routing table's ``active`` entry is our
        # own pid before it captures our generation and begins watching. This is what
        # makes it correct for a **cutover-promoted** coordinator -- one spawned
        # ``--passive`` (so ``self_retire_publish`` is False) and promoted by the
        # orchestrator flipping the routing table to it: such a coordinator is exactly
        # the ``serve --passive`` process this targets, so we must NOT gate on
        # ``self_retire_publish`` (that would leave the primary target inert). A
        # passive instance that is never promoted never sees its own pid as active and
        # arms nothing. Fail-safe on two independent axes -- it exits only once BOTH
        # (a) supersession by a *live, strictly-newer* generation and (b) the safe
        # cutover point (``DrainGate`` reports no in-flight claim) are K-confirmed.
        # So the genuinely-active coordinator (its own pid = active) can never
        # self-retire, and a claim mid-flight is never dropped.
        self_retire_task = None
        _sr_enabled, _sr_poll, _sr_confirmations = _self_retire_settings()
        # Slot-ownership observability (process-slot-ownership Phase 5): a small,
        # continuously-updated status dict `/health` renders under `"slot"` so an
        # operator (or `agent-dispatch health`) can see this loop's own view of
        # itself without grepping logs -- armed?, generation, confirms toward
        # self-retire. Purely observational; never read by the loop's own logic.
        _app.state.self_retire_status = {
            "enabled": _sr_enabled,
            "armed": False,
            "generation": None,
            "superseded": False,
            "confirms": 0,
        }
        if _sr_enabled:
            async def _self_retire_loop() -> None:
                import os as _os

                from zdd import routing
                from zdd.routing import Endpoint

                from .config import routing_dir
                from .self_retire import is_superseded

                my_pid = _os.getpid()
                # Observe our own publish landing first, capturing our generation.
                my_gen: int | None = None
                for _ in range(600):  # ~5 min ceiling to see our own publish
                    await asyncio.sleep(0.5)
                    if await _governance_backoff(
                        governance,
                        "iteration-boundary:self-retire-arm",
                        loop_name="self-retire",
                    ):
                        continue
                    data = await asyncio.to_thread(routing.read_table, routing_dir())
                    raw = data.get("active") if isinstance(data, dict) else None
                    ep = Endpoint.from_dict(raw) if isinstance(raw, dict) else None
                    if ep is not None and ep.pid == my_pid:
                        my_gen = ep.generation
                        break
                if my_gen is None:
                    return
                _app.state.self_retire_status["armed"] = True
                _app.state.self_retire_status["generation"] = my_gen
                gate = getattr(_app.state, "drain_gate", None)
                confirms = 0
                while True:
                    await asyncio.sleep(_sr_poll)
                    if await _governance_backoff(
                        governance,
                        "iteration-boundary:self-retire",
                        loop_name="self-retire",
                    ):
                        confirms = 0
                        _app.state.self_retire_status["confirms"] = 0
                        continue
                    try:
                        superseded = await asyncio.to_thread(
                            is_superseded, routing_dir(), my_pid, my_gen
                        )
                        if superseded and gate is not None:
                            gate.set_draining(True)
                        at_safe_point = superseded and (
                            gate is None or gate.claims == 0
                        )
                    except Exception:
                        confirms = 0
                        _app.state.self_retire_status["superseded"] = False
                        _app.state.self_retire_status["confirms"] = 0
                        log.debug("self-retire supersession check failed", exc_info=True)
                        continue
                    _app.state.self_retire_status["superseded"] = bool(superseded)
                    if not (superseded and at_safe_point):
                        confirms = 0
                        _app.state.self_retire_status["confirms"] = 0
                        continue
                    confirms += 1
                    _app.state.self_retire_status["confirms"] = confirms
                    if confirms >= _sr_confirmations:
                        if await _governance_backoff(
                            governance,
                            "pre-mutation:self-retire",
                            loop_name="self-retire",
                        ):
                            confirms = 0
                            _app.state.self_retire_status["confirms"] = 0
                            continue
                        log.info(
                            "superseded by a live newer generation at a safe cutover "
                            "point -- self-retiring (was gen %d, pid %d)",
                            my_gen, my_pid,
                        )
                        server = getattr(_app.state, "uvicorn_server", None)
                        if server is not None:
                            server.should_exit = True
                        asyncio.create_task(
                            _force_exit_after_should_exit(
                                deadline_s=_self_retire_force_exit_seconds(),
                                my_gen=my_gen,
                                my_pid=my_pid,
                            )
                        )
                        return

            self_retire_task = asyncio.create_task(_self_retire_loop())
            log.info(
                "self-retire-on-supersession armed (K=%d, poll=%.0fs)",
                _sr_confirmations, _sr_poll,
            )

        # Abandoned-passive reap (#5195): the periodic backstop for a
        # `spawn_passive` daemon that was never promoted because its cutover's
        # orchestrator process died before the flip. Only the genuinely active
        # coordinator runs this sweep (armed the same way as self-retire: wait
        # until our own pid is observed as `active`), and it only acts on a
        # breadcrumb aged past the grace window, so a cutover still genuinely
        # in flight is never disturbed.
        abandoned_passive_reap_task = None
        _apr_enabled, _apr_poll, _apr_grace = _abandoned_passive_reap_settings()
        _app.state.abandoned_passive_reap_status = {
            "enabled": _apr_enabled,
            "armed": False,
            "last_outcome": None,
        }
        if _apr_enabled:
            async def _abandoned_passive_reap_loop() -> None:
                import os as _os

                from zdd import routing
                from zdd.routing import Endpoint

                from .config import routing_dir

                my_pid = _os.getpid()
                for _ in range(600):  # ~5 min ceiling to see our own publish
                    await asyncio.sleep(0.5)
                    if await _governance_backoff(
                        governance,
                        "iteration-boundary:abandoned-passive-reap-arm",
                        loop_name="abandoned-passive-reap",
                    ):
                        continue
                    data = await asyncio.to_thread(routing.read_table, routing_dir())
                    raw = data.get("active") if isinstance(data, dict) else None
                    ep = Endpoint.from_dict(raw) if isinstance(raw, dict) else None
                    if ep is not None and ep.pid == my_pid:
                        break
                else:
                    return
                _app.state.abandoned_passive_reap_status["armed"] = True
                while True:
                    await asyncio.sleep(_apr_poll)
                    if await _governance_backoff(
                        governance,
                        "iteration-boundary:abandoned-passive-reap",
                        loop_name="abandoned-passive-reap",
                    ):
                        continue
                    if await _governance_backoff(
                        governance,
                        "pre-mutation:abandoned-passive-reap",
                        loop_name="abandoned-passive-reap",
                    ):
                        continue
                    try:
                        from zdd.breadcrumb import read_breadcrumb

                        from .reap import reap_abandoned_passive_backstop

                        record = await asyncio.to_thread(read_breadcrumb, routing_dir())
                        outcome = await asyncio.to_thread(
                            reap_abandoned_passive_backstop,
                            routing_dir(),
                            record=record,
                            grace_seconds=_apr_grace,
                        )
                        _app.state.abandoned_passive_reap_status["last_outcome"] = outcome
                        if outcome.get("reaped"):
                            log.warning(
                                "abandoned-passive reap: retired pid=%s "
                                "(never promoted): %s",
                                outcome.get("pid"), outcome.get("reason"),
                            )
                    except Exception:
                        log.debug(
                            "abandoned-passive reap cycle failed", exc_info=True
                        )

            abandoned_passive_reap_task = asyncio.create_task(
                _abandoned_passive_reap_loop()
            )
            log.info(
                "abandoned-passive-reap armed (poll=%.0fs, grace=%.0fs)",
                _apr_poll, _apr_grace,
            )

        # Live self-update: periodically checks whether a newer, fully
        # installed version is now published (``current-version`` marker) and,
        # once confirmed stale at a safe cutover point, spawns a self-triggered
        # ``deploy`` from that version's own interpreter. Default-on; opt out
        # with ``AGENT_DISPATCH_SELF_UPDATE=0`` -- see ``_self_update_settings``.
        self_update_task = None
        _su_enabled, _su_poll, _su_confirmations, _su_cooldown = _self_update_settings()
        if _su_enabled:
            async def _self_update_loop() -> None:
                import os as _os

                from zdd import routing
                from zdd.routing import Endpoint

                from .config import routing_dir
                from .runtime_version import install_dir
                from .action_controls import action_inhibited
                from .self_retire import is_superseded
                from .self_update import stale_target

                my_pid = _os.getpid()
                my_gen: int | None = None
                for _ in range(600):  # ~5 min ceiling to see our own publish
                    await asyncio.sleep(0.5)
                    if await _governance_backoff(
                        governance,
                        "iteration-boundary:self-update-arm",
                        loop_name="self-update",
                    ):
                        continue
                    data = await asyncio.to_thread(routing.read_table, routing_dir())
                    raw = data.get("active") if isinstance(data, dict) else None
                    ep = Endpoint.from_dict(raw) if isinstance(raw, dict) else None
                    if ep is not None and ep.pid == my_pid:
                        my_gen = ep.generation
                        break
                if my_gen is None:
                    return
                gate = getattr(_app.state, "drain_gate", None)
                confirms = 0
                last_trigger: float | None = None
                while True:
                    await asyncio.sleep(_su_poll)
                    if await _governance_backoff(
                        governance,
                        "iteration-boundary:self-update",
                        loop_name="self-update",
                    ):
                        confirms = 0
                        continue
                    try:
                        if await asyncio.to_thread(
                            is_superseded, routing_dir(), my_pid, my_gen
                        ):
                            # A newer generation is already live -- either our
                            # own prior trigger landed, or someone else
                            # redeployed. Self-retire above owns our exit.
                            return
                        target = await asyncio.to_thread(
                            stale_target, install_dir(), __version__
                        )
                        # Not a safe point if a claim is in flight, OR if a
                        # cutover (ours or an externally-triggered one) is
                        # already draining -- `gate.claims` can already read 0
                        # early in that window, before the routing-table flip
                        # commits and `is_superseded` above starts saying
                        # True, so relying on `is_superseded` alone lets this
                        # loop race a second, redundant deploy on top of one
                        # already in flight.
                        at_safe_point = target is not None and (
                            gate is None or (gate.claims == 0 and not gate.draining)
                        )
                    except Exception:
                        confirms = 0
                        log.debug("self-update staleness check failed", exc_info=True)
                        continue
                    if not at_safe_point:
                        confirms = 0
                        continue
                    if await asyncio.to_thread(
                        action_inhibited, "coordinator-replacement", logger=log,
                        automatic=True,
                    ):
                        confirms = 0
                        continue
                    confirms += 1
                    if confirms < _su_confirmations:
                        continue
                    now = time.monotonic()
                    if last_trigger is not None and now - last_trigger < _su_cooldown:
                        continue
                    confirms = 0
                    try:
                        if await _governance_backoff(
                            governance,
                            "pre-mutation:self-update",
                            loop_name="self-update",
                        ):
                            continue
                        if await asyncio.to_thread(
                            action_inhibited, "coordinator-replacement", logger=log,
                            automatic=True,
                        ):
                            continue
                        _spawn_self_deploy(target)
                        last_trigger = now
                        log.info(
                            "detected a newer installed version at %s -- "
                            "spawned a self-triggered deploy (pid %d, gen %d)",
                            target, my_pid, my_gen,
                        )
                    except Exception:
                        log.warning(
                            "failed to spawn self-triggered deploy", exc_info=True
                        )

            self_update_task = asyncio.create_task(_self_update_loop())
            log.info(
                "self-update armed (K=%d, poll=%.0fs, cooldown=%.0fs)",
                _su_confirmations, _su_poll, _su_cooldown,
            )
        async with contextlib.AsyncExitStack() as stack:
            if coordinator_mcp is not None:
                # mcp 2.0: a mounted sub-app's own lifespan doesn't run, so drive
                # the streamable-HTTP session manager from the host lifespan.
                await stack.enter_async_context(coordinator_mcp.session_manager.run())
            try:
                if wake_interval > 0:
                    waiter_maintenance.start()
                yield
            finally:
                local_ctrl = getattr(_app.state, "local_control_server", None)
                if local_ctrl is not None:
                    await local_ctrl.stop_and_drain()
                _app.state.event_loop = None
                from .telemetry import close_configured_retained_sink

                close_configured_retained_sink()
                await asyncio.to_thread(as_control_authority(control_token).close)
                await relevance_maintenance.close()
                await waiter_maintenance.close()
                queue.set_wake_notifier(None)
                queue.set_owned_transition_notifier(None)
                queue.set_verification_notifier(None)
                queue.set_run_waiter_prepare_notifier(None)
                if wake_task is not None:
                    wake_task.cancel()
                    try:
                        await wake_task
                    except asyncio.CancelledError:
                        pass
                if verification_task is not None:
                    # Cooperative stop, not cancel(): the drain loop's real
                    # work runs via asyncio.to_thread, and cancelling a task
                    # mid-to_thread only cancels the awaiting coroutine --
                    # the underlying OS thread keeps running regardless, so
                    # `await verification_task` would return before that
                    # thread's own SQLite access is actually done (a real
                    # race against e.g. a test's own temp-dir teardown; see
                    # verification_drain.drain_verification_requests). Set
                    # the stop event and wake the loop so it finishes its
                    # current to_thread call and exits on its own; only
                    # fall back to cancel() if it doesn't shut down quickly.
                    verification_stop_event.set()
                    if verification_signal.empty():
                        try:
                            verification_signal.put_nowait(None)
                        except asyncio.QueueFull:
                            pass
                    try:
                        await asyncio.wait_for(verification_task, timeout=10.0)
                    except asyncio.TimeoutError:
                        log.warning(
                            "verification drain loop did not stop cooperatively "
                            "within 10s; cancelling"
                        )
                        verification_task.cancel()
                        try:
                            await verification_task
                        except asyncio.CancelledError:
                            pass
                if run_waiter_wake_task is not None:
                    run_waiter_wake_task.cancel()
                    try:
                        await run_waiter_wake_task
                    except asyncio.CancelledError:
                        pass
                if self_retire_task is not None:
                    self_retire_task.cancel()
                    try:
                        await self_retire_task
                    except asyncio.CancelledError:
                        pass
                if abandoned_passive_reap_task is not None:
                    abandoned_passive_reap_task.cancel()
                    try:
                        await abandoned_passive_reap_task
                    except asyncio.CancelledError:
                        pass
                if self_update_task is not None:
                    self_update_task.cancel()
                    try:
                        await self_update_task
                    except asyncio.CancelledError:
                        pass
                if sweeper is not None:
                    sweeper.cancel()
                    try:
                        await sweeper
                    except asyncio.CancelledError:
                        pass
                if cohort_source is not None:
                    await cohort_source.close()
                if orphan_reaper is not None:
                    orphan_reaper.cancel()
                    try:
                        await orphan_reaper
                    except asyncio.CancelledError:
                        pass
                if handoff_fallback_reconciler is not None:
                    handoff_fallback_reconciler.cancel()
                    try:
                        await handoff_fallback_reconciler
                    except asyncio.CancelledError:
                        pass
                if worktree_status_relay is not None:
                    worktree_status_relay.cancel()
                    try:
                        await worktree_status_relay
                    except asyncio.CancelledError:
                        pass
                queue.close()

    app = FastAPI(
        title="agent-dispatch",
        version=__version__,
        dependencies=[Depends(_make_auth(token, control_token))],
        lifespan=owning_lifespan(consumer, lifespan),
    )
    app.state.bus = bus
    app.state.consumer_telemetry = consumer
    app.state.directory = directory
    app.state.task_fencing_guard = fencing_guard
    app.state.queue = queue
    # Back-compat alias for the pre-generalization attribute name.
    app.state.satellites = directory
    app.state.worktree_status_relay = relay
    app.state.local_control_ipc = local_control_ipc
    # Graceful-cutover drain gate (docs/patterns/graceful-daemon-cutover.md).
    app.state.drain_gate = DrainGate()
    from .coordinator_pool_source import CoordinatorPoolSource

    cohort_source = (
        CoordinatorPoolSource(
            queue, cohort_sources,
            is_active=wake_is_active, gate=app.state.drain_gate,
        )
        if cohort_sources is not None and wake_is_active is not None else None
    )
    app.state.pool_cohort_source = cohort_source

    cast(Callable[..., None], install_scope_boundary)(app, wake_is_active)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = exc.errors()
        result_errors = [
            error
            for error in errors
            if tuple(error.get("loc", ()))[:2] == ("body", "result")
        ]
        if any(error.get("type") == "result_too_large" for error in result_errors):
            status = 413
        elif result_errors or any(
            error.get("type") in {"json_invalid", "finite_number"}
            for error in errors
        ):
            status = 400
        else:
            status = 422
        safe_errors = [
            {
                key: error[key]
                for key in ("type", "loc", "msg")
                if key in error
            }
            for error in errors
        ]
        return JSONResponse(status_code=status, content=jsonable_encoder({"detail": safe_errors}))

    register_status_routes(
        app, queue, bus, control_token=control_token, data_auth_required=token is not None,
        cohort_source_owned=cohort_source is not None, local_control_ipc=local_control_ipc,
    )
    register_directory_routes(app, directory)
    register_task_routes(
        app, queue, bus, control_token=control_token,
        resolve_owner_session_id=lambda worker_id: _resolve_owner_session_id(worker_id),
        fencing_guard=fencing_guard,
    )
    register_spawn_routes(
        app, queue, bus, control_token=control_token, restricted_ingress_authenticated=bool(token),
    )
    register_registry_routes(
        app, queue, control_token=control_token,
        cohort_source=cohort_source, relevance_sources=cohort_sources,
    )
    register_execution_scope_routes(app, queue, bus, control_token=control_token)
    register_execution_runtime_routes(app, queue, bus, control_token=control_token)
    register_refresh_routes(app, queue, bus)
    register_worktree_status_routes(app, relay)
    register_worktree_steering_routes(app, Path(queue.db_path).parent / "worktree-steers.sqlite3", bus)

    if mcp_app is not None:
        # Mounted last so the coordinator's own routes take precedence.
        app.mount("/mcp", mcp_app)

    return app
