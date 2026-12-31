"""FastAPI application -- lifespan, middleware, route registration."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import TYPE_CHECKING, ParamSpec, TypeVar

from fastapi import FastAPI

from . import telemetry
from .app_agent_roster import start_agent_roster_cache, stop_agent_roster_cache
from .app_lifecycle import lifespan, start_credential_relay as _start_credential_relay
from .app_supersession import release_own_host_claims, retire_previous_daemon, source_self_retire_ready
from .app_worktree_cache import start_worktree_cache, stop_worktree_cache
from .config import load_config, load_or_create_auth_token
from .db import Database
from .heartbeat_loop import HeartbeatHooks, run_heartbeat_loop
from .loop_governance import LoopGovernance
from .owned_passes import cancel_all as cancel_owned_passes
from .served_live_sessions import LiveSessionSource, served_view
from .session_manager import session_manager_from_config
from .transport import shutdown_ssh

if TYPE_CHECKING:
    from credential_relay import CredentialRelayServer
    from zdd.routing import Endpoint

    from .agent_registry_resolver import AgentResolver
    from .client import BridgeClient
    from .models import ServiceConfig
    from .runtime_restore import RestoredRuntime
    from .session_manager import SessionManager

log = logging.getLogger("agent-bridge")
_P = ParamSpec("_P")
_T = TypeVar("_T")
_Value = TypeVar("_Value")
_GOVERNANCE_BACKOFF_SECONDS = 10.0

# Session statuses that mean "a host is actively using this daemon". When none
# of these are present, the idle-shutdown monitor (if armed) counts down.
_ACTIVE_STATUSES = {"created", "starting", "running", "idle"}


def daemon_resolver(cfg: ServiceConfig) -> AgentResolver:
    from .agent_registry import daemon_resolver as resolve

    return resolve(cfg)


def _count_active_sessions(mgr: SessionManager, db: LiveSessionSource | None = None) -> int:
    """Count work this daemon still owns or represents.

    Supersession self-retire uses this as its idleness gate. Count both
    manager-owned ACP sessions and still-live Session Hosts, plus fresh live-CLI
    registrations when a database is available. Stale live registrations are
    deliberately ignored; the live-session reaper reconciles those separately.
    """
    n = 0
    from .launch_activity import in_flight

    # Creates/resumes still preparing (worktree resolve, slow Copilot start)
    # are not registered sessions yet but must keep the daemon alive.
    n += in_flight(mgr)
    for s in mgr.list_sessions():
        st = getattr(s, "status", None)
        st = getattr(st, "value", st)
        if str(st).lower() in _ACTIVE_STATUSES:
            n += 1
    live_hosts = getattr(mgr, "_live_host_records", None)
    if callable(live_hosts):
        try:
            n += len(live_hosts())
        except Exception:
            log.debug("Self-retire host-record count failed", exc_info=True)
    if db is not None:
        list_fresh = getattr(db, "list_fresh_live_sessions", None)
        if callable(list_fresh):
            try:
                n += len(list_fresh(now=time.time()))
            except Exception:
                log.debug(
                    "Self-retire live-session registration count failed",
                    exc_info=True,
                )
    return n


async def _run_in_daemon_thread(
    fn: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs,
) -> _T:
    """Await blocking readiness work without letting it pin process shutdown."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[_T] = loop.create_future()

    def deliver(setter: Callable[[_Value], None], value: _Value) -> None:
        if not future.done():
            setter(value)

    def run() -> None:
        try:
            result = fn(*args, **kwargs)
        except BaseException as exc:
            try:
                loop.call_soon_threadsafe(deliver, future.set_exception, exc)
            except RuntimeError:
                pass
        else:
            try:
                loop.call_soon_threadsafe(deliver, future.set_result, result)
            except RuntimeError:
                pass

    threading.Thread(target=run, daemon=True, name="bridge-readiness").start()
    return await future


async def _governance_backoff(
    governance: LoopGovernance | None,
    checkpoint: str,
    *,
    loop_name: str,
) -> bool:
    if governance is None:
        return False
    result = governance.recheck(checkpoint)
    if result is None or result.get("status") == "ready":
        return False
    log.warning(
        "%s backing off at %s: %s (%s)",
        loop_name,
        result.get("checkpoint"),
        result.get("reason"),
        result.get("status"),
    )
    await asyncio.sleep(_GOVERNANCE_BACKOFF_SECONDS)
    return True


# Generation self-retire tuning. Default-ON (opt-out): validated on real cutovers
# (it arms for cutover-promoted daemons and self-retires a demoted generation
# without disturbing in-flight work), so it is now the default. Set
# ``AGENT_BRIDGE_SELF_RETIRE=0`` (or false/no/off) to disable it. Cadence and the
# K-confirmation count are env-tunable.
_SELF_RETIRE_DEFAULT_POLL_S = 30.0
_SELF_RETIRE_DEFAULT_CONFIRMATIONS = 3
_SUPERSESSION_DRAIN_TIMEOUT_S = 30.0
_SUPERSESSION_DRAIN_POLL_S = 0.25
_HEARTBEAT_INTERVAL_S = 15.0
# Owned cold-recovery cadence while no session has heartbeat work.
_HEARTBEAT_IDLE_INTERVAL_S = 60.0


