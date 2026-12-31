"""One writer thread for the Session Host index and the hosted cleanup ledger.

Both stores are JSON files behind a cross-process lock whose wait polls with
``time.sleep``. An async caller must never take that lock on the event loop,
so every transaction it awaits runs here: on a single dedicated thread per
event loop (one per bridge process in production), in submission order.

Serialization. Every transaction on a store -- from any writer thread, any
synchronous caller's thread and any bridge process -- runs its
read-modify-write under two locks, taken in this order: a process-wide
:class:`threading.Lock` per store path (:func:`process_lock`), which queues
the threads of one process (two event loops' writers included) without
polling, then the store's file lease, which excludes the other bridge
processes and generations. Both waits share one bound; past it the
transaction fails as busy, as before. The writer only keeps those waits off
the loop.

Deadline. A writer job's bound starts when it is submitted, not when it
starts: its time queued behind earlier jobs counts against it
(:func:`lock_deadline`), so every lock wait it takes -- the process lock,
the store's lease -- gets only the remaining budget (:func:`acquire_by`), and
a job whose bound passed while it was queued is refused at its first lock
wait, before any side effect, with its store's own busy error. However many
jobs queue behind a contended lease, each fails about one bound after its
submission.

A job is data, not code: an :class:`IndexJob` names one of the index's own
compare-and-set methods with plain arguments, and a :class:`LedgerJob` one
ledger step. Nothing that could capture loop-owned state -- a closure, a bound
method, a partial -- may be passed, so the writer thread never touches a
session, a client or a manager map; the caller settles the outcome on the
loop. Local Host startup registration may write its one-byte acknowledgement
to the caller's retained private pipe under the index lock, between durable
index writes. A cancelled caller withdraws a job that has not started (a
``concurrent.futures`` cancellation succeeds only then, so the job never
runs) and returns at once with a cancelled future. A job that has started is
waited for (:func:`held_wait`), so a caller holding a session's launch lock
never releases it while its transaction may still commit.

Shutdown (:func:`shutdown_index_writer`) is a fence: once it returns, no job
submitted before it returned is still running. It cancels the jobs that have
not started and joins the running one; a job submitted while it joins is
refused the same way. Each refused caller sees a cancelled future. The join
waits for at most the one running job, whose lock waits the deadline
bounds. After the join the
loop has no writer, and a later job starts a fresh one, which cannot overlap
the joined writer. Jobs touch only the index and ledger files, never the
bridge database, and a late Host registration or retirement record is still
worth committing for the next generation.

Purity. A transaction's critical section (:func:`critical_section`) does only
its store's own read, compare-and-set and flush, plus bounded local
process-identity probes (``/proc``, native process queries, a signal-0
check). It never awaits -- an operation returning an awaitable is refused --
and never starts a subprocess or opens a network connection: with
``AGENT_BRIDGE_STRICT_INDEX_IO=1`` an audit hook refuses either inside a
critical section on any thread.

:func:`warn_if_on_loop` flags a remaining lock wait taken on an event loop
thread. It warns once per call site; with ``AGENT_BRIDGE_STRICT_INDEX_IO=1``
it raises for a bridge caller not in :data:`LEGACY_ON_LOOP`, the
synchronous call sites that predate the writer.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import logging
import os
import sys
import threading
import time
import weakref
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import Executor, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, TypeVar

__all__ = [
    "LEGACY_ON_LOOP", "IndexJob", "LedgerJob", "acquire_by", "critical_section", "held_wait",
    "index_job_outcome", "job_expired", "lock_deadline", "process_lock", "run_index_job",
    "shutdown_index_writer", "warn_if_on_loop",
]

log = logging.getLogger("agent-bridge")
_T = TypeVar("_T")


class IndexWriterStoppedError(RuntimeError):
    """A job was not run because its index writer shut down."""


_INDEX_OPS = frozenset({
    "admit", "advance_launch", "fenced_launch", "recover_dead_claim", "register", "register_hosted_startup",
    "reserve_launch", "set_resume_flag", "v2_launches",
})
_LEDGER_OPS = frozenset({"incomplete-index", "check-incomplete-index", "settle", "sweep"})
STRICT_ENV = "AGENT_BRIDGE_STRICT_INDEX_IO"


@dataclass
class _LoopWriter:
    """One loop's writer; ``closing`` from the start of its shutdown until the join returns."""

    executor: ThreadPoolExecutor
    closing: bool = False


