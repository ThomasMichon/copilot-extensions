"""Default-on runtime wiring for ``agent-dispatch`` ``core_v2`` (``AGENT_DISPATCH_CORE_V2``)."""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from functools import partial
from pathlib import Path
from typing import Any

from ..legacy_writer_admission import FirstEnrollmentAdmission
from ..queue_writer_epoch import QueueWriterEpoch
from .bridge_adapter import HttpKeyedBridgeClient
from .models import TaskRecordV2
from .store import TaskStoreV2
from .supervisor import (
    DEFAULT_SUSPENDED_DEHYDRATE_AFTER_SECONDS,
    CycleReport,
    KeyedBridgeClient,
    SupervisorV2,
    WorkspaceAuthority,
)
from .worktree_adapter import WorktreesWorkspaceAuthority

log = logging.getLogger("agent-dispatch.core-v2.runtime")

CORE_V2_ENV = "AGENT_DISPATCH_CORE_V2"
SUSPENDED_DEHYDRATE_ENV = "AGENT_DISPATCH_SUSPENDED_DEHYDRATE_SECONDS"
_FALSY = frozenset({"0", "false", "no", "off"})


def suspended_dehydrate_seconds_from_env(
    environ: Mapping[str, str] | None = None,
) -> float | None:
    """Resolve the >1h suspended-agent dehydration threshold from env (default 3600s)."""
    env = os.environ if environ is None else environ
    raw = str(env.get(SUSPENDED_DEHYDRATE_ENV, "") or "").strip().lower()
    if not raw:
        return DEFAULT_SUSPENDED_DEHYDRATE_AFTER_SECONDS
    if raw in {"off", "none", "disable", "disabled", "false"}:
        return None
    try:
        val = float(raw)
    except ValueError:
        return DEFAULT_SUSPENDED_DEHYDRATE_AFTER_SECONDS
    if not math.isfinite(val) or val < 0.0:
        return DEFAULT_SUSPENDED_DEHYDRATE_AFTER_SECONDS
    return val


def core_v2_enabled_from_env(environ: Mapping[str, str] | None = None) -> bool:
    """Return whether ``AGENT_DISPATCH_CORE_V2`` enables ``core_v2`` supervisor wiring.

    Default-on when unset or blank; set ``AGENT_DISPATCH_CORE_V2`` to ``0``,
    ``false``, ``no``, or ``off`` to opt back into the legacy supervisor loop.
    """
    env = os.environ if environ is None else environ
    raw = env.get(CORE_V2_ENV, "")
    if not isinstance(raw, str):
        return True
    val = raw.strip().lower()
    if not val:
        return True
    return val not in _FALSY


