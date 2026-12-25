"""Opted-in fleet-update execution for agent-machines.

``fleet-update run`` executes the declared ``sweep`` tier, explicitly or through
a reconciled Linux timer. Windows tasks still invoke Manager directly.
The existing Manager compatibility executor owns protocol selection and the
single update invocation. This module owns opt-in, tier locking, status and
one aggregate command budget around that execution.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Any

from agent_procutil import no_window_kwargs, spawn_sync_in_kill_on_close_job
from zdd.cutover_lock import CutoverLockedError

from . import fleet_update_tasks as _tasks
from .automatic_update_ownership import read_update_ownership, suite_update_transaction
from .manager_compatibility import run_compatible_manager_update
from .fleet_update_lock import TierLock, _iso_utc, _utc_now
from .fleet_update_state import (
    SWEEP_TIER,
    TIER_SPECS,
    lock_path,
    record_task_config,
    write_status,
)
from .fleet_update_tasks import (
    ScheduledTaskReconcileResult,
    ScheduledTaskSnapshot,
    ScheduledTaskStatus,
)
from .fleet_update_tasks import (
    query_scheduled_task as _query_scheduled_task,
)
from .fleet_update_tasks import (
    reconcile_scheduled_task as _reconcile_scheduled_task,
)
from .fleet_update_tasks import (
    scheduled_task_status as _scheduled_task_status,
)

log = logging.getLogger("agent-machines.fleet-update")

# Conventional shell "command timed out" exit code (matches `timeout(1)` on
# POSIX); used so a timed-out step is distinguishable from a genuine
# subprocess failure in status/log output without inventing a new sentinel.
# Mirrors ``self_update_types.TIMEOUT_RETURNCODE`` -- kept as its own local
# constant rather than a cross-module import, matching this module's existing
# deliberate independence from ``self_update.py`` (see module docstring).
TIMEOUT_RETURNCODE = 124

task_action_arguments = _tasks.task_action_arguments
task_description = _tasks.task_description
task_working_directory = _tasks.task_working_directory


@dataclass
class CommandResult:
    argv: list[str]
    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def output(self) -> str:
        text = "\n".join(
            part.rstrip() for part in (self.stdout, self.stderr) if part and part.strip()
        ).strip()
        return text


@dataclass
class StepResult:
    name: str
    status: str
    detail: str = ""
    command: list[str] | None = None
    path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "status": self.status,
        }
        if self.detail:
            payload["detail"] = self.detail
        if self.command:
            payload["command"] = self.command
        if self.path:
            payload["path"] = self.path
        return payload


@dataclass
class RunResult:
    tier: str
    status: str
    opted_in: bool
    detail: str = ""
    lock_reclaimed: bool = False
    attempted_at: str | None = None
    success_at: str | None = None
    steps: list[StepResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status in {"ok", "noop"}

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "status": self.status,
            "ok": self.ok,
            "opted_in": self.opted_in,
            "detail": self.detail,
            "lock_reclaimed": self.lock_reclaimed,
            "attempted_at": self.attempted_at,
            "success_at": self.success_at,
            "steps": [step.to_dict() for step in self.steps],
        }


def query_scheduled_task(
    tier: str,
    *,
    runner: Callable[..., CommandResult] | None = None,
    home: Path | None = None,
) -> ScheduledTaskSnapshot:
    return _query_scheduled_task(
        tier,
        runner=runner or default_command_runner,
        resolve_binary=shutil_which,
        home=home,
    )


def query_task_state(
    tier: str,
    *,
    runner: Callable[..., CommandResult] | None = None,
    home: Path | None = None,
) -> ScheduledTaskSnapshot:
    """Platform-dispatching query for the declarative resource's dry-run path.

    Unlike ``query_scheduled_task()`` above (always the Windows Scheduled
    Task query -- correct for the Windows-only register/reconcile call sites
    that use it directly), this mirrors ``reconcile_scheduled_task()``'s own
    internal ``sys.platform`` dispatch so a platform-agnostic caller (the
    resource handler's ``apply(dry_run=True)``) gets the systemd --user timer
    state on Linux/WSL instead of unconditionally probing for `pwsh`/
    `Get-ScheduledTask`.
    """
    resolved_runner = runner or default_command_runner
    if sys.platform == "linux":
        return _tasks.query_systemd_timer(
            tier, runner=resolved_runner, resolve_binary=shutil_which, home=home
        )
    return _query_scheduled_task(
        tier, runner=resolved_runner, resolve_binary=shutil_which, home=home
    )


def reconcile_scheduled_task(
    tier: str,
    *,
    desired_present: bool,
    runner: Callable[..., CommandResult] | None = None,
    home: Path | None = None,
) -> ScheduledTaskReconcileResult:
    def reconcile() -> ScheduledTaskReconcileResult:
        return _reconcile_scheduled_task(
            tier,
            desired_present=desired_present,
            runner=runner or default_command_runner,
            resolve_binary=shutil_which,
            record_task_config=record_task_config,
            home=home,
        )

    if not desired_present:
        return reconcile()

    def refusal() -> ScheduledTaskReconcileResult | None:
        ownership = read_update_ownership(home)
        if ownership.blocks_legacy_schedule:
            return ScheduledTaskReconcileResult(
                tier, "present",
                "error" if ownership.state == "refused" else "blocked",
                False, ownership.detail + "; no legacy fleet registration",
            )
        return None

    if blocked := refusal():
        return blocked
    with ExitStack() as stack:
        try:
            # Serialize registration admission with policy changes, not update execution.
            stack.enter_context(suite_update_transaction(home))
        except CutoverLockedError as exc:
            return ScheduledTaskReconcileResult(
                tier, "present", "deferred", False, str(exc),
            )
        except OSError as exc:
            return ScheduledTaskReconcileResult(
                tier, "present", "error", False,
                f"fleet registration admission is unavailable: {exc}",
            )
        return refusal() or reconcile()


def scheduled_task_status(
    tier: str,
    *,
    opted_in: bool,
    runner: Callable[..., CommandResult] | None = None,
    home: Path | None = None,
) -> ScheduledTaskStatus:
    return _scheduled_task_status(
        tier,
        opted_in=opted_in,
        runner=runner or default_command_runner,
        resolve_binary=shutil_which,
        home=home,
    )


def default_command_runner(
    argv: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 1800,
) -> CommandResult:
    # See self_update_types.default_command_runner for why argv[0] is
    # resolved through PATH/PATHEXT before invoking (a `.cmd`/`.bat` binstub
    # shim otherwise raises FileNotFoundError under CreateProcess), and why
    # this spawns through a kill-on-close Job rather than plain
    # `subprocess.run`: on Windows, a `.cmd`/`.bat` binstub commonly re-execs
    # through several process layers (cmd.exe -> pwsh.exe -> python.exe ->
    # further shims); any grandchild left alive after `subprocess.run`'s own
    # timeout kills only the *immediate* child can keep the inherited
    # stdout/stderr pipes open, blocking `communicate()` forever even though
    # the top-level process is already gone. This is the same bug class
    # fixed in `self_update_types.default_command_runner` -- this module
    # stays independent of that one (see module docstring) but shares the
    # same fix.
    resolved = argv
    if argv:
        binary = shutil.which(argv[0])
        if binary:
            resolved = [binary, *argv[1:]]
    process, job_handle = spawn_sync_in_kill_on_close_job(
        resolved,
        cwd=str(cwd) if cwd is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **no_window_kwargs(),
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
        return CommandResult(
            argv=list(argv), returncode=process.returncode, stdout=stdout, stderr=stderr
        )
    except subprocess.TimeoutExpired:
        tree_killed = job_handle is not None
        if job_handle is not None:
            job_handle.close()
        else:
            try:
                process.kill()
            except (ProcessLookupError, OSError):
                log.debug("process already gone after timeout", exc_info=True)
        try:
            stdout, stderr = process.communicate(timeout=30)
        except subprocess.TimeoutExpired as drain_exc:
            log.warning(
                "command still undrained after termination; returning partial "
                "output: %r",
                resolved,
            )
            stdout = drain_exc.output or ""
            stderr = drain_exc.stderr or ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", errors="replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")
        termination = "tree-killed via Job Object" if tree_killed else "killed (no Job assigned)"
        detail = (
            f"command timed out after {timeout}s and was terminated "
            f"({termination}): {resolved!r}"
        )
        return CommandResult(
            argv=list(argv),
            returncode=TIMEOUT_RETURNCODE,
            stdout=stdout,
            stderr="\n".join(part for part in (stderr, detail) if part),
        )
    finally:
        if job_handle is not None:
            job_handle.close()



def run_tier(
    tier: str,
    *,
    opted_in: bool,
    runner: Callable[..., CommandResult] = default_command_runner,
    home: Path | None = None,
) -> RunResult:
    if tier not in TIER_SPECS:
        raise ValueError(f"unknown fleet-update tier: {tier}")
    if not opted_in:
        return RunResult(
            tier=tier,
            status="noop",
            opted_in=False,
            detail=f"tier {tier!r} is not opted in",
        )
    ownership = read_update_ownership(home)
    if refusal := ownership.refusal(automatic=True):
        refusal_status = "error" if ownership.state == "refused" else "deferred"
        return RunResult(
            tier=tier,
            status=refusal_status,
            opted_in=True,
            detail=refusal,
            steps=[StepResult("suite-update-ownership", refusal_status, refusal)],
        )
    deadline = monotonic() + 3600

    def bounded_runner(argv: list[str], *, timeout: int) -> CommandResult:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("fleet-update deadline exhausted before dispatch")
        return runner(argv, timeout=min(timeout, remaining))

    lock = TierLock(tier=tier, home=home)
    acquired, detail = lock.acquire()
    if not acquired:
        return RunResult(
            tier=tier,
            status="deferred",
            opted_in=True,
            detail=detail,
            steps=[
                StepResult(
                    "lock",
                    "deferred",
                    detail,
                    path=str(lock_path(tier, home)),
                )
            ],
        )
    try:
        attempted_at = _iso_utc(_utc_now())
        if attempted_at is None:
            raise RuntimeError("could not encode the attempt timestamp")
        write_status(home, tier, attempt=attempted_at)
        # tier == SWEEP_TIER is the only tier today (see fleet_update_state);
        # the branch is spelled out for symmetry with self_update.run_tier's
        # per-tier shape, so a second tier can be added the same way later.
        if tier == SWEEP_TIER:
            update_result = run_compatible_manager_update(runner=bounded_runner, home=home)
            steps = [
                StepResult(
                    "update",
                    "changed" if update_result.status == "ok" else update_result.status,
                    update_result.detail,
                    command=update_result.command,
                )
            ]
            if update_result.status != "ok":
                return RunResult(
                    tier=tier,
                    status=update_result.status,
                    opted_in=True,
                    detail=update_result.detail,
                    lock_reclaimed=lock.reclaimed,
                    attempted_at=attempted_at,
                    steps=steps,
                )
        else:  # pragma: no cover - no other tier exists yet
            raise ValueError(f"unhandled fleet-update tier: {tier}")
        success_at = _iso_utc(_utc_now())
        status = write_status(home, tier, success=success_at)
        return RunResult(
            tier=tier,
            status="ok",
            opted_in=True,
            detail="completed successfully",
            lock_reclaimed=lock.reclaimed,
            attempted_at=attempted_at,
            success_at=status.last_success,
            steps=steps,
        )
    except Exception as exc:
        # Mirrors self_update.run_tier's own safety net: every anticipated
        # failure above already returns its own error `RunResult`. This is a
        # backstop for anything NOT anticipated, so an unexpected exception
        # here returns a normal `RunResult` instead of propagating past
        # `run_tier` and crashing the whole `fleet-update run` CLI invocation
        # with a raw traceback.
        return RunResult(
            tier=tier,
            status="error",
            opted_in=True,
            detail=f"unexpected error: {exc}",
            lock_reclaimed=lock.reclaimed,
            attempted_at=locals().get("attempted_at"),
            steps=locals().get("steps", []),
        )
    finally:
        lock.release()


def format_result(result: RunResult) -> str:
    lines = [
        f"fleet-update {result.tier}: {result.status}",
    ]
    if result.detail:
        lines.append(f"  {result.detail}")
    if result.lock_reclaimed:
        lines.append("  reclaimed a stale prior lock")
    if result.attempted_at:
        lines.append(f"  last-attempt: {result.attempted_at}")
    if result.success_at:
        lines.append(f"  last-success: {result.success_at}")
    for step in result.steps:
        label = step.name
        suffix = f" ({step.path})" if step.path else ""
        lines.append(f"  - {label}: {step.status}{suffix}")
        if step.detail:
            lines.append(f"      {step.detail}")
        if step.command:
            lines.append(f"      $ {' '.join(step.command)}")
    return "\n".join(lines)


def format_plan_summary(summary: str, observed: dict[str, Any] | None) -> str:
    if not observed:
        return summary
    details = []
    if observed.get("last_attempt"):
        details.append(f"last-attempt={observed['last_attempt']}")
    if observed.get("last_success"):
        details.append(f"last-success={observed['last_success']}")
    if not details:
        return summary
    return f"{summary}; {'; '.join(details)}"


def shutil_which(binary: str) -> str | None:
    return shutil.which(binary)
