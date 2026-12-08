"""Serialize the self-sweep's suite phase with Manager update and enrollment."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
import subprocess

from zdd.cutover_lock import CutoverLockedError

from .automatic_update_ownership import read_update_ownership, suite_update_transaction
from .self_update_types import CommandResult, StepResult, update_was_inhibited


@dataclass
class SuiteUpdateResult:
    status: str = "ok"
    detail: str = ""
    steps: list[StepResult] = field(default_factory=list)
    blocks_restore: bool = False


def run_suite_updates(
    repo_names: list[str],
    *,
    runner: Callable[..., CommandResult],
    home: Path | None = None,
) -> SuiteUpdateResult:
    update_attempted = False
    steps: list[StepResult] = []
    try:
        # Read policy under the same transaction enrollment uses, even if absent.
        with suite_update_transaction(home):
            ownership = read_update_ownership(home)
            if ownership.state == "refused" or ownership.hands_off_suite:
                refused = ownership.state == "refused"
                return SuiteUpdateResult(
                    status="error" if refused else "ok",
                    detail=ownership.detail,
                    steps=[StepResult(
                        "suite-update-ownership",
                        "error" if refused else "skipped",
                        ownership.detail + "; repository and machine maintenance remain enabled",
                        path=str(ownership.path),
                    )],
                )
            for repo_name in sorted(set(repo_names)):
                update_attempted = True
                command = runner(
                    ["agent-worktrees", "-p", repo_name, "update", "--auto", "--no-manager"],
                    timeout=3600,
                )
                inhibited = update_was_inhibited(command.returncode, command.output)
                steps.append(StepResult(
                    f"update:{repo_name}",
                    "noop" if inhibited else "changed" if command.returncode == 0 else "error",
                    command.output or "updated plugin payloads and runtimes",
                    command=command.argv,
                ))
                if command.returncode != 0:
                    return SuiteUpdateResult(
                        status="noop" if inhibited else "error",
                        detail=command.output or "agent-worktrees update failed",
                        steps=steps, blocks_restore=True,
                    )
            return SuiteUpdateResult(steps=steps)
    except CutoverLockedError as exc:
        return SuiteUpdateResult(
            status="deferred",
            detail=f"suite update transaction is held: {exc}",
            steps=[*steps, StepResult("suite-update-ownership", "deferred", str(exc))],
            blocks_restore=update_attempted,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return SuiteUpdateResult(
            status="error", detail=f"suite update refused: {exc}",
            steps=[*steps, StepResult("suite-update", "error", str(exc))],
            blocks_restore=update_attempted,
        )
