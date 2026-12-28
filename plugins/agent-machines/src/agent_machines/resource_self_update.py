"""Declarative self-update resource handler."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import self_update as _self_update
from . import self_update_tasks as _self_update_tasks
from .scheduler_retirement import windows_definition_owned
from .self_update_types import CommandResult
from .resources import (
    ResolvedResource,
    ResourceContext,
    ResourceContribution,
    ResourceFinding,
    ResourceHandler,
    ResourceResult,
    _select_field,
)


class SelfUpdateResourceHandler(ResourceHandler):
    TYPE = "self-update"

    def identity(self, decl: dict[str, Any]) -> tuple[str, str]:
        return (self.TYPE, str(decl.get("tier")))

    def display_id(self, decl: dict[str, Any]) -> str:
        return str(decl.get("tier"))

    def applies_on(self, decl: dict[str, Any], plat: str) -> bool:
        # Scheduling is implemented for Windows (Scheduled Tasks) and
        # Linux/WSL (systemd --user timers, see self_update_tasks.py); any
        # other platform has no reconciliation backend, so the resource
        # never resolves there rather than silently opting a package in
        # that can never actually register anything.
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
                    f"self-update tier '{ident[1]}' is declared both present and "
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
        # Dry-run detail text must name the backend actually in play: Windows
        # uses Scheduled Tasks, Linux/WSL uses a systemd --user timer (review
        # finding -- these details previously hard-coded "Scheduled Task"
        # even when query_task_state() had already switched to the systemd
        # backend for this platform).
        backend_label = (
            "systemd --user timer" if ctx.platform in ("linux", "wsl") else "Scheduled Task"
        )

        def runner(
            argv: list[str], *, cwd: Path | None = None, timeout: int = 1800,
        ) -> CommandResult:
            _ = cwd, timeout
            outcome = ctx.runner(argv)
            return CommandResult(
                argv=list(argv),
                returncode=outcome.returncode,
                stdout=outcome.stdout,
                stderr=outcome.stderr,
            )

        if dry_run:
            if (
                desired_present
                and ctx.platform == "windows"
                and not _self_update_tasks.is_safe_windows_machine_selector(ctx.machine)
            ):
                detail = (
                    f"machine selector {ctx.machine!r} contains characters that cannot be "
                    "passed safely as a literal Windows Scheduled Task cmd.exe argument"
                )
                return ResourceResult(
                    self.TYPE,
                    resolved.id,
                    False,
                    True,
                    "blocked",
                    detail=detail,
                    blocked_reason=detail,
                )
            task = _self_update.query_task_state(
                resolved.id, runner=runner, home=ctx.home, machine=ctx.machine,
            )
            if task.unavailable:
                return ResourceResult(
                    self.TYPE,
                    resolved.id,
                    False,
                    True,
                    "none",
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
            if desired_present and task.matching and task.enabled is False:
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
                if ctx.platform == "windows":
                    if not windows_definition_owned(
                        "self",
                        _self_update_tasks,
                        task,
                        resolved.id,
                        home=ctx.home,
                        machine=ctx.machine,
                        expected_user=task.observed_user,
                        allow_unscoped=True,
                    ):
                        detail = (
                            f"existing {backend_label} does not match an owned definition for this "
                            "machine and would be preserved"
                        )
                        return ResourceResult(
                            self.TYPE,
                            resolved.id,
                            False,
                            True,
                            "blocked",
                            detail=detail,
                            blocked_reason=detail,
                        )
                    if task.state in ("Running", "Queued"):
                        detail = (
                            f"{backend_label} is {task.state}; removal would be deferred until "
                            "the active run finishes"
                        )
                        return ResourceResult(
                            self.TYPE,
                            resolved.id,
                            False,
                            True,
                            "defer",
                            detail=detail,
                            deferred_reason=detail,
                        )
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

        reconcile = _self_update.reconcile_scheduled_task(
            resolved.id,
            desired_present=desired_present,
            runner=runner,
            home=ctx.home,
            machine=ctx.machine,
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