# Guards ``_writers``: the loop thread submits under it while a shutdown on
# another thread marks the writer closing, so a submission either lands before
# the shutdown (and is cancelled or joined by it) or is refused.
_writers: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _LoopWriter] = (
    weakref.WeakKeyDictionary()
)
_writers_guard = threading.Lock()
_warned: set[str] = set()
_process_locks: dict[str, threading.Lock] = {}
_process_locks_guard = threading.Lock()
_section = threading.local()
# The running writer job's submission time (``time.monotonic()``).
_submitted: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "index_writer_submitted", default=None,
)
_guard_installed = False
# Audit events a critical section must never raise: a child process or a
# network connection.
_IMPURE_EVENTS = frozenset({
    "os.exec", "os.fork", "os.forkpty", "os.posix_spawn", "os.spawn", "os.startfile",
    "os.system", "socket.connect", "socket.getaddrinfo", "subprocess.Popen",
})


def process_lock(path: str | os.PathLike[str]) -> threading.Lock:
    """The process-wide lock that queues this process's transactions on the store at ``path``."""
    key = os.path.normcase(os.path.abspath(os.fspath(path)))
    with _process_locks_guard:
        return _process_locks.setdefault(key, threading.Lock())


def lock_deadline(timeout: float) -> float:
    """When a store's lock waits must give up: ``timeout`` after this transaction began.

    Inside a writer job that is its submission, so its time queued counts;
    anywhere else it is now.
    """
    submitted = _submitted.get()
    return (time.monotonic() if submitted is None else submitted) + timeout


def job_expired(timeout: float) -> bool:
    """Whether the running writer job's ``timeout`` passed before it took a lock."""
    return time.monotonic() >= lock_deadline(timeout)


def acquire_by(lock: threading.Lock, deadline: float) -> bool:
    """Acquire ``lock`` before ``deadline`` (``time.monotonic()``); never once it passed."""
    remaining = deadline - time.monotonic()
    return remaining > 0 and lock.acquire(timeout=remaining)


def _audit(event: str, _args: tuple[Any, ...]) -> None:
    if (
        event in _IMPURE_EVENTS and getattr(_section, "depth", 0) > 0
        and os.environ.get(STRICT_ENV) == "1"
    ):
        raise RuntimeError(f"{event} inside an index or ledger transaction")


@contextmanager
def critical_section() -> Iterator[None]:
    """Mark this thread as inside a store's read-modify-write.

    Under ``AGENT_BRIDGE_STRICT_INDEX_IO=1`` an audit hook (installed once,
    never removed) refuses a subprocess or a network connection here.
    """
    global _guard_installed
    if not _guard_installed and os.environ.get(STRICT_ENV) == "1":
        with _process_locks_guard:
            if not _guard_installed:
                sys.addaudithook(_audit)
                _guard_installed = True
    _section.depth = getattr(_section, "depth", 0) + 1
    try:
        yield
    finally:
        _section.depth -= 1


def _settled_result(value: Any) -> Any:
    if inspect.isawaitable(value):
        if inspect.iscoroutine(value):
            value.close()
        raise TypeError("an index writer job never awaits")
    return value


def _refuse_code(values: tuple[Any, ...]) -> None:
    for value in values:
        if inspect.isroutine(value) or isinstance(value, functools.partial):
            raise TypeError("an index writer job takes data, never code")


