"""Driver preflight, expiry-bounded serving probes, and wakeable sleep helpers."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from typing import Any

from .redaction import redacted_body, redacted_call, retrieve_outcome


class RelayPreflightDenied(ConnectionError):
    """A driver preflight gate declined launching the relay forward.

    Unlike a transient SSH connect failure, preflight denial indicates
    missing, expired, or uncached transport authorization and backs off at
    ``retry_after`` (or the relay's ``preflight_retry_interval``) without
    launching ``ssh`` or busy-looping.
    """

    def __init__(
        self,
        message: str = "relay preflight denied",
        *,
        retry_after: float | None = None,
    ) -> None:
        if retry_after is not None:
            retry_after = validate_positive_interval(retry_after, "retry_after")
        super().__init__(message)
        self.retry_after: float | None = retry_after


def validate_positive_interval(value: float, label: str) -> float:
    """Validate that ``value`` is a finite positive number (rejecting ``bool``)."""
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{label} must be a finite positive number of seconds")
    return float(value)


async def evaluate_preflight_gate(
    gate: Callable[[], Awaitable[float | None]] | None,
    now: Callable[[], float],
    *,
    redact: bool,
    stop_event: asyncio.Event | None = None,
    retain: Callable[[asyncio.Task[Any]], None] | None = None,
    on_retry_after: Callable[[float | None], None] | None = None,
) -> float | None:
    """Run ``gate`` and validate its optional monotonic expiry deadline."""
    if gate is None:
        return None
    if stop_event is not None and stop_event.is_set():
        return None

    async def _invoke_gate() -> float | None:
        try:
            return await gate()
        except RelayPreflightDenied as exc:
            if on_retry_after is not None:
                on_retry_after(exc.retry_after)
            raise

    if stop_event is None:
        deadline = await _invoke_gate()
    else:
        gate_task: asyncio.Task[float | None] = asyncio.create_task(
            redacted_body(
                redact,
                "credential relay preflight",
                _invoke_gate,
                passthrough=(RelayPreflightDenied,),
            ),
        )
        if retain is not None:
            retain(gate_task)
        stop_task = asyncio.create_task(stop_event.wait())
        try:
            done, _ = await asyncio.wait(
                {gate_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            if not gate_task.done():
                gate_task.cancel()
            raise
        finally:
            if not stop_task.done():
                stop_task.cancel()
            await settle_task(stop_task)
        if stop_event.is_set() or stop_task in done:
            if not gate_task.done():
                gate_task.cancel()
            if retain is None:
                await settle_task(gate_task)
            return None
        deadline = await redacted_call(
            redact,
            "credential relay preflight",
            gate_task,
            passthrough=(RelayPreflightDenied,),
        )
    if deadline is None:
        return None
    if type(deadline) not in (int, float) or not math.isfinite(deadline):
        raise ValueError("preflight_gate must return None or a finite monotonic deadline")
    resolved = float(deadline)
    if resolved <= now():
        message = (
            "credential relay preflight denied"
            if redact
            else "preflight authorization deadline already expired"
        )
        raise RelayPreflightDenied(message)
    return resolved


class _GateReplaced:
    """Sentinel indicating a concurrent caller installed a replacement forward."""


GATE_REPLACED = _GateReplaced()


async def run_interruptible_reconnect_gate(
    gate: Callable[[], Awaitable[bool | None]],
    *,
    wake: asyncio.Event,
    still_current: Callable[[], bool],
    retain: Callable[[asyncio.Task[Any]], None],
) -> bool | _GateReplaced | None:
    """Await ``gate``, aborting cleanly if ``wake`` signals a live replacement."""
    if not still_current():
        return GATE_REPLACED

    async def _invoke() -> bool | None:
        return await gate()

    gate_task: asyncio.Task[bool | None] = asyncio.create_task(_invoke())
    retain(gate_task)
    try:
        while True:
            if not still_current():
                if not gate_task.done():
                    gate_task.cancel()
                return GATE_REPLACED
            if wake.is_set():
                wake.clear()
                if not still_current():
                    if not gate_task.done():
                        gate_task.cancel()
                    return GATE_REPLACED
            wake_task = asyncio.create_task(wake.wait())
            try:
                done, _ = await asyncio.wait(
                    {gate_task, wake_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                if not wake_task.done():
                    wake_task.cancel()
                await settle_task(wake_task)
            if gate_task in done:
                if not still_current():
                    return GATE_REPLACED
                return gate_task.result()
            wake.clear()
            if not still_current():
                if not gate_task.done():
                    gate_task.cancel()
                return GATE_REPLACED
    except asyncio.CancelledError:
        if not gate_task.done():
            gate_task.cancel()
        raise


def bounded_backoff(base: float, maximum: float, failures: int) -> float:
    """Compute ``min(maximum, base * 2**(failures - 1))`` without float overflow."""
    delay = float(base)
    cap = float(maximum)
    if delay >= cap or failures <= 1:
        return min(cap, delay)
    shift = min(failures - 1, 64)
    try:
        return min(cap, math.ldexp(delay, shift))
    except OverflowError:
        return cap


def cap_backoff_for_deadline(
    base: float,
    maximum: float,
    failures: int,
    *,
    is_alive: bool,
    auth_deadline: float | None,
    now: Callable[[], float],
) -> float:
    """Compute bounded backoff, capped by remaining ``auth_deadline`` when live."""
    delay = bounded_backoff(base, maximum, failures)
    if is_alive and auth_deadline is not None:
        remaining = auth_deadline - now()
        if remaining > 0:
            return min(delay, remaining)
    return delay


def compute_monitor_delay(
    *,
    is_alive: bool,
    auth_deadline: float | None,
    now: Callable[[], float],
    monitor_interval: float,
    backoff_base: float,
    backoff_max: float,
    teardown_failures: int,
) -> float:
    """Compute the next monitor sleep interval, bounded by ``auth_deadline``."""
    if is_alive and auth_deadline is not None:
        remaining = auth_deadline - now()
        if remaining <= 0 and teardown_failures > 0:
            return bounded_backoff(backoff_base, backoff_max, teardown_failures)
        return min(monitor_interval, max(0.0, remaining))
    return monitor_interval


async def settle_task(task: asyncio.Task[Any]) -> None:
    """Wait until ``task`` finishes, preserving outer cancellation only."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            cancelled = True
    if not task.cancelled():
        task.exception()
    if cancelled:
        raise asyncio.CancelledError


def cancel_tasks(tasks: set[asyncio.Task[Any]]) -> None:
    """Cancel every pending task in ``tasks`` synchronously."""
    for task in list(tasks):
        if not task.done():
            task.cancel()


async def cancel_and_settle_tasks(tasks: set[asyncio.Task[Any]]) -> None:
    """Cancel and settle every retained task in ``tasks``."""
    for task in list(tasks):
        if not task.done():
            task.cancel()
        await settle_task(task)


def retain_probe_task(
    probe_tasks: set[asyncio.Task[Any]],
    task: asyncio.Task[Any],
    *,
    redact: bool,
    log: logging.Logger,
) -> None:
    """Keep ownership of a pending serving-probe task until it settles."""
    probe_tasks.add(task)
    task.add_done_callback(probe_tasks.discard)
    if redact:
        task.add_done_callback(retrieve_outcome("credential relay serving probe", log))
        return

    def _consume(done: asyncio.Task[Any]) -> None:
        if not done.cancelled():
            done.exception()

    task.add_done_callback(_consume)


async def sleep_interruptible(
    sleep: Callable[[float], Awaitable[None]],
    wake: asyncio.Event,
    delay: float,
) -> bool:
    """Sleep ``delay`` seconds unless ``wake`` is signaled first."""
    if wake.is_set():
        wake.clear()
        return True

    async def _run_sleep() -> None:
        await sleep(delay)

    sleep_task = asyncio.create_task(_run_sleep())
    wake_task = asyncio.create_task(wake.wait())
    try:
        done, _ = await asyncio.wait(
            {sleep_task, wake_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        for pending in (sleep_task, wake_task):
            if not pending.done():
                pending.cancel()
            await settle_task(pending)
    if wake_task in done:
        wake.clear()
        return True
    return False


async def run_bounded_serving_probe(
    probe: Callable[[], Awaitable[bool]],
    *,
    deadline: float | None,
    now: Callable[[], float],
    sleep: Callable[[float], Awaitable[None]],
    wake: asyncio.Event | None,
    still_current: Callable[[], bool],
    on_expired: Callable[[], Awaitable[None]],
    retain: Callable[[asyncio.Task[Any]], None],
    redact: bool,
    detail: Callable[[object], str],
    log: logging.Logger,
) -> str | None:
    """Run ``probe``, cancelling it on forward replacement or at ``deadline``."""
    if not still_current():
        return None
    if deadline is not None and deadline - now() <= 0:
        await on_expired()
        return "preflight authorization expired"

    async def _invoke_probe() -> bool:
        return await probe()

    probe_task: asyncio.Task[bool] = asyncio.create_task(
        redacted_body(redact, "credential relay serving probe", _invoke_probe),
    )
    retain(probe_task)
    try:
        while True:
            if not still_current():
                if not probe_task.done():
                    probe_task.cancel()
                return None
            remaining: float | None = None
            if deadline is not None:
                remaining = deadline - now()
                if remaining <= 0:
                    if not probe_task.done():
                        probe_task.cancel()
                    await on_expired()
                    return "preflight authorization expired"

            waiters: set[asyncio.Task[Any]] = {probe_task}
            timer: asyncio.Task[None] | None = None
            wake_task: asyncio.Task[bool] | None = None
            if remaining is not None:
                timer_delay = remaining

                async def _run_timer(delay: float = timer_delay) -> None:
                    await sleep(delay)

                timer = asyncio.create_task(_run_timer())
                waiters.add(timer)
            if wake is not None:
                if wake.is_set():
                    wake.clear()
                    if not still_current():
                        if not probe_task.done():
                            probe_task.cancel()
                        return None
                wake_task = asyncio.create_task(wake.wait())
                waiters.add(wake_task)
            try:
                done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for pending in (timer, wake_task):
                    if pending is not None:
                        if not pending.done():
                            pending.cancel()
                        await settle_task(pending)
            if wake is not None and wake_task is not None and wake_task in done:
                wake.clear()
                if not still_current():
                    if not probe_task.done():
                        probe_task.cancel()
                    return None
                continue
            if probe_task in done:
                if not still_current():
                    return None
                try:
                    ok = await redacted_call(redact, "credential relay serving probe", probe_task)
                    return None if ok else "serving probe failed"
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("Credential relay serving probe failed: %s", detail(exc))
                    return "serving probe raised"
            if remaining is not None and deadline is not None:
                remaining_after = deadline - now()
                if remaining_after <= 0 or remaining_after >= remaining:
                    if not probe_task.done():
                        probe_task.cancel()
                    if not still_current():
                        return None
                    await on_expired()
                    return "preflight authorization expired"
    except asyncio.CancelledError:
        if not probe_task.done():
            probe_task.cancel()
        raise