def create_supervisor_v2(
    *,
    db_path: Path | str,
    supervisor_id: str,
    repo: str | None = None,
    target: str | None = None,
    machine: str | None = None,
    labels: Sequence[str] | None = None,
    reject_labels: Sequence[str] | None = None,
    max_concurrent: int = 4,
    lease_seconds: float = 900.0,
    paused: bool | Callable[[], bool] = False,
    task_admission_check: Callable[[Any], bool] | None = None,
    cli_authority_flag: str | None = None,
    governance: Any | None = None,
    auto_suspend_on_idle: bool = False,
    idle_suspend_grace_seconds: float = 10.0,
    pickup_timeout_seconds: float | None = None,
    review_timeout_seconds: float | None = None,
    max_attempts: int | None = None,
    prompt_builder: Callable[[TaskRecordV2], str] | None = None,
    only_v2_managed: bool = False,
    heartbeat: bool = True,
    reconcile_any_target: bool = False,
    allow_retired_cohort: bool = False,
    active_slots_fn: Callable[[], int] | None = None,
    execution_project_resolver: Callable[[str | None, str | None], str | None] | None = None,
    dead_letter_recovery_cooldown_seconds: float | None = 300.0,
    max_dead_letter_recoveries: int | None = 5,
    closeout_retry_cooldown_seconds: float | None = 120.0,
    max_closeout_redeliveries: int | None = 5,
    suspended_dehydrate_after_seconds: float | None = None,
    bridge: KeyedBridgeClient | None = None,
    workspaces: WorkspaceAuthority | None = None,
    with_workspaces: bool = True,
    workspace_no_pair: bool = True,
    bridge_base_url: str | None = None,
    bridge_token: str | None = None,
    bridge_config_dir: Path | str | None = None,
    bridge_copilot_args: Sequence[str] | None = None,
    bridge_model: str | None = None,
    bridge_effort: str | None = None,
    writer_epoch: QueueWriterEpoch | None = None,
    first_enrollment: FirstEnrollmentAdmission | None = None,
) -> tuple[TaskStoreV2, SupervisorV2]:
    """Build a wired ``(TaskStoreV2, SupervisorV2)`` using concrete bridge and worktree adapters."""
    eff_bridge: KeyedBridgeClient = (
        bridge
        if bridge is not None
        else HttpKeyedBridgeClient(
            base_url=bridge_base_url,
            token=bridge_token,
            config_dir=bridge_config_dir,
            copilot_args=bridge_copilot_args,
            model=bridge_model,
            effort=bridge_effort,
        )
    )
    eff_workspaces: WorkspaceAuthority | None = (
        workspaces
        if workspaces is not None
        else (
            WorktreesWorkspaceAuthority(
                no_pair=workspace_no_pair,
                supervisor_id=supervisor_id,
            )
            if with_workspaces
            else None
        )
    )
    eff_project_resolver = execution_project_resolver
    if eff_project_resolver is None and bridge is None:
        def _resolve_venue_project(_repo: str | None, target_agent: str | None) -> str | None:
            if not target_agent:
                return None
            from ..bridge_agent_registry import registered_agent_project

            return registered_agent_project(target_agent, strict=True)

        eff_project_resolver = _resolve_venue_project

    eff_dehydrate_after = (
        suspended_dehydrate_seconds_from_env()
        if suspended_dehydrate_after_seconds is None
        else suspended_dehydrate_after_seconds
    )
    supervisor_factory = partial(
        SupervisorV2,
        bridge=eff_bridge,
        workspaces=eff_workspaces,
        supervisor_id=supervisor_id,
        repo=repo,
        target=target,
        machine=machine,
        labels=labels,
        reject_labels=reject_labels,
        max_concurrent=max_concurrent,
        lease_seconds=lease_seconds,
        paused=paused,
        task_admission_check=task_admission_check,
        cli_authority_flag=cli_authority_flag,
        governance=governance,
        auto_suspend_on_idle=auto_suspend_on_idle,
        idle_suspend_grace_seconds=idle_suspend_grace_seconds,
        pickup_timeout_seconds=pickup_timeout_seconds,
        review_timeout_seconds=review_timeout_seconds,
        max_attempts=max_attempts,
        prompt_builder=prompt_builder,
        only_v2_managed=only_v2_managed,
        heartbeat=heartbeat,
        reconcile_any_target=reconcile_any_target,
        allow_retired_cohort=allow_retired_cohort,
        active_slots_fn=active_slots_fn,
        execution_project_resolver=eff_project_resolver,
        dead_letter_recovery_cooldown_seconds=dead_letter_recovery_cooldown_seconds,
        max_dead_letter_recoveries=max_dead_letter_recoveries,
        closeout_retry_cooldown_seconds=closeout_retry_cooldown_seconds,
        max_closeout_redeliveries=max_closeout_redeliveries,
        suspended_dehydrate_after_seconds=eff_dehydrate_after,
    )
    store = TaskStoreV2(db_path, writer_epoch=writer_epoch, first_enrollment=first_enrollment)
    try:
        supervisor = supervisor_factory(store=store)
    except BaseException:
        store.close()
        raise
    return store, supervisor


def run_supervisor_v2_loop(
    supervisor: SupervisorV2,
    *,
    poll_interval: float = 5.0,
    max_cycles: int | None = None,
    stop_event: threading.Event | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    clock_fn: Callable[[], float] = time.time,
    governance: Any | None = None,
    writer_checkout: Callable[[], AbstractContextManager[None]] | None = None,
) -> list[CycleReport]:
    """Drive ``supervisor.run_cycle()`` until ``stop_event`` is set or ``max_cycles`` completes."""
    reports: list[CycleReport] = []
    interval = max(0.05, float(poll_interval))
    eff_gov = governance if governance is not None else getattr(supervisor, "_governance", None)
    cycle = 0
    while True:
        if stop_event is not None and stop_event.is_set():
            break
        if max_cycles is not None and cycle >= max_cycles:
            break
        boundary = eff_gov.recheck("iteration-boundary") if eff_gov is not None else None
        if boundary is not None and boundary.get("status") != "ready":
            log.warning(
                "core_v2 supervisor loop backing off at %s: %s (%s)",
                boundary.get("checkpoint", "iteration-boundary"),
                boundary.get("reason"),
                boundary.get("status"),
            )
            cycle_report = CycleReport(paused=True)
        else:
            try:
                with writer_checkout() if writer_checkout is not None else nullcontext():
                    cycle_report = supervisor.run_cycle(now=clock_fn())
            except Exception as exc:
                log.warning("core_v2 supervisor cycle %d failed: %s", cycle, exc, exc_info=True)
                cycle_report = CycleReport(errors=[f"cycle:{type(exc).__name__}:{exc}"])
        if max_cycles is None:
            reports = [cycle_report]
        else:
            reports.append(cycle_report)
        cycle += 1
        if max_cycles is not None and cycle >= max_cycles:
            break
        if stop_event is not None:
            if stop_event.wait(interval):
                break
        elif sleep_fn is not None:
            sleep_fn(interval)
        else:
            time.sleep(interval)
    return reports
