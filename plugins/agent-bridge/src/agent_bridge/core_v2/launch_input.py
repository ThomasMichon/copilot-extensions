"""Pass launch admission through transport setup to a helper waiting for input."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, cast

from ssh_manager.connection_info import GuardedInputPermit

from agent_bridge.committed_cleanup import run_held

from .actor_types import SessionStoppedError
from .transports import (
    DispatchGuardedLaunch,
    HostRegistration,
    LaunchAdmission,
    LaunchNotStarted,
    LaunchOriginUnconfirmed,
    TransportUnavailableError,
)

if TYPE_CHECKING:
    from .actor import SessionActor


async def launch_with_origin(actor: SessionActor, launch_id: str, stop_gen: int, detach_gen: int) -> HostRegistration:
    prior = actor._launch_id, actor._registration, actor._last_acked

    def stale() -> bool:
        return bool(
            actor._closing or actor._stopping or actor._end_retirement_held or actor._active_detaches
            or actor._stop_generation != stop_gen or actor._detach_generation != detach_gen
        )

    async def withdraw_unsent() -> None:
        cleared, interrupted = actor._record_launch_origin is None, False
        if (discard := actor._discard_launch_origin) is not None:
            result, interrupted = await run_held(lambda: discard(launch_id), "undispatched-launch")
            cleared = result is True
        if cleared and actor._launch_id == launch_id:
            actor._launch_id, actor._registration, actor._last_acked = prior
        if interrupted:
            raise asyncio.CancelledError

    async def before_dispatch() -> GuardedInputPermit:
        if stale():
            raise SessionStoppedError(f"Session {actor.session_id!r} stopped before launch")
        if (record := actor._record_launch_origin) is not None:
            retained, interrupted = await run_held(lambda: record(launch_id), "launch-origin")
            changed = stale()
            if retained and (interrupted or changed):
                await withdraw_unsent()
            if interrupted:
                raise asyncio.CancelledError
            if changed:
                raise SessionStoppedError(f"Session {actor.session_id!r} stopped before launch")
            if not retained:
                raise LaunchOriginUnconfirmed("launch-origin-unconfirmed")
        actor._launch_id, actor._registration, actor._last_acked = launch_id, None, 0
        return GuardedInputPermit(lambda: not stale() and actor._launch_id == launch_id, withdraw_unsent)

    transport = actor._transport
    if isinstance(transport, DispatchGuardedLaunch) and transport.launch_dispatch_guard:
        guarded = cast(DispatchGuardedLaunch, transport)
        return await guarded.launch(
            session_id=actor.session_id, launch_id=launch_id, secret_hex=actor._secret_hex,
            before_dispatch=before_dispatch,
        )
    await before_dispatch()
    return await transport.launch(session_id=actor.session_id, launch_id=launch_id, secret_hex=actor._secret_hex)


def remember_admission(
    before_dispatch: LaunchAdmission | None, secrets: dict[tuple[str, str], str],
    key: tuple[str, str], secret: str,
) -> LaunchAdmission:
    async def admit() -> GuardedInputPermit:
        permit = await before_dispatch() if before_dispatch is not None else None
        secrets[key] = secret

        async def withdraw() -> None:
            secrets.pop(key, None)
            if permit is not None:
                await permit.withdraw()

        return GuardedInputPermit(permit.is_current if permit is not None else lambda: True, withdraw)

    return admit


def remote_exec_failure(exc: Exception) -> TransportUnavailableError:
    from ssh_manager.connection_info import GuardedInputUnavailable

    if isinstance(exc, GuardedInputUnavailable):
        return LaunchNotStarted("driver SSH launch helper closed before input")
    return TransportUnavailableError(f"remote exec failed ({type(exc).__name__})")


async def dispatch_remote_launch(
    run: Callable[..., Awaitable[tuple[int, str, str]]], command: str, timeout: float,
    input_bytes: bytes, admit: LaunchAdmission, *, guarded: bool,
) -> tuple[int, str, str]:
    if not guarded:
        await admit()
        return await run(command, timeout=timeout, input_bytes=input_bytes)

    refusal: Exception | None = None

    async def before_input() -> GuardedInputPermit | None:
        nonlocal refusal
        try:
            return await admit()
        except Exception as exc:
            refusal = exc
            raise

    try:
        return await run(command, timeout=timeout, input_bytes=input_bytes, before_input=before_input)
    except TransportUnavailableError:
        if refusal is not None:
            raise refusal from None
        raise
