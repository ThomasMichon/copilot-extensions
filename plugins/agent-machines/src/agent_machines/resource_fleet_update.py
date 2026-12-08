"""Declarative fleet-update resource handler.

Mirrors ``resource_self_update.py`` exactly (see there for the full
apply/dry-run shape); registers a distinct ``fleet-update`` resource type
so a requirement package can opt a machine into the scheduled
``worktree-manager update`` sweep independently of self-update.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import fleet_update as _fleet_update
from .automatic_update_ownership import read_update_ownership
from .resources import (
    ResolvedResource,
    ResourceContext,
    ResourceContribution,
    ResourceFinding,
    ResourceHandler,
    ResourceResult,
    _select_field,
)


class FleetUpdateResourceHandler(ResourceHandler):
    TYPE = "fleet-update"

    def identity(self, decl: dict[str, Any]) -> tuple[str, str]:
        return (self.TYPE, str(decl.get("tier")))

    def display_id(self, decl: dict[str, Any]) -> str:
        return str(decl.get("tier"))

    def applies_on(self, decl: dict[str, Any], plat: str) -> bool:
        # Scheduling is implemented for Windows (Scheduled Tasks) and
        # Linux/WSL (systemd --user timers, see fleet_update_tasks.py); any
        # other platform has no reconciliation backend.
        return super().applies_on(decl, plat) and plat in ("windows", "linux", "wsl")

    def merge(
        self, members: list[ResourceContribution]
    ) -> tuple[dict[str, Any], list[ResourceFinding], list[dict[str, Any]]]:
        findings: list[ResourceFinding] = []
        decisions: list[dict[str, Any]] = []
        ident = self.identity(members[0].declaration)
        state, selected, _, conflict, decision, info = _select_field(
            members,
            ident,
            "state",
            lambda member: str(member.declaration.get("state", "present")),
        )
        if conflict:
            findings.append(
                ResourceFinding(
                    "error",
                    "resource-conflict",
                    f"fleet-update tier '{ident[1]}' is declared both present and "
                    f"absent across packages: "
                    f"{', '.join(sorted(member.owner for member in selected))}.",
                )
            )
        if decision:
            decisions.append(decision)
            assert info is not None
            findings.append(info)
        return {
            "tier": ident[1],
            "state": state,
            "maintenance_safe": any(
                bool(member.declaration.get("maintenance_safe")) for member in members
            ),
        }, findings, decisions

    def apply(
        self, resolved: ResolvedResource, ctx: ResourceContext, dry_run: bool
    ) -> ResourceResult:
        desired_present = str(resolved.desired.get("state", "present")) != "absent"
        ownership = read_update_ownership(ctx.home)
        if desired_present and ownership.blocks_legacy_schedule:
            detail = ownership.detail + "; retire the legacy fleet trigger explicitly"
            return ResourceResult(
                self.TYPE, resolved.id, False, dry_run,
                "error" if ownership.state == "refused" else "blocked",
                detail=detail,
                blocked_reason=detail,
            )
        backend_label = (
            "systemd --user timer" if ctx.platform in ("linux", "wsl") else "Scheduled Task"
        )

        def runner(
            argv: list[str], *, cwd: Path | None = None, timeout: int = 1800,
        ) -> _fleet_update.CommandResult:
            _ = cwd, timeout
            outcome = ctx.runner(argv)
            return _fleet_update.CommandResult(
                argv=list(argv),
                returncode=outcome.returncode,
                stdout=outcome.stdout,
                stderr=outcome.stderr,
            )

        if dry_run:
            task = _fleet_update.query_task_state(resolved.id, runner=runner, home=ctx.home)
            if task.unavailable:
                return ResourceResult(
                    self.TYPE, resolved.id, False, True, "none",
                    detail=f"{backend_label} inspection is unavailable; no action is verified",
                    skipped_reason="scheduler inspection unavailable",
                )
            if task.present and not task.definition_verified:
                action = "refresh" if desired_present else "remove"
                return ResourceResult(
                    self.TYPE, resolved.id, True, True,
                    "install" if desired_present else "uninstall",
                    detail=(
                        f"would {action} the {backend_label} if admitted by lifecycle checks; "
                        "its definition is unverified"
                    ),
                )
            if desired_present and not task.present:
                return ResourceResult(
                    self.TYPE,
                    resolved.id,
                    True,
                    True,
                    "install",
                    detail=f"would register the {backend_label}",
                )
            if desired_present and task.enabled is False:
                return ResourceResult(
                    self.TYPE,
                    resolved.id,
                    True,
                    True,
                    "install",
                    detail=f"would enable the existing {backend_label}",
                )
            if desired_present and not task.matching:
                return ResourceResult(
                    self.TYPE,
                    resolved.id,
                    True,
                    True,
                    "install",
                    detail=f"would refresh the {backend_label} definition",
                )
            if (not desired_present) and task.present:
                return ResourceResult(
                    self.TYPE,
                    resolved.id,
                    True,
                    True,
                    "uninstall",
                    detail=f"would remove the {backend_label}",
                )
            return ResourceResult(
                self.TYPE,
                resolved.id,
                False,
                True,
                "none",
                detail=(
                    f"{backend_label} is already registered"
                    if desired_present
                    else f"{backend_label} is already absent"
                ),
            )

        reconcile = _fleet_update.reconcile_scheduled_task(
            resolved.id,
            desired_present=desired_present,
            runner=runner,
            home=ctx.home,
        )
        if reconcile.status == "blocked":
            return ResourceResult(
                self.TYPE, resolved.id, reconcile.changed, False, "blocked",
                detail=reconcile.detail,
                blocked_reason=reconcile.detail,
                commands=reconcile.commands,
            )
        if reconcile.status == "deferred":
            return ResourceResult(
                self.TYPE,
                resolved.id,
                reconcile.changed,
                False,
                "defer",
                detail=reconcile.detail,
                deferred_reason=reconcile.detail,
                commands=reconcile.commands,
            )
        if reconcile.status == "error":
            return ResourceResult(
                self.TYPE,
                resolved.id,
                reconcile.changed,
                False,
                "error",
                detail=reconcile.detail,
                commands=reconcile.commands,
            )
        return ResourceResult(
            self.TYPE,
            resolved.id,
            reconcile.changed,
            False,
            ("install" if desired_present else "uninstall") if reconcile.changed else "none",
            detail=reconcile.detail,
            commands=reconcile.commands,
        )
