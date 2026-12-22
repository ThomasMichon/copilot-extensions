"""The existing supervisor's declaration/direct/override reconciliation owner."""

from __future__ import annotations

import copy
import logging
import time
import threading
from copy import deepcopy as _deepcopy
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import CancelledError, Executor, Future, TimeoutError
from contextvars import ContextVar
from dataclasses import replace
from typing import TYPE_CHECKING, Any, TypeVar

from .companion import CompanionIndeterminate
from .pool_source_snapshot import (
    DeclarationRead, PoolSourceSnapshot, SourceObservation, SourceState, collect_pool_sources,
    local_input_revision,
)
from .supervisor_pool_publication import SupervisorPoolPublication
from .supervisor_registration import merge_registration_sources, registration_override_ids

if TYPE_CHECKING:
    from .client import DispatchClient
    from .supervisor_daemon_registration_publish import BoundedDeclarationPublisher

log = logging.getLogger("agent-dispatch.supervisor-daemon")
_ReadResult = TypeVar("_ReadResult")


def _wait_step(
    daemon: Any, step: float, wake_futures: tuple[Future[Any], ...],
) -> bool:
    """Sleep up to ``step`` seconds, returning True when any wake future finishes."""
    if not wake_futures:
        daemon.sleep(step)
        return False
    if daemon.sleep is time.sleep:
        if any(future.done() for future in wake_futures):
            return True
        from concurrent.futures import FIRST_COMPLETED, wait as wait_futures

        done, _ = wait_futures(wake_futures, timeout=step, return_when=FIRST_COMPLETED)
        return bool(done)
    daemon.sleep(step)
    return any(future.done() for future in wake_futures)


