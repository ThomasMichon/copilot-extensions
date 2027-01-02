"""Native predecessor retirement after a successor publishes its generation."""

from __future__ import annotations

import asyncio
import functools
import logging
import os
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI
from zdd import process_exit, routing
from zdd.routing import Endpoint

from .relay_recovery import adopt_relay_after_exit, arm_pending_relay

if TYPE_CHECKING:
    from .db_end_retirement import EndRecoveryWriteGuard
    from .session_manager import SessionManager
    from .session_host.host_index import HostIndex

log = logging.getLogger("agent-bridge")


def self_retire_settings() -> tuple[bool, float, int]:
    """Read the default-on retirement policy and its observation cadence."""
    enabled = os.environ.get("AGENT_BRIDGE_SELF_RETIRE", "").strip().lower() not in (
        "0", "false", "no", "off",
    )
    try:
        poll = max(1.0, float(os.environ.get("AGENT_BRIDGE_SELF_RETIRE_POLL_S", "") or 30.0))
    except ValueError:
        poll = 30.0
    try:
        confirmations = max(1, int(os.environ.get("AGENT_BRIDGE_SELF_RETIRE_CONFIRMATIONS", "") or 3))
    except ValueError:
        confirmations = 3
    return enabled, poll, confirmations


def same_daemon(left: Endpoint | None, right: Endpoint | None) -> bool:
    """Whether two routing endpoints identify the same daemon process."""
    if left is None or right is None:
        return False
    if left.pid is not None and right.pid is not None:
        return left.pid == right.pid and left.port == right.port
    return left.bind == right.bind and left.port == right.port


def owns_generation(endpoint: Endpoint | None, owner: Endpoint) -> bool:
    """Whether *endpoint* is the exact active generation published by *owner*."""
    return (
        endpoint is not None and same_daemon(endpoint, owner)
        and endpoint.generation == owner.generation
    )


async def recover_owned_cold(
    app: FastAPI, successor: Endpoint | None = None, *, initial_recovery_task: asyncio.Task[None] | None = None,
    predecessor_exited: bool = False, automatic: bool = False,
) -> int:
    """Use the existing active owner and heartbeat, never an unverified predecessor exit."""
    from .config import config_dir
    from . import cold_outages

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
    owned = owns_generation(active, successor) if successor is not None else (
        active.pid == os.getpid() and active.port == getattr(app.state, "bound_port", 0)
    )
    if not owned:
        return 0
    if predecessor_exited:
        app.state.cold_recovery_ready = True
    if not getattr(app.state, "cold_recovery_ready", False):
        expected = getattr(app.state, "cold_predecessor", None)
        if expected is not None and process_exit.observe_original_exit(
            expected.pid, expected.process_start_time,
        ):
            app.state.cold_recovery_ready = True
    if not getattr(app.state, "ready", False):
        return 0
    manager = getattr(app.state, "session_manager", None)
    if manager is None or manager.is_draining:
        return 0
    full_pass = await recover_owned_exact_after_exit(app, manager, active)
    still_owner = cold_resume_owner_check(app, manager, active)
    if full_pass is None or not await still_owner():
        return 0
    try:
        recovered = await cold_outages.recover(
            manager, automatic=automatic, confirmed_only=not full_pass, still_owner=still_owner,
        )
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        log.exception("Owned cold recovery deferred; retained dispositions remain fenced")
        return 0
    if full_pass:
        app.state.cold_recovery_full_pass_at = time.monotonic()
    return recovered
_SOURCE_RETIRE_DRAIN = "source-self-retire"


def release_own_host_claims(manager: SessionManager) -> list[str]:
    """Release only this frontend generation's claims as its transport exits."""
    index: HostIndex | None = getattr(manager, "_host_index", None)
    generation = getattr(manager, "_generation_id", None)
    if index is None or not generation:
        return []
    try:
        return index.release_all(generation)
    except Exception:
        log.warning("Own Session Host claim release failed during shutdown", exc_info=True)
        return []


def _source_successor_ready(endpoint: Endpoint) -> bool:
    from .install_paths import install_dir
    from .source_start import _check_selection, _core, _healthy_selected

    if endpoint.version is None:
        return False
    _check_selection(install_dir(), endpoint.version)
    return _healthy_selected(
        _core(), endpoint.version, pid=endpoint.pid, port=endpoint.port,
    ) is not None


