"""SQLite journal and kernel-custodied finite worker."""

from __future__ import annotations

import hashlib
import codecs
import json
import math
import os
import re
import sqlite3
import sys
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence, TextIO, cast, overload

from single_instance_lease.operation import OperationLock, OperationLockedError
from . import _invocation, authority, boot, foundation_state
from ._self_wait import refuse_self_wait as _refuse_self_wait
from ._directory import create_queue_directory
from .pending_updates import (
    capture_home as _capture_home,
    peek_next_request as _peek_next_request,
    prepare_scope_cache as _prepare_scope_cache,
    supersede_waiting as _supersede_waiting,
)
from ._explicit import run_explicit as run_explicit
from .automatic_updates import automatic_update_refusal as automatic_update_refusal

SCHEMA = 4
STATES = frozenset({"pending", "running", "completed", "interrupted", "blocked"})
_QUEUE_FENCE_GUIDANCE = ("inspect with 'worktree-manager update --recovery-status --json', "
                        "then settle with '--recover-after-restart' after reboot or "
                        "'--recover-for-repair' on the same boot (explicit release without cleanup proof; does not replay)")
_active_transaction: ContextVar[Transaction | None] = ContextVar("update_driver_active_transaction", default=None)


class DriverError(RuntimeError):
    """Installation driver failure; never a successful update."""


class InvalidRequestError(DriverError):
    """The safe request or trusted invocation is invalid."""


class StateError(DriverError):
    """Unsupported, malformed or inaccessible durable state."""


class UnrecoverableQueueError(StateError):
    """Structurally corrupt or unsupported queue database/record state."""


class HotJournalRecoveryError(StateError):
    """Read-only observation hit a hot SQLite rollback journal needing writable recovery."""


class RequestNotFoundError(DriverError):
    """No durable request has this identifier."""


class SpawnError(DriverError):
    """A caller-independent worker could not be launched."""


class InterruptedError(DriverError):
    """Uncertain work fences further installation."""


@dataclass(frozen=True)
class RequestSpec:
    """Credential-free normalized request identity, supplied by a product adapter."""

    backend: str
    argv: tuple[str, ...] = ()
    project: str = ""
    cwd: str = ""
    source: str = ""
    context: tuple[tuple[str, str], ...] = ()
    repair: bool = False
    killswitch_path: str = ""
    authority: str = ""


@dataclass(frozen=True)
class TrustedRunner:
    """Internal pinned invocation, never constructed from an arbitrary CLI command."""

    argv: tuple[str, ...]
    cwd: str
    timeout: float = 7200
    env: tuple[tuple[str, str], ...] = ()
    context_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class Request:
    id: str
    spec: RequestSpec
    runner: TrustedRunner
    state: str
    exit_code: int | None
    error: str | None
    created_at: float
    started_at: float | None
    finished_at: float | None
    log_path: Path
    boot_id: str | None = None
    settled_boot_id: str | None = None
    settled_at: float | None = None
    settlement_kind: str | None = None
    recovery_authority: str | None = None
    released_at: float | None = None

    @property
    def unresolved(self) -> bool:
        return (
            (
                self.state in {"running", "interrupted", "blocked"}
                or (self.state == "pending" and any(
                    value is not None for value in (self.started_at, self.finished_at, self.boot_id)
                ))
            )
            and self.settled_at is None and self.released_at is None
        )


def default_root() -> Path:
    """Per-user execution-space root; no ambient root override is trusted."""
    return Path.home() / ".copilot-extensions" / "update-driver"


def _root(root: Path | None) -> Path:
    path = Path(root) if root is not None else default_root()
    if not path.is_absolute():
        raise StateError("driver root must be absolute")
    # Never let a changed junction/symlink silently select another execution space.
    if path.resolve() != path:
        raise StateError("driver root must not traverse a symlink or reparse point")
    return path


def _text(value: object) -> str:
    if not isinstance(value, str) or "\0" in value or len(value) > 32768:
        raise InvalidRequestError("request fields must be bounded NUL-free strings")
    return value