@dataclass(frozen=True)
class IndexJob:
    """One named Host index transaction (``op``) on ``index`` with plain arguments."""

    index: Any
    op: str
    args: tuple[Any, ...] = ()
    kwargs: Mapping[str, Any] = field(default_factory=lambda: {})

    def __post_init__(self) -> None:
        if self.op not in _INDEX_OPS:
            raise ValueError(f"unknown index writer operation {self.op!r}")
        if self.op == "fenced_launch" and self.kwargs.get("apply") is not None:
            raise TypeError("a fenced commit's apply runs on the loop, never in the writer")
        _refuse_code((*self.args, *self.kwargs.values()))

    def run(self) -> Any:
        return _settled_result(getattr(self.index, self.op)(*self.args, **self.kwargs))


@dataclass(frozen=True)
class LedgerJob:
    """One hosted cleanup ledger step: ``settle`` the session's entries once,
    or ``sweep`` every other session's settled entries."""

    op: str
    session_id: str
    args: tuple[Any, ...] = ()

    def __post_init__(self) -> None:
        if self.op not in _LEDGER_OPS:
            raise ValueError(f"unknown ledger writer operation {self.op!r}")
        _refuse_code(self.args)

    def run(self) -> Any:
        from .. import hosted_cleanup_pending

        if self.op == "sweep":
            hosted_cleanup_pending.sweep_step(self.session_id)
            return None
        if self.op == "incomplete-index":
            return hosted_cleanup_pending.record_incomplete_index(self.session_id, *self.args)
        if self.op == "check-incomplete-index":
            return hosted_cleanup_pending.incomplete_index_settled(self.session_id)
        return hosted_cleanup_pending.settle_step(self.session_id)


def _submit(
    loop: asyncio.AbstractEventLoop, executor: Executor | None, fn: Callable[[], _T],
) -> asyncio.Future[_T]:
    try:
        return loop.run_in_executor(
            executor, functools.partial(contextvars.copy_context().run, fn),
        )
    except RuntimeError as refused:
        work: asyncio.Future[_T] = loop.create_future()
        work.set_exception(refused)
        return work


async def _held(
    work: asyncio.Future[_T], withdraw: Callable[[], object] | None = None,
) -> tuple[asyncio.Future[_T], bool]:
    """Wait for ``work`` through cancellations; whether one arrived.

    On each cancellation ``withdraw`` (when given) cancels the underlying
    job, which succeeds only before it starts; ``work`` then settles as
    cancelled. A job that started is always waited for. ``work`` itself is
    never cancelled: its wrapper would read as done while its thread runs.
    """
    interrupted = False
    while not work.done():
        try:
            await asyncio.wait({work})
        except asyncio.CancelledError:
            interrupted = True
            if withdraw is not None:
                withdraw()
    return work, interrupted


async def held_wait(
    fn: Callable[[], _T], executor: Executor | None = None,
) -> tuple[asyncio.Future[_T], bool]:
    """Run blocking ``fn`` on ``executor`` and wait for it even when cancelled.

    Returns the finished future and whether a cancellation arrived meanwhile;
    the caller settles the outcome, then re-raises it. A bare executor future,
    never a Task: shutdown cancels every Task, and a cancelled wrapper reads
    as done while its thread can still signal and commit. Only an executor
    shutdown cancels it, and only before it starts; an executor already shut
    down yields a future holding that refusal, so the caller settles it like
    any other failure.
    """
    return await _held(_submit(asyncio.get_running_loop(), executor, fn))


def _run_job(job: IndexJob | LedgerJob, submitted: float) -> Any:
    token = _submitted.set(submitted)
    try:
        return job.run()
    finally:
        _submitted.reset(token)