async def source_self_retire_ready(
    app: FastAPI, generation: int, *,
    ready_successor: Callable[[Endpoint], bool] | None = None,
) -> bool | None:
    """Use the outgoing owner's ordinary host-preserving drain for Source handoff."""
    from .config import config_dir
    from .self_retire import cutover_transition_owns_retirement
    from .source_build import is_source_build_version
    from zdd import routing

    manager = app.state.session_manager

    def release_drain() -> None:
        owned = getattr(app.state, "source_retire_drain", None)
        if owned is None:
            return
        current = manager.drain_status()
        if owned == (current["source"], current["since"]):
            manager.set_draining(False, source="source-self-retire-aborted")
        app.state.source_retire_drain = None

    # Never interfere with an active rollback-capable cutover transition.
    if await asyncio.to_thread(cutover_transition_owns_retirement, config_dir()) is not None:
        return False

    table = await asyncio.to_thread(routing.read_table, config_dir())
    raw = table.get("active") if isinstance(table, dict) else None
    successor = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
    if (
        successor is None or successor.pid == os.getpid()
        or successor.generation <= generation or successor.version is None
        or not is_source_build_version(successor.version)
    ):
        release_drain()
        return None
    observe = ready_successor or _source_successor_ready
    try:
        if not await asyncio.to_thread(observe, successor):
            release_drain()
            return False
        current = manager.drain_status()
        owned = getattr(app.state, "source_retire_drain", None)
        if current["draining"] and owned != (current["source"], current["since"]):
            return False
        from .app import _governance_backoff

        if await _governance_backoff(
            getattr(app.state, "loop_governance", None),
            "pre-mutation:self-retire", loop_name="Source self-retire handoff",
        ):
            return False
        blocked = getattr(manager, "exact_end_cutover_blocked", None)
        if callable(blocked) and blocked():
            release_drain()
            return False
        if not current["draining"]:
            manager.set_draining(
                True, source=_SOURCE_RETIRE_DRAIN,
                reason="handoff to a ready selected Source frontend",
            )
            current = manager.drain_status()
            app.state.source_retire_drain = (current["source"], current["since"])
        result = await manager.drain(
            timeout=0, force=False, source=_SOURCE_RETIRE_DRAIN,
            reason="handoff to a ready selected Source frontend",
        )
        current = manager.drain_status()
        if app.state.source_retire_drain != (current["source"], current["since"]):
            app.state.source_retire_drain = None
            return False
        if not await asyncio.to_thread(observe, successor):
            release_drain()
            return False
        if result.get("reason") == "exact_end_retirement_pending":
            release_drain()
            return False
        return result.get("drained") is True
    except Exception:
        release_drain()
        log.warning("Source self-retirement handoff deferred", exc_info=True)
        return False


def _cold_owner_current(app: FastAPI, manager: SessionManager, owner: Endpoint, table: dict[str, Any] | None) -> bool:
    return (
        table is not None and table.get("active") == owner.to_dict() and not getattr(app.state, "shutting_down", False)
        and not getattr(getattr(app.state, "uvicorn_server", None), "should_exit", False)
        and bool(getattr(app.state, "ready", False)) and getattr(app.state, "session_manager", None) is manager
        and not manager.is_draining
    )


async def cold_owner_routes(app: FastAPI, manager: SessionManager, owner: Endpoint) -> dict[str, Any] | None:
    from .config import config_dir
    from zdd import routing

    try:
        table = await asyncio.to_thread(routing.read_table, config_dir(), strict=True)
    except (OSError, ValueError):
        return None
    return table if _cold_owner_current(app, manager, owner, table) else None


def cold_resume_owner_check(app: FastAPI, manager: SessionManager, owner: Endpoint) -> Callable[[], Awaitable[bool]]:
    async def check() -> bool:
        return await cold_owner_routes(app, manager, owner) is not None

    return check


def _cold_end_write_guard(
    app: FastAPI, manager: SessionManager, owner: Endpoint, *, no_previous: bool = False,
) -> EndRecoveryWriteGuard:
    from .config import config_dir
    from .core_v2.transports import TransportUnavailableError
    from zdd import routing

    root = config_dir()

    @contextmanager
    def guard() -> Iterator[None]:
        with routing.routing_lock(root, deadline=time.monotonic() + 1):
            table = routing.read_table(root, strict=True)
            if not _cold_owner_current(app, manager, owner, table) or (
                no_previous and table is not None and table.get("previous") is not None
            ):
                raise TransportUnavailableError("session-end-recovery-writer-demoted")
            yield

    return guard


