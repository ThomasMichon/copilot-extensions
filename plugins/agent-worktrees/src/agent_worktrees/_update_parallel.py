"""Bounded parallel execution for independent planned runtime update steps."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, as_completed as as_completed
import contextvars
import os
import threading
import time

from . import update_runtime_plan

DEFAULT_RECONCILE_WORKERS = 3
MAX_RECONCILE_WORKERS = 4
PARALLELISM_ENV = "AGENT_WORKTREES_UPDATE_PARALLELISM"

_CANCEL_EVENT: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "agent_worktrees_update_cancel_event", default=None,
)


def current_cancel_event() -> threading.Event | None:
    """Return the active parallel-update cancellation event for this context, if any."""
    return _CANCEL_EVENT.get()


def reconcile_max_workers() -> int:
    """Return bounded worker count (1..4, default 3) for independent runtime steps."""
    raw = os.environ.get(PARALLELISM_ENV, "").strip()
    if not raw:
        return DEFAULT_RECONCILE_WORKERS
    try:
        parsed = int(raw)
    except ValueError:
        return DEFAULT_RECONCILE_WORKERS
    return max(1, min(MAX_RECONCILE_WORKERS, parsed))


def can_parallelize_step(step: update_runtime_plan.RuntimeUpdateStep) -> bool:
    """True only when ``step`` is runnable and free of process-global probe mutations.

    Prepared-source steps without an application (``step.source is not None and
    step.source.application is None``) run ``_runtime_footprint_current()``
    in-process, which temporarily swaps process-wide environment/import state,
    so they must stay on the serial caller thread.
    """
    if step.status or step.phase == "runtime_retirement":
        return False
    if step.source is not None and step.source.application is None:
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
            raise KeyboardInterrupt("parallel runtime update cancelled")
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
    first_exc: BaseException | None = None
    token = _CANCEL_EVENT.set(cancel_event)
    try:
        for idx in parallel_indices:
            ctx = contextvars.copy_context()
            futures[pool.submit(ctx.run, _run_one, plan[idx])] = idx
        for future in as_completed(futures):
            idx = futures[future]
            try:
                outcomes[idx] = future.result()
            except BaseException as exc:
                if first_exc is None:
                    first_exc = exc
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    cancel_event.set()
                    for pending in futures:
                        pending.cancel()
    except BaseException as exc:
        first_exc = exc
        cancel_event.set()
        for pending in futures:
            pending.cancel()
    finally:
        _CANCEL_EVENT.reset(token)
        if cancel_event.is_set():
            pool.shutdown(wait=True, cancel_futures=True)
            for future, idx in futures.items():
                if idx not in outcomes and future.done() and not future.cancelled():
                    try:
                        outcomes[idx] = future.result()
                    except BaseException:
                        pass
        else:
            pool.shutdown(wait=True)

    return outcomes, first_exc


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
