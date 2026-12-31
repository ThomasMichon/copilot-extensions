"""Local headless lane runner wiring ``SupervisorV2`` into ``agent-dispatch supervise``."""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import signal
import sys
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from functools import partial
from pathlib import Path
from typing import Any

from ..client_authority import AUTHORITY_ENV
from ..config import WSL_WINDOWS_CLIENT_ENV, load_config, overrides_path
from ..coordinator_writer_stores import CoordinatorWriterStores
from ..identity import canonicalize_remote, resolve_machine
from ..loop_governance import LoopGovernance
from ..queue_writer_epoch import QueueWriterEpoch, WriterEpochRefused, require_unenrolled_queue
from .admission import (
    has_configured_pool_cohort,
    has_retained_legacy_work,
    has_retained_v2_work,
    make_lane_paused_predicate,
    make_task_admission_filter,
)
from .models import TaskRecordV2
from .runtime import CORE_V2_ENV, core_v2_enabled_from_env, create_supervisor_v2, run_supervisor_v2_loop
from .supervisor import CycleReport

log = logging.getLogger("agent-dispatch.core-v2.lane")

DEFAULT_PICKUP_TIMEOUT_SECONDS = 600.0
DEFAULT_REVIEW_TIMEOUT_SECONDS: float | None = None
DEFAULT_IDLE_SUSPEND_GRACE_SECONDS = 10.0


def format_lane_launch_prompt(
    task: TaskRecordV2,
    *,
    supervisor_id: str | None = None,
    cli_authority_flag: str | None = None,
) -> str:
    """Deterministically frame ``task.prompt`` with its task_id, inspection step, and CLI authority.

    Avoids baking a transient supervisor ID into the Bridge creation prompt so a
    replacement supervisor replaying the same ``pending_dedup_key`` reproduces the
    identical request and the worker always resolves its current ``owner`` from
    ``agent-dispatch show <task_id>`` for owner-gated commands.
    """
    _ = supervisor_id
    base = task.prompt or ""
    header_prefix = f"Assigned agent-dispatch task_id: {task.id} ("
    if base.startswith(header_prefix):
        return base
    flag = (
        cli_authority_flag.strip()
        if isinstance(cli_authority_flag, str) and cli_authority_flag.strip()
        else None
    )
    cli_cmd = f"agent-dispatch {flag}" if flag else "agent-dispatch"
    inspect_line = (
        f"Run `{cli_cmd} show {task.id}` to read the task's current `owner` "
        f"(pass that `owner` as `worker_id` to owner-gated `{cli_cmd}` commands "
        "such as progress/complete/submit/abandon) as well as its full title, "
        "goal, payload, and completion criteria."
    )
    if base.strip():
        return (
            f"{header_prefix}use `{cli_cmd}` for task lifecycle commands). "
            f"{inspect_line}\n\n"
            f"{base}"
        )
    title_line = f"Task title: {task.title}\n" if task.title else ""
    return (
        f"{header_prefix}use `{cli_cmd}` for task lifecycle commands).\n\n"
        f"{title_line}{inspect_line}"
    )


