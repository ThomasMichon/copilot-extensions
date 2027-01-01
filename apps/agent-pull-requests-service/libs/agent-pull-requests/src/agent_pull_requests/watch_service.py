"""Owned foreground PR service lifecycle over the existing serving/observer core."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypedDict, cast

from fleet_manager.gateway_service_connector import ServiceConnector
from fleet_manager.gateway_service_channel import BODY_BYTES
from fleet_manager.gateway_service_handler import BoundedServiceResponse, RequestDisconnected, ServiceResponse
from fleet_manager.local_service_handler import LocalServiceRequest
from single_instance_lease import OperationLock, OperationLockedError, SingleInstance

from .watch_gateway import WatchGateway, WatchScopeBinding
from .watch_lock_contention import ObservationLocked, Stage, stage_label
from .watch_notification import positive_seconds
from .watch_observer import NativeObservationBinding, ReplayObserver
from .watch_replay_store import ReplayCallerExpired, ReplayStore
from .repository_contract import RepositoryBackpressure
from .filtered_state import Authority, Document
from .repository_stream import LocalStreamResponse

if TYPE_CHECKING:
    from pr_filters import Definitions
    from .attention_read import AttentionReader
    from .filtered_projection import FilteredProjection
    from .report_read import ReportReader
    from .repository_projection import RepositoryProjection
    from .repository_passive import PassiveRepositoryView
    from .workspace_operations import WorkspaceOperations


class _Connector(Protocol):
    connected: asyncio.Event

    async def run(self, stop: asyncio.Event) -> None: ...


class _LocalIngressFactory(Protocol):
    def __call__(
        self, *, path: Path | str, namespace: str, peers: Iterable[tuple[int, str]],
        handler: Callable[[LocalServiceRequest], Awaitable[ServiceResponse | BoundedServiceResponse | LocalStreamResponse]],
        operation_seconds: int,
    ) -> _Connector: ...


class _CacheValidation(Protocol):
    def _transaction(self) -> AbstractContextManager[OperationLock]: ...
    def _check(self, lock: OperationLock | None = None) -> None: ...


class _NativeReadSelection(TypedDict, total=False):
    native_read_concurrency: int
    native_read_burst_limit: int
    native_read_pacing_seconds: float


class WatchService:
    """One host-local writer, connector and bounded, non-overlapping observation.

    The embedding placement owner supplies current authority and credentials.
    This class does not enroll, provision storage, activate a candidate, transfer
    a volume or fence another host. A timed-out/cancelled drain keeps the lease;
    retry ``close`` on this same instance before attempting a replacement.
    """

    def __init__(
        self, store: ReplayStore, *, fleet: str | None, gateway: str | None, slot: str | None,
        bindings: tuple[WatchScopeBinding, ...],
        observations: tuple[NativeObservationBinding, ...],
        gateway_origin: str | None, access_token_callback: Callable[[], Awaitable[str]] | None,
        proof_key: Any, authority: Callable[[], int], checkpoint: Callable[[], None],
        gateway_ca: str | None = None, interval: float = 30.0,
        workspaces: Mapping[tuple[str, str], WorkspaceOperations] | None = None,
        attention: Mapping[tuple[str, str], AttentionReader] | None = None,
        reports: Mapping[tuple[str, str], ReportReader] | None = None,
        response_limit: int = BODY_BYTES,
        local_socket: Path | str | None = None, local_peers: Iterable[tuple[int, str]] = (),
        operation_seconds: int = 60, filter_definitions: Definitions | None = None,
        filter_sponsors: Iterable[Document] = (),
        native_read_concurrency: int | None = None,
        native_read_burst_limit: int | None = None,
        native_read_pacing_seconds: float | None = None,
        min_wake_interval: float = 15.0,
        stale_reminders: Mapping[str, Any] | None = None,
        passive_status: bool = False,
    ) -> None:
        if not callable(authority) or not callable(checkpoint):
            raise ValueError("current service authority is required")
        self.store = store
        self.interval = positive_seconds(interval)
        self._min_wake_interval = positive_seconds(min_wake_interval)
        self._authority, self._checkpoint = authority, checkpoint
        self._lease = SingleInstance(store.root, service="agent-pull-requests-watch")
        self._pid = os.getpid()
        self._stopping = threading.Event()
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._wake_lock = threading.Lock()
        self._wake_pending = False
        self._webhook_pings_accepted = 0
        self._webhook_pings_coalesced = 0
        self._last_webhook_ping_at: int | None = None
        self._closing = asyncio.Lock()
        self._started = False
        self._closed = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._last_cycle: Document | None = None
        self._next_cycle_warning = 0.0
        self._disk: asyncio.Task[Document | None] | None = None
        self._reminder_task: asyncio.Task[Document | None] | None = None
        self._tasks: tuple[asyncio.Task[None], ...] = ()
        native_options: _NativeReadSelection = {}
        if native_read_concurrency is not None:
            native_options["native_read_concurrency"] = native_read_concurrency
        if native_read_burst_limit is not None:
            native_options["native_read_burst_limit"] = native_read_burst_limit
        if native_read_pacing_seconds is not None:
            native_options["native_read_pacing_seconds"] = native_read_pacing_seconds
        self.observer = ReplayObserver(store, bindings=observations, **native_options)
        self._stale_reminders: Any = None
        if stale_reminders:
            if self.observer.repositories is None or store.repository_filtered:
                raise ValueError("stale reminders require unfiltered continuing repository storage")
            from .repository_stale_comments import StaleReminderRunner
            from .repository_projection import RepositoryProjection
            self._stale_reminders = StaleReminderRunner(
                cast(RepositoryProjection, self.observer.repositories),
                stale_reminders,
            )
        self.filter_sponsors = tuple(filter_sponsors)
        if filter_definitions is not None:
            if not store.repository_filtered:
                raise ValueError("filter definitions require selected filtered storage")
            cast("FilteredProjection", self.observer.repositories).definitions = filter_definitions
        local = local_socket is not None
        if local and (not store.repository_continuing or self.observer.repositories is None):
            raise ValueError("local repository profile requires selected continuing storage")
        self.passive_view: PassiveRepositoryView | None = None
        if passive_status:
            from .repository_passive import PassiveRepositoryView
            from .repository_projection import RepositoryProjection
            if not local or not isinstance(self.observer.repositories, RepositoryProjection):
                raise ValueError("passive status requires the unfiltered local repository profile")
            self.passive_view = PassiveRepositoryView(
                self.observer.repositories, interval=self.interval,
                batch_keys=frozenset(binding.account for binding in observations
                                     if binding.inventory_query or binding.snapshot_batch),
            )
            self.observer.passive_view = self.passive_view
        self.gateway = WatchGateway(
            store, fleet=fleet, gateway=gateway, slot=slot, bindings=bindings,
            checkpoint=self._check,
            workspaces=workspaces,
            attention=attention,
            reports=reports,
            local=local, repositories=self.observer.repositories,
            on_wake=self.notify_refresh,
            on_refresh_hint=(
                self.notify_refresh_hint
                if not store.repository_filtered and store.repository_continuing and self.observer.repositories is not None
                else None
            ),
        )
        self.gateway.passive_view = self.passive_view
        if store.repository_filtered:
            cast("FilteredProjection", self.observer.repositories).sponsored_requests = frozenset(
                (self.gateway.bindings[(s["principal"], s["target"])].consumer, s["request_id"])
                for s in self.filter_sponsors
            )
        if any(
            (scope.account, scope.repo) not in self.observer.bindings
            for scope in self.gateway.bindings.values()
        ):
            raise ValueError("serving scope has no native observation binding")
        self.connector: _Connector
        if local:
            from .watch_local import LocalIngress
            self.connector = cast(_LocalIngressFactory, LocalIngress)(
                path=cast(Path | str, local_socket), namespace=store.namespace, peers=local_peers,
                handler=self.gateway.handle_local, operation_seconds=operation_seconds,
            )
        else:
            self.connector = ServiceConnector(
                slot=cast(str, slot), gateway_origin=cast(str, gateway_origin),
                access_token_callback=access_token_callback, proof_key=proof_key,
                gateway_ca=gateway_ca, handler=self.gateway.handler_binding(
                    **({"response_limit": response_limit} if response_limit != BODY_BYTES else {}),
                ),
            )

    def _check(self) -> None:
        if os.getpid() != self._pid or not self._lease.held or self._stopping.is_set():
            raise RequestDisconnected()
        try:
            self.store.check_current(self._authority(), self._checkpoint)
        except Exception:
            # Loss is not evidence that an already-started durable write failed.
            raise RequestDisconnected() from None

    def _set_wake_if_pending(self) -> None:
        with self._wake_lock:
            if self._wake_pending:
                self._wake.set()

    def notify_refresh(self, target: str | None = None) -> Document:
        """Schedule an early observation cycle from a verified webhook ping, coalescing bursts."""
        if self._stopping.is_set() or self._closed or not self._started:
            raise RequestDisconnected()
        with self._wake_lock:
            if self._wake_pending:
                self._webhook_pings_coalesced += 1
                return {"accepted": True, "coalesced": True, "target": target}
            self._wake_pending = True
            self._webhook_pings_accepted += 1
            self._last_webhook_ping_at = int(self.store.clock())
            loop = self._loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._set_wake_if_pending)
            except RuntimeError:
                raise RequestDisconnected() from None
        return {"accepted": True, "coalesced": False, "target": target}

    def notify_refresh_hint(
        self, target: str, repository_key: str, number: int,
    ) -> Document:
        """Queue a single-PR refresh hint and schedule an early serialized cycle."""
        if self._stopping.is_set() or self._closed or not self._started:
            raise RequestDisconnected()
        queued = self.observer.enqueue_refresh_hint(repository_key, number)
        with self._wake_lock:
            self._wake_pending = True
            loop = self._loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._set_wake_if_pending)
            except RuntimeError:
                raise RequestDisconnected() from None
        return {**queued, "target": target}

    def webhook_status(self) -> Document:
        """Report bounded, non-secret webhook-ping wake counters."""
        with self._wake_lock:
            return {
                "accepted": self._webhook_pings_accepted,
                "coalesced": self._webhook_pings_coalesced,
                "last_ping_at": self._last_webhook_ping_at,
                "wake_pending": self._wake_pending,
            }

    async def _observe(self) -> None:
        while not self._stop.is_set():
            self._check()
            cycle_started = time.monotonic()
            with self._wake_lock:
                self._wake_pending = False
                self._wake.clear()
            self._disk = asyncio.create_task(
                asyncio.to_thread(self._observe_cycle) if self.store.repository_filtered
                else asyncio.to_thread(
                    self.observer.cycle, expires_at=self._authority(), checkpoint=self._check,
                )
            )
            outcome = "observed"
            lock_stage = ""
            try:
                self._last_cycle = await asyncio.shield(self._disk)
            except OperationLockedError as exc:
                outcome = "lock-contention"
                lock_stage = f" lock_stage={stage_label(exc)}"
                self._last_cycle = None
            except (RepositoryBackpressure, ReplayCallerExpired) as exc:
                if self.observer.repositories is None:
                    raise
                self._check()
                outcome = "backpressure" if isinstance(exc, RepositoryBackpressure) else "cycle-deadline"
                self.observer.last_cycle_needs_hint_followup = False
                self._last_cycle = {
                    "status": "observed", "observed": 0, "unavailable": 1, "unbound": 0,
                }
            except RequestDisconnected:
                if self._stop.is_set():
                    return
                raise
            if self._last_cycle is not None and self._last_cycle["status"] != "observed":
                raise RuntimeError("watch observation outcome uncertain")
            cycle = self._last_cycle or {}
            degraded = self._last_cycle is None or any(
                cycle.get(key, 0) for key in ("unavailable", "unbound", "sponsor_conflicts")
            )
            finished_at = time.monotonic()
            if degraded and finished_at >= self._next_cycle_warning:
                self._next_cycle_warning = finished_at + 60
                logging.getLogger(__name__).warning(
                    "PR observation degraded: outcome=%s observed=%d unavailable=%d "
                    "unbound=%d sponsor_conflicts=%d duration_ms=%d%s",
                    outcome, cycle.get("observed", 0), cycle.get("unavailable", 0),
                    cycle.get("unbound", 0), cycle.get("sponsor_conflicts", 0),
                    int((finished_at - cycle_started) * 1000), lock_stage,
                )
            if (
                not self._stop.is_set()
                and self._last_cycle is not None
                and self.observer.last_cycle_needs_hint_followup
            ):
                with self._wake_lock:
                    self._wake_pending = True
                self._wake.set()
            if (
                self._stale_reminders is not None
                and not self._stop.is_set()
                and (self._reminder_task is None or self._reminder_task.done())
            ):
                self._reminder_task = asyncio.create_task(self._run_stale_reminders())
            poll_deadline = time.monotonic() + self.interval
            stop_task = asyncio.create_task(self._stop.wait())
            wake_task = asyncio.create_task(self._wake.wait())
            try:
                done, pending = await asyncio.wait(
                    {stop_task, wake_task},
                    timeout=self.interval,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            finally:
                if not stop_task.done():
                    stop_task.cancel()
                if not wake_task.done():
                    wake_task.cancel()
            if not self._stop.is_set() and wake_task in done:
                now_mono = time.monotonic()
                # Hints still coalesce. Space follow-up wakes from sweep completion,
                # not start, so invalidations arriving before a slow sweep finishes
                # still coalesce across min_wake_interval instead of spinning
                # back-to-back sweeps. Let degraded cycles recover on poll_deadline.
                wake_at = poll_deadline if degraded else min(
                    finished_at + self._min_wake_interval, poll_deadline,
                )
                cooldown = wake_at - now_mono
                if cooldown > 0:
                    try:
                        await asyncio.wait_for(self._stop.wait(), cooldown)
                    except asyncio.TimeoutError:
                        pass

    async def _run_stale_reminders(self) -> Document | None:
        if self._stale_reminders is None or self._stop.is_set():
            return None
        try:
            return cast(
                Document,
                await asyncio.to_thread(
                    self._stale_reminders.process_cycle,
                    expires_at=self._authority(),
                    checkpoint=self._check,
                ),
            )
        except (OperationLockedError, RepositoryBackpressure, ReplayCallerExpired, RequestDisconnected):
            return None

    def _observe_cycle(self) -> Document:
        authority: Authority = {"expires_at": self._authority(), "checkpoint": self._check}
        conflicts = 0
        if self.store.repository_filtered:
            from pr_filters import FilterError
            from .filtered_subscriptions import FilteredSubscriptions
            from .repository_subscriptions import RepositoryRequestConflict
            subscriptions = FilteredSubscriptions(cast("FilteredProjection", self.observer.repositories))
            for sponsor in self.filter_sponsors:
                scope = self.gateway.bindings[(sponsor["principal"], sponsor["target"])]
                try:
                    result = subscriptions.execute(scope.account, scope.consumer, "subscribe", {
                        "request_id": sponsor["request_id"], "ttl": sponsor["ttl"],
                        "definition": sponsor["definition"],
                    }, **authority)
                    row = result["subscription"]
                    if row["cancelled"]:
                        continue
                    now = int(self.store.clock())
                    if row["expires_at"] <= now + sponsor["ttl"] // 2:
                        subscriptions.execute(scope.account, scope.consumer, "renew", {
                            "registration_id": row["registration_id"], "expires_at": now + sponsor["ttl"],
                        }, **authority)
                except (FilterError, RepositoryRequestConflict, RepositoryBackpressure):
                    conflicts += 1
                except OperationLockedError:
                    raise ObservationLocked(Stage.FILTER_SPONSORS) from None
        result = self.observer.cycle(**authority)
        if self.store.repository_filtered:
            result["sponsor_conflicts"] = conflicts
        return result

    def _withdraw(self) -> None:
        self._stopping.set()
        self.gateway.stop_admission()
        self._stop.set()

    def _begin_start(self) -> None:
        if self._started or self._closed:
            raise RuntimeError("watch service instance already used")
        if os.getpid() != self._pid:
            raise RuntimeError("watch service belongs to another process")
        self._loop = asyncio.get_running_loop()
        self._lease.acquire()
        self._started = True

    async def _adopt(self, stop: asyncio.Event | None = None) -> None:
        try:
            if stop is not None and stop.is_set():
                self._withdraw()
                return
            if (self.store.root / "watch-subscriptions.json").exists():
                raise ValueError("native and replay state roots must be separate")
            self._check()
            def validate_storage() -> None:
                if self.store.repository_activity:
                    if self.store.repository_stale_reminders:
                        import copy
                        from .repository_stale_reminders import adopt as adopt_stale_reminders
                        from .watch_replay_store import ReplayStoreInvalid
                        try:
                            adopt_stale_reminders(
                                self.store,
                                lifecycle_checkpoint=self._check,
                                expires_at=self._authority(), checkpoint=self._check,
                            )
                        except ReplayStoreInvalid:
                            activity_owner = copy.copy(self.store)
                            activity_owner.repository_stale_reminders = False
                            activity_owner.adopt_repository_activity(
                                lifecycle_checkpoint=self._check,
                                expires_at=self._authority(), checkpoint=self._check,
                            )
                            adopt_stale_reminders(
                                self.store,
                                lifecycle_checkpoint=self._check,
                                expires_at=self._authority(), checkpoint=self._check,
                            )
                    else:
                        self.store.adopt_repository_activity(
                            lifecycle_checkpoint=self._check,
                            expires_at=self._authority(), checkpoint=self._check,
                        )
                self.store.observation_targets(
                    expires_at=self._authority(), checkpoint=self._check,
                )
                if self.observer.repositories is not None:
                    for binding in self.observer.bindings.values():
                        if binding.repository_identity is not None:
                            if self.store.repository_filtered:
                                from .filtered_native import qualify
                                support = qualify(
                                    binding, checkpoint=self._check,
                                    native_groups=self.store.repository_filtered_groups,
                                )
                                cast("FilteredProjection", self.observer.repositories).capabilities[binding.account] = support
                            elif binding.population_filter is not None:
                                from .population_inventory_observer import qualify as qualify_population_binding
                                qualify_population_binding(
                                    binding,
                                    checkpoint=self._check,
                                    cache=self.observer._population_qualify_cache,
                                )
                            else:
                                from .repository_native import qualify as qualify_legacy
                                qualify_legacy(binding, checkpoint=self._check)
                    if self.store.repository_filtered:
                        for sponsor in self.filter_sponsors:
                            scope = self.gateway.bindings[(sponsor["principal"], sponsor["target"])]
                            cast("FilteredProjection", self.observer.repositories).require(
                                scope.account, cast("FilteredProjection", self.observer.repositories).definitions.resolve(
                                    sponsor["definition"],
                                ),
                            )
                    else:
                        cast("RepositoryProjection", self.observer.repositories).reconcile_filter_revisions(
                            expires_at=self._authority(), checkpoint=self._check,
                        )
                for workspace in cast(Mapping[tuple[str, str], "WorkspaceOperations"], self.gateway.workspaces).values():
                    # Attention has its own explicit layout contract; never relabel
                    # those bytes as the older conversation-serving layout.
                    readers = [reader for reader in cast(
                        Mapping[tuple[str, str], "AttentionReader"], self.gateway.attention,
                    ).values()
                               if reader.workspace is workspace]
                    if readers:
                        for reader in readers:
                            reader.execute("capabilities", {}, expires_at=self._authority(),
                                           checkpoint=self._check)
                        cache = cast(_CacheValidation, workspace.cache)
                        with cache._transaction() as lock:
                            cache._check(lock)
                    else:
                        workspace.validate_storage(
                            expires_at=self._authority(), checkpoint=self._check,
                        )
            self._disk = asyncio.create_task(asyncio.to_thread(
                validate_storage,
            ))
            await asyncio.shield(self._disk)
            if stop is not None and stop.is_set():
                self._withdraw()
                return
            self._check()
        except BaseException:
            self._withdraw()
            if self._disk is None or self._disk.done():
                if self._disk is not None:
                    await asyncio.gather(self._disk, return_exceptions=True)
                self._lease.release()
                self._closed = True
            raise
        self._tasks = (
            asyncio.create_task(self.connector.run(self._stop)),
            asyncio.create_task(self._observe()),
        )

    async def start(self) -> None:
        """Adopt existing state before starting either owned unit; never create it."""
        self._begin_start()
        await self._adopt()

    def status(self) -> Document:
        """Report legacy readiness, including full observation, not an adoption receipt."""
        current = True
        try:
            self._check()
        except RequestDisconnected:
            current = False
        cycle = self._last_cycle
        ready = bool(
            self._started and not self._closed and current
            and self.connector.connected.is_set()
            and all(not task.done() for task in self._tasks)
            and cycle is not None and cycle["status"] == "observed"
            and cycle["unavailable"] == 0 and cycle["unbound"] == 0
            and not cycle.get("sponsor_conflicts", 0)
        )
        return {
            "ready": ready, "writer_held": self._lease.held,
            "draining": self._stopping.is_set(), "closed": self._closed,
            **({"read_deferrals": cycle["read_deferrals"]}
               if cycle is not None and "read_deferrals" in cycle else {}),
            **({"rebuild_blocked": cycle["rebuild_blocked"]}
               if cycle is not None and "rebuild_blocked" in cycle else {}),
            **({"sponsor_conflicts": cycle.get("sponsor_conflicts", 0) if cycle else 0}
               if self.store.repository_filtered else {}),
        }

    def passive_live(self) -> bool:
        """Used only by the event-loop heartbeat, not by adoption."""
        return len(self._tasks) == 2 and all(not task.done() for task in self._tasks)

    def passive_connector_ready(self) -> bool:
        try:
            self._check()
        except RequestDisconnected:
            return False
        return self.connector.connected.is_set()

    def passive_coverage(self) -> list[Document]:
        if self.passive_view is None:
            raise RuntimeError("passive status not selected")
        expires_at = min(self._authority(), int(self.store.clock()) + 3)
        return self.passive_view.coverage(expires_at=expires_at, checkpoint=self._check)

    async def close(self, *, timeout: float) -> None:
        """Stop later work and join actual disk/native work before releasing custody."""
        timeout = positive_seconds(timeout)
        if os.getpid() != self._pid or (
            self._loop is not None and asyncio.get_running_loop() is not self._loop
        ):
            raise RuntimeError("watch service belongs to another execution owner")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        self._withdraw()
        acquisition = asyncio.create_task(self._closing.acquire())
        try:
            # wait_for can swallow cancellation racing a completed acquisition on Python 3.11.
            done, _ = await asyncio.wait({acquisition}, timeout=timeout)
            if acquisition not in done:
                raise TimeoutError("watch service is not drained")
            acquisition.result()
        except BaseException:
            if not acquisition.done():
                acquisition.cancel()
            settlement = asyncio.gather(acquisition, return_exceptions=True)
            interrupted = False
            while not settlement.done():
                try:
                    await asyncio.shield(settlement)
                except asyncio.CancelledError:
                    interrupted = True
            await settlement
            if acquisition.done() and not acquisition.cancelled() and (
                acquisition.exception() is None and acquisition.result()
            ):
                self._closing.release()
            if interrupted:
                raise asyncio.CancelledError
            raise
        drain = None
        try:
            tasks: set[asyncio.Task[object]] = set(self._tasks)
            if self._disk is not None:
                tasks.add(self._disk)
            if self._reminder_task is not None:
                tasks.add(self._reminder_task)
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError("watch service is not drained")
            drain = asyncio.create_task(self.gateway.drain(timeout=remaining))
            tasks.add(drain)
            _, pending = await asyncio.wait(tasks, timeout=max(0, deadline - loop.time()))
            if pending:
                raise TimeoutError("watch service is not drained")
            # Consume failures after every unit settled; none permits early release.
            await asyncio.gather(*tasks, return_exceptions=True)
            await drain
            self._lease.release()
            self._closed = True
        finally:
            # The gateway retains its disk-task set; don't leak a drain waiter.
            try:
                if drain is not None:
                    if not drain.done():
                        drain.cancel()
                    await asyncio.gather(drain, return_exceptions=True)
            finally:
                self._closing.release()

    async def run(self, stop: asyncio.Event, *, drain_timeout: float = 60) -> None:
        """Foreground entry for the existing placement/supervision owner."""
        drain_timeout = positive_seconds(drain_timeout)
        if self._started or self._closed:
            raise RuntimeError("watch service instance already used")
        if stop.is_set():
            return
        # Reserve ownership before yielding to either startup or another caller.
        self._begin_start()
        startup = asyncio.create_task(self._adopt(stop))
        stopped = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait({startup, stopped}, return_when=asyncio.FIRST_COMPLETED)
            if stop.is_set():
                return
            await startup
            done, _ = await asyncio.wait(
                {*self._tasks, stopped}, return_when=asyncio.FIRST_COMPLETED,
            )
            if stopped not in done:
                for task in done:
                    await task
                raise RuntimeError("watch service unit stopped")
        finally:
            self._withdraw()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + drain_timeout
            for task in (startup, stopped):
                if not task.done():
                    task.cancel()
            done, pending = await asyncio.wait({startup, stopped}, timeout=drain_timeout)
            await asyncio.gather(*done, return_exceptions=True)
            remaining = deadline - loop.time()
            if pending or remaining <= 0:
                raise TimeoutError("watch service is not drained")
            await self.close(timeout=remaining)
