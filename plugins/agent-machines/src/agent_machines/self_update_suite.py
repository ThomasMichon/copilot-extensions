"""Leave suite effects with the selected Engine and keep maintenance independent."""

from __future__ import annotations

import subprocess
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from time import monotonic

from agent_procutil.owned_process import OwnedCleanupError

from . import runtime_repair
from .automatic_update_ownership import read_update_ownership
from .self_update_types import CommandResult, StepResult, TIMEOUT_RETURNCODE, update_was_inhibited


@dataclass
class SuiteUpdateResult:
    status: str = "ok"
    detail: str = ""
    steps: list[StepResult] = field(default_factory=list)
    blocks_restore: bool = False


def run_selected_automatic_update(
    argv: list[str], *, cwd: Path | None, timeout: int,
) -> CommandResult:
    """Qualify the actual receiver; never trial an effectful compatibility form."""
    attempted = False
    deadline = monotonic() + timeout

    def remaining() -> int:
        seconds = int(deadline - monotonic())
        if seconds < 1:
            raise subprocess.TimeoutExpired(argv, timeout)
        return seconds

    try:
        remaining()
        selected = runtime_repair.select_engine(Path.home())
        run = partial(runtime_repair.run_command, cwd=cwd)
        project = argv[2] if len(argv) > 2 and argv[1] in {"-p", "--project"} else None
        runtime_repair.qualify_engine(
            selected, runner=run, timeout=min(60, remaining()), project=project,
        )
        command = [*selected.prefix, *argv[1:]]
        execution_timeout = remaining()
        attempted = True
        result = run(
            command, timeout=execution_timeout, environment=selected.environment,
        )
        return CommandResult(
            list(argv), result.returncode, result.stdout, result.stderr,
            dispatch_attempted=True,
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        runtime_repair.settle_transport_cleanup(error)
        stdout, stderr = "", ""
        if isinstance(error, subprocess.TimeoutExpired):
            stdout = (
                error.output.decode("utf-8", errors="replace")
                if isinstance(error.output, bytes) else error.output or ""
            )
            stderr = (
                error.stderr.decode("utf-8", errors="replace")
                if isinstance(error.stderr, bytes) else error.stderr or ""
            )
        diagnostic = (
            f"automatic suite update {'outcome unconfirmed' if attempted else 'refused before dispatch'}: "
            f"{error}"
        )
        return CommandResult(
            list(argv), TIMEOUT_RETURNCODE if isinstance(error, subprocess.TimeoutExpired) else 1,
            stdout=stdout, stderr="\n".join(part for part in (stderr, diagnostic) if part),
            dispatch_attempted=attempted,
        )


def run_suite_updates(
    repo_names: list[str], *, runner: Callable[..., CommandResult], home: Path | None = None,
) -> SuiteUpdateResult:
    """Observe optional ownership without claiming caller-held execution custody."""
    attempted = False
    steps: list[StepResult] = []
    try:
        cell = bool(os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "").strip())
        ownership = (
            read_update_ownership(home)
            if not cell or os.environ.get("WORKTREE_MANAGER_ROOT") else None
        )
        if ownership is not None and (ownership.state == "refused" or ownership.hands_off_suite):
            refused = ownership.state == "refused"
            return SuiteUpdateResult(
                status="error" if refused else "ok", detail=ownership.detail,
                steps=[StepResult(
                    "suite-update-ownership", "error" if refused else "skipped",
                    ownership.detail + "; repository and machine maintenance remain enabled",
                    path=str(ownership.path),
                )],
            )
        if not repo_names:
            return SuiteUpdateResult(steps=[StepResult(
                "suite-update", "skipped",
                "no repository update target in this maintenance selection",
            )])
        for repo_name in sorted(set(repo_names)):
            attempted = True
            result = runner(
                ["agent-worktrees", "-p", repo_name, "update", "--auto", "--no-manager"],
                timeout=3600,
            )
            inhibited = update_was_inhibited(result.returncode, result.output)
            steps.append(StepResult(
                f"update:{repo_name}",
                "noop" if inhibited else "changed" if result.returncode == 0 else "error",
                result.output or "updated plugin payloads and runtimes",
                command=result.argv,
            ))
            if result.returncode:
                return SuiteUpdateResult(
                    status="noop" if inhibited else "error",
                    detail=result.output or "agent-worktrees update failed",
                    steps=steps, blocks_restore=result.dispatch_attempted is not False,
                )
        return SuiteUpdateResult(steps=steps)
    except OwnedCleanupError:
        raise
    except Exception as error:
        runtime_repair.settle_transport_cleanup(error)
        return SuiteUpdateResult(
            status="error", detail=f"suite update refused: {error}",
            steps=[*steps, StepResult("suite-update", "error", str(error))],
            blocks_restore=attempted,
        )
