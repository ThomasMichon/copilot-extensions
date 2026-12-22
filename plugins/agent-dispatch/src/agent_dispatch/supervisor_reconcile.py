"""Bounded discovery, provider and receipt waits for the singleton master."""

from __future__ import annotations

import copy
import logging
import time
import threading
from collections import deque
from collections.abc import Callable
from concurrent.futures import (
    CancelledError, Executor, Future, ThreadPoolExecutor, TimeoutError,
)
from typing import TYPE_CHECKING, Any, Literal, cast

from .companion import CompanionIndeterminate
from .supervisor_sources import SupervisorSources

if TYPE_CHECKING:
    from .companion import CompanionController, CompanionResolution
    from .supervisor_registration import ManagedUnit

log = logging.getLogger("agent-dispatch.supervisor-daemon")


class BoundedReconciliation(SupervisorSources):
    """Internal master mixin; futures remain in the existing shutdown accounting."""

    if TYPE_CHECKING:
        _cycle_count: int
        _companion_controller: CompanionController | None
        _companion_resolutions: dict[str, CompanionResolution]
        _managed_uncertain: set[str]
        _managed_runtime_inflight: set[Future[Any]]
        _managed_cleanup_future: Future[Any] | None
        _shutdown_waited_futures: set[Future[Any]]
        _shutdown_drained: bool
        _units: dict[str, ManagedUnit]

        def _companion(self) -> CompanionController: ...

    def _init_bounded_reconciliation(self) -> None:
        self._reconcile_deadline: float | None = None
        self._reconcile_token: object | None = None
        self._receipt_reconcile_future: Future[Any] | None = None
        self._receipt_executor: Executor | None = None
        self._read_executor: Executor | None = None
        self._publication_executor: Executor | None = None
        self._provider_executor: Executor | None = None
        self._inventory_executor: Executor | None = None
        self._progress_executor: ThreadPoolExecutor | None = None
        self._progress_future: Future[None] | None = None
        self._progress_worker_active: bool = False
        self._cycle_status_executor: ThreadPoolExecutor | None = None
        self._cycle_status_future: Future[None] | None = None
        self._cycle_status_worker_active: bool = False
        self._progress_latest: dict[str, Any] | None = None
        self._progress_cache: dict[str, Any] | None = None
        self._status_callback: Callable[[dict[str, Any]], None] | None = None
        self._status_latest: tuple[Any, Callable[[Any], None], int] | None = None
        self._runtime_status_latest: (
            tuple[Any, Callable[[Any], None], int, Callable[[int], None] | None] | None
        ) = None
        self._handoff_phase_latest: tuple[str | None, Callable[[str | None], None]] | None = None
        self._status_start_latest: tuple[int, float, Callable[[int, float], None]] | None = None
        self._cycle_status_events: deque[
            tuple[int, Literal["start", "failure"], Callable[[int], None]]
        ] = deque(maxlen=2)
        self._cycle_start_latest: tuple[int, float] | None = None
        self._cycle_start_latest_callback: tuple[int, Callable[[int], None]] | None = None
        self._cycle_start_unwritten: deque[int] = deque(maxlen=2)
        self._first_cycle_failed = False
        self._first_cycle_completed = False
        self._progress_lock = threading.Lock()
        self._retired_bounded_executors: list[Executor] = []
        self._declaration_publisher: Any | None = None
        self._resolution_futures: dict[str, tuple[str | None, Future[Any]]] = {}
        self._selection_futures: dict[str, tuple[str | None, Future[Any]]] = {}
        self._discovery_futures: dict[str, Future[Any]] = {}
        self._discovery_attempts: dict[str, int] = {}
        self._init_source_collection()
        self._progress_callback: Callable[[dict[str, Any]], None] | None = None
        self._phase_name: str = "idle"
        self._progress_warning_after: dict[str, float] = {}

    def _shutdown_bounded_pools(self, drained: bool) -> None:
        for retired in self._retired_bounded_executors:
            retired.shutdown(wait=False, cancel_futures=True)
        if not any(not future.done() for future in self._probe_inflight):
            self._retired_bounded_executors.clear()
        for field in (
            "_receipt_executor", "_read_executor", "_publication_executor",
            "_provider_executor", "_inventory_executor", "_progress_executor",
            "_cycle_status_executor",
        ):
            pool = getattr(self, field)
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)
                if not drained:
                    self._retired_bounded_executors.append(pool)
                setattr(self, field, None)

    def _phase(self, phase: str) -> None:
        self._phase_name = phase
        with self._progress_lock:
            self._progress_latest = {
                "phase": phase, "observed_at": self.clock(), "cycle_id": self._cycle_count,
            }
        self._start_progress_worker()

    def _start_progress_worker(self) -> None:
        with self._progress_lock:
            previous = self._progress_future
            if self._progress_worker_active:
                if previous is None or not previous.done():
                    return
                self._progress_worker_active = False
            if previous is not None and previous.done() and not previous.cancelled():
                try:
                    previous.result()
                except Exception as exc:
                    self._warn_progress_failure("progress-worker-unavailable", exc)
            try:
                if self._progress_executor is None:
                    self._progress_executor = ThreadPoolExecutor(
                        max_workers=1, thread_name_prefix="dispatch-progress",
                    )
                self._progress_worker_active = True
                self._progress_future = self._progress_executor.submit(self._publish_progress)
            except RuntimeError as exc:
                self._progress_worker_active = False
                if self._progress_executor is not None:
                    self._progress_executor.shutdown(wait=False, cancel_futures=True)
                    self._progress_executor = None
                self._warn_progress_failure("progress-worker-unavailable", exc)
                return
            self._probe_inflight.add(self._progress_future)

    def _start_cycle_status_worker(self) -> None:
        with self._progress_lock:
            previous = self._cycle_status_future
            if self._cycle_status_worker_active:
                if previous is None or not previous.done():
                    return
                self._cycle_status_worker_active = False
            if previous is not None and previous.done() and not previous.cancelled():
                try:
                    previous.result()
                except Exception as exc:
                    self._warn_progress_failure("status-worker-unavailable", exc)
            try:
                if self._cycle_status_executor is None:
                    self._cycle_status_executor = ThreadPoolExecutor(
                        max_workers=1, thread_name_prefix="dispatch-status",
                    )
                self._cycle_status_worker_active = True
                self._cycle_status_future = self._cycle_status_executor.submit(
                    self._publish_cycle_status,
                )
            except RuntimeError as exc:
                self._cycle_status_worker_active = False
                if self._cycle_status_executor is not None:
                    self._cycle_status_executor.shutdown(wait=False, cancel_futures=True)
                    self._cycle_status_executor = None
                self._warn_progress_failure("status-worker-unavailable", exc)
                return
            self._probe_inflight.add(self._cycle_status_future)

    @property
    def first_cycle_failed(self) -> bool:
        with self._progress_lock:
            return self._first_cycle_failed

    def queue_final_status(self, summary: Any, callback: Callable[[Any], None]) -> None:
        self._queue_final_status(
            summary, lambda _cycle_id, _started_at: callback,
        )

    def queue_final_runtime_status(
        self, summary: Any, callback: Callable[[Any, int, float | None], None],
    ) -> None:
        summary.completed_at = self.clock()
        with self._progress_lock:
            cycle_id = self._cycle_count
            cycle_start = self._cycle_start_latest
            started_at = cycle_start[1] if cycle_start is not None and cycle_start[0] == cycle_id else None
            start_replay = (
                self._cycle_start_latest_callback[1]
                if self._cycle_start_latest_callback is not None
                and self._cycle_start_latest_callback[0] == cycle_id
                else None
            )

            def publish(completed: Any) -> None:
                callback(completed, cycle_id, started_at)

            self._runtime_status_latest = (summary, publish, cycle_id, start_replay)
            self._progress_latest = {
                "phase": "complete", "observed_at": summary.completed_at,
                "cycle_id": cycle_id,
            }
        self._start_cycle_status_worker()
        self._start_progress_worker()

    def _queue_final_status(
        self, summary: Any,
        callback_factory: Callable[[int, float | None], Callable[[Any], None]],
    ) -> None:
        summary.completed_at = self.clock()
        with self._progress_lock:
            cycle_id = self._cycle_count
            cycle_start = self._cycle_start_latest
            started_at = cycle_start[1] if cycle_start is not None and cycle_start[0] == cycle_id else None
            self._status_latest = (
                summary, callback_factory(cycle_id, started_at), cycle_id,
            )
            self._progress_latest = {
                "phase": "complete", "observed_at": summary.completed_at,
                "cycle_id": cycle_id,
            }
        self._start_progress_worker()

    def queue_cycle_start(
        self, cycle_id: int, started_at: float,
        callback: Callable[[int, float], None],
    ) -> None:
        def publish_start(event_cycle_id: int) -> None:
            callback(event_cycle_id, started_at)

        with self._progress_lock:
            self._cycle_start_latest = (cycle_id, started_at)
            self._cycle_start_latest_callback = (cycle_id, publish_start)
            self._queue_cycle_status_event(cycle_id, "start", publish_start)
            self._progress_latest = {"phase": "starting", "observed_at": started_at, "cycle_id": cycle_id}
        self._start_cycle_status_worker()
        self._start_progress_worker()

    def queue_cycle_failure(
        self, cycle_id: int, callback: Callable[[int], None],
    ) -> None:
        """Publish failure after the matching cycle start."""
        with self._progress_lock:
            if not self._first_cycle_completed:
                self._first_cycle_failed = True
            self._queue_cycle_status_event(cycle_id, "failure", callback)
            self._progress_latest = {
                "phase": "failed", "observed_at": self.clock(), "cycle_id": cycle_id,
            }
        self._start_cycle_status_worker()
        self._start_progress_worker()

    def queue_handoff_phase(
        self,
        phase_value: str | None,
        callback: Callable[[str | None], None],
    ) -> None:
        """Queue a best-effort handoff_phase update on the tracked status worker."""
        with self._progress_lock:
            self._handoff_phase_latest = (phase_value, callback)
        self._start_cycle_status_worker()

    def _queue_cycle_status_event(
        self, cycle_id: int, kind: Literal["start", "failure"],
        callback: Callable[[int], None],
    ) -> None:
        if any(event[0] > cycle_id for event in self._cycle_status_events):
            return
        pending = [
            event for event in self._cycle_status_events
            if event[0] == cycle_id and event[1] != kind
        ]
        pending.append((cycle_id, kind, callback))
        pending.sort(key=lambda event: (event[0], event[1] != "start"))
        self._cycle_status_events.clear()
        self._cycle_status_events.extend(pending)

    def _publish_progress(self) -> None:
        while True:
            status_future = self._cycle_status_future
            if status_future is not None:
                try:
                    status_future.result()
                except Exception as exc:
                    self._warn_progress_failure("status-worker-unavailable", exc)
            with self._progress_lock:
                pending_status = self._status_latest
                queued_start = self._status_start_latest
                if pending_status is not None and pending_status[2] < self._cycle_count:
                    self._status_latest = None
                    pending_status = None
                status = (
                    pending_status
                    if pending_status is not None
                    and queued_start is None
                    else None
                )
                if status is not None:
                    self._status_latest = None
                    start = None
                elif queued_start is not None:
                    start = queued_start
                    self._status_start_latest = None
                else:
                    start = None
                snapshot = self._progress_latest
                ordered_cycle = (
                    status[2] if status is not None
                    else start[0] if start is not None
                    else None
                )
                if (
                    snapshot is not None and ordered_cycle is not None
                    and ordered_cycle < snapshot["cycle_id"]
                ):
                    snapshot = None
                elif snapshot is not None:
                    self._progress_latest = None
                if snapshot is None and status is None and start is None:
                    self._progress_worker_active = False
                    return
            if start is not None:
                try:
                    cycle_id, started_at, start_callback = start
                    start_callback(cycle_id, started_at)
                except (OSError, ValueError, TypeError, RuntimeError) as exc:
                    self._warn_progress_failure("publication-unavailable", exc)
            if snapshot is not None:
                try:
                    controller = self._companion_controller
                    operations = getattr(controller, "receipt_operation_progress", None)
                    if controller is None:
                        snapshot.update(receipt_operations=None, observation_error="receipt-progress-pending")
                    elif not callable(operations):
                        snapshot.update(receipt_operations=None, observation_error="receipt-progress-unsupported")
                    else:
                        snapshot["receipt_operations"] = operations()
                except (OSError, ValueError, TypeError, RuntimeError) as exc:
                    self._warn_progress_failure("receipt-progress-unavailable", exc)
                    snapshot.update(receipt_operations=None, observation_error="receipt-progress-unavailable")
                self._progress_cache = snapshot
                if self._progress_callback is not None:
                    try:
                        self._progress_callback(snapshot)
                    except (OSError, ValueError, TypeError, RuntimeError) as exc:
                        self._warn_progress_failure("publication-unavailable", exc)
            if status is not None:
                try:
                    summary, status_callback, cycle_id = status
                    status_callback(summary)
                except (OSError, ValueError, TypeError, RuntimeError) as exc:
                    self._warn_progress_failure("publication-unavailable", exc)
                else:
                    if cycle_id > 0:
                        with self._progress_lock:
                            self._first_cycle_completed = True
                            self._first_cycle_failed = False

    def _publish_cycle_status(self) -> None:
        while True:
            with self._progress_lock:
                pending_status = self._runtime_status_latest
                queued_event = self._cycle_status_events[0] if self._cycle_status_events else None
                status = (
                    pending_status
                    if pending_status is not None
                    and (queued_event is None or pending_status[2] < queued_event[0])
                    else None
                )
                if status is not None:
                    self._runtime_status_latest = None
                    status_event = None
                    handoff_update = None
                else:
                    status_event = (
                        self._cycle_status_events.popleft()
                        if self._cycle_status_events else None
                    )
                    pending_handoff = getattr(self, "_handoff_phase_latest", None)
                    if status_event is None and pending_handoff is not None:
                        handoff_update = pending_handoff
                        self._handoff_phase_latest = None
                    else:
                        handoff_update = None
                if status is None and status_event is None and handoff_update is None:
                    self._cycle_status_worker_active = False
                    break
            if handoff_update is not None:
                phase_value, phase_callback = handoff_update
                try:
                    phase_callback(phase_value)
                except (OSError, ValueError, TypeError, RuntimeError) as exc:
                    self._warn_progress_failure("publication-unavailable", exc)
            if status_event is not None:
                event_cycle_id, event_kind, event_callback = status_event
                try:
                    event_callback(event_cycle_id)
                except OSError as exc:
                    if event_kind != "failure":
                        if event_kind == "start":
                            with self._progress_lock:
                                if event_cycle_id not in self._cycle_start_unwritten:
                                    self._cycle_start_unwritten.append(event_cycle_id)
                        self._warn_progress_failure("publication-unavailable", exc)
                        continue
                    log.warning(
                        "supervisor cycle failure status write failed; retrying once "
                        "(cycle_id=%d, error_type=%s)",
                        event_cycle_id, type(exc).__name__,
                    )
                    try:
                        event_callback(event_cycle_id)
                    except (OSError, ValueError, TypeError, RuntimeError) as retry_error:
                        self._warn_progress_failure("publication-unavailable", retry_error)
                    else:
                        log.warning(
                            "supervisor cycle failure status write recovered on retry "
                            "(cycle_id=%d)",
                            event_cycle_id,
                        )
                except (ValueError, TypeError, RuntimeError) as exc:
                    if event_kind == "start":
                        with self._progress_lock:
                            if event_cycle_id not in self._cycle_start_unwritten:
                                self._cycle_start_unwritten.append(event_cycle_id)
                    self._warn_progress_failure("publication-unavailable", exc)
                else:
                    if event_kind == "start":
                        with self._progress_lock:
                            if event_cycle_id in self._cycle_start_unwritten:
                                self._cycle_start_unwritten.remove(event_cycle_id)
            if status is not None:
                summary, status_callback, cycle_id, start_replay = status
                with self._progress_lock:
                    needs_replay = cycle_id in self._cycle_start_unwritten
                if needs_replay and start_replay is not None:
                    try:
                        start_replay(cycle_id)
                    except (OSError, ValueError, TypeError, RuntimeError) as exc:
                        self._warn_progress_failure("publication-unavailable", exc)
                        continue
                    with self._progress_lock:
                        if cycle_id in self._cycle_start_unwritten:
                            self._cycle_start_unwritten.remove(cycle_id)
                try:
                    status_callback(summary)
                except RuntimeError as exc:
                    if (
                        "matching cycle-start" in str(exc)
                        and start_replay is not None
                    ):
                        try:
                            start_replay(cycle_id)
                            status_callback(summary)
                        except (OSError, ValueError, TypeError, RuntimeError) as retry_exc:
                            self._warn_progress_failure("publication-unavailable", retry_exc)
                            continue
                        with self._progress_lock:
                            if cycle_id in self._cycle_start_unwritten:
                                self._cycle_start_unwritten.remove(cycle_id)
                    else:
                        self._warn_progress_failure("publication-unavailable", exc)
                        continue
                except (OSError, ValueError, TypeError) as exc:
                    self._warn_progress_failure("publication-unavailable", exc)
                    continue
                if cycle_id > 0:
                    with self._progress_lock:
                        self._first_cycle_completed = True
                        self._first_cycle_failed = False
        with self._progress_lock:
            has_progress = (
                self._progress_latest is not None
                or self._status_latest is not None
                or self._status_start_latest is not None
            )
        if has_progress:
            self._start_progress_worker()

    def _warn_progress_failure(self, reason: str, exc: Exception) -> None:
        now = time.monotonic()
        if now < self._progress_warning_after.get(reason, float("-inf")):
            return
        self._progress_warning_after[reason] = now + 30.0
        error_type = (
            "io" if isinstance(exc, OSError)
            else "invalid-observation" if isinstance(exc, (ValueError, TypeError))
            else "runtime-state"
        )
        log.warning(
            "supervisor optional progress unavailable: reason=%s error_type=%s",
            reason, error_type,
        )

    def progress_snapshot(self) -> dict[str, Any]:
        snapshot = {
            "phase": self._phase_name, "observed_at": self.clock(),
            "cycle_id": self._cycle_count,
        }
        cached = self._progress_cache
        if cached is not None and cached["cycle_id"] == self._cycle_count:
            snapshot.update({key: cached[key] for key in ("receipt_operations", "observation_error") if key in cached})
            snapshot["receipt_observed_at"] = cached["observed_at"]
        else:
            snapshot.update(receipt_operations=None, observation_error="receipt-progress-pending")
        return snapshot

    def _provider_pool(self) -> Executor:
        if self._provider_executor is None:
            self._provider_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="dispatch-provider")
        return self._provider_executor

    def _inventory_pool(self) -> Executor:
        if self._inventory_executor is None:
            self._inventory_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dispatch-inventory")
        return self._inventory_executor

    def _prime_receipt_inventory(self, adopted: set[str]) -> None:
        try:
            self._reconcile_companion_receipts(adopted)
        except (OSError, ValueError, RuntimeError) as exc:
            log.warning("receipt inventory unavailable: error_type=%s", type(exc).__name__)

    def _track_companion_receipt_futures(self, controller: Any) -> None:
        inventory = getattr(controller, "receipt_futures", None)
        if callable(inventory):
            self._probe_inflight.update(inventory())

    def _publish_declarations(self, registrations: list[dict[str, Any]]) -> set[str]:
        from .supervisor_daemon_registration_publish import BoundedDeclarationPublisher

        if self._declaration_publisher is None:
            publisher_factory = cast(
                Callable[[], BoundedDeclarationPublisher], BoundedDeclarationPublisher,
            )
            self._declaration_publisher = publisher_factory()
        if self._publication_executor is None:
            self._publication_executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="dispatch-publication",
            )
        deadline = self._source_read_deadline()
        try:
            return self._declaration_publisher.poll(
                self.client, registrations, executor=self._publication_executor,
                deadline=deadline if deadline is not None
                else time.monotonic() + self._reconcile_call_budget,
            )
        finally:
            if self._declaration_publisher.future is not None:
                self._probe_inflight.add(self._declaration_publisher.future)
                self._track_pool_metadata_future(self._declaration_publisher.future)

    def _receipt_pool(self) -> Executor:
        if self._receipt_executor is None:
            self._receipt_executor = ThreadPoolExecutor(
                max_workers=2, thread_name_prefix="dispatch-receipt",
            )
        return self._receipt_executor

    def _read_pool(self) -> Executor:
        if self._read_executor is None:
            self._read_executor = ThreadPoolExecutor(
                max_workers=4, thread_name_prefix="dispatch-discovery",
            )
        return self._read_executor

    def _invalidate_absent_companion_resolutions(self, present: set[str]) -> None:
        for cache in (self._resolution_futures, self._selection_futures):
            for rid in set(cache) - present:
                _, future = cache[rid]
                future.cancel()
                if future.done():
                    cache.pop(rid)
                else:
                    cache[rid] = (None, future)

    def _resolve_companion(
        self, rid: str, registration: dict[str, Any], authority: str,
    ) -> Any:
        return self._bounded_companion_read(
            self._resolution_futures, rid, authority,
            lambda: self._companion().resolve(
                copy.deepcopy(registration), machine=self.machine, env=self.env,
            ),
            subject="companion provider",
        )

    def _selected_managed(self, rid: str, authority: str) -> Any:
        return self._bounded_companion_read(
            self._selection_futures, rid, authority,
            lambda: self._companion().selected_managed(rid),
            subject="managed selection",
        )

    def _bounded_companion_read(
        self, cache: dict[str, tuple[str | None, Future[Any]]], rid: str, authority: str,
        read: Callable[[], Any], *, subject: str,
    ) -> Any:
        if self._reconcile_deadline is None:
            return read()
        entry = cache.get(rid)
        if entry is not None and entry[0] != authority:
            entry[1].cancel()
            if not entry[1].done():
                cache[rid] = (None, entry[1])
                raise CompanionIndeterminate(f"prior {subject} remains pending")
            cache.pop(rid)
            entry = None
        if entry is None:
            future = self._provider_pool().submit(read)
            self._probe_inflight.add(future)
            cache[rid] = (authority, future)
        else:
            future = entry[1]
        try:
            return future.result(timeout=max(0.0, self._reconcile_deadline - time.monotonic()))
        except CancelledError as exc:
            raise CompanionIndeterminate(f"{subject} observation was cancelled") from exc
        except TimeoutError as exc:
            raise CompanionIndeterminate(f"{subject} remains pending") from exc
        finally:
            if future.done():
                cache.pop(rid, None)

    def _reconcile_companion_receipts(self, adopted: set[str]) -> None:
        controller = self._companion()
        deadline = (
            self._reconcile_deadline if self._reconcile_deadline is not None
            else time.monotonic() + self._reconcile_call_budget
        )
        inventory = getattr(controller, "request_receipt_inventory", None)
        if callable(inventory):
            try:
                self._managed_uncertain.update(inventory(
                    adopted, inventory_executor=self._inventory_pool(), executor=self._receipt_pool(),
                    deadline=deadline,
                    operation_budget=self._reconcile_call_budget,
                    cycle_tag=self._reconcile_token,
                    availability_executor=self._provider_pool(),
                ))
            finally:
                self._track_companion_receipt_futures(controller)
            return
        bounded = getattr(controller, "reconcile_receipts_bounded", None)
        if callable(bounded):
            try:
                self._managed_uncertain.update(bounded(
                    adopted, executor=self._receipt_pool(),
                    deadline=deadline,
                ))
            finally:
                self._track_companion_receipt_futures(controller)
            return
        if self._receipt_reconcile_future is None:
            self._receipt_reconcile_future = self._receipt_pool().submit(
                self._companion().reconcile_receipts, adopted,
            )
            self._probe_inflight.add(self._receipt_reconcile_future)
        try:
            self._receipt_reconcile_future.result(timeout=max(
                0.0, deadline - time.monotonic(),
            ))
        except TimeoutError:
            if self._receipt_reconcile_future.done():
                raise
            log.warning("companion receipt reconciliation remains pending")
        finally:
            if self._receipt_reconcile_future.done():
                self._receipt_reconcile_future = None

    def _withdraw_stopped_managed(self, desired: dict[str, dict[str, Any]]) -> None:
        from .registrations import RegistrationKind

        adopted = set(self._companion_resolutions) | {
            rid for rid, unit in self._units.items()
            if unit.kind == RegistrationKind.PLUGIN_COMPANION
        } | (self._managed_uncertain & set(desired))
        try:
            self._reconcile_companion_receipts(adopted)
        except (CompanionIndeterminate, OSError, ValueError, RuntimeError) as exc:
            log.warning("stopped companion receipt withdrawal remains pending: error_type=%s", type(exc).__name__)
