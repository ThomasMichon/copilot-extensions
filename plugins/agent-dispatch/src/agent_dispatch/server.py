"""Run the coordinator with uvicorn (the ``agent-dispatch serve`` command)."""

from __future__ import annotations

from agent_procutil.daemon_instances import daemon_entrypoint

import logging
import os
import socket
import sys
import threading
import time
from dataclasses import replace
from functools import partial
from pathlib import Path
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI

from . import __version__, telemetry
from .action_controls import require_worker_admission
from .config import (
    Config,
    coordinator_start_lock_path,
    has_live_local_coordinator,
    load_config,
    requires_token_bind,
    routing_dir,
    run_dir,
)
from .control_authority import ControlAuthority, as_control_authority
from .coordinator import create_app
from .coordinator_writer_stores import require_ordinary_side_stores
from .epoch_task_queue import EpochTaskQueue
from .queue import TaskQueue
from .queue_writer_epoch import QueueWriterAccess, WriterEpochRefused, require_unenrolled_queue
from .registrar_discovery import RegistrarSources
from .rendezvous import clear_endpoint, write_endpoint
from .single_instance import SingleInstance

if TYPE_CHECKING:
    from .native_coordinator_start import ActivatedCoordinatorSocket, NativeCoordinatorStart

log = logging.getLogger("agent-dispatch.server")

def _uvicorn_access_log_enabled() -> bool:
    """Keep uvicorn per-request access logs opt-in so loopback polls don't bloat logs."""
    return os.environ.get("AGENT_DISPATCH_ACCESS_LOG", "").strip().lower() in (
        "1", "true", "yes", "on",
    )


# Set once this coordinator process has logged a START lifecycle record, so the
# shutdown path emits a matching STOP even after a cutover demotes us. One
# coordinator per process, so a module-level flag is sufficient.
_lifecycle_started = False
# Last routing-table ownership this process established or observed. A
# transient routing read failure must not strand durable wakes, and must not
# make a passive/demoted process seize them.
_wake_route_owned = False
_pending_discovery: Config | None = None
_local_control_server: Any | None = None
# Throttle for the missing-active self-heal probe below: this check runs on
# every wake-drain poll (as often as every 0.25s while idle), but the probe it
# triggers does a real socket connect, so it is rate-limited independently of
# the wake-poll cadence.
_MISSING_ACTIVE_HEAL_INTERVAL_S = 5.0
_last_missing_active_heal_attempt = 0.0


class UnsafeBindError(RuntimeError):
    """Raised when the coordinator would bind the LAN without a bearer token."""


class CoordinatorAlreadyLiveError(RuntimeError):
    """Raised when a non-passive, non-forced ``serve()`` would seize the active
    route from an already-live coordinator (ThomasMichon/copilot-extensions#3066).

    A caller-side pre-check (e.g. the CLI's ``_cmd_serve``) is a cheap, friendly
    fast path, but is not atomic against a second, concurrent non-passive
    ``serve()`` racing the same decision -- both could observe "not live" before
    either publishes. This is raised from *inside* ``serve()``, guarded by a
    ``SingleInstance`` lock held across the re-check and the routing-table
    publish, so only one non-passive starter can ever win that race.
    """


def check_bind_safety(cfg: Config) -> None:
    """Refuse to expose the task-control API on all interfaces unauthenticated.

    Binding a wildcard host (``0.0.0.0``/``::``) puts the coordinator on the LAN;
    without a bearer token that is an open remote-control surface. A **token is
    mandatory** in that mode. (A specific host-local bind -- loopback, a Windows
    vEthernet(WSL) IP, or a Docker bridge gateway -- is a deliberate non-LAN
    interface choice and is allowed without this guard; scope it off the LAN with
    a firewall as appropriate.)
    """
    if requires_token_bind(cfg.host) and not cfg.token:
        raise UnsafeBindError(
            f"refusing to bind {cfg.host}:{cfg.port} without a bearer token: the "
            "agent-dispatch task-control API must not be exposed on the LAN "
            "unauthenticated. Set AGENT_DISPATCH_TOKEN (and firewall the port off "
            "the LAN), or bind a specific host-local interface instead."
        )