def _self_retire_settings() -> tuple[bool, float, int]:
    """``(enabled, poll_seconds, confirmations)`` for generation self-retire.

    ``enabled`` is True (default-ON / opt-out) unless ``AGENT_BRIDGE_SELF_RETIRE``
    is explicitly falsy (``0``/``false``/``no``/``off``) -- when disabled, the loop
    is never created, so no self-retire code runs at all. The poll cadence
    (``AGENT_BRIDGE_SELF_RETIRE_POLL_S``) and confirmation count
    (``AGENT_BRIDGE_SELF_RETIRE_CONFIRMATIONS``) are overridable.
    """
    import os

    enabled = os.environ.get("AGENT_BRIDGE_SELF_RETIRE", "").strip().lower() not in (
        "0", "false", "no", "off",
    )
    try:
        poll = float(
            os.environ.get("AGENT_BRIDGE_SELF_RETIRE_POLL_S", "")
            or _SELF_RETIRE_DEFAULT_POLL_S
        )
        poll = max(1.0, poll)
    except ValueError:
        poll = _SELF_RETIRE_DEFAULT_POLL_S
    try:
        k = int(
            os.environ.get("AGENT_BRIDGE_SELF_RETIRE_CONFIRMATIONS", "")
            or _SELF_RETIRE_DEFAULT_CONFIRMATIONS
        )
        k = max(1, k)
    except ValueError:
        k = _SELF_RETIRE_DEFAULT_CONFIRMATIONS
    return enabled, poll, k


def _same_daemon(left: Endpoint | None, right: Endpoint | None) -> bool:
    """Whether two routing endpoints identify the same daemon process."""
    if left is None or right is None:
        return False
    if left.pid is not None and right.pid is not None:
        return left.pid == right.pid and left.port == right.port
    return left.bind == right.bind and left.port == right.port


def _owns_generation(endpoint: Endpoint | None, owner: Endpoint) -> bool:
    """Whether *endpoint* is the exact active generation published by *owner*."""
    return (
        endpoint is not None and _same_daemon(endpoint, owner)
        and endpoint.generation == owner.generation
    )


async def _retire_previous_daemon(
    app: FastAPI,
    previous: Endpoint,
    successor: Endpoint,
    *,
    make_client: Callable[[Endpoint], BridgeClient] | None = None,
    drain_timeout: float = _SUPERSESSION_DRAIN_TIMEOUT_S,
    retirement_timeout: float = 30.0,
    initial_recovery_task: asyncio.Task[None] | None = None,
) -> None:
    """Retire a predecessor with native exit evidence before owned cold recovery."""
    await retire_previous_daemon(
        app, previous, successor, make_client=make_client, drain_timeout=drain_timeout,
        retirement_timeout=retirement_timeout, initial_recovery_task=initial_recovery_task,
        recover_owned_cold=_recover_owned_cold, run_in_daemon_thread=_run_in_daemon_thread,
        drain_poll=_SUPERSESSION_DRAIN_POLL_S, owns_generation=_owns_generation,
        same_daemon=_same_daemon,
        self_retire_only=getattr(app.state, "independent_runtime_start", False),
    )


async def _recover_owned_cold(
    app: FastAPI, successor: Endpoint | None = None, *, initial_recovery_task: asyncio.Task[None] | None = None,
    predecessor_exited: bool = False, automatic: bool = False,
) -> int:
    """Use the existing active owner and heartbeat, never an unverified predecessor exit."""
    from .config import config_dir
    from . import cold_outages
    from zdd import routing
    import os
    import sqlite3

    if getattr(app.state, "shutting_down", False):
        return 0
    if initial_recovery_task is None:
        initial_recovery_task = getattr(app.state, "cold_initial_recovery_task", None)
    if initial_recovery_task is not None:
        await asyncio.shield(initial_recovery_task)
    server = getattr(app.state, "uvicorn_server", None)
    if getattr(app.state, "shutting_down", False) or getattr(server, "should_exit", False):
        return 0
    deferred = getattr(app.state, "deferred_cold_start", None)
    if deferred is not None and not (await deferred.ensure_loaded() and deferred.settled):
        return 0
    table = await asyncio.to_thread(routing.read_table, config_dir())
    raw = table.get("active") if isinstance(table, dict) else None
    active = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
    if active is None:
        return 0
    owned = _owns_generation(active, successor) if successor is not None else (
        active.pid == os.getpid() and active.port == getattr(app.state, "bound_port", 0)
    )
    if not owned:
        return 0
    if predecessor_exited:
        app.state.cold_recovery_ready = True
    if not getattr(app.state, "cold_recovery_ready", False):
        expected = getattr(app.state, "cold_predecessor", None)
        if expected is not None:
            from zdd import process_exit

            if process_exit.observe_original_exit(expected.pid, expected.process_start_time):
                app.state.cold_recovery_ready = True
    if not getattr(app.state, "ready", False):
        return 0
    manager = getattr(app.state, "session_manager", None)
    if manager is None or manager.is_draining:
        return 0
    full_pass = bool(getattr(app.state, "cold_recovery_ready", False))
    try:
        recovered = await cold_outages.recover(
            manager, automatic=automatic, confirmed_only=not full_pass,
        )
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        log.exception("Owned cold recovery deferred; retained dispositions remain fenced")
        return 0
    if full_pass:  # lets an idle heartbeat defer the next pass (heartbeat_loop)
        app.state.cold_recovery_full_pass_at = time.monotonic()
    return recovered


