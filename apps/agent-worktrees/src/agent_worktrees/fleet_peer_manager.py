"""Resident peer subscription manager feeding remote streams into ``FleetMirrorStore``."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .fleet_mirror import (
    MAX_PEERS,
    MAX_ROWS_PER_PEER,
    FleetMirrorError,
    FleetMirrorStore,
    MirrorOwnershipSuperseded,
    MirrorResyncRequired,
)
from .fleet_peer_transport import (
    FleetTransportAdapter,
    PeerSpec,
    PeerTransportError,
)

DEFAULT_INITIAL_BACKOFF_S = 1.0
DEFAULT_MAX_BACKOFF_S = 30.0
DEFAULT_CUTOVER_DELAY_S = 0.25
# Full-roster replacement can emit MAX_ROWS_PER_PEER deletes + MAX_ROWS_PER_PEER upserts + order/header/tail.
MAX_TX_FRAMES = (2 * MAX_ROWS_PER_PEER) + 32


@dataclass
class _PeerState:
    spec: PeerSpec
    incarnation: int
    stop_event: threading.Event
    thread: threading.Thread | None = None
    state: str = "starting"
    reconnects: int = 0
    transactions_applied: int = 0
    resyncs: int = 0
    last_error: str | None = None
    last_commit_at: float | None = None


def _availability_status(value: object) -> tuple[str | None, str | None]:
    """Extract ``(status, reason)`` from an availability frame or header field."""
    if value is None:
        return "current", None
    if isinstance(value, Mapping):
        raw_status = value.get("status")
        raw_reason = value.get("reason")
        status = raw_status if isinstance(raw_status, str) else None
        reason = raw_reason if isinstance(raw_reason, str) else None
        return status, reason
    return None, None


class PeerSubscriptionManager:
    """Supervise bounded per-peer subscriber threads feeding a local ``FleetMirrorStore``."""

    def __init__(
        self,
        store: FleetMirrorStore,
        adapter: FleetTransportAdapter,
        *,
        initial_backoff_s: float = DEFAULT_INITIAL_BACKOFF_S,
        max_backoff_s: float = DEFAULT_MAX_BACKOFF_S,
        cutover_delay_s: float = DEFAULT_CUTOVER_DELAY_S,
        join_timeout_s: float = 3.0,
    ) -> None:
        self._store = store
        self._adapter = adapter
        self._initial_backoff_s = max(0.01, float(initial_backoff_s))
        self._max_backoff_s = max(self._initial_backoff_s, float(max_backoff_s))
        self._cutover_delay_s = max(0.0, float(cutover_delay_s))
        self._join_timeout_s = max(0.05, float(join_timeout_s))
        self._lifecycle_lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._lock = threading.Lock()
        self._global_stop = threading.Event()
        self._started = False
        self._next_incarnation = 0
        self._peers: dict[tuple[str, str], _PeerState] = {}
        self._retiring: dict[int, _PeerState] = {}

    def _prune_retiring_locked(self) -> None:
        self._retiring = {
            inc: st
            for inc, st in self._retiring.items()
            if st.thread is not None and st.thread.is_alive()
        }

    def _track_retiring_locked(self, st: _PeerState) -> None:
        st.state = "retiring"
        self._retiring[st.incarnation] = st

    def _allocate_state(self, spec: PeerSpec) -> _PeerState:
        self._next_incarnation += 1
        return _PeerState(spec=spec, incarnation=self._next_incarnation, stop_event=threading.Event())

    def _is_active_incarnation(self, st: _PeerState) -> bool:
        if self._is_stopped(st):
            return False
        key = (st.spec.origin_env_id, st.spec.project)
        with self._lock:
            current = self._peers.get(key)
            return current is st and current.incarnation == st.incarnation

    def start(self, peers: Iterable[PeerSpec] | None = None) -> None:
        """Start supervising ``peers`` (or previously reconciled peers when ``None``)."""
        with self._lifecycle_lock:
            with self._lock:
                self._global_stop.clear()
                self._started = True
                target_peers = [st.spec for st in self._peers.values()] if peers is None else list(peers)
            self.reconcile_peers(target_peers)

    def reconcile_peers(
        self,
        peers: Iterable[PeerSpec],
        *,
        prune_removed: bool = False,
    ) -> None:
        """Add, update, restart inactive, or stop peer subscriber threads to match ``peers``."""
        desired: dict[tuple[str, str], PeerSpec] = {}
        for spec in peers:
            key = (spec.origin_env_id, spec.project)
            if len(desired) >= MAX_PEERS and key not in desired:
                raise FleetMirrorError("peer subscription count exceeds MAX_PEERS", code="capacity-exceeded")
            desired[key] = spec

        with self._lifecycle_lock:
            to_stop: list[tuple[tuple[str, str], _PeerState, bool]] = []
            pending_start: list[tuple[tuple[str, str], PeerSpec]] = []
            with self._lock:
                self._prune_retiring_locked()
                running = self._started and not self._global_stop.is_set()
                for key in list(self._peers):
                    current = self._peers[key]
                    target = desired.get(key)
                    inactive = (
                        running
                        and (
                            current.thread is None
                            or not current.thread.is_alive()
                            or current.stop_event.is_set()
                        )
                    )
                    if target is None or target != current.spec or inactive:
                        replaced = target is not None
                        to_stop.append((key, self._peers.pop(key), replaced))
                        current.stop_event.set()
                for key, spec in desired.items():
                    if key not in self._peers:
                        pending_start.append((key, spec))

            for (origin_env_id, project), st, replaced in to_stop:
                if st.thread is not None:
                    st.thread.join(timeout=self._join_timeout_s)
                    if st.thread.is_alive():
                        with self._lock:
                            self._track_retiring_locked(st)
                if not replaced:
                    with self._write_lock:
                        with self._lock:
                            if (origin_env_id, project) in self._peers:
                                continue
                        if prune_removed:
                            try:
                                self._store.remove_peer(origin_env_id, project)
                            except MirrorOwnershipSuperseded:
                                pass
                        else:
                            try:
                                if self._store.cursor(origin_env_id, project) is not None:
                                    self._store.set_connection_state(
                                        origin_env_id,
                                        project,
                                        "disconnected",
                                        error="peer subscription removed",
                                    )
                            except (MirrorOwnershipSuperseded, FleetMirrorError):
                                pass

            to_start: list[_PeerState] = []
            deferred_keys: list[tuple[str, str]] = []
            over_budget = False
            with self._lock:
                self._prune_retiring_locked()
                running = self._started and not self._global_stop.is_set()
                over_budget = running and (
                    len(self._peers) + len(self._retiring) + len(pending_start) > MAX_PEERS
                )
                for key, spec in pending_start:
                    st = self._allocate_state(spec)
                    if over_budget:
                        st.state = "pending-capacity"
                        st.last_error = "peer worker budget exceeded including retiring workers"
                        deferred_keys.append(key)
                    elif running:
                        to_start.append(st)
                    self._peers[key] = st

            if over_budget:
                for origin_env_id, project in deferred_keys:
                    with self._write_lock:
                        try:
                            if self._store.cursor(origin_env_id, project) is not None:
                                self._store.set_connection_state(
                                    origin_env_id,
                                    project,
                                    "disconnected",
                                    error="peer replacement deferred: retiring worker budget exceeded",
                                )
                        except (MirrorOwnershipSuperseded, FleetMirrorError):
                            pass
                raise FleetMirrorError(
                    "peer worker budget exceeded including retiring workers",
                    code="capacity-exceeded",
                )

            for st in to_start:
                self._launch_worker(st)

    def request_stop(self) -> None:
        """Non-blocking stop signal safe to invoke while holding external locks."""
        with self._lock:
            self._global_stop.set()
            self._started = False
            for st in self._peers.values():
                st.stop_event.set()
            for st in self._retiring.values():
                st.stop_event.set()

    def wait_stopped(self, *, timeout: float = 5.0) -> bool:
        """Join signalled peer workers and mark retained peers disconnected."""
        with self._lifecycle_lock:
            with self._lock:
                self._global_stop.set()
                self._started = False
                items = list(self._peers.items())
                for _key, st in items:
                    st.stop_event.set()
                self._prune_retiring_locked()
                retiring = list(self._retiring.values())
            deadline = time.monotonic() + max(0.1, float(timeout))
            all_joined = True
            for (origin_env_id, project), st in items:
                if st.thread is not None:
                    remaining = max(0.0, deadline - time.monotonic())
                    st.thread.join(timeout=remaining)
                    if st.thread.is_alive():
                        all_joined = False
                        with self._lock:
                            self._track_retiring_locked(st)
                with self._lock:
                    if st.state != "retiring":
                        st.state = "stopped"
                with self._write_lock:
                    try:
                        if self._store.cursor(origin_env_id, project) is not None:
                            self._store.set_connection_state(
                                origin_env_id,
                                project,
                                "disconnected",
                                error="peer subscription manager stopped",
                            )
                    except (MirrorOwnershipSuperseded, FleetMirrorError):
                        pass
            for st in retiring:
                if st.thread is not None:
                    remaining = max(0.0, deadline - time.monotonic())
                    st.thread.join(timeout=remaining)
                    if st.thread.is_alive():
                        all_joined = False
            with self._lock:
                self._prune_retiring_locked()
                return all_joined and not self._retiring

    def stop(self, *, timeout: float = 5.0) -> None:
        """Stop all peer subscriber threads cleanly and mark retained peers disconnected."""
        self.request_stop()
        self.wait_stopped(timeout=timeout)

    def status(self) -> list[dict[str, Any]]:
        """Return bounded diagnostics for active and still-retiring peer workers."""
        with self._lock:
            self._prune_retiring_locked()
            items = sorted(self._peers.items(), key=lambda kv: kv[0])
            result = [
                {
                    "origin_env_id": st.spec.origin_env_id,
                    "project": st.spec.project,
                    "ssh_alias": st.spec.ssh_alias,
                    "state": st.state,
                    "retiring": False,
                    "reconnects": st.reconnects,
                    "transactions_applied": st.transactions_applied,
                    "resyncs": st.resyncs,
                    "last_error": st.last_error,
                    "last_commit_at": st.last_commit_at,
                }
                for _, st in items
            ]
            for st in self._retiring.values():
                result.append(
                    {
                        "origin_env_id": st.spec.origin_env_id,
                        "project": st.spec.project,
                        "ssh_alias": st.spec.ssh_alias,
                        "state": st.state,
                        "retiring": True,
                        "reconnects": st.reconnects,
                        "transactions_applied": st.transactions_applied,
                        "resyncs": st.resyncs,
                        "last_error": st.last_error,
                        "last_commit_at": st.last_commit_at,
                    }
                )
            return result

    def _launch_worker(self, st: _PeerState) -> None:
        thread = threading.Thread(
            target=self._run_peer,
            args=(st,),
            name=f"fleet-peer-{st.spec.origin_env_id}-{st.spec.project}",
            daemon=True,
        )
        st.thread = thread
        thread.start()

    def _is_stopped(self, st: _PeerState) -> bool:
        return self._global_stop.is_set() or st.stop_event.is_set()

    def _wait_delay(self, st: _PeerState, seconds: float) -> bool:
        """Sleep up to ``seconds``; return True if stopped early."""
        deadline = time.monotonic() + seconds
        while not self._is_stopped(st):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            st.stop_event.wait(timeout=min(remaining, 0.1))
        return True

    def _safe_set_state(
        self,
        st: _PeerState,
        conn_state: str,
        *,
        error: str | None,
    ) -> bool:
        """Update mirror conn_state fenced by incarnation; return False if stopped or superseded."""
        with self._write_lock:
            if not self._is_active_incarnation(st):
                return False
            try:
                self._store.set_connection_state(
                    st.spec.origin_env_id,
                    st.spec.project,
                    conn_state,
                    error=error,
                )
                return True
            except MirrorOwnershipSuperseded:
                with self._lock:
                    st.state = "superseded"
                    st.last_error = "fleet mirror ownership superseded"
                st.stop_event.set()
                return False
            except FleetMirrorError:
                return True

    def _safe_apply_transaction(self, st: _PeerState, tx_frames: list[dict[str, Any]]) -> bool:
        """Commit one feed transaction fenced by incarnation; return False if retired."""
        with self._write_lock:
            if not self._is_active_incarnation(st):
                return False
            self._store.apply_feed_transaction(
                st.spec.origin_env_id,
                st.spec.project,
                tx_frames,
            )
            return True

    def _apply_availability(self, st: _PeerState, availability: object) -> bool:
        """Propagate remote availability degradation/recovery (including ``None`` recovery)."""
        avail_status, avail_reason = _availability_status(availability)
        if avail_status is None:
            return True
        if avail_status in {"stale", "degraded", "unavailable"}:
            reason = avail_reason or f"peer availability {avail_status}"
            with self._lock:
                st.state = "stale"
                st.last_error = reason
            return self._safe_set_state(st, "stale", error=reason)
        if avail_status in {"current", "live", "ok", "ready"}:
            with self._lock:
                st.state = "live"
                st.last_error = None
            return self._safe_set_state(st, "live", error=None)
        return True

    def _apply_heartbeat(self, st: _PeerState, frame: Mapping[str, Any]) -> bool:
        """Persist validated heartbeat reporting_context for matching generation/cursor."""
        if "reporting_context" not in frame:
            return True
        raw_ctx = frame.get("reporting_context")
        generation = frame.get("generation")
        cursor = frame.get("cursor")
        if (
            not isinstance(raw_ctx, Mapping)
            or not isinstance(generation, str)
            or not generation
            or type(cursor) is not int
        ):
            raise PeerTransportError("invalid heartbeat reporting_context frame")
        with self._write_lock:
            if not self._is_active_incarnation(st):
                return False
            try:
                self._store.update_reporting_context(
                    st.spec.origin_env_id,
                    st.spec.project,
                    generation=generation,
                    revision=cursor,
                    reporting_context=raw_ctx,
                )
                return True
            except MirrorOwnershipSuperseded:
                with self._lock:
                    st.state = "superseded"
                    st.last_error = "fleet mirror ownership superseded"
                st.stop_event.set()
                return False
            except FleetMirrorError as exc:
                raise PeerTransportError(str(exc)) from exc

    def _run_peer(self, st: _PeerState) -> None:
        backoff = self._initial_backoff_s
        first_attempt = True
        force_snapshot = False
        consecutive_soft_retries = 0
        while self._is_active_incarnation(st):
            was_first = first_attempt
            if not first_attempt:
                with self._lock:
                    st.reconnects += 1
            first_attempt = False

            cursor = self._store.cursor(st.spec.origin_env_id, st.spec.project)
            if was_first and cursor is not None and cursor["conn_state"] == "live":
                # Retained peer state from an unclean previous shutdown is stale until usable data arrives.
                if not self._safe_set_state(st, "stale", error="reconnecting to peer"):
                    return

            if force_snapshot:
                after_gen: str | None = None
                after_rev: int | None = None
            elif cursor is not None and cursor["origin_generation"]:
                after_gen = str(cursor["origin_generation"])
                after_rev = int(cursor["origin_revision"])
            else:
                after_gen = None
                after_rev = None

            with self._lock:
                st.state = "connecting"
            cutover_reconnect = False
            resync_reconnect = False
            failure_reason: str | None = None
            committed_any = False

            stream = None
            try:
                stream = self._adapter.open_stream(
                    st.spec,
                    after_generation=after_gen,
                    after_revision=after_rev,
                    stop_event=st.stop_event,
                )
                tx_frames: list[dict[str, Any]] | None = None
                expected_end: str | None = None
                for frame in stream:
                    if not self._is_active_incarnation(st):
                        return
                    kind = frame.get("type")
                    if kind == "heartbeat":
                        if tx_frames is None and not self._apply_heartbeat(st, frame):
                            return
                        continue
                    if kind == "pending":
                        continue
                    if kind == "availability":
                        avail_obj = frame.get("availability") if "availability" in frame else frame
                        if not self._apply_availability(st, avail_obj):
                            return
                        continue
                    if kind == "going-away":
                        cutover_reconnect = True
                        failure_reason = f"peer cutover: {frame.get('reason') or 'going-away'}"
                        break
                    if kind == "error":
                        err_obj = frame.get("error")
                        msg = (
                            str(err_obj.get("message") or err_obj.get("code") or "peer feed error")
                            if isinstance(err_obj, dict)
                            else "peer feed error"
                        )
                        raise PeerTransportError(msg)
                    if kind in {"begin", "update"}:
                        if tx_frames is not None:
                            raise PeerTransportError("nested feed transaction header before commit")
                        tx_frames = [frame]
                        expected_end = "done" if kind == "begin" else "commit"
                        continue
                    if tx_frames is None:
                        raise PeerTransportError(f"unexpected frame outside transaction: {kind!r}")
                    tx_frames.append(frame)
                    if len(tx_frames) > MAX_TX_FRAMES:
                        raise PeerTransportError("feed transaction exceeded frame bound")
                    if kind == expected_end:
                        tx_head = tx_frames[0]
                        if not self._safe_apply_transaction(st, tx_frames):
                            return
                        if tx_head.get("type") == "begin":
                            force_snapshot = False
                        tx_frames = None
                        expected_end = None
                        committed_any = True
                        consecutive_soft_retries = 0
                        backoff = self._initial_backoff_s
                        avail_status, avail_reason = (
                            _availability_status(tx_head.get("availability"))
                            if "availability" in tx_head
                            else ("current", None)
                        )
                        is_degraded = avail_status in {"stale", "degraded", "unavailable"}
                        with self._lock:
                            st.state = "stale" if is_degraded else "live"
                            st.transactions_applied += 1
                            st.last_error = (
                                avail_reason or f"peer availability {avail_status}"
                                if is_degraded
                                else None
                            )
                            st.last_commit_at = time.time()
                if tx_frames is not None and self._is_active_incarnation(st):
                    raise PeerTransportError("peer stream closed mid-transaction")
                if not cutover_reconnect and self._is_active_incarnation(st):
                    failure_reason = "peer stream ended"
            except MirrorOwnershipSuperseded:
                with self._lock:
                    st.state = "superseded"
                    st.last_error = "fleet mirror ownership superseded"
                return
            except MirrorResyncRequired as exc:
                resync_reconnect = True
                force_snapshot = True
                failure_reason = str(exc)
                with self._lock:
                    st.resyncs += 1
            except (PeerTransportError, FleetMirrorError, OSError) as exc:
                failure_reason = str(exc)
            finally:
                if stream is not None:
                    close_fn = getattr(stream, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except Exception:
                            pass

            if self._is_stopped(st):
                return

            soft_retry = cutover_reconnect or resync_reconnect
            conn_state = "stale" if soft_retry else "disconnected"
            with self._lock:
                st.state = conn_state
                st.last_error = failure_reason
            if not self._safe_set_state(st, conn_state, error=failure_reason):
                return

            if soft_retry:
                consecutive_soft_retries += 1
                if consecutive_soft_retries == 1:
                    delay = self._cutover_delay_s
                else:
                    delay = backoff
                    backoff = min(self._max_backoff_s, backoff * 2.0)
            else:
                consecutive_soft_retries = 0
                delay = self._initial_backoff_s if committed_any else backoff
                backoff = min(self._max_backoff_s, backoff * 2.0)

            if self._wait_delay(st, delay):
                return
