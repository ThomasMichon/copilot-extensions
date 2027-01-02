"""Lifecycle state tracking and queued-resume mixin for ``CoreV2SessionFacade``."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from .actor import SessionActor, SessionState
from .actor_types import SessionSnapshot
from .session_lineage import last_launch, require_resolved_launch_origin

if TYPE_CHECKING:
    from .facade import CoreV2SessionFacade
    from .session_view import CoreV2SessionRecord, CoreV2SessionView

log = logging.getLogger("agent-bridge.core-v2.resume")


@dataclass
class _QueuedResumeIntent:
    """Mutable latest queued-resume intent so a newer Resume refreshes target_seq."""

    target_seq: int
    gen: int = 1
    permission_callback: Any | None = None
    drain: bool = True


class _FacadeResumeMixin:
    """Tracks ``STARTING`` / ``STOPPING`` windows and coalesces resumes queued during stop."""

    def _stopping_counts(self) -> dict[str, int]:
        facade = cast("CoreV2SessionFacade", self)
        return cast(
            "dict[str, int]",
            facade.__dict__.setdefault("_stopping_session_counts", {}),
        )

    def _starting_entries(self) -> dict[str, list[int]]:
        facade = cast("CoreV2SessionFacade", self)
        return cast(
            "dict[str, list[int]]",
            facade.__dict__.setdefault("_starting_session_entries", {}),
        )

    def _stop_seqs(self) -> dict[str, int]:
        facade = cast("CoreV2SessionFacade", self)
        return cast(
            "dict[str, int]",
            facade.__dict__.setdefault("_stop_seq_map", {}),
        )

    def _stop_done_events(self) -> dict[str, asyncio.Event]:
        facade = cast("CoreV2SessionFacade", self)
        return cast(
            "dict[str, asyncio.Event]",
            facade.__dict__.setdefault("_stop_done_event_map", {}),
        )

    def _queued_resume_tasks(self) -> dict[str, asyncio.Task[Any]]:
        facade = cast("CoreV2SessionFacade", self)
        return cast(
            "dict[str, asyncio.Task[Any]]",
            facade.__dict__.setdefault("_queued_resume_map", {}),
        )

    def _is_stopping(self, session_id: str, *, actor: SessionActor | None = None) -> bool:
        facade = cast("CoreV2SessionFacade", self)
        if self._stopping_counts().get(session_id, 0) > 0:
            return True
        eff_actor = actor if actor is not None else facade._engine.get_actor(session_id)
        return eff_actor is not None and eff_actor.is_stopping

    def _is_starting(self, session_id: str, *, actor: SessionActor | None = None) -> bool:
        facade = cast("CoreV2SessionFacade", self)
        if self._is_stopping(session_id, actor=actor):
            return False
        current_seq = self._stop_seqs().get(session_id, 0)
        entries = self._starting_entries().get(session_id)
        if entries:
            return any(seq == current_seq for seq in entries)
        eff_actor = actor if actor is not None else facade._engine.get_actor(session_id)
        return eff_actor is not None and eff_actor.is_starting

    def _has_queued_resume(self, session_id: str) -> bool:
        task = self._queued_resume_tasks().get(session_id)
        return task is not None and not task.done()

    def _seen_stop_keys(self) -> dict[str, set[str]]:
        facade = cast("CoreV2SessionFacade", self)
        return cast(
            "dict[str, set[str]]",
            facade.__dict__.setdefault("_seen_stop_key_sets", {}),
        )

    def _is_known_stop_key(self, session_id: str, dedup_key: str) -> bool:
        facade = cast("CoreV2SessionFacade", self)
        if dedup_key in self._seen_stop_keys().get(session_id, ()):
            return True
        coordinator = getattr(facade._engine, "_coordinator", None)
        store = getattr(coordinator, "_store", None)
        if store is not None:
            with contextlib.suppress(Exception):
                existing = store.get(scope=f"session:{session_id}", dedup_key=dedup_key)
                if getattr(existing, "kind", None) in ("stop", "end-stop"):
                    return True
        return False

    @contextlib.contextmanager
    def _exact_end_fence_scope(self, session_id: str) -> Iterator[None]:
        from .end_retirement import wake_released_end_drains

        facade = cast("CoreV2SessionFacade", self)
        counts: dict[str, int] = facade.__dict__.setdefault("_exact_end_fence_counts", {})
        counts[session_id] = counts.get(session_id, 0) + 1
        try:
            yield
        finally:
            rem = counts.get(session_id, 1) - 1
            if rem <= 0:
                counts.pop(session_id, None)
                wake_released_end_drains(facade, session_id)
            else:
                counts[session_id] = rem

    @contextlib.asynccontextmanager
    async def _end_turn_scope(self, sid: str) -> AsyncIterator[None]:
        facade = cast("CoreV2SessionFacade", self)
        with facade._exact_end_fence_scope(sid):
            async with facade._turn_lock_for(sid):
                yield

    @staticmethod
    def _auto_retire_key(record: CoreV2SessionRecord, lineage: str | None) -> str:
        return f"idle-retire:{record.created_at.hex()}:{lineage or '-'}"

    def _can_idle_reap_v2(
        self, sid: str, *, zero_turn: bool, rec: CoreV2SessionRecord | None,
        after_stop: bool, now: float, ttl: float,
    ) -> bool:
        from agent_bridge.session_monitoring import session_host_reaping_tripped

        facade = cast("CoreV2SessionFacade", self)
        if zero_turn and session_host_reaping_tripped():
            return False
        rec = rec if rec is not None else facade._registry.get(sid)
        if rec is None or facade._closed or facade._is_draining():
            return False
        sub = facade._peek_subscriber_state(sid)
        updated = max(rec.updated_at, sub.last_activity_at if sub else 0.0)
        actor = facade._engine.get_actor(sid)
        return not (
            (not after_stop and rec.state is not SessionState.IDLE)
            or rec.exact_end_phase == "unqualified"
            or not rec.venue_id.startswith("local")
            or (rec.turn_count <= 0 or not rec.acp_session_id) != zero_turn
            or (not after_stop and now - updated < ttl)
            or (after_stop and sub is not None and now - sub.last_activity_at < ttl)
            or (sub is not None and sub.subscriber_count > 0)
            or facade._has_active_turn_task(sid)
            or facade._registry.count_pending_prompts(sid) > 0
            or facade._oldest_legacy_managed_created_at(sid) is not None
            or facade._registry.peek_next_admitted_turn(sid) is not None
            or bool(facade._registry.list_pending_receipt_turns(sid))
            or sid in facade._adopted_hosts
            or (not after_stop and sid in facade._reattach_pending)
            or bool(facade._active_async_busy_items(sid, actor, include_in_flight=True))
        )

    async def _idle_retirement_key(self, record: CoreV2SessionRecord) -> str | None:
        facade = cast("CoreV2SessionFacade", self)
        coordinator = facade._engine._coordinator
        sid = record.session_id
        lineage = await coordinator._run_store(last_launch, facade._registry, sid)
        if record.launch_id is None or lineage != record.launch_id:
            return None
        return self._auto_retire_key(record, lineage)

    async def _recoverable_idle_retirements(self, records: list[CoreV2SessionRecord]) -> dict[str, str]:
        from .session_lineage import last_launches

        if not records:
            return {}
        facade = cast("CoreV2SessionFacade", self)
        coordinator = facade._engine._coordinator
        lineage = await coordinator._run_store(last_launches, facade._registry, [rec.session_id for rec in records])
        keys = {rec.session_id: self._auto_retire_key(rec, lineage.get(rec.session_id)) for rec in records}
        recoverable = await coordinator._run_store(
            coordinator._store.recoverable_end_keys, {f"session:{sid}": key for sid, key in keys.items()},
        )
        return {sid: keys[sid] for scope in recoverable if (sid := scope.removeprefix("session:")) in keys}

    def _idle_end_backoffs(self) -> dict[str, tuple[str, float, int]]:
        return cast(
            "dict[str, tuple[str, float, int]]", self.__dict__.setdefault("_idle_end_backoff_map", {}),
        )

    async def _sweep_zero_turn_retirement(
        self, record: CoreV2SessionRecord, attempted_key: str | None, *, now: float, ttl: float,
    ) -> bool:
        from agent_bridge.session_manager import SessionBusyError

        facade = cast("CoreV2SessionFacade", self)
        sid = record.session_id
        if facade._turn_lock_for(sid).locked():
            return False
        backoffs = self._idle_end_backoffs()
        candidate = attempted_key or self._auto_retire_key(record, record.launch_id)
        prior = backoffs.get(sid)
        if prior is not None and prior[0] == candidate and now < prior[1]:
            return False

        def cannot_admit() -> bool:
            current = facade._registry.get(sid)
            return (
                current is None or current.created_at != record.created_at or current.launch_id != record.launch_id
                or not self._can_idle_reap_v2(
                    sid, zero_turn=True, rec=current, after_stop=attempted_key is not None, now=now, ttl=ttl,
                )
            )

        try:
            key = attempted_key or await self._idle_retirement_key(record)
            if key is None:
                return False
            await facade.end_session_if_idle(
                sid, dedup_key=key, extra_busy_check=cannot_admit,
                _after_stop_busy_check=lambda: not self._can_idle_reap_v2(
                    sid, zero_turn=True, rec=None, after_stop=True, now=now, ttl=ttl,
                ),
            )
        except (SessionBusyError, ValueError):
            return False
        except Exception as exc:
            failures = min(prior[2] + 1, 7) if prior is not None and prior[0] == candidate else 1
            backoffs[sid] = (candidate, now + min(5 * 2 ** (failures - 1), 300), failures)
            if failures == 1:
                log.warning("Idle end deferred for %s: %s", sid, exc)
            return False
        backoffs.pop(sid, None)
        return True

    async def _internal_end_key(self, sid: str) -> str:
        facade = cast("CoreV2SessionFacade", self)
        coordinator = facade._engine._coordinator
        record = facade._require_record(sid)
        lineage = await coordinator._run_store(last_launch, facade._registry, sid)
        return f"{record.created_at.hex()}:{lineage or '-'}"

    async def _has_end_stop_witness(self, sid: str, key: str | None, *, internal: bool = False) -> bool:
        from .end_retirement import read_end_stop_witness

        facade = cast("CoreV2SessionFacade", self)
        attempt, local_teardown = await read_end_stop_witness(facade, sid, key, internal=internal)
        return attempt is not None or local_teardown

    @staticmethod
    async def _discover_idle_end(sid: str, actor: SessionActor) -> None:
        from agent_bridge.session_manager import SessionBusyError

        if await actor._list_end_registrations():
            raise SessionBusyError(sid, ["hosted_activity_unavailable"])
        actor._last_reattach_absent = True

    async def _require_current_end_replay(
        self, sid: str, dedup_key: str | None, *,
        claim: bool = True, require_known_target: bool = False, internal: bool = False,
    ) -> SessionSnapshot | None:
        if dedup_key is None:
            return None
        from .end_retirement import end_stop_scope
        from .operations import OperationStatus, end_binding_scope, payload_hash
        from .session_lineage import retained_launch_birth
        from .transports import TransportUnavailableError

        facade = cast("CoreV2SessionFacade", self)
        coordinator = facade._engine._coordinator
        store = coordinator._store
        stop_sequence = self._stop_seqs().get(sid, 0)
        scope = end_stop_scope(sid, internal=internal)
        binding_scope = end_binding_scope(scope)
        initial, initial_lineage = None, None
        if claim:
            with facade._registry._lock:
                initial = facade._require_record(sid)
                require_resolved_launch_origin(facade._registry, sid)
                initial_lineage = last_launch(facade._registry, sid)
        previous = await coordinator._run_store(store.get, scope=scope, dedup_key=dedup_key)
        binding = await coordinator._run_store(store.get, scope=binding_scope, dedup_key=dedup_key)

        def require_known_launch(launch_id: str | None, actor: SessionActor | None) -> None:
            if require_known_target and launch_id is None and not (
                actor is not None and actor.snapshot().launch_id is None
                and (actor._confirmed_stopped or actor.last_reattach_absent or actor.snapshot().state is SessionState.STOPPED)
                and not self._is_starting(sid, actor=actor)
            ):
                raise TransportUnavailableError("session-end-target-unconfirmed")

        if binding is None and previous is None:
            if initial is None:
                return None
            binding = await coordinator._run_store(
                store.bind_end_target, scope=binding_scope, dedup_key=dedup_key,
                target={"launch_id": initial.launch_id, "lineage": initial_lineage, "created_at": initial.created_at},
            )
            previous = await coordinator._run_store(store.get, scope=scope, dedup_key=dedup_key)

        lineage = await coordinator._run_store(last_launch, facade._registry, sid)
        record = facade._require_record(sid)
        actor = facade._engine.get_actor(sid)
        current = actor.snapshot() if actor is not None else None
        if self._is_starting(sid, actor=actor) or self._stop_seqs().get(sid, 0) != stop_sequence:
            raise TransportUnavailableError("session-end-launch-changed")
        target_data = binding.result if binding is not None else None
        bound = (
            binding is not None and binding.kind == "end-target" and binding.status is OperationStatus.SUCCEEDED
            and type(target_data) is dict and set(target_data) == {"launch_id", "lineage", "created_at"}
            and (target_data["launch_id"] is None or type(target_data["launch_id"]) is str)
            and target_data["created_at"] == record.created_at and target_data["lineage"] == lineage
        )
        if binding is not None and not bound:
            raise TransportUnavailableError("session-end-target-unconfirmed")
        target = target_data["launch_id"] if bound and target_data is not None else None
        if previous is not None and (
            previous.kind != "end-stop" or not bound or previous.payload_hash != payload_hash({"launch_id": target})
        ):
            raise TransportUnavailableError("session-end-target-unconfirmed")
        if previous is None or previous.status is not OperationStatus.SUCCEEDED:
            witness = (previous.result or {}) if previous is not None else {}
            recovering_attempt = type(witness.get("attempted")) is dict or "local_teardown" in witness
            durable_stopped = (
                recovering_attempt and record.launch_id is None and record.state is SessionState.STOPPED
                and not record.background_recovery_enabled
            )
            already_locally_stopped = (
                recovering_attempt and current is not None and current.launch_id is None and current.state is SessionState.STOPPED
            )
            if (
                (record.launch_id != target and not durable_stopped)
                or (current is not None and current.launch_id != target and not already_locally_stopped)
            ):
                raise TransportUnavailableError("session-end-launch-changed")
            if (
                require_known_target and target is None and actor is None and bound
                and record.state is SessionState.STOPPED and not record.background_recovery_enabled
            ):
                actor = await facade._ensure_actor_for_record(record)
            require_known_launch(target, actor)
            if require_known_target and target is None and actor is not None:
                original = None
                if lineage is not None:
                    original = await coordinator._run_store(retained_launch_birth, facade._registry, record, lineage)
                    if original is None:
                        raise TransportUnavailableError("session-end-retained-process-unconfirmed")
                await actor._verify_unbound_end_absence(remember=False, original=original)
                latest_lineage = await coordinator._run_store(last_launch, facade._registry, sid)
                if (
                    latest_lineage != lineage or facade._engine.get_actor(sid) is not actor or self._is_starting(sid, actor=actor)
                    or self._stop_seqs().get(sid, 0) != stop_sequence or facade._require_record(sid).launch_id is not None
                ):
                    raise TransportUnavailableError("session-end-launch-changed")
            return None

        if record.launch_id not in (target, None) or (record.launch_id is None and record.state is not SessionState.STOPPED):
            raise TransportUnavailableError("session-end-launch-changed")
        if record.launch_id is not None:
            if actor is None:
                actor = await facade._ensure_actor_for_record(record)
                current = actor.snapshot()
            if current is not None and current.launch_id == target:
                assert target is not None
                current = await actor._reconcile_ended_launch(target)
                latest_lineage = await coordinator._run_store(last_launch, facade._registry, sid)
                if (
                    latest_lineage != lineage or facade._engine.get_actor(sid) is not actor or self._is_starting(sid, actor=actor)
                    or self._stop_seqs().get(sid, 0) != stop_sequence or facade._require_record(sid).launch_id != target
                ):
                    raise TransportUnavailableError("session-end-launch-changed")
        else:
            if actor is None:
                actor = await facade._ensure_actor_for_record(record)
            await actor._verify_unbound_end_absence(remember=False)
            current = actor.snapshot()
            latest_lineage = await coordinator._run_store(last_launch, facade._registry, sid)
            if (
                latest_lineage != lineage or facade._engine.get_actor(sid) is not actor or self._is_starting(sid, actor=actor)
                or self._stop_seqs().get(sid, 0) != stop_sequence or facade._require_record(sid).launch_id is not None
            ):
                raise TransportUnavailableError("session-end-launch-changed")
        stopped = current or SessionSnapshot(sid, record.venue_id, SessionState.STOPPED, None, record.last_acked, 0, None)
        self._require_stopped_end_snapshot(stopped, actor)
        facade._reattach_pending.discard(sid)
        return stopped

    @contextlib.contextmanager
    def _stopping_scope(self, session_id: str, *, dedup_key: str | None = None) -> Iterator[None]:
        from .end_retirement import wake_released_end_drains

        counts = self._stopping_counts()
        seqs = self._stop_seqs()
        events = self._stop_done_events()
        seen_keys = self._seen_stop_keys().setdefault(session_id, set())
        is_replay = dedup_key is not None and self._is_known_stop_key(session_id, dedup_key)
        counts[session_id] = counts.get(session_id, 0) + 1
        if not is_replay:
            seqs[session_id] = seqs.get(session_id, 0) + 1
        if dedup_key is not None:
            seen_keys.add(dedup_key)
        ev = events.get(session_id)
        if ev is None:
            ev = asyncio.Event()
            events[session_id] = ev
        ev.clear()
        try:
            yield
        finally:
            rem = counts.get(session_id, 1) - 1
            if rem <= 0:
                counts.pop(session_id, None)
                ev.set()
                wake_released_end_drains(cast("CoreV2SessionFacade", self), session_id)
            else:
                counts[session_id] = rem

    @staticmethod
    def _require_stopped_end_snapshot(snap: SessionSnapshot, actor: SessionActor | None) -> None:
        from .transports import TransportUnavailableError

        if (
            snap.state is not SessionState.STOPPED or snap.launch_id is not None
            or (actor is not None and (
                actor.is_starting or actor.is_stopping or actor.driver is not None or actor._ensure_lock.locked()
            ))
        ):
            raise TransportUnavailableError("session-end-launch-changed")

    async def _retire_ended_session(
        self, sid: str, snap: SessionSnapshot, *, native: bool = False,
        check_busy: Callable[[], None] | None = None, remaining: Callable[[], float] | None = None,
    ) -> CoreV2SessionView:
        """Only remove the exact stopped session after its owned probe cleanup."""
        from zdd.private_protocol import Deadline, PrivateIPCError
        from agent_bridge.session_host.deferred_cleanup import CLOSE_TIMEOUT
        from .driver_transport import DriverRemoteVenueTransport
        from .mesh_profile import drain_venue_mesh_commands, drain_venue_readbacks, start_readback_retirement
        from .transports import TransportUnavailableError

        facade = cast("CoreV2SessionFacade", self)
        actor = facade._engine.get_actor(sid)
        transport = facade._transports.get(sid)

        def require_stopped_launch() -> None:
            require_resolved_launch_origin(facade._registry, sid)
            current = actor.snapshot() if actor is not None else snap
            if facade._engine.get_actor(sid) is not actor or facade._transports.get(sid) is not transport:
                raise TransportUnavailableError("session-end-launch-changed")
            self._require_stopped_end_snapshot(snap, None)
            self._require_stopped_end_snapshot(current, actor)
            if check_busy is not None:
                check_busy()

        require_stopped_launch()
        record = facade._require_record(sid)
        if record.state is not SessionState.STOPPED or record.launch_id is not None or record.background_recovery_enabled:
            facade._sync_record(snap, background_recovery_enabled=False, preserve_ownership=True)
        deadline = Deadline(CLOSE_TIMEOUT)

        def cleanup_budget() -> float:
            available = deadline.remaining()
            return available if remaining is None else min(available, remaining())

        with self._stopping_scope(sid):
            try:
                draining = (
                    drain_venue_readbacks(transport, sid, timeout=cleanup_budget())
                    if type(transport) is DriverRemoteVenueTransport else contextlib.nullcontext()
                )
                async with draining as commit:
                    if not await facade._engine._reconciler.settle_retained_tunnels(sid, timeout=cleanup_budget()):
                        raise TransportUnavailableError("hosted-forward-cleanup-pending")
                    if actor is None:
                        raise TransportUnavailableError("session-end-target-unconfirmed")
                    await asyncio.wait_for(actor._verify_unbound_end_absence(remember=False), cleanup_budget())
                    mesh_drain = (
                        drain_venue_mesh_commands(transport, timeout=cleanup_budget())
                        if type(transport) is DriverRemoteVenueTransport else contextlib.nullcontext()
                    )
                    async with mesh_drain as commit_mesh:
                        require_stopped_launch()
                        cleanup_budget()
                        result = facade._remove_ended_session(sid, snap, native=native)
                        if commit is not None:
                            commit()
                        if commit_mesh is not None:
                            commit_mesh()
                        return result
            except BaseException as exc:
                if type(transport) is DriverRemoteVenueTransport and facade._transports.get(sid) is not transport:
                    start_readback_retirement(transport)
                self._cancel_queued_resume(sid)
                if native and isinstance(exc, (TransportUnavailableError, PrivateIPCError, TimeoutError)):
                    raise RuntimeError("native_end_unconfirmed") from exc
                if isinstance(exc, TimeoutError):
                    raise TransportUnavailableError("session-end-cleanup-deadline") from exc
                raise

    def _remove_ended_session(self, sid: str, snap: SessionSnapshot, *, native: bool = False) -> CoreV2SessionView:
        from agent_bridge.session_status import SessionStatus
        from .end_retirement import persist_fence

        facade = cast("CoreV2SessionFacade", self)
        self._cancel_queued_resume(sid)
        facade._flush_meta_patches_sync()
        final_view = facade._view_from_record(facade._require_record(sid), snapshot=snap)
        final_view.status = SessionStatus.ENDED
        db = facade._legacy_db()
        try:
            if db is not None and callable(getattr(db, "delete_session", None)):
                persist_fence(facade._registry, sid, "deleting")
                db.delete_session(sid, release_ownership=True)
            self._complete_end_retirement(sid)
        except Exception as exc:
            if native:
                raise RuntimeError("native_end_unconfirmed") from exc
            raise
        return final_view

    def _complete_end_retirement(self, sid: str) -> None:
        facade = cast("CoreV2SessionFacade", self)
        facade._registry.remove_session(sid)
        facade._engine.unregister_session(sid)
        facade._transports.pop(sid, None)
        facade._retire_event_log(sid)
        facade._pop_subscriber_state(sid)
        facade._permission_callbacks.pop(sid, None)
        facade._progress.pop(sid, None)
        facade._usage_cache.pop(sid, None)
        facade._last_output_at.pop(sid, None)
        facade._pending_meta_patches.pop(sid, None)
        facade._crossed_thresholds.pop(sid, None)
        facade._adopted_hosts.discard(sid)
        facade._reattach_pending.discard(sid)

    async def _stop_exact_end(
        self, sid: str, actor: SessionActor, dedup_key: str | None, *, force: bool,
        check_idle: Callable[[], None] | None = None, absence_only: bool = False, internal: bool = False,
        deadline: float | None = None, cleanup_only: bool = False,
    ) -> SessionSnapshot:
        from agent_bridge.session_manager import SessionBusyError
        from .actor_lifecycle import _EndStopUnconfirmed
        from .end_retirement import end_stop_scope, read_end_stop_witness
        from .operations import OperationStatus, end_binding_scope
        from .transports import TransportUnavailableError

        facade = cast("CoreV2SessionFacade", self)
        record = facade._require_record(sid)
        receipt = (end_stop_scope(sid, internal=internal), dedup_key) if dedup_key is not None else None
        sequence = self._stop_seqs().get(sid, 0)
        launch_id, created_at = record.launch_id, record.created_at
        lineage = last_launch(facade._registry, sid)
        if receipt is not None:
            coordinator = facade._engine._coordinator
            binding = await coordinator._run_store(
                coordinator._store.get, scope=end_binding_scope(receipt[0]), dedup_key=receipt[1],
            )
            target = binding.result if binding is not None else None
            if (
                binding is None or binding.kind != "end-target" or binding.status is not OperationStatus.SUCCEEDED
                or type(target) is not dict or set(target) != {"launch_id", "lineage", "created_at"}
                or (target["launch_id"] is not None and type(target["launch_id"]) is not str)
            ):
                raise TransportUnavailableError("session-end-target-unconfirmed")
            launch_id, lineage, created_at = target["launch_id"], target["lineage"], target["created_at"]
        attempted_launch, local_teardown = await read_end_stop_witness(facade, sid, dedup_key, internal=internal)
        if attempted_launch is not None and attempted_launch != launch_id:
            raise TransportUnavailableError("session-end-launch-changed")

        def verify_binding() -> None:
            with facade._registry._lock:
                current = facade._require_record(sid)
                require_resolved_launch_origin(facade._registry, sid)
                current_lineage = last_launch(facade._registry, sid)
            already_stopped = (
                (attempted_launch is not None or local_teardown)
                and current.launch_id is None and current.state is SessionState.STOPPED
                and not current.background_recovery_enabled
            )
            if (
                facade._engine.get_actor(sid) is not actor or current.created_at != created_at
                or current_lineage != lineage or (current.launch_id != launch_id and not already_stopped)
                or self._stop_seqs().get(sid, 0) != sequence
            ):
                raise TransportUnavailableError("session-end-launch-changed")

        def admit() -> None:
            if deadline is not None and attempted_launch is None and asyncio.get_running_loop().time() >= deadline:
                raise _EndStopUnconfirmed("native_end_unconfirmed")
            verify_binding()
            if sequence in (self._starting_entries().get(sid) or ()):
                raise SessionBusyError(sid, ["starting"])
            if facade._is_draining():
                raise SessionBusyError(sid, ["draining"])
            if sid in facade._handoffs_in_progress:
                raise SessionBusyError(sid, ["handoff_in_progress"])
            if attempted_launch is not None or local_teardown:
                # The actor reaches admission for an attempted key only after
                # read-only proof that the original launch is absent.
                facade._reattach_pending.discard(sid)
            if check_idle is not None:
                check_idle()
            else:
                if not force:
                    busy = facade._active_async_busy_items(sid, actor, include_in_flight=True)
                    if sid in facade._reattach_pending:
                        busy = [*busy, "reattach_pending"]
                    if busy:
                        raise SessionBusyError(sid, busy)
        on_stop = None if check_idle is not None else lambda: self._admit_stop_turn(sid, cancel_turn=True, ending=True)

        verify_binding()
        if cleanup_only:
            assert receipt is not None
            await actor._retry_owned_unsent_preparation(
                receipt, launch_id, verify_binding, lambda revision: self._withdraw_end_assignment(sid, revision),
            )
            return actor.snapshot()
        return await actor._stop_for_end(
            dedup_key=dedup_key, launch_id=launch_id, admit=admit, if_idle=check_idle is not None,
            absence_only=absence_only or (check_idle is not None and actor.driver is None),
            internal=internal, on_stop=on_stop,
            require_incumbent=not force and (check_idle is not None or (dedup_key is not None and not internal)),
            retain_assignment=lambda: self._hold_end_assignment(sid, receipt),
            withdraw_assignment=lambda revision: self._withdraw_end_assignment(sid, revision),
        )

    async def _hold_end_assignment(self, sid: str, receipt: tuple[str, str] | None) -> int:
        from agent_bridge.placement_admission import PlacementAdmissionError
        from agent_bridge.session_manager import SessionBusyError

        from .transports import TransportUnavailableError

        facade = cast("CoreV2SessionFacade", self)
        if facade._is_draining():
            raise TransportUnavailableError("session-end-draining")
        if sid in facade._handoffs_in_progress:
            raise TransportUnavailableError("session-end-handoff-in-progress")
        try:
            if (actor := facade._engine.get_actor(sid)) is not None:
                await actor.pause_reconnect_for_end()
            return await asyncio.to_thread(facade._retain_end_worktree, sid, receipt=receipt)
        except PlacementAdmissionError as exc:
            raise SessionBusyError(sid, [exc.code]) from exc
        finally:
            self._sync_actor_end_hold(sid)

    def _require_handoff_predecessor(self, sid: str) -> CoreV2SessionRecord:
        from agent_bridge.session_manager import SessionBusyError

        facade = cast("CoreV2SessionFacade", self)
        if facade._end_assignment_held(sid):
            raise SessionBusyError(sid, ["exact_end_retirement"])
        return facade._require_record(sid)

    def _link_retirement_safe_succession(self, sid: str, successor: str) -> None:
        facade = cast("CoreV2SessionFacade", self)
        db = facade._legacy_db()
        if db is not None and callable(getattr(db, "link_succession", None)):
            facade._ensure_db_session_row(db, facade._registry.get(sid), sid)
            facade._ensure_db_session_row(db, facade._registry.get(successor), successor)
            try:
                db.link_succession(sid, successor, time.time())
            except Exception:
                if facade._end_assignment_held(sid):
                    raise

    def _sync_actor_end_hold(self, sid: str) -> None:
        facade = cast("CoreV2SessionFacade", self)
        if (actor := facade._engine.get_actor(sid)) is not None:
            record = facade._registry.get(sid)
            actor.set_end_retirement_hold(record is not None and record.exact_end_phase is not None)

    def _configure_end_launch_birth(self, actor: SessionActor, record: CoreV2SessionRecord) -> None:
        from .adopted_reconcile import mark_passive_retry
        from .session_lineage import configure_end_launch_birth

        facade = cast("CoreV2SessionFacade", self)
        configure_end_launch_birth(actor, facade._registry, record, facade._engine._coordinator)
        actor._on_passive_retry = lambda: mark_passive_retry(facade, actor)

    def exact_end_cutover_blocked(self) -> bool:
        from .end_retirement import registry_retirement_blocked

        facade = cast("CoreV2SessionFacade", self)
        return (
            bool(facade.__dict__.get("_exact_end_fence_counts"))
            or facade._engine._coordinator.has_pending_end_stop()
            or registry_retirement_blocked(facade._registry)
            or facade._engine._store.has_retirement_witness()
        )

    def _graceful_retirement_refusal(self) -> dict[str, Any] | None:
        if self.exact_end_cutover_blocked():
            return {"drained": False, "clean": False, "forced": False, "reason": "exact_end_retirement_pending"}
        return None

    def _end_assignment_held(self, sid: str) -> bool:
        facade = cast("CoreV2SessionFacade", self)
        record = facade._registry.get(sid)
        if record is not None and record.exact_end_phase is not None:
            return True
        held = getattr(facade._legacy_db(), "exact_end_worktree_held", None)
        return bool(callable(held) and held(sid))

    async def _withdraw_end_assignment(self, sid: str, revision: int) -> bool:
        from .end_retirement import persist_fence, wake_released_end_drains

        facade = cast("CoreV2SessionFacade", self)
        db = facade._legacy_db()
        if db is not None and callable(getattr(db, "withdraw_exact_end_worktree_hold", None)):
            await asyncio.to_thread(db.withdraw_exact_end_worktree_hold, sid, revision)
            if not await asyncio.to_thread(db.exact_end_worktree_held, sid):
                await asyncio.to_thread(persist_fence, facade._registry, sid, None, expected_revision=revision)
                self._sync_actor_end_hold(sid)
                if not self._end_assignment_held(sid):
                    wake_released_end_drains(facade, sid, released=True)
                    return True
        return False

    def _require_end_not_busy(
        self, sid: str, *, check_persisted: bool, extra_busy_check: Callable[[], bool] | None = None,
    ) -> None:
        from agent_bridge.session_manager import SessionBusyError

        facade = cast("CoreV2SessionFacade", self)
        busy = facade._active_async_busy_items(sid, facade._engine.get_actor(sid), include_in_flight=check_persisted)
        if busy or (check_persisted and (
            facade._has_active_turn_task(sid)
            or facade._registry.count_pending_prompts(sid) > 0
            or facade._oldest_legacy_managed_created_at(sid, strict=True) is not None
            or facade._registry.peek_next_admitted_turn(sid) is not None
            or bool(facade._registry.list_pending_receipt_turns(sid))
            or sid in facade._adopted_hosts
            or sid in facade._reattach_pending
            or (extra_busy_check is not None and extra_busy_check())
        )):
            raise SessionBusyError(sid, busy)

    def _admit_stop_turn(self, sid: str, *, cancel_turn: bool, ending: bool) -> None:
        facade = cast("CoreV2SessionFacade", self)
        if ending:
            cleared = facade._registry.clear_pending_prompts(sid) + facade._clear_legacy_managed_queue(sid)
            if cleared:
                facade._event_log_for(sid).append("queue_cleared", {"cleared": cleared})
        handle = facade._turn_handles.get(sid)
        if handle is not None and (cancel_turn or not handle.dispatched):
            if not handle.dispatched:
                facade._registry.update_turn_status(sid, handle.turn_index, "interrupted")
            handle.interrupted = True
        facade._turn_generations[sid] = facade._turn_generations.get(sid, 0) + 1

    @contextlib.contextmanager
    def _starting_scope(
        self,
        session_id: str,
        *,
        expected_stop_seq: int | None = None,
    ) -> Iterator[None]:
        entries = self._starting_entries().setdefault(session_id, [])
        bound_seq = (
            self._stop_seqs().get(session_id, 0)
            if expected_stop_seq is None
            else expected_stop_seq
        )
        entries.append(bound_seq)
        try:
            yield
        finally:
            with contextlib.suppress(ValueError):
                entries.remove(bound_seq)
            if not entries:
                self._starting_entries().pop(session_id, None)

    async def _wait_stop_settled(self, session_id: str) -> None:
        facade = cast("CoreV2SessionFacade", self)
        while self._is_stopping(session_id):
            ev = self._stop_done_events().get(session_id)
            if ev is not None and not ev.is_set():
                await ev.wait()
                continue
            actor = facade._engine.get_actor(session_id)
            if actor is not None and actor.is_stopping:
                await actor.wait_stop_settled()
                continue
            await asyncio.sleep(0.01)

    def _queued_resume_intents(self) -> dict[str, _QueuedResumeIntent]:
        facade = cast("CoreV2SessionFacade", self)
        return cast(
            "dict[str, _QueuedResumeIntent]",
            facade.__dict__.setdefault("_queued_resume_intent_map", {}),
        )

    def _cancel_queued_resume(self, session_id: str) -> None:
        self._queued_resume_intents().pop(session_id, None)
        task = self._queued_resume_tasks().pop(session_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _managed_message_reject_reason(self, session_id: str) -> str | None:
        facade = cast("CoreV2SessionFacade", self)
        fence_counts: dict[str, int] = facade.__dict__.setdefault("_exact_end_fence_counts", {})
        if fence_counts.get(session_id, 0) > 0:
            return "session_teardown_active"
        if self._is_stopping(session_id):
            return "session_stopping"
        if self._is_starting(session_id):
            return None
        record = facade._registry.get(session_id)
        if record is None:
            return None
        if record.exact_end_phase is not None:
            return "session_teardown_active"
        actor = facade._engine.get_actor(session_id)
        state = actor.snapshot().state if actor is not None else record.state
        if state is SessionState.STOPPED:
            return "session_stopped"
        return None

    def _check_resume_stop_fence(self, sid: str, expected_stop_seq: int | None) -> None:
        if expected_stop_seq is None:
            return
        if self._is_stopping(sid) or self._stop_seqs().get(sid, 0) != expected_stop_seq:
            from .actor_types import SessionStoppedError

            raise SessionStoppedError(f"Session {sid!r} received a newer stop before resume launch")

    async def _execute_resume_v2(
        self,
        sid: str,
        *,
        permission_callback: Any | None = None,
        drain: bool = True,
        expected_stop_seq: int | None = None,
    ) -> Any:
        facade = cast("CoreV2SessionFacade", self)
        fence_seq = self._stop_seqs().get(sid, 0) if expected_stop_seq is None else expected_stop_seq
        facade._active_v2_starts += 1
        try:
            with self._starting_scope(sid, expected_stop_seq=fence_seq):
                record = facade._require_record(sid)
                from agent_bridge.placement_admission import PlacementAdmissionError

                if await asyncio.to_thread(self._end_assignment_held, sid):
                    raise PlacementAdmissionError(
                        "worktree-retirement-pending", "Finish the exact end before resuming the session",
                        existing_session_id=sid,
                    )
                await facade._check_hosting_policy(record, operation="resume")
                self._check_resume_stop_fence(sid, fence_seq)
                if permission_callback is not None:
                    facade._permission_callbacks[sid] = permission_callback
                    facade._registry.merge_metadata(sid, {"requires_manual_permission": True})
                    record = facade._require_record(sid)
                from agent_bridge.placement_resume import v2_resume_placement_guard

                actor = await facade._ensure_actor_for_record(record)
                self._check_resume_stop_fence(sid, fence_seq)
                facade._sync_transport_permission_posture(sid)
                was_connected = actor.driver is not None
                with v2_resume_placement_guard(facade, record, actor=actor):
                    await actor.ensure()
                    self._check_resume_stop_fence(sid, fence_seq)
                    newly_reattached = (not was_connected) and actor.reattached_host
                    driver = actor.driver
                    if permission_callback is not None and driver is not None:
                        rebind = getattr(driver, "set_permission_callback", None)
                        if callable(rebind):
                            rebind(permission_callback)
                        else:
                            client = getattr(driver, "acp_client", None)
                            if client is not None:
                                client._on_permission = permission_callback
                    if newly_reattached:
                        facade._adopted_hosts.add(sid)
                    acp_sid = await facade._connect_driver_if_supported(
                        actor,
                        adopt=bool(record.acp_session_id and newly_reattached),
                    )
                    self._check_resume_stop_fence(sid, fence_seq)
                    if newly_reattached and driver is not None:
                        client = getattr(driver, "acp_client", None)
                        if client is not None:
                            with contextlib.suppress(Exception):
                                client.adopted_hosted_turn = True
                            from agent_bridge.session_activity import restore_client_activity_from_event_log
                            restore_client_activity_from_event_log(
                                client, facade._event_log_for(sid), launch_id=actor.snapshot().launch_id,
                            )
                            facade._reattach_pending.discard(sid)
                    elif not was_connected and not newly_reattached:
                        facade._event_log_for(sid).append(
                            "host_child_retired", {"reason": "fresh_launch", "launch_id": actor.snapshot().launch_id},
                        )
                        facade._reattach_pending.discard(sid)
                        facade._adopted_hosts.discard(sid)
                    if newly_reattached:
                        await facade._is_adopted_turn_live(sid, actor)
                        self._check_resume_stop_fence(sid, fence_seq)
                    facade._sync_record(
                        actor.snapshot(),
                        acp_session_id=acp_sid,
                        background_recovery_enabled=True,
                    )
            if drain:
                facade._schedule_pending_drain(sid)
                facade._schedule_managed_message_drain(sid)
            return facade._view_from_record(facade._require_record(sid), snapshot=actor.snapshot())
        finally:
            facade._active_v2_starts -= 1

    def _queue_resume_after_stop(
        self,
        sid: str,
        *,
        permission_callback: Any | None = None,
        drain: bool = True,
    ) -> Any:
        facade = cast("CoreV2SessionFacade", self)
        tasks = self._queued_resume_tasks()
        intents = self._queued_resume_intents()
        target_seq = self._stop_seqs().get(sid, 0)
        intent = intents.get(sid)
        if intent is None:
            intent = _QueuedResumeIntent(
                target_seq=target_seq,
                gen=1,
                permission_callback=permission_callback,
                drain=drain,
            )
            intents[sid] = intent
        else:
            intent.target_seq = target_seq
            intent.gen += 1
            if permission_callback is not None:
                intent.permission_callback = permission_callback
            intent.drain = intent.drain or drain
        existing = tasks.get(sid)
        if existing is None or existing.done():

            async def _run(active_intent: _QueuedResumeIntent) -> None:
                current = asyncio.current_task()
                try:
                    while True:
                        await self._wait_stop_settled(sid)
                        if facade._closed or facade._is_draining():
                            return
                        if facade._registry.get(sid) is None:
                            return
                        seen_gen = active_intent.gen
                        seen_stop_seq = active_intent.target_seq
                        if self._stop_seqs().get(sid, 0) != seen_stop_seq:
                            if active_intent.gen != seen_gen:
                                continue
                            return
                        try:
                            await self._execute_resume_v2(
                                sid,
                                permission_callback=active_intent.permission_callback,
                                drain=active_intent.drain,
                                expected_stop_seq=seen_stop_seq,
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            log.warning("Queued core_v2 resume after stop failed for %s: %s", sid, exc)
                        if active_intent.gen != seen_gen:
                            continue
                        return
                finally:
                    if tasks.get(sid) is current:
                        tasks.pop(sid, None)
                    if intents.get(sid) is active_intent:
                        intents.pop(sid, None)

            task: asyncio.Task[Any] = asyncio.create_task(_run(intent))
            tasks[sid] = task
            facade._drain_tasks.add(task)
            task.add_done_callback(facade._drain_tasks.discard)
        view = facade._view_from_record(facade._require_record(sid))
        view.stopping = True
        view.resume_queued = True
        return view