def _vector(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or len(value) > 512:
        raise InvalidRequestError("argument vector must contain at most 512 strings")
    return tuple(_text(item) for item in value)


def _spec(spec: RequestSpec) -> RequestSpec:
    return _invocation.validate_spec(spec)


def _spec_document(spec: RequestSpec) -> dict[str, Any]:
    document = asdict(spec)
    if not spec.repair:
        # Preserve identities and downlevel readability of ordinary queued jobs.
        document.pop("repair")
    if not spec.killswitch_path:
        document.pop("killswitch_path")
    if not spec.authority:
        document.pop("authority")
    return document


def _automatic_update_inhibited(spec: RequestSpec) -> bool:
    return automatic_update_refusal(spec) is not None


def _runner(runner: TrustedRunner) -> TrustedRunner:
    return _invocation.validate_runner(runner)


def runtime_command(
    module: str, args: Sequence[str] = (),
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Construct this runtime's retained module invocation, not a latest-slot lookup."""
    return _invocation.runtime_command(module, args)


def runtime_script_command(
    path: str | os.PathLike[str], args: Sequence[str] = (),
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Construct this runtime's retained absolute-script invocation."""
    return _invocation.runtime_script_command(path, args)


def _runtime_command(
    entry: tuple[str, ...], args: Sequence[str],
) -> tuple[tuple[str, ...], dict[str, str]]:
    return _invocation.retained_runtime_command(entry, args)


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _validate_db(db: sqlite3.Connection) -> None:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version not in {2, 3, SCHEMA, authority.LEGACY_SCHEMA_VERSION, authority.SCHEMA_VERSION}:
        raise UnrecoverableQueueError("unsupported update-driver schema")
    columns = {row[1] for row in db.execute("PRAGMA table_info(requests)")}
    expected = {
        "id", "identity", "spec", "runner", "state", "exit_code", "error",
        "created_at", "started_at", "finished_at", "boot_id", "settled_boot_id", "settled_at",
    }
    if version >= 3:
        expected.add("settlement_kind")
    if version >= 4:
        expected.update({"recovery_authority", "released_at"})
    if columns != expected:
        raise UnrecoverableQueueError("malformed update-driver schema")
    if version in (authority.LEGACY_SCHEMA_VERSION, authority.SCHEMA_VERSION):
        try:
            authority.validate(db)
        except authority.AuthorityError as error:
            raise UnrecoverableQueueError("malformed update authority state") from error


def _upgrade_schema(db: sqlite3.Connection, root: Path, custody: OperationLock) -> None:
    """Migrate only under installation custody and the caller's SQLite transaction."""
    if custody.path != root / "execution.lock" or not db.in_transaction:
        raise StateError("schema migration requires installation custody and a transaction")
    custody.assert_owned()
    _validate_db(db)
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version in (SCHEMA, authority.LEGACY_SCHEMA_VERSION, authority.SCHEMA_VERSION):
        return
    for row in db.execute("SELECT * FROM requests"):
        _request(row, root)
    if version == 2:
        db.execute("ALTER TABLE requests ADD COLUMN settlement_kind TEXT")
        db.execute(
            "UPDATE requests SET settlement_kind='kernel_restart' WHERE settled_at IS NOT NULL",
        )
    db.execute("ALTER TABLE requests ADD COLUMN recovery_authority TEXT")
    db.execute("ALTER TABLE requests ADD COLUMN released_at REAL")
    db.execute(f"PRAGMA user_version={SCHEMA}")
    _validate_db(db)


def _assert_database_identity(path: Path, expected: os.stat_result) -> None:
    try:
        current = path.lstat()
    except FileNotFoundError as error:
        raise StateError("update-driver database disappeared") from error
    if not os.path.samestat(current, expected):
        raise StateError("update-driver database was replaced")


@contextmanager
def _database(
    root: Path, *, create: bool = False, writable: bool = False,
    expected_identity: os.stat_result | None = None, allow_pristine: bool = False,
    require_authority_guard: bool = False,
) -> Iterator[sqlite3.Connection]:
    db = None
    try:
        if create:
            create_queue_directory(root)
        path = root / "queue.sqlite3"
        if path.is_symlink() or (path.exists() and path.resolve() != path):
            raise StateError("queue must be a plain local database")
        if expected_identity is not None:
            _assert_database_identity(path, expected_identity)
        mode = "rwc" if create else ("rw" if writable else "ro")
        db = sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=30000")
        if writable:
            db.execute("PRAGMA synchronous=FULL")
        if create:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if not version and not tables:
                db.execute(
                    """CREATE TABLE requests (
                    id TEXT PRIMARY KEY, identity TEXT NOT NULL, spec TEXT NOT NULL,
                    runner TEXT NOT NULL, state TEXT NOT NULL
                      CHECK(state IN ('pending','running','completed','interrupted','blocked')),
                    exit_code INTEGER, error TEXT, created_at REAL NOT NULL,
                    started_at REAL, finished_at REAL, boot_id TEXT,
                    settled_boot_id TEXT, settled_at REAL, settlement_kind TEXT,
                    recovery_authority TEXT, released_at REAL)"""
                )
                db.execute(
                    "CREATE UNIQUE INDEX pending_identity ON requests(identity) WHERE state='pending'"
                )
                db.execute(f"PRAGMA user_version={SCHEMA}")
            _validate_db(db)
            db.commit()
        else:
            if allow_pristine and not writable:
                # Observe first-writer initialization in one read-only snapshot.
                db.execute("BEGIN")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            auth_schema = version in (authority.LEGACY_SCHEMA_VERSION, authority.SCHEMA_VERSION)
            if require_authority_guard and auth_schema != authority.guarded(root):
                raise StateError("update authority guard is missing" if auth_schema else "update authority transition is incomplete")
            if not (allow_pristine and version == 0 and not db.execute("SELECT name FROM sqlite_master").fetchall()):
                _validate_db(db)
        if expected_identity is not None:
            _assert_database_identity(path, expected_identity)
        yield db
    except StateError:
        raise
    except sqlite3.DatabaseError as error:
        error_code = getattr(error, "sqlite_errorcode", None)
        message = str(error).lower()
        if not create and not writable and (
            error_code in {
                getattr(sqlite3, "SQLITE_READONLY_ROLLBACK", 776),
                getattr(sqlite3, "SQLITE_READONLY_RECOVERY", 264),
            }
            or (
                "attempt to write a readonly database" in message
                and os.path.lexists(root / "queue.sqlite3-journal")
            )
        ):
            raise HotJournalRecoveryError(
                f"update-driver hot rollback journal requires writable recovery: {type(error).__name__}",
            ) from error
        if (
            (isinstance(error, sqlite3.OperationalError)
             and "not a database" not in message and "malformed" not in message)
            or "locked" in message or "busy" in message
        ):
            raise StateError(f"update-driver state failure: {type(error).__name__}") from error
        raise UnrecoverableQueueError(f"update-driver unrecoverable queue: {type(error).__name__}") from error
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise StateError(f"update-driver state failure: {type(error).__name__}") from error
    finally:
        if db is not None:
            db.close()


def _request(row: sqlite3.Row, root: Path) -> Request:
    try:
        identifier = row["id"]
        if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{32}", identifier):
            raise UnrecoverableQueueError("malformed request identifier")
        spec = _spec(RequestSpec(**json.loads(row["spec"])))
        runner = _runner(TrustedRunner(**json.loads(row["runner"])))
        if row["state"] not in STATES:
            raise UnrecoverableQueueError("malformed request state")
        code = row["exit_code"]
        if code is not None and type(code) is not int:
            raise UnrecoverableQueueError("malformed request exit status")
        if (row["state"] == "completed") != (code is not None):
            raise UnrecoverableQueueError("inconsistent request outcome")
        for field in ("created_at", "started_at", "finished_at", "settled_at"):
            value = row[field]
            if value is None and field != "created_at":
                continue
            if not isinstance(value, (float, int)) or not math.isfinite(value) or value < 0:
                raise UnrecoverableQueueError("malformed request timestamp")
        if row["error"] is not None and not isinstance(row["error"], str):
            raise UnrecoverableQueueError("malformed request error")
        kind = (
            row["settlement_kind"] if "settlement_kind" in row.keys()
            else ("kernel_restart" if row["settled_at"] is not None else None)
        )
        settled = row["settled_at"] is not None
        if (
            settled != (row["settled_boot_id"] is not None)
            or settled != (kind is not None)
            or (settled and (
                row["state"] not in {"interrupted", "blocked"}
                or not boot.valid_boot_identity(row["boot_id"])
                or not boot.valid_boot_identity(row["settled_boot_id"])
                or row["boot_id"].split(":", 1)[0] != row["settled_boot_id"].split(":", 1)[0]
                or kind not in {"kernel_restart", "native_scope"}
                or (kind == "kernel_restart" and row["boot_id"] == row["settled_boot_id"])
                or (kind == "native_scope" and (
                    row["boot_id"] != row["settled_boot_id"] or row["state"] != "interrupted"
                    or row["finished_at"] is None or not row["error"]
                ))
            ))
        ):
            raise UnrecoverableQueueError("malformed positive-settlement evidence")
        authority = row["recovery_authority"] if "recovery_authority" in row.keys() else None
        released: Any = row["released_at"] if "released_at" in row.keys() else None
        if (
            (authority is None) != (released is None)
            or (authority is not None and (
                authority != "operator_repair" or settled
                or row["state"] not in {"interrupted", "blocked"}
                or row["finished_at"] is None or not row["error"]
                or type(released) not in (int, float)
                or not math.isfinite(cast(float, released)) or cast(float, released) < 0
            ))
        ):
            raise UnrecoverableQueueError("malformed recovery-authorization evidence")
        expected = hashlib.sha256(
            (_json(_spec_document(spec)) + "\n" + _json(asdict(runner))).encode(),
        ).hexdigest()
        if row["identity"] != expected:
            raise UnrecoverableQueueError("request identity does not match safe invocation")
        return Request(
            identifier, spec, runner, row["state"], code, row["error"], row["created_at"],
            row["started_at"], row["finished_at"], root / f"{identifier}.log",
            row["boot_id"], row["settled_boot_id"], row["settled_at"], kind, authority, released,
        )
    except (ValueError, TypeError, OverflowError, RecursionError, InvalidRequestError) as error:
        raise UnrecoverableQueueError("malformed durable request") from error


UPDATE_AUTHORITY_CAPABILITY = authority.CAPABILITY
QUEUED_NATIVE_WRITER_CAPABILITY = authority.QUEUED_NATIVE_WRITER_CAPABILITY
MANUAL_CONTINUATION_CAPABILITY = "update-driver.manual-continuation/v1"
current_authority = authority.current
change_authority = authority.change


def enqueue(
    spec: RequestSpec, *, runner: TrustedRunner, root: Path | None = None,
    coalesce_running: bool = False,
    _exclusive_custody: OperationLock | None = None,
) -> Request:
    """Commit acceptance; only trusted adapters with pinned targets may share active work."""
    root = _root(root)
    spec, runner = _spec(spec), _runner(runner)
    spec = _spec(_capture_home(spec, runner))
    override = os.environ.get("BOOTSTRAP_KILLSWITCH_STATE_FILE")
    if override and not spec.killswitch_path:
        path = Path(override).expanduser()
        if not path.is_absolute():
            path = Path(spec.cwd or Path.cwd()) / path
        spec = _spec(replace(spec, killswitch_path=os.path.abspath(path)))
    if type(coalesce_running) is not bool:
        raise InvalidRequestError("active coalescing must be an explicit boolean")
    from . import _continuation

    manual = _continuation.is_manual_request(spec)
    if manual and _exclusive_custody is None:
        if _continuation.needs_pre_authority_retention(root):
            _continuation.continue_manual_state(
                root, allow_foundation=False, release_fences=False,
            )
    with authority.submission(root, spec) as spec:
        spec_json, runner_json = _json(_spec_document(spec)), _json(asdict(runner))
        identity = hashlib.sha256((spec_json + "\n" + runner_json).encode()).hexdigest()
        if _exclusive_custody is None:
            if manual:
                _continuation.prepare_manual_enqueue(root)
            else:
                _reconcile_lost_owner(root)
        else:
            _exclusive_custody.assert_owned()
        _assert_foundation_clear(root, include_running=_exclusive_custody is not None)
        for attempt in (0, 1):
            try:
                scope_cache = _prepare_scope_cache(spec, runner, db_root=root)
                with _database(root, create=True) as db:
                    db.execute("BEGIN IMMEDIATE")
                    if _exclusive_custody is not None and db.execute(
                        "SELECT 1 FROM requests WHERE state IN ('pending','running') LIMIT 1",
                    ).fetchone() is not None:
                        raise StateError("request-local execution requires an idle queue; nothing replayed")
                    if _has_fence(db, root):
                        raise InterruptedError(f"installation queue fenced; explicit positive settlement required; {_QUEUE_FENCE_GUIDANCE}")
                    row = None
                    if coalesce_running:
                        row = db.execute(
                            "SELECT * FROM requests WHERE identity=? AND state='running' LIMIT 1", (identity,),
                        ).fetchone()
                    if row is None:
                        row = db.execute(
                            "SELECT * FROM requests WHERE identity=? AND state='pending'", (identity,),
                        ).fetchone()
                    if row is None:
                        identifier = uuid.uuid4().hex
                        _supersede_waiting(db, root, spec, runner, identifier, scope_cache)
                        created = time.time()
                        admitted_boot = None
                        started = None
                        if _exclusive_custody is not None:
                            admitted_boot = boot.kernel_boot_identity()
                            if not boot.valid_boot_identity(admitted_boot):
                                raise StateError("native boot identity malformed")
                            started = created
                            _exclusive_custody.assert_owned()
                        db.execute(
                            """INSERT INTO requests(id,identity,spec,runner,state,created_at,started_at,boot_id)
                            VALUES(?,?,?,?,?,?,?,?)""",
                            (
                                identifier, identity, spec_json, runner_json,
                                "running" if _exclusive_custody is not None else "pending",
                                created, started, admitted_boot,
                            ),
                        )
                        row = db.execute("SELECT * FROM requests WHERE id=?", (identifier,)).fetchone()
                    elif row["state"] == "pending":
                        # Coalescing an existing selection also collapses legacy backlog.
                        _supersede_waiting(db, root, spec, runner, row["id"], scope_cache)
                    request = _request(row, root)
                    db.commit()
                    return request
            except UnrecoverableQueueError:
                if not manual or _exclusive_custody is not None or attempt == 1:
                    raise
                _continuation.continue_manual_state(root, authority_held=True)
        raise AssertionError("unreachable")


@overload
def status(request_id: str, *, root: Path | None = None) -> Request: ...


@overload
def status(request_id: None = None, *, root: Path | None = None) -> tuple[Request, ...]: ...


def status(
    request_id: str | None = None, *, root: Path | None = None,
) -> Request | tuple[Request, ...]:
    """Read only: an absent execution space is an empty queue, never created."""
    root = _root(root)
    if not (root / "queue.sqlite3").exists():
        if request_id is not None:
            raise RequestNotFoundError(request_id)
        return ()
    with _database(root) as db:
        if request_id is not None:
            row = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if row is None:
                raise RequestNotFoundError(request_id)
            return _request(row, root)
        return tuple(_request(row, root) for row in db.execute("SELECT * FROM requests ORDER BY rowid"))


def _outcome(
    root: Path, request_id: str, state: str, code: int | None = None, error: str | None = None, *,
    settled_boot_id: str | None = None,
) -> None:
    with _database(root, create=True) as db:
        with db:
            db.execute(
                """UPDATE requests SET state=?,exit_code=?,error=?,finished_at=?,
                settled_boot_id=?,settled_at=?,settlement_kind=? WHERE id=?""",
                (state, code, error, time.time(), settled_boot_id,
                 time.time() if settled_boot_id is not None else None,
                 "native_scope" if settled_boot_id is not None else None, request_id),
            )


def _request_fenced(request: Request) -> bool:
    return request.state in {"pending", "interrupted", "blocked"} and request.unresolved


def _has_fence(db: sqlite3.Connection, root: Path) -> bool:
    requests = tuple(_request(row, root) for row in db.execute(
        """SELECT * FROM requests WHERE state IN ('running','interrupted','blocked')
        OR (state='pending' AND
            (started_at IS NOT NULL OR finished_at IS NOT NULL OR boot_id IS NOT NULL))""",
    ))
    return any(_request_fenced(request) for request in requests)


def foundation_status(*, root: Path | None = None) -> foundation_state.FoundationOperation | None:
    """Read native foundation progress independently of the plugin request queue."""
    return _foundation_operation(_root(root))


def _foundation_operation(root: Path) -> foundation_state.FoundationOperation | None:
    try:
        return foundation_state.read(root)
    except foundation_state.FoundationStateError as error:
        raise StateError(str(error)) from error


def _assert_foundation_clear(root: Path, *, include_running: bool = False) -> None:
    operation = _foundation_operation(root)
    if operation is not None and operation.fenced and (
        include_running or operation.state == "interrupted"
    ):
        raise InterruptedError("installation queue fenced by unsettled foundation construction")


def _reconcile_foundation(root: Path, custody: OperationLock) -> None:
    try:
        foundation_state.reconcile_lost(root, custody)
    except foundation_state.FoundationStateError as error:
        raise StateError(str(error)) from error
    _assert_foundation_clear(root)


def _reconcile_lost_owner(root: Path) -> None:
    """Observation only: free kernel custody proves no transaction owner remains."""
    queue_exists = (root / "queue.sqlite3").exists()
    if not queue_exists and _foundation_operation(root) is None:
        return
    lock = OperationLock(root / "execution.lock")
    try:
        lock.acquire()
    except OperationLockedError:
        return
    try:
        _reconcile_foundation(root, lock)
        if not queue_exists:
            return
        with _database(root, create=True) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                _has_fence(db, root)
                db.execute(
                    """UPDATE requests SET state='interrupted',
                    error=COALESCE(NULLIF(error,''), ?),
                    finished_at=COALESCE(finished_at, ?)
                    WHERE state='running'""",
                    ("previous owner lost custody; descendant settlement unconfirmed", time.time()),
                )
    finally:
        lock.release()


def ensure_worker(
    worker_argv: tuple[str, ...] | list[str], *, root: Path | None = None,
    cwd: Path | None = None, env: Mapping[str, str] | None = None,
    startup_timeout: float = 15,
    python_bootstrap_root: Path | None = None,
) -> _invocation.WorkerProcess:
    """Launch a trusted pinned product worker; its entry point must call drain."""
    from agent_procutil import spawn_daemon

    root = _root(root)
    argv = _vector(worker_argv)
    if not argv or not Path(argv[0]).is_absolute():
        raise InvalidRequestError("worker requires an absolute trusted executable")
    if not math.isfinite(startup_timeout) or startup_timeout <= 0:
        raise InvalidRequestError("startup timeout must be finite and positive")
    create_queue_directory(root)
    _reconcile_lost_owner(root)
    _assert_foundation_clear(root)
    if any(_request_fenced(row) for row in status(root=root)):
        raise InterruptedError(f"installation queue fenced; explicit positive settlement required; {_QUEUE_FENCE_GUIDANCE}")
    token = uuid.uuid4().hex
    receipt = root / f".worker-started-{token}"
    log_offset = _invocation.log_size(log_path := root / "worker.log")
    try:
        process = spawn_daemon(
            argv, cwd=cwd or root, log_path=log_path,
            env_overrides={**(env or {}), "UPDATE_DRIVER_STARTUP": token},
            console_children=True, breakaway=True, contained_fallback=False,
            **cast("dict[str, Any]", {} if python_bootstrap_root is None else {"python_bootstrap_root": python_bootstrap_root}),
        )
        deadline = time.monotonic() + startup_timeout
        while not receipt.is_file():
            code = process.poll()
            if code is not None:
                admission_errors = [
                    row.error for row in status(root=root)
                    if row.state == "pending" and row.error
                    and row.error.startswith("worker admission failed:")
                ]
                if admission_errors:
                    raise SpawnError(admission_errors[0])
                raise SpawnError(f"worker exited before queue startup: exit {code}" + _invocation.worker_exit_diagnosis(log_path, log_offset))
            if time.monotonic() >= deadline:
                raise SpawnError("worker did not acknowledge queue startup before deadline")
            time.sleep(.02)
        with _database(root, create=True) as db:
            with db:
                db.execute(
                    """UPDATE requests SET error=NULL WHERE state='pending'
                    AND (error LIKE ? OR error LIKE ? OR error LIKE ?)""",
                    ("worker launch failed:%", "worker admission failed:%",
                     "worker exited before claiming request:%"),
                )
        return process
    except Exception as error:
        # Do not expose argv/environment or allow a foreground fallback.
        detail = str(error) if isinstance(error, SpawnError) else type(error).__name__
        with _database(root, create=True) as db:
            with db:
                db.execute(
                    "UPDATE requests SET error=COALESCE(error,?) WHERE state='pending'",
                    (f"worker launch failed: {detail}",),
                )
        raise SpawnError(f"worker launch failed: {detail}") from error
    finally:
        receipt.unlink(missing_ok=True)


class Transaction:
    """Authority and logging for exactly one complete executor transaction."""

    def __init__(self, request: Request, root: Path, lock: OperationLock):
        self.request, self.root, self.log_path = request, root, request.log_path
        self._lock = lock
        self._witness: _invocation.Witness | None = None
        self._native_settled = False

    def _confirm_native_settlement(self) -> None:
        self.assert_owned()
        self._native_settled = True

    def assert_owned(self) -> None:
        self._lock.assert_owned()

    def participant_env(self) -> dict[str, str]:
        """Ephemeral authenticated IPC witness; never persist these values."""
        self.assert_owned()
        if self._witness is None:
            from .participant import Witness
            self._witness = Witness(self.root, self.request.id)
        return self._witness.environment()

    def _close(self) -> None:
        if self._witness is not None:
            self._witness.close()


def _execute(transaction: Transaction) -> int:
    import agent_procutil
    from agent_procutil.owned_process import run_installation_owned

    request = transaction.request
    witness = transaction.participant_env()
    # The shim changes cwd/env and directs output before exec. The product
    # invocation itself remains exactly the pinned argv supplied by its adapter.
    command = [
        sys.executable, "-I", "-S", "-B",
        str(Path(__file__).with_name("_runner.py")),
        str(transaction.root), request.id, witness["UPDATE_DRIVER_WITNESS"],
        str(Path(agent_procutil.__file__).resolve()),
    ]
    result = run_installation_owned(
        command, timeout=request.runner.timeout,
        max_stdout_bytes=65536, max_stderr_bytes=65536,
        on_settled=transaction._confirm_native_settlement,
    )
    if result.stdout or result.stderr:
        with transaction.log_path.open("ab", buffering=0) as logfile:
            logfile.write(((result.stdout or "") + (result.stderr or "")).encode("utf-8"))
    return result.returncode


def drain(
    *, root: Path | None = None, executor: Callable[[Transaction], int] | None = None,
    _request_id: str | None = None, _custody: OperationLock | None = None,
) -> int:
    """Finite worker or supervised debug; always the same kernel/journal authority.

    A busy worker waits for custody instead of dropping its wakeup: this closes
    the enqueue/last-owner-exit race without a resident scheduler.
    """
    root = _root(root)
    with _database(root, create=True):
        pass
    admission_failure = "executor_unavailable"
    try:
        if executor is None:
            from agent_procutil.owned_process import require_caller_owned_support

            require_caller_owned_support()
        admission_failure = "boot_identity_unavailable"
        admission_boot = boot.kernel_boot_identity()
        if not boot.valid_boot_identity(admission_boot):
            raise StateError("native boot identity malformed")
    except Exception as error:
        reason = "boot_identity_malformed" if isinstance(error, StateError) else admission_failure
        detail = f"worker admission failed: {reason}:{type(error).__name__}"
        with _database(root, writable=True) as db, db:
            db.execute(
                "UPDATE requests SET error=? WHERE state='pending'"
                + (" AND id=?" if _request_id is not None else ""),
                (detail, _request_id) if _request_id is not None else (detail,),
            )
        raise StateError(detail) from error
    startup = os.environ.pop("UPDATE_DRIVER_STARTUP", "")
    if re.fullmatch(r"[0-9a-f]{32}", startup):
        # Observation only, never custody: a caller can distinguish import/
        # entrypoint failure from a real worker waiting on OperationLock.
        pending = root / f".worker-starting-{startup}"
        try:
            with pending.open("xb") as receipt:
                receipt.write(b"queue-ready\n")
                receipt.flush()
                os.fsync(receipt.fileno())
            pending.rename(root / f".worker-started-{startup}")
        finally:
            pending.unlink(missing_ok=True)
    lock = _custody or OperationLock(root / "execution.lock")
    if _custody is None:
        while True:
            try:
                lock.acquire()
                break
            except OperationLockedError:
                time.sleep(.05)
    reconcile = _reconcile_foundation if _request_id is None else (
        lambda root, custody: _assert_foundation_clear(root, include_running=True)
    )
    try:
        if _request_id is None:
            with _database(root, writable=True) as db:
                db.execute("BEGIN IMMEDIATE")
                _upgrade_schema(db, root, lock)
                db.commit()
        reconcile(root, lock)
        with _database(root, create=True) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                _has_fence(db, root)
                if _request_id is None:
                    db.execute(
                        """UPDATE requests SET state='interrupted',error=?,finished_at=?
                        WHERE state='running'""",
                        ("previous owner lost custody; descendant settlement unconfirmed", time.time()),
                    )
            if _has_fence(db, root):
                raise InterruptedError(f"installation queue fenced by unsettled prior transaction; {_QUEUE_FENCE_GUIDANCE}")
        while True:
            lock.assert_owned()
            reconcile(root, lock)
            peek_request = _peek_next_request(root, _request_id)
            if peek_request is None:
                if _request_id is not None:
                    raise RequestNotFoundError(_request_id)
                return 0
            if _request_id is not None and (
                peek_request.state != "running" or peek_request.boot_id != admission_boot or _custody is None
            ):
                raise StateError("request-local execution requires its original admitted custody")
            auto_refusal = automatic_update_refusal(peek_request.spec)
            with _database(root, create=True) as db:
                db.execute("BEGIN IMMEDIATE")
                if _has_fence(db, root):
                    raise InterruptedError(f"installation queue fenced by unsettled prior transaction; {_QUEUE_FENCE_GUIDANCE}")
                row = db.execute("SELECT * FROM requests WHERE id=?", (peek_request.id,)).fetchone()
                if row is None:
                    if _request_id is not None:
                        raise RequestNotFoundError(_request_id)
                    db.commit()
                    continue
                request = _request(row, root)
                if _request_id is not None and (
                    request.state != "running" or request.boot_id != admission_boot or _custody is None
                ):
                    raise StateError("request-local execution requires its original admitted custody")
                if _request_id is None and request.state != "pending":
                    db.commit()
                    continue
                refusal = authority.refusal(root, request.spec, db=db) or auto_refusal
                if refusal is not None:
                    db.execute(
                        """UPDATE requests SET state='completed',exit_code=3,error=?,
                        finished_at=? WHERE id=?""",
                        (refusal, time.time(), request.id),
                    )
                    db.commit()
                    print(f"Update request {request.id}: {refusal}", file=sys.stderr)
                    if _request_id is not None:
                        return 0
                    continue
                if _request_id is None:
                    db.execute(
                        "UPDATE requests SET state='running',started_at=?,boot_id=?,error=NULL WHERE id=?",
                        (time.time(), admission_boot, request.id),
                    )
                request = _request(
                    db.execute("SELECT * FROM requests WHERE id=?", (request.id,)).fetchone(), root,
                )
                db.commit()
            transaction = Transaction(request, root, lock)
            scope = _active_transaction.set(transaction)
            settled_failure = False
            try:
                try:
                    code = (executor or _execute)(transaction)
                except BaseException:
                    settled_failure = executor is None and transaction._native_settled
                    raise
                transaction._close()
                transaction.assert_owned()
                reconcile(root, lock)
                if type(code) is not int:
                    raise StateError("executor did not return an integer exit status")
                if request.log_path.exists():
                    with request.log_path.open("ab") as logfile:
                        logfile.flush()
                        os.fsync(logfile.fileno())
                _outcome(
                    root, request.id, "completed", code,
                    None if code == 0 else f"canonical executor exited with status {code}",
                )
            except BaseException as error:
                try:
                    transaction._close()
                    transaction.assert_owned()
                except BaseException:
                    settled_failure = False
                    raise
                finally:
                    _outcome(
                        root, request.id, "interrupted",
                        error=(
                            f"executor interrupted: {type(error).__name__}; "
                            + ("native scope settled" if settled_failure else "settlement required")
                        ),
                        settled_boot_id=request.boot_id if settled_failure else None,
                    )
                raise
            finally:
                _active_transaction.reset(scope)
            if _request_id is not None:
                return 0
    finally:
        if _custody is None:
            lock.release()


def wait(
    request_id: str, *, root: Path | None = None, timeout: float | None = None,
    output: TextIO | None = None, poll_interval: float = .05, worker: _invocation.Pollable | None = None,
) -> Request:
    """Follow durable output and return the canonical recorded outcome."""
    if timeout is not None and (not math.isfinite(timeout) or timeout < 0):
        raise InvalidRequestError("wait timeout must be finite and nonnegative")
    if not math.isfinite(poll_interval) or poll_interval <= 0:
        raise InvalidRequestError("poll interval must be finite and positive")
    deadline, offset = None if timeout is None else time.monotonic() + timeout, 0
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    while True:
        request = status(request_id, root=root)
        _refuse_self_wait(_root(root), request_id, request.state)
        if output is not None and request.log_path.exists():
            with request.log_path.open("rb") as logfile:
                logfile.seek(offset)
                data = logfile.read(65536)
                offset = logfile.tell()
            if data:
                output.write(decoder.decode(data))
                output.flush()
        if request.state in {"completed", "interrupted", "blocked"}:
            if output is not None and request.log_path.exists() and offset < request.log_path.stat().st_size:
                continue
            if output is not None:
                output.write(decoder.decode(b"", final=True))
                if request.started_at is None and request.error:
                    output.write(request.error + "\n")
                output.flush()
            return request
        _reconcile_lost_owner(_root(root))
        _assert_foundation_clear(_root(root))
        if status(request_id, root=root).state != request.state:
            continue
        if request.state == "pending" and any(_request_fenced(item) for item in status(root=root)):
            raise InterruptedError(f"installation queue fenced by unsettled prior transaction; {_QUEUE_FENCE_GUIDANCE}")
        if request.state == "pending" and request.error:
            raise SpawnError(request.error)
        if request.state == "pending" and worker is not None:
            code = worker.poll()
            if code is not None:
                _observe_pending_worker_exit(_root(root), request_id, code)
                if status(request_id, root=root).state != "pending":
                    continue
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("installation request is not yet terminal")
        time.sleep(poll_interval)


def _observe_pending_worker_exit(root: Path, request_id: str, code: int) -> None:
    """A pinned caller-supplied handle plus free custody, never a PID/age probe."""
    lock = OperationLock(root / "execution.lock")
    try:
        lock.acquire()
    except OperationLockedError:
        return
    try:
        _reconcile_foundation(root, lock)
        with _database(root, writable=True) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if row is None:
                raise RequestNotFoundError(request_id)
            request = _request(row, root)
            if request.state != "pending":
                return
            if _has_fence(db, root):
                raise InterruptedError(f"installation queue fenced by unsettled prior transaction; {_QUEUE_FENCE_GUIDANCE}")
            error = f"worker exited before claiming request: exit {code}"
            db.execute("UPDATE requests SET error=? WHERE id=?", (error, request_id))
            db.commit()
        raise SpawnError(error)
    finally:
        lock.release()