def _submit_job(
    loop: asyncio.AbstractEventLoop, job: IndexJob | LedgerJob,
) -> tuple[asyncio.Future[Any], Callable[[], object] | None]:
    """``job`` on ``loop``'s writer and how to withdraw it before it starts.

    A cancelled future, with nothing to withdraw, while that writer shuts down.
    """
    submitted = time.monotonic()
    with _writers_guard:
        writer = _writers.get(loop)
        if writer is None:
            writer = _LoopWriter(ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="agent-bridge-index-writer",
            ))
            _writers[loop] = writer
        if writer.closing:
            refused: asyncio.Future[Any] = loop.create_future()
            refused.cancel()
            return refused, None
        try:
            started = writer.executor.submit(
                contextvars.copy_context().run, _run_job, job, submitted,
            )
        except RuntimeError as exc:
            failed: asyncio.Future[Any] = loop.create_future()
            failed.set_exception(exc)
            return failed, None
        return asyncio.wrap_future(started, loop=loop), started.cancel


async def index_job_outcome(job: IndexJob | LedgerJob) -> tuple[asyncio.Future[Any], bool]:
    """``job`` on this loop's writer: its finished future and whether a cancellation was held.

    The future is cancelled when the writer's shutdown refused the job, or
    when a cancellation withdrew it before it started (the flag is then set).
    """
    work, withdraw = _submit_job(asyncio.get_running_loop(), job)
    return await _held(work, withdraw)


async def run_index_job(job: IndexJob | LedgerJob, what: str) -> Any:
    """``job`` on this loop's writer; its result, or its failure re-raised.

    A cancellation withdraws a job that has not started and is re-raised at
    once; one arriving after the job started is held until it finishes and
    re-raised then (a failure meanwhile is logged as ``what``). A job the
    writer's shutdown refused (:func:`shutdown_index_writer`) raises
    :class:`RuntimeError`.
    """
    work, interrupted = await index_job_outcome(job)
    if interrupted:
        if not work.cancelled() and work.exception() is not None:
            log.warning("%s failed after cancellation: %s", what, work.exception())
        raise asyncio.CancelledError
    if work.cancelled():
        raise IndexWriterStoppedError(f"{what} was not run: the index writer shut down")
    return work.result()


def shutdown_index_writer(loop: asyncio.AbstractEventLoop) -> None:
    """Stop ``loop``'s writer: refuse new jobs, cancel unstarted ones, join its thread.

    Blocking (the running job finishes first, within its deadline); call it
    off the loop. The writer stays registered as closing until the join
    returns, so a job submitted meanwhile is refused rather than starting a
    second writer. A job submitted after it returns starts a fresh writer;
    if the join fails, the writer stays closing and every later job is
    refused.
    """
    with _writers_guard:
        writer = _writers.get(loop)
        if writer is None:
            return
        writer.closing = True
    writer.executor.shutdown(wait=True, cancel_futures=True)
    with _writers_guard:
        if _writers.get(loop) is writer:
            del _writers[loop]


