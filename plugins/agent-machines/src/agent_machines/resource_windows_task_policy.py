"""Declarative per-machine Windows Scheduled Task logon-type resource handler.

Declares the host's opted-in Windows Scheduled Task ``LogonType`` preference
(``interactive`` default, ``s4u`` advanced opt-in) inside an ``agent-machines``
requirement package::

    resources:
      - type: windows-task-policy
        logon_type: s4u
        platforms: [windows]

Converges the per-machine selector file
``~/.copilot-extensions/windows-task-policy.json`` (non-elevated) and audits
currently registered suite Scheduled Tasks for ``LogonType`` drift so operators
see an exact alignment summary before approving a one-time elevated pass.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .resources import (
    ResolvedResource,
    ResourceContext,
    ResourceContribution,
    ResourceFinding,
    ResourceHandler,
    ResourceResult,
    _select_field,
)
from .windows_task_policy import (
    SUITE_WINDOWS_TASKS,
    WindowsTaskPolicyError,
    default_policy_path,
    expected_principal_logon_type,
    find_mismatched_tasks,
    is_vault_task,
    query_windows_task_logon_types,
    read_windows_task_policy,
    validate_logon_type,
    write_windows_task_policy,
)


class WindowsTaskPolicyResourceHandler(ResourceHandler):
    """Singleton per-machine Windows Scheduled Task ``LogonType`` resource."""

    TYPE = "windows-task-policy"

    def identity(self, decl: dict[str, Any]) -> tuple[str]:
        return (self.TYPE,)

    def display_id(self, decl: dict[str, Any]) -> str:
        return self.TYPE

    def applies_on(self, decl: dict[str, Any], plat: str) -> bool:
        return super().applies_on(decl, plat) and plat == "windows"

    def merge(
        self, members: list[ResourceContribution]
    ) -> tuple[dict[str, Any], list[ResourceFinding], list[dict[str, Any]]]:
        findings: list[ResourceFinding] = []
        decisions: list[dict[str, Any]] = []
        ident = self.identity(members[0].declaration)

        logon_type, selected, _, conflict, decision, info = _select_field(
            members,
            ident,
            "logon_type",
            lambda member: str(member.declaration.get("logon_type", "")).strip().lower(),
            include=lambda member: member.declaration.get("logon_type") is not None,
        )
        if conflict:
            values = sorted(
                {str(member.declaration.get("logon_type")).strip().lower() for member in selected}
            )
            findings.append(
                ResourceFinding(
                    "error",
                    "resource-conflict",
                    f"windows-task-policy 'logon_type' has conflicting values {values} "
                    f"across packages: {', '.join(sorted(member.owner for member in selected))}.",
                )
            )
        if decision:
            decisions.append(decision)
            if info is not None:
                findings.append(info)

        policy_path = next(
            (
                str(member.declaration["policy_path"])
                for member in members
                if member.declaration.get("policy_path")
            ),
            None,
        )
        audit_tasks = any(
            member.declaration.get("audit_tasks", True) is not False for member in members
        )

        desired = {
            "logon_type": logon_type,
            "policy_path": policy_path,
            "audit_tasks": audit_tasks,
            "maintenance_safe": any(bool(m.declaration.get("maintenance_safe")) for m in members),
        }
        return desired, findings, decisions

    def apply(
        self, resolved: ResolvedResource, ctx: ResourceContext, dry_run: bool
    ) -> ResourceResult:
        desired_raw = resolved.desired.get("logon_type")
        try:
            desired_logon = validate_logon_type(desired_raw)
        except WindowsTaskPolicyError as exc:
            return ResourceResult(
                self.TYPE, resolved.id, False, dry_run, "error", detail=str(exc)
            )

        override = resolved.desired.get("policy_path")
        target = Path(override) if override else default_policy_path(ctx.home)

        try:
            current = read_windows_task_policy(target)
        except WindowsTaskPolicyError as exc:
            return ResourceResult(
                self.TYPE, resolved.id, False, dry_run, "error", detail=str(exc)
            )

        details: list[str] = []
        changed = False
        if current == desired_logon:
            details.append(f"policy file {target} already set to logon_type={desired_logon}")
        elif dry_run:
            changed = True
            prior = current if current is not None else "<absent/default:interactive>"
            details.append(
                f"would set {target} logon_type={desired_logon} (was {prior})"
            )
        else:
            try:
                write_windows_task_policy(desired_logon, target)
            except (OSError, WindowsTaskPolicyError) as exc:
                return ResourceResult(
                    self.TYPE, resolved.id, False, dry_run, "error", detail=str(exc)
                )
            changed = True
            prior = current if current is not None else "<absent/default:interactive>"
            details.append(f"set {target} logon_type={desired_logon} (was {prior})")

        if resolved.desired.get("audit_tasks", True):
            observations = query_windows_task_logon_types(
                ctx.runner, task_names=SUITE_WINDOWS_TASKS
            )
            if observations is None:
                details.append("scheduled-task audit unavailable")
            else:
                mismatched = find_mismatched_tasks(observations, desired_logon)
                vault_drift = [obs.name for obs in mismatched if is_vault_task(obs.name)]
                if vault_drift:
                    details.append(
                        "Vault task alignment pending (limited interactive principal required): "
                        + ", ".join(vault_drift)
                    )
                general_drift = [obs for obs in mismatched if not is_vault_task(obs.name)]
                if general_drift:
                    expected = expected_principal_logon_type(desired_logon)
                    summary = ", ".join(
                        f"{obs.name} ({obs.logon_type or 'unknown'} -> {expected})"
                        for obs in general_drift
                    )
                    hint = (
                        "one-time elevated re-registration required for S4U transition"
                        if desired_logon == "s4u"
                        else "re-registration required to align LogonType"
                    )
                    details.append(f"task alignment pending ({hint}): {summary}")
                elif not mismatched and observations and any(is_vault_task(obs.name) for obs in observations):
                    details.append(f"all {len(observations)} observed suite task(s) match their applicable principals")
                elif not mismatched and observations:
                    details.append(
                        f"all {len(observations)} observed suite task(s) match "
                        f"{expected_principal_logon_type(desired_logon)}"
                    )

        return ResourceResult(
            self.TYPE,
            resolved.id,
            changed,
            dry_run,
            "write" if changed else "none",
            detail="; ".join(details),
        )