def _default_config() -> Config:
    """Environment config whose control authority resolves on demand.

    Never fetches the control token at startup: a credential store that is
    briefly unavailable must not crash or degrade the coordinator.
    """
    return replace(load_config(), control_token=ControlAuthority.from_env())


def build_app(
    cfg: Config | None = None,
    *,
    replay_consumer_factory: Callable[..., Any] | None = None,
    local_control_ipc: bool = False,
    writer_epoch: QueueWriterAccess | None = None,
    native: ActivatedCoordinatorSocket | None = None,
) -> FastAPI:
    """Construct the coordinator; only a trusted embedding selects replay or an epoch."""
    cfg = cfg or _default_config()
    database = Path(cfg.db_path).expanduser()
    if native is not None and writer_epoch is not native.writer_epoch:
        raise WriterEpochRefused("native coordinator requires its admitted writer epoch")
    if native is None:
        require_ordinary_side_stores(database)
    if writer_epoch is None:
        require_unenrolled_queue(database)
    elif writer_epoch.database != database.absolute():
        raise WriterEpochRefused("coordinator database does not match the selected writer epoch")
    from .assignment_admission import configured_writer

    ordinary_local = cfg.relationship_admission == "local-ordinary"
    if ordinary_local and cfg.relationship_authority != "local":
        raise ValueError("local ordinary relationship admission requires local queue authority")
    relationship_writer = (
        None if ordinary_local else configured_writer(
            cfg.relationship_admission, cfg.relationship_authority,
        )
    )
    # Install a telemetry sink if one is configured (generic open hook; a no-op
    # unless a consumer wired a sink). Prefer a convention-located config file
    # (env-free); fall back to the environment so env-wired deploys don't
    # regress. Fail-open either way.
    from .consumer_telemetry import load_policy
    from process_telemetry.emission import LEGACY

    telemetry_policy = load_policy()
    if telemetry_policy is LEGACY:
        if not telemetry.load_sink_from_config():
            telemetry.load_sink_from_env()
    queue_factory: Callable[..., TaskQueue]
    if writer_epoch is None:
        database.parent.mkdir(parents=True, exist_ok=True)
        queue_factory = partial(TaskQueue, database)
    else:
        queue_factory = partial(EpochTaskQueue, writer_epoch)
    queue = queue_factory(
        worker_admission=require_worker_admission, relationship_writer=relationship_writer,
        relationship_authority=cfg.relationship_authority, reuse_connections=True,
    )
    if ordinary_local:
        from .assignment_local_ordinary import LocalOrdinaryRelationshipWriter

        queue._ordinary_relationship_writer = LocalOrdinaryRelationshipWriter(queue)
    if ordinary_local or (
        cfg.relationship_admission is None and cfg.relationship_authority is None
    ):
        from .assignment_local_standing import LocalStandingRelationshipWriter

        queue._standing_relationship_writer = LocalStandingRelationshipWriter(queue)
    app = create_app(
        queue, token=cfg.token, control_token=cfg.control_token,
        sweep_interval=cfg.sweep_interval,
        orphan_grace=cfg.orphan_grace, wake_interval=0.25,
        handoff_fallback_enabled=cfg.handoff_fallback_enabled,
        handoff_fallback_grace=cfg.handoff_fallback_grace,
        wake_is_active=_owns_active_route if native is None else native.owns_route,
        replay_consumer_factory=replay_consumer_factory,
        cohort_sources=RegistrarSources(),
        pool_publication_enabled=cfg.pool_publication_enabled,
        periodic_relevance_interval=(
            60.0
            if (as_control_authority(cfg.control_token).configured or local_control_ipc)
            else 0.0
        ),
        consumer_telemetry=telemetry_policy,
        local_control_ipc=local_control_ipc,
        native_writers=None if native is None else native.binding.stores,
    )
    from .source_start import behavior_identity, config_identity

    app.state.runtime_config_identity = config_identity(cfg)
    app.state.runtime_behavior_identity_v1 = behavior_identity(cfg)
    if native is not None:
        app.state.native_coordinator_binding = native.binding
    return app