def exact_end_reattach_options(
    app: FastAPI, manager: SessionManager, owner: Endpoint | None,
) -> dict[str, EndRecoveryWriteGuard]:
    from .core_v2.facade import CoreV2SessionFacade

    if owner is not None and isinstance(manager, CoreV2SessionFacade):
        return {"exact_end_write_guard": _cold_end_write_guard(app, manager, owner)}
    return {}


async def recover_owned_exact_after_exit(app: FastAPI, manager: SessionManager, owner: Endpoint) -> bool | None:
    """Revisit retirement recovery after proving the active owner and predecessor state."""
    from .core_v2.end_startup import recover_startup_end_fences, retry_dormant_startup_ends
    from .core_v2.facade import CoreV2SessionFacade

    full_pass = bool(getattr(app.state, "cold_recovery_ready", False))
    independent_source = bool(getattr(app.state, "independent_runtime_start", False))
    expected = getattr(app.state, "cold_predecessor", None)
    if not full_pass or not isinstance(manager, CoreV2SessionFacade):
        return full_pass
    recovered_for = getattr(app.state, "exact_end_exit_recovery", None)
    if expected is not None and (
        not isinstance(expected, Endpoint) or expected.pid is None or not expected.process_start_time
        or (not independent_source and recovered_for == expected)
    ):
        return full_pass
    try:
        if expected is not None and not await asyncio.to_thread(
            process_exit.observe_original_exit, expected.pid, expected.process_start_time,
        ):
            return full_pass
        table = await cold_owner_routes(app, manager, owner)
        if table is None:
            return None
        write_guard = _cold_end_write_guard(app, manager, owner)
        if independent_source or expected is None:
            previous = table.get("previous")
            if previous is None or (expected is not None and previous == expected.to_dict()):
                await recover_startup_end_fences(
                    manager, split_only=True, still_owner=cold_resume_owner_check(app, manager, owner),
                    write_guard=write_guard,
                )
            if expected is None and previous is None:
                await retry_dormant_startup_ends(
                    manager, _cold_end_write_guard(app, manager, owner, no_previous=True),
                )
            return full_pass
        if getattr(app.state, "exact_end_exit_recovery", None) == expected:
            return full_pass
        app.state.exact_end_exit_recovery = expected
        try:
            if await recover_startup_end_fences(manager, write_guard=write_guard):
                return full_pass
        except BaseException:
            if app.state.exact_end_exit_recovery == expected:
                app.state.exact_end_exit_recovery = None
            raise
        if app.state.exact_end_exit_recovery == expected:
            app.state.exact_end_exit_recovery = None
    except (OSError, ValueError, RuntimeError, NotImplementedError):
        log.warning("Post-exit exact-end recovery deferred", exc_info=True)
    return full_pass


