"""Compose native inbound SSH beneath the embedding application's lifetime.

The embedding owns durable installation/startup and the authenticated management
transport. This role owns only its listener, fixed reverse channel and periodic
public-membership catch-up; it never enrolls, installs outbound profiles or
turns process health into independent inbound authentication evidence.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
import math
import subprocess
from typing import Any, TypeVar

from ssh_manager.config_sources import SSHConfig
from ssh_manager.relay_channel import SupervisedRelayForward

from . import gateway_native, gateway_sshd
from .session_admission import AdmissionDenied, AdmissionGate

ADMISSION_GATE_CAPABILITY = "gateway-native-receiver-admission-gate-v1"
PREFLIGHT_GATE_CAPABILITY = "gateway-native-receiver-preflight-gate-v1"
LOW_INTEGRITY_FORWARD_CAPABILITY = "gateway-native-receiver-low-integrity-forward-v1"

T = TypeVar("T")


async def _settle(task: asyncio.Future[T]) -> T:
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    return task.result()


async def _settle_preserving_cancel(task: asyncio.Future[T]) -> T:
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


async def _local(
    call: Callable[..., T], *args: Any,
    preparation: gateway_sshd.Preparation | None = None,
    executor: ThreadPoolExecutor | None = None,
) -> T:
    options = {} if preparation is None else {"preparation": preparation}
    if executor is not None:
        loop = asyncio.get_running_loop()
        task: asyncio.Future[T] = loop.run_in_executor(
            executor, lambda: call(*args, **options),
        )
    else:
        task = asyncio.create_task(asyncio.to_thread(call, *args, **options))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if preparation is not None:
            preparation.cancelled.set()
        try:
            await _settle(task)
        except Exception:
            pass
        raise


class NativeReceiver:
    """One foreground receiving role for an existing durable application owner.

    ``observe`` must use the independently selected, authenticated Gateway
    management transport, with bounded output and cancellation cleanup.
    ``transport`` must authenticate that same Gateway using this receiver's
    existing local identity and strict host pin. A forwarding-only credential
    is not a management credential. Neither comes from synchronized code.

    Only Windows currently supplies attributed foreground listener custody.
    The embedding serializes this role against other versions and must await
    ``run`` through cleanup before reporting retirement or releasing its lease.
    """

    def __init__(
        self, config: dict[str, Any], transport: SSHConfig, *,
        observe: Callable[[], Awaitable[gateway_native.Observation]],
        refresh_interval: float = 30,
        observation_timeout: float = 30,
        listener_timeout: float = 10,
        admission_gate: AdmissionGate | None = None,
        admission_interval: float = 1.0,
        preflight_gate: Callable[[], Awaitable[float | None]] | None = None,
        preflight_retry_interval: float | None = None,
        low_integrity_forward: bool = False,
    ) -> None:
        if type(config.get("version")) is not int or config["version"] != 2:
            raise ValueError("Native receiver requires the selected native ingress contract")
        if type(low_integrity_forward) is not bool:
            raise ValueError("Native receiver requires a boolean low_integrity_forward flag")
        for value in (refresh_interval, observation_timeout, listener_timeout, admission_interval):
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 300:
                raise ValueError("Native receiver requires finite positive cadence and deadlines")
        if preflight_retry_interval is not None:
            if preflight_gate is None:
                raise ValueError("preflight_retry_interval requires preflight_gate")
            if (
                type(preflight_retry_interval) not in (int, float)
                or not math.isfinite(preflight_retry_interval)
                or not 0 < preflight_retry_interval <= 3600
            ):
                raise ValueError(
                    "Native receiver requires a finite positive preflight retry interval"
                )
        self.config = deepcopy(config)
        self.descriptor = gateway_native._descriptor(self.config["native_gateway"])
        if self.descriptor["machine"] != self.config["machine"]:
            raise ValueError("Native receiver differs from the selected Gateway target")
        self.observe = observe
        self.refresh_interval = refresh_interval
        self.observation_timeout = observation_timeout
        self.listener_timeout = listener_timeout
        self.admission_gate = admission_gate
        self.admission_interval = admission_interval
        self.preflight_gate = preflight_gate
        self.preflight_retry_interval = preflight_retry_interval
        self.low_integrity_forward = low_integrity_forward
        self.admitted = admission_gate is None
        self.last_denial_reason: str | None = None
        self.listener: gateway_sshd.ForegroundIngress | None = None
        forward_kwargs: dict[str, Any] = {
            "remote_bind_host": "127.0.0.1",
            "host_port": self.config["port"],
        }
        if admission_gate is not None:
            forward_kwargs["reconnect_gate"] = self._forward_reconnect_allowed
        if preflight_gate is not None:
            forward_kwargs["preflight_gate"] = preflight_gate
            if preflight_retry_interval is not None:
                forward_kwargs["preflight_retry_interval"] = preflight_retry_interval
        if low_integrity_forward:
            forward_kwargs["low_integrity"] = True
        self.forward = SupervisedRelayForward(
            transport, self.descriptor["relay_port"], **forward_kwargs,
        )
        self.membership_current = False
        self.membership_observed_at: str | None = None
        self.started = asyncio.Event()
        self.running = False
        self._serving = False
        self._closing = False
        self._forward_active = False
        self._admission_lock = asyncio.Lock()
        self._reconnect_failure: asyncio.Future[None] | None = None
        self._control_executor: ThreadPoolExecutor | None = None
        self._preparation = gateway_sshd.Preparation()

    async def _observation(self) -> gateway_native.Observation:
        result = await asyncio.wait_for(self.observe(), self.observation_timeout)
        if not isinstance(result, gateway_native.Observation):
            raise ValueError("Native receiver requires an authenticated public observation")
        return result.validated(self.descriptor)

    def _accepted(self) -> None:
        self.membership_current = True
        self.membership_observed_at = datetime.now(timezone.utc).isoformat()

    async def _start_listener(self, initial: gateway_native.Observation) -> None:
        task = asyncio.create_task(asyncio.to_thread(
            gateway_sshd.start, self.config, update=initial, preparation=self._preparation,
        ))
        try:
            self.listener = await asyncio.shield(task)
        except asyncio.CancelledError:
            # A native spawn already in progress must return custody before
            # cancellation can enter the common retirement path.
            self._preparation.cancelled.set()
            try:
                listener = await _settle(task)
                self.listener = listener
            except gateway_sshd.PreparationCancelled:
                pass
            raise

    def _signal_reconnect_failure(self, exc: BaseException) -> None:
        failure = self._reconnect_failure
        if failure is not None and not failure.done():
            failure.set_exception(exc)

    async def _forward_reconnect_allowed(self) -> bool:
        if self.admission_gate is None:
            return True
        if not self.admitted:
            return False
        try:
            await self._check_admission()
        except (AdmissionDenied, BaseException) as exc:
            if isinstance(exc, asyncio.CancelledError):
                raise
            self._signal_reconnect_failure(exc)
            return False
        return True

    def _ensure_control_executor(self) -> ThreadPoolExecutor:
        if self._control_executor is None:
            self._control_executor = ThreadPoolExecutor(
                max_workers=2, thread_name_prefix="agent-ssh-admission",
            )
        return self._control_executor

    async def _check_admission(self) -> None:
        if self.admission_gate is None:
            self.admitted = True
            return
        async with self._admission_lock:
            await _local(
                self.admission_gate.check, executor=self._ensure_control_executor(),
            )
            self.admitted = True
            self.last_denial_reason = None

    async def _watch_admission(self) -> None:
        while True:
            sleep = asyncio.create_task(asyncio.sleep(self.admission_interval))
            waiters: set[asyncio.Future[Any]] = {sleep}
            failure = self._reconnect_failure
            if failure is not None:
                waiters.add(failure)
            try:
                done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            finally:
                sleep.cancel()
                await _settle_preserving_cancel(
                    asyncio.ensure_future(asyncio.gather(sleep, return_exceptions=True)),
                )
            if failure is not None and failure in done:
                await failure
            await self._check_admission()

    async def _revoke_transport(self) -> None:
        """Close the listener Job first so accepted commands cannot outlive denial."""
        try:
            if self.listener is not None:
                await _local(self.listener.close, executor=self._ensure_control_executor())
                self.listener = None
        finally:
            if self._forward_active:
                await self.forward.stop()
                self._forward_active = False

    async def _revoke_for_denial(self, reason: str) -> None:
        self.admitted = False
        self.last_denial_reason = reason
        self.started.clear()
        self.membership_current = False
        if (
            self.listener is not None
            or self._forward_active
            or self._preparation.process is not None
            or self._preparation.job is not None
        ):
            await _settle_preserving_cancel(asyncio.create_task(self._close()))

    async def _serve_once(self) -> None:
        initial = await self._observation()
        await self._start_listener(initial)
        assert self.listener is not None
        self._accepted()
        deadline = asyncio.get_running_loop().time() + self.listener_timeout
        while not await _local(self.listener.ready):
            if self.listener.process.poll() is not None:
                raise RuntimeError("Native receiver listener exited")
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError("Native receiver listener attribution was not confirmed")
            await asyncio.sleep(0.1)
        await self._check_admission()
        self._forward_active = True
        start = asyncio.create_task(self.forward.start())
        try:
            await asyncio.shield(start)
        except asyncio.CancelledError:
            start.cancel()
            try:
                await _settle(start)
            except asyncio.CancelledError:
                pass
            raise
        self.started.set()
        steady_check = getattr(self.listener, "attributed", self.listener.ready)
        next_refresh = asyncio.get_running_loop().time() + self.refresh_interval
        while True:
            if not await _local(steady_check):
                raise RuntimeError("Native receiver lost its attributed listener")
            if asyncio.get_running_loop().time() >= next_refresh:
                try:
                    update = await self._observation()
                    await _local(
                        gateway_sshd.prepare_update, self.config, update,
                        preparation=self._preparation,
                    )
                except (OSError, ValueError, RuntimeError, TimeoutError,
                        asyncio.TimeoutError, subprocess.TimeoutExpired):
                    self.membership_current = False
                else:
                    self._accepted()
                next_refresh = asyncio.get_running_loop().time() + self.refresh_interval
            await asyncio.sleep(min(1.0, self.refresh_interval))

    async def _serve(self, stop: asyncio.Event) -> None:
        if self.admission_gate is None:
            await self._serve_once()
            return
        while not stop.is_set():
            try:
                await self._check_admission()
            except AdmissionDenied as exc:
                await self._revoke_for_denial(str(exc))
                if stop.is_set():
                    return
                await asyncio.sleep(self.admission_interval)
                continue
            self._preparation = gateway_sshd.Preparation()
            self._reconnect_failure = asyncio.get_running_loop().create_future()
            serving = asyncio.create_task(self._serve_once())
            watchdog = asyncio.create_task(self._watch_admission())
            try:
                done, _ = await asyncio.wait(
                    {serving, watchdog}, return_when=asyncio.FIRST_COMPLETED,
                )
                for task in done:
                    await task
            except AdmissionDenied as exc:
                self.admitted = False
                self.last_denial_reason = str(exc)
                self.started.clear()
                self.membership_current = False
                serving.cancel()
                watchdog.cancel()
                # Revoke active forward & owned listener immediately, without
                # waiting for a blocked synchronous preparation writer to exit.
                await _settle_preserving_cancel(asyncio.create_task(self._revoke_transport()))
                joined = asyncio.ensure_future(
                    asyncio.gather(serving, watchdog, return_exceptions=True),
                )
                await _settle_preserving_cancel(joined)
                await self._revoke_for_denial(str(exc))
                if stop.is_set():
                    return
                await asyncio.sleep(self.admission_interval)
            except BaseException:
                self.admitted = False
                self.started.clear()
                self.membership_current = False
                serving.cancel()
                watchdog.cancel()
                await _settle_preserving_cancel(asyncio.create_task(self._revoke_transport()))
                raise
            finally:
                if (
                    self._reconnect_failure is not None
                    and self._reconnect_failure.done()
                    and not self._reconnect_failure.cancelled()
                ):
                    self._reconnect_failure.exception()
                self._reconnect_failure = None
                serving.cancel()
                watchdog.cancel()
                joined = asyncio.ensure_future(
                    asyncio.gather(serving, watchdog, return_exceptions=True),
                )
                await _settle_preserving_cancel(joined)

    async def _close(self) -> None:
        try:
            await _local(self._preparation.close)
        finally:
            try:
                self._forward_active = False
                await self.forward.stop()
            finally:
                if self.listener is not None:
                    await _local(self.listener.close)
                    self.listener = None

    async def close(self) -> None:
        """Reconcile retained cleanup after failure; stop an active run via its event."""
        if self._serving or self._closing:
            raise RuntimeError("Native receiver still owns an active operation")
        self._closing = True
        try:
            await _settle(asyncio.create_task(self._close()))
            self.running = False
            if self._control_executor is not None:
                self._control_executor.shutdown(wait=False)
                self._control_executor = None
        finally:
            self._closing = False

    async def run(self, stop: asyncio.Event) -> None:
        """Serve until stopped or failed, retaining native custody through cleanup."""
        if self.running or self._closing:
            raise RuntimeError("Native receiver is already running")
        if stop.is_set():
            return
        self.running = True
        self._preparation = gateway_sshd.Preparation()
        self._serving = True
        self.started.clear()
        self.membership_current = False
        worker = asyncio.create_task(self._serve(stop))
        stopping = asyncio.create_task(stop.wait())
        try:
            done, _ = await asyncio.wait({worker, stopping}, return_when=asyncio.FIRST_COMPLETED)
            if worker in done:
                await worker
        finally:
            worker.cancel()
            stopping.cancel()
            # Join work and any in-flight native publication before children
            # retire. A second cancellation cannot release the outer owner early.
            joined = asyncio.ensure_future(asyncio.gather(worker, stopping, return_exceptions=True))
            results = await _settle(joined)
            self._serving = False
            self.started.clear()
            self.membership_current = False
            await self.close()
            for result in results:
                if isinstance(result, Exception):
                    raise result