def _owns_active_route() -> bool:
    """Return whether this process owns the coordinator's active route.

    Preserve the last authoritative result across routing-table I/O failures.
    This lets an active coordinator keep draining during discovery degradation
    without allowing a passive or demoted process to infer ownership.

    When the table has **no** ``active`` claim at all (the shape a clean
    shutdown via ``clear_if_owner`` leaves behind when no successor ever
    publishes itself -- see ``zdd.routing.reap_stale_active``), no process
    would otherwise ever notice: that watchdog only runs at coordinator
    startup and at the start of a cutover, neither of which happens on its
    own. Any live coordinator's own wake-drain poll is a convenient, already-
    recurring hook to self-heal that case, throttled well below the poll
    cadence since it does a real socket probe.
    """
    global _wake_route_owned, _last_missing_active_heal_attempt, _pending_discovery
    try:
        from zdd import routing

        table = routing.read_table(routing_dir())
        if table is None:
            # Unreadable/absent table: ambiguous (could be a transient I/O
            # blip), not positive evidence no one owns the route -- preserve
            # the last known-good value rather than guessing.
            return _wake_route_owned
        raw = table.get("active")
        if not isinstance(raw, dict):
            if _pending_discovery is not None:
                _wake_route_owned = False
                return False
            # Confirmed: this table has no active claim at all. Attempt the
            # self-heal, but if it cannot restore one (dead/missing
            # `previous`, throttled, or a failed probe), this is positive
            # evidence no process currently owns the route -- unlike the
            # unreadable-table case above, there is nothing ambiguous here,
            # so the stale cached value must not be trusted either.
            now = time.monotonic()
            if now - _last_missing_active_heal_attempt >= _MISSING_ACTIVE_HEAL_INTERVAL_S:
                _last_missing_active_heal_attempt = now
                try:
                    svc = "agent-dispatch"  # marketplace-isolation: allow legacy-compatibility
                    routing.reap_stale_active(routing_dir(), service=svc)
                except Exception:
                    log.debug(
                        "missing-active self-heal probe failed", exc_info=True
                    )
                else:
                    table = routing.read_table(routing_dir())
                    raw = (
                        table.get("active")
                        if isinstance(table, dict)
                        else None
                    )
                    if isinstance(raw, dict) and raw.get("pid") is not None:
                        _wake_route_owned = raw.get("pid") == os.getpid()
                        return _wake_route_owned
            _wake_route_owned = False
            return _wake_route_owned
        # An active dict with no recorded pid is not a "missing claim" --
        # reap_stale_active has nothing to repair there, and it must not be
        # treated as owned just because a previous check happened to return
        # True: fall through to the plain pid comparison below, which
        # correctly evaluates to False (``None != os.getpid()``).
        _wake_route_owned = raw.get("pid") == os.getpid()
        if _wake_route_owned and _pending_discovery is not None:
            from .runtime_version import write_running_version

            if advertise_endpoint(_pending_discovery) is not None:
                write_running_version()
                _pending_discovery = None
        return _wake_route_owned
    except Exception:
        log.debug("wake active-route check failed", exc_info=True)
        return _wake_route_owned


def advertise_endpoint(cfg: Config) -> Path | None:
    """Write the rendezvous file advertising the coordinator's bound endpoint.

    Discovery: clients resolve the coordinator here (env override -> file ->
    legacy fixed port). Under Stage C the advertised port is the OS-assigned one,
    so this file is how discovery-capable clients find the dynamic port.
    Best-effort -- a write failure only degrades discovery, never the server.
    Returns the file path or ``None``.
    """
    if _local_control_server is not None:
        try:
            _local_control_server.advertise()
        except Exception as exc:
            log.warning("could not advertise local control endpoint (%s)", exc)
    try:
        return write_endpoint(run_dir(), "tcp", f"{cfg.host}:{cfg.port}")
    except OSError as exc:
        log.warning("could not write rendezvous file (%s); discovery degraded", exc)
        return None


class CoordinatorDeselectedError(RuntimeError):
    """Raised when current-version no longer selects this coordinator generation."""