class SupervisorSources(SupervisorPoolPublication):
    """Internal mixin; snapshots add no publisher, allocator or execution owner."""

    if TYPE_CHECKING:
        client: DispatchClient
        machine: str | None
        env: str
        clock: Callable[[], float]
        declared_source: Callable[[], Iterable[Any]] | None
        overrides_source: Callable[[], Mapping[str, dict[str, Any]]] | None
        _reconcile_deadline: float | None
        _discovery_futures: dict[str, Future[Any]]
        _discovery_attempts: dict[str, int]
        _probe_inflight: set[Future[Any]]
        _declaration_publisher: BoundedDeclarationPublisher | None
        _last_declared: list[dict[str, Any]] | None
        _published_declared_ids: set[str]
        _last_merge_diagnostics: tuple[tuple[str, ...], tuple[str, ...]]
        _read_pool: Callable[[], Executor]
        _publish_declarations: Callable[[list[dict[str, Any]]], set[str]]

    def _init_source_collection(self) -> None:
        self._source_collection_lock = threading.RLock()
        self._declaration_reader_lock = threading.Lock()
        self._override_reader_lock = threading.Lock()
        self._pool_capture_deadline: ContextVar[float | None] = ContextVar("pool_capture_deadline", default=None)
        self._local_source_inputs: dict[str, object] = {}
        self._last_override_veto: set[str] | None = None
        self._init_pool_publication()
        self._last_store_registrations: list[dict[str, Any]] | None = None
        self._source_attempt = 0
        self._timed_out_discovery_futures: set[Future[Any]] = set()
        self._source_observations: dict[str, SourceObservation] = {}
        self._last_pool_source_reasons: tuple[str, ...] | None = None
        self._pool_source_snapshot: PoolSourceSnapshot = collect_pool_sources(
            {}, machine=self.machine, env=self.env, attempt=0, observed_at=self.clock(),
            observations=(), reasons=("collection-pending",),
        )

    def pool_source_snapshot(self) -> PoolSourceSnapshot:
        """Inspect the latest collection without refreshing it or doing I/O."""
        return self._pool_source_snapshot

    def _observe_source(self, source: str, state: SourceState, reason: str = "") -> None:
        self._source_observations[source] = SourceObservation(source, state, reason)

    def _source_read_deadline(self) -> float | None:
        captured = self._pool_capture_deadline.get()
        return self._reconcile_deadline if captured is None else captured

    def _bounded_read(self, key: str, read: Callable[[], _ReadResult]) -> _ReadResult:
        self._observe_source(key, "pending")
        deadline = self._source_read_deadline()
        if deadline is None:
            # A new synchronous observation supersedes the cached result, not
            # the original operation's tracked lifetime in _probe_inflight.
            self._discovery_futures.pop(key, None)
            self._discovery_attempts.pop(key, None)
            try:
                result = read()
            except Exception:
                self._observe_source(key, "unavailable")
                raise
            self._observe_source(key, "fresh")
            return result
        future = self._discovery_futures.get(key)
        if future is None:
            future = self._start_bounded_read(key, read)
            delayed = False
        else:
            delayed = self._discovery_attempts.get(key) != self._source_attempt
        self._track_pool_metadata_future(future)
        try:
            result = future.result(timeout=max(0.0, deadline - time.monotonic()))
        except TimeoutError:
            if not future.done() or (not future.cancelled() and future.exception() is None):
                self._timed_out_discovery_futures.add(future)
            self._observe_source(key, "unavailable")
            raise
        except Exception:
            self._observe_source(key, "unavailable")
            raise
        else:
            self._observe_source(key, "delayed" if delayed else "fresh")
            return result
        finally:
            if future.done() and self._discovery_futures.get(key) is future:
                self._discovery_futures.pop(key, None)
                self._discovery_attempts.pop(key, None)

    def _read_source_declarations(self, read: Callable[[], Iterable[Any]]) -> Iterable[Any]:
        with self._declaration_reader_lock:
            source = read()
            values = tuple(source)
            return replace(source, declarations=values) if isinstance(source, DeclarationRead) else values

    def _read_source_overrides(self) -> Mapping[str, dict[str, Any]]:
        from . import overrides as ov

        with self._override_reader_lock:
            if self.overrides_source is not None:
                data = self.overrides_source()
                ov.validate_overrides(data)
            else:
                from .config import overrides_path

                data = ov.load_overrides(overrides_path(), strict=True)
            return {key: dict(record) for key, record in data.items()}

    def _start_bounded_read(self, key: str, read: Callable[[], Any]) -> Future[Any]:
        future = self._read_pool().submit(read)
        self._discovery_futures[key] = future
        self._discovery_attempts[key] = self._source_attempt
        self._probe_inflight.add(future)
        self._track_pool_metadata_future(future)
        return future

    def _prefetch_bounded_read(self, key: str, read: Callable[[], Any]) -> None:
        if self._source_read_deadline() is None or key in self._discovery_futures:
            return
        self._start_bounded_read(key, read)

    def _store_registrations(self) -> list[dict[str, Any]]:
        publisher = self._declaration_publisher
        epoch = publisher.withdrawal_epoch if publisher is not None else 0
        client = self.client

        def read() -> tuple[
            int, list[dict[str, Any]], list[dict[str, Any]],
        ]:
            registrations = client.list_registrations(
                machine=self.machine, env=self.env, include_paused=False,
            )
            return epoch, registrations, copy.deepcopy(registrations)

        try:
            started_epoch, registrations, snapshot = self._bounded_read("registrations", read)
        except (CancelledError, TimeoutError) as exc:
            if self._last_store_registrations is None:
                raise CompanionIndeterminate(
                    "registration discovery pending; no confirmed registry snapshot"
                ) from exc
            self._observe_source("registrations", "cached")
            log.warning(
                "registration discovery unavailable: error_type=%s; retaining confirmed registrations",
                type(exc).__name__,
            )
            return self._last_store_registrations
        if publisher is not None:
            cleared = publisher.observe_registry({reg["id"] for reg in registrations}, started_epoch)
            if cleared is None:
                self._observe_source("registrations", "cached", "prewithdrawal-observation")
                log.warning("registration discovery predates confirmed withdrawal; discarding stale snapshot")
                if self._last_store_registrations is None:
                    raise CompanionIndeterminate("registration discovery has no confirmed current snapshot")
                return self._last_store_registrations
            self._published_declared_ids.difference_update(cleared)
        self._last_store_registrations = snapshot
        return registrations

    def _declared(self) -> list[dict[str, Any]]:
        declared_source = self.declared_source
        if declared_source is None:
            self._observe_source("declarations", "fresh")
            self._local_source_inputs["declarations"] = []
            return []
        from .registrar_reconcile import declared_registrations

        def read() -> tuple[list[dict[str, Any]], bool, str, Iterable[Any]]:
            source = self._read_source_declarations(declared_source)
            registrations = declared_registrations(list(source), machine=self.machine, env=self.env)
            return (
                registrations, isinstance(source, DeclarationRead) and source.complete,
                source.reason if isinstance(source, DeclarationRead) else "source-completeness-unconfirmed",
                source,
            )

        try:
            registrations, complete, reason, source = self._bounded_read("declarations", read)
        except TimeoutError as exc:
            self._observe_source("declarations", "cached" if self._last_declared is not None else "pending")
            if self._last_declared is None:
                raise CompanionIndeterminate(
                    "declaration discovery pending; no confirmed declaration snapshot"
                ) from exc
            log.warning("declaration discovery remains pending; retaining confirmed declarations")
            return self._last_declared
        except Exception as exc:
            self._observe_source("declarations", "cached" if self._last_declared is not None else "unavailable")
            log.warning(
                "failed to read declared profile set: error_type=%s; retaining confirmed declarations",
                type(exc).__name__,
            )
            if self._last_declared is None:
                raise CompanionIndeterminate(
                    "declaration discovery unavailable; no confirmed declaration snapshot"
                ) from exc
            return self._last_declared
        if not complete:
            self._observe_source("declarations", "unconfirmed", reason)
        self._local_source_inputs["declarations"] = copy.deepcopy(registrations)
        self._last_declared = registrations
        self._published_declared_ids = self._publish_declarations(registrations)
        if (
            isinstance(source, DeclarationRead) and complete
            and self._source_observations["declarations"].state == "fresh"
            and self._pool_capture_deadline.get() is None
        ):
            self._reconcile_standing_sources(source)
            self._reconcile_standing_recovery()
        return registrations

    def _reconcile_standing_sources(self, source: DeclarationRead) -> None:
        from .single_instance import SingletonAdmissionError
        from .supervisor_standing_sources import reconcile_standing_sources

        if not source.source_observations:
            return
        deadline = self._reconcile_deadline
        if deadline is None:
            deadline = time.monotonic() + self._reconcile_call_budget
        client = self.client
        target = getattr(client, "base_url", None)
        try:
            lock = self._pool_lock()
            with lock.guard_current_acquisition(deadline=deadline) as acquisition:
                def before_write() -> None:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("standing source deadline exhausted")
                    if self._pool_lock() is not lock or lock.acquisition != acquisition:
                        raise SingletonAdmissionError("standing source singleton changed")
                    if self.client is not client or getattr(client, "base_url", None) != target:
                        raise SingletonAdmissionError("standing source coordinator changed")

                reconcile_standing_sources(source, client, deadline=deadline, before_write=before_write)
        except Exception as exc:
            log.warning("standing source reconciliation withheld: error_type=%s", type(exc).__name__)

    def _reconcile_standing_recovery(self) -> None:
        method = getattr(self.client, "recover_standing_batch", None)
        if not callable(method):
            return
        deadline = self._reconcile_deadline
        if deadline is None:
            deadline = time.monotonic() + self._reconcile_call_budget
        if time.monotonic() >= deadline:
            return
        try:
            lock = self._pool_lock()
            client = self.client
            with lock.guard_current_acquisition(deadline=deadline):
                if self.client is not client:
                    return
                result = method(
                    cursor=getattr(self, "_standing_recovery_cursor", None),
                    limit=1, deadline=deadline,
                )
                if result is None:
                    return
                cursor = result.get("next_cursor")
                if (
                    type(result.get("version")) is not int or result["version"] != 1
                    or not isinstance(result.get("reports"), list)
                    or cursor is not None and (not isinstance(cursor, str) or not cursor)
                ):
                    raise ValueError("standing recovery coordinator result is unconfirmed")
                self._standing_recovery_cursor = cursor
        except Exception as exc:
            log.warning("standing recovery held: error_type=%s", type(exc).__name__)

    def _overridden_off(self) -> set[str]:
        """Read the same veto once; preserve legacy behavior on failed reads."""
        from . import overrides as ov

        try:
            data = self._bounded_read("overrides", self._read_source_overrides)
        except (CancelledError, TimeoutError) as exc:
            self._observe_source("overrides", "cached" if self._last_override_veto is not None else "pending")
            if self._last_override_veto is None:
                raise CompanionIndeterminate(
                    "override discovery pending; no confirmed veto snapshot"
                ) from exc
            log.warning("override discovery pending; retaining confirmed vetoes")
            return set(self._last_override_veto)
        except ov.OverrideObservationError as exc:
            self._observe_source("overrides", "unavailable")
            log.warning("operator override observation malformed; retaining valid legacy vetoes")
            self._last_override_veto = ov.overridden_off_ids(exc.overrides)
            return set(self._last_override_veto)
        except Exception as exc:
            self._observe_source("overrides", "unavailable")
            log.warning("failed to read operator overrides; treating as none: error_type=%s", type(exc).__name__)
            return set()
        self._last_override_veto = ov.overridden_off_ids(data)
        try:
            self._local_source_inputs["overrides"] = _deepcopy(data)
        except Exception as exc:
            self._observe_source("overrides", "unconfirmed", "override-input-revision-unavailable")
            log.warning("override input revision unavailable; retaining vetoes: error_type=%s", type(exc).__name__)
        return set(self._last_override_veto)

    def _effective_registrations(self) -> dict[str, dict[str, Any]]:
        deadline = self._source_read_deadline()
        acquired = (
            self._source_collection_lock.acquire()
            if deadline is None else self._source_collection_lock.acquire(
                timeout=max(0.0, deadline - time.monotonic()),
            )
        )
        if not acquired:
            raise CompanionIndeterminate("effective source collection remains in progress")
        try:
            return self._collect_effective_registrations()
        finally:
            self._source_collection_lock.release()

    def _collect_effective_registrations(self) -> dict[str, dict[str, Any]]:
        self._source_attempt += 1
        self._timed_out_discovery_futures.clear()
        self._local_source_inputs = {}
        observed_at = self.clock()
        self._source_observations = {
            key: SourceObservation(key, "pending")
            for key in ("declarations", "registrations", "overrides")
        }
        self._prefetch_bounded_read("overrides", self._read_source_overrides)
        desired: dict[str, dict[str, Any]] = {}
        reasons = ["collection-incomplete"]
        try:
            declared = self._declared()
            regs = self._store_registrations()
            regs = [r for r in regs if r.get("id") not in self._published_declared_ids]
            merged = merge_registration_sources(regs, declared)
            diagnostics = (tuple(merged.deduplicated), tuple(merged.conflicts))
            if diagnostics != self._last_merge_diagnostics:
                for rid in merged.deduplicated:
                    log.info(
                        "equivalent declaration supersedes direct registration %s; "
                        "keeping the direct row dormant for reversible migration", rid,
                    )
                for conflict in merged.conflicts:
                    log.warning("direct/declaration registration conflict: %s; preserving both", conflict)
                self._last_merge_diagnostics = diagnostics
            desired = merged.registrations
            overridden = self._overridden_off()
            for rid in overridden:
                desired.pop(rid, None)
                replacement = merged.replacements.get(rid)
                if replacement:
                    desired.pop(replacement, None)
            for rid, registration in list(desired.items()):
                if registration_override_ids(registration) & overridden:
                    desired.pop(rid, None)
            self._deduplicated = merged.deduplicated
            self._conflicts = merged.conflicts
            reasons = []
            if any(len({r["id"] for r in values}) != len(values) for values in (regs, declared)):
                reasons.append("duplicate-source-registration")
            publisher = self._declaration_publisher
            if publisher is not None and not publisher.confirmed_for(declared):
                reasons.append("declaration-publication-unconfirmed")
            return desired
        finally:
            self._pool_source_snapshot = collect_pool_sources(
                desired, machine=self.machine, env=self.env, attempt=self._source_attempt,
                observed_at=observed_at, observations=self._source_observations.values(), reasons=reasons,
            )
            try:
                revision = local_input_revision(
                    self._local_source_inputs["declarations"], self._local_source_inputs["overrides"],
                )
            except (KeyError, TypeError, ValueError):
                self._pool_source_snapshot = replace(
                    self._pool_source_snapshot, definitions=(),
                    reasons=tuple(sorted(set(self._pool_source_snapshot.reasons) | {
                        "local-input-revision-unavailable",
                    })),
                )
            else:
                self._pool_source_snapshot = replace(
                    self._pool_source_snapshot, observation_revision=revision,
                    input_revision=revision if self._pool_source_snapshot.complete else None,
                )
            if (not self._pool_source_snapshot.complete
                    and self._pool_source_snapshot.reasons != self._last_pool_source_reasons):
                log.warning("effective pool collection unavailable: reasons=%s", self._pool_source_snapshot.reasons)
            self._last_pool_source_reasons = self._pool_source_snapshot.reasons
