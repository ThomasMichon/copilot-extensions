"""Native Scheduled Task definitions with the shared mutation admission guard."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .scheduler_retirement import (
    WINDOWS_MUTATION_MARKER, windows_mutation_guard_script, windows_mutation_script,
)
from .windows_task_policy import (
    default_policy_path,
    effective_logon_type,
    expected_principal_logon_type,
)


def windows_registration_script(
    kind: str,
    tasks: Any,
    tier: str,
    snapshot: Any,
    *,
    home: Path | None,
    machine: str | None = None,
) -> str:
    spec = tasks.TIER_SPECS[tier]
    principal_logon = expected_principal_logon_type(
        effective_logon_type(default_policy_path(home))
    )
    # Repetition must be declared on the native constructor, not a CIM property copy.
    schedule = (
        "$trigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).Date.AddMinutes(5)) "
        "-RepetitionInterval (New-TimeSpan -Hours 1) "
        "-RepetitionDuration (New-TimeSpan -Days 3650)"
        if spec.schedule_kind == "hourly"
        else "$trigger = New-ScheduledTaskTrigger -Daily -At "
        + ("'4:00AM'" if kind == "fleet" else "'3:00AM'")
        + " -DaysInterval 1"
    )
    if kind == "self":
        tasks.require_safe_windows_machine_selector(machine)
    arguments = (
        tasks.task_action_arguments(tier, home=home, machine=machine)
        if kind == "self"
        else tasks.task_action_arguments(tier, home=home)
    )
    literal = tasks._ps_literal
    guard = windows_mutation_guard_script(
        kind, tasks, tier, snapshot, home=home,
    )
    return windows_mutation_script(
        kind, tier,
        guard
        + "\n"
        + f"""
$action = New-ScheduledTaskAction `
  -Execute 'conhost.exe' `
  -Argument {literal(arguments)} `
  -WorkingDirectory {literal(tasks.task_working_directory(home))}
{schedule}
$settings = New-ScheduledTaskSettingsSet `
  -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit ([TimeSpan]::Zero) `
  -StartWhenAvailable
$currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal `
  -UserId $currentUser `
  -LogonType {principal_logon} `
  -RunLevel Limited
Write-Output '{WINDOWS_MUTATION_MARKER}'
Register-ScheduledTask `
  -TaskName {literal(spec.task_name)} `
  -TaskPath '\\' `
  -Action $action `
  -Trigger $trigger `
  -Settings $settings `
  -Principal $principal `
  -Force `
  -Description {literal(tasks.task_description(tier))} | Out-Null
Enable-ScheduledTask -TaskName {literal(spec.task_name)} -TaskPath '\\' -ErrorAction Stop | Out-Null
""".strip()
    )
