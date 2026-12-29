"""CLI surface for the resident status monitor."""

from __future__ import annotations

from agent_procutil.daemon_instances import daemon_entrypoint

import argparse
import errno
import os
import sys
from collections.abc import Callable
from types import ModuleType
from typing import TYPE_CHECKING, Any, TypeVar, cast

from .sessions_pane_args import PeriodicPaneArgsSweeper, sweep_registered_mux_pane_args as sweep_mux_pane_args
from .status_monitor_idle import (
    _TRACKING_WRITE_SHUTDOWN_GRACE_S as _TRACKING_WRITE_SHUTDOWN_GRACE_S,
    _wait_for_tracking_write_idle as _wait_for_tracking_write_idle,
)
from .status_monitor_presentation import PresentationProgress, passive_presentation_snapshot, run_monitor_sweep
from .status_monitor_roster_demand import RosterPublishCadence, scheduled_roster_projects
from .status_monitor_startup import PREPARED_PORT_BUSY_EXIT
from .status_monitor_content import monitor_content_refresher
from .status_monitor_wake import _kind_wakes_sweep, _wake_interruptible_wait
from .checkout_hydration_resident import DehydrationMaintenance
from .resident_hook_admission import ROSTER_MUTATIONS, acquire_policy_lock, try_stateless_native_pre, unadmitted_reply

if TYPE_CHECKING:
    from single_instance_lease import SingleInstance
    from . import config_cache as cfg
else:
    from . import config as cfg

_DEFAULT_SWEEP_INTERVAL_S = 30
_T = TypeVar("_T")

# Explicit shutdown grace. Supersession closes admission and waits for all
# accepted work independently; this deadline cannot force predecessor retirement.
_SELF_RETIRE_MAX_GRACE_S = 120.0


def _core() -> ModuleType:
    from . import __main__ as core

    return core


