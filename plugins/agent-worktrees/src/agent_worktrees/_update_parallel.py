"""Bounded parallel execution for independent planned runtime update steps."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed as as_completed
from contextlib import contextmanager
import contextvars
from dataclasses import dataclass
import os
import queue
import subprocess
import sys
import threading
import time
from typing import Any, TypeVar

_T = TypeVar("_T")

from . import config as cfg
from . import config_acquisition
from . import update_runtime_plan

DEFAULT_RECONCILE_WORKERS = config_acquisition.DEFAULT_UPDATE_PARALLELISM
MAX_RECONCILE_WORKERS = config_acquisition.MAX_UPDATE_PARALLELISM

_CANCEL_EVENT: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "agent_worktrees_update_cancel_event", default=None,
)


class _ParallelUpdateCancelled(KeyboardInterrupt):
    """Internal worker-side cancellation raised in response to ``_CANCEL_EVENT``."""


class ParallelUpdateError(RuntimeError):
    """Preserves all worker exceptions when multiple parallel steps fail."""

    def __init__(self, exceptions: Sequence[BaseException]) -> None:
        self.exceptions: tuple[BaseException, ...] = tuple(exceptions)
        details = "; ".join(f"{type(e).__name__}: {e}" for e in self.exceptions)
        super().__init__(f"parallel runtime update failed ({len(self.exceptions)} errors): {details}")


class ParallelUpdateAbort(BaseException):
    """Preserves worker/cleanup exceptions alongside a caller interruption."""

    def __init__(self, exceptions: Sequence[BaseException]) -> None:
        self.exceptions: tuple[BaseException, ...] = tuple(exceptions)
        details = "; ".join(f"{type(e).__name__}: {e}" for e in self.exceptions)
        super().__init__(f"parallel runtime update aborted ({len(self.exceptions)} errors): {details}")


def _combine_errors(errors: Sequence[BaseException]) -> BaseException | None:
    if not errors:
        return None
    if len(errors) == 1:
        return errors[0]
    if any(not isinstance(err, Exception) for err in errors):
        return ParallelUpdateAbort(errors)
    return ParallelUpdateError(errors)


def current_cancel_event() -> threading.Event | None:
    """Return the active parallel-update cancellation event for this context, if any."""
    return _CANCEL_EVENT.get()


def run_cancellable_subprocess(
    argv: Sequence[str], *, timeout: float, env: Mapping[str, str], **kwargs: Any,
) -> subprocess.CompletedProcess[str]:
    """Run a captured subprocess, aborting promptly when ``_CANCEL_EVENT`` is set."""
    cancel_event = current_cancel_event()
    if cancel_event is None:
        return subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=dict(env),
            check=False,
            **kwargs,
        )
    if cancel_event.is_set():
        raise _ParallelUpdateCancelled("parallel runtime update cancelled")
    import signal
    from agent_procutil import contained_test_mode, spawn_sync_in_kill_on_close_job
    from .installer_run import InstallerCleanupError

    posix_session = os.name != "nt" and not contained_test_mode()
    spawn_kwargs: dict[str, Any] = dict(kwargs)
    if posix_session:
        spawn_kwargs.setdefault("start_new_session", True)
    proc, job = spawn_sync_in_kill_on_close_job(
        list(argv),
        require_job=os.name == "nt",
        allow_breakaway=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=dict(env),
        **spawn_kwargs,
    )
    deadline = time.monotonic() + timeout
    retain_job_for_error = False
    tree_settled = False

    def _terminate_tree() -> None:
        nonlocal retain_job_for_error, tree_settled
        if tree_settled:
            return
        if job is not None:
            try:
                job.terminate_and_wait(5.0)
            except BaseException as cleanup_exc:
                retain_job_for_error = True
                raise InstallerCleanupError(
                    f"validator process-tree cleanup unconfirmed: {cleanup_exc}",
                    process=proc,
                    job=job,
                ) from cleanup_exc
        elif posix_session:
            killpg = getattr(os, "killpg", None)
            sigkill = getattr(signal, "SIGKILL", None)
            if callable(killpg) and sigkill is not None:
                try:
                    killpg(proc.pid, sigkill)
                except ProcessLookupError:
                    pass
        if proc.poll() is None:
            proc.kill()
        try:
            proc.communicate(timeout=5.0)
        except subprocess.TimeoutExpired as wait_exc:
            if job is not None:
                retain_job_for_error = True
                raise InstallerCleanupError(
                    f"validator process-tree cleanup unconfirmed: {wait_exc}",
                    process=proc,
                    job=job,
                ) from wait_exc
            raise
        tree_settled = True

    try:
        while True:
            if cancel_event.is_set():
                _terminate_tree()
                raise _ParallelUpdateCancelled("parallel runtime update cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_tree()
                raise subprocess.TimeoutExpired(list(argv), timeout)
            try:
                out, err = proc.communicate(timeout=min(0.1, remaining))
                if job is not None:
                    _terminate_tree()
                return subprocess.CompletedProcess(list(argv), proc.returncode, out, err)
            except subprocess.TimeoutExpired:
                continue
    except InstallerCleanupError:
        raise
    except BaseException:
        if not tree_settled and (proc.poll() is None or job is not None):
            _terminate_tree()
        raise
    finally:
        if job is not None and not retain_job_for_error:
            try:
                job.close()
            except Exception:
                pass


def reconcile_max_workers() -> int:
    """Return bounded worker count (1..4, default 3) from file-backed ``config.yaml``.

    Reads ``update_parallelism`` using the same machine-local > active ``config.d`` >
    global ``config.yaml`` precedence as ``copilot_identity_switch_enabled``, without
    requiring an active project or accepting environment-variable overrides.
    """
    global_raw: dict[str, Any] = {}
    machine_raw: dict[str, Any] = {}
    try:
        project = cfg.active_project()
        if project:
            global_raw, machine_raw = cfg._machine_config_layers(
                cfg.default_config_path(), project=project,
            )
        else:
            global_raw = cfg.config_migrations.migrate_loaded(
                cfg._load_yaml_safe(cfg.global_config_path()),
                cfg.config_migrations.SCHEMA_CONFIG,
            )
    except Exception:
        return DEFAULT_RECONCILE_WORKERS
    raw = machine_raw.get("update_parallelism", global_raw.get("update_parallelism"))
    return config_acquisition.parse_update_parallelism(raw)


def _capture_heartbeat_sink() -> Callable[[str], None]:
    """Capture a non-redirected progress sink before starting the heartbeat thread."""
    from . import output

    output._load_human_adapter()
    operation = output.current_operation()
    if operation is not None:
        return operation.progress
    stream = sys.stdout

    def _write(message: str) -> None:
        stream.write(message + "\n")
        stream.flush()

    return _write


@dataclass
class _HeartbeatEntry:
    label: str
    interval_s: float
    started: float
    next_due: float
    ctx: contextvars.Context
    sink: Callable[[str], None]
    active: bool = True


_HEARTBEAT_LOCK = threading.Lock()
_HEARTBEAT_COND = threading.Condition(_HEARTBEAT_LOCK)
_HEARTBEAT_ACTIVE: dict[int, _HeartbeatEntry] = {}
_HEARTBEAT_SEQ = 0
_HEARTBEAT_QUEUE: queue.Queue[tuple[_HeartbeatEntry, str]] = queue.Queue(maxsize=4)
_HEARTBEAT_STARTED = False


def _heartbeat_scheduler_loop() -> None:
    while True:
        due: list[tuple[_HeartbeatEntry, str]] = []
        with _HEARTBEAT_COND:
            while not _HEARTBEAT_ACTIVE:
                _HEARTBEAT_COND.wait()
            now = time.monotonic()
            next_wake = min(entry.next_due for entry in _HEARTBEAT_ACTIVE.values())
            if next_wake > now:
                _HEARTBEAT_COND.wait(timeout=next_wake - now)
                continue
            for entry in list(_HEARTBEAT_ACTIVE.values()):
                if entry.active and entry.next_due <= now:
                    entry.next_due = now + entry.interval_s
                    elapsed = now - entry.started
                    due.append((entry, f"{entry.label}: still working ({elapsed:.0f}s elapsed)"))
        for item in due:
            try:
                _HEARTBEAT_QUEUE.put_nowait(item)
            except queue.Full:
                pass


def _heartbeat_writer_loop() -> None:
    while True:
        entry, message = _HEARTBEAT_QUEUE.get()
        if not entry.active:
            continue
        try:
            entry.ctx.run(entry.sink, message)
        except Exception:
            pass


def _ensure_heartbeat_threads() -> None:
    global _HEARTBEAT_STARTED
    if _HEARTBEAT_STARTED:
        return
    threading.Thread(
        target=_heartbeat_scheduler_loop, name="heartbeat-scheduler", daemon=True,
    ).start()
    threading.Thread(
        target=_heartbeat_writer_loop, name="heartbeat-writer", daemon=True,
    ).start()
    _HEARTBEAT_STARTED = True


@contextmanager
def phase_heartbeat(
    label: str, *, emit: Callable[[str], None] | None = None, interval_s: float = 15.0,
) -> Iterator[None]:
    """Emit periodic progress lines via a bounded shared dispatcher with instant teardown."""
    global _HEARTBEAT_SEQ
    if interval_s <= 0:
        yield
        return
    sink = emit if emit is not None else _capture_heartbeat_sink()
    now = time.monotonic()
    entry = _HeartbeatEntry(
        label=label,
        interval_s=interval_s,
        started=now,
        next_due=now + interval_s,
        ctx=contextvars.copy_context(),
        sink=sink,
    )
    with _HEARTBEAT_COND:
        _ensure_heartbeat_threads()
        _HEARTBEAT_SEQ += 1
        token = _HEARTBEAT_SEQ
        _HEARTBEAT_ACTIVE[token] = entry
        _HEARTBEAT_COND.notify_all()
    try:
        yield
    finally:
        with _HEARTBEAT_COND:
            entry.active = False
            _HEARTBEAT_ACTIVE.pop(token, None)
            _HEARTBEAT_COND.notify_all()


def run_parallel_tasks(
    tasks: Sequence[Callable[[], _T]], *, max_workers: int | None = None,
) -> list[_T]:
    """Execute independent read-only tasks in bounded parallel, preserving order."""
    if not tasks:
        return []
    workers = reconcile_max_workers() if max_workers is None else max(1, int(max_workers))
    if len(tasks) <= 1 or workers <= 1:
        return [task() for task in tasks]

    effective_workers = min(workers, len(tasks))
    parent_cancel = current_cancel_event()
    cancel_event = parent_cancel if parent_cancel is not None else threading.Event()
    results: dict[int, _T] = {}
    errors: list[BaseException] = []
    cancelled_errors: list[_ParallelUpdateCancelled] = []
    futures: dict[Future[_T], int] = {}

    def _run_with_cancel(task: Callable[[], _T]) -> _T:
        if cancel_event.is_set():
            raise _ParallelUpdateCancelled("parallel runtime preflight cancelled")
        token = _CANCEL_EVENT.set(cancel_event)
        try:
            return task()
        except BaseException:
            cancel_event.set()
            raise
        finally:
            _CANCEL_EVENT.reset(token)

    with ThreadPoolExecutor(max_workers=effective_workers) as pool:
        try:
            for index, task in enumerate(tasks):
                ctx = contextvars.copy_context()
                futures[pool.submit(ctx.run, _run_with_cancel, task)] = index
            for future in as_completed(futures):
                if future.cancelled():
                    continue
                index = futures[future]
                try:
                    results[index] = future.result()
                except _ParallelUpdateCancelled as cancelled:
                    cancelled_errors.append(cancelled)
                except BaseException as exc:
                    cancel_event.set()
                    for pending in futures:
                        pending.cancel()
                    errors.append(exc)
        except BaseException as interrupt:
            cancel_event.set()
            for pending in futures:
                pending.cancel()
            errors.insert(0, interrupt)
            for pending in futures:
                if not pending.cancelled():
                    try:
                        pending.result()
                    except _ParallelUpdateCancelled:
                        pass
                    except BaseException as exc:
                        errors.append(exc)
    if not errors and cancelled_errors:
        errors.append(cancelled_errors[0])
    if errors:
        combined = _combine_errors(errors)
        assert combined is not None
        raise combined
    return [results[index] for index in range(len(tasks))]


def can_parallelize_step(step: update_runtime_plan.RuntimeUpdateStep) -> bool:
    """True only when ``step`` is runnable and free of process-global or non-cancellable stages.

    Prepared-source steps without an application (``step.source is not None and
    step.source.application is None``) run ``_runtime_footprint_current()``
    in-process, which temporarily swaps process-wide environment/import state.
    Required ``agent-ssh`` steps run post-install SSH driver dependency
    maintenance (up to 3,600 s) via ``run_caller_owned()``, which relies on
    main-thread signal delivery for Ctrl-C interruption. Both stay serial on
    the caller thread.
    """
    if step.status or step.phase == "runtime_retirement":
        return False
    if step.source is not None and step.source.application is None:
        return False
    if step.name == "agent-ssh" and step.required:
        return False
    return True


def _step_target_keys(step: update_runtime_plan.RuntimeUpdateStep) -> tuple[str, str | None]:
    root_key = (
        os.path.normcase(os.path.abspath(step.runtime_root))
        if step.runtime_root is not None
        else None
    )
    return step.name, root_key


def execute_planned_steps(
    plan: tuple[update_runtime_plan.RuntimeUpdateStep, ...],
    execute_step: Callable[[update_runtime_plan.RuntimeUpdateStep], str],
    *,
    parallel: bool = True,
) -> tuple[dict[int, tuple[str, float]], BaseException | None]:
    """Execute planned steps and return ``(completed_outcomes_by_index, first_error)``.

    Pre-decided skips, retirement steps, process-global source probes, and any
    steps sharing a component name or normalized ``runtime_root`` execute
    serially on the caller thread. Distinct runnable steps run concurrently up
    to :func:`reconcile_max_workers` when ``parallel=True``, inheriting the
    caller's ``contextvars`` (including ``HumanOperation`` and cancellation
    state). On interruption (e.g. ``KeyboardInterrupt``), pending futures are
    cancelled and active workers are signalled via ``_CANCEL_EVENT`` so owned
    installer trees terminate before workers are joined. Completed sibling
    outcomes are preserved so callers can record telemetry before re-raising.
    """
    cancel_event = threading.Event()

    def _run_one(step: update_runtime_plan.RuntimeUpdateStep) -> tuple[str, float]:
        if cancel_event.is_set():
            raise _ParallelUpdateCancelled("parallel runtime update cancelled")
        started = time.monotonic()
        return execute_step(step), max(0.0, time.monotonic() - started)

    outcomes: dict[int, tuple[str, float]] = {}
    if not parallel:
        try:
            for idx, step in enumerate(plan):
                outcomes[idx] = _run_one(step)
        except BaseException as exc:
            return outcomes, exc
        return outcomes, None

    name_counts: dict[str, int] = {}
    root_counts: dict[str, int] = {}
    for step in plan:
        if can_parallelize_step(step):
            name_key, root_key = _step_target_keys(step)
            name_counts[name_key] = name_counts.get(name_key, 0) + 1
            if root_key is not None:
                root_counts[root_key] = root_counts.get(root_key, 0) + 1

    serial_indices: list[int] = []
    parallel_indices: list[int] = []
    for idx, step in enumerate(plan):
        if can_parallelize_step(step):
            name_key, root_key = _step_target_keys(step)
            if name_counts.get(name_key, 0) == 1 and (
                root_key is None or root_counts.get(root_key, 0) == 1
            ):
                parallel_indices.append(idx)
                continue
        serial_indices.append(idx)

    try:
        for idx in serial_indices:
            outcomes[idx] = _run_one(plan[idx])
    except BaseException as exc:
        return outcomes, exc

    max_workers = reconcile_max_workers()
    if len(parallel_indices) <= 1 or max_workers <= 1:
        try:
            for idx in parallel_indices:
                outcomes[idx] = _run_one(plan[idx])
        except BaseException as exc:
            return outcomes, exc
        return outcomes, None

    pool = ThreadPoolExecutor(
        max_workers=min(max_workers, len(parallel_indices)),
        thread_name_prefix="update-reconcile",
    )
    futures: dict[Future[tuple[str, float]], int] = {}
    errors: list[BaseException] = []
    seen_futures: set[Future[tuple[str, float]]] = set()
    token = _CANCEL_EVENT.set(cancel_event)
    try:
        for idx in parallel_indices:
            ctx = contextvars.copy_context()
            futures[pool.submit(ctx.run, _run_one, plan[idx])] = idx
        for future in as_completed(futures):
            seen_futures.add(future)
            idx = futures[future]
            try:
                outcomes[idx] = future.result()
            except _ParallelUpdateCancelled:
                pass
            except BaseException as exc:
                errors.append(exc)
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    cancel_event.set()
                    for pending in futures:
                        pending.cancel()
    except BaseException as exc:
        errors.append(exc)
        cancel_event.set()
        for pending in futures:
            pending.cancel()
    finally:
        _CANCEL_EVENT.reset(token)
        if cancel_event.is_set():
            pool.shutdown(wait=True, cancel_futures=True)
            for future, idx in futures.items():
                if future in seen_futures or future.cancelled():
                    continue
                if future.done():
                    try:
                        outcomes[idx] = future.result()
                    except _ParallelUpdateCancelled:
                        pass
                    except BaseException as shutdown_exc:
                        errors.append(shutdown_exc)
        else:
            pool.shutdown(wait=True)

    return outcomes, _combine_errors(errors)


def run_planned_reconcile(
    plan: tuple[update_runtime_plan.RuntimeUpdateStep, ...],
    execute_step: Callable[[update_runtime_plan.RuntimeUpdateStep], str],
    record_event: Callable[..., None],
    *,
    report_ok: Callable[[str], None],
    report_info: Callable[[str], None],
    report_warn: Callable[[str], None],
) -> bool:
    """Execute planned ``runtime_reconcile`` steps, recording completed siblings before re-raising."""
    outcomes, error = execute_planned_steps(plan, execute_step, parallel=True)
    planned_results: list[str] = []
    for idx, step in enumerate(plan):
        if idx not in outcomes:
            continue
        status, elapsed_s = outcomes[idx]
        record_event(
            step.phase, f"{step.name}@copilot-extensions", status,
            changed=status.startswith("OK"), started=time.monotonic() - elapsed_s,
        )
        planned_results.append(status)
        if status not in ("SKIPPED (current)", "payload-only"):
            report = report_ok if status.startswith("OK") else (
                report_info if status.startswith("SKIPPED") else report_warn
            )
            report(f"{step.name}: {status}")
    if error is not None:
        raise error
    return all(
        status.startswith(("OK", "SKIPPED")) or status == "payload-only"
        for status in planned_results
    )


def run_planned_modules(
    plan: tuple[update_runtime_plan.RuntimeUpdateStep, ...],
    execute_step: Callable[[update_runtime_plan.RuntimeUpdateStep], str],
    record_event: Callable[..., None],
    *,
    parallel: bool,
    report_header: Callable[[str], None],
    report_ok: Callable[[str], None],
    report_info: Callable[[str], None],
    report_warn: Callable[[str], None],
) -> bool:
    """Execute planned ``module_update`` steps, recording completed siblings before re-raising."""
    outcomes, error = execute_planned_steps(plan, execute_step, parallel=parallel)
    results: list[tuple[str, str]] = []
    for idx, step in enumerate(plan):
        if idx not in outcomes:
            continue
        status, elapsed_s = outcomes[idx]
        results.append((step.name, status))
        record_event(
            "module_update", f"{step.name}@copilot-extensions", status,
            changed=status.startswith("OK"),
            started=time.monotonic() - elapsed_s,
            required=step.required,
        )
    if error is not None:
        raise error
    if results:
        report_header("Module Update Summary")
        for name, status in results:
            if status.startswith("OK"):
                report_ok(f"{name} ({status})")
            elif status == "SKIPPED":
                report_info(f"{name} (skipped)")
            elif status.startswith("SKIPPED"):
                report_info(f"{name} ({status})")
            else:
                report_warn(f"{name}: {status}")
    return all(status.startswith("OK") or status.startswith("SKIPPED") for _, status in results)