@contextlib.asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Application lifespan -- initialize DB, topology, and session manager."""
    from . import __version__ as _ver, lifecycle_hooks
    from .app_lifecycle import close_database
    from .install_paths import install_dir
    from .source_start import _check_ordinary_selection, _publish_selected_route

    cfg = app.state.config
    lifecycle_start_task = None
    independent_source = getattr(app.state, "independent_runtime_start", False)
    source_published = asyncio.Event() if independent_source else None
    publish_on_ready = getattr(app.state, "publish_on_ready", False) and not independent_source
    if publish_on_ready:
        _check_ordinary_selection(install_dir(), _ver)
    # Only the primary publishes its running version; the elevated sub-daemon
    # shares the runtime dir and would otherwise clobber the primary marker.
    if getattr(cfg, "enable_credential_relay", True) and not independent_source:
        from .runtime_version import write_running_version

        write_running_version()

    db_path = Path(cfg.db_path).expanduser()
    db = Database(db_path)
    db.start_writer()
    app.state.db = db

    # A passive cutover start loads sessions only once it owns them.
    defer_sessions = bool(getattr(app.state, "passive", False)) and not independent_source
    if independent_source:
        from .session_host.host_index import HostIndex

        HostIndex.provision_root(db_path.parent / "hosts")
        mgr = session_manager_from_config(db, cfg, read_only_rehydrate=True)
    else:
        mgr = session_manager_from_config(db, cfg, defer_rehydrate=defer_sessions)
    app.state.deferred_cold_start = None
    if defer_sessions:
        from .config import config_dir as _root
        from .deferred_cold_start import DeferredColdStart

        app.state.deferred_cold_start = DeferredColdStart(
            mgr, _root(), getattr(app.state, "bound_port", cfg.port),
            shutting_down=lambda: bool(getattr(app.state, "shutting_down", False)))
    app.state.session_manager = mgr
    # Record/stage this process's real generation_id -- see
    # runtime_version.py's own module docstring for the full rationale (why
    # this file not /health, and why a passive successor stages rather than
    # writes the canonical marker directly). Role signal is_subdaemon(), NOT
    # enable_credential_relay -- the latter is user-configurable persisted
    # config, so a relay-disabled NORMAL primary must still record directly.
    from .elevated import is_subdaemon
    from .runtime_version import record_manager_generation_id, stage_manager_generation_id
    if is_subdaemon():
        pass  # shares the primary's runtime dir, never promoted -- skip.
    elif getattr(app.state, "passive", False) or independent_source:
        stage_manager_generation_id(mgr)
    else:
        record_manager_generation_id(mgr)
    governance = LoopGovernance()
    app.state.loop_governance = governance
    from .agent_registry_resolver import AgentResolver

    app.state.resolver = AgentResolver({}, {})
    mgr.set_resolver(app.state.resolver)
    app.state.ready = False
    app.state.shutting_down = False
    app.state.readiness_error = None
    app.state.readiness_exception = None
    app.state.topology_ready = False
    app.state.credential_relay_ready = False

    # The launch path reserved the serving socket before entering lifespan.
    # Publish that concrete endpoint before topology, relay, or remote recovery
    # work so clients immediately follow this generation and the prior active
    # daemon becomes legacy. A passive ZDD cutover instance stays silent: its
    # orchestrator owns the health-gated routing flip.
    published_endpoint = None
    previous_endpoint = None
    if publish_on_ready:
        import os as _os

        from .config import config_dir
        from .routing_state import ForwardedRouteRefused, skip_forwarded_daemon_start
        from zdd import routing

        _bound_port = getattr(app.state, "bound_port", cfg.port)
        await asyncio.to_thread(lifecycle_hooks.startup_sweep, config_dir())
        try:
            published_endpoint, previous_endpoint = await asyncio.to_thread(
                _publish_selected_route, install_dir(), config_dir(), bind=cfg.bind,
                port=_bound_port, pid=_os.getpid(), version=_ver, require_selector=False,
            )
        except ForwardedRouteRefused as exc:
            await close_database(db)
            skip_forwarded_daemon_start(app, exc)
            yield
            return
        except Exception as exc:
            await close_database(db)
            log.exception("Failed to publish the bound daemon endpoint")
            raise RuntimeError(
                "Cannot start agent-bridge without publishing its active endpoint"
            ) from exc

    app.state.cold_recovery_ready = previous_endpoint is None and not independent_source
    app.state.cold_predecessor = None
    # Reattach to any Session Hosts that survived a prior frontend restart
    # (goal 3), instead of leaving those sessions STOPPED. Best-effort and, per
    # its own contract, it MUST NOT block daemon startup -- yet awaiting it here
    # did: a *slow* far-side authority recovery (an unreachable remote venue can
    # stall reattach for the whole remote-recovery budget, ~30s) delayed serving
    # and could push startup past the self-watchdog grace (#166), triggering a
    # reap/restart flap and a stale active.json (dotfiles #1932 / the upstream
    # flapping report). Run it as a background task so the daemon serves
    # immediately; surviving sessions reattach concurrently, moments after
    # startup. The task is cancelled on shutdown.
    async def _reattach_session_hosts_bg() -> None:
        if getattr(app.state, "passive", False):
            return  # passive: ATTACHing would disconnect the old generation
        try:
            if source_published is not None:
                await source_published.wait()
            n = await mgr.reattach_session_hosts(
                recover_cold=app.state.cold_recovery_ready,
            )
            if n:
                logging.getLogger("agent-bridge").info(
                    "Reattached %d session(s) to surviving Session Hosts", n)
        except asyncio.CancelledError:
            # Normal on shutdown (the task is cancelled) -- never a failure.
            raise
        except Exception:
            logging.getLogger("agent-bridge").warning(
                "Session-Host reattach on startup failed", exc_info=True)

    if not getattr(app.state, "passive", False) and not independent_source:
        # Before admission opens: a retiring far-side launch's venue stays
        # reserved across this restart until its stop is confirmed.
        try:
            mgr._reserve_retiring_targets()
        except Exception:
            logging.getLogger("agent-bridge").warning("Retiring Session Host target reservation failed", exc_info=True)
    if not getattr(app.state, "passive", False):
        (_mark_pending := getattr(mgr, "mark_startup_reattach_pending", None)) and _mark_pending()
    reattach_task = asyncio.create_task(_reattach_session_hosts_bg())
    app.state.cold_initial_recovery_task = reattach_task

    relay_server: CredentialRelayServer | None = None
    relay_start_lock = asyncio.Lock()

    async def _ensure_relay() -> None:
        nonlocal relay_server
        async with relay_start_lock:
            relay_server = await _start_credential_relay(app)
            app.state.credential_relay_ready = bool(
                relay_server is not None
                and getattr(relay_server, "running", False)
            )

    async def _initialize_readiness() -> None:
        retry_delay = 0.25
        while True:
            try:
                # Topology/provider discovery can shell out and touch
                # remote-facing state. Swap the fully-built resolver in once.
                resolver = (
                    await _run_in_daemon_thread(daemon_resolver, cfg)
                    if getattr(app.state, "background_readiness", False)
                    else daemon_resolver(cfg)
                )
                app.state.resolver = resolver
                mgr.set_resolver(resolver)
                app.state.topology_ready = True
                await start_agent_roster_cache(app, resolver, cfg)
                start_worktree_cache(app, resolver, cfg, governance)

                if independent_source or not getattr(cfg, "enable_credential_relay", True):
                    await _start_credential_relay(app, start_listener=False)
                    log.info(
                        "TCP credential relay deferred or disabled for this daemon; "
                        "HTTP credential sources remain available"
                    )
                else:
                    await _ensure_relay()

                session_count = len(mgr.list_sessions())
                app.state.readiness_error = None
                app.state.readiness_exception = None
                log.info(
                    "agent-bridge ready (port=%s, db=%s, sessions=%d)",
                    cfg.port, db_path, session_count,
                )
                app.state.ready = True
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                app.state.ready = False
                err_msg = getattr(exc, "readiness_error", None)
                app.state.readiness_error = err_msg if isinstance(err_msg, str) and err_msg else "initialization failed"
                app.state.readiness_exception = exc
                log.error("Background readiness initialization failed (%s)", app.state.readiness_error, exc_info=True)
                if not getattr(app.state, "background_readiness", False):
                    return
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 5.0)

    readiness_task = asyncio.create_task(_initialize_readiness())
    if not getattr(app.state, "background_readiness", False):
        await readiness_task
        if app.state.readiness_error:
            readiness_exception = app.state.readiness_exception
            reattach_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reattach_task
            if published_endpoint is not None and published_endpoint.pid is not None:
                await asyncio.to_thread(
                    routing.restore_previous_if_owner, config_dir(),
                    pid=published_endpoint.pid, generation=published_endpoint.generation,
                )
            await asyncio.to_thread(db.close)
            raise RuntimeError(str(readiness_exception)) from readiness_exception

    previous_retire_task = None
    if published_endpoint is not None and previous_endpoint is not None:
        previous_retire_task = asyncio.create_task(
            _retire_previous_daemon(
                app,
                previous_endpoint,
                published_endpoint,
                make_client=getattr(
                    app.state, "supersession_client_factory", None
                ),
                drain_timeout=getattr(
                    app.state,
                    "supersession_drain_timeout",
                    _SUPERSESSION_DRAIN_TIMEOUT_S,
                ),
                initial_recovery_task=reattach_task,
            )
        )

    # Expose a relay-adoption hook so a passive cutover instance can bind the
    # shared relay port *after* the retiring daemon releases it (the relay is a
    # singleton on 9857). The /api/v1/relay/adopt endpoint calls this.
    async def _adopt_relay() -> bool:
        await _ensure_relay()
        return relay_server is not None and relay_server.running

    app.state.adopt_relay = _adopt_relay

    def _session_maintenance_ready() -> bool:
        return (
            (previous_retire_task is None or previous_retire_task.done())
            and (
                not independent_source
                or (lifecycle_start_task is not None and lifecycle_start_task.done())
            )
            and bool(app.state.cold_recovery_ready)
            and _sessions_settled()
        )

    def _sessions_settled() -> bool:
        deferred = app.state.deferred_cold_start
        return deferred is None or deferred.settled

    # Periodic GC sweep -- prune aged terminal/disconnected sessions and
    # compact the DB while the daemon runs (startup GC already ran in the
    # SessionManager constructor). 0 disables.
    gc_task = None
    sweep_hours = cfg.retention.sweep_interval_hours
    if cfg.retention.enabled and sweep_hours and sweep_hours > 0:
        async def _gc_loop() -> None:
            interval = sweep_hours * 3600.0
            while True:
                await asyncio.sleep(interval)
                if await _governance_backoff(
                    governance,
                    "iteration-boundary:gc",
                    loop_name="periodic GC",
                ):
                    continue
                try:
                    if await _governance_backoff(
                        governance,
                        "pre-mutation:gc",
                        loop_name="periodic GC",
                    ):
                        continue
                    if not _session_maintenance_ready():
                        continue
                    await asyncio.to_thread(mgr.gc, reason="sweep")
                except Exception:
                    log.warning("Periodic GC sweep failed", exc_info=True)

        gc_task = asyncio.create_task(_gc_loop())
        log.info("Periodic GC sweep every %.1fh", sweep_hours)

    # Liveness heartbeat (#145) -- periodically confirm each RUNNING session's
    # transport is alive (stamps last_heartbeat_at). A frozen heartbeat then
    # means the channel died (tunnel drop / host sleep); a fresh heartbeat with a
    # stale last_output_at means the agent stalled while the channel is up. This
    # is what lets `sessions`/`status` report a real liveness signal instead of
    # the misleading turn-boundary `updated_at`. Always on; an idle tick stays in
    # memory (see heartbeat_loop).
    heartbeat_task = asyncio.create_task(run_heartbeat_loop(mgr, app.state, HeartbeatHooks(
        interval=lambda: _HEARTBEAT_INTERVAL_S if _sessions_settled() else 1.0,
        idle_interval=lambda: _HEARTBEAT_IDLE_INTERVAL_S,
        backoff=lambda checkpoint: _governance_backoff(
            governance, checkpoint, loop_name="heartbeat loop",
        ),
        recover_cold=lambda: _recover_owned_cold(app, published_endpoint, automatic=True),
        maintenance_ready=_session_maintenance_ready,
    )))

    # Idle auto-shutdown -- the elevated sub-daemon (and any caller that passes
    # idle_shutdown_seconds) exits once no host needs it, so it does not linger.
    # The primary daemon leaves this at 0 and stays up indefinitely.
    idle_task = None
    idle_secs = getattr(cfg, "idle_shutdown_seconds", 0) or 0
    if idle_secs > 0:
        async def _idle_loop() -> None:
            poll = max(5.0, min(30.0, idle_secs / 4))
            last_active = time.monotonic()
            while True:
                await asyncio.sleep(poll)
                if await _governance_backoff(
                    governance,
                    "iteration-boundary:idle-shutdown",
                    loop_name="idle shutdown",
                ):
                    continue
                try:
                    active = await asyncio.to_thread(_count_active_sessions, mgr)
                except Exception:
                    log.warning("Idle-shutdown check failed", exc_info=True)
                    continue
                if active > 0:
                    last_active = time.monotonic()
                    continue
                idle_for = time.monotonic() - last_active
                if idle_for >= idle_secs:
                    if await _governance_backoff(
                        governance,
                        "pre-mutation:idle-shutdown",
                        loop_name="idle shutdown",
                    ):
                        continue
                    log.info(
                        "Idle %.0fs with no active sessions -- shutting down",
                        idle_for,
                    )
                    server = getattr(app.state, "uvicorn_server", None)
                    if server is not None:
                        server.should_exit = True
                    return

        idle_task = asyncio.create_task(_idle_loop())
        log.info(
            "Idle-shutdown armed: exit after %ds with no active sessions",
            idle_secs,
        )

    # Version-mux sprawl sweep (Phase 4, #1765) -- periodically reap stranded
    # incompatible Session Hosts once their child stops (or they outlive the
    # configured age bound), so an old host-layer generation cannot pin an old
    # on-disk install for a whole frontend lifetime. Harmless (empty) unless a
    # breaking host-protocol change left older hosts running.
    async def _host_sweep_loop() -> None:
        # A few times per bound (min 60s) when a bound is set; otherwise an
        # hourly cadence just to reap children that reached their own stop.
        bound = cfg.session_host_stale_reap_seconds
        interval = max(60.0, bound / 4) if bound and bound > 0 else 3600.0
        while True:
            await asyncio.sleep(interval)
            try:
                if await _governance_backoff(
                    governance,
                    "iteration-boundary:host-sweep",
                    loop_name="host sweep",
                ):
                    continue
                if await _governance_backoff(
                    governance,
                    "pre-mutation:host-sweep",
                    loop_name="host sweep",
                ):
                    continue
                if not _sessions_settled():
                    continue
                # On the loop: the sweep's busy samples must not race its reaps.
                n = await mgr.sweep_stranded_hosts()
                if n:
                    log.info("Version-mux sweep reaped %d stranded host(s)", n)
            except Exception:
                log.warning("Version-mux stranded-host sweep failed", exc_info=True)

    host_sweep_task = asyncio.create_task(_host_sweep_loop())

    # Idle-session reaper (#1826, ownership inversion) -- the bridge owns
    # session process lifetime by connection + state, so a front need only
    # connect/disconnect. Periodically stop idle, unwatched sessions past the
    # TTL, freeing their Copilot children (resumable via replay). Only runs with
    # a positive TTL configured.
    idle_reap_task = None
    if cfg.idle_reap_ttl_seconds > 0:
        async def _idle_reap_loop() -> None:
            interval = max(30.0, float(cfg.idle_reap_sweep_seconds or 300))
            while True:
                await asyncio.sleep(interval)
                try:
                    if await _governance_backoff(
                        governance,
                        "iteration-boundary:idle-reap",
                        loop_name="idle reaper",
                    ):
                        continue
                    if await _governance_backoff(
                        governance,
                        "pre-mutation:idle-reap",
                        loop_name="idle reaper",
                    ):
                        continue
                    if not _session_maintenance_ready():
                        continue
                    n = await mgr.sweep_idle_sessions()
                    if n:
                        log.info(
                            "Idle-reaper stopped %d idle unwatched session(s)", n
                        )
                except Exception:
                    log.warning("Idle-session sweep failed", exc_info=True)

        idle_reap_task = asyncio.create_task(_idle_reap_loop())
        log.info(
            "Idle-session reaper armed: TTL=%ds, sweep every %ds",
            cfg.idle_reap_ttl_seconds,
            max(30, cfg.idle_reap_sweep_seconds or 300),
        )

    # Live-session lease reaper (#2880/#2906) -- expire live-CLI registrations
    # whose heartbeat lease has lapsed. A lapsed lease is reconciled against the
    # CLI's real process liveness: a gone process is expired (a dead CLI cannot
    # leave a worktree un-ownable or accept a racing steer) and its inbox
    # messages dropped; a still-alive process (extension stopped heartbeating --
    # a wedged session) is marked ``wedged`` so it stays legible/reclaimable
    # instead of vanishing (#3145). Long-dead rows are then purged so the
    # registry does not accumulate a graveyard (#3144). Cheap; always on. Sweeps
    # at half the lease window so a lapsed row is reconciled within ~one window.
    from .db import LIVE_SESSION_STALE_SECONDS

    async def _live_reap_loop() -> None:
        interval = max(30.0, LIVE_SESSION_STALE_SECONDS / 2)
        while True:
            await asyncio.sleep(interval)
            try:
                if await _governance_backoff(
                    governance,
                    "iteration-boundary:live-reap",
                    loop_name="live-session reaper",
                ):
                    continue
                if await _governance_backoff(
                    governance,
                    "pre-mutation:live-reap",
                    loop_name="live-session reaper",
                ):
                    continue
                if not _session_maintenance_ready():
                    continue
                n = await asyncio.to_thread(
                    db.reap_stale_live_sessions, now=time.time()
                )
                if n:
                    log.info("Live-session reaper demoted %d lapsed registration(s)", n)
                from .live_memory_bounds import prune_orphaned_live_state
                await prune_orphaned_live_state(db, app.state)
            except Exception:
                log.warning("Live-session lease reap failed", exc_info=True)

    live_reap_task = asyncio.create_task(_live_reap_loop())

    from .log_rotation import capture_rotation_safe, run_periodic_log_rotation_loop

    log_rotation_task = asyncio.create_task(
        run_periodic_log_rotation_loop(
            can_rotate_capture=lambda: capture_rotation_safe(
                bound_port=getattr(app.state, "bound_port", None),
            ),
        ),
    )

    # The route was published before slow startup work. Record the durable START
    # event only after uvicorn confirms that it is accepting connections.
    if source_published is not None:
        from .source_start import complete_source_start

        lifecycle_start_task = asyncio.create_task(
            complete_source_start(app, source_published, reattach_task),
        )
    elif getattr(app.state, "publish_on_ready", False):
        async def _record_start_when_listening() -> None:
            server = getattr(app.state, "uvicorn_server", None)
            # Lifespan completes before uvicorn marks the server started, so
            # this confirmation must remain a background task.
            for _ in range(600):  # ~60s ceiling
                if server is not None and getattr(server, "started", False):
                    break
                await asyncio.sleep(0.1)
            started = server is not None and getattr(server, "started", False)
            if not started:
                log.warning(
                    "Daemon endpoint was published but uvicorn did not report "
                    "started within 60s"
                )
                return
            app.state.lifecycle_started = await asyncio.to_thread(
                lifecycle_hooks.record_start, config_dir(), _ver, _bound_port
            )

        lifecycle_start_task = asyncio.create_task(_record_start_when_listening())

    # Self-retire on supersession (owner-liveness tether). A daemon that has been
    # *demoted* -- a newer generation flipped the routing table and now serves
    # clients -- drains and exits on its own instead of lingering as a stranded
    # ``serve --passive`` process (the observed leak: a demoted generation
    # persisting for hours after its successor took over). The "owner" being
    # tracked here is the single active routing generation, with the periodic
    # reapers as a backstop.
    #
    # DEFAULT-ON (opt-out): armed unless ``AGENT_BRIDGE_SELF_RETIRE`` is explicitly
    # falsy; when disabled, none of the loop below is created or runs. The loop **self-gates on
    # active-ness**: its startup phase waits until the routing table's ``active``
    # entry is *our own pid* before it captures our generation and begins watching.
    # This is what makes it correct for a **cutover-promoted** daemon -- one spawned
    # ``--passive`` (so ``publish_on_ready`` is False) and promoted by the
    # orchestrator flipping the routing table to it: such a daemon is exactly the
    # ``serve --passive`` process this targets, so we must NOT gate on
    # ``publish_on_ready`` (that would leave the primary target inert). A passive
    # instance that is never promoted simply never sees its own pid as active and
    # arms nothing. Fail-safe on two independent axes -- it exits only once BOTH
    # (a) supersession by a *live, strictly-newer* generation and (b) local idleness
    # are K-confirmed. So the genuinely-active daemon (which reads its own pid as
    # active) can never self-retire, and an in-flight turn on a demoted daemon is
    # never cut mid-flight: it drains as clients follow the flipped route.
    self_retire_task = None
    _sr_enabled, _sr_poll, _sr_confirmations = _self_retire_settings()
    if _sr_enabled:
        async def _self_retire_loop() -> None:
            import os as _os

            from zdd import routing
            from zdd.routing import Endpoint

            from .config import config_dir
            from .self_retire import (
                cutover_transition_owns_retirement,
                initial_self_retire_status,
                retire_check,
            )

            my_pid = _os.getpid()
            # Phase 5 observability (private-downstream-repo): status /health renders as "slot".
            status = app.state.self_retire_status = initial_self_retire_status()
            # Observe our own publish landing first, capturing our generation.
            # A passive instance never promoted simply never arms the watch.
            my_gen: int | None = None
            for _ in range(600):  # ~5 min ceiling to see our own publish
                await asyncio.sleep(0.5)
                if await _governance_backoff(
                    governance,
                    "iteration-boundary:self-retire-arm",
                    loop_name="self-retire",
                ):
                    continue
                data = await asyncio.to_thread(routing.read_table, config_dir())
                raw = data.get("active") if isinstance(data, dict) else None
                ep = Endpoint.from_dict(raw) if isinstance(raw, dict) else None
                if ep is not None and ep.pid == my_pid:
                    my_gen = ep.generation
                    break
            if my_gen is None:
                return
            status.update(armed=True, generation=my_gen)
            while True:
                await asyncio.sleep(_sr_poll)
                if await _governance_backoff(
                    governance,
                    "iteration-boundary:self-retire",
                    loop_name="self-retire",
                ):
                    status["confirms"] = 0
                    continue
                try:
                    cutover_defer = await asyncio.to_thread(
                        cutover_transition_owns_retirement, config_dir(),
                    )
                    if cutover_defer is not None:
                        superseded, ready, why = False, False, cutover_defer
                    else:
                        superseded, ready, why = await asyncio.to_thread(
                            retire_check, config_dir(), my_pid, my_gen,
                            lambda: _count_active_sessions(mgr, served_view(db)),
                        )
                        if superseded or getattr(app.state, "source_retire_drain", None):
                            handoff_ready = await source_self_retire_ready(app, my_gen)
                            if handoff_ready is not None:
                                ready = handoff_ready
                                why = "Ready Source successor; outgoing host-preserving drain"
                    status["superseded"] = superseded
                except Exception:
                    status.update(superseded=False, confirms=0)
                    log.debug("Self-retire supersession check failed", exc_info=True)
                    continue
                if not ready:
                    status["confirms"] = 0  # any miss resets: only sustained acts
                    continue
                status["confirms"] += 1
                if status["confirms"] >= _sr_confirmations:
                    if await _governance_backoff(
                        governance,
                        "pre-mutation:self-retire",
                        loop_name="self-retire",
                    ):
                        status["confirms"] = 0
                        continue
                    log.info("%s -- self-retiring (was gen %d, pid %d)", why, my_gen, my_pid)
                    server = getattr(app.state, "uvicorn_server", None)
                    if server is not None:
                        server.should_exit = True
                    return

        self_retire_task = asyncio.create_task(_self_retire_loop())
        log.info(
            "Self-retire-on-supersession armed (K=%d, poll=%.0fs)",
            _sr_confirmations, _sr_poll,
        )

    from .auto_adopt import (
        auto_adopt_settings,
        default_auto_adopt_status,
        run_auto_adopt_loop,
    )

    _aa_settings = auto_adopt_settings()
    app.state.auto_adopt_status = default_auto_adopt_status(
        enabled=_aa_settings.enabled,
        reason=None if _aa_settings.enabled else ("subdaemon" if is_subdaemon() else "disabled"),
    )
    auto_adopt_task: asyncio.Task[None] | None = None
    if _aa_settings.enabled:
        auto_adopt_task = asyncio.create_task(
            run_auto_adopt_loop(app, governance, settings=_aa_settings),
            name="bridge-auto-adopt",
        )
        log.info(
            "Automatic slot adoption watcher armed (initial_delay=%.1fs, poll=%.1fs)",
            _aa_settings.initial_delay_seconds,
            _aa_settings.poll_seconds,
        )

    app.state.status_runtime.start()
    try:
        yield
    finally:
        await app.state.status_runtime.close()

    app.state.shutting_down = True
    # Shutdown: stop the automatic slot-adoption watcher without disturbing any
    # detached helper that may be driving this graceful cutover.
    if auto_adopt_task is not None:
        auto_adopt_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await auto_adopt_task
    # Shutdown: retract our routing-table claim so clients fall back (or follow
    # a successor that already flipped the table). Done first so no new client
    # is routed to us while we tear sessions down.
    if lifecycle_start_task is not None:
        lifecycle_start_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await lifecycle_start_task
    if previous_retire_task is not None:
        # Do not abandon an in-flight drain request: its daemon thread cannot
        # be cancelled, and leaving after it opens the predecessor's drain gate
        # would strand that daemon closed. The request is already bounded, so
        # finish the handshake and let it either shut down or undrain the old
        # daemon before this generation retracts its route.
        try:
            await asyncio.shield(previous_retire_task)
        except asyncio.CancelledError:
            await previous_retire_task
    # Shutdown: stop the generation self-retire watch (if armed)
    if self_retire_task is not None:
        self_retire_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self_retire_task
    readiness_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await readiness_task
    import os as _os

    from zdd import routing
    from . import lifecycle_hooks
    from .config import config_dir
    # STOP only if we emitted a matching START (the server confirmed
    # listening), so a daemon that never actually served records neither.
    if getattr(app.state, "lifecycle_started", False):
        await asyncio.to_thread(lifecycle_hooks.record_stop, config_dir())
    # Every daemon clears only a route it currently owns. This is a no-op for an
    # unpromoted passive instance, but lets a passive instance promoted by the
    # cutover orchestrator retract its route on a later graceful shutdown.
    try:
        await asyncio.to_thread(routing.clear_if_owner, config_dir(), _os.getpid())
    except Exception:
        log.debug("Routing-table clear-on-shutdown skipped", exc_info=True)

    # Shutdown: stop the idle-shutdown monitor
    if idle_task is not None:
        idle_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await idle_task

    # Shutdown: stop the liveness heartbeat (#145)
    heartbeat_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await heartbeat_task

    # Shutdown: stop the background Session-Host reattach if still in flight
    reattach_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await reattach_task
    # A passive start's real reattach belongs to its deferred load; stop it
    # before the detach-only drain and host-claim release below.
    if app.state.deferred_cold_start is not None:
        await app.state.deferred_cold_start.close()

    # Shutdown: stop the periodic GC sweep
    if gc_task is not None:
        gc_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await gc_task

    # Shutdown: stop the version-mux stranded-host sweep
    if host_sweep_task is not None:
        host_sweep_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await host_sweep_task

    # Shutdown: stop the idle-session reaper (#1826)
    if idle_reap_task is not None:
        idle_reap_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await idle_reap_task

    # Shutdown: stop the live-session lease reaper (#2880/#2906) and native log rotator
    live_reap_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await live_reap_task
    log_rotation_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await log_rotation_task

    # Shutdown: stop credential relay
    if relay_server and relay_server.running:
        await relay_server.stop()
        log.info("Credential relay stopped")

    # Shutdown: stop worktree discovery
    await stop_worktree_cache(app)
    await stop_agent_roster_cache(app)  # Phase 3b

    # Shutdown: owned heartbeat reaches end with the heartbeat; their
    # obligations persist for the successor.
    await cancel_owned_passes(mgr)

    # Shutdown: prepare in-flight turns for the frontend restart. By default
    # (dotfiles#1661) this is DETACH-ONLY -- it does NOT cancel the remote
    # agent's turn; the Session Host keeps running it and the successor frontend
    # reattaches and continues the SAME turn. Only the opt-in
    # `cancel_turns_on_redeploy` restores the legacy cancel-then-Resume.
    from .queued_resume import cancel_all_queued_resumes

    await cancel_all_queued_resumes(mgr)
    try:
        await mgr.graceful_cancel_for_redeploy()
    except Exception:
        log.warning("Graceful-cancel on shutdown failed", exc_info=True)

    # Shutdown: detach all active sessions (host + child + turn survive for
    # reattach); `cancel_turn` mirrors `cancel_turns_on_redeploy`. Recovery
    # stays on regardless -- a redeploy detach is never a stop (#3058).
    for session in mgr.list_sessions():
        if session.client and session.client.is_running:
            try:
                log.info("Detaching session %s on shutdown", session.session_id)
                await mgr.stop_session(
                    session.session_id,
                    cancel_turn=mgr.cancel_turns_on_redeploy, allow_background_recovery=True,
                )
            except Exception:
                log.warning(
                    "Failed to stop session %s on shutdown", session.session_id,
                    exc_info=True,
                )

    await cancel_all_queued_resumes(mgr)
    release_own_host_claims(mgr)

    # Shutdown: disconnect SSH master connections (after sessions are stopped)
    await shutdown_ssh()

    # The outer admission lifecycle settles the event writer even when an
    # earlier startup/shutdown step raises or its async owner is cancelled.


def create_app(
    *, config: ServiceConfig | None = None, token: str | None = None,
    restored_runtime: RestoredRuntime | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application."""
    if restored_runtime is not None:
        from zdd.private_protocol import PrivateIPCError, Refusal

        from .restored_app import create_restored_app

        if config is not None or token is not None:
            raise PrivateIPCError(Refusal.AUTHORITY)
        return create_restored_app(restored_runtime)
    from .app_routes import configure_serving_app

    cfg = config or load_config()
    auth_token = token or load_or_create_auth_token()

    # Install a telemetry sink if one is configured (generic open hook; a no-op
    # unless a consumer wired a sink). Prefer a convention-located config file
    # (env-free); fall back to the environment so env-wired deploys don't
    # regress. Fail-open either way.
    if not telemetry.load_sink_from_config():
        telemetry.load_sink_from_env()

    return configure_serving_app(cfg, auth_token, lifespan=lifespan)
