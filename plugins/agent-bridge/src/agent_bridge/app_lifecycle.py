"""Process admission and settled database shutdown for the Bridge ASGI host."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager, nullcontext
import contextvars
import functools
import logging
import sys
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar

from agent_procutil.daemon_instances import admit_daemon_instance
if TYPE_CHECKING:
    from fastapi import FastAPI
    from .db import Database

log = logging.getLogger(__name__)
_P = ParamSpec("_P")
_T = TypeVar("_T")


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


async def start_credential_relay(app: FastAPI, *, start_listener: bool = True) -> Any:
    """Register credential sources and idempotently start the shared listener."""
    from .app import _run_in_daemon_thread
    from .relay_activation import RelayOwnershipLost, observe_owner
    run_in_daemon_thread: Callable[..., Awaitable[object]] = _run_in_daemon_thread

    existing = getattr(app.state, "credential_relay", None)
    if start_listener and existing is not None and getattr(existing, "running", False):
        return existing
    relay_server = None
    try:
        from credential_relay import RelayBuilder

        from .agent_registry import register_credential_sources
        from .http_provider_sources import register_http_credential_sources

        try:
            ownership = observe_owner(app) if start_listener else None
        except RelayOwnershipLost:
            if not getattr(app.state, "passive", False):
                raise
            start_listener = False
            ownership = None
        builder = RelayBuilder()
        register_sources = register_credential_sources if start_listener else register_http_credential_sources
        await run_in_daemon_thread(register_sources, builder)
        manager = getattr(app.state, "session_manager", None)
        if manager is not None and manager._remote_credential_policy is not None:
            manager._remote_credential_policy.register_sources(builder.http_sources)
        if not start_listener:
            return None
        if builder.empty:
            log.debug("No credential-relay sources registered -- relay disabled")
            return None
        with ownership.activation(app) if ownership is not None else nullcontext():
            relay_server = builder.build()
            try:
                await relay_server.start(reclaim=False)
                from .relay_state import set_live_relay_port
                set_live_relay_port(relay_server.port, strict=True)
                app.state.credential_relay = relay_server
            except BaseException:
                await relay_server.stop()
                raise
        log.info(
            "Credential relay started on port %d (%d sources)",
            relay_server.port, len(builder.sources),
        )
        return relay_server
    except RelayOwnershipLost:
        log.info("Prepared credential relay discarded after frontend reselection")
    except ImportError:
        log.debug("credential-relay lib not installed -- credential relay disabled")
    except OSError as exc:
        # A bind conflict leaves tunneled authentication unavailable.
        port = getattr(relay_server, "port", None) or "9857"
        log.error(
            "Credential relay FAILED to bind (port %s): %s -- CodeSpace git/ADO "
            "auth over the tunnel will NOT work until this is resolved. Check "
            "for a stray process holding the relay port and restart the daemon "
            "(agent-bridge service restart).",
            port, exc,
        )
        print(
            f"[agent-bridge] ERROR: credential relay failed to bind on port "
            f"{port}: {exc} -- CodeSpace auth will be broken until resolved.",
            file=sys.stderr,
        )
    return None


def writer_running(db: Database) -> bool:
    """Observe the existing database writer under its native ownership lock."""
    with db._writer_state_lock:
        thread = db._writer_thread
        return thread is not None and thread.is_alive()


def _close_database(db: Database, completed: threading.Event) -> None:
    pause = threading.Event()
    try:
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


_OWNER_SHUTDOWN_SECONDS = 10.0


@contextmanager
def _observed_session_writes(app: FastAPI) -> Iterator[None]:
    """Log, without refusing, each session-state write the owner check would flag."""
    from .session_owner.write_check import observing
    from .session_state import install_write_check, on_loop_thread

    def registry() -> Any:
        return getattr(getattr(app.state, "session_manager", None), "_owner_registry", None)

    previous = install_write_check(on_loop_thread)
    install_write_check(observing(previous, registry))
    try:
        yield
    finally:
        install_write_check(previous)


async def _shutdown_session_owners(app: FastAPI) -> None:
    """Stop the session owners once the drain is done, before the index writer stops."""
    manager = getattr(app.state, "session_manager", None)
    if manager is None:
        return
    for owner in await manager.shutdown_owners(_OWNER_SHUTDOWN_SECONDS):
        log.warning(
            "Session owner %s still running %.0fs into shutdown",
            owner.session_id, _OWNER_SHUTDOWN_SECONDS,
        )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Retain admission through application startup, service and shutdown."""
    with admit_daemon_instance("agent-bridge", source=__file__, purpose="production"), \
            _observed_session_writes(app):
        from .app import _lifespan

        try:
            async with _lifespan(app):
                yield
        finally:
            try:
                from .app_agent_roster import stop_agent_roster_cache

                try:
                    await _shutdown_session_owners(app)
                finally:
                    await stop_agent_roster_cache(app)
            finally:
                from .consumer_telemetry import close as close_consumer_telemetry

                try:
                    manager = getattr(app.state, "session_manager", None)
                    if manager is not None:
                        await settled_thread_call(close_consumer_telemetry, manager)
                finally:
                    try:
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
