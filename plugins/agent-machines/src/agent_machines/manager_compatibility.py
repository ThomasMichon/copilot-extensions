"""Compatible automatic-update execution over the selected Manager observer."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from zdd.cutover_lock import CutoverLockedError

from .automatic_update_ownership import LEGACY_FLEET_TRIGGER, suite_update_transaction
from .manager_capability import (
    ManagerCapability,
    ManagerCapabilityRefused,
    OwnershipChanged,
    ProbeRunner,
    _require_standalone,
    negotiate_manager_capability,
)
from .manager_selection import (
    ManagerGenerationChanged,
    ManagerSelectionRefused,
    require_same_selection,
)
from .self_update_types import TIMEOUT_RETURNCODE, update_was_inhibited


@dataclass(frozen=True)
class ManagerUpdateResult:
    status: str
    detail: str
    mode: str | None = None
    command: list[str] | None = None
    returncode: int | None = None


def _execute(
    observation: ManagerCapability, *, runner: ProbeRunner, home: Path | None,
) -> ManagerUpdateResult:
    _require_standalone(home)
    require_same_selection(observation.selection, home)
    command = [*observation.selection.invocation, "update", "--auto"]
    if observation.mode == "guarded":
        command.extend(["--automatic-trigger", LEGACY_FLEET_TRIGGER])
    try:
        outcome = runner(command, timeout=3600)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        return ManagerUpdateResult(
            "error", f"Manager update outcome unconfirmed: {exc}",
            mode=observation.mode, command=command,
        )
    output = "\n".join(
        part.rstrip() for part in (outcome.stdout, outcome.stderr) if part and part.strip()
    ).strip()
    if outcome.returncode == TIMEOUT_RETURNCODE:
        return ManagerUpdateResult(
            "error", f"Manager update outcome unconfirmed (timeout {outcome.returncode}): {output}",
            mode=observation.mode, command=command, returncode=outcome.returncode,
        )
    status = (
        "ok" if outcome.returncode == 0 else
        "noop" if update_was_inhibited(outcome.returncode, output) else
        "deferred" if outcome.returncode == 5 else "error"
    )
    return ManagerUpdateResult(
        status, f"{observation.mode} Manager exit {outcome.returncode}: "
        f"{output or 'update completed'}",
        mode=observation.mode, command=command, returncode=outcome.returncode,
    )


def run_compatible_manager_update(
    *, runner: ProbeRunner, home: Path | None = None,
) -> ManagerUpdateResult:
    """Execute once after positive negotiation; never retry a failed update."""
    try:
        observation = negotiate_manager_capability(runner=runner, home=home)
        if observation.mode == "guarded":
            return _execute(observation, runner=runner, home=home)
        with suite_update_transaction(home):
            require_same_selection(observation.selection, home)
            current = negotiate_manager_capability(runner=runner, home=home)
            if current != observation:
                raise ManagerGenerationChanged("Manager capability changed before legacy dispatch")
            return _execute(current, runner=runner, home=home)
    except (OwnershipChanged, ManagerGenerationChanged, CutoverLockedError) as exc:
        return ManagerUpdateResult("deferred", f"legacy fleet update deferred: {exc}")
    except (
        ManagerSelectionRefused, ManagerCapabilityRefused,
        OSError, subprocess.SubprocessError, UnicodeError,
    ) as exc:
        return ManagerUpdateResult("error", f"Manager compatibility refused: {exc}")
