"""SQLite database -- schema, migrations, and query helpers."""

from __future__ import annotations

import logging
import os
import queue
import sqlite3
import stat
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from .owner_membership_signal import MembershipSignal, commit as commit_membership
from .event_write_queue import EventWriteQueue

log = logging.getLogger("agent-bridge")

SCHEMA_VERSION = 52

# Post-base ``sessions`` columns ensured idempotently on every init, independent
# of ``schema_version``. Version-gated ``ALTER TABLE ... ADD COLUMN`` migrations
# (``if from_version < N: ...``) are skipped for a DB already stamped at/after N,
# so a table that never received a column (created/copied at a higher version, or
# a partial migration) would stay permanently missing it -- which broke the
# elevated daemon's DB and failed every ``usage_update`` (dotfiles #815). All are
# nullable so ``ADD COLUMN`` is always safe.
_SESSIONS_ENSURE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("caller_id", "TEXT"),
    ("caller_session_id", "TEXT"),
    ("context_size", "INTEGER"),
    ("context_used", "INTEGER"),
    ("usage_model", "TEXT"),
    ("last_usage_at", "REAL"),
    ("predecessor_id", "TEXT"),
    ("successor_id", "TEXT"),
    ("handoff_at", "REAL"),
    ("background_recovery_enabled", "INTEGER NOT NULL DEFAULT 1"),
    ("cold_recovery_stop_token", "TEXT"),
)

# A live interactive session is kept alive by the extension's 30s heartbeat
# (HEARTBEAT_MS in extension.mjs). A row whose ``updated_at`` is older than this
# window has missed several heartbeats and is treated as dead when *resolving* a
# worktree handle to its current session -- so a handoff's stale predecessor row
# is never picked over the live successor. Generous (4 missed beats) to tolerate
# a briefly-busy event loop.
LIVE_SESSION_STALE_SECONDS = 120.0

#: Grace window after which a dead live-session row (``expired`` or terminal
#: ``taken-over``) is purged from the registry, bounding the "graveyard" of
#: dead registrations that ``list`` and consumers (Neuron Forge) would
#: otherwise surface indefinitely (#3144). Comfortably longer than the lease so
#: a just-ended row survives a while for debugging (via ``include_dead``) before
#: it self-cleans; consumers don't see it regardless (the default list hides
#: dead rows). ``wedged`` rows are never purged -- their process is alive.
LIVE_SESSION_PURGE_SECONDS = 3600.0


def local_pid_alive(pid: Any) -> bool | None:
    """Best-effort *local* liveness probe for a live-session's CLI ``pid``.

    Returns ``True`` if a process with that pid exists, ``False`` if it provably
    does not, and ``None`` when liveness cannot be determined -- on Windows
    (no safe signal-probe) or for a missing/invalid pid -- in which case the
    caller must fall back to the heartbeat lease.

    The ``live_sessions`` registry is **per-machine**: the bundled extension
    registers only with its *local* bridge (#1485), and cross-machine reach is
    bridge-to-bridge forwarding (the peer records the row on *its* host), so a
    stored pid is always a pid on *this* machine -- a local probe is valid.
    """
    if not isinstance(pid, int) or pid <= 0:
        return None
    if os.name == "nt":  # no safe os.kill(pid, 0) probe on Windows; lease-only
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but owned by another user -- still alive
    except OSError:
        return None
    return True


def live_session_is_fresh(
    row: dict[str, Any],
    now: float,
    stale_seconds: float = LIVE_SESSION_STALE_SECONDS,
) -> bool:
    """Is a live-session registration *fresh* (its heartbeat lease still valid)?

    A registration is fresh when it is still ``status=='live'`` **and** its
    ``updated_at`` heartbeat falls within the lease window. ``updated_at`` is
    refreshed on every register/heartbeat and on event-ingest, so a fresh row
    means the CLI process is still calling home -- the load-bearing liveness
    signal for the ownership guard (#2879) and the inbox freshness lease
    (#2906). Note a turn-derived ``liveness=='stalled'`` row is still *fresh*:
    the process heartbeats even while a turn is silent. A missed-heartbeat row,
    a ``wedged`` row (process alive but the extension stopped heartbeating,
    #3145), or one demoted to ``status!='live'`` by the reaper / a take-over,
    all read as *not* fresh.
    """
    if (row.get("status") or "live") != "live":
        return False
    updated = row.get("updated_at")
    if not isinstance(updated, (int, float)):
        return False
    return updated >= now - stale_seconds

