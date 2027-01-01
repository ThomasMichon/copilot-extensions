"""Process admission and settled database shutdown for the Bridge ASGI host."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import contextvars
import functools
import logging
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar

from agent_procutil.daemon_instances import admit_daemon_instance, prune_finished_instances
if TYPE_CHECKING:
    from pathlib import Path
    from fastapi import FastAPI
    from .db import Database

log = logging.getLogger(__name__)
_P = ParamSpec("_P")
_T = TypeVar("_T")
_HYGIENE_STARTUP_DELAY_SECONDS = 5.0
_HYGIENE_INTERVAL_SECONDS = 600.0
_HYGIENE_BACKLOG_INTERVAL_SECONDS = 30.0


async def settled_thread_call(
    function: Callable[_P, _T], *args: _P.args, **kwargs: _P.kwargs,
) -> _T:
    """Keep native side effects owned until their worker finishes on cancellation."""
    owner = asyncio.get_running_loop().run_in_executor(
        None, functools.partial(contextvars.copy_context().run, function, *args, **kwargs),
    )
    cancellation = None
    while True:
        try:
            result = await asyncio.shield(owner)
            break
        except asyncio.CancelledError as error:
            cancellation = error
    if cancellation is not None:
        raise cancellation
    return result


async def start_credential_relay(
    app: FastAPI, *, start_listener: bool = True, bind_retry_timeout: float = 2.0,
    bind_retry_initial_delay: float = 0.1, prepared_builder: Any = None,
) -> Any:
    """Register credential sources and idempotently start the shared listener."""
    from .app import _run_in_daemon_thread
    from .relay_activation import RelayOwnershipLost, observe_owner
    from .relay_recovery import (
        activate_relay,
        record_lease_failure,
        recovery_owner,
        relay_configured,
        relay_not_required,
    )

    run_in_daemon_thread: Callable[..., Awaitable[object]] = _run_in_daemon_thread

    if start_listener and not relay_configured(app):
        relay_not_required(app)
        return None
    if start_listener and getattr(app.state, "_relay_activation_blocked", False):
        return None
    if start_listener and getattr(app.state, "shutting_down", False):
        raise RelayOwnershipLost("relay frontend is shutting down")
    try:
        ownership = (recovery_owner(app) or observe_owner(app)) if start_listener else None
        if ownership is not None:
            ownership.verify(app)
    except RelayOwnershipLost:
        raise
    except (OSError, TimeoutError, ValueError, TypeError) as exc:
        record_lease_failure(app, exc)
        return None
    existing = getattr(app.state, "credential_relay", None)
    if start_listener and existing is not None and getattr(existing, "running", False):
        return existing
    try:
        from credential_relay import RelayBuilder

        from .agent_registry import register_credential_sources
        from .http_provider_sources import register_http_credential_sources
    except ImportError:
        relay_not_required(app)
        log.debug("credential-relay lib not installed -- credential relay disabled")
        return None
    builder = (
        prepared_builder if prepared_builder is not None
        else getattr(app.state, "_prepared_relay_builder", None)
    ) if start_listener else None
    if builder is None:
        builder = RelayBuilder()
        register_sources = register_credential_sources if start_listener else register_http_credential_sources
        await run_in_daemon_thread(register_sources, builder)
        manager = getattr(app.state, "session_manager", None)
        if manager is not None and manager._remote_credential_policy is not None:
            manager._remote_credential_policy.register_sources(builder.http_sources)
    if not start_listener:
        return None
    if builder.empty:
        relay_not_required(app)
        return None
    app.state.credential_relay_expected = True
    app.state._prepared_relay_builder = builder
    return await activate_relay(
        app, builder, ownership, bind_retry_timeout=bind_retry_timeout,
        bind_retry_initial_delay=bind_retry_initial_delay,
    )


def writer_running(db: Database) -> bool:
    """Observe the existing database writer under its native ownership lock."""
    with db._writer_state_lock:
        thread = db._writer_thread
        return thread is not None and thread.is_alive()


def _close_database(db: Database, completed: threading.Event) -> None:
    from .provider_refresh_diagnostics import shutdown_refresh_diagnostics

    pause = threading.Event()
    try:
        shutdown_refresh_diagnostics(db)
        while True:
            try:
                db.close()
            except Exception:
                if not writer_running(db):
                    log.warning("Failed to stop event writer cleanly", exc_info=True)
                    return
                log.warning("Event writer still retiring; retaining admission", exc_info=True)
            if not writer_running(db):
                return
            while writer_running(db):
                pause.wait(.05)
            # A bounded close refused while its writer was alive. Retry only
            # after that actual thread retires, to finish the database close.
    finally:
        completed.set()


async def close_database(db: Database) -> None:
    """Keep one native close owner alive through cancellation and writer timeout."""
    completed = threading.Event()
    owner = asyncio.get_running_loop().run_in_executor(None, _close_database, db, completed)
    cancellation = None
    while True:
        try:
            await asyncio.shield(owner)
            break
        except asyncio.CancelledError as error:
            cancellation = error
            if owner.cancelled():
                # A cancelled asyncio facade is not native completion evidence.
                while not completed.is_set():
                    try:
                        await asyncio.sleep(.05)
                    except asyncio.CancelledError as error:
                        cancellation = error
                break
    if cancellation is not None:
        raise cancellation


def _run_daemon_hygiene_once(registry_root: Path) -> bool:
    """Run one bounded prune pass for finished daemon instance records."""
    try:
        result = prune_finished_instances(registry_root=registry_root)
        if result.settled or result.locks_removed:
            log.info(
                "Pruned daemon instances: settled=%d locks_removed=%d corrupt_skipped=%d hit_limit=%s",
                result.settled, result.locks_removed, result.corrupt_skipped, result.hit_limit,
            )
        return bool(result.hit_limit)
    except Exception:
        log.warning("Daemon instance auto-prune pass failed", exc_info=True)
        return False


async def _daemon_hygiene_loop(registry_root: Path) -> None:
    """Periodically auto-prune finished daemon instance records and orphan locks."""
    delay = _HYGIENE_STARTUP_DELAY_SECONDS
    while True:
        await asyncio.sleep(delay)
        hit_limit = await settled_thread_call(_run_daemon_hygiene_once, registry_root)
        delay = (
            _HYGIENE_BACKLOG_INTERVAL_SECONDS
            if hit_limit
            else _HYGIENE_INTERVAL_SECONDS
        )


async def _watch_passive_federation_promotion(app: FastAPI) -> None:
    """Start spoke federation once a ``--passive`` daemon is promoted to active."""
    import os as _os

    from zdd import routing
    from zdd.routing import Endpoint

    from .config import config_dir
    from .federation_spoke_runtime import start_spoke_federation

    my_pid = _os.getpid()
    while not getattr(app.state, "shutting_down", False):
        if getattr(app.state, "federation_spoke", None) is not None:
            return
        try:
            data = await asyncio.to_thread(routing.read_table, config_dir())
            raw = data.get("active") if isinstance(data, dict) else None
            ep = Endpoint.from_dict(raw) if isinstance(raw, dict) else None
            if ep is not None and ep.pid == my_pid:
                start_spoke_federation(app, allow_promoted=True)
                return
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        await asyncio.sleep(0.5)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Retain admission through application startup, service and shutdown."""
    with admit_daemon_instance("agent-bridge", source=__file__, purpose="production") as guard:
        from .app import _lifespan

        try:
            async with _lifespan(app):
                from .auto_adopt import arm_auto_adopt
                from .relay_recovery import relay_configured, watch_relay_predecessor

                auto_adopt_task = arm_auto_adopt(app, getattr(app.state, "loop_governance", None))
                hygiene_task = asyncio.create_task(
                    _daemon_hygiene_loop(guard.receipt.registry_root),
                    name="bridge-daemon-hygiene",
                )
                fed_promote_task: asyncio.Task[None] | None = None
                relay_predecessor_task: asyncio.Task[None] | None = None
                if relay_configured(app) and (
                    getattr(app.state, "passive", False)
                    or getattr(app.state, "relay_predecessor", None) is not None
                ):
                    relay_predecessor_task = asyncio.create_task(
                        watch_relay_predecessor(app), name="bridge-relay-predecessor-watch",
                    )
                cfg = getattr(app.state, "config", None)
                fed_cfg = getattr(cfg, "federation", None)
                if fed_cfg is not None and fed_cfg.is_active:
                    from .elevated import is_subdaemon
                    from .federation_spoke_runtime import start_spoke_federation

                    started = start_spoke_federation(app)
                    if (
                        started is None
                        and getattr(app.state, "passive", False)
                        and not is_subdaemon()
                    ):
                        fed_promote_task = asyncio.create_task(
                            _watch_passive_federation_promotion(app),
                            name="bridge-federation-promotion-watch",
                        )
                try:
                    yield
                finally:
                    if relay_predecessor_task is not None:
                        relay_predecessor_task.cancel()
                        try:
                            await relay_predecessor_task
                        except asyncio.CancelledError:
                            pass
                    if auto_adopt_task is not None:
                        auto_adopt_task.cancel()
                        try:
                            await auto_adopt_task
                        except asyncio.CancelledError:
                            pass
                    if fed_promote_task is not None:
                        fed_promote_task.cancel()
                        try:
                            await fed_promote_task
                        except asyncio.CancelledError:
                            pass
                    if getattr(app.state, "federation_spoke", None) is not None:
                        from .federation_spoke_runtime import stop_spoke_federation

                        await stop_spoke_federation(app)
                    hygiene_task.cancel()
                    try:
                        await hygiene_task
                    except asyncio.CancelledError:
                        pass
                    from .routes.transcript_cache import close_coalescer_for_app

                    await close_coalescer_for_app(app)
        finally:
            from .routes.decisions import close_decision_runtime

            await close_decision_runtime(app)
            try:
                from .app_agent_roster import stop_agent_roster_cache

                await stop_agent_roster_cache(app)
            finally:
                from .consumer_telemetry import close as close_consumer_telemetry

                try:
                    manager = getattr(app.state, "session_manager", None)
                    if manager is not None:
                        await settled_thread_call(close_consumer_telemetry, manager)
                finally:
                    try:
                        manager = getattr(app.state, "session_manager", None)
                        if manager is not None:
                            from .queued_resume import cancel_all_queued_resumes

                            await cancel_all_queued_resumes(manager)
                        shutdown_v2 = getattr(manager, "shutdown_core_v2", None)
                        if callable(shutdown_v2):
                            try:
                                await shutdown_v2()
                            except Exception:
                                log.warning("core_v2 shutdown failed", exc_info=True)
                        from .session_host.index_writer import shutdown_index_writer

                        # Index and ledger jobs still queued after the drain
                        # are refused; the one running commits first.
                        await settled_thread_call(
                            shutdown_index_writer, asyncio.get_running_loop(),
                        )
                    finally:
                        db = getattr(app.state, "db", None)
                        if db is not None:
                            await close_database(db)
