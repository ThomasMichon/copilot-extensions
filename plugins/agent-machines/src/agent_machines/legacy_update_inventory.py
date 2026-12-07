"""Read-only evidence about legacy suite-update triggers and active runs."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .legacy_fleet_definitions import classify_fleet_trigger
from .linux_scheduler_preflight import read_linux_scheduler_presence
from .scheduler_retirement import (
    RetirementRefused,
    _inspect_linux_definition_proof,
    live_tier_lock_owner,
    windows_definition_owned,
)


@dataclass(frozen=True)
class LegacyUpdateArtifact:
    kind: str
    identity: str
    present: bool | None
    enabled: bool | None
    in_flight: bool | None
    preflag_trigger: bool | None
    retirement_required: bool
    detail: str
    lock_owner_pid: int | None = None
    execute: str | None = None
    arguments: str | None = None
    inspection_complete: bool = True
    trigger_kind: str | None = None

    @property
    def blocks_adoption(self) -> bool:
        return (
            not self.inspection_complete or self.retirement_required or self.in_flight is not False
        )

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "blocks_adoption": self.blocks_adoption}


def _live_lock_owner(kind: str, home: Path | None) -> int | None:
    return live_tier_lock_owner(kind, "sweep", home)


def inventory_legacy_updates(
    *,
    home: Path | None = None,
    runner: Callable[..., Any] | None = None,
) -> list[LegacyUpdateArtifact]:
    """Never stop, unregister, enable, or rewrite an artifact.

    A self sweep remains useful maintenance, but any active old invocation
    must finish before another updater can safely assume ownership.
    """
    from . import fleet_update, fleet_update_tasks, self_update, self_update_tasks

    artifacts: list[LegacyUpdateArtifact] = []
    for kind, engine, tasks in (
        ("fleet", fleet_update, fleet_update_tasks),
        ("self", self_update, self_update_tasks),
    ):
        resolved_runner = runner or engine.default_command_runner
        identity = tasks.TIER_SPECS["sweep"].task_name
        try:
            lock_pid = _live_lock_owner(kind, home)
            if sys.platform == "linux":
                identity += ".timer"
                observed = read_linux_scheduler_presence(kind, "sweep", home=home)
                present = observed.definition_present or observed.loaded or observed.activation_present
                if observed.loaded or (observed.activation_present and not observed.definition_present):
                    artifacts.append(
                        LegacyUpdateArtifact(
                            kind, identity, present, None,
                            True if lock_pid is not None else None, None,
                            kind == "fleet" and present,
                            (
                                "loaded unit definition/activity is not proved; "
                                "no scheduler artifacts were changed"
                                if observed.loaded else
                                "activation link remains without a stored unit definition; "
                                "no scheduler artifacts were changed"
                            ), lock_pid,
                            inspection_complete=False,
                        )
                    )
                    continue
                present, _, arguments = _inspect_linux_definition_proof(
                    kind, tasks, "sweep", observed.files,
                    directory=observed.directory, home=home,
                )
                observed.verify_files()
                enabled = None if present else False
                in_flight = False
                execute = tasks.task_binstub_path(home)
            elif sys.platform == "win32":
                snapshot = tasks.query_scheduled_task(
                    "sweep",
                    runner=resolved_runner,
                    resolve_binary=engine.shutil_which,
                    home=home,
                )
                present = snapshot.present
                if present and type(snapshot.enabled) is not bool:
                    raise RetirementRefused("legacy task enablement cannot be verified")
                if present and not windows_definition_owned(
                    kind,
                    tasks,
                    snapshot,
                    "sweep",
                    home=home,
                    expected_user=snapshot.observed_user,
                ):
                    raise RetirementRefused("same-name task ownership cannot be verified")
                if present and (snapshot.state or "").casefold() not in {
                    "running",
                    "ready",
                    "disabled",
                    "queued",
                }:
                    raise RuntimeError("legacy task activity could not be verified")
                in_flight = (
                    False
                    if not present
                    else None
                    if snapshot.state is None
                    else snapshot.state.casefold() in {"running", "queued"}
                )
                arguments = snapshot.arguments or ""
                enabled, execute = snapshot.enabled, snapshot.execute
            else:
                raise RuntimeError("legacy scheduler inspection is unsupported on this platform")
            trigger = (
                classify_fleet_trigger(
                    tasks,
                    arguments,
                    home=home,
                    windows=sys.platform == "win32",
                )
                if kind == "fleet" and present
                else None
            )
            preflag = trigger == "direct-manager-preflag" if trigger is not None else None
            in_flight = in_flight or lock_pid is not None
            retirement = kind == "fleet" and present
            detail = (
                "legacy fleet trigger requires explicit retirement; no artifacts were changed"
                if retirement
                else "no legacy fleet trigger retirement required"
            )
            if in_flight:
                detail += "; active update must finish before ownership handover"
            artifacts.append(
                LegacyUpdateArtifact(
                    kind,
                    identity,
                    present,
                    enabled,
                    in_flight,
                    preflag,
                    retirement,
                    detail,
                    lock_pid,
                    execute,
                    arguments,
                    trigger_kind=trigger,
                )
            )
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            artifacts.append(
                LegacyUpdateArtifact(
                    kind,
                    identity,
                    None,
                    None,
                    None,
                    None,
                    True,
                    f"legacy update inventory refused: {exc}",
                    inspection_complete=False,
                )
            )
    return artifacts