async def retire_previous_daemon(
    app: FastAPI,
    previous: Endpoint,
    successor: Endpoint,
    *,
    make_client: Any,
    drain_timeout: float,
    retirement_timeout: float,
    initial_recovery_task: asyncio.Task[Any] | None,
    recover_owned_cold: Callable[..., Awaitable[int]],
    run_in_daemon_thread: Callable[..., Awaitable[Any]],
    drain_poll: float,
    owns_generation: Callable[[Any, Any], bool],
    same_daemon: Callable[[Any, Any], bool],
    self_retire_only: bool = False,
) -> None:
    """Retire a predecessor with native exit evidence before owned cold recovery."""
    from zdd import process_exit

    async def recover_after_exit() -> None:
        app.state.cold_predecessor = previous
        if self_retire_only:
            from .config import config_dir
            from zdd import routing

            table = await asyncio.to_thread(routing.read_table, config_dir())
            raw = table.get("active") if isinstance(table, dict) else None
            active = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
            server = getattr(app.state, "uvicorn_server", None)
            if (
                active != successor or not owns_generation(active, successor)
                or getattr(app.state, "shutting_down", False)
                or getattr(server, "should_exit", False)
            ):
                return
            app.state.cold_recovery_ready = True
            if getattr(app.state, "ready", False):
                await adopt_relay_after_exit(app)
        arm_pending_relay(app)
        await recover_owned_cold(
            app, successor, initial_recovery_task=initial_recovery_task,
            predecessor_exited=True,
        )

    reference = None
    if previous.pid and previous.process_start_time:
        try:
            reference = process_exit.open_process(
                previous.pid, previous.process_start_time, allow_exited=True,
            )
        except ProcessLookupError:
            try:
                exited = process_exit.observe_original_exit(previous.pid, previous.process_start_time)
            except (OSError, ValueError, NotImplementedError):
                log.warning("Predecessor original-exit evidence is unavailable; recovery fenced", exc_info=True)
                return
            if exited:
                await recover_after_exit()
            return
        except (OSError, ValueError, NotImplementedError):
            log.warning("Predecessor native identity could not be pinned; retirement refused", exc_info=True)
            return
    try:
        if self_retire_only:
            if reference is None:
                log.warning("Predecessor native exit is unavailable; cold recovery remains fenced")
                return
            from .config import config_dir
            from .app_lifecycle import settled_thread_call
            from zdd import routing

            if not getattr(app.state, "shutting_down", False):
                table = await asyncio.to_thread(routing.read_table, config_dir())
                raw = table.get("active") if isinstance(table, dict) else None
                active = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
                if not owns_generation(active, successor):
                    return
                try:
                    exited = await settled_thread_call(reference.wait, 1.0)
                except (OSError, ValueError, NotImplementedError):
                    log.warning("Predecessor native exit is unavailable; cold recovery remains fenced", exc_info=True)
                    return
                if exited:
                    await recover_after_exit()
                    return
                from .central_retirement import retire_predecessor
                from .client import BridgeClient

                if make_client is None:
                    make_client = lambda endpoint: BridgeClient(
                        endpoint.base_url, app.state.auth_token,
                        timeout=2, connect_grace=0,
                    )
                cleanup = await settled_thread_call(
                    retire_predecessor, config_dir(), previous, successor,
                    make_client=make_client,
                    source_retirement_db=Path(app.state.config.db_path).expanduser(),
                )
                app.state.predecessor_cleanup = cleanup
                if cleanup.get("exit_confirmed") is True:
                    await recover_after_exit()
                else:
                    log.warning("Central predecessor retirement remains unconfirmed: %s", cleanup)
                    # The existing post-publication task retains native exit
                    # observation, not another control attempt or readiness gate.
                    while not getattr(app.state, "shutting_down", False):
                        table = await asyncio.to_thread(routing.read_table, config_dir())
                        raw = table.get("active") if isinstance(table, dict) else None
                        active = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
                        if active != successor or not owns_generation(active, successor):
                            return
                        try:
                            exited = await settled_thread_call(reference.wait, 1.0)
                        except (OSError, ValueError, NotImplementedError):
                            log.warning("Late predecessor exit observation unavailable", exc_info=True)
                            return
                        if exited:
                            await recover_after_exit()
                            return
            return
        if reference is not None and reference.wait(0):
            await recover_after_exit()
            return
        await _retire_previous_daemon_control(
            app, previous, successor, make_client=make_client, drain_timeout=drain_timeout,
            retirement_timeout=retirement_timeout, previous_exit=reference,
            initial_recovery_task=initial_recovery_task,
            recover_owned_cold=recover_owned_cold,
            run_in_daemon_thread=run_in_daemon_thread, drain_poll=drain_poll,
            owns_generation=owns_generation, same_daemon=same_daemon,
        )
    finally:
        if reference is not None:
            reference.close()


