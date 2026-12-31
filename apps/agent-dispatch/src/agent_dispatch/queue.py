"""SQLite-backed leased task queue -- the agent-dispatch engine.

A single-writer, WAL-mode SQLite queue providing an **atomic leased claim** over
a set of *tasks*. This module is deliberately transport-free: it is a pure
library that the coordinator process wraps behind HTTP. Everything that must be
*correct under concurrency* lives here, patterned on a proven single-writer
leased-queue design.
Design notes
------------
* **Nine-state model** (see :class:`Status`):
  ``proposed -> queued -> claimed -> started -> submitted -> completed`` plus
  dormant ``suspended`` and terminal ``abandoned`` / ``dead_letter``.
  ``proposed`` and ``suspended`` are never claimable; liveness recovery returns
  only actively held tasks to ``queued``.
* **Capability-gated claim.** A task carries a hard ``requires`` set (capability
  tokens or an ``agent:<id>`` identity pin); a worker advertises a capability
  set at claim time. A task is claimable only when ``requires`` is a subset of
  the worker's capabilities. ``affinity`` is a soft preference that orders
  candidates but never excludes.
* **Cooperative claiming = redundancy.** ``claim_one`` takes a write lock
  (``BEGIN IMMEDIATE``) and re-checks ``status='queued'`` before committing, so
  N capable workers racing for one task yield exactly one winner. A dead worker's
  lease expires and any other capable worker reclaims it -- no leader election.
* **Additive migrations.** ``_migrate`` runs ``CREATE TABLE IF NOT EXISTS`` plus
  idempotent ``ALTER TABLE`` column adds, so an existing DB upgrades safely (a
  bare ``CREATE TABLE IF NOT EXISTS`` never upgrades an existing table).
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
import time
import weakref
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import Literal
from .action_controls import InstallationWorkerAdmission

from .identity import canonical_reviewer_target, canonicalize_remote  # noqa: F401 -- compatibility re-export
from .legacy_sqlite_connection import LegacyConnection, open_legacy_connection
from .payload import PayloadStore, is_blob_ref  # noqa: F401 -- compatibility re-export
from .queue_claim_queries import QueueClaimQueriesMixin
from .task_categories import CategoryQueueMixin
from .queue_common import (  # noqa: F401 -- re-exported for existing call sites/tests
    DEFAULT_BLOB_THRESHOLD,
    DEFAULT_EVAL_LEASE_SECONDS,
    DEFAULT_LEASE_SECONDS,
    DEFAULT_RESULT_MAX_BYTES,
    DEFAULT_WAKE_DELIVERY_LEASE_SECONDS,
    LEGACY_REPO,
    PROGRESS_PHASE_MAX,
    PROGRESS_SUMMARY_MAX,
    AttachmentRecord,
    ClaimOutcome,
    CompletionOutcome,
    CreationOutcome,
    RunWaiterWakeOperation,
    ResultTooLargeError,
    ResultValidationError,
    StructuredResult,
    Task,
    TaskAttachmentEntry,
    VerificationRequest,
    WakeOperation,
    _BUSY_TIMEOUT_MS,
    _CLAIM_REJECTION_EVENT_LIMIT,
    _COLUMNS,
    _MAX_AFFINITY,
    _TASK_BULK_SELECT,
    _TASK_SELECT,
    _check_expected_status,
    _claimant_worktree_machine,
    _clip,
    _progress_snapshot,
    _task_transition_spec,
    encode_result,
    machine_matches,
    worker_id_for,
    _PROGRESS_PR_MAX,
    _TASK_DB_COLUMNS,
)
from .queue_completion_review import QueueCompletionReviewMixin
from .queue_excludes import QueueExcludeMixin
from .queue_execution_custody import QueueExecutionCustodyMixin
from .queue_execution_handoff import QueueExecutionHandoffMixin
from .queue_execution_runtimes import QueueExecutionRuntimesMixin
from .queue_execution_scopes import QueueExecutionScopesMixin
from .queue_execution_wakes import QueueExecutionWakesMixin
from .queue_handoff_fallback import HandoffFallbackMixin
from .queue_lifecycle import QueueLifecycleMixin
from .queue_liveness import LivenessMixin
from .queue_notifications import QueueNotificationMixin
from .queue_run_waiter_transition_cleanup import QueueRunWaiterTransitionCleanupMixin
from .queue_run_waiters import QueueRunWaitersMixin
from .queue_producer_fences import (  # noqa: F401 -- re-exported for existing call sites/tests
    ProducerFenceError,
    ProducerFenceMixin,
    ProducerScopeState,
    ProducerScopeTransition,
    ProducerScopeValidationError,
)
from .queue_records import (  # noqa: F401 -- re-exported for existing call sites/tests
    ExclusiveKeyBusyError,
    ResourceReservation,
    ScheduleLease,
    ScheduleRecord,
    SpawnReservation,
    SpawnState,
    Status,
    TaskError,
)
from .queue_agent_backed_repo import AgentBackedRepoMixin
from .queue_schema_migrations import run_queue_schema_migrations
from .queue_pool_catalog import QueuePoolCatalogMixin
from .queue_pool_decline import PoolDeclineMixin
from .queue_schedule_registry import ScheduleRegistrationMixin
from .queue_spawn_history import SpawnHistoryMixin
from .queue_spawn_rearm import SpawnRearmMixin
from .queue_spawn_conclusion import SpawnConclusionMixin
from .queue_spawn_reservations import (  # noqa: F401 -- re-exported for existing call sites/tests
    SpawnReservationMixin,
    spawn_key,
)
from .queue_storage import QueueStorageMixin
from .queue_standing_charters import QueueStandingChartersMixin
from .queue_standing_recovery import QueueStandingRecoveryMixin
from .queue_standing_sources import QueueStandingSourcesMixin
from .queue_task_recovery import TaskRecoveryMixin
from .queue_relevance import QueueRelevanceMixin
from .queue_relevance_evaluations import QueueRelevanceEvaluationsMixin
from .queue_relevance_finalize_first import QueueRelevanceFinalizeFirstMixin
from .queue_task_relationships import QueueTaskRelationshipsMixin
from .assignment_workspace import RelationshipWriter
from .queue_steering import QueueSteeringMixin
from .queue_suspend import QueueSuspendMixin
from .queue_submission_rejection import QueueSubmissionRejectionMixin
from .queue_submission_preparation import QueueSubmissionPreparationMixin
from .queue_verification_requests import QueueVerificationRequestsMixin
from .registrations import (  # noqa: F401 -- re-exported for existing call sites/tests
    RegistrationError,
    RegistrationKind,
    RegistrationRecord,
    RegistrationStatus,
    derive_registration_id,
    validate_registration,
)


class _ClosingConnection(LegacyConnection):
    """Retain SQLite transaction handling, then release the operation's handle."""

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]:
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