def _core_helper(name: str, local: Callable[..., _T]) -> Callable[..., _T]:
    candidate = vars(_core()).get(name)
    if callable(candidate) and candidate is not local:
        return cast(Callable[..., _T], candidate)
    return local


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser(
        "status-monitor",
        help="Resident, coalescing status tracker for every wt-* session "
        "(one process instead of one per session; mandatory, always-on "
        "infrastructure -- not operator-configurable)",
    )
    p.add_argument(
        "--interval", type=int, default=_DEFAULT_SWEEP_INTERVAL_S,
        help="Correctness backstop in seconds (default 30, min 2); pushes wake immediately",
    )
    p.add_argument("--passive", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--control-port", type=int, default=None, help=argparse.SUPPRESS)


@daemon_entrypoint("agent-worktrees-status-monitor", source=__file__, purpose="production")
def cmd_status_monitor(args: argparse.Namespace) -> int:
    """Elected, demand-aware publisher; native/mux events bypass the interval backstop."""
    from .daemon_launch_context import monitor_mux
    import threading
    import time

    from . import classify_daemon, loop_governance, monitor_roots, mux_link, pane_reaper, registry_paths, session_catalog
    from . import locks as _locks
    from . import resident_push, status_monitor_cutover, status_monitor_runtime, status_updater_cli
    from .status_monitor_handover import ACTION as HANDOFF_ACTION, CAPABILITY as HANDOFF_CAPABILITY, MonitorHandover
    from .runtime_monitor_completion import recover as complete_publication
    from . import runtime_monitor_preparation as preparation
    from .runtime_monitor_identity import publish_lock
    from . import repository_map, tracking_write
    from .owner_observation_transport import (
        HISTORY_ACTION as OBSERVATION_HISTORY_ACTION,
        READ_ACTION as OBSERVATION_READ_ACTION,
    )
    from . import worktree_status_daemon
    from .status_monitor_drain import DrainTrace, MonitorExitTrace, drain_with_diagnostics
    from .status_monitor_retirement import drain_observations, prune_retired_surfaces, surface_busy
    from .worktrees_runtime import READ_ACTION, WorktreesRuntime
    from .worktrees_projection_index import ProjectionError, ProjectionUnavailable
    from .worktrees_producer import publish_active_project, recheck_publication
    from .allocation_link_runtime import AllocationLinkRuntime
    from .hook_ipc import HookIpcServer, HookUnavailable

    core = _core()
    mux, mux_bin = monitor_mux()
    interval = (
        args.interval
        if getattr(args, "interval", None) and args.interval >= 2
        else _DEFAULT_SWEEP_INTERVAL_S
    )
    passive_mode = bool(getattr(args, "passive", False))
    if passive_mode and not preparation.register(status_monitor_runtime._aw_runtime_home(), getattr(args, "control_port", None)):
        return 0

    # Resolve sibling helpers directly while preserving test entrypoint overrides.
    lock = _core_helper("_monitor_lock_path", status_monitor_runtime._monitor_lock_path)()
    my_prefix = os.path.realpath(sys.prefix)
    my_slot = os.path.dirname(my_prefix) if os.path.basename(my_prefix) == ".venv" else my_prefix
    from .runtime_identity import PROCESS_GENERATION, PROCESS_VERSION
    token = str(os.getpid())
    activate_project_for_path = _core_helper("_activate_project_for_path", status_updater_cli._activate_project_for_path)
    load_hook_client_module = core._load_hook_client_module
    status_segment_cache_type = core._StatusSegmentCache
    resident_hook_policy_type = core._ResidentHookPolicy
    resident_lifecycle_runway = core._RESIDENT_LIFECYCLE_RUNWAY_S
    status_monitor_governance_deferred = loop_governance.StatusMonitorGovernanceDeferred
    claim_resident_lifecycle = core._claim_resident_lifecycle
    resident_hook_lock_timeout = core._resident_hook_lock_timeout
    resident_hook_should_yield = core._resident_hook_should_yield
    release_resident_lifecycle = core._release_resident_lifecycle
    runtime_superseded = _core_helper("_runtime_superseded", status_updater_cli._runtime_superseded)
    wait_for_lifecycle_priority = core._wait_for_lifecycle_priority
    classify_daemon_compute = core._classify_daemon_compute
    worktree_status_compute = core._worktree_status_compute
    shutdown_requested = threading.Event()
    shutdown_requested_since: float | None = None
    admission_closed = False
    published_lock = not passive_mode
    discovery_published = False
    sweep_active = False
    handover = MonitorHandover(passive=passive_mode)
    self_retire_confirms = 0
    self_retire_confirmations = 2
    from .runtime_monitor_retirements import ResidentRetirements

    retirements = ResidentRetirements(status_monitor_runtime._aw_runtime_home())

    def _other_current_monitor() -> bool:
        """A *different*, live monitor on a non-superseded runtime owns the host."""
        if passive_mode:
            return False
        d = _locks.read_lock(lock)
        if not (_locks.lock_is_running(d) and isinstance(d, dict)):
            return False
        if d.get("pid") == os.getpid():
            return False
        if d.get("mux") is False and mux_bin:
            return False
        op = d.get("prefix")
        identity = {"generation": d["runtime_generation"]} if d.get("runtime_generation") else {}
        return not (op and runtime_superseded(prefix=op, **identity))

    # Acquire atomic kernel exclusivity BEFORE checking lock-file metadata.
    # A read/check/write alone races concurrent cold starts, letting duplicate
    # residents survive until a periodic recheck; losers must exit before setup.
    #
    # Deliberately a SEPARATE file from `lock` (`status-monitor.lock`, the
    # metadata channel written below): `SingleInstance.acquire()` writes its
    # own pid bytes into the first 20 bytes of whatever file it locks, and
    # `_locks.write_lock()` separately replaces `lock`'s entire contents with
    # JSON metadata -- sharing one path means either write corrupts the
    # other, and on POSIX a metadata replace (a new inode at the same path)
    # strands the held flock on the OLD inode, silently defeating the gate
    # for the next contender that opens the replacement (review finding,
    # PR #5412).
    #
    # This lease covers ordinary cold starts. Installer replacement starts a
    # passive successor, then promotes its separately serialized route; it
    # never force-stops the incumbent to acquire this cold-start lease.
    _OWNERSHIP_LEASE_NAME = "status-monitor-singleton.lock"

    def _acquire_ownership_lease() -> SingleInstance | None:
        """Acquire the atomic exclusivity lease, or return ``None`` if
        another live process already holds it."""
        from single_instance_lease import AlreadyRunningError, SingleInstance

        lease = SingleInstance(
            status_monitor_runtime._aw_runtime_home(),
            service="status-monitor",
            lock_name=_OWNERSHIP_LEASE_NAME,
        )
        try:
            lease.acquire()
            return lease
        except AlreadyRunningError:
            return None

    _lease = None
    if not passive_mode:
        _lease = _acquire_ownership_lease()
        if _lease is None:
            return 0

    if _other_current_monitor():
        return 0
    if not passive_mode:
        if not _locks.write_lock(lock, extra={"prefix": my_prefix, "mux": bool(mux_bin)}):
            # Best-effort I/O failure (`locks.write_lock()` never raises).
            # Continuing anyway would leave us believing we're the
            # published owner when no metadata actually says so -- abort
            # rather than run in that inconsistent state.
            if _lease is not None:
                _lease.release()
            return 1

    ctx_done: set[str] = set()
    managed_mux_runtime: mux_link.InProcessRuntime
    worktree_status_runtime: worktree_status_daemon.InProcessRuntime
    control_server: status_monitor_cutover.ControlServer

    def _register_unmanaged_monitor_session(sess: str, path: str | None) -> bool:
        if status_monitor_runtime._manager_owned_mapping_for_session(
            sess, managed_mux_cache=managed_mux_runtime.cache
        ):
            return False
        return _core_helper(
            "_register_session_for_monitor", status_monitor_runtime._register_session_for_monitor
        )(sess, path)

    reconciler = session_catalog.ResidentSessionReconciler(register_monitor_session=_register_unmanaged_monitor_session)
    pane_reconciler = pane_reaper.ResidentPaneReconciler(activate_project=activate_project_for_path)
    from . import psmux_hibernate_restore
    resume_restorer = psmux_hibernate_restore.create_monitor_restorer(mux)
    try:
        cache_ttl = float(os.environ.get("AGENT_WORKTREES_STATUS_CACHE_SECONDS", "60"))
    except ValueError:
        cache_ttl = 60.0
    config_cache_ttl = max(60.0, float(interval))
    config_cache_sessions: dict[str, cfg.ConfigCacheSession] = {}

    def _config_cache_for_project(project: str) -> cfg.ConfigCacheSession:
        if project not in config_cache_sessions:
            config_cache_sessions[project] = cfg.ConfigCacheSession(ttl=config_cache_ttl)
        return config_cache_sessions[project]

    segment_cache = status_segment_cache_type(cache_ttl)
    presentation_progress = PresentationProgress(interval) if mux == "psmux" else None
    wake_event = threading.Event()
    roster_cadence = RosterPublishCadence(background_interval=max(300.0, 10.0 * interval), full_backstop_interval=max(1800.0, 60.0 * interval))
    installation_context = registry_paths.installation_context()
    repositories_runtime = repository_map.RepositoryMapRuntime(status_monitor_runtime._aw_runtime_home())
    worktrees_runtime = WorktreesRuntime.for_monitor(wake_event, handover.read_admitted, installation_context, interval=interval)
    resident_push.bind(wake_event, segment_cache, changed=worktrees_runtime.note_changed)
    published: dict[tuple[str, str], str] = {}
    incarnations: dict[str, str] = {}
    session_projects: dict[str, str] = {}
    fast_project_resolver = resident_push.CachedProjectResolver(session_projects, segment_cache)
    worktrees_runtime.set_project_resolver(fast_project_resolver, config_cache_for_project=_config_cache_for_project)
    state_lock = threading.RLock()
    lifecycle_priority = threading.Event()
    lifecycle_count_lock = threading.Lock()
    lifecycle_count = 0
    lifecycle_claims: dict[str, float] = {}
    governance = loop_governance.LoopGovernance()

    def _allocation_owner_elected() -> bool:
        loop_governance.recheck_status_monitor(governance, "pre-mutation:allocation-link")
        return status_monitor_cutover.active_generation_for_pid(os.getpid()) is not None

    allocation_linker = AllocationLinkRuntime(
        elected=_allocation_owner_elected, context_lock=state_lock, wake=wake_event,
    )
    dehydration = DehydrationMaintenance(admitting=False)
    pane_args_sweeper = PeriodicPaneArgsSweeper()
    hook_client = load_hook_client_module()
    hook_policy = resident_hook_policy_type(hook_client)
    if hook_policy.ready():
        hook_policy.plugin_related_anchors()

    def _classify_compute(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        if os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                delay_s = float(payload.get("__test_delay_s") or 0.0)
            except (TypeError, ValueError):
                delay_s = 0.0
            if delay_s > 0:
                time.sleep(delay_s)
                return {"delayed": True}
        return cast(dict[str, Any], classify_daemon_compute(
            kind, payload,
            **({"cleanup_owner": segment_cache} if core.git_ops._windows_observation() else {}),
        ))

    def _decide(kind: str, payload: dict[str, Any], deadline: float) -> dict[str, Any] | None:
        if kind in {"preToolUse", "postToolUse", "nativeToolMutation", "nativeToolBatchMutation", "shellToolMutation", "mixedToolBatchMutation", "sessionStart", "sessionEnd"} and not getattr(hook_client, "_managed_session_admitted", lambda _: False)(payload):
            return None if kind in {"nativeToolMutation", "nativeToolBatchMutation", "shellToolMutation", "mixedToolBatchMutation"} else unadmitted_reply(kind, payload)
        if admission_closed and core.git_ops._windows_observation():
            if kind == "snapshot":
                return {"segment": segment_cache.pending_segment_for_path(core._hook_payload_cwd(payload))}
            raise HookUnavailable("admission-closed")
        if kind == "snapshot" and core.git_ops._windows_observation():
            cached = segment_cache.get_cached(core._hook_payload_cwd(payload))
            if cached is not None:
                return {"segment": cached}
        nonlocal lifecycle_count
        is_lifecycle = kind == "sessionStart"
        provisioning_start_event = threading.Event() if is_lifecycle else None
        lifecycle_key = ""
        lifecycle_completed = False
        if is_lifecycle:
            with lifecycle_count_lock:
                lifecycle_key, claimed = claim_resident_lifecycle(payload, lifecycle_claims)
                if not claimed:
                    return {}
                lifecycle_count += 1
                lifecycle_priority.set()
        try:
            handled, stateless = try_stateless_native_pre(
                kind, payload, deadline, lifecycle_priority, should_yield=resident_hook_should_yield,
                recheck=lambda: loop_governance.recheck_status_monitor(governance, "pre-mutation:hook-response"),
                decide=lambda: core._resident_hook_decision(
                    kind, payload, segment_cache=segment_cache, policy=hook_policy, deadline=deadline,
                ),
            )
            if handled:
                return stateless
            acquire_policy_lock(
                kind, deadline, state_lock, lifecycle_priority, resident_lifecycle_runway,
                timeout=resident_hook_lock_timeout, should_yield=resident_hook_should_yield,
            )
            try:
                loop_governance.recheck_status_monitor(governance, "pre-mutation:hook-response")
                targets = hook_policy.native_batch_targets(payload, include_shell=kind == "mixedToolBatchMutation") if kind in {"nativeToolBatchMutation", "mixedToolBatchMutation"} else hook_policy.mutation_targets(payload) if kind in {"postToolUse", "nativeToolMutation", "shellToolMutation"} else None
                if kind in ROSTER_MUTATIONS and targets != []:
                    worktrees_runtime.invalidate_targets(targets, fallback_cwd=core._hook_payload_cwd(payload))
                elif kind == "handoffWake":
                    worktrees_runtime.note_handoff_wake(payload.get("worktree_id"), worktree_path=payload.get("worktree_path"))
                result = core._resident_hook_decision(
                    kind, payload, segment_cache=segment_cache, policy=hook_policy,
                    deadline=deadline, provisioning_start_event=provisioning_start_event,
                )
                lifecycle_completed = True
                if _kind_wakes_sweep(kind, targets):
                    wake_event.set()
                return cast(dict[str, Any] | None, result)
            finally:
                state_lock.release()
                if provisioning_start_event is not None:
                    provisioning_start_event.set()
        except status_monitor_governance_deferred as exc:
            print(
                f"resident hook refused {kind} at {exc.result.get('checkpoint')}: "
                f"{exc.result.get('reason')} ({exc.result.get('status')})",
                file=sys.stderr,
            )
            raise HookUnavailable("governance-deferred") from exc
        finally:
            if is_lifecycle:
                with lifecycle_count_lock:
                    lifecycle_count -= 1
                    release_resident_lifecycle(lifecycle_key, lifecycle_claims, completed=lifecycle_completed)
                    if lifecycle_count == 0:
                        lifecycle_priority.clear()

    hook_server = None
    classify_server = None
    tracking_write_server = None
    retired_hook_servers: list[HookIpcServer] = []
    retired_classify_servers = []
    retired_tracking_write_servers = []

    def _start_request_surfaces() -> bool:
        nonlocal hook_server, classify_server, tracking_write_server
        if admission_closed or not published_lock or shutdown_requested.is_set() or not handover.promotion_requested:
            return False
        if handover.generation is None:
            handover.generation = status_monitor_cutover.active_generation_for_pid(os.getpid())
        if handover.generation is None:
            return False
        retirements.refresh(cleanup=False)
        try:
            worktrees_runtime.activate()
        except (ProjectionError, ProjectionUnavailable, OSError) as exc:
            print(f"current-roster authority unavailable: {exc}", file=sys.stderr)
            return False
        repositories_runtime.activate()
        allocation_linker.activate()
        dehydration.activate()
        if hook_server is None and hook_policy.ready():
            try:
                hook_server = HookIpcServer(
                    cast(Callable[..., dict[str, Any]], _decide),
                    read_demand_admitted=lambda: (
                        published_lock and not admission_closed and not shutdown_requested.is_set()
                    ),
                    read_demand_lock=state_lock,
                    native_mutation_decide=_decide,
                    native_mutation_admitted=getattr(hook_client, "_managed_session_admitted", lambda _: False),
                    worktree_changed=resident_push.notify,
                )
                hook_server.start()
            except Exception:
                hook_server = None
        elif hook_server is not None:
            hook_server.open_admission()
        if classify_server is None:
            try:
                classify_server = classify_daemon.start_server(_classify_compute)
                classify_server.start()
            except Exception:
                classify_server = None
        elif classify_server is not None:
            classify_server.open_admission()
        if tracking_write_server is None:
            try:
                tracking_write._ensure_verb_modules_loaded()
                tracking_write_server = tracking_write.start_server(worktrees_runtime.native_compute)
                tracking_write_server.start()
            except Exception:
                tracking_write_server = None
        elif tracking_write_server is not None:
            tracking_write_server.open_admission()
        return True

    def _close_request_surfaces() -> None:
        nonlocal hook_server, classify_server, tracking_write_server
        if hook_server is not None:
            retired_hook_servers.append(hook_server)
            hook_server.close()
            hook_server = None
        if classify_server is not None:
            retired_classify_servers.append(classify_server)
            classify_server.close()
            classify_server = None
        if tracking_write_server is not None:
            retired_tracking_write_servers.append(tracking_write_server)
            tracking_write_server.close()
            tracking_write_server = None

    def _close_request_surface_admission(reason: str = "superseded") -> None:
        """Keep degraded read routes and handler counts until custody settles."""
        keep_cleanup_reads = segment_cache.observation_busy(worktree_status_runtime)
        if hook_server is not None and not keep_cleanup_reads:
            hook_server.close_admission(reason)
        if classify_server is not None and not keep_cleanup_reads:
            classify_server.close_admission(reason)
        if tracking_write_server is not None:
            tracking_write_server.close_admission(reason)

    def _enter_drain_only_state() -> None:
        nonlocal admission_closed, published_lock
        admission_closed = True
        published_lock = False
        if core.git_ops._windows_observation():
            segment_cache.close_observation_admission()
        worktrees_runtime.close_admission("draining")
        repositories_runtime.close_admission("draining")
        allocation_linker.close_admission()
        dehydration.close_admission()
        _close_request_surface_admission()
        # Managed-mux pushes are a new-source admission vector; stateless
        # per-worktree status reads stay open (see close_admission's docstring).
        managed_mux_runtime.close_admission()

    worktree_status_runtime = worktree_status_daemon.InProcessRuntime()
    worktree_status_runtime.start(
        _core_helper("_aw_runtime_home", status_monitor_runtime._aw_runtime_home)() / "worktree-status-cache.sqlite3",
        worktree_status_compute,
        **({"cleanup_owner": segment_cache} if core.git_ops._windows_observation() else {}),
    )

    managed_mux_runtime = mux_link.InProcessRuntime()
    managed_mux_runtime.start(
        _core_helper("_aw_runtime_home", status_monitor_runtime._aw_runtime_home)() / "managed-mux-cache.json",
        on_change=lambda entry: resident_push.notify(entry.get("worktree_path")),
    )

    def _lock_extra() -> dict[str, Any]:
        from .status_monitor_publication import lock_extra

        return lock_extra(
            prefix=my_prefix, mux=mux_bin, generation=PROCESS_GENERATION,
            version=PROCESS_VERSION, slot=my_slot, installation_context=installation_context,
            hook_server=hook_server, classify_server=classify_server,
            tracking_write_server=tracking_write_server, published=published_lock,
            worktrees_runtime=worktrees_runtime, worktree_status_runtime=worktree_status_runtime,
            managed_mux_runtime=managed_mux_runtime, configuration_ready=configuration_ready,
            control_port=control_server.port, classify_fields=classify_daemon.rendezvous_fields,
            tracking_fields=tracking_write.rendezvous_fields,
        )

    def _publish_lock(*, routing_held: bool = False) -> bool:
        nonlocal discovery_published
        discovery_published = publish_lock(lock, extra=_lock_extra(), routing_held=routing_held)
        return discovery_published

    def _hook_busy() -> bool:
        return surface_busy(hook_server, retired_hook_servers)

    def _classify_busy() -> bool:
        return surface_busy(classify_server, retired_classify_servers)

    def _tracking_write_busy() -> bool:
        return surface_busy(
            tracking_write_server, retired_tracking_write_servers,
        ) or tracking_write.has_inflight_write()

    def _cleanup_retired_request_surfaces() -> None:
        with state_lock:
            prune_retired_surfaces(
                retired_hook_servers, retired_classify_servers, retired_tracking_write_servers,
                tracking_write.has_inflight_write,
            )

    def _drain_busy_reasons() -> list[str]:
        reasons: list[str] = []
        if sweep_active:
            reasons.append("sweep")
        if _hook_busy():
            reasons.append("hook")
        if _classify_busy():
            reasons.append("classify")
        if _tracking_write_busy():
            reasons.append("tracking-write")
        if allocation_linker.active_count():
            reasons.append("allocation-link")
        reasons.extend(["dehydration"] if dehydration.busy() else [])
        if worktrees_runtime.feed.active_count():
            reasons.append("worktrees-feed")
        reasons.extend(worktrees_runtime.agenda_busy(control_server))
        reasons.extend(worktrees_runtime.observation_busy(control_server))
        if control_server.current_read_count():
            reasons.append("worktrees-read")
        if control_server.current_read_count(repository_map.READ_ACTION):
            reasons.append("repos-map-read")
        if control_server.current_read_count("configuration-owner-read"):
            reasons.append("configuration-owner-read")
        if repositories_runtime.health()["repositories"]["refreshing"]:
            reasons.append("repos-map-producer")
        reasons.extend(segment_cache.custody_busy_reasons(worktree_status_runtime))
        return reasons

    def _drain_observations() -> dict[str, int]:
        return drain_observations(
            sweep_active=sweep_active,
            hooks=([hook_server] if hook_server is not None else []) + retired_hook_servers,
            classifiers=([classify_server] if classify_server is not None else []) + retired_classify_servers,
            writers=([tracking_write_server] if tracking_write_server is not None else []) + retired_tracking_write_servers,
            tracking_write=tracking_write, allocation_linker=allocation_linker,
            worktrees_runtime=worktrees_runtime, control_server=control_server,
            repositories_runtime=repositories_runtime, lifecycle_count=lifecycle_count,
            segment_cache=segment_cache, worktree_status_runtime=worktree_status_runtime,
        )

    from . import configuration_resident, status_monitor_recovery_contract as guarded_recovery

    configuration_ready = configuration_resident.prepare()
    try:
        control_server = status_monitor_cutover.ControlServer(
            lambda action, payload: _handle_control(action, payload),
            port=getattr(args, "control_port", None),
            stream_handle=worktrees_runtime.stream,
        )
    except OSError as error:
        if (
            sys.platform == "linux" and passive_mode and os.environ.get(preparation.ENV)
            and error.errno == errno.EADDRINUSE
        ):
            print(f"Status monitor successor could not bind: {error}", file=sys.stderr, flush=True)
            return PREPARED_PORT_BUSY_EXIT
        raise
    empty_strikes = 0
    idle_guard = None
    max_empty_strikes = 3
    exit_reason = "loop-error"

    def _handle_control(action: str, payload: dict[str, Any], *, routing_held: bool = False) -> dict[str, Any]:
        nonlocal admission_closed, published_lock, exit_reason
        if action == preparation.ACTION:
            with state_lock:
                if published_lock or not preparation.cancel(
                    payload, root=status_monitor_runtime._aw_runtime_home(), port=control_server.port, passive=passive_mode,
                ):
                    return {"shutdown": False}
                return _handle_control("shutdown", {})
        if action == "health":
            health = guarded_recovery.monitor_health(
                worktrees_runtime, repositories_runtime, allocations=allocation_linker,
                shutdown=shutdown_requested.is_set(), draining=admission_closed,
                published=published_lock and discovery_published,
            )
            health["predecessorRetirement"] = retirements.health()
            health["drain"] = _drain_observations()
            health["capabilities"].append(preparation.CAPABILITY)
            health["capabilities"].append(HANDOFF_CAPABILITY)
            health["configurationOwner"] = {"status": "ready" if configuration_ready else "unavailable"}
            if configuration_ready:
                health["capabilities"].append("configuration-owner-read/v1")
            return health
        if action == "configuration-owner-read":
            from .configuration_resident import read_configuration

            if not configuration_ready or admission_closed or shutdown_requested.is_set() or not handover.read_admitted():
                return {"contract_version": 1, "status": "unavailable"}
            result = read_configuration(payload, runtime_home=status_monitor_runtime._aw_runtime_home())
            if admission_closed or shutdown_requested.is_set() or not handover.read_admitted():
                return {"contract_version": 1, "status": "unavailable"}
            return result
        if action == HANDOFF_ACTION:
            with state_lock:
                return handover.accept(status_monitor_cutover.routing_dir(), os.getpid(), payload)
        if action in {"agenda-read", "agenda-publish", "fleet-mirror-read", "fleet-mirror-apply", "terminal-control"}:
            return worktrees_runtime.agenda_handle(action, payload)
        if action in {OBSERVATION_READ_ACTION, OBSERVATION_HISTORY_ACTION}:
            if not handover.read_admitted():
                worktrees_runtime.close_admission("superseded")
            return (
                worktrees_runtime.observation_history(payload)
                if action == OBSERVATION_HISTORY_ACTION
                else worktrees_runtime.observation_read(payload)
            )
        if action == "picker-bootstrap":
            return worktrees_runtime.picker_bootstrap(payload)
        if action == READ_ACTION:
            if not handover.read_admitted():
                worktrees_runtime.close_admission("superseded")
            return worktrees_runtime.handle(payload)
        if action == repository_map.READ_ACTION:
            if not handover.read_admitted():
                repositories_runtime.close_admission("superseded")
            return repositories_runtime.read(payload)
        if action == "promote":
            handover.announce(status_monitor_cutover.routing_dir(), os.getpid())
            trace = DrainTrace(
                status_monitor_cutover.routing_dir(), role="daemon",
                port=control_server.port, action=action, observe=_drain_observations,
            )
            with trace.stage("state-lock"):
                with state_lock:
                    if shutdown_requested.is_set():
                        return {"adopted": False, "error": "monitor is shutting down"}
                    handover.promotion_requested = True
                    if status_monitor_cutover.active_generation_for_pid(os.getpid()) is None:
                        return {"adopted": False, "error": "current-roster authority unavailable"}
                    handover.reopen()
                    admission_closed = False
                    with trace.stage("retired-cleanup"):
                        _cleanup_retired_request_surfaces()
                    published_lock = True
                    with trace.stage("activate-publisher"):
                        published_lock = _start_request_surfaces()
                    if not published_lock:
                        trace.emit("promotion-refused", "fail")
                        wake_event.set()
                        return {"adopted": False, "error": "current-roster authority unavailable"}
                    if core.git_ops._windows_observation():
                        segment_cache.open_observation_admission()
                    with trace.stage("publish-lock"):
                        if not _publish_lock():
                            _enter_drain_only_state()
                            return {"adopted": False, "error": "monitor discovery publication refused"}
                    exit_reason = "loop-error"
            from . import runtime_monitor_grace

            runtime_monitor_grace.arm(
                status_monitor_runtime._aw_runtime_home(),
                ready=lambda: guarded_recovery.serving_ready(_handle_control("health", {})),
            )
            trace.emit("complete", "ok")
            roster_cadence.reset(); wake_event.set()
            return {"adopted": True}
        if action == "shutdown":
            with state_lock:
                shutdown_requested.set()
                _enter_drain_only_state()
                worktrees_runtime.close_admission("shutdown")
                repositories_runtime.close_admission("shutdown")
            wake_event.set()
            return {"shutdown": True}
        if action == guarded_recovery.ACTION:
            with state_lock:
                return guarded_recovery.handle(
                    payload, directory=status_monitor_cutover.routing_dir(),
                    generation=cast(str, PROCESS_GENERATION), port=control_server.port,
                    reopen=lambda: _handle_control("undrain", {}, routing_held=True),
                    close_on_failure=_enter_drain_only_state,
                    lock_timeout=status_monitor_cutover._READ_TIMEOUT_S,
                )
        if action == "undrain":
            trace = DrainTrace(
                status_monitor_cutover.routing_dir(), role="daemon",
                port=control_server.port, action=action, observe=_drain_observations,
            )
            with trace.stage("state-lock"):
                with state_lock:
                    if shutdown_requested.is_set():
                        return {"draining": True, "error": "monitor is shutting down"}
                    admission_closed = False
                    handover.reopen()
                    with trace.stage("retired-cleanup"):
                        _cleanup_retired_request_surfaces()
                    published_lock = True
                    with trace.stage("activate-publisher"):
                        published_lock = _start_request_surfaces()
                    if not published_lock:
                        _enter_drain_only_state()
                        trace.emit("undrain-refused", "fail")
                        wake_event.set()
                        return {"draining": True, "error": "current-roster authority unavailable"}
                    if core.git_ops._windows_observation():
                        segment_cache.open_observation_admission()
                    with trace.stage("publish-lock"):
                        if not _publish_lock(routing_held=routing_held):
                            _enter_drain_only_state()
                            return {"draining": True, "error": "monitor discovery publication refused"}
                    exit_reason = "loop-error"
            trace.emit("complete", "ok")
            roster_cadence.reset(); wake_event.set()
            return {"draining": False}
        if action != "drain":
            return {"ok": False, "error": f"unsupported action {action!r}"}
        timeout = float(payload.get("timeout") or 0.0)
        poll = float(payload.get("poll") or 0.1)
        with state_lock:
            if core.git_ops._windows_observation():
                segment_cache.close_observation_admission()
            force = bool(payload.get("force")) and not (
                core.git_ops._windows_observation() and any(segment_cache.observation_counts())
            )
        return drain_with_diagnostics(
            state_lock=state_lock, enter=_enter_drain_only_state,
            cleanup=_cleanup_retired_request_surfaces, busy=_drain_busy_reasons,
            observe=_drain_observations, directory=status_monitor_cutover.routing_dir(),
            port=control_server.port, timeout=timeout, poll=poll, force=force,
        )

    from . import guarded_anchors

    control_server.start()
    # Slow fail-open guard preparation must not delay the update health gate.
    guard_prep = guarded_anchors.start_resident_preparation()
    if not passive_mode:
        status_monitor_cutover.publish_route(control_server.port, pid=os.getpid(), version=None)
    published_lock = _start_request_surfaces()
    if published_lock:
        _publish_lock()
    exit_trace = MonitorExitTrace(status_monitor_cutover.routing_dir(), control_server.port)

    def _idle_candidate_still_empty() -> bool:
        retirements.refresh(cleanup=False)
        return (
            exit_trace.begin_idle()
            and exit_trace.check("active-route", status_monitor_cutover.active_generation_for_pid(os.getpid()) is not None)
            and exit_trace.check("admission", published_lock and not admission_closed and not shutdown_requested.is_set())
            and exit_trace.check("picker", not monitor_roots.live_picker_projects())
            and exit_trace.check("list", not core.list_cache.recent_demand_projects())
            and exit_trace.check("worktree-mux", not reconciler.has_live_worktree_mux)
            and exit_trace.check("worktree-status", not worktree_status_runtime.has_active_demand())
            and exit_trace.check("managed-mux", not managed_mux_runtime.has_active_demand())
            and exit_trace.check("worktrees-roster", not worktrees_runtime.demand_projects())
            and exit_trace.check("repositories", not repositories_runtime.has_active_demand())
            and exit_trace.check("in-flight", not _drain_busy_reasons())
            and exit_trace.check("allocation", not allocation_linker.has_demand())
            and exit_trace.check("dehydration", not dehydration.has_demand())
            and exit_trace.check("psmux-restore", resume_restorer is None or not resume_restorer.has_demand)
            and exit_trace.check("retirement", not retirements.pending)
            and exit_trace.check("guard-preparation", not guard_prep.is_alive())
            # A completed handler publishes demand before its busy count drops.
            and exit_trace.check("recent-tool-hook", hook_server is None or not hook_server.has_recent_hook_demand())
        )
    try:
        from . import failure_telemetry; failure_telemetry.init_daemon_writer()
        repositories_runtime.start(interval)
        while True:
            complete_publication(
                status_monitor_runtime._aw_runtime_home(),
                promote=lambda: _handle_control("promote", {}),
                ready=lambda: guarded_recovery.serving_ready(_handle_control("health", {})),
            )
            if core.git_ops._windows_observation():
                segment_cache.settle_pending_once()
            _cleanup_retired_request_surfaces()
            active_generation = status_monitor_cutover.active_generation_for_pid(os.getpid())
            retirements.refresh(cleanup=active_generation is not None)
            readers_ready = (
                worktrees_runtime.health()["worktrees"]["status"] == "ready"
                and repositories_runtime.health()["repositories"]["admitting"]
            )
            if handover.promotion_requested and active_generation is not None and (not published_lock or not readers_ready or not discovery_published):
                with state_lock:
                    if (
                        not admission_closed and not shutdown_requested.is_set()
                        and (not published_lock or not readers_ready or not discovery_published)
                    ):
                        published_lock = True
                        published_lock = _start_request_surfaces()
                        if published_lock:
                            _publish_lock()
            if handover.generation is None:
                handover.generation = active_generation if handover.promotion_requested else None
                if handover.promotion_requested and handover.generation is None and runtime_superseded():
                    if not core.git_ops._windows_observation():
                        exit_reason = "superseded-runtime"
                        break
                    with state_lock:
                        _enter_drain_only_state()
                    if not any(segment_cache.observation_counts()):
                        exit_reason = "superseded-runtime"
                        break
                elif not handover.promotion_requested and handover.passive_superseded_ready(handover.generation is None and runtime_superseded(), self_retire_confirmations):
                    exit_reason = "superseded-passive"; break
            if shutdown_requested.is_set():
                if shutdown_requested_since is None:
                    shutdown_requested_since = time.monotonic()
                if (
                    not _drain_busy_reasons()
                    or (
                        time.monotonic() - shutdown_requested_since >= _SELF_RETIRE_MAX_GRACE_S
                        and not segment_cache.observation_busy(worktree_status_runtime)
                    )
                ):
                    # The bounded request may report blocked; native custody stays owned.
                    exit_reason = "shutdown-requested"
                    break
            if handover.generation is not None:
                try:
                    superseded = handover.observe(status_monitor_cutover.routing_dir(), os.getpid())
                except Exception:
                    superseded = False
                if superseded:
                    with state_lock:
                        _enter_drain_only_state()
                _lease = handover.release_cold_lease(
                    _lease, status_monitor_cutover.routing_dir(), os.getpid(),
                )
                if handover.retirement_drain_satisfied(superseded=superseded, reasons=_drain_busy_reasons(), observation_busy=segment_cache.observation_busy(worktree_status_runtime), max_grace_s=_SELF_RETIRE_MAX_GRACE_S):
                    self_retire_confirms += 1
                    if self_retire_confirms >= self_retire_confirmations:
                        if exit_reason != "idle-no-demand":
                            exit_reason = "superseded-route"
                        break
                else:
                    self_retire_confirms = 0
            with state_lock:
                can_sweep = published_lock and not admission_closed and active_generation is not None
                if can_sweep:
                    sweep_active = True
            if not can_sweep:
                _wake_interruptible_wait(wake_event, interval)
                continue
            try:
                loop_governance.recheck_status_monitor(governance, "iteration-boundary")
                from . import status_monitor_log_rotation

                status_monitor_log_rotation.rotate_live_log(
                    status_monitor_cutover.monitor_log_path(status_monitor_runtime._daemon_cwd()),
                )
                loop_governance.recheck_status_monitor(governance, "pre-mutation:lock-renewal")
                _publish_lock()
                pane_args_sweeper.maybe_sweep(sweep_mux_pane_args)
                fast_project_resolver.refresh()
                with state_lock:
                    allocation_linker.discover()
                allocation_linker.tick()
                dehydration.tick()
                external_projects = scheduled_roster_projects(
                    monitor_roots.live_picker_projects(), core.list_cache.recent_demand_projects(),
                    worktrees_runtime.demand_projects(), managed_mux_runtime.cache,
                ) | worktrees_runtime.active_claimed_projects()
                registered_content: dict[str, str | None] = {}
                served = run_monitor_sweep(
                    core._monitor_sweep,
                    mux_bin,
                    token,
                    my_prefix,
                    ctx_done,
                    progress=presentation_progress,
                    content_paths=registered_content,
                    refresh_content=monitor_content_refresher(
                        registered_content, segment_cache, loop_governance.recheck_status_monitor,
                        status_monitor_governance_deferred, project_lock=state_lock,
                        lifecycle_priority=lifecycle_priority, governance=governance,
                        config_cache_for_project=_config_cache_for_project,
                    ),
                    state_snapshot=lambda project: passive_presentation_snapshot(worktrees_runtime, project),
                    interval=interval,
                    picker_projects=roster_cadence.select_projects(
                        external_projects,
                        worktrees_runtime.take_changed_projects(fast_project_resolver, deferred=roster_cadence.deferred_projects()),
                        worktrees_runtime.pending_refresh_ids(),
                        interval=interval,
                    ),
                    catalog_observer=psmux_hibernate_restore.monitor_catalog_observer(
                        reconciler.observe_mux, resume_restorer, managed_mux_cache=managed_mux_runtime.cache,
                        session_projects=session_projects, project_resolver=fast_project_resolver,
                    ),
                    pane_observer=pane_reconciler.observe,
                    segment_cache=segment_cache, published=published, incarnations=incarnations,
                    session_projects=session_projects, project_lock=state_lock,
                    lifecycle_priority=lifecycle_priority, governance=governance,
                    managed_mux_cache=managed_mux_runtime.cache,
                    config_cache_for_project=_config_cache_for_project,
                    roster_publisher=lambda: roster_cadence.publish_active(lambda: publish_active_project(
                        worktrees_runtime, observe_records=allocation_linker.observe,
                        managed_mux_cache=managed_mux_runtime.cache, on_progress=presentation_progress,
                        content_cache=segment_cache, content_admitted=lambda: not lifecycle_priority.is_set(),
                        content_recheck=lambda: loop_governance.recheck_status_monitor(governance, "pre-mutation:render-status"),
                        publication_lock=state_lock,
                        publication_recheck=lambda: recheck_publication(governance, lifecycle_priority),
                        allow_incremental=roster_cadence.incremental_allowed(core.cfg.project_name()), sweep_mode=roster_cadence.sweep_mode(core.cfg.project_name()),
                        **({"cleanup_owner": segment_cache} if core.git_ops._windows_observation() else {}),
                    ), was_incremental=worktrees_runtime.last_publish_was_incremental),
                    roster_failure=worktrees_runtime.producer_failed,
                )
                fast_project_resolver.refresh_sessions()
                wait_for_lifecycle_priority(lifecycle_priority)
                with state_lock:
                    due_restore = psmux_hibernate_restore.run_resident_reconcile_steps(
                        reconciler=reconciler, pane_reconciler=pane_reconciler, resume_restorer=resume_restorer,
                        mux_bin=mux_bin, governance=governance, managed_mux_cache=managed_mux_runtime.cache,
                        deferred_exc=status_monitor_governance_deferred,
                    )
                if due_restore is not None and resume_restorer is not None:
                    psmux_hibernate_restore.run_due_restore_step(
                        resume_restorer=resume_restorer, due=due_restore, governance=governance, deferred_exc=status_monitor_governance_deferred,
                    )
                sweep_active = False
            except status_monitor_governance_deferred as exc:
                sweep_active = False
                print(
                    "status-monitor backing off at "
                    f"{exc.result.get('checkpoint')}: "
                    f"{exc.result.get('reason')} ({exc.result.get('status')})",
                    file=sys.stderr,
                )
                time.sleep(core._GOVERNANCE_BACKOFF_SECONDS)
                continue
            if served < 0:
                roster_cadence.wait(wake_event, external_projects, interval=interval, wait_fn=_wake_interruptible_wait)
                continue

            if (
                served == 0
                and not external_projects
                and _idle_candidate_still_empty()
            ):
                empty_strikes += 1
                if empty_strikes >= max_empty_strikes:
                    retry_mux = _core_helper("_monitor_list_sessions", status_monitor_runtime._monitor_list_sessions)(mux_bin) if mux_bin else {}
                    retry_wt = bool(
                        retry_mux is not None and any(name.startswith("wt-") for name in retry_mux)
                    )
                    if retry_wt:
                        reconciler.observe_mux(set(cast(dict[str, tuple[int, str]], retry_mux)))
                    if retry_wt or not _idle_candidate_still_empty():
                        empty_strikes = 0
                    else:
                        idle_guard = cast("Callable[..., SingleInstance | None]", handover.idle_guard)(status_monitor_cutover.routing_dir())
                        if idle_guard is not None:
                            with state_lock:
                                if _idle_candidate_still_empty():
                                    _enter_drain_only_state()
                                    handover.retiring = True
                                    exit_reason = "idle-no-demand"
                                else:
                                    idle_guard.release()
                                    idle_guard = None
                            if idle_guard is not None:
                                if not _drain_busy_reasons():
                                    break
                                # Accepted work drains under resident custody, not
                                # the installer gate; admission stays closed.
                                idle_guard.release()
                                idle_guard = None
                        empty_strikes = 0
            else:
                empty_strikes = 0
            roster_cadence.wait(wake_event, external_projects, interval=interval, wait_fn=_wake_interruptible_wait)
    finally:
        from .status_monitor_retirement import retire_monitor
        def _close_monitor_admission() -> None:
            if core.git_ops._windows_observation():
                segment_cache.close_observation_admission()
            with state_lock:
                shutdown_requested.set()
                _enter_drain_only_state()
                worktrees_runtime.close_admission("shutdown")
                repositories_runtime.close_admission("shutdown")
            dehydration.shutdown_or_raise()  # an unsettled pass keeps ownership; retirement retries
            guarded_anchors.settle_resident_preparation(guard_prep)  # bounded; outside state_lock

        with exit_trace.retiring(exit_reason, sys.exc_info()[1]):
            retire_monitor(
                close_admission=_close_monitor_admission, repositories_runtime=repositories_runtime,
                worktrees_runtime=worktrees_runtime, close_request_surfaces=_close_request_surfaces,
                control_server=control_server,
                worktree_status_runtime=worktree_status_runtime, managed_mux_runtime=managed_mux_runtime,
                lock=lock, original_error=sys.exc_info()[1],
                allocation_linker=allocation_linker,
                retirement_guard=idle_guard,
                finish_observation_custody=lambda: segment_cache.finish_custody(
                    worktree_status_runtime, lambda: _wake_interruptible_wait(wake_event, interval),
                ),
            )
    return 0