def _is_explicitly_forced_v2(environ: dict[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    raw = env.get(CORE_V2_ENV, "")
    return isinstance(raw, str) and raw.strip().lower() in {"1", "true", "yes", "on"}


def _effective_authority_is_local(
    args: argparse.Namespace,
    *,
    environ: dict[str, str] | None = None,
) -> bool:
    """Return whether ``args`` + environment unambiguously target the local SQLite coordinator."""
    env = os.environ if environ is None else environ
    if getattr(args, "url", None) or getattr(args, "shared", None):
        return False
    explicit_local = bool(getattr(args, "local", False))
    if not explicit_local:
        raw_auth = str(env.get(AUTHORITY_ENV, "") or "").strip().lower()
        if raw_auth and raw_auth != "local":
            return False
        if raw_auth == "":
            if str(env.get("AGENT_DISPATCH_URL", "") or "").strip():
                return False
            # Retain legacy routing for unqualified failover-capable lanes (shared
            # coordinator URL or SSH failover peer configured) so a down local
            # coordinator falls over rather than silently opening local tasks.db.
            if environ is not None:
                has_shared = bool(str(env.get("AGENT_DISPATCH_SHARED_URL", "") or "").strip())
                has_failover = bool(
                    str(env.get("AGENT_DISPATCH_FAILOVER_MACHINE", "") or "").strip()
                )
            else:
                from ..config import failover_machine, shared_url

                has_shared = bool(shared_url())
                has_failover = bool(failover_machine())
            if has_shared or has_failover:
                return False
        raw_wsl = str(env.get(WSL_WINDOWS_CLIENT_ENV, "") or "").strip().lower()
        if raw_wsl in {"1", "true", "yes", "on"}:
            return False
    return True


def _pool_cohort_env_active(environ: Mapping[str, str] | None = None) -> bool:
    """Return ``True`` when V1 pool-cohort publication or allocation is configured in env."""
    env = os.environ if environ is None else environ
    pub = str(env.get("AGENT_DISPATCH_POOL_PUBLICATION", "") or "").strip().lower()
    if pub in {"1", "true", "yes", "on"}:
        return True
    alloc = str(env.get("AGENT_DISPATCH_POOL_ALLOCATION", "") or "").strip()
    return bool(alloc) and alloc.lower() not in {"0", "false", "no", "off"}


def _selected_supervisor_writers(args: argparse.Namespace, database: Path) -> CoordinatorWriterStores | None:
    generation = getattr(args, "writer_epoch", None)
    if generation is None:
        return None
    if sys.platform != "linux" or type(generation) is not int or not 1 <= generation < 10**19:
        raise WriterEpochRefused("supervisor requires an explicit committed Linux writer epoch")
    return CoordinatorWriterStores(QueueWriterEpoch(database.absolute(), generation))


def can_run_local_headless_lane_v2(
    args: argparse.Namespace,
    *,
    environ: dict[str, str] | None = None,
    repo: str | None = None,
    db_path: Path | None = None,
    managed_scope: tuple[str, str] | None = None,
    machine: str | None = None,
) -> bool:
    """Return whether ``args`` describes a local headless lane eligible for ``SupervisorV2``."""
    if not core_v2_enabled_from_env(environ):
        return False
    if getattr(args, "pool", None):
        return False
    backend = getattr(args, "embody_backend", None) or "headless"
    if backend != "headless":
        return False
    if getattr(args, "cli_label", None) or getattr(args, "script_label", None):
        return False
    if getattr(args, "restricted_worker", None) or getattr(args, "ci_repair_bindings", None):
        return False
    if getattr(args, "evaluator", None):
        return False
    if getattr(args, "wake_filter_command", None) or getattr(args, "idle_nudge_interval", None) is not None:
        return False
    if getattr(args, "reject_label", None) or getattr(args, "label_max_attempts", None):
        return False
    labels = [label for label in (getattr(args, "label", None) or []) if label]
    if len(labels) > 1:
        return False
    if not _effective_authority_is_local(args, environ=environ):
        return False
    if getattr(args, "writer_epoch", None) is not None:
        return not _pool_cohort_env_active(environ)

    env = os.environ if environ is None else environ
    raw_db = env.get("AGENT_DISPATCH_DB")
    eff_db = (
        db_path
        if db_path is not None
        else (Path(raw_db).expanduser() if raw_db else Path(load_config().db_path).expanduser())
    )
    forced_v2 = _is_explicitly_forced_v2(environ)
    if _pool_cohort_env_active(environ):
        return False
    if not forced_v2 and has_configured_pool_cohort(eff_db):
        return False
    if not forced_v2:
        canonical_repo = canonicalize_remote(repo) if repo else None
        eff_machine = (
            machine
            if machine is not None
            else (
                managed_scope[0]
                if managed_scope is not None
                else (getattr(args, "machine", None) or resolve_machine())
            )
        )
        if has_retained_legacy_work(
            eff_db,
            repo=canonical_repo,
            labels=labels or None,
            machine=eff_machine,
        ):
            return False
    return True


def _make_killswitch_predicate(
    supervisor_id: str,
    *,
    override_file: Path,
    agents: Sequence[str] = (),
    instance: tuple[str, str, str] | None = None,
) -> Callable[[], bool]:
    """Return a live predicate honoring overrides, global ``worker-admission``, and lane/instance holds."""
    return make_lane_paused_predicate(
        supervisor_id,
        override_file=override_file,
        agents=agents,
        instance=instance,
    )


def _install_stop_handlers(stop_event: threading.Event) -> list[tuple[int, Any]]:
    saved: list[tuple[int, Any]] = []
    if threading.current_thread() is not threading.main_thread():
        return saved

    def _handle(_signum: int, _frame: Any) -> None:
        stop_event.set()

    for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
        if sig is None:
            continue
        try:
            prev = signal.getsignal(sig)
            signal.signal(sig, _handle)
            saved.append((int(sig), prev))
        except (OSError, ValueError):
            continue
    return saved


def _restore_stop_handlers(saved: Sequence[tuple[int, Any]]) -> None:
    for sig_num, prev in saved:
        try:
            signal.signal(sig_num, prev)
        except (OSError, ValueError):
            continue


class _ClassicStatusAdapter:
    """Adapt ``SupervisorV2`` to ``serve_classic``'s ``serve(...)`` contract with loop governance."""

    def __init__(
        self,
        supervisor: Any,
        *,
        stop_event: threading.Event | None = None,
        governance: LoopGovernance | None = None,
        writer_checkout: Callable[[], AbstractContextManager[None]] | None = None,
    ) -> None:
        self._supervisor = supervisor
        self._writer_checkout = writer_checkout
        self._stop_event = stop_event or threading.Event()
        self._governance = (
            governance
            if governance is not None
            else getattr(supervisor, "_governance", None) or LoopGovernance()
        )

    def set_governance_recheck_fn(
        self,
        fn: Callable[[str], dict[str, Any]] | None,
    ) -> None:
        self._governance.set_recheck_fn(fn)
        sup_setter = getattr(self._supervisor, "set_governance_recheck_fn", None)
        if callable(sup_setter):
            sup_setter(fn)

    def poll_once(self) -> list[str]:
        with self._writer_checkout() if self._writer_checkout is not None else contextlib.nullcontext():
            report: CycleReport = self._supervisor.run_cycle()
        return list(report.dispatched)

    def serve(
        self,
        *,
        interval: float = 5.0,
        on_cycle: Callable[[list[str]], None] | None = None,
        on_cycle_start: Callable[[], None] | None = None,
        on_cycle_failure: Callable[[], None] | None = None,
    ) -> None:
        poll_interval = max(0.05, float(interval))
        saved_handlers = _install_stop_handlers(self._stop_event)
        try:
            while not self._stop_event.is_set():
                boundary = self._governance.recheck("iteration-boundary")
                if boundary is not None and boundary.get("status") != "ready":
                    log.warning(
                        "core_v2 classic lane backing off at %s: %s (%s)",
                        boundary.get("checkpoint", "iteration-boundary"),
                        boundary.get("reason"),
                        boundary.get("status"),
                    )
                    if self._stop_event.wait(poll_interval):
                        break
                    continue
                if on_cycle_start is not None:
                    on_cycle_start()
                try:
                    spawned = self.poll_once()
                except Exception:
                    if on_cycle_failure is not None:
                        on_cycle_failure()
                    log.warning("core_v2 classic profile cycle failed", exc_info=True)
                else:
                    if on_cycle is not None:
                        on_cycle(spawned)
                if self._stop_event.wait(poll_interval):
                    break
        except KeyboardInterrupt:
            pass
        finally:
            _restore_stop_handlers(saved_handlers)


def _default_supervisor_id(
    canonical_repo: str | None,
    raw_labels: list[str],
    raw_reject_labels: list[str],
) -> str:
    base = f"core_v2:{canonical_repo or 'all'}:{','.join(raw_labels) or 'any'}"
    norm_reject = sorted(dict.fromkeys(raw_reject_labels))
    return f"{base}:reject={','.join(norm_reject)}" if norm_reject else base


def run_local_headless_lane_v2(
    args: argparse.Namespace,
    *,
    repo: str | None,
    emit: Callable[[object], int],
    db_path: Path | None = None,
    override_file: Path | None = None,
    machine: str | None = None,
    managed_scope: tuple[str, str] | None = None,
    governance: LoopGovernance | None = None,
) -> int:
    """Run a local headless supervisor lane on ``core_v2`` (one-shot or steady loop)."""
    raw_labels = [label for label in (getattr(args, "label", None) or []) if label]
    exempt_labels = [
        label for label in (getattr(args, "idle_nudge_exempt_label", None) or []) if label
    ]
    watched = set(raw_labels)
    if set(exempt_labels) - watched:
        print(
            "agent-dispatch supervise: every --idle-nudge-exempt-label "
            "must also be watched by --label.",
            file=sys.stderr,
        )
        return 2
    disposable_labels = [
        label for label in (getattr(args, "disposable_cli_label", None) or []) if label
    ]
    if set(disposable_labels) - watched:
        print(
            "agent-dispatch supervise: every --disposable-cli-label must "
            "also be watched by --label.",
            file=sys.stderr,
        )
        return 2

    canonical_repo = canonicalize_remote(repo) if repo else None
    raw_reject_labels = [
        label for label in (getattr(args, "reject_label", None) or []) if label
    ]
    supervisor_id = getattr(args, "supervisor_id", None) or _default_supervisor_id(
        canonical_repo, raw_labels, raw_reject_labels
    )
    target_agent = getattr(args, "headless_agent", None) or "task-worker"
    max_concurrent = max(1, int(getattr(args, "max_concurrent", 1) or 1))
    raw_max_attempts = getattr(args, "max_attempts", 3)
    parsed_max_attempts = int(raw_max_attempts) if raw_max_attempts is not None else 3
    max_attempts: int | None = None if parsed_max_attempts <= 0 else parsed_max_attempts
    auto_suspend_on_idle = bool(watched) and watched.issubset(set(exempt_labels))
    eff_db = Path(load_config().db_path).expanduser() if db_path is None else db_path
    eff_overrides = overrides_path() if override_file is None else override_file
    eff_machine = (
        machine
        if machine is not None
        else (
            managed_scope[0]
            if managed_scope is not None
            else (getattr(args, "machine", None) or resolve_machine())
        )
    )
    pool_instance = (
        (supervisor_id, managed_scope[0], managed_scope[1])
        if managed_scope is not None
        else None
    )

    charter = getattr(args, "charter", None)
    charter_name = charter.strip() if isinstance(charter, str) and charter.strip() else None
    model = getattr(args, "model", None)
    model_name = model.strip() if isinstance(model, str) and model.strip() else None
    effort = getattr(args, "reasoning_effort", None)
    effort_name = effort.strip() if isinstance(effort, str) and effort.strip() else None
    copilot_args_list: list[str] = []
    if charter_name is not None:
        copilot_args_list += ["--agent", charter_name]
    if model_name is not None:
        copilot_args_list += ["--model", model_name]
    if effort_name is not None:
        copilot_args_list += ["--reasoning-effort", effort_name]
    copilot_args = copilot_args_list or None
    lane_agents = tuple(dict.fromkeys(a for a in ("acp", target_agent, charter_name) if a))
    cli_authority_flag = "--local"
    eff_governance = governance if governance is not None else LoopGovernance()
    # Initialize the full coordinator schema before opening TaskStoreV2 so a
    # supervisor-first cold start on a fresh database creates legacy columns
    # (task_attachments.session_id/machine, tasks.owner_session_id/generation)
    # and enables shared-DB synchronization from the first cycle.
    from ..queue import TaskQueue

    writers = _selected_supervisor_writers(args, eff_db)
    epoch = writers.queue if writers is not None else None
    writer_checkout = partial(writers.checkout, writers.identities()) if writers is not None else None
    if writers is None:
        require_unenrolled_queue(eff_db)
        TaskQueue(eff_db).close()
    start_supervisor = partial(
        create_supervisor_v2,
        db_path=eff_db,
        supervisor_id=supervisor_id,
        repo=canonical_repo,
        target=target_agent,
        machine=eff_machine,
        labels=raw_labels or None,
        max_concurrent=max_concurrent,
        paused=_make_killswitch_predicate(
            supervisor_id,
            override_file=eff_overrides,
            agents=lane_agents,
            instance=pool_instance,
        ),
        task_admission_check=make_task_admission_filter(
            supervisor_id, agents=lane_agents, instance=pool_instance
        ),
        cli_authority_flag=cli_authority_flag,
        governance=eff_governance,
        heartbeat=not bool(getattr(args, "no_heartbeat", False)),
        reconcile_any_target=True,
        allow_retired_cohort=writers is None and _is_explicitly_forced_v2() and not _pool_cohort_env_active(),
        auto_suspend_on_idle=auto_suspend_on_idle,
        idle_suspend_grace_seconds=DEFAULT_IDLE_SUSPEND_GRACE_SECONDS,
        pickup_timeout_seconds=DEFAULT_PICKUP_TIMEOUT_SECONDS,
        review_timeout_seconds=DEFAULT_REVIEW_TIMEOUT_SECONDS,
        max_attempts=max_attempts,
        prompt_builder=lambda task: format_lane_launch_prompt(
            task,
            supervisor_id=supervisor_id,
            cli_authority_flag=cli_authority_flag,
        ),
        workspace_no_pair=bool(getattr(args, "no_pair", False)),
        bridge_copilot_args=copilot_args,
        bridge_model=model_name,
        bridge_effort=effort_name,
        writer_epoch=epoch,
    )
    with writer_checkout() if writer_checkout is not None else contextlib.nullcontext():
        if epoch is not None:
            if not can_run_local_headless_lane_v2(args, repo=repo, db_path=eff_db, managed_scope=managed_scope):
                raise WriterEpochRefused("selected supervisor epoch requires a local headless v2 lane")
            if has_configured_pool_cohort(eff_db, writer_epoch=epoch):
                raise WriterEpochRefused("selected supervisor epoch does not replace configured pool custody")
            if has_retained_legacy_work(
                eff_db, repo=canonical_repo, labels=raw_labels or None, machine=eff_machine, writer_epoch=epoch,
            ):
                raise WriterEpochRefused("selected supervisor epoch cannot take over retained legacy work")
        store, supervisor = start_supervisor()
    print(
        f"agent-dispatch supervise (core_v2): supervisor_id={supervisor_id} "
        f"repo={canonical_repo or '*'} target={target_agent} labels={raw_labels or '*'} "
        f"max_concurrent={max_concurrent} auto_suspend_on_idle={auto_suspend_on_idle}",
        file=sys.stderr,
    )
    try:
        if getattr(args, "once", False):
            with writer_checkout() if writer_checkout is not None else contextlib.nullcontext():
                report = supervisor.run_cycle()
            return int(
                emit(
                    {
                        "mode": "core_v2",
                        "spawned": list(report.dispatched),
                        "resumed_tasks": list(report.resumed_tasks),
                        "auto_suspended": list(report.auto_suspended),
                        "parked_sessions": list(report.parked_sessions),
                        "delivered_steers": list(report.delivered_steers),
                        "cleaned_attachments": list(report.cleaned_attachments),
                        "timed_out_rounds": list(report.timed_out_rounds),
                        "paused": bool(report.paused),
                        "errors": list(report.errors),
                    }
                )
            )

        profile_raw = os.environ.pop("AGENT_DISPATCH_SUPERVISOR_PROFILE", None)
        profile_gen = os.environ.pop("AGENT_DISPATCH_SUPERVISOR_PROFILE_GENERATION", None)
        poll_interval = max(0.5, float(getattr(args, "interval", 5.0) or 5.0))
        if profile_raw:
            from ..supervisor_lane_status import serve_classic

            def _on_classic_cycle(spawned: list[str]) -> None:
                if spawned:
                    print(
                        f"agent-dispatch supervise (core_v2): dispatched {len(spawned)} task(s): "
                        f"{', '.join(spawned)}",
                        file=sys.stderr,
                    )

            serve_classic(
                _ClassicStatusAdapter(supervisor, governance=eff_governance, writer_checkout=writer_checkout),
                poll_interval,
                Path(profile_raw),
                profile_gen,
                _on_classic_cycle,
            )
            return 0

        stop_event = threading.Event()
        saved_handlers = _install_stop_handlers(stop_event)
        try:
            while not stop_event.is_set():
                reports = run_supervisor_v2_loop(
                    supervisor,
                    poll_interval=poll_interval,
                    max_cycles=1,
                    stop_event=stop_event,
                    governance=eff_governance,
                    writer_checkout=writer_checkout,
                )
                if reports:
                    last = reports[-1]
                    if last.dispatched or last.resumed_tasks or last.auto_suspended or last.errors:
                        print(
                            f"agent-dispatch supervise (core_v2): dispatched={len(last.dispatched)} "
                            f"resumed={len(last.resumed_tasks)} suspended={len(last.auto_suspended)} "
                            f"parked={len(last.parked_sessions)} steers={len(last.delivered_steers)} "
                            f"errors={len(last.errors)}",
                            file=sys.stderr,
                        )
                if stop_event.wait(poll_interval):
                    break
        except KeyboardInterrupt:
            pass
        finally:
            _restore_stop_handlers(saved_handlers)
        return 0
    finally:
        store.close()


def _structurally_eligible_for_v2_lane(
    args: argparse.Namespace,
    *,
    environ: dict[str, str] | None = None,
) -> bool:
    if not core_v2_enabled_from_env(environ):
        return False
    if getattr(args, "pool", None):
        return False
    if (getattr(args, "embody_backend", None) or "headless") != "headless":
        return False
    if getattr(args, "cli_label", None) or getattr(args, "script_label", None):
        return False
    if getattr(args, "restricted_worker", None) or getattr(args, "ci_repair_bindings", None):
        return False
    if getattr(args, "evaluator", None):
        return False
    if getattr(args, "wake_filter_command", None) or getattr(args, "idle_nudge_interval", None) is not None:
        return False
    if getattr(args, "reject_label", None) or getattr(args, "label_max_attempts", None):
        return False
    labels = [label for label in (getattr(args, "label", None) or []) if label]
    if len(labels) > 1:
        return False
    return _effective_authority_is_local(args, environ=environ)


@contextlib.contextmanager
def mixed_v2_reconciler(
    args: argparse.Namespace,
    *,
    repo: str | None,
    db_path: Path | None = None,
    override_file: Path | None = None,
    machine: str | None = None,
    managed_scope: tuple[str, str] | None = None,
    environ: dict[str, str] | None = None,
    base_capacity_gate: Callable[[Any], bool] | None = None,
    governance: LoopGovernance | None = None,
) -> Iterator[tuple[Callable[[], CycleReport | None], Callable[[Any], bool] | None]]:
    """Run V2-only reconciliation and combined capacity gating alongside any local fallback lane.

    Decoupled from fresh-launch V2 eligibility (multi-label, ``--evaluator``,
    ``--cli-label``, etc.) so restarting an existing lane with changed options
    still reconciles, resumes, and cleans up retained V2 sessions and workspaces.
    """
    env = os.environ if environ is None else environ
    if not _effective_authority_is_local(args, environ=environ):
        yield (lambda: None), base_capacity_gate
        return
    raw_labels = [label for label in (getattr(args, "label", None) or []) if label]
    raw_reject_labels = [
        label for label in (getattr(args, "reject_label", None) or []) if label
    ]
    canonical_repo = canonicalize_remote(repo) if repo else None
    raw_db = env.get("AGENT_DISPATCH_DB")
    eff_db = (
        db_path
        if db_path is not None
        else (Path(raw_db).expanduser() if raw_db else Path(load_config().db_path).expanduser())
    )
    eff_machine = (
        machine
        if machine is not None
        else (
            managed_scope[0]
            if managed_scope is not None
            else (getattr(args, "machine", None) or resolve_machine())
        )
    )
    supervisor_id = getattr(args, "supervisor_id", None) or _default_supervisor_id(
        canonical_repo, raw_labels, raw_reject_labels
    )
    candidate_scopes: list[list[str] | None] = (
        [[lbl] for lbl in raw_labels] if raw_labels else [None]
    )
    active_scopes = [
        scope
        for scope in candidate_scopes
        if has_retained_v2_work(
            eff_db,
            repo=canonical_repo,
            labels=scope,
            reject_labels=raw_reject_labels or None,
            owner=supervisor_id,
            machine=eff_machine,
        )
    ]
    if not active_scopes:
        yield (lambda: None), base_capacity_gate
        return
    if getattr(args, "wake_filter_command", None) or getattr(args, "idle_nudge_interval", None) is not None:
        raise ValueError(
            "agent-dispatch supervise: --wake-filter-command and --idle-nudge-interval "
            "are not supported while retained V2 work exists in this lane; settle retained "
            "V2 tasks before enabling V1 wake controls."
        )

    exempt_labels = [
        label for label in (getattr(args, "idle_nudge_exempt_label", None) or []) if label
    ]
    exempt_set = set(exempt_labels)
    target_agent = getattr(args, "headless_agent", None) or "task-worker"
    max_concurrent = max(1, int(getattr(args, "max_concurrent", 1) or 1))
    raw_max_attempts = getattr(args, "max_attempts", 3)
    parsed_max_attempts = int(raw_max_attempts) if raw_max_attempts is not None else 3
    max_attempts: int | None = None if parsed_max_attempts <= 0 else parsed_max_attempts
    eff_overrides = overrides_path() if override_file is None else override_file
    pool_instance = (
        (supervisor_id, managed_scope[0], managed_scope[1])
        if managed_scope is not None
        else None
    )
    charter = getattr(args, "charter", None)
    charter_name = charter.strip() if isinstance(charter, str) and charter.strip() else None
    model = getattr(args, "model", None)
    model_name = model.strip() if isinstance(model, str) and model.strip() else None
    effort = getattr(args, "reasoning_effort", None)
    effort_name = effort.strip() if isinstance(effort, str) and effort.strip() else None
    copilot_args_list = []
    if charter_name is not None:
        copilot_args_list += ["--agent", charter_name]
    if model_name is not None:
        copilot_args_list += ["--model", model_name]
    if effort_name is not None:
        copilot_args_list += ["--reasoning-effort", effort_name]
    copilot_args = copilot_args_list or None
    lane_agents = tuple(dict.fromkeys(a for a in ("acp", target_agent, charter_name) if a))
    cli_authority_flag = "--local"
    eff_governance = governance if governance is not None else LoopGovernance()
    heartbeat = not bool(getattr(args, "no_heartbeat", False))

    stores: list[Any] = []
    supervisors: list[Any] = []

    def _lane_active_slots() -> int:
        if not stores:
            return 0
        return int(
            stores[0].count_active_slots(
                owner=None,
                repo=canonical_repo,
                target=None,
                machine=eff_machine,
                labels=raw_labels or None,
                reject_labels=raw_reject_labels or None,
                allow_owner=supervisor_id,
                match_any_label=len(raw_labels) > 1,
            )
        )

    for scope in active_scopes:
        auto_suspend = scope is not None and bool(scope) and set(scope).issubset(exempt_set)
        st, sup = create_supervisor_v2(
            db_path=eff_db,
            supervisor_id=supervisor_id,
            repo=canonical_repo,
            target=target_agent,
            machine=eff_machine,
            labels=scope,
            reject_labels=raw_reject_labels or None,
            max_concurrent=max_concurrent,
            paused=_make_killswitch_predicate(
                supervisor_id,
                override_file=eff_overrides,
                agents=lane_agents,
                instance=pool_instance,
            ),
            task_admission_check=make_task_admission_filter(
                supervisor_id, agents=lane_agents, instance=pool_instance
            ),
            cli_authority_flag=cli_authority_flag,
            governance=eff_governance,
            heartbeat=heartbeat,
            reconcile_any_target=True,
            allow_retired_cohort=(
                _is_explicitly_forced_v2(environ) and not _pool_cohort_env_active(environ)
            ),
            active_slots_fn=_lane_active_slots,
            auto_suspend_on_idle=auto_suspend,
            idle_suspend_grace_seconds=DEFAULT_IDLE_SUSPEND_GRACE_SECONDS,
            pickup_timeout_seconds=DEFAULT_PICKUP_TIMEOUT_SECONDS,
            review_timeout_seconds=DEFAULT_REVIEW_TIMEOUT_SECONDS,
            max_attempts=max_attempts,
            prompt_builder=lambda task: format_lane_launch_prompt(
                task,
                supervisor_id=supervisor_id,
                cli_authority_flag=cli_authority_flag,
            ),
            only_v2_managed=True,
            workspace_no_pair=bool(getattr(args, "no_pair", False)),
            bridge_copilot_args=copilot_args,
            bridge_model=model_name,
            bridge_effort=effort_name,
        )
        stores.append(st)
        supervisors.append(sup)

    def _run_all_cycles() -> CycleReport | None:
        merged = CycleReport()
        for sup in supervisors:
            rep = sup.run_cycle()
            merged.dispatched.extend(rep.dispatched)
            merged.resumed_tasks.extend(rep.resumed_tasks)
            merged.auto_suspended.extend(rep.auto_suspended)
            merged.parked_sessions.extend(rep.parked_sessions)
            merged.delivered_steers.extend(rep.delivered_steers)
            merged.cleaned_attachments.extend(rep.cleaned_attachments)
            merged.requeued_lost_sessions.extend(rep.requeued_lost_sessions)
            merged.expired_leases.extend(rep.expired_leases)
            merged.timed_out_rounds.extend(rep.timed_out_rounds)
            merged.errors.extend(rep.errors)
            if rep.paused:
                merged.paused = True
        return merged

    def _combined_capacity_gate(task: Any) -> bool:
        if base_capacity_gate is not None and not base_capacity_gate(task):
            return False
        return _lane_active_slots() < max_concurrent

    try:
        yield _run_all_cycles, _combined_capacity_gate
    finally:
        for st in stores:
            st.close()