def _publish_routing(
    cfg: Config,
    bound_port: int,
    *,
    passive: bool = False,
    advertise_fn: Callable[[], Any] | None = None,
) -> None:
    """Publish this coordinator into the shared zdd routing table (best-effort).

    A passive cutover instance must NOT seize the active route until the
    orchestrator flips it on promotion (invariant #5), so it publishes nothing.
    """
    if passive:
        return
    from .install_paths import install_dir
    from .publication_lease import ordinary_selection_matches, publication_lease_for

    install_root = install_dir()
    try:
        lease_ctx = publication_lease_for(install_root)
        lease_ctx.__enter__()
    except CoordinatorDeselectedError:
        raise
    except Exception as exc:
        raise CoordinatorDeselectedError(
            f"coordinator publication lease unavailable ({type(exc).__name__}): {exc}"
        ) from exc
    published = False
    try:
        try:
            matched, effective = ordinary_selection_matches(install_root, __version__)
        except CoordinatorDeselectedError:
            raise
        except Exception as exc:
            raise CoordinatorDeselectedError(
                f"coordinator selection check failed ({type(exc).__name__}): {exc}"
            ) from exc
        if not matched:
            raise CoordinatorDeselectedError(
                f"coordinator version {__version__!r} is no longer selected "
                f"(selected={effective!r}); aborting startup"
            )
        if advertise_fn is not None:
            advertise_fn()
        try:
            from zdd import routing

            try:
                # Dead-port watchdog: retire any advertised-but-dead endpoint a prior
                # crashed coordinator/cutover left before we announce ourselves.
                svc = "agent-dispatch"  # marketplace-isolation: allow legacy-compatibility
                routing.reap_stale_active(routing_dir(), service=svc)
            except Exception:
                log.debug("startup dead-port sweep skipped", exc_info=True)
            routing.publish_active(
                routing_dir(),
                # Normalize a bracketed IPv6 wildcard ("[::]") to zdd routing's
                # own canonical form ("::") before publishing: zdd.routing
                # .Endpoint.client_host only special-cases the unbracketed form,
                # so a bracketed bind would otherwise round-trip through the
                # routing table unnormalized and produce an unroutable
                # "http://[::]:<port>" client URL, misclassifying a healthy
                # wildcard-bound coordinator as dead (review follow-up on
                # ThomasMichon/copilot-extensions#3066).
                bind="::" if cfg.host == "[::]" else cfg.host,
                port=bound_port,
                pid=os.getpid(),
                version=__version__,
                demote_existing=True,
            )
            published = True
        except Exception as exc:
            log.warning("could not publish zdd routing table (%s); discovery degraded", exc)
    finally:
        lease_ctx.__exit__(None, None, None)
    if published:
        try:
            from zdd import lifecycle

            svc = "agent-dispatch"  # marketplace-isolation: allow legacy-compatibility
            rec = lifecycle.record(
                routing_dir(), lifecycle.START, service=svc,
                outcome=lifecycle.OK, version=__version__, port=bound_port,
            )
            # Remember we logged START -- only if it was actually written (record
            # is fail-open and returns None on failure) -- so shutdown emits a
            # matching STOP even if a later cutover demotes us, and never a STOP
            # without a START.
            if rec is not None:
                global _lifecycle_started
                _lifecycle_started = True
        except Exception:
            log.debug("start lifecycle record skipped", exc_info=True)


def _clear_routing() -> None:
    """Retract our active entry from the zdd routing table on shutdown (best-effort).

    Only clears when we are still the recorded active (a successor that already
    flipped the table is left untouched), so a clean exit never blanks a newer
    coordinator's route.
    """
    try:
        from zdd import routing

        # STOP iff this process logged START -- so start/stop pair up regardless
        # of whether a later cutover demoted us (active -> previous). A passive
        # instance that never published logged no START and emits no STOP.
        if _lifecycle_started:
            try:
                from zdd import lifecycle

                svc = "agent-dispatch"  # marketplace-isolation: allow legacy-compatibility
                lifecycle.record(
                    routing_dir(), lifecycle.STOP, service=svc,
                    outcome=lifecycle.OK,
                )
            except Exception:
                log.debug("stop lifecycle record skipped", exc_info=True)
        # Retract our active entry (no-op if a successor already flipped the
        # table -- clear_if_owner only clears when we are still the active).
        routing.clear_if_owner(routing_dir(), os.getpid())
    except Exception:
        log.debug("zdd routing clear-on-shutdown skipped", exc_info=True)


