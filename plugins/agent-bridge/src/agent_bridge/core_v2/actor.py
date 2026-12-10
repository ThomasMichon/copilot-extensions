"""Per-session four-state actor and simplified internal session engine (core_v2).

Replaces the 15-mixin shared-state ``SessionManager`` core with one
``SessionActor`` per logical session and four states (``IDLE``, ``RUNNING``,
``DISCONNECTED``, ``STOPPED``). Anti-retry protection uses caller-supplied
``dedup_key`` values through ``AsyncOperationCoordinator``, distinct prompts
queue FIFO, and SSH drops or bridge restarts recover through
``RegistrationReconciler`` reading Copilot Driver target registration files.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import secrets
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from .actor_types import (
    DriverFactory as DriverFactory,
    SessionDriver as SessionDriver,
    SessionSnapshot as SessionSnapshot,
    SessionState as SessionState,
    SessionStoppedError as SessionStoppedError,
    _QueuedPrompt,
    cancel_and_drain,
    close_driver_or_connected,
)
from .operations import (
    AsyncOperationCoordinator,
    OperationStatus,
)
from .reconciler import (
    ConnectedHost,
    ReconcileOutcome,
    RegistrationReconciler,
    SessionHostTarget,
)
from .transports import (
    HostRegistration,
    TransportUnavailableError,
    VenueTransport,
    select_registration,
)


class SessionActor:
    """Single-owner async actor for one logical agent-bridge session."""

    def __init__(
        self,
        *,
        session_id: str,
        transport: VenueTransport,
        coordinator: AsyncOperationCoordinator,
        reconciler: RegistrationReconciler,
        driver_factory: DriverFactory,
        secret_hex: str,
        launch_id: str | None = None,
        last_acked: int = 0,
        initial_state: SessionState = SessionState.STOPPED,
        reconnect_initial_backoff_s: float = 0.5,
        reconnect_max_backoff_s: float = 15.0,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        on_reconnected: Callable[[str], None] | None = None,
    ) -> None:
        if not secret_hex or not secret_hex.strip():
            raise ValueError("secret_hex must be a non-empty caller-owned credential")
        self.session_id = session_id
        self._transport = transport
        self._coordinator = coordinator
        self._reconciler = reconciler
        self._driver_factory = driver_factory
        self._secret_hex = secret_hex
        self._launch_id = launch_id
        self._last_acked = last_acked
        self._reconnect_initial_backoff_s = reconnect_initial_backoff_s
        self._reconnect_max_backoff_s = reconnect_max_backoff_s
        self._sleep_fn = sleep_fn
        self._on_reconnected = on_reconnected

        self._state: SessionState = (
            SessionState.DISCONNECTED
            if initial_state in (SessionState.IDLE, SessionState.RUNNING, SessionState.DISCONNECTED)
            else SessionState.STOPPED
        )
        self._connected: ConnectedHost | None = None
        self._driver: SessionDriver | None = None
        self._registration: HostRegistration | None = None
        self._last_error: str | None = None
        self._queue: deque[_QueuedPrompt] = deque()
        self._next_submit_seq = 0
        self._pending_admissions: dict[int, str | None] = {}
        self._admit_event = asyncio.Event()
        self._keyed_submits: set[asyncio.Task[Any]] = set()
        self._pending_stop_tasks: set[asyncio.Task[Any]] = set()
        self._in_flight_launch: asyncio.Future[None] | None = None
        self._drain_task: asyncio.Task[None] | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._ensure_lock = asyncio.Lock()
        self._stop_lock = asyncio.Lock()
        self._stop_generation = 0
        self._active_stops = 0
        self._detach_generation = 0
        self._active_detaches = 0
        self._confirmed_stopped = False
        self._closing = False

    @property
    def _stopping(self) -> bool:
        return self._active_stops > 0

    @property
    def driver(self) -> SessionDriver | None:
        return self._driver

    def has_pending_work(self) -> bool:
        """True when a turn is running, queued in memory, or mid-admission."""
        return (
            self._state is SessionState.RUNNING
            or bool(self._queue)
            or bool(self._pending_admissions)
        )

    def snapshot(self) -> SessionSnapshot:
        """Return an immutable snapshot of current session state."""
        last_acked = self._driver.last_acked if self._driver is not None else self._last_acked
        return SessionSnapshot(
            session_id=self.session_id,
            venue_id=self._transport.venue_id,
            state=self._state,
            launch_id=self._launch_id,
            last_acked=last_acked,
            queued_prompts=len(self._queue),
            last_error=self._last_error,
        )

    def _target(self) -> SessionHostTarget:
        last_acked = self._driver.last_acked if self._driver is not None else self._last_acked
        return SessionHostTarget(
            session_id=self.session_id,
            secret_hex=self._secret_hex,
            launch_id=self._launch_id,
            last_acked=last_acked,
        )

    def _bind_connected(self, connected: ConnectedHost) -> None:
        self._connected = connected
        self._registration = connected.registration
        self._launch_id = connected.registration.launch_id
        self._driver = self._driver_factory(connected)
        self._last_error = None
        self._state = SessionState.IDLE
        self._ensure_drain_running()

    async def _close_local_connection(self) -> None:
        driver = self._driver
        connected = self._connected
        if driver is not None:
            self._last_acked = max(self._last_acked, driver.last_acked)
        driver_close = getattr(driver, "close", None) if driver is not None else None
        if callable(driver_close):
            # Retain _driver/_connected if close() raises so a subsequent retry
            # can finish tearing down the ACP client, streams, and tunnel.
            await driver_close()
            if self._driver is driver:
                self._driver = None
            if self._connected is connected:
                self._connected = None
            return
        self._driver = None
        if connected is not None:
            await connected.close()
            if self._connected is connected:
                self._connected = None

    def _ensure_drain_running(self) -> None:
        if self._closing or not self._queue or self._driver is None:
            return
        if self._drain_task is not None and not self._drain_task.done():
            return
        self._drain_task = asyncio.create_task(self._drain_loop())

    def _insert_queued(self, item: _QueuedPrompt) -> None:
        if not self._queue or self._queue[-1].seq <= item.seq:
            self._queue.append(item)
            return
        ordered = sorted((*self._queue, item), key=lambda q: q.seq)
        self._queue = deque(ordered)

    def _finish_admission(self, seq: int) -> None:
        if seq in self._pending_admissions:
            self._pending_admissions.pop(seq, None)
            self._admit_event.set()

    def _claim_key_admission_seq(self, seq: int, dedup_key: str | None) -> int:
        """Return the earliest pending admission seq for ``dedup_key`` and release duplicates.

        Prevents a duplicate keyed caller that obtained a lower ``seq`` (but lost
        acquisition to a later caller with the same key) from blocking the winner
        in ``_drain_loop``.
        """
        effective_seq = seq
        if dedup_key is not None:
            matching = [s for s, k in self._pending_admissions.items() if k == dedup_key]
            if matching:
                effective_seq = min(min(matching), seq)
                for s in matching:
                    self._pending_admissions.pop(s, None)
                self._admit_event.set()
        self._finish_admission(seq)
        return effective_seq

    async def _drain_loop(self) -> None:
        while not self._closing and self._queue and self._driver is not None:
            head_seq = self._queue[0].seq
            while not self._closing and any(p < head_seq for p in self._pending_admissions):
                self._admit_event.clear()
                if not any(p < head_seq for p in self._pending_admissions):
                    break
                await self._admit_event.wait()
                if not self._queue or self._driver is None:
                    return
                head_seq = self._queue[0].seq
            if self._closing or not self._queue or self._driver is None:
                return

            item = self._queue.popleft()
            if item.future.cancelled():
                continue
            if item.cancelled_check is not None and item.cancelled_check():
                if not item.future.done():
                    item.future.set_result({"stop_reason": "interrupted"})
                continue
            self._state = SessionState.RUNNING
            driver = self._driver
            try:
                result = await driver.run_turn(item.prompt, dedup_key=item.dedup_key)
                self._last_acked = max(self._last_acked, driver.last_acked)
                if not item.future.done():
                    item.future.set_result(result)
                if self._driver is driver and self._state is SessionState.RUNNING:
                    self._state = SessionState.IDLE
            except (TransportUnavailableError, OSError) as exc:
                if not item.future.done():
                    item.future.set_exception(exc)
                if self._driver is driver:
                    await self.on_disconnect(str(exc) or type(exc).__name__)
                    return
                # A replacement driver is already bound; keep draining queued prompts on it.
                continue
            except asyncio.CancelledError:
                if not item.future.done():
                    item.future.cancel()
                raise
            except Exception as exc:
                if self._driver is driver and self._state is SessionState.RUNNING:
                    self._state = SessionState.IDLE
                if not item.future.done():
                    item.future.set_exception(exc)

    async def _cancel_reconnect_task(self) -> None:
        task = self._reconnect_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self._reconnect_task is task:
            self._reconnect_task = None

    async def ensure(self, *, dedup_key: str | None = None, retry_failed: bool = False) -> SessionSnapshot:
        """Ensure a live, connected SessionHost exists for this session.

        Rediscovers any already-running Copilot Driver SessionHost on the target
        via registration files before launching a new one. Concurrent or retried
        calls sharing ``dedup_key`` converge on one execution; replaying an
        already-succeeded key after a bridge restart reconciles the recorded
        Host without blindly launching a duplicate.
        """
        if self._closing:
            raise RuntimeError(f"SessionActor {self.session_id!r} is shutting down")
        if self._stopping or self._active_detaches > 0:
            raise SessionStoppedError(f"Session {self.session_id!r} is stopping")
        admitted_gen = self._stop_generation
        admitted_detach_gen = self._detach_generation

        async def _do_ensure() -> dict[str, Any]:
            snap = await self._ensure_impl(
                admitted_gen=admitted_gen,
                admitted_detach_gen=admitted_detach_gen,
                allow_launch=True,
            )
            return {
                "session_id": snap.session_id,
                "launch_id": snap.launch_id,
                "state": snap.state.value,
            }

        if dedup_key is not None:
            res = await self._coordinator.run(
                scope=f"session:{self.session_id}",
                dedup_key=dedup_key,
                kind="ensure",
                payload={"venue_id": self._transport.venue_id},
                fn=_do_ensure,
                retry_failed=retry_failed,
            )
            if res.record.status is OperationStatus.FAILED:
                raise RuntimeError(res.record.error or "ensure failed")
            if not res.executed:
                if (
                    self._closing
                    or self._stopping
                    or self._active_detaches > 0
                    or self._stop_generation != admitted_gen
                    or self._detach_generation != admitted_detach_gen
                ):
                    raise SessionStoppedError(f"Session {self.session_id!r} stopped during ensure")
                recorded_launch = (res.record.result or {}).get("launch_id")
                if self._launch_id is None and isinstance(recorded_launch, str) and recorded_launch:
                    self._launch_id = recorded_launch
                if self._connected is None:
                    # Replay after a bridge restart (or unresolved prior-process PENDING):
                    # reconcile the surviving Host without blindly launching a duplicate.
                    await self._ensure_impl(
                        admitted_gen=admitted_gen,
                        admitted_detach_gen=admitted_detach_gen,
                        allow_launch=False,
                    )
            return self.snapshot()

        await self._ensure_impl(
            admitted_gen=admitted_gen,
            admitted_detach_gen=admitted_detach_gen,
            allow_launch=True,
        )
        return self.snapshot()

    async def try_reattach(self, *, passive: bool = True) -> SessionSnapshot | None:
        """Passively rediscover and attach an existing live Host without ever launching one."""
        admitted_gen = self._stop_generation
        admitted_detach_gen = self._detach_generation
        async with self._ensure_lock:
            if (
                self._closing
                or self._stopping
                or self._active_detaches > 0
                or self._confirmed_stopped
                or self._stop_generation != admitted_gen
                or self._detach_generation != admitted_detach_gen
            ):
                return None
            if self._connected is not None and self._state in (
                SessionState.IDLE,
                SessionState.RUNNING,
            ):
                return self.snapshot()
            was_reconnecting = (
                self._reconnect_task is not None and not self._reconnect_task.done()
            )
            await self._cancel_reconnect_task()
            if (
                self._closing
                or self._stopping
                or self._active_detaches > 0
                or self._confirmed_stopped
                or self._stop_generation != admitted_gen
                or self._detach_generation != admitted_detach_gen
            ):
                return None
            if self._connected is not None and self._state in (
                SessionState.IDLE,
                SessionState.RUNNING,
            ):
                return self.snapshot()
            reconcile = await self._reconciler.reconcile_once(
                self._target(),
                self._transport,
                passive=passive,
            )
            if (
                self._closing
                or self._stopping
                or self._active_detaches > 0
                or self._stop_generation != admitted_gen
                or self._detach_generation != admitted_detach_gen
            ):
                if reconcile.connected is not None:
                    await reconcile.connected.close()
                return None
            if (
                reconcile.outcome is ReconcileOutcome.RECONNECTED
                and reconcile.connected is not None
            ):
                if self._connected is not None:
                    await reconcile.connected.close()
                    return self.snapshot()
                self._bind_connected(reconcile.connected)
                return self.snapshot()
            if reconcile.outcome is ReconcileOutcome.ABSENT:
                self._state = SessionState.STOPPED
                self._last_error = reconcile.reason
                self._fail_queued(SessionStoppedError("SessionHost is no longer running on target"))
            elif (
                was_reconnecting or reconcile.outcome is ReconcileOutcome.UNREACHABLE
            ) and self._state is not SessionState.STOPPED:
                self._last_error = reconcile.reason or reconcile.outcome.value
                self._reconnect_task = asyncio.create_task(self._reconnect_loop())
            return None

    async def _ensure_impl(
        self,
        *,
        admitted_gen: int,
        admitted_detach_gen: int | None = None,
        allow_launch: bool,
    ) -> SessionSnapshot:
        eff_detach_gen = self._detach_generation if admitted_detach_gen is None else admitted_detach_gen
        async with self._ensure_lock:
            if self._closing:
                raise RuntimeError(f"SessionActor {self.session_id!r} is shutting down")
            if (
                self._stopping
                or self._active_detaches > 0
                or self._stop_generation != admitted_gen
                or self._detach_generation != eff_detach_gen
            ):
                raise SessionStoppedError(f"Session {self.session_id!r} stopped during ensure")
            if self._connected is not None and self._state in (SessionState.IDLE, SessionState.RUNNING):
                return self.snapshot()

            self._confirmed_stopped = False
            await self._cancel_reconnect_task()
            if (
                self._closing
                or self._stopping
                or self._active_detaches > 0
                or self._stop_generation != admitted_gen
                or self._detach_generation != eff_detach_gen
            ):
                raise SessionStoppedError(f"Session {self.session_id!r} stopped during ensure")
            if self._connected is not None and self._state in (SessionState.IDLE, SessionState.RUNNING):
                return self.snapshot()

            reconcile = await self._reconciler.reconcile_once(
                self._target(),
                self._transport,
                passive=False,
            )
            destructive_stop = self._stopping or self._stop_generation != admitted_gen
            detached_mid_flight = self._active_detaches > 0 or self._detach_generation != eff_detach_gen
            if self._closing or destructive_stop or detached_mid_flight:
                if reconcile.connected is not None:
                    await reconcile.connected.close()
                if destructive_stop and not self._closing and reconcile.registration is not None:
                    try:
                        stopped = await self._transport.stop_host(reconcile.registration)
                    except TransportUnavailableError:
                        stopped = False
                    if not stopped:
                        self._registration = reconcile.registration
                        self._launch_id = reconcile.registration.launch_id
                        self._confirmed_stopped = False
                raise SessionStoppedError(f"Session {self.session_id!r} stopped during ensure")
            if reconcile.outcome is ReconcileOutcome.RECONNECTED and reconcile.connected is not None:
                self._bind_connected(reconcile.connected)
                return self.snapshot()
            if reconcile.outcome is ReconcileOutcome.UNREACHABLE:
                self._state = SessionState.DISCONNECTED
                await self.on_disconnect(reconcile.reason or "target-unreachable")
                raise TransportUnavailableError(reconcile.reason or "target-unreachable")
            if reconcile.outcome is ReconcileOutcome.ATTACH_REFUSED:
                self._last_error = reconcile.reason
                self._state = SessionState.DISCONNECTED
                raise RuntimeError(f"SessionHost attach refused: {reconcile.reason}")

            if not allow_launch:
                self._state = SessionState.STOPPED
                self._last_error = reconcile.reason or "registration-not-found"
                self._fail_queued(SessionStoppedError("SessionHost is no longer running on target"))
                return self.snapshot()

            new_launch_id = secrets.token_hex(16)
            self._launch_id = new_launch_id
            self._registration = None
            self._last_acked = 0
            launch_done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._in_flight_launch = launch_done
            try:
                reg = await self._transport.launch(
                    session_id=self.session_id,
                    launch_id=new_launch_id,
                    secret_hex=self._secret_hex,
                )
            finally:
                if self._in_flight_launch is launch_done:
                    self._in_flight_launch = None
                if not launch_done.done():
                    launch_done.set_result(None)
            destructive_stop = self._stopping or self._stop_generation != admitted_gen
            detached_mid_flight = self._active_detaches > 0 or self._detach_generation != eff_detach_gen
            if self._closing or destructive_stop or detached_mid_flight:
                if destructive_stop and not self._closing:
                    try:
                        stopped = await self._transport.stop_host(reg)
                    except TransportUnavailableError:
                        stopped = False
                    if not stopped:
                        self._registration = reg
                        self._launch_id = reg.launch_id
                        self._confirmed_stopped = False
                else:
                    self._registration = reg
                    self._launch_id = reg.launch_id
                raise SessionStoppedError(f"Session {self.session_id!r} stopped during launch")
            self._launch_id = reg.launch_id
            self._registration = reg
            attached = await self._reconciler.reconcile_once(
                self._target(),
                self._transport,
                passive=False,
            )
            destructive_stop = self._stopping or self._stop_generation != admitted_gen
            detached_mid_flight = self._active_detaches > 0 or self._detach_generation != eff_detach_gen
            if self._closing or destructive_stop or detached_mid_flight:
                if attached.connected is not None:
                    await attached.connected.close()
                if destructive_stop and not self._closing:
                    try:
                        stopped = await self._transport.stop_host(reg)
                    except TransportUnavailableError:
                        stopped = False
                    if not stopped:
                        self._registration = reg
                        self._launch_id = reg.launch_id
                        self._confirmed_stopped = False
                raise SessionStoppedError(f"Session {self.session_id!r} stopped during attach")
            if attached.outcome is not ReconcileOutcome.RECONNECTED or attached.connected is None:
                reason = attached.reason or attached.outcome.value
                self._last_error = reason
                self._state = SessionState.DISCONNECTED
                if attached.outcome is ReconcileOutcome.UNREACHABLE:
                    await self.on_disconnect(reason)
                raise TransportUnavailableError(f"Launched SessionHost could not be attached: {reason}")
            self._bind_connected(attached.connected)
            return self.snapshot()

    async def submit(
        self,
        prompt: str,
        *,
        dedup_key: str | None = None,
        retry_failed: bool = False,
        cancelled_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Submit a prompt to the session's FIFO queue, deduplicating matching keys."""
        if self._closing:
            raise RuntimeError(f"SessionActor {self.session_id!r} is shutting down")
        if not prompt or not prompt.strip():
            raise ValueError("prompt must be a non-empty string")
        if self._stopping or self._state is SessionState.STOPPED:
            raise SessionStoppedError(f"Session {self.session_id!r} is stopped")
        admitted_gen = self._stop_generation
        seq = self._next_submit_seq
        self._next_submit_seq += 1
        self._pending_admissions[seq] = dedup_key

        async def _enqueue_and_wait() -> dict[str, Any]:
            if cancelled_check is not None and cancelled_check():
                self._finish_admission(seq)
                return {"stop_reason": "interrupted"}
            if (
                self._closing
                or self._stopping
                or self._state is SessionState.STOPPED
                or self._stop_generation != admitted_gen
            ):
                self._finish_admission(seq)
                raise SessionStoppedError(f"Session {self.session_id!r} is stopped")
            if (
                self._connected is None
                and self._state is SessionState.DISCONNECTED
                and (self._reconnect_task is None or self._reconnect_task.done())
            ):
                try:
                    await self._ensure_impl(admitted_gen=admitted_gen, allow_launch=True)
                except BaseException:
                    self._finish_admission(seq)
                    raise
                if (
                    self._closing
                    or self._stopping
                    or self.snapshot().state is SessionState.STOPPED
                    or self._stop_generation != admitted_gen
                ):
                    self._finish_admission(seq)
                    raise SessionStoppedError(f"Session {self.session_id!r} is stopped")
            if cancelled_check is not None and cancelled_check():
                self._finish_admission(seq)
                return {"stop_reason": "interrupted"}
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[dict[str, Any]] = loop.create_future()
            effective_seq = self._claim_key_admission_seq(seq, dedup_key)
            self._insert_queued(
                _QueuedPrompt(effective_seq, prompt, dedup_key, fut, cancelled_check)
            )
            self._ensure_drain_running()
            return await fut

        if dedup_key is not None:

            async def _run_keyed() -> dict[str, Any]:
                try:
                    res = await self._coordinator.run(
                        scope=f"session:{self.session_id}",
                        dedup_key=dedup_key,
                        kind="submit",
                        payload={"prompt": prompt},
                        fn=_enqueue_and_wait,
                        retry_failed=retry_failed,
                    )
                    if res.record.status is OperationStatus.FAILED:
                        raise RuntimeError(res.record.error or "submit failed")
                    if res.record.status is OperationStatus.PENDING:
                        return {"status": "pending", "dedup_key": dedup_key}
                    return dict(res.record.result or {})
                finally:
                    self._finish_admission(seq)

            submit_task: asyncio.Task[dict[str, Any]] = asyncio.create_task(_run_keyed())
            self._keyed_submits.add(submit_task)
            submit_task.add_done_callback(self._keyed_submits.discard)
            return await asyncio.shield(submit_task)

        try:
            return await _enqueue_and_wait()
        finally:
            self._finish_admission(seq)

    async def interrupt(self, *, force: bool = False) -> None:
        """Drop cancelled queued items and forward an interrupt to a running or adopted turn."""
        if self._queue:
            kept: deque[_QueuedPrompt] = deque()
            while self._queue:
                item = self._queue.popleft()
                if item.cancelled_check is not None and item.cancelled_check():
                    if not item.future.done():
                        item.future.set_result({"stop_reason": "interrupted"})
                else:
                    kept.append(item)
            self._queue = kept
        driver = self._driver
        if driver is not None and (self._state is SessionState.RUNNING or force):
            if force and "force" in inspect.signature(driver.interrupt).parameters:
                await driver.interrupt(force=True)  # type: ignore[call-arg]
            else:
                await driver.interrupt()

    async def on_child_exit(self, exit_code: int) -> None:
        """Handle a reported Host child exit by closing the dead driver and transitioning STOPPED."""
        if self._closing:
            return
        async with self._stop_lock:
            await self._cancel_reconnect_task()
            self._last_error = f"child-exited:{exit_code}"
            self._state = SessionState.STOPPED
            self._confirmed_stopped = True
            self._fail_queued(
                SessionStoppedError(
                    f"Session {self.session_id!r} child exited (code={exit_code})"
                )
            )
            with contextlib.suppress(Exception):
                await self._close_local_connection()

    async def on_disconnect(self, reason: str | None = None) -> None:
        """Handle transport/SSH loss without stopping the remote SessionHost.

        Closes the broken local tunnel, transitions to ``DISCONNECTED``, and
        starts a single coalesced background ``RegistrationReconciler`` loop.
        """
        if self._closing or self._stopping or self._state is SessionState.STOPPED:
            return
        self._last_error = reason
        self._state = SessionState.DISCONNECTED
        await self._close_local_connection()
        if self._reconnect_task is None or self._reconnect_task.done():
            self._reconnect_task = asyncio.create_task(self._reconnect_loop())

    def _reconnect_aborted(self, gen: int) -> bool:
        return (
            self._closing
            or self._stopping
            or self._state is SessionState.STOPPED
            or self._stop_generation != gen
        )

    async def _reconnect_loop(self) -> None:
        gen = self._stop_generation
        backoff = self._reconnect_initial_backoff_s
        while not self._reconnect_aborted(gen):
            result = await self._reconciler.wait_and_reconnect(
                self._target(),
                self._transport,
                initial_backoff_s=backoff,
                max_backoff_s=self._reconnect_max_backoff_s,
                passive=True,
                sleep_fn=self._sleep_fn,
            )
            if self._reconnect_aborted(gen):
                if result.connected is not None:
                    await result.connected.close()
                return
            if result.outcome is ReconcileOutcome.RECONNECTED and result.connected is not None:
                if self._connected is not None:
                    await result.connected.close()
                    return
                driver = self._driver_factory(result.connected)
                connect_fn = getattr(driver, "connect", None)
                if callable(connect_fn):
                    try:
                        if "adopt" in inspect.signature(connect_fn).parameters:
                            await connect_fn(adopt=True)
                        else:
                            await connect_fn()
                    except Exception as exc:
                        self._last_error = f"adopt-failed:{exc}"
                        await close_driver_or_connected(driver, result.connected)
                        backoff = min(backoff * 2.0, self._reconnect_max_backoff_s)
                        await self._sleep_fn(backoff)
                        continue
                if self._reconnect_aborted(gen) or self._connected is not None:
                    await close_driver_or_connected(driver, result.connected)
                    return
                self._connected = result.connected
                self._registration = result.connected.registration
                self._launch_id = result.connected.registration.launch_id
                self._driver = driver
                self._last_error = None
                self._confirmed_stopped = False
                self._state = SessionState.IDLE
                self._ensure_drain_running()
                if self._on_reconnected is not None:
                    with contextlib.suppress(Exception):
                        self._on_reconnected(self.session_id)
                return
            if result.outcome is ReconcileOutcome.ABSENT:
                self._state = SessionState.STOPPED
                self._last_error = result.reason
                self._fail_queued(SessionStoppedError("SessionHost is no longer running on target"))
                return
            self._last_error = result.reason or result.outcome.value
            return

    def _fail_queued(self, exc: Exception) -> None:
        while self._queue:
            item = self._queue.popleft()
            if not item.future.done():
                item.future.set_exception(exc)

    async def stop(self, *, dedup_key: str | None = None, retry_failed: bool = False) -> SessionSnapshot:
        """Idempotently stop the SessionHost and transition to ``STOPPED``.

        If the remote transport is unavailable while stopping, Host identity is
        retained and ``TransportUnavailableError`` is raised so a subsequent
        call (or keyed retry with ``retry_failed=True``) can finish stopping it.
        """
        if self._closing:
            raise RuntimeError(f"SessionActor {self.session_id!r} is shutting down")

        async def _do_stop() -> dict[str, Any]:
            snap = await self._stop_impl()
            return {"session_id": snap.session_id, "state": snap.state.value}

        if dedup_key is not None:
            res = await self._coordinator.run(
                scope=f"session:{self.session_id}",
                dedup_key=dedup_key,
                kind="stop",
                payload={},
                fn=_do_stop,
                retry_failed=retry_failed,
            )
            if res.record.status is OperationStatus.FAILED:
                raise RuntimeError(res.record.error or "stop failed")
            if not res.executed and res.record.status is OperationStatus.PENDING:
                # Coalesce prior-process PENDING stop recovery under _stop_lock in a tracked
                # task so shutdown cancels/drains it before closing SQLite, and re-check
                # durable status before terminating so a stale concurrent retry cannot stop
                # a replacement Host launched after the first retry completed.
                async def _recover_pending_stop() -> SessionSnapshot:
                    async with self._stop_lock:
                        if self._closing:
                            raise RuntimeError(f"SessionActor {self.session_id!r} is shutting down")
                        fresh = await self._coordinator._run_store(
                            self._coordinator._store.get,
                            scope=f"session:{self.session_id}",
                            dedup_key=dedup_key,
                        )
                        if fresh is not None and fresh.status is OperationStatus.SUCCEEDED:
                            return self.snapshot()
                        self._active_stops += 1
                        try:
                            self._stop_generation += 1
                            self._state = SessionState.STOPPED
                            snap = await self._stop_locked()
                            if self._closing:
                                raise RuntimeError(f"SessionActor {self.session_id!r} is shutting down")
                            await self._coordinator._run_store(
                                self._coordinator._store.complete,
                                scope=f"session:{self.session_id}",
                                dedup_key=dedup_key,
                                result={"session_id": snap.session_id, "state": snap.state.value},
                            )
                            return snap
                        finally:
                            self._active_stops -= 1

                recovery_task: asyncio.Task[SessionSnapshot] = asyncio.create_task(_recover_pending_stop())
                self._pending_stop_tasks.add(recovery_task)
                recovery_task.add_done_callback(self._pending_stop_tasks.discard)
                return await recovery_task
            return self.snapshot()

        return await self._stop_impl()

    async def detach(self, *, cancel_turn: bool = False) -> SessionSnapshot:
        """Detach locally and transition to ``STOPPED`` without reaping the Host.

        Increments ``_detach_generation`` rather than ``_stop_generation`` so an
        in-flight ``ensure()`` closes only its local connection without calling
        ``stop_host()``. The actor remains reusable for later resume/reattach.
        """
        if self._closing:
            raise RuntimeError(f"SessionActor {self.session_id!r} is shutting down")
        self._active_detaches += 1
        self._detach_generation += 1
        try:
            async with self._stop_lock:
                await self._cancel_reconnect_task()
                if cancel_turn and self._driver is not None and self._state is SessionState.RUNNING:
                    with contextlib.suppress(Exception):
                        await self._driver.interrupt()
                if self._drain_task is not None and not self._drain_task.done():
                    self._drain_task.cancel()
                    await asyncio.gather(self._drain_task, return_exceptions=True)
                self._drain_task = None
                self._fail_queued(SessionStoppedError(f"Session {self.session_id!r} stopped"))
                await self._close_local_connection()
                self._state = SessionState.STOPPED
                self._confirmed_stopped = False
                return self.snapshot()
        finally:
            self._active_detaches -= 1

    async def stop_if_idle(
        self,
        *,
        dedup_key: str | None = None,
        retry_failed: bool = False,
        extra_busy_check: Callable[[], bool] | None = None,
    ) -> SessionSnapshot:
        """Atomically verify no running, queued, or pending work exists, then stop.

        Checks busy state synchronously before latching ``_active_stops`` so
        neither a concurrent ``submit()`` nor a keyed stop yield can slip a
        prompt between the idle check and teardown.
        """
        if self._closing:
            raise RuntimeError(f"SessionActor {self.session_id!r} is shutting down")
        if self.has_pending_work() or (extra_busy_check is not None and extra_busy_check()):
            from agent_bridge.session_manager import SessionBusyError

            raise SessionBusyError(self.session_id, [])

        # Hold the stop admission fence synchronously before any await so no
        # new submit() can be admitted while acquiring the stop key or lock.
        self._active_stops += 1
        try:
            if dedup_key is not None:

                async def _do_conditional_stop() -> dict[str, Any]:
                    self._stop_generation += 1
                    self._state = SessionState.STOPPED
                    async with self._stop_lock:
                        snap = await self._stop_locked()
                    return {"session_id": snap.session_id, "state": snap.state.value}

                res = await self._coordinator.run(
                    scope=f"session:{self.session_id}",
                    dedup_key=dedup_key,
                    kind="stop",
                    payload={},
                    fn=_do_conditional_stop,
                    retry_failed=retry_failed,
                )
                if res.record.status is OperationStatus.FAILED:
                    raise RuntimeError(res.record.error or "stop failed")
                if not res.executed and res.record.status is OperationStatus.PENDING:
                    async with self._stop_lock:
                        fresh = await self._coordinator._run_store(
                            self._coordinator._store.get,
                            scope=f"session:{self.session_id}",
                            dedup_key=dedup_key,
                        )
                        if fresh is not None and fresh.status is OperationStatus.SUCCEEDED:
                            return self.snapshot()
                        self._stop_generation += 1
                        self._state = SessionState.STOPPED
                        snap = await self._stop_locked()
                        await self._coordinator._run_store(
                            self._coordinator._store.complete,
                            scope=f"session:{self.session_id}",
                            dedup_key=dedup_key,
                            result={"session_id": snap.session_id, "state": snap.state.value},
                        )
                        return snap
                return self.snapshot()

            self._stop_generation += 1
            self._state = SessionState.STOPPED
            async with self._stop_lock:
                return await self._stop_locked()
        finally:
            self._active_stops -= 1

    async def _stop_impl(self) -> SessionSnapshot:
        self._active_stops += 1
        self._stop_generation += 1
        self._state = SessionState.STOPPED
        try:
            async with self._stop_lock:
                return await self._stop_locked()
        finally:
            self._active_stops -= 1

    async def _stop_locked(self) -> SessionSnapshot:
        await self._cancel_reconnect_task()
        if self._drain_task is not None and not self._drain_task.done():
            self._drain_task.cancel()
            await asyncio.gather(self._drain_task, return_exceptions=True)
        self._drain_task = None
        self._fail_queued(SessionStoppedError(f"Session {self.session_id!r} stopped"))

        if self._in_flight_launch is not None:
            # Wait for any in-flight transport.launch() RPC to settle before inspecting
            # registrations so a delayed launch that registers a Host and loses its reply
            # is still discovered and terminated before stop reports success.
            await asyncio.shield(self._in_flight_launch)

        reg = self._registration
        await self._close_local_connection()
        if reg is None and (
            self._launch_id is not None or self._ensure_lock.locked() or not self._confirmed_stopped
        ):
            # Rediscover any live registration for this session (including restored actors
            # without a cached registration or launch_id, or stops racing an ensure attach).
            regs = await self._transport.list_registrations(self.session_id)
            reg = select_registration(
                regs,
                session_id=self.session_id,
                preferred_launch_id=self._launch_id,
            )
        if reg is not None:
            # Retain Host identity and raise TransportUnavailableError if stop_host() fails
            # or returns False so callers can retry termination once the Host can be stopped.
            stopped = await self._transport.stop_host(reg)
            if not stopped:
                self._registration = reg
                self._launch_id = reg.launch_id
                self._confirmed_stopped = False
                raise TransportUnavailableError(f"SessionHost stop was not confirmed for launch {reg.launch_id}")
        self._registration = None
        self._launch_id = None
        self._last_error = None
        self._confirmed_stopped = not self._ensure_lock.locked()
        return self.snapshot()

    async def shutdown(self) -> None:
        """Close local tasks and tunnels without stopping the remote SessionHost."""
        self._closing = True
        self._stop_generation += 1
        await self._cancel_reconnect_task()
        await cancel_and_drain(self._keyed_submits)
        await cancel_and_drain(self._pending_stop_tasks)
        if self._drain_task is not None and not self._drain_task.done():
            self._drain_task.cancel()
            await asyncio.gather(self._drain_task, return_exceptions=True)
        self._drain_task = None
        self._fail_queued(RuntimeError(f"SessionActor {self.session_id!r} shut down"))
        await self._close_local_connection()


from .engine import SessionEngine as SessionEngine  # noqa: E402