_EVENT_BATCH_MAX = 256
_EVENT_BATCH_WINDOW_SECS = 0.05
_EVENT_WRITE_SENTINEL = object()
_EventWriteItem = tuple[str, int, str, str, float]

_SCHEMA_SQL = """\
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    agent_name TEXT,
    caller_id TEXT,
    caller_session_id TEXT,
    target_dir TEXT,
    target_type TEXT NOT NULL DEFAULT 'local',
    target_json TEXT,
    status TEXT NOT NULL DEFAULT 'created',
    pid INTEGER,
    acp_session_id TEXT,
    config_json TEXT,
    context_size INTEGER,
    context_used INTEGER,
    usage_model TEXT,
    last_usage_at REAL,
    predecessor_id TEXT,
    successor_id TEXT,
    handoff_at REAL,
    background_recovery_enabled INTEGER NOT NULL DEFAULT 1,
    cold_recovery_stop_token TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS cold_outages (
    outage_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    native_session_id TEXT,
    target_json TEXT NOT NULL,
    previous_status TEXT NOT NULL,
    owner_generation TEXT NOT NULL,
    execution_json TEXT NOT NULL,
    interrupted_turns_json TEXT NOT NULL,
    state TEXT NOT NULL,
    error TEXT,
    recovery_generation TEXT,
    recovery_pid INTEGER,
    recovery_start_time TEXT,
    recovery_phase TEXT,
    replacement_json TEXT,
    reconnect_evidence_json TEXT,
    created_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_cold_outage_unresolved
ON cold_outages(session_id) WHERE state != 'reconnected';
CREATE INDEX IF NOT EXISTS idx_cold_outage_session ON cold_outages(session_id);

CREATE TABLE IF NOT EXISTS workspace_embodiments (
    key_digest TEXT PRIMARY KEY,
    facts_digest TEXT NOT NULL,
    normalized_facts_digest TEXT,
    state TEXT NOT NULL,
    worktree_json TEXT,
    session_id TEXT NOT NULL,
    native_session_id TEXT,
    turn_index INTEGER
);
CREATE INDEX IF NOT EXISTS idx_workspace_embodiments_session
ON workspace_embodiments(session_id);

CREATE TABLE IF NOT EXISTS provider_embodiments (
    key_digest TEXT PRIMARY KEY,
    facts_digest TEXT NOT NULL,
    state TEXT NOT NULL,
    session_id TEXT NOT NULL,
    native_session_id TEXT
);

CREATE TABLE IF NOT EXISTS remote_acp_relationships (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL UNIQUE,
    owner TEXT NOT NULL,
    recovery_json TEXT NOT NULL,
    requested_native_id TEXT,
    native_id TEXT,
    claim_json TEXT,
    phase TEXT NOT NULL,
    uncertain INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS remote_acp_relationship_authority (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    id TEXT NOT NULL
);
INSERT OR IGNORE INTO remote_acp_relationship_authority VALUES (1, lower(hex(randomblob(16))));
CREATE INDEX IF NOT EXISTS idx_remote_acp_relationship_ref
    ON remote_acp_relationships(json_extract(claim_json, '$.ref'));

CREATE TABLE IF NOT EXISTS turns (
    session_id TEXT NOT NULL,
    turn_index INTEGER NOT NULL,
    prompt TEXT NOT NULL,
    response_text TEXT DEFAULT '',
    thought_text TEXT DEFAULT '',
    stop_reason TEXT,
    tool_calls_json TEXT DEFAULT '[]',
    started_at REAL,
    completed_at REAL,
    PRIMARY KEY (session_id, turn_index),
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);
CREATE INDEX IF NOT EXISTS idx_turns_session_completed
    ON turns(session_id, completed_at DESC, turn_index DESC);

CREATE TABLE IF NOT EXISTS core_v2_turn_outcomes (
    session_id TEXT NOT NULL,
    turn_index INTEGER NOT NULL,
    session_created_at REAL NOT NULL,
    venue_id TEXT NOT NULL,
    turn_created_at REAL NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('completed','failed','interrupted')),
    PRIMARY KEY (session_id, turn_index),
    FOREIGN KEY (session_id, turn_index) REFERENCES turns(session_id, turn_index) ON DELETE CASCADE ON UPDATE CASCADE
);

CREATE TABLE IF NOT EXISTS events (
    session_id TEXT NOT NULL,
    event_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    data_json TEXT NOT NULL,
    timestamp REAL NOT NULL,
    PRIMARY KEY (session_id, event_id),
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);

CREATE TABLE IF NOT EXISTS delivery_cursors (
    caller_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    last_acked_id INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (caller_id, session_id),
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);

CREATE TABLE IF NOT EXISTS delivery_cursor_invalidations (
    caller_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    prior_last_acked_id INTEGER NOT NULL,
    prior_head_id INTEGER NOT NULL,
    prior_continuity_id TEXT,
    current_continuity_id TEXT,
    invalidated_at REAL NOT NULL,
    PRIMARY KEY (caller_id, session_id),
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);

CREATE TABLE IF NOT EXISTS live_sessions (
    session_id TEXT PRIMARY KEY,
    machine TEXT,
    cwd TEXT,
    canonical_cwd TEXT,
    worktree_id TEXT,
    repo TEXT,
    branch TEXT,
    pid INTEGER,
    role TEXT,
    driven_by TEXT,
    status TEXT NOT NULL DEFAULT 'live',
    turn_state TEXT,
    last_activity_at REAL,
    last_turn_completed_at REAL,
    latest_progress TEXT,
    cli_mode INTEGER NOT NULL DEFAULT 0,
    venue TEXT,
    process_started_at REAL,
    registered_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS live_session_aliases (
    alias_session_id TEXT PRIMARY KEY,
    target_session_id TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS cli_placement_assignments (
    session_id TEXT PRIMARY KEY,
    worktree_id TEXT,
    cwd TEXT,
    canonical_cwd TEXT,
    machine TEXT,
    venue TEXT,
    registered_at REAL,
    updated_at REAL NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_cli_placement_assignments_wt
    ON cli_placement_assignments(worktree_id);

CREATE TABLE IF NOT EXISTS live_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    sender TEXT NOT NULL,
    body TEXT NOT NULL,
    reply_to TEXT,
    kind TEXT NOT NULL DEFAULT 'prompt',
    delivery TEXT NOT NULL DEFAULT 'queue',
    idempotency_key TEXT,
    created_at REAL NOT NULL,
    delivered_at REAL,
    consumed_at REAL,
    consumption_tracked INTEGER NOT NULL DEFAULT 0,
    exact_session INTEGER NOT NULL DEFAULT 0,
    claimed_at REAL,
    outcome TEXT
);

CREATE TABLE IF NOT EXISTS worktree_ownership (
    worktree_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    reserved_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS cli_mode_reservations (
    worktree_id TEXT PRIMARY KEY,
    reservation_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    claimed_by_session_id TEXT,
    venue TEXT
);

CREATE TABLE IF NOT EXISTS pending_prompts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    caller_id TEXT,
    prompt TEXT NOT NULL,
    created_at REAL NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);

CREATE INDEX IF NOT EXISTS idx_sessions_status ON sessions(status);
CREATE INDEX IF NOT EXISTS idx_events_session_id ON events(session_id, event_id);
CREATE INDEX IF NOT EXISTS idx_live_sessions_worktree ON live_sessions(worktree_id);
CREATE INDEX IF NOT EXISTS idx_live_session_aliases_target
    ON live_session_aliases(target_session_id);
CREATE INDEX IF NOT EXISTS idx_live_messages_pending
    ON live_messages(session_id, delivered_at, id);
CREATE INDEX IF NOT EXISTS idx_pending_prompts_session
    ON pending_prompts(session_id, id);
"""
class _CoreMixin:
    """Connection, schema-bootstrap, and low-level query helpers."""

    if TYPE_CHECKING:
        def _init_schema(self) -> None: ...

    def __init__(self, db_path: str | Path, *, read_only: bool = False) -> None:
        self._db_path = Path(db_path).expanduser()
        self._read_only = read_only
        if not read_only:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.Lock()
        from .live_inbox_wakeup import LiveInboxWakeup
        self.live_inbox_wakeup = LiveInboxWakeup()
        self._membership_signal = MembershipSignal()
        self._membership_bind_lock = threading.Lock()
        self._local = threading.local()
        self._event_write_q = EventWriteQueue()
        self._writer_state_lock = threading.Lock()
        self._writer_thread: threading.Thread | None = None
        self._writer_error: BaseException | None = None
        self._local_machine: str | None = None
        self._foreign_machine_keys: frozenset[str] = frozenset()
        self._read_only_file_id: tuple[int, int] | None = None
        self._owner_database_identity: tuple[Path, tuple[int, int]] | None = None
        if read_only:
            try:
                try:
                    before = self._db_path.stat()
                except FileNotFoundError as exc:
                    raise sqlite3.OperationalError("unable to open database file") from exc
                rows = self.execute_read("SELECT version FROM schema_version")
                if len(rows) != 1 or rows[0]["version"] != SCHEMA_VERSION:
                    raise ValueError(
                        "Read-only database requires the current schema; "
                        "supported writable preparation or migration is needed"
                    )
                from .runtime_custody import validate_schema
                from .db_schema import validate_cold_recovery_schema, validate_exact_live_schema
                from .db_session_schema import validate_workspace_creation_identity_schema
                from .inbox_custody import validate_schema as validate_inbox_schema
                from .inbox_consumer_schema import validate_schema as validate_consumer_schema
                from .turn_custody_schema import validate_schema as validate_turn_schema
                from .acquisition_custody_schema import validate_schema as validate_acquisition_schema
                from .creation_custody_schema import validate_schema as validate_creation_schema
                from .creation_launch_schema import validate_schema as validate_creation_launch_schema
                from .provider_creation_launch_schema import validate_schema as validate_provider_launch_schema
                from .creation_writer_schema import validate_schema as validate_creation_writer_schema
                from .mux_question_schema import validate_schema as validate_mux_question_schema
                from .status_schema import validate_schema as validate_status_schema
                from .dispatch_cli_origin import validate_schema as validate_cli_origin_schema
                from .native_send_settlement_schema import validate_schema as validate_send_settlement
                from .managed_message_schema import validate_schema as validate_managed_messages

                validate_schema(self._get_conn())
                validate_cold_recovery_schema(self._get_conn())
                validate_workspace_creation_identity_schema(self._get_conn())
                validate_inbox_schema(self._get_conn())
                validate_consumer_schema(self._get_conn())
                validate_turn_schema(self._get_conn())
                validate_acquisition_schema(self._get_conn())
                validate_creation_schema(self._get_conn())
                validate_creation_launch_schema(self._get_conn())
                validate_provider_launch_schema(self._get_conn())
                validate_creation_writer_schema(self._get_conn())
                validate_mux_question_schema(self._get_conn())
                validate_status_schema(self._get_conn())
                validate_exact_live_schema(self._get_conn())
                validate_cli_origin_schema(self._get_conn())
                validate_send_settlement(self._get_conn())
                validate_managed_messages(self._get_conn())
                after = self._db_path.stat()
                if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                    raise ValueError("Read-only database changed during preparation")
                self._read_only_file_id = (after.st_dev, after.st_ino)
            except BaseException:
                self.close()
                raise
        else:
            path = self._db_path.absolute()
            stable = True
            try:
                initial = path.lstat()
            except FileNotFoundError:
                initial = None
            except OSError:
                initial, stable = None, False
            self._init_schema()
            try:
                opened = path.lstat()
                if stable and stat.S_ISREG(opened.st_mode) and (initial is None or os.path.samestat(initial, opened)):
                    self._owner_database_identity = (path, (opened.st_dev, opened.st_ino))
            except OSError:
                pass

    @property
    def owner_database_identity(self) -> tuple[Path, tuple[int, int]] | None:
        """Return the original writable owner's database identity, not a fresh path sample."""
        return self._owner_database_identity

    @property
    def read_only(self) -> bool:
        """Whether this connection owner is barred from writes and migration."""
        return self._read_only

    @property
    def db_path(self) -> Path:
        """The resolved on-disk path of this database file."""
        return self._db_path

    def _get_conn(self, *, nowait: bool = False) -> sqlite3.Connection:
        """Get a thread-local connection."""
        if not hasattr(self._local, "conn") or self._local.conn is None:
            target = (
                self._db_path.absolute().as_uri() + "?mode=ro"
                if self._read_only else str(self._db_path)
            )
            from .owner_membership import MembershipConnection

            conn = sqlite3.connect(
                target, uri=self._read_only, check_same_thread=False,
                timeout=0 if self._read_only or nowait else 5.0,
                factory=MembershipConnection,
            )
            conn.membership_database = self
            conn.row_factory = sqlite3.Row
            if self._read_only:
                conn.execute("PRAGMA query_only=ON")
                conn.execute("PRAGMA foreign_keys=ON")
                self._local.conn = conn
                return conn
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                # NORMAL (vs the default FULL) skips the per-commit fsync of the WAL,
                # syncing only at checkpoints. Safe under WAL -- a power loss can lose
                # the last few commits but never corrupts the db. ~3x faster event
                # ingestion, which runs on the loop draining the ACP/SSH pipe (#99).
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA foreign_keys=ON")
                if nowait:
                    conn.execute("PRAGMA busy_timeout=5000")
            except BaseException:
                conn.close()
                raise
            self._local.conn = conn
        return cast(sqlite3.Connection, self._local.conn)

    @contextmanager
    def _write_connection(self, *, nowait: bool = False) -> Iterator[sqlite3.Connection]:
        if not self._write_lock.acquire(blocking=not nowait):
            raise BlockingIOError("database writer is busy")
        try:
            conn = self._get_conn(nowait=True) if nowait else self._get_conn()
            timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) if nowait else None
            if timeout is not None:
                conn.execute("PRAGMA busy_timeout=0")
            try:
                yield conn
            finally:
                if timeout is not None:
                    conn.execute(f"PRAGMA busy_timeout={timeout}")
        finally:
            self._write_lock.release()

    def start_writer(self) -> None:
        """Start the background event writer thread if it is not already running."""
        if self._read_only:
            raise PermissionError("Read-only database cannot start an event writer")
        with self._writer_state_lock:
            if self._writer_thread is not None and self._writer_thread.is_alive():
                return
            self._writer_error = None
            self._writer_thread = threading.Thread(
                target=self._event_writer_loop,
                name="agent-bridge-event-writer",
                daemon=True,
            )
            self._writer_thread.start()

    def stop_writer(self) -> None:
        """Flush queued events and stop the background event writer thread."""
        thread = self._writer_thread
        if thread is None or not thread.is_alive():
            if self._event_write_q.unfinished_tasks:
                self.flush()
            self._raise_writer_error()
            return

        self._event_write_q.put(_EVENT_WRITE_SENTINEL)
        self._event_write_q.join()
        thread.join(timeout=5.0)
        if thread.is_alive():
            raise RuntimeError("event writer thread did not stop")
        self._raise_writer_error()

    def flush(self, *, session_id: str | None = None) -> None:
        """Block until previously queued writes settle, optionally for one session."""
        if self._read_only:
            if self._event_write_q.unfinished_tasks:
                raise PermissionError("Read-only database has unexpected queued writes")
            return
        if threading.current_thread() is self._writer_thread:
            return
        self.start_writer()
        if session_id is None:
            self._event_write_q.join()
        else:
            self._event_write_q.wait_for_session(session_id)
        self._raise_writer_error()

    def flush_session_until(self, session_id: str, deadline: float) -> None:
        self.start_writer()
        if not self._event_write_q.wait_for_session(session_id, timeout=max(0.0, deadline - time.monotonic())):
            raise TimeoutError("session event writes did not settle")
        self._raise_writer_error()

    def close(self) -> None:
        """Flush pending event writes, stop the writer, and close this thread's connection."""
        wakeup = getattr(self, "live_inbox_wakeup", None)
        if wakeup is not None:
            wakeup.notify_all()
        membership = getattr(self, "_owner_membership_source", None)
        if membership is not None:
            try:
                membership.close()
            except Exception as exc:
                log.error("Membership observer close failed (%s)", type(exc).__name__)
        self.stop_writer()
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def _raise_writer_error(self) -> None:
        # Read-and-clear: surface a recorded writer error exactly ONCE, then
        # reset the latch. Previously the latch stayed set until a full
        # writer-thread restart, so a single failed batch re-raised on EVERY
        # subsequent flush()/read and 500'd the whole daemon indefinitely --
        # status/resume/cursor/turns for healthy AND wedged sessions alike
        # (dotfiles #1282). Self-healing surfacing keeps a genuine failure
        # visible without wedging unrelated reads.
        with self._writer_state_lock:
            exc = self._writer_error
            self._writer_error = None
        if exc is not None:
            raise RuntimeError("event writer failed") from exc

    def _record_writer_error(self, exc: BaseException) -> None:
        with self._writer_state_lock:
            self._writer_error = exc

    def _event_writer_loop(self) -> None:
        """Persist queued event writes in batches on a dedicated SQLite connection."""
        try:
            while True:
                item = self._event_write_q.get()
                if item is _EVENT_WRITE_SENTINEL:
                    self._event_write_q.task_done()
                    self._drain_event_queue_for_stop()
                    return

                batch = [cast(_EventWriteItem, item)]
                deadline = time.monotonic() + _EVENT_BATCH_WINDOW_SECS
                while len(batch) < _EVENT_BATCH_MAX:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        item = self._event_write_q.get(timeout=remaining)
                    except queue.Empty:
                        break
                    if item is _EVENT_WRITE_SENTINEL:
                        self._commit_event_batch(batch)
                        self._event_write_q.task_done()
                        self._drain_event_queue_for_stop()
                        return
                    batch.append(cast(_EventWriteItem, item))

                self._commit_event_batch(batch)
        finally:
            conn = getattr(self._local, "conn", None)
            if conn is not None:
                conn.close()
                self._local.conn = None

    def _drain_event_queue_for_stop(self) -> None:
        batch: list[_EventWriteItem] = []
        while True:
            try:
                item = self._event_write_q.get_nowait()
            except queue.Empty:
                break
            if item is _EVENT_WRITE_SENTINEL:
                self._event_write_q.task_done()
                continue
            batch.append(cast(_EventWriteItem, item))
            if len(batch) >= _EVENT_BATCH_MAX:
                self._commit_event_batch(batch)
                batch = []
        self._commit_event_batch(batch)

    def _commit_event_batch(self, batch: list[_EventWriteItem]) -> None:
        if not batch:
            return
        try:
            self._write_event_batch(batch)
        except Exception as exc:
            self._record_writer_error(exc)
            log.exception("Failed to persist %d queued event(s)", len(batch))
        finally:
            self._event_write_q.finish_batch(batch)

    def _write_event_batch(self, batch: list[_EventWriteItem]) -> None:
        conn = self._get_conn()
        with self._write_lock:
            try:
                conn.executemany(
                    "INSERT INTO events "
                    "(session_id, event_id, event_type, data_json, timestamp) "
                    "VALUES (?, ?, ?, ?, ?)",
                    batch,
                )
                commit_membership(conn, membership=False)
            except sqlite3.IntegrityError:
                # `executemany` is atomic: ONE bad row (an orphan event whose
                # session_id has no `sessions` parent -- a lifecycle/write-
                # ordering race -- or a duplicate (session_id, event_id)) would
                # otherwise drop every GOOD event in the batch AND latch
                # `_writer_error`, which then 500s every later flush()/read for
                # ALL sessions, wedging the daemon (dotfiles #1282). Fall back
                # to row-by-row inserts, skipping only the offenders so good
                # events still land and no writer error is recorded.
                conn.rollback()
                self._write_event_batch_rowwise(conn, batch)
            except Exception:
                conn.rollback()
                raise

    def _write_event_batch_rowwise(
        self, conn: sqlite3.Connection, batch: list[_EventWriteItem]
    ) -> None:
        """Insert events one-by-one, skipping constraint-violating rows.

        Called only after a batch ``executemany`` hit an ``IntegrityError``,
        with ``self._write_lock`` already held by the caller. Orphan-session
        events (no matching ``sessions`` row) and duplicate
        ``(session_id, event_id)`` rows are dropped with a warning rather than
        raising -- an unattachable event is unreadable anyway, and dropping it
        is far cheaper than wedging every read. Non-integrity errors still
        propagate (a genuine write failure is worth surfacing).
        """
        skipped: list[str] = []
        for item in batch:
            try:
                conn.execute(
                    "INSERT INTO events "
                    "(session_id, event_id, event_type, data_json, timestamp) "
                    "VALUES (?, ?, ?, ?, ?)",
                    item,
                )
            except sqlite3.IntegrityError:
                sid = item[0] if isinstance(item, (tuple, list)) and item else "?"
                skipped.append(str(sid))
        commit_membership(conn, membership=False)
        if skipped:
            distinct = sorted(set(skipped))
            log.warning(
                "Dropped %d event(s) with no/duplicate session parent -- kept "
                "the rest of the batch (orphan session_id(s): %s) (dotfiles "
                "#1282)",
                len(skipped), ", ".join(distinct[:5]),
            )

    def execute_write(
        self, sql: str, params: tuple[Any, ...] = (), *, membership: bool = False,
    ) -> sqlite3.Cursor:
        """Execute a write query under the write lock."""
        if self._read_only:
            raise PermissionError("Read-only database cannot execute writes")
        conn = self._get_conn()
        with self._write_lock:
            try:
                cursor = conn.execute(sql, params)
                commit_membership(conn, membership=membership)
                return cursor
            except BaseException:
                conn.rollback()
                raise

    def execute_read(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        """Execute a read query (no lock needed with WAL)."""
        conn = self._get_conn()
        return conn.execute(sql, params).fetchall()