@daemon_entrypoint("agent-dispatch-coordinator", source=__file__, purpose="production")
def serve(
    cfg: Config | None = None, *, passive: bool = False, force: bool = False,
    native_start: NativeCoordinatorStart | None = None,
) -> None:
    """Run ordinary startup, or an explicitly admitted native invocation."""
    if native_start is None:
        _serve(cfg, passive=passive, force=force)
        return
    from zdd.native_passive_unit import NativePreparationError

    from .config import federation_enabled
    from .native_coordinator_start import NativeCoordinatorStart

    if type(native_start) is not NativeCoordinatorStart or cfg is None or passive or force or federation_enabled():
        raise NativePreparationError("native coordinator cannot use ordinary startup or unmanaged federation")
    with native_start.socket_after_activation(cfg) as native:
        if native_start.recovery_root is None:
            _serve(cfg, native=native)
        else:
            from .native_recovery_service import serve_recovery_listener

            with serve_recovery_listener(native_start.recovery_root, native.endpoint, native.binding):
                _serve(cfg, native=native)


def _serve(
    cfg: Config | None, *, passive: bool = False, force: bool = False,
    native: ActivatedCoordinatorSocket | None = None,
) -> None:
    """Bind and serve the coordinator (blocking).

    Stage C: the coordinator binds an **OS-assigned** ephemeral port
    (``127.0.0.1:0``) unless ``AGENT_DISPATCH_PORT`` pins one, reads the *actual*
    bound port back off the listening socket, and advertises **that** in the
    rendezvous file -- so no fixed loopback port is reserved and discovery-capable
    clients follow the real port. ``Config.port`` remains the legacy client
    fallback (fixed 9847) until Stage D retires it.

    When ``passive`` is set (a graceful-cutover passive instance, spawned by the
    installer's in-process cutover), the coordinator serves the full app on a
    fresh port but does **not** publish discovery or running-version records -- the cutover
    orchestrator flips the route to it only after it health-gates, so it never
    seizes the active route from the live coordinator (invariant #5).

    A non-passive, non-``force`` start raises :class:`CoordinatorAlreadyLiveError`
    rather than seize the active route when a coordinator is already live
    (ThomasMichon/copilot-extensions#3066). The check is made *atomic* against a
    second, concurrent non-passive ``serve()`` by holding a ``SingleInstance``
    lock across the re-check and the routing-table publish below -- a caller-side
    pre-check (e.g. the CLI) is a cheap, friendly fast path but cannot alone rule
    out two starters racing the same decision.
    """
    import uvicorn

    from .logging_setup import configure_coordinator_logging

    configure_coordinator_logging()

    # A long-lived daemon must never hold the Copilot plugin payload dir as its
    # CWD (on Windows that locks it against `copilot plugin update`, os error 32).
    # It is lazy-started from a session-start hook and inherits that session's CWD,
    # so relocate to the runtime root before we block. See procutil.relocate_off_payload.
    from . import procutil
    procutil.relocate_off_payload()

    cfg = cfg or _default_config()
    start_lock: SingleInstance | None = None
    if not passive and native is None:
        # Keyed by routing_dir() -- the directory the actual raced-over
        # resource (the zdd routing table) lives in -- not run_dir(), which
        # has an independent AGENT_DISPATCH_* override and so would not
        # serialize two processes sharing one routing table but different
        # run dirs (review follow-up on ThomasMichon/copilot-extensions#3066).
        #
        # Acquired even when ``force`` is set: ``force`` only bypasses the
        # *liveness rejection* below, not serialization against a concurrent
        # transition -- a forced start still must not race a normal
        # ``serve()`` or the `deploy`/cutover path (which holds this same
        # lock through its own route transition), or it could publish over
        # that other transition and recreate the exact undrained duplicate
        # this whole guard exists to prevent.
        lock_path = coordinator_start_lock_path()
        start_lock = SingleInstance(lock_path)
        if not start_lock.acquire():
            from .single_instance import read_holder_pid

            holder_pid = read_holder_pid(lock_path)
            holder_note = f" (held by pid {holder_pid})" if holder_pid else ""
            raise CoordinatorAlreadyLiveError(
                "another process is concurrently starting a coordinator on this "
                f"host{holder_note}; refusing to race it for the active route. "
                "If that process is genuinely wedged (not just slow), it must "
                "be terminated externally before a new start/deploy can "
                "proceed -- this lock cannot recover a live-but-hung holder "
                "itself."
            )
        if not force:
            try:
                live = has_live_local_coordinator(token=cfg.token)
            except BaseException:
                # An exception here (e.g. a malformed AGENT_DISPATCH_ENDPOINT
                # override raised while parsing) must not strand the lock --
                # otherwise a caller that catches this and retries in the same
                # process deadlocks against its own held lock (review follow-up
                # on ThomasMichon/copilot-extensions#3066).
                start_lock.release()
                raise
            if live:
                start_lock.release()
                raise CoordinatorAlreadyLiveError(
                    "a coordinator is already live and answering on this host; "
                    "refusing to seize its active route non-passively"
                )
    try:
        app = None
        sock = None if native is None else native.socket
        fed_runner = None
        route_published = False
        try:
            check_bind_safety(cfg)
        except UnsafeBindError as exc:
            print(f"agent-dispatch: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc
        if requires_token_bind(cfg.host):
            log.warning(
                "binding %s exposes the coordinator on all interfaces; a token is set, "
                "but ensure the port is firewalled off the LAN (allow loopback + the "
                "Docker bridge subnets only)",
                cfg.host,
            )
        from .local_control_ipc import LocalControlServer, local_control_ipc_supported

        global _local_control_server
        _local_control_server = None
        if local_control_ipc_supported():
            try:
                _local_control_server = LocalControlServer(
                    None, run_directory=run_dir(), version=__version__,
                )
            except Exception as exc:
                log.warning("could not start OS-authenticated local control IPC (%s)", exc)
                _local_control_server = None
        if native is None:
            app = build_app(cfg, local_control_ipc=_local_control_server is not None)
        else:
            with native.writer_stores.checkout(native.database_identities):
                if not native.owns_route():
                    raise WriterEpochRefused("native coordinator route changed before application startup")
                app = build_app(
                    cfg, local_control_ipc=_local_control_server is not None,
                    writer_epoch=native.writer_epoch, native=native,
                )
        if _local_control_server is not None:
            _local_control_server.set_app(app)
        # Stage C: pre-bind the listening socket ourselves so we can capture the
        # OS-assigned port and advertise the *actual* endpoint before serving. Passing
        # the already-bound socket to uvicorn avoids a fixed-port reservation entirely.
        if sock is None:
            sock = _bind_listen_socket(cfg.host, _server_bind_port())
        bound_port = sock.getsockname()[1]
        global _wake_route_owned, _pending_discovery
        _wake_route_owned = False
        _pending_discovery = replace(cfg, port=bound_port) if passive else None
        # Publish the zdd routing table and discovery endpoint inside the
        # selection-checked publication lease (skipped while passive) so a
        # deselected generation aborts before advertising or serving.
        if native is None:
            _publish_routing(
                cfg,
                bound_port,
                passive=passive,
                advertise_fn=None if passive else lambda: advertise_endpoint(replace(cfg, port=bound_port)),
            )
            route_published = not passive
            _wake_route_owned = not passive
        # Record the *actually-running* version so the launch-path reconciler can tell
        # a lagging live coordinator from an up-to-date on-disk manifest (dotfiles
        # #533). Best-effort; a dead-pid/missing file is treated as absent by readers.
        from .runtime_version import write_running_version

        if not passive and native is None:
            write_running_version()
        if native is None:
            fed_runner = _maybe_start_federation(drain_gate=app.state.drain_gate)
        app.state.federation_runner = fed_runner
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                log_level="info",
                log_config=None,
                access_log=_uvicorn_access_log_enabled(),
            )
        )
        # /shutdown requests clean exit through the live server.
        app.state.uvicorn_server = server
        if start_lock is not None:
            # Publishing the route above is not the same moment as actually being
            # able to answer requests on it: uvicorn's startup (ASGI lifespan +
            # accepting connections) still has to run, and a concurrent starter
            # racing in during that gap would see this brand-new, not-yet-serving
            # route as "not live" and seize it right back out from under us.
            #
            # ``server.run()`` itself stays on the main thread (unchanged signal
            # handling/exception propagation -- a background *poller* thread
            # watches for readiness instead and releases the lock either once
            # this instance's own ``/health`` actually answers, or as soon as
            # ``server.run()`` itself has returned/raised (``_server_exited``),
            # so a startup failure never leaves the lock held for no reason.
            # Deliberately *not* time-bounded beyond that: releasing on a timer
            # while the route is published but still unready would let another
            # starter observe it as dead and seize it -- exactly the race this
            # gate exists to close. A startup that neither completes nor exits
            # is the same "wedged coordinator" class this repo's watchdog/
            # supervisor tooling already handles externally, not this lock's
            # job (review follow-up on ThomasMichon/copilot-extensions#3066).
            from .config import _health_responsive as _self_health_responsive

            _server_exited = threading.Event()
            self_url = _loopback_probe_url(cfg.host, bound_port)
            _lock = start_lock  # closure-stable reference; start_lock is reset below

            def _release_start_lock_when_ready() -> None:
                while not _server_exited.is_set():
                    try:
                        if _self_health_responsive(self_url, timeout=0.5, token=cfg.token):
                            break
                    except Exception:
                        # _health_responsive() already narrows expected
                        # connection-level failures to False; an unexpected
                        # exception here must not kill this daemon thread --
                        # server.run() would keep blocking with the lock
                        # never released, failing every later serve/deploy
                        # attempt (review follow-up on
                        # ThomasMichon/copilot-extensions#3066).
                        log.warning(
                            "readiness probe raised unexpectedly; retrying",
                            exc_info=True,
                        )
                    time.sleep(0.05)
                _lock.release()

            poller = threading.Thread(
                target=_release_start_lock_when_ready, daemon=True
            )
            poller.start()
            try:
                server.run(sockets=[sock])
            finally:
                _server_exited.set()
                poller.join(timeout=2.0)
                # The bounded join above does not *guarantee* the poller has
                # released it -- a slow DNS/HTTP probe can still be mid-flight
                # past the timeout. Release it here as a fallback regardless
                # (SingleInstance.release() is a safe no-op if the poller
                # already did it) before clearing the reference, or a stuck
                # probe could strand serve-start.lock until process exit and
                # block every later start/cutover (review follow-up on
                # ThomasMichon/copilot-extensions#3066).
                _lock.release()
                start_lock = None
        else:
            server.run(sockets=[sock])
    finally:
        # Always release even on an early raise/SystemExit above -- the
        # readiness-gated release path above already cleared this to None on
        # its own success, so this is a no-op there.
        try:
            if start_lock is not None:
                start_lock.release()
        finally:
            try:
                if fed_runner is not None:
                    _settle_federation(fed_runner, interrupted=sys.exc_info()[1])
            finally:
                _pending_discovery = None
                if _local_control_server is not None:
                    try:
                        _local_control_server.close()
                    finally:
                        _local_control_server = None
                if native is None and (route_published or _wake_route_owned or passive):
                    _clear_routing()
                    clear_endpoint(run_dir(), owner_pid=os.getpid())
                if app is not None and hasattr(app.state, "queue"):
                    app.state.queue.close()
                if sock is not None:
                    sock.close()


