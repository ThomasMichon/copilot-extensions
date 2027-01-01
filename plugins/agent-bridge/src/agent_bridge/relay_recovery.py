"""Owned activation and readiness recovery for the shared credential relay."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .adoption_diagnostics import (
    RELAY_UNAVAILABLE as RELAY_UNAVAILABLE,
    relay_degraded_reason as relay_degraded_reason,
)
from .relay_activation import RelayOwner, RelayOwnershipLost, observe_owner

if TYPE_CHECKING:
    from credential_relay import CredentialRelayServer, RelayBuilder
    from fastapi import FastAPI

log = logging.getLogger("agent-bridge")


def is_address_in_use(exc: BaseException) -> bool:
    return isinstance(exc, OSError) and (
        exc.errno in (errno.EADDRINUSE, 10048) or getattr(exc, "winerror", None) == 10048
    )


def wait_for_relay(
    reason: str, read_health: Callable[[float], dict[str, Any] | None], *, deadline: float,
) -> str | None:
    """Keep the last degraded evidence until an exact health read supersedes it."""
    while (remaining := deadline - time.monotonic()) > 0:
        time.sleep(min(0.25, remaining))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        health = read_health(min(remaining, 2.0))
        if health is None:
            continue
        new_reason = relay_degraded_reason(health)
        if new_reason is not None:
            reason = new_reason
        elif health.get("credential_relay_ready") is True or (
            health.get("credential_relay_ready") is False
            and health.get("credential_relay_expected") is not True
        ):
            return None
    return reason


def relay_configured(app: FastAPI) -> bool:
    from .elevated import is_subdaemon

    return not is_subdaemon() and bool(getattr(
        app.state, "configured_enable_credential_relay",
        getattr(getattr(app.state, "config", None), "enable_credential_relay", True),
    ))


def relay_not_required(app: FastAPI) -> None:
    app.state.credential_relay_expected = False
    app.state.credential_relay_error = None
    app.state._relay_needs_probe = False


def mark_relay_pending(app: FastAPI) -> None:
    if relay_configured(app) and getattr(app.state, "_relay_needs_probe", True):
        app.state.credential_relay_expected = True


def arm_pending_relay(app: FastAPI) -> None:
    arm = getattr(app.state, "arm_relay_recovery", None)
    if (
        arm is not None and relay_configured(app)
        and not getattr(app.state, "credential_relay_ready", False)
        and not getattr(app.state, "shutting_down", False)
        and not getattr(app.state, "_relay_activation_blocked", False)
        and getattr(app.state, "_relay_needs_probe", True)
    ):
        arm()


async def adopt_relay_after_exit(app: FastAPI) -> None:
    if (
        not relay_configured(app)
        or getattr(app.state, "shutting_down", False)
        or getattr(app.state, "credential_relay_ready", False)
        or getattr(app.state, "_relay_activation_blocked", False)
        or not getattr(app.state, "_relay_needs_probe", True)
    ):
        return
    try:
        await app.state.adopt_relay()
    except RelayOwnershipLost:
        return
    except Exception:
        log.warning("Post-exit relay adoption deferred", exc_info=True)
        return
    arm_pending_relay(app)


def _verify(app: FastAPI, owner: RelayOwner | None) -> None:
    if getattr(app.state, "shutting_down", False):
        raise RelayOwnershipLost("relay frontend is shutting down")
    if owner is not None:
        owner.verify(app)


def _record_failure(
    app: FastAPI, kind: str, port: int, exc: Exception, *, retry: bool,
) -> None:
    code = getattr(exc, "errno", None) or getattr(exc, "winerror", None) or "unknown"
    error = f"{kind}:port={port}:errno={code}"
    if getattr(app.state, "credential_relay_error", None) != error:
        log.error("Credential relay unavailable (%s)", error)
    app.state.credential_relay_error = error
    app.state.credential_relay_ready = False
    app.state._relay_needs_probe = retry


async def _safe_stop_failed_listener(app: FastAPI, relay: CredentialRelayServer) -> bool:
    # Cancellation must not release the routing lock before the listener closes.
    cleanup = asyncio.create_task(relay.stop())
    cancellation: asyncio.CancelledError | None = None
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError as exc:
            cancellation = exc
        except Exception:
            break
    failed = False
    try:
        cleanup.result()
    except Exception as exc:
        failed = True
        app.state._relay_activation_blocked = True
        _record_failure(app, "cleanup_failed", relay.port, exc, retry=False)
    if cancellation is not None:
        raise cancellation
    return not failed


def record_lease_failure(app: FastAPI, exc: Exception) -> None:
    app.state.credential_relay_expected = True
    _record_failure(app, "lease_failed", 0, exc, retry=False)


async def activate_relay(
    app: FastAPI, builder: RelayBuilder, ownership: RelayOwner | None, *,
    bind_retry_timeout: float, bind_retry_initial_delay: float,
) -> CredentialRelayServer | None:
    from .relay_state import set_live_relay_port

    if getattr(app.state, "_relay_activation_blocked", False):
        return None
    deadline = time.monotonic() + max(0.0, bind_retry_timeout)
    delay = min(0.5, max(0.0, bind_retry_initial_delay))
    while True:
        try:
            with ownership.activation(app) if ownership is not None else contextlib.nullcontext():
                _verify(app, None)
                try:
                    relay = builder.build()
                except Exception as exc:
                    _record_failure(app, "build_failed", 0, exc, retry=False)
                    return None
                try:
                    await relay.start(reclaim=False)
                except OSError as exc:
                    if not await _safe_stop_failed_listener(app, relay):
                        return None
                    bind_error = exc
                except Exception as exc:
                    if await _safe_stop_failed_listener(app, relay):
                        _record_failure(app, "bind_failed", relay.port, exc, retry=False)
                    return None
                except BaseException:
                    await _safe_stop_failed_listener(app, relay)
                    raise
                else:
                    try:
                        _verify(app, ownership)
                    except BaseException as exc:
                        if not await _safe_stop_failed_listener(app, relay):
                            if not isinstance(exc, Exception) or isinstance(
                                exc, RelayOwnershipLost,
                            ):
                                raise
                            return None
                        raise
                    try:
                        set_live_relay_port(relay.port, strict=True)
                    except BaseException as exc:
                        if not await _safe_stop_failed_listener(app, relay):
                            if not isinstance(exc, Exception):
                                raise
                            return None
                        if not isinstance(exc, Exception):
                            raise
                        _record_failure(app, "publish_failed", relay.port, exc, retry=False)
                        return None
                    recovered = bool(getattr(app.state, "credential_relay_error", None))
                    app.state.credential_relay = relay
                    app.state.credential_relay_ready = True
                    app.state.credential_relay_error = None
                    app.state._relay_needs_probe = False
                    if recovered:
                        log.info("Credential relay recovered on port %d", relay.port)
                    else:
                        log.info("Credential relay started on port %d", relay.port)
                    return relay
        except RelayOwnershipLost:
            raise
        except (OSError, TimeoutError, ValueError, TypeError) as exc:
            record_lease_failure(app, exc)
            return None
        retry = is_address_in_use(bind_error)
        remaining = deadline - time.monotonic()
        if retry and remaining > 0 and not getattr(app.state, "shutting_down", False):
            await asyncio.sleep(min(delay, remaining))
            delay = min(delay * 2, 0.5)
            continue
        _record_failure(app, "bind_failed", relay.port, bind_error, retry=retry)
        return None


async def _relay_recovery_loop(app: FastAPI, ownership: RelayOwner | None) -> None:
    def pending() -> bool:
        return bool(
            getattr(app.state, "credential_relay_expected", False)
            and getattr(app.state, "_relay_needs_probe", True)
            and not getattr(app.state, "credential_relay_ready", False)
            and not getattr(app.state, "shutting_down", False)
        )

    delay = 0.25
    try:
        while pending():
            await asyncio.sleep(delay)
            if not pending():
                return
            _verify(app, ownership)
            await app.state.adopt_relay(bind_retry_timeout=0.0)
            delay = min(delay * 2, 5.0)
    except RelayOwnershipLost:
        return
    except Exception:
        log.warning("Credential relay recovery stopped", exc_info=True)


def arm_relay_recovery(app: FastAPI) -> None:
    if (
        not relay_configured(app)
        or getattr(app.state, "credential_relay_ready", False)
        or getattr(app.state, "shutting_down", False)
        or getattr(app.state, "_relay_activation_blocked", False)
        or not getattr(app.state, "_relay_needs_probe", True)
    ):
        return
    task = getattr(app.state, "_relay_recovery_task", None)
    if task is not None and not task.done():
        return
    try:
        ownership = observe_owner(app)
    except RelayOwnershipLost:
        return
    except (OSError, TimeoutError, ValueError, TypeError) as exc:
        record_lease_failure(app, exc)
        return
    app.state.credential_relay_expected = True
    app.state._relay_recovery_owner = ownership
    app.state._relay_recovery_task = asyncio.create_task(
        _relay_recovery_loop(app, ownership), name="bridge-relay-recovery",
    )


async def stop_relay_recovery(app: FastAPI) -> None:
    task = getattr(app.state, "_relay_recovery_task", None)
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def recovery_owner(app: FastAPI) -> RelayOwner | None:
    if asyncio.current_task() is getattr(app.state, "_relay_recovery_task", None):
        return getattr(app.state, "_relay_recovery_owner", None)
    return None


async def watch_relay_predecessor(app: FastAPI) -> None:
    """Arm recovery on native exit, including promotions without an adoption POST."""
    from zdd import process_exit, routing

    ownership = None
    predecessor = getattr(app.state, "relay_predecessor", None)
    while not getattr(app.state, "shutting_down", False):
        if getattr(app.state, "credential_relay_ready", False) or not getattr(
            app.state, "_relay_needs_probe", True,
        ):
            return
        try:
            if ownership is None:
                ownership = observe_owner(app)
                if ownership is None:
                    return
                table = routing.read_table(ownership.root, strict=True) or {}
                raw = table.get("previous")
                if predecessor is None and isinstance(raw, dict):
                    predecessor = routing.Endpoint.from_dict(raw)
            ownership.verify(app)
            mark_relay_pending(app)
            if predecessor is None or (
                predecessor.pid is not None and predecessor.process_start_time
                and await asyncio.to_thread(
                    process_exit.observe_original_exit,
                    predecessor.pid, predecessor.process_start_time,
                )
            ):
                ownership.verify(app)
                arm_pending_relay(app)
                return
        except RelayOwnershipLost:
            if ownership is not None:
                return
        except (OSError, ValueError, NotImplementedError):
            pass  # Missing native exit evidence is not proof of exit.
        await asyncio.sleep(0.5)