class _PooledConnection(LegacyConnection):
    """Thread-local reusable SQLite connection that commits/rolls back on exit."""

    _owner: TaskQueue | None = None
    _thread_ref: weakref.ref[threading.Thread] | None = None
    _in_use: bool = False
    _discarded: bool = False

    def _force_close(self) -> None:
        with contextlib.suppress(sqlite3.Error):
            super().close()

    def close(self) -> None:
        """Release a direct-close caller back to the pool (or force-close if discarded)."""
        try:
            if self.in_transaction:
                self.rollback()
        except sqlite3.Error:
            self._discarded = True
        owner = self._owner
        if owner is not None:
            should_evict = False
            with owner._pool_lock:
                self._in_use = False
                should_evict = self._discarded or owner._closed
            if should_evict:
                owner._evict_pooled(self)
        else:
            self._in_use = False
            self._force_close()

    def __enter__(self) -> _PooledConnection:
        owner = self._owner
        if owner is not None:
            with owner._pool_lock:
                self._in_use = True
        else:
            self._in_use = True
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]:
        try:
            if self.in_transaction:
                if exc_type is None:
                    self.commit()
                else:
                    self.rollback()
            return False
        except BaseException:
            self._discarded = True
            raise
        finally:
            if exc_type is not None and issubclass(exc_type, sqlite3.Error):
                self._discarded = True
            owner = self._owner
            if owner is not None:
                should_evict = False
                with owner._pool_lock:
                    self._in_use = False
                    should_evict = self._discarded or owner._closed
                if should_evict:
                    owner._evict_pooled(self)
            else:
                self._in_use = False


