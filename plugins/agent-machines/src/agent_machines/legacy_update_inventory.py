"""Read-only legacy scheduler evidence; never a handover or installation lease."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
import sys
from typing import Any

from . import fleet_update_tasks, self_update_tasks
from .legacy_fleet_definitions import classify_fleet_trigger
from .linux_scheduler_preflight import read_linux_scheduler_presence
from .scheduler_retirement import (
    _inspect_linux_definition_proof,
    live_tier_lock_owner,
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
            not self.inspection_complete or self.present is None
            or self.retirement_required or self.in_flight is not False
        )

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "blocks_adoption": self.blocks_adoption}


def inventory_legacy_updates(
    *, home: Path | None = None, external_handoff: bool = False,
) -> list[LegacyUpdateArtifact]:
    """Observe both sweep paths without loading units or resolving packages.

    Only external handoff can use an independently verified loaded self-sweep.
    Windows remains unqualified for this scheduler observation.
    """
    artifacts: list[LegacyUpdateArtifact] = []
    for kind, tasks in (("fleet", fleet_update_tasks), ("self", self_update_tasks)):
        identity = tasks.TIER_SPECS["sweep"].task_name
        lock_pid = None
        try:
            if sys.platform != "linux":
                raise RuntimeError(
                    "legacy scheduler inventory is not qualified on this platform"
                )
            identity += ".timer"
            lock_pid = lock_pid or live_tier_lock_owner(kind, "sweep", home)
            observed = read_linux_scheduler_presence(
                kind, "sweep", home=home, legacy_inventory=True,
            )
            present = observed.definition_present or observed.loaded or observed.activation_present
            if (
                kind == "self" and external_handoff
                and (observed.loaded or observed.definition_present)
            ):
                from .linux_sweep_handoff import retained_self_sweep_body

                body = retained_self_sweep_body(observed, home if home is not None else Path.home())
                lock_pid = live_tier_lock_owner(kind, "sweep", home)
                artifacts.append(LegacyUpdateArtifact(
                    kind, identity, True, None, lock_pid is not None, None, False,
                    "guarded self-sweep remains registered; no artifacts were changed",
                    lock_pid, arguments=body,
                ))
                continue
            if observed.loaded or (observed.activation_present and not observed.definition_present):
                observed.verify_files()
                artifacts.append(LegacyUpdateArtifact(
                    kind, identity, present, None,
                    True if lock_pid is not None else None, None,
                    kind == "fleet" and present,
                    (
                        "loaded unit definition/activity is not proved; no artifacts were changed"
                        if observed.loaded else
                        "activation link remains without a stored unit definition; "
                        "no artifacts were changed"
                    ),
                    lock_pid, inspection_complete=False,
                ))
                continue
            present, _, body = _inspect_linux_definition_proof(
                kind, tasks, "sweep", observed.files,
                directory=observed.directory, home=home,
            )
            observed.verify_files()
            trigger = (
                classify_fleet_trigger(tasks, body, home=home, windows=False)
                if kind == "fleet" and present else None
            )
            retirement = kind == "fleet" and present
            detail = (
                "legacy fleet trigger requires explicit retirement; no artifacts were changed"
                if retirement else "no legacy fleet trigger retirement required"
            )
            if lock_pid is not None:
                detail += "; recorded live process must finish before ownership handover"
            artifacts.append(LegacyUpdateArtifact(
                kind, identity, present, None if present else False,
                lock_pid is not None,
                trigger == "direct-manager-preflag" if trigger is not None else None,
                retirement, detail, lock_pid,
                arguments=body if present else None, trigger_kind=trigger,
            ))
        except (OSError, ValueError, RuntimeError) as exc:
            artifacts.append(LegacyUpdateArtifact(
                kind, identity, None, None,
                True if lock_pid is not None else None, None, True,
                f"legacy update inventory refused: {exc}",
                lock_pid, inspection_complete=False,
            ))
    return artifacts