async def _retire_previous_daemon_control(
    app: FastAPI, previous: Endpoint, successor: Endpoint, *, make_client: Any, drain_timeout: float,
    retirement_timeout: float, previous_exit: process_exit.ProcessExitReference | None,
    initial_recovery_task: asyncio.Task[Any] | None,
    recover_owned_cold: Callable[..., Awaitable[int]],
    run_in_daemon_thread: Callable[..., Awaitable[Any]], drain_poll: float,
    owns_generation: Callable[[Any, Any], bool],
    same_daemon: Callable[[Any, Any], bool],
) -> None:
    """Drain and gracefully retire the predecessor atomically demoted at start."""
    from .client import BridgeClient, BridgeClientError, BridgeConnectionError
    from .config import config_dir
    from zdd import routing
    from zdd.routing import Endpoint

    def read_active() -> Endpoint | None:
        table = routing.read_table(config_dir())
        raw = table.get("active") if isinstance(table, dict) else None
        return Endpoint.from_dict(raw) if isinstance(raw, dict) else None

    active = await asyncio.to_thread(read_active)
    if not owns_generation(active, successor):
        log.info(
            "Skipping predecessor retirement because generation %d is no "
            "longer active", successor.generation,
        )
        return
    if previous_exit is not None:
        app.state.cold_predecessor = previous

    if make_client is None:
        make_client = lambda endpoint: BridgeClient(
            endpoint.base_url,
            app.state.auth_token,
            timeout=max(1, int(drain_timeout + 30)),
            connect_grace=0,
        )
    client = make_client(previous)
    drain = client.drain
    if previous_exit is None:
        # Legacy routing without birth evidence cannot authorize a cold
        # transition whose predecessor exit we would be unable to confirm.
        drain = getattr(client, "drain_gracefully", drain)

    async def release_drain(message: str) -> None:
        try:
            await run_in_daemon_thread(client.undrain)
        except (BridgeClientError, BridgeConnectionError, OSError):
            log.warning(message, exc_info=True)

    try:
        result = await run_in_daemon_thread(
            functools.partial(
                drain,
                timeout=drain_timeout,
                poll=drain_poll,
                force=False,
                source="startup-supersession",
                reason="superseded by a normal daemon start",
            )
        )
    except (BridgeClientError, BridgeConnectionError, OSError):
        log.warning(
            "Could not drain superseded predecessor at %s; generation "
            "self-retire remains the backstop",
            previous.base_url,
            exc_info=True,
        )
        await release_drain(
            "Failed to release predecessor drain after drain request failure"
        )
        return

    if not result.get("drained", False):
        log.warning(
            "Superseded predecessor at %s did not reach a safe drain boundary "
            "within %.0fs; leaving it alive",
            previous.base_url,
            drain_timeout,
        )
        await release_drain(
            "Failed to release predecessor drain after drain timeout"
        )
        return
    cold = result.get("mode") == "incompatible-contract-cold"
    if cold and previous_exit is None:
        log.error("Cold predecessor exit cannot be verified; shutdown/recovery refused")
        return
    manager = getattr(app.state, "session_manager", None)
    from . import cold_outages

    pending = manager is not None and cold_outages.available(manager.db) and bool(
        manager.db.execute_read("SELECT 1 FROM cold_outages LIMIT 1"),
    )

    active = await asyncio.to_thread(read_active)
    if same_daemon(active, previous):
        app.state.cold_predecessor = None
        log.warning(
            "Superseded predecessor became active again while draining; "
            "releasing its drain gate instead of shutting it down"
        )
        await release_drain("Failed to release restored predecessor drain")
        return
    if active is None or active.generation < successor.generation:
        app.state.cold_predecessor = None
        log.warning(
            "Routing ownership became ambiguous while draining the predecessor; "
            "releasing its drain gate instead of shutting it down"
        )
        await release_drain("Failed to release predecessor drain")
        return

    shutdown_failed = False
    try:
        reply = await run_in_daemon_thread(client.shutdown)
        shutdown_failed = not isinstance(reply, dict) or reply.get("shutting_down") is not True
    except (BridgeClientError, BridgeConnectionError, OSError):
        log.warning(
            "Could not request graceful shutdown of superseded predecessor at %s",
            previous.base_url,
            exc_info=True,
        )
        shutdown_failed = True
    if previous_exit is not None and (cold or pending):
        if not await asyncio.to_thread(previous_exit.wait, retirement_timeout):
            log.error("Predecessor native exit is unconfirmed; owned cold recovery remains fenced")
            if shutdown_failed:
                await release_drain("Failed to release predecessor drain after unconfirmed shutdown")
            return
        arm_pending_relay(app)
        await recover_owned_cold(
            app, successor, initial_recovery_task=initial_recovery_task,
            predecessor_exited=True,
        )
    elif shutdown_failed:
        await release_drain("Failed to release predecessor drain after shutdown request failure")
    elif (
        (previous_exit is None and not pending)
        or (previous_exit is not None and await asyncio.to_thread(previous_exit.wait, 0))
    ):
        if previous_exit is not None:
            arm_pending_relay(app)
        await recover_owned_cold(
            app, successor, initial_recovery_task=initial_recovery_task,
            predecessor_exited=True,
        )