def _settle_federation(runner: Any, *, interrupted: BaseException | None = None) -> None:
    """Keep the hosting admission until bounded local retirement confirms success."""
    retry = False
    while True:
        try:
            if retry:
                time.sleep(0.05)
            if runner.stop(resign=not retry) is True:
                break
            if not retry:
                log.warning("federation cleanup pending; hosting admission retained")
        except BaseException as exc:
            if interrupted is None:
                interrupted = exc
                log.warning("federation cleanup interrupted; hosting admission retained")
        retry = True
    if interrupted is not None:
        raise interrupted


def _maybe_start_federation(*, drain_gate: Any = None) -> Any:
    """Start the federation runner alongside the coordinator when a federation
    role is configured (``AGENT_DISPATCH_FEDERATION_ROLE``); return it (so
    :func:`serve` can stop it) or ``None``.

    **Fail-soft:** a misconfiguration (role set but no hosted coordinator / no resolvable
    instance) logs a warning and leaves the coordinator serving *without*
    federation -- federation is an overlay, never a reason to fail the queue. The
    runner's own loop tolerates the coordinator not yet being bound on the first
    tick (it retries), so starting it just before uvicorn is safe."""
    from . import config as _cfg

    if not _cfg.federation_enabled():
        return None
    runner = None
    try:
        from .federation_runner import runner_from_config

        runner = runner_from_config(is_active=_owns_active_route, drain_gate=drain_gate)
        if runner is None:
            return None
        runner.start(interval=_cfg.federation_interval())
        log.info(
            "federation runner started: role=%s instance=%s",
            _cfg.federation_role(),
            _cfg.federation_instance(),
        )
        return runner
    except BaseException as exc:
        if runner is not None:
            _settle_federation(
                runner, interrupted=exc if not isinstance(exc, Exception) else None,
            )
        if not isinstance(exc, Exception):
            raise
        log.warning("federation runner not started (serving without it): %s", exc)
        return None


