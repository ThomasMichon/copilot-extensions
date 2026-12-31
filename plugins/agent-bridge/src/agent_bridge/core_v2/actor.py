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

from agent_bridge.committed_cleanup import run_held

from .actor_lifecycle import _SessionActorLifecycleMixin, _UnsentPreparation
from .actor_types import (
    DriverFactory as DriverFactory,
    SessionDriver as SessionDriver,
    SessionSnapshot as SessionSnapshot,
    SessionState as SessionState,
    SessionStoppedError as SessionStoppedError,
    _QueuedPrompt,
    invoke_driver_interrupt,
    invoke_driver_turn,
)
from .operations import (
    AsyncOperationCoordinator,
    OperationStatus,
)
from .reconciler import (
    ConnectedHost,
    ReconcileOutcome,
    ReconcileResult,
    RegistrationReconciler,
    SessionHostTarget,
)
from .transports import (
    HostRegistration,
    LaunchOriginUnconfirmed,
    LocalLaunchNotStarted,
    TransportUnavailableError,
    VenueTransport,
)


class SessionActor(_SessionActorLifecycleMixin):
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
        self._launch_snapshot_base: tuple[str | None, int] | None = None
        self._drain_task: asyncio.Task[None] | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._reconnect_probe: asyncio.Task[ReconcileResult] | None = None
        self._paused_reconnect_probe: asyncio.Task[ReconcileResult] | None = None
        self._unclosed_reconnects: dict[int, tuple[ConnectedHost, SessionDriver | None]] = {}
        self._ensure_lock = asyncio.Lock()
        self._stop_lock = asyncio.Lock()
        self._stop_generation = 0
        self._active_stops = 0
        self._pending_exact_stops = 0
        self._detach_generation = 0
        self._active_detaches = 0
        self._active_ensures = 0
        self._stop_settled_event = asyncio.Event()
        self._stop_settled_event.set()
        self._confirmed_stopped = False
        self._preserve_end_ownership = False
        self._end_retirement_held = False
        self._verified_launch_birth: HostRegistration | None = None
        self._remember_launch_birth: Callable[[HostRegistration], Awaitable[HostRegistration | None]] | None = None
        self._record_launch_origin: Callable[[str], Awaitable[bool]] | None = None
        self._discard_launch_origin: Callable[[str], Awaitable[bool]] | None = None
        self._on_passive_retry: Callable[[], None] | None = None
        self._admission_gated_retry = False
        self._passive_cleanup_active = False
        self._end_retirement_released = asyncio.Event()
        self._end_retirement_released.set()
        self._end_local_teardown_receipt: tuple[str, str, str | None] | None = None
        self._unsent_preparations: dict[tuple[str, str], _UnsentPreparation] = {}
        self._reattached_host = False
        self._last_reattach_absent = False
        self._closing = False

    @property
    def _stopping(self) -> bool:
        return self._active_stops > 0

    @property
    def is_stopping(self) -> bool:
        return self._stopping or self._pending_exact_stops > 0 or self._active_detaches > 0

    @property
    def is_starting(self) -> bool:
        return self._active_ensures > 0

    @property
    def awaiting_passive_retry(self) -> bool:
        return self._admission_gated_retry and (self._state is SessionState.DISCONNECTED or self._passive_cleanup_active)

    async def wait_stop_settled(self) -> None:
        while self.is_stopping:
            await self._stop_settled_event.wait()

    @property
    def driver(self) -> SessionDriver | None:
        return self._driver

    @property
    def reattached_host(self) -> bool:
        return self._reattached_host

    @property
    def last_reattach_absent(self) -> bool:
        return self._last_reattach_absent

    def has_pending_work(self) -> bool:
        """True when a turn is running, queued in memory, or mid-admission."""
        return (
            self._state is SessionState.RUNNING
            or bool(self._queue)
            or bool(self._pending_admissions)
        )

    def set_end_retirement_hold(self, held: bool) -> None:
        was_held = self._end_retirement_held
        self._end_retirement_held = held
        if held:
            self._end_retirement_released.clear()
            self._admit_event.set()
        else:
            self._end_retirement_released.set()
            if was_held:
                self._ensure_drain_running()

    async def pause_reconnect_for_end(self) -> None:
        """Park the worker and settle any attach attempt before persisting a hold."""
        self.set_end_retirement_hold(True)
        if (probe := self._reconnect_probe) is not None and not probe.done():
            self._paused_reconnect_probe = probe
            probe.cancel()
            await asyncio.gather(probe, return_exceptions=True)

    def snapshot(self) -> SessionSnapshot:
        """Return an immutable snapshot of current session state."""
        last_acked = self._driver.last_acked if self._driver is not None else self._last_acked
        launch_id, last_acked = self._launch_snapshot_base or (self._launch_id, last_acked)
        return SessionSnapshot(
            session_id=self.session_id,
            venue_id=self._transport.venue_id,
            state=self._state,
            launch_id=launch_id,
            last_acked=last_acked,
            queued_prompts=len(self._queue),
            last_error=self._last_error,
            stopping=self.is_stopping,
            starting=(not self.is_stopping and self.is_starting),
        )

    def _target(self) -> SessionHostTarget:
        last_acked = self._driver.last_acked if self._driver is not None else self._last_acked
        return SessionHostTarget(
            session_id=self.session_id,
            secret_hex=self._secret_hex,
            launch_id=self._launch_id,
            last_acked=last_acked,
        )

    def _bind_connected(
        self, connected: ConnectedHost, *, birth: HostRegistration | None = None,
        reattached: bool = False, admission_gated: bool = False,
    ) -> None:
        self._preserve_end_ownership = False
        self._connected = connected
        self._registration = connected.registration
        self._launch_id = connected.registration.launch_id
        self._reattached_host = reattached
        self._admission_gated_retry = admission_gated
        self._last_reattach_absent = False
        self._driver = self._driver_factory(connected)
        self._last_error = None
        self._state = SessionState.IDLE
        if birth is not None:
            self._verified_launch_birth = birth
        self._ensure_drain_running()

    async def _retain_reconciled_birth(self, connected: ConnectedHost | None) -> HostRegistration | None:
        if connected is None or self._remember_launch_birth is None:
            return None
        try:
            return await self._remember_launch_birth(connected.registration)
        except BaseException:
            await run_held(lambda: self._close_reconnect_result(connected), "reattach-birth-custody")
            raise

    async def _close_local_connection(self) -> None:
        for orphan, driver in tuple(self._unclosed_reconnects.values()):
            await self._close_reconnect_result(orphan, driver)
        driver = self._driver
        connected = self._connected
        self._reattached_host = False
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
        if self._queue_dispatch_blocked() or not self._queue or self._driver is None:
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

    def _queue_dispatch_blocked(self) -> bool:
        return (
            self._closing or self._stopping or self._end_retirement_held
            or self._state is SessionState.STOPPED
        )

    async def _drain_loop(self) -> None:
        while not self._queue_dispatch_blocked() and self._queue and self._driver is not None:
            head_seq = self._queue[0].seq
            while not self._queue_dispatch_blocked() and any(p < head_seq for p in self._pending_admissions):
                self._admit_event.clear()
                if not any(p < head_seq for p in self._pending_admissions):
                    break
                await self._admit_event.wait()
                if not self._queue or self._driver is None:
                    return
                head_seq = self._queue[0].seq
            if self._queue_dispatch_blocked() or not self._queue or self._driver is None:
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
                result = await invoke_driver_turn(driver, item)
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

    async def ensure(
        self, *, dedup_key: str | None = None, retry_failed: bool = False, background_drain: bool = False,
    ) -> SessionSnapshot:
        """Ensure a live, connected SessionHost exists, rediscovering survivors first."""
        if self._closing:
            raise RuntimeError(f"SessionActor {self.session_id!r} is shutting down")
        if self._stopping or self._active_detaches > 0 or self._end_retirement_held:
            raise SessionStoppedError(f"Session {self.session_id!r} is stopping")
        admitted_gen = self._stop_generation
        admitted_detach_gen = self._detach_generation

        async def _do_ensure() -> dict[str, Any]:
            snap = await self._ensure_impl(
                admitted_gen=admitted_gen,
                admitted_detach_gen=admitted_detach_gen,
                allow_launch=True,
                background_drain=background_drain,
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
                        background_drain=background_drain,
                    )
            return self.snapshot()

        await self._ensure_impl(
            admitted_gen=admitted_gen,
            admitted_detach_gen=admitted_detach_gen,
            allow_launch=True,
            background_drain=background_drain,
        )
        return self.snapshot()

    async def try_reattach(self, *, passive: bool = True, background_retry: bool = True) -> SessionSnapshot | None:
        """Passively rediscover and attach an existing live Host without ever launching one."""
        admitted_gen = self._stop_generation
        admitted_detach_gen = self._detach_generation
        async with self._ensure_lock:
            self._last_reattach_absent = False
            if (
                self._closing
                or self._stopping
                or self._end_retirement_held
                or self._active_detaches > 0
                or self._passive_cleanup_active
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
                or self._end_retirement_held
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
            if self._admission_gated_retry and (self._connected is not None or self._driver is not None):
                await self._close_local_connection()
            reconcile = await self._reconciler.reconcile_once(
                self._target(),
                self._transport,
                passive=passive,
            )
            birth = await self._retain_reconciled_birth(reconcile.connected)
            if (
                self._closing
                or self._stopping
                or self._end_retirement_held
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
                self._bind_connected(
                    reconcile.connected, birth=birth, reattached=True, admission_gated=not background_retry,
                )
                return self.snapshot()
            if reconcile.outcome is ReconcileOutcome.ABSENT:
                self._last_reattach_absent = True
                self._state = SessionState.STOPPED
                self._last_error = reconcile.reason
                self._fail_queued(SessionStoppedError("SessionHost is no longer running on target"))
            elif (
                was_reconnecting or reconcile.outcome is ReconcileOutcome.UNREACHABLE
            ) and self._state is not SessionState.STOPPED:
                self._last_error = reconcile.reason or reconcile.outcome.value
                if background_retry:
                    self._reconnect_task = asyncio.create_task(self._reconnect_loop())
            return None

    async def _ensure_impl(
        self,
        *,
        admitted_gen: int,
        admitted_detach_gen: int | None = None,
        allow_launch: bool,
        background_drain: bool = False,
    ) -> SessionSnapshot:
        eff_detach_gen = self._detach_generation if admitted_detach_gen is None else admitted_detach_gen
        self._active_ensures += 1
        try:
            return await self._ensure_locked(
                admitted_gen=admitted_gen,
                eff_detach_gen=eff_detach_gen,
                allow_launch=allow_launch,
                background_drain=background_drain,
            )
        finally:
            self._active_ensures -= 1

    async def _ensure_locked(
        self,
        *,
        admitted_gen: int,
        eff_detach_gen: int,
        allow_launch: bool,
        background_drain: bool,
    ) -> SessionSnapshot:
        async with self._ensure_lock:
            if self._closing:
                raise RuntimeError(f"SessionActor {self.session_id!r} is shutting down")
            if background_drain and self.awaiting_passive_retry:
                raise TransportUnavailableError("session-awaiting-passive-reattach")
            if (
                self._stopping
                or self._end_retirement_held
                or self._active_detaches > 0
                or self._stop_generation != admitted_gen
                or self._detach_generation != eff_detach_gen
            ):
                raise SessionStoppedError(f"Session {self.session_id!r} stopped during ensure")
            if self._connected is not None and self._state in (SessionState.IDLE, SessionState.RUNNING):
                return self.snapshot()

            self._confirmed_stopped = False
            self._last_reattach_absent = False
            await self._cancel_reconnect_task()
            if background_drain and self.awaiting_passive_retry:
                raise TransportUnavailableError("session-awaiting-passive-reattach")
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
            birth = await self._retain_reconciled_birth(reconcile.connected)
            destructive_stop = self._stopping or self._stop_generation != admitted_gen
            detached_mid_flight = self._active_detaches > 0 or self._detach_generation != eff_detach_gen
            if self._closing or self._end_retirement_held or destructive_stop or detached_mid_flight:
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
                self._bind_connected(reconcile.connected, birth=birth, reattached=True)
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
            previous_launch = self._launch_id, self._registration, self._last_acked
            # A concurrent detach can publish a snapshot while the exec outcome is still being settled.
            self._launch_snapshot_base = self._launch_id, self._last_acked
            launch_done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._in_flight_launch = launch_done
            try:
                reg = await self._launch_with_origin(new_launch_id, admitted_gen, eff_detach_gen)
            except LocalLaunchNotStarted as exc:
                if self._launch_id != new_launch_id:
                    raise
                cleared, interrupted = True, False
                if self._record_launch_origin is not None:
                    discard = self._discard_launch_origin
                    if discard is None:
                        raise LaunchOriginUnconfirmed("launch-origin-unconfirmed") from exc
                    result, interrupted = await run_held(lambda: discard(new_launch_id), "undispatched-launch")
                    cleared = result is True
                if cleared:
                    self._launch_id, self._registration, self._last_acked = previous_launch
                if interrupted:
                    raise asyncio.CancelledError
                if not cleared:
                    raise LaunchOriginUnconfirmed("launch-origin-unconfirmed") from exc
                raise
            finally:
                if self._in_flight_launch is launch_done:
                    self._in_flight_launch = None
                    self._launch_snapshot_base = None
                if not launch_done.done():
                    launch_done.set_result(None)
            destructive_stop = self._stopping or self._stop_generation != admitted_gen
            detached_mid_flight = self._active_detaches > 0 or self._detach_generation != eff_detach_gen
            if self._closing or self._end_retirement_held or destructive_stop or detached_mid_flight:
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
            birth = await self._retain_reconciled_birth(attached.connected)
            destructive_stop = self._stopping or self._stop_generation != admitted_gen
            detached_mid_flight = self._active_detaches > 0 or self._detach_generation != eff_detach_gen
            if self._closing or self._end_retirement_held or destructive_stop or detached_mid_flight:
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
            self._bind_connected(attached.connected, birth=birth, reattached=False)
            return self.snapshot()

    async def submit(
        self,
        prompt: str,
        *,
        dedup_key: str | None = None,
        retry_failed: bool = False,
        cancelled_check: Callable[[], bool] | None = None,
        on_dispatch: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Submit a prompt to the session's FIFO queue, deduplicating matching keys."""
        if self._closing:
            raise RuntimeError(f"SessionActor {self.session_id!r} is shutting down")
        if not prompt or not prompt.strip():
            raise ValueError("prompt must be a non-empty string")
        if self._stopping or self._end_retirement_held or self._state is SessionState.STOPPED:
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
                or self._end_retirement_held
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
                _QueuedPrompt(effective_seq, prompt, dedup_key, fut, cancelled_check, on_dispatch)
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
            await invoke_driver_interrupt(driver, force=force)

    async def on_child_exit(self, exit_code: int, *, source: ConnectedHost | None = None) -> bool:
        """Close the exited attachment; report whether the stopped state may be published."""
        async with self._stop_lock:
            if self._closing or (source is not None and self._connected is not source):
                return False
            await self._cancel_reconnect_task()
            if self._closing or (source is not None and self._connected is not source):
                return False
            launch, attachment = self._launch_id, self._connected
            self._last_error = f"child-exited:{exit_code}"
            publish_stopped = not self._end_retirement_held
            if publish_stopped:
                self._state = SessionState.STOPPED
                self._confirmed_stopped = True
                self._fail_queued(SessionStoppedError(f"Session {self.session_id!r} child exited (code={exit_code})"))
            with contextlib.suppress(Exception):
                await self._close_local_connection()
            return (
                publish_stopped and not self._closing and not self._end_retirement_held
                and self._state is SessionState.STOPPED and self._launch_id == launch
                and (self._connected is None or self._connected is attachment)
            )

    async def on_disconnect(self, reason: str | None = None) -> None:
        """Handle transport/SSH loss without stopping the remote SessionHost.

        Closes the broken local tunnel, transitions to ``DISCONNECTED``, and
        starts a single coalesced background ``RegistrationReconciler`` loop.
        """
        if self._closing or self._stopping or self._state is SessionState.STOPPED or self._passive_cleanup_active:
            return
        self._last_error = reason
        self._state = SessionState.DISCONNECTED
        if self._admission_gated_retry:
            self._passive_cleanup_active = True
            try:
                await self._close_local_connection()
            finally:
                self._passive_cleanup_active = False
                if self._on_passive_retry is not None and self._state is SessionState.DISCONNECTED:
                    self._on_passive_retry()
            return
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

    async def _close_reconnect_result(
        self, connected: ConnectedHost, driver: SessionDriver | None = None,
    ) -> None:
        key = id(connected)
        self._unclosed_reconnects[key] = (connected, driver)
        if callable(close := getattr(driver, "close", None)):
            await close()
        self._unclosed_reconnects[key] = (connected, None)
        await connected.close()
        self._unclosed_reconnects.pop(key, None)

    async def _reconnect_loop(self) -> None:
        gen = self._stop_generation
        backoff = self._reconnect_initial_backoff_s
        while not self._reconnect_aborted(gen):
            if self._end_retirement_held:
                await self._end_retirement_released.wait()
                continue
            if self._unclosed_reconnects:
                try:
                    for retained, retained_driver in tuple(self._unclosed_reconnects.values()):
                        await self._close_reconnect_result(retained, retained_driver)
                except Exception:
                    await self._sleep_fn(backoff)
                    backoff = min(backoff * 2.0, self._reconnect_max_backoff_s)
                    continue
                continue
            probe = self._reconnect_probe = asyncio.create_task(
                self._reconciler.wait_and_reconnect(
                    self._target(),
                    self._transport,
                    initial_backoff_s=backoff,
                    max_backoff_s=self._reconnect_max_backoff_s,
                    passive=True,
                    sleep_fn=self._sleep_fn,
                )
            )
            try:
                result, = await asyncio.gather(probe, return_exceptions=True)
            except asyncio.CancelledError:
                if probe.done() and not probe.cancelled() and probe.exception() is None:
                    if (orphan := probe.result().connected) is not None:
                        await run_held(lambda: self._close_reconnect_result(orphan), "reconnect-custody")
                raise
            finally:
                self._reconnect_probe = None
                paused = self._paused_reconnect_probe is probe
                if paused:
                    self._paused_reconnect_probe = None
            if isinstance(result, BaseException):
                if paused and isinstance(result, asyncio.CancelledError):
                    continue
                raise result
            if self._reconnect_aborted(gen):
                if result.connected is not None:
                    await self._close_reconnect_result(result.connected)
                return
            if self._end_retirement_held:
                if result.connected is not None:
                    await self._close_reconnect_result(result.connected)
                continue
            if result.outcome is ReconcileOutcome.RECONNECTED and result.connected is not None:
                connected = result.connected
                if self._connected is not None:
                    await self._close_reconnect_result(connected)
                    return
                self._reattached_host = True
                driver: SessionDriver | None = None
                try:
                    driver = self._driver_factory(connected)
                    connect_fn = getattr(driver, "connect", None)
                    if callable(connect_fn):
                        if "adopt" in inspect.signature(connect_fn).parameters:
                            await connect_fn(adopt=True)
                        else:
                            await connect_fn()
                    birth = (
                        await self._remember_launch_birth(connected.registration)
                        if self._remember_launch_birth is not None else None
                    )
                    if getattr(driver, "transport_lost", False) is True:
                        raise TransportUnavailableError("acp-transport-lost-during-reconnect")
                    if type(getattr(driver, "child_exit_code", None)) is int:
                        raise TransportUnavailableError("child-exited-during-reconnect")
                except asyncio.CancelledError:
                    self._reattached_host = False
                    await run_held(lambda: self._close_reconnect_result(connected, driver), "reconnect-adoption")
                    raise
                except Exception as exc:
                    self._reattached_host = False
                    self._last_error = f"adopt-failed:{exc}"
                    with contextlib.suppress(Exception):
                        await self._close_reconnect_result(connected, driver)
                    backoff = min(backoff * 2.0, self._reconnect_max_backoff_s)
                    await self._sleep_fn(backoff)
                    continue
                held = self._end_retirement_held
                if held or self._reconnect_aborted(gen) or self._connected is not None:
                    if self._connected is None:
                        self._reattached_host = False
                    await self._close_reconnect_result(connected, driver)
                    if held and self._connected is None:
                        continue
                    return
                self._connected = connected
                self._registration = connected.registration
                self._launch_id = connected.registration.launch_id
                self._driver = driver
                self._last_error = None
                self._confirmed_stopped = False
                self._state = SessionState.IDLE
                if birth is not None:
                    self._verified_launch_birth = birth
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


from .engine import SessionEngine as SessionEngine  # noqa: E402