class TaskQueue(
    QueueStandingRecoveryMixin,
    QueueStandingSourcesMixin,
    QueueStandingChartersMixin,
    QueueSubmissionPreparationMixin,
    QueueTaskRelationshipsMixin,
    PoolDeclineMixin,
    TaskRecoveryMixin,
    QueueRelevanceMixin,
    QueueRelevanceEvaluationsMixin,
    QueueRelevanceFinalizeFirstMixin,
    QueuePoolCatalogMixin,
    QueueExecutionWakesMixin,
    QueueExecutionRuntimesMixin,
    QueueExecutionScopesMixin,
    QueueExecutionCustodyMixin,
    QueueExecutionHandoffMixin,
    CategoryQueueMixin,
    ScheduleRegistrationMixin,
    SpawnReservationMixin,
    SpawnConclusionMixin,
    SpawnRearmMixin,
    SpawnHistoryMixin,
    ProducerFenceMixin,
    QueueStorageMixin,
    AgentBackedRepoMixin,
    QueueClaimQueriesMixin,
    QueueLifecycleMixin,
    QueueExcludeMixin,
    QueueSuspendMixin,
    QueueVerificationRequestsMixin,
    QueueCompletionReviewMixin,
    QueueSubmissionRejectionMixin,
    LivenessMixin,
    HandoffFallbackMixin,
    QueueRunWaiterTransitionCleanupMixin,
    QueueRunWaitersMixin,
    QueueSteeringMixin,
    QueueNotificationMixin,
):
    """A leased, capability-gated task queue over a SQLite database file.

    Instances are cheap; each operation opens its own short-lived connection so
    the queue is safe to share across threads (each thread gets its own
    connection). WAL mode + ``BEGIN IMMEDIATE`` on the write path give atomic
    claims without a process-wide lock.
    """

    #: The states a dedup *sweep* spans -- every state except the terminal
    #: ``abandoned`` (an abandoned task is not a live duplicate of new work).
    #: This is the corpus the agent-driven "sweep + explore + verify" dedup
    #: flow reads before creating a task; see :meth:`sweep`. Includes
    #: ``completed`` alongside ``submitted`` (2026-09-25): a truly completed
    #: task is exactly as real a prior instance of the work as a merely
    #: submitted one -- the confirm step doesn't make it any less relevant to
    #: dedup.
    SWEEP_STATES = (
        Status.PROPOSED,
        Status.QUEUED,
        Status.CLAIMED,
        Status.STARTED,
        Status.SUSPENDED,
        Status.SUBMITTED,
        Status.COMPLETED,
    )

    def __init__(
        self,
        db_path: str | Path,
        *,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        eval_lease_seconds: int = DEFAULT_EVAL_LEASE_SECONDS,
        payload_dir: str | Path | None = None,
        blob_threshold: int = DEFAULT_BLOB_THRESHOLD,
        result_max_bytes: int = DEFAULT_RESULT_MAX_BYTES,
        worker_admission: Callable[[], None] | None = None,
        relationship_writer: RelationshipWriter | None = None,
        relationship_authority: str | None = None,
        standing_relationship_writer: RelationshipWriter | None = None,
        ordinary_relationship_writer: RelationshipWriter | None = None,
        reuse_connections: bool = False,
    ):
        self.db_path = str(db_path)
        self.lease_seconds = lease_seconds
        #: Tight lease for an evaluation-mode claim (see ``claim_one(evaluation=)``).
        self.eval_lease_seconds = eval_lease_seconds
        self.blob_threshold = blob_threshold
        self.result_max_bytes = result_max_bytes
        self._worker_admission = worker_admission
        self._spawn_admission = worker_admission.require_spawn if isinstance(worker_admission, InstallationWorkerAdmission) else None
        self._relationship_writer = relationship_writer
        self._relationship_authority = relationship_authority
        self._standing_relationship_writer = standing_relationship_writer
        self._ordinary_relationship_writer = ordinary_relationship_writer
        if relationship_writer is not None and relationship_authority not in {"local", "central"}:
            raise ValueError("relationship writer requires its original local or central queue authority")
        self._wake_notifier: Callable[[], None] | None = None
        self._owned_transition_notifier: Callable[[], None] | None = None
        self._run_waiter_prepare_notifier: Callable[[], None] | None = None
        self._reuse_connections = bool(reuse_connections)
        self._pool_local = threading.local()
        self._pool_lock = threading.Lock()
        self._pooled_conns: set[_PooledConnection] = set()
        self._closed = False
        self._wal_configured = False
        # Blobs live in a ``payloads/`` directory beside the queue DB unless the
        # caller overrides it (e.g. a shared blob volume).
        if payload_dir is None:
            payload_dir = Path(self.db_path).parent / "payloads"
        self.payloads = PayloadStore(payload_dir)
        self._migrate()

    def require_worker_admission(self) -> None:
        """Check one admission attempt without imposing ambient host policy."""
        if self._worker_admission is not None:
            self._worker_admission()

    # -- connection / schema -------------------------------------------------

    def _sqlite_connect(
        self, *, factory: type[sqlite3.Connection], check_same_thread: bool,
    ) -> sqlite3.Connection:
        return open_legacy_connection(
            self.db_path, timeout=_BUSY_TIMEOUT_MS / 1000, isolation_level=None,
            factory=factory, check_same_thread=check_same_thread,
        )

    def _open_connection(
        self, *, factory: type[sqlite3.Connection], check_same_thread: bool = True,
        configure_wal: bool = True,
    ) -> sqlite3.Connection:
        conn = self._sqlite_connect(factory=factory, check_same_thread=check_same_thread)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
            if configure_wal:
                deadline = time.monotonic() + (_BUSY_TIMEOUT_MS / 1000)
                while True:
                    try:
                        conn.execute("PRAGMA journal_mode=WAL")
                        break
                    except sqlite3.OperationalError as exc:
                        if "locked" not in str(exc).lower() or time.monotonic() >= deadline:
                            raise
                        time.sleep(0.05)
                self._wal_configured = True
            conn.execute("PRAGMA foreign_keys=ON")
        except BaseException:
            conn.close()
            raise
        return conn

    def _evict_pooled(self, conn: _PooledConnection) -> None:
        with self._pool_lock:
            self._pooled_conns.discard(conn)
        if getattr(self._pool_local, "conn", None) is conn:
            self._pool_local.conn = None
        conn._force_close()

    def _reap_dead_thread_conns(self) -> None:
        """Close idle pooled connections whose owning worker threads have exited."""
        to_close: list[_PooledConnection] = []
        with self._pool_lock:
            for conn in list(self._pooled_conns):
                if conn._in_use:
                    continue
                thread = conn._thread_ref() if conn._thread_ref is not None else None
                if thread is None or not thread.is_alive():
                    conn._discarded = True
                    self._pooled_conns.discard(conn)
                    to_close.append(conn)
        for conn in to_close:
            conn._force_close()

    def close(self) -> None:
        """Close all idle thread-local pooled connections and mark active ones for close on exit."""
        to_close: list[_PooledConnection] = []
        with self._pool_lock:
            self._closed = True
            for conn in list(self._pooled_conns):
                conn._discarded = True
                if not conn._in_use:
                    self._pooled_conns.discard(conn)
                    to_close.append(conn)
        self._pool_local.conn = None
        for conn in to_close:
            conn._force_close()

    def _connect(self) -> sqlite3.Connection:
        if not self._reuse_connections or self._closed or not self._wal_configured:
            return self._open_connection(
                factory=_ClosingConnection,
                configure_wal=True,
            )
        cached: _PooledConnection | None = getattr(self._pool_local, "conn", None)
        if cached is not None:
            with self._pool_lock:
                if self._closed or cached._discarded:
                    self._pool_local.conn = None
                    cached = None
                elif cached._in_use:
                    # Re-entrant _connect() on the same thread gets an isolated handle.
                    return self._open_connection(factory=_ClosingConnection, configure_wal=False)
                else:
                    cached._in_use = True
                    return cached
        self._reap_dead_thread_conns()
        raw = self._open_connection(
            factory=_PooledConnection, check_same_thread=False, configure_wal=False,
        )
        assert isinstance(raw, _PooledConnection)
        raw._owner = self
        raw._thread_ref = weakref.ref(threading.current_thread())
        with self._pool_lock:
            if self._closed:
                raw._force_close()
                return self._open_connection(factory=_ClosingConnection, configure_wal=False)
            raw._in_use = True
            self._pooled_conns.add(raw)
        self._pool_local.conn = raw
        return raw

    def _migrate(self) -> None:
        with self._connect() as conn:
            run_queue_schema_migrations(conn, now_fn=self._now)
            self._ensure_handoff_fallback_schema(conn)
            self._migrate_producer_schema(conn)
            self._migrate_execution_handoff(conn)
            self._migrate_execution_custody(conn)
            self._migrate_execution_scopes(conn)
            self._migrate_execution_runtimes(conn)
            self._migrate_execution_wakes(conn)
            self._migrate_task_recovery(conn)
            self._migrate_task_relevance(conn)
            self._migrate_relevance_evaluations(conn)
            self._migrate_pool_catalog(conn)
            from .current_driver_schema import migrate as migrate_current_drivers
            migrate_current_drivers(conn)
            from .queue_relationship_schema import migrate_relationships
            migrate_relationships(conn)
            from .queue_assignment_cohort import migrate_allocation_cohorts
            migrate_allocation_cohorts(conn)
            from .queue_session_origin import migrate as migrate_session_origins
            migrate_session_origins(conn)
            from .queue_submission_preparation import migrate_submission_preparation
            migrate_submission_preparation(conn)
            from .queue_standing_schema import migrate_standing_charters
            migrate_standing_charters(conn)
            from .task_execution import migrate_execution_intent
            migrate_execution_intent(conn)
            from .queue_standing_sources import migrate_standing_sources
            migrate_standing_sources(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS coordinator_fencing ("
                " singleton INTEGER PRIMARY KEY CHECK (singleton = 1),"
                " epoch INTEGER NOT NULL CHECK (epoch >= 0))"
            )

    def advance_fencing_epoch(self, epoch: int) -> int:
        """Retain the coordinator's nondecreasing floor with its durable queue."""
        if type(epoch) is not int or not 0 <= epoch < 2**63:
            raise ValueError("fencing epoch must be a nonnegative integer below 2**63")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT epoch FROM coordinator_fencing WHERE singleton = 1"
            ).fetchone()
            if row is not None and epoch <= row["epoch"]:
                return int(row["epoch"])
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO coordinator_fencing (singleton, epoch) VALUES (1, ?)"
                " ON CONFLICT(singleton) DO UPDATE"
                " SET epoch = MAX(coordinator_fencing.epoch, excluded.epoch)",
                (epoch,),
            )
            floor = conn.execute(
                "SELECT epoch FROM coordinator_fencing WHERE singleton = 1"
            ).fetchone()["epoch"]
            conn.commit()
            return int(floor)

    @staticmethod
    def _migrate_producer_schema(conn: sqlite3.Connection) -> None:
        """Install the producer-fence schema under one migration write lock."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            # The first fence prototype keyed authority by source+label. It was
            # never released; preserve any local prototype tables for inspection
            # but do not let their label-dependent authority reopen a real source.
            scope_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(producer_scopes)")
            }
            history_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(producer_scope_generations)")
            }
            legacy_scope = bool(scope_columns) and "repo" not in scope_columns
            legacy_history = bool(history_columns) and "repo" not in history_columns
            if legacy_scope or legacy_history:
                # A renamed table keeps its old index name, which would block
                # creation of the canonical index on the replacement table.
                conn.execute("DROP INDEX IF EXISTS idx_producer_scope_history")
                if legacy_scope:
                    conn.execute("ALTER TABLE producer_scopes RENAME TO producer_scopes_label_v1")
                if legacy_history:
                    conn.execute(
                        "ALTER TABLE producer_scope_generations "
                        "RENAME TO producer_scope_generations_label_v1"
                    )
            # Coordinator-owned task-create generations. A scope is permanently
            # one canonical repo lane + one exact task source. An optional label
            # also protects that label from alternate or omitted source claims;
            # omission under the managed source is rejected. Every handoff
            # retires N and activates N+1 atomically.
            conn.execute(
                "CREATE TABLE IF NOT EXISTS producer_scopes ("
                "  repo TEXT NOT NULL,"
                "  source TEXT NOT NULL,"
                "  required_label TEXT,"
                "  current_generation INTEGER NOT NULL,"
                "  active_producer TEXT NOT NULL,"
                "  capability_hash TEXT NOT NULL,"
                "  created_at REAL NOT NULL,"
                "  updated_at REAL NOT NULL,"
                "  PRIMARY KEY(repo, source)"
                ")"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS producer_scope_generations ("
                "  repo TEXT NOT NULL,"
                "  source TEXT NOT NULL,"
                "  generation INTEGER NOT NULL,"
                "  producer_id TEXT NOT NULL,"
                "  capability_hash TEXT NOT NULL,"
                "  required_label TEXT,"
                "  state TEXT NOT NULL,"
                "  activated_at REAL NOT NULL,"
                "  retired_at REAL,"
                "  PRIMARY KEY(repo, source, generation)"
                ")"
            )
            desired_history_index = (
                "CREATE INDEX idx_producer_scope_history "
                "ON producer_scope_generations(repo, source, generation DESC)"
            )
            current_history_index = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' "
                "AND name = 'idx_producer_scope_history'"
            ).fetchone()
            current_history_sql = (
                " ".join(str(current_history_index["sql"] or "").split())
                if current_history_index
                else ""
            )
            if current_history_sql != desired_history_index:
                conn.execute("DROP INDEX IF EXISTS idx_producer_scope_history")
                conn.execute(desired_history_index)
            # Accepted managed create requests are durable independently from a
            # task's lifecycle and from ordinary dedup.
            conn.execute(
                "CREATE TABLE IF NOT EXISTS producer_create_requests ("
                "  repo TEXT NOT NULL,"
                "  source TEXT NOT NULL,"
                "  generation INTEGER NOT NULL,"
                "  request_id TEXT NOT NULL,"
                "  request_hash TEXT NOT NULL,"
                "  producer_id TEXT NOT NULL,"
                "  task_id TEXT NOT NULL,"
                "  accepted_at REAL NOT NULL,"
                "  PRIMARY KEY(repo, source, generation, request_id)"
                ")"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_producer_requests_task "
                "ON producer_create_requests(task_id)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS producer_claim_rejections ("
                "  task_id TEXT NOT NULL,"
                "  fingerprint TEXT NOT NULL,"
                "  observed_at REAL NOT NULL,"
                "  PRIMARY KEY(task_id, fingerprint)"
                ")"
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    # -- helpers -------------------------------------------------------------
