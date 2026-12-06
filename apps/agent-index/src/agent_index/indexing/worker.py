"""Detached, versioned index worker (model A).

The retrieval service delegates each dequeued indexing task to a short-lived
worker subprocess launched from the ACTIVE versioned install folder
(``versions/<ver>/Scripts/python.exe -m agent_index index-worker --task <id>``).

Because the worker runs from its own immutable version folder, it keeps running
across a retrieval-service cutover (near-ZDD), and the durable task queue makes
an interrupted job resumable. The worker OWNS the task's progress + terminal
status in the ``TaskStore``; the service only spawns and monitors it.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, cast

from agent_procutil.owned_process import OwnedCleanupError

if TYPE_CHECKING:
    from agent_index.index_config import IndexConfig
    from agent_index.indexing.task_store import TaskRecord, TaskStore

log = logging.getLogger(__name__)

# Throttle interval for persisting progress to SQLite (seconds).
_PROGRESS_PERSIST_INTERVAL = 5.0


class WorkerProgress:
    """Progress sink for ``run_reindex`` that persists to the ``TaskStore``.

    Decoupled from the service's asyncio ``ProgressCallback``: it writes progress
    rows (throttled) and checks a cancel flag set by a signal handler. Implements
    exactly the surface ``run_reindex`` calls: ``check_cancelled``,
    ``source_started``, ``source_complete``, ``phase``, ``file_discovered``,
    ``batch_complete``.
    """

    def __init__(
        self, task_id: str, store: TaskStore, cancelled: threading.Event
    ) -> None:
        self._task_id = task_id
        self._store = store
        self._cancelled = cancelled
        self._last_persist = 0.0
        self._last_stage = ""
        self._pct = 0.0

    # ── cancellation ────────────────────────────────────────
    @property
    def is_cancelled(self) -> bool:
        return self._cancelled.is_set()

    def check_cancelled(self) -> None:
        if self._cancelled.is_set():
            from agent_index.indexing.runner import IndexingCancelled

            raise IndexingCancelled(f"Task {self._task_id} cancelled")

    # ── progress ────────────────────────────────────────────
    def phase(self, stage: str, msg: str = "", *, pct: float = 0.0) -> None:
        self._update(stage, pct, msg, force=True)

    def source_started(self, source: str) -> None:
        self._update("discovering", 0.0, f"Discovering {source}", force=True)

    def source_complete(self, source: str, chunks: int) -> None:
        self._update("source_complete", self._pct, f"{source}: {chunks} chunks", force=True)

    def file_discovered(self, count: int, total: int = 0) -> None:
        msg = f"Discovered {count} files" + (f" / {total}" if total else "")
        self._update("discovering", 5.0, msg)

    def batch_complete(self, chunks_done: int, chunks_total: int | None = None) -> None:
        if chunks_total and chunks_total > 0:
            pct = min(95.0, 10.0 + 85.0 * (chunks_done / chunks_total))
        else:
            pct = min(95.0, self._pct + 1.0)
        msg = f"Embedded {chunks_done}"
        if chunks_total:
            msg += f" / {chunks_total}"
        msg += " chunks"
        self._update("embedding", pct, msg)

    def _update(self, stage: str, pct: float, msg: str, *, force: bool = False) -> None:
        self._pct = pct
        now = time.monotonic()
        changed = stage != self._last_stage
        self._last_stage = stage
        if force or changed or (now - self._last_persist) >= _PROGRESS_PERSIST_INTERVAL:
            self._last_persist = now
            try:
                self._store.update_progress(self._task_id, stage, pct, msg)
            except Exception:  # progress is best-effort
                log.debug("progress persist failed", exc_info=True)


def _install_signal_handlers(cancelled: threading.Event) -> None:
    """Set a cancel flag on SIGTERM/SIGINT/SIGBREAK (best-effort; POSIX-reliable).

    On Windows ``Popen.terminate`` uses ``TerminateProcess`` (not a catchable
    signal), so cancellation there is reconciled by the service monitor when it
    sees the worker die; this handler still covers Ctrl-Break and POSIX signals.
    """

    def _handler(_signum: int, _frame: object) -> None:
        cancelled.set()

    for signame in ("SIGTERM", "SIGINT", "SIGBREAK"):
        sig = getattr(signal, signame, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError):
            pass


def run_worker(
    task_id: str, *, config: IndexConfig | None = None,
    indexer: Callable[..., dict[str, object]] | None = None,
    point_executor: Callable[[TaskRecord], object] | None = None,
) -> int:
    """Entry point for ``agent-index index-worker --task <id>``.

    Claims the task's worker identity, runs the reindex, and writes the terminal
    status + result stats to the queue. Returns a process exit code.

    Consumers may supply their config and bound indexing callable without a
    process-global engine replacement. Hint support is checked on that exact
    callable; binding a capable function does not implicitly copy its capability.

    An explicitly bound point executor instead runs synchronously under the
    supplied config's writer lock, without process setup or worker registration.
    It owns point qualification/completion and client lifetime remains with the
    caller. Its return value is not a completion receipt. The CLI supplies no
    point executor; ordinary detached execution remains legacy-only.
    """
    from agent_index import config as _config
    from agent_index.index_config import IndexConfig
    from agent_index.indexing import engine as indexing_engine
    from agent_index.indexing.change_hints_contract import WORKER_HINT_REFUSAL, execution_versions
    from agent_index.indexing.runner import IndexingCancelled
    from agent_index.indexing.source_ownership import source_writer
    from agent_index.indexing.task_store import TaskStatus, TaskStore
    from agent_index.runtime_version import current_runtime_version

    if point_executor is not None and (
        config is None or indexer is not None or not callable(point_executor)
    ):
        print("[FAIL] worker: point executor requires explicit config and no legacy indexer",
              file=sys.stderr)
        return 2
    forward_config = config is not None and indexer is None
    config = config if config is not None else IndexConfig()
    store = TaskStore(config.data_dir / "tasks.db")
    task = store.get_task(task_id)
    if task is None:
        print(f"[FAIL] worker: task {task_id} not found", file=sys.stderr)
        return 2
    if point_executor is not None:
        return _run_point_executor(task, store, config, point_executor)
    if task.status in {
        TaskStatus.COMPLETE.value,
        TaskStatus.PARTIAL.value,
        TaskStatus.CANCELLED.value,
    }:
        return 0  # already terminal — idempotent no-op

    run_reindex: Callable[..., dict[str, object]] = (
        indexer if indexer is not None else indexing_engine.run_reindex
    )
    if task.change_hints is not None:
        if task.status != TaskStatus.PROCESSING.value:
            print("[FAIL] worker: hinted task must be claimed before execution", file=sys.stderr)
            return 2
        if not execution_versions(run_reindex):
            store.release_processing(task_id, error=WORKER_HINT_REFUSAL)
            print("[FAIL] worker: selected callable cannot execute change-hints v1; task parked", file=sys.stderr)
            return 2

    # Host-resource good citizen: this worker is a dedicated indexing subprocess,
    # so lower its OWN CPU/IO priority up front (before run_reindex spawns any
    # embedding/FTS threads or children, which then inherit it). Background
    # reindexing yields to foreground work instead of driving the host to
    # critical CPU load; idle-box throughput is unaffected. Best-effort no-op on
    # unsupported platforms. Disable with AGENT_INDEX_INDEXER_NICE=0.
    from agent_index.indexing.priority import lower_current_process_priority

    lower_current_process_priority(config.indexer_nice)

    try:
        host = _config.machine_id()
    except Exception:  # fall back to the node name
        import platform

        host = platform.node()
    store.set_worker(task_id, os.getpid(), host, current_runtime_version())

    cancelled = threading.Event()
    _install_signal_handlers(cancelled)
    cb = WorkerProgress(task_id, store, cancelled)

    src = task.source if task.source != "all" else None
    # On a retried task (attempt > 1) resume: skip files already stored at the
    # same content hash within THIS task's window. Scope the window to the task's
    # FIRST processing time (first_started_at) so files written by OTHER tasks
    # while this one waited in the queue aren't wrongly skipped; fall back to
    # created_at for rows migrated before that column existed. A fresh task
    # (attempt 1) re-embeds everything the crawl selected (full-rebuild preserved).
    resume_since: float | None = None
    if task.attempt_count > 1:
        resume_since = task.first_started_at or task.created_at
        log.info("worker: task %s resuming (attempt %d)", task_id, task.attempt_count)
    try:
        cb.check_cancelled()
        kwargs: dict[str, object] = {
            "full": task.full, "source": src, "progress_cb": cb, "resume_since": resume_since,
        }
        if forward_config:
            kwargs["config"] = config
        if task.change_hints is not None:
            kwargs["change_hints"] = task.change_hints
        with source_writer(config.data_dir, wait=True, cancel_check=cb.check_cancelled):
            if indexer is None:
                from agent_index.sources.providers import discover_and_register_providers

                discover_and_register_providers()
            result = run_reindex(**kwargs)
        if isinstance(result, dict):
            store.set_result_stats(task_id, result)
        sources_failed = result.get("sources_failed") if isinstance(result, dict) else None
        if sources_failed:
            failures = cast(list[dict[str, object]], sources_failed)
            # One or more of the requested sources individually failed inside
            # the run-reindex loop (caught per-source so the OTHER sources
            # still get indexed, per #1350) -- the worker itself didn't crash,
            # but this is NOT a clean run. Surface that distinction in status
            # instead of masking it behind plain COMPLETE (see TaskStatus.PARTIAL's
            # docstring for why this matters).
            store.update_progress(
                task_id, "complete", 100.0, "Indexing complete with source failures"
            )
            store.update_status(task_id, TaskStatus.PARTIAL.value)
            log.warning(
                "worker: task %s partial -- %d source(s) failed: %s",
                task_id,
                len(failures),
                [f.get("source") for f in failures],
            )
            return 0
        store.update_progress(task_id, "complete", 100.0, "Indexing complete")
        store.update_status(task_id, TaskStatus.COMPLETE.value)
        log.info("worker: task %s complete", task_id)
        return 0
    except IndexingCancelled:
        store.update_status(task_id, TaskStatus.CANCELLED.value)
        log.info("worker: task %s cancelled", task_id)
        return 0
    except Exception as exc:  # record the failure durably
        err = f"{type(exc).__name__}: {exc}"
        store.update_status(task_id, TaskStatus.FAILED.value, err)
        log.error("worker: task %s failed: %s", task_id, err, exc_info=True)
        if isinstance(exc, OwnedCleanupError):
            raise
        return 1


setattr(run_worker, "external_provider_source_versions", (1,))


def _run_point_executor(
    task: TaskRecord, store: TaskStore, config: IndexConfig,
    executor: Callable[[TaskRecord], object],
) -> int:
    from contextlib import closing

    from agent_index.indexing.point_claim import PendingPointClaim
    from agent_index.indexing.point_hints import PointChangeHints
    from agent_index.indexing.source_ownership import source_writer
    from agent_index.indexing.task_store import TaskStatus

    if type(task.change_hints) is not PointChangeHints or task.status not in {
        TaskStatus.QUEUED_HINTS_V2, TaskStatus.COMPLETE,
    }:
        print("[FAIL] worker: point executor requires a parked or completed point claim",
              file=sys.stderr)
        return 2
    task_id, hints, original_pin = task.id, task.change_hints, task.point_claim_id
    try:
        with source_writer(config.data_dir):
            if store.get_task(task_id) != task:
                raise ValueError("Selected point queue snapshot changed")
            executor(task)
            completed = store.get_task(task_id)
            if (
                completed is None or completed.status != TaskStatus.COMPLETE
                or completed.point_claim_id is None
                or (original_pin is not None and completed.point_claim_id != original_pin)
            ):
                print("[FAIL] worker: point executor did not durably complete its claim",
                      file=sys.stderr)
                return 2
            with closing(store._connect()) as conn:
                store._require_point_claim(conn, PendingPointClaim(
                    task_id, completed.point_claim_id, hints,
                ))
        return 0
    except Exception as exc:
        log.error("worker: point execution failed; retained state unchanged by dispatcher: %s",
                  exc, exc_info=True)
        if isinstance(exc, OwnedCleanupError):
            raise
        return 1