_SKIP = ("host_index", "host_index_cache", "hosted_cleanup_pending", "index_writer", "contextlib")
_PACKAGE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Every bridge function (``module:qualname``) that took a store lock
# synchronously before the writer existed, whether or not it runs on a loop.
# Strict mode warns for these instead of raising; a new on-loop caller awaits
# its transaction through the writer. Later slices convert and remove them.
LEGACY_ON_LOOP: frozenset[str] = frozenset({
    "app:_lifespan",
    "app_supersession:release_own_host_claims",
    "cold_outages:claim",
    "hosted_transport_launch:mark_index_retiring",
    "hosted_transport_launch:retire_index_record",
    "hosted_transport_launch:retire_launch",
    "local_launch_owner:LocalLaunchOwner.require_no_host",
    "passive_maintenance:may_refresh_inherited",
    "retained_metadata_recovery:_unheld",
    "retained_postload_completion:complete.<locals>.inventory",
    "retained_postload_completion:complete.<locals>.require_claim",
    "retained_recovery_settlement:inspect",
    "retained_session_recovery:resume",
    "routes.admin:shutdown",
    "session_core:_SessionCoreMixin.__init__",
    "session_core:_SessionCoreMixin.graceful_cancel_for_redeploy",
    "session_host.remote_reap:reap_far_side_host",
    "session_host_connection:_SessionHostConnectionMixin._ensure_forward",
    "session_host_connection:_SessionHostConnectionMixin._remote_reap",
    "session_host_connection:_SessionHostConnectionMixin._stop_launch_handles.<locals>.stop",
    "session_host_launch_custody:_SessionHostLaunchCustodyMixin._register_host_launch",
    "session_host_launch_fence:_SessionHostLaunchFenceMixin._admitted_record",
    "session_host_launch_fence:_SessionHostLaunchFenceMixin._fence_launch",
    "session_host_liveness:_HostLivenessMixin._settle_exited_host_client",
    "session_host_reattach:_SessionHostReattachMixin._reattach_one",
    "session_host_recovery:_SessionHostRecoveryMixin._claim_host_record",
    (
        "session_host_recovery:_SessionHostRecoveryMixin."
        "_recover_remote_host_records.<locals>._inspect_group"
    ),
    "session_host_recovery:_SessionHostRecoveryMixin._try_reattach_live_host",
    "session_host_recovery:_SessionHostRecoveryMixin.reattach_session_hosts",
    "session_host_retirement:_RemoteRetirementMixin._remote_retirement",
    "session_lifecycle:_SessionLifecycleMixin._end_session_launch_locked",
    "session_lifecycle:_SessionLifecycleMixin.stop_session",
    "session_parity:_SessionParityMixin.recreate_container_for_parity",
    "session_resume:_SessionResumeMixin._resume_session_admitted",
    "session_start:_SessionStartMixin.start_session",
    "target_inventory:inventory",
    "venue_cli:_fault_frontend_restart_hostindex_loss",
    "worktree_metadata:_hydrate",
})


def _call_site() -> str:
    frame = inspect.currentframe()
    while frame is not None:
        name = os.path.splitext(os.path.basename(frame.f_code.co_filename))[0]
        if name not in _SKIP:
            return f"{frame.f_code.co_filename}:{frame.f_lineno}"
        frame = frame.f_back
    return "<unknown>"


def _bridge_caller() -> str | None:
    """The innermost bridge function (``module:qualname``) taking the lock, if any.

    ``None`` when no bridge code outside the stores is on the stack: a test
    or another library calling a store directly.
    """
    frame = inspect.currentframe()
    while frame is not None:
        path = os.path.abspath(frame.f_code.co_filename)
        name = os.path.splitext(os.path.basename(path))[0]
        if name not in _SKIP and path.startswith(_PACKAGE + os.sep):
            module = os.path.splitext(os.path.relpath(path, _PACKAGE))[0].replace(os.sep, ".")
            return f"{module}:{getattr(frame.f_code, 'co_qualname', frame.f_code.co_name)}"
        frame = frame.f_back
    return None


def warn_if_on_loop(site: str) -> None:
    """Flag a blocking index or ledger lock wait taken on an event loop thread.

    Warns once per calling location. With ``AGENT_BRIDGE_STRICT_INDEX_IO=1``
    it raises :class:`RuntimeError` instead when the caller is bridge code
    not listed in :data:`LEGACY_ON_LOOP`. Synchronous callers without a
    running loop (the CLI, worker threads) are unaffected.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    if os.environ.get(STRICT_ENV) == "1":
        bridge = _bridge_caller()
        if bridge is not None and bridge not in LEGACY_ON_LOOP:
            raise RuntimeError(
                f"{site} lock wait on the event loop from {bridge}; "
                "await it through the index writer",
            )
    caller = _call_site()
    key = f"{site}@{caller}"
    if key not in _warned:
        _warned.add(key)
        log.warning("%s lock wait on the event loop thread (from %s); "
                    "async callers should use the index writer", site, caller)
