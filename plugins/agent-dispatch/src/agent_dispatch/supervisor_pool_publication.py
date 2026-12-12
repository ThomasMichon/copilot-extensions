"""Source-only preparation under the existing supervisor's actual singleton."""

from __future__ import annotations

import copy
import logging
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from .pool_publication_custody import (
    PoolCatalogRead, PoolMetadataRequest, PoolPublicationError,
    PoolPublicationInputs, PoolPublisherCustody,
)
from .pool_source_snapshot import DeclarationRead, local_input_revision
from .single_instance import SingleInstance, SingletonAdmissionError, lock_path_for
from .supervisor_pool_sender import SupervisorPoolSender

log = logging.getLogger("agent-dispatch.supervisor-daemon")


class SupervisorPoolPublication(SupervisorPoolSender):
    """Per-scope preparation/sending under the master's existing acquisition."""

    if TYPE_CHECKING:
        machine: str | None
        env: str
        client: Any
        declared_source: Callable[[], Iterable[Any]] | None
        overrides_source: Callable[[], Mapping[str, dict[str, Any]]] | None
        _lock: Any
        _reconcile_deadline: float | None
        _reconcile_token: object | None
        _pool_capture_deadline: ContextVar[float | None]
        _reconcile_call_budget: float
        _source_collection_lock: Any
        _source_observations: dict[str, Any]
        _pool_source_snapshot: Any
        _effective_registrations: Callable[[], dict[str, dict[str, Any]]]
        _bounded_read: Callable[[str, Callable[..., Any]], Any]
        _prune_probe_inflight: Callable[[], None]
        _read_source_declarations: Callable[[Callable[[], Iterable[Any]]], Iterable[Any]]
        _read_source_overrides: Callable[[], Mapping[str, dict[str, Any]]]

    def _init_pool_publication(self) -> None:
        self._pool_publisher_custody: PoolPublisherCustody | None = None
        self._pool_cycle_desired: tuple[object, dict[str, dict[str, Any]]] | None = None
        self._init_pool_sender()

    def _consume_pool_desired(self) -> dict[str, dict[str, Any]]:
        """Reuse desired registrations collected by ``reconcile_pool_metadata`` in this cycle."""
        cached = getattr(self, "_pool_cycle_desired", None)
        self._pool_cycle_desired = None
        token = getattr(self, "_reconcile_token", None)
        if cached is not None and token is not None and cached[0] is token:
            return copy.deepcopy(cached[1])
        return self._effective_registrations()

    def _build_lock(self) -> SingleInstance:
        from . import supervisor_daemon as _supervisor_daemon
        from .config import run_dir

        scope = getattr(_supervisor_daemon, "supervisor_lease_scope")(self.machine, self.env)
        return SingleInstance(lock_path_for(run_dir(), scope))

    def acquire_singleton(self) -> bool:
        """Acquire this machine/environment's crash-safe OS lock, or stand down."""
        if self._lock is None:
            self._lock = self._build_lock()
        return bool(self._lock.acquire())

    def release_singleton(self) -> None:
        """Release this daemon's single-instance lock (best-effort)."""
        if self._lock is None:
            return
        try:
            self._lock.release()
        except Exception:  # pragma: no cover -- best-effort
            log.exception("error releasing supervisor lock")

    def _pool_lock(self) -> SingleInstance:
        lock = self._lock
        if (
            not isinstance(lock, SingleInstance)
            or lock.lock_path != self._build_lock().lock_path
        ):
            raise SingletonAdmissionError("pool metadata requires this scope's actual singleton acquisition")
        return lock

    @contextmanager
    def _pool_preparation_boundary(self) -> Iterator[tuple[SingleInstance, str]]:
        deadline = self._pool_capture_deadline.get()
        token = None
        if deadline is None:
            deadline = time.monotonic() + self._reconcile_call_budget
            token = self._pool_capture_deadline.set(deadline)
        try:
            lock = self._pool_lock()
            with lock.guard_current_acquisition(deadline=deadline) as acquisition:
                if not self._source_collection_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                    raise PoolPublicationError("pool source collection lock deadline exhausted")
                try:
                    if time.monotonic() >= deadline:
                        raise PoolPublicationError("pool preparation deadline exhausted")
                    yield lock, acquisition
                finally:
                    self._source_collection_lock.release()
        finally:
            if token is not None:
                self._pool_capture_deadline.reset(token)

    def _read_pool_local_inputs(self) -> tuple[str, bool]:
        from .registrar_reconcile import declared_registrations

        source = self._read_source_declarations(self.declared_source) if self.declared_source is not None else None
        declarations = declared_registrations(
            list(source) if source is not None else [], machine=self.machine, env=self.env,
        )
        complete = source is None or isinstance(source, DeclarationRead) and source.complete
        overrides = self._read_source_overrides()
        return local_input_revision(copy.deepcopy(declarations), copy.deepcopy(dict(overrides))), complete

    def capture_pool_publication_inputs(self) -> PoolPublicationInputs:
        """Bounded optimistic source rechecks; never send an enrollment/write.

        A matching digest is observed coherence, not an atomic filesystem fence.
        External file writers and configured-cohort admission still need their
        own integration before any production caller can use these inputs.
        """
        with self._pool_preparation_boundary() as (lock, acquisition):
            self._pool_cycle_desired = None
            client = self.client
            target = getattr(client, "base_url", None)
            reasons = []
            catalog = None
            local_recheck_revision = None
            try:
                self._prune_probe_inflight()
                before = self._bounded_read("pool-catalog-before", self.client.pool_catalog_metadata)
                before = PoolCatalogRead.from_dict(before)
                if self._source_observations["pool-catalog-before"].state != "fresh":
                    reasons.append("coordinator-input-read-not-fresh")
                    raise PoolPublicationError("pool metadata requires a fresh initial queue observation")
                self._require_pool_metadata_target(client, before)
                try:
                    collected_desired = self._effective_registrations()
                    snapshot = self._pool_source_snapshot
                    revision, complete = self._bounded_read("pool-local-recheck", self._read_pool_local_inputs)
                    if self._source_observations["pool-local-recheck"].state == "fresh":
                        local_recheck_revision = revision
                    if self._source_observations["pool-local-recheck"].state != "fresh" or not complete:
                        reasons.append("local-input-recheck-not-fresh")
                    if revision != snapshot.observation_revision:
                        reasons.append("local-inputs-changed")
                except Exception as exc:
                    collected_desired = None
                    log.warning("pool local input capture unavailable: error_type=%s", type(exc).__name__)
                    reasons.append("local-input-capture-unavailable")
                after = self._bounded_read("pool-catalog-after", self.client.pool_catalog_metadata)
                catalog = PoolCatalogRead.from_dict(after)
                if self._source_observations["pool-catalog-after"].state != "fresh":
                    reasons.append("coordinator-input-recheck-not-fresh")
                if before != catalog:
                    reasons.append("coordinator-inputs-changed")
                if self.client is not client or getattr(client, "base_url", None) != target:
                    reasons.append("coordinator-client-target-changed")
                if not catalog.permits_scope(self.machine or "", self.env):
                    reasons.append("coordinator-configured-cohort-unavailable-or-excluded")
                reasons.extend(self._pool_source_snapshot.reasons)
                token = getattr(self, "_reconcile_token", None)
                if (
                    collected_desired is not None
                    and token is not None
                    and "local-inputs-changed" not in reasons
                    and "coordinator-inputs-changed" not in reasons
                ):
                    self._pool_cycle_desired = (token, copy.deepcopy(collected_desired))
            except Exception as exc:
                # This observation authorizes no effects; failures remain explicit.
                log.warning("pool publication input capture unavailable: error_type=%s", type(exc).__name__)
                reasons.append("coordinator-input-capture-unavailable")
            finally:
                self._prune_probe_inflight()
            if self._pool_lock() is not lock:
                raise SingletonAdmissionError("pool source capture changed the singleton scope")
            return PoolPublicationInputs(
                self.machine or "", self.env, acquisition, self._pool_source_snapshot,
                catalog, tuple(sorted(set(reasons))), local_recheck_revision,
            )

    def prepare_pool_metadata_request(self) -> PoolMetadataRequest:
        """Capture and retain one original request without issuing a write RPC."""
        with self._pool_preparation_boundary() as (_lock, acquisition):
            if self._pool_publisher_custody is None:
                self._pool_publisher_custody = PoolPublisherCustody(acquisition)
            custody = self._pool_publisher_custody
            if custody.publisher_id != acquisition or custody.pending is not None:
                raise PoolPublicationError("original pool publisher custody remains unsettled")
            client = self.client
            target = getattr(client, "base_url", None)
            inputs = self.capture_pool_publication_inputs()
            if self.client is not client or getattr(client, "base_url", None) != target:
                raise PoolPublicationError("pool metadata coordinator client changed during preparation")
            self._require_pool_metadata_target(client, inputs.catalog)
            self._close_retained_pool_metadata_client()
            request = custody.prepare(inputs)
            self._bind_pool_metadata_request(request, client)
            return request

    def reconcile_pool_metadata(self) -> None:
        """One opt-in metadata operation, inside the existing reconcile budget."""
        deadline = self._reconcile_deadline
        if deadline is None:
            deadline = time.monotonic() + self._reconcile_call_budget
        token = self._pool_capture_deadline.set(deadline)
        request = None
        try:
            with self._pool_request_state(deadline):
                custody = self._pool_publisher_custody
                request = None if custody is None else custody.pending
            if request is None:
                request = self.prepare_pool_metadata_request()
            if request.expected_cohort_revision is None:
                raise PoolPublicationError("automatic publication requires the configured coordinator cohort")
            self.send_pool_metadata_request()
        except Exception as exc:
            log.warning("pool metadata reconciliation withheld: error_type=%s", type(exc).__name__)
            if request is not None:
                try:
                    self.discard_unaccepted_pool_metadata_request(request)
                except PoolPublicationError:
                    log.warning("pool metadata reconciliation retains its unresolved original request")
        finally:
            self._pool_capture_deadline.reset(token)