def _loopback_probe_url(host: str, port: int) -> str:
    """Build an ``http://`` URL for a locally-bound ``host:port``.

    ``host`` is a bind address (e.g. from ``Config.host``), not always a valid
    probe destination: a wildcard/unspecified bind (``0.0.0.0``/``::``,
    explicitly permitted by ``check_bind_safety()`` when a token is
    configured) isn't a reliable local dial target, so it's normalized to the
    corresponding loopback address first. An IPv6 literal such as ``::1``
    also needs bracketing (``http://[::1]:port``), or ``urlopen`` misparses
    it as ``host=':'``/``port`` garbage -- either case would otherwise make
    the readiness probe fail forever and reintroduce the route-seizure race
    this probe exists to close (review follow-up on
    ThomasMichon/copilot-extensions#3066).
    """
    if host in ("0.0.0.0", ""):
        host = "127.0.0.1"
    elif host in ("::", "[::]"):
        host = "::1"
    if ":" in host and not host.startswith("["):
        return f"http://[{host}]:{port}"
    return f"http://{host}:{port}"


def _server_bind_port() -> int:
    """The port the coordinator should bind.

    A pinned ``AGENT_DISPATCH_PORT`` binds that exact port; otherwise ``0`` lets
    the OS assign an ephemeral one (Stage C dynamic bind). This is deliberately
    independent of ``Config.port`` (the *client* fallback, still fixed 9847 until
    Stage D) so the server drops the fixed reservation without breaking clients.
    """
    pinned = os.environ.get("AGENT_DISPATCH_PORT")
    if pinned is not None and pinned.strip():
        try:
            return int(pinned)
        except ValueError:
            log.warning(
                "ignoring non-integer AGENT_DISPATCH_PORT=%r; using an OS-assigned port",
                pinned,
            )
    return 0


def _bind_listen_socket(host: str, port: int) -> socket.socket:
    """Bind and return a listening TCP socket for ``host:port``.

    With ``port == 0`` the OS assigns an ephemeral port, read back via
    ``getsockname``. Uses ``getaddrinfo`` so an IPv4 or IPv6 bind host both work.
    """
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    family, socktype, proto, _canon, sockaddr = infos[0]
    sock = socket.socket(family, socktype, proto)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(sockaddr)
    except OSError:
        sock.close()
        raise
    return sock
