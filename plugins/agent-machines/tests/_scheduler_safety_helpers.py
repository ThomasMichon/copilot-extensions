"""Explicit scheduler fixtures, without live service or task operations."""

from __future__ import annotations

import json
from pathlib import Path
from types import ModuleType


def powershell_task_provider(
    tasks: ModuleType,
    home: Path,
    *,
    tier: str = "sweep",
    case: str = "valid",
    trigger_type: str = "daily",
    days_interval: int = 1,
    repetition_interval: str | None = None,
) -> str:
    payload = {
        "execute": "conhost.exe",
        "arguments": tasks.task_action_arguments(tier, home=home),
        "working_directory": tasks.task_working_directory(home),
        "description": tasks.task_description(tier),
        "task_path": "\\Foreign\\" if case == "foreign_path" else "\\",
    }
    trigger_name = {
        "daily": "MSFT_TaskDailyTrigger",
        "time": "MSFT_TaskTimeTrigger",
        "event": "MSFT_TaskEventTrigger",
    }[trigger_type]
    interval = "$null" if repetition_interval is None else tasks._ps_literal(repetition_interval)
    return f"""
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$fixture = ConvertFrom-Json {tasks._ps_literal(json.dumps(payload))}
$scenario = '{case}'
function Get-ScheduledTask {{
  [CmdletBinding()]
  param([string]$TaskName)
  [Console]::Error.WriteLine('queried=' + $TaskName)
  if ($scenario -in @('absent', 'denied', 'unrelated_not_found')) {{
    $id = 'CmdletizationQuery_NotFound_TaskName'
    $category = [System.Management.Automation.ErrorCategory]::ObjectNotFound
    if ($scenario -eq 'denied') {{
      $id = 'ControlledAccessDenied'
      $category = [System.Management.Automation.ErrorCategory]::PermissionDenied
    }} elseif ($scenario -eq 'unrelated_not_found') {{
      $id = 'CmdletizationQuery_NotFound_TaskPath'
    }}
    $record = [System.Management.Automation.ErrorRecord]::new(
      [Exception]::new('controlled task-query failure'), $id, $category, $TaskName)
    $PSCmdlet.ThrowTerminatingError($record)
  }}
  $action = [pscustomobject]@{{
    Execute = $fixture.execute
    Arguments = $fixture.arguments
    WorkingDirectory = $fixture.working_directory
  }}
  $trigger = [pscustomobject]@{{
    DaysInterval = {days_interval}
    Repetition = [pscustomobject]@{{ Interval = {interval} }}
  }}
  $trigger.PSObject.TypeNames.Insert(
    0, 'Microsoft.Management.Infrastructure.CimInstance#{trigger_name}')
  $actions, $triggers = @($action), @($trigger)
  if ($scenario -eq 'empty_actions') {{ $actions = @() }}
  if ($scenario -eq 'empty_triggers') {{ $triggers = @() }}
  if ($scenario -eq 'multiple_actions') {{ $actions = @($action, $action) }}
  if ($scenario -eq 'multiple_triggers') {{ $triggers = @($trigger, $trigger) }}
  if ($scenario -eq 'null_actions') {{ $actions = $null }}
  if ($scenario -eq 'null_triggers') {{ $triggers = $null }}
  $task = [pscustomobject]@{{
    TaskName = {tasks._ps_literal(tasks.TIER_SPECS[tier].task_name)}
    TaskPath = $fixture.task_path
    Actions = $actions
    Triggers = $triggers
    Settings = [pscustomobject]@{{ Enabled = $true }}
    Principal = [pscustomobject]@{{ RunLevel = 'Limited'; LogonType = 'Interactive' }}
    State = 'Ready'
    Description = $fixture.description
  }}
  if ($scenario -eq 'ambiguous') {{ return @($task, $task) }}
  return $task
}}
"""


def unit_properties(
    unit: str,
    directory: Path,
    *,
    active: str | None = None,
    load: str = "loaded",
    job: int = 0,
    pid: int = 0,
    drop_ins: str = "",
    sub: str | None = None,
) -> str:
    timer = unit.endswith(".timer")
    state = active or ("active" if timer else "inactive")
    if load == "not-found":
        state = active or "inactive"
    properties = {
        "LoadState": load,
        "ActiveState": state,
        "SubState": sub or ("waiting" if timer and state == "active" else "dead"),
        "Job": str(job),
        "FragmentPath": str(directory / unit) if load == "loaded" else "",
        "DropInPaths": drop_ins,
    }
    if not timer:
        properties["MainPID"] = str(pid)
    return "\n".join(f"{key}={value}" for key, value in properties.items()) + "\n"


def fixture_unit_properties(unit: str, directory: Path) -> str:
    return unit_properties(
        unit,
        directory,
        load="loaded" if (directory / unit).is_file() else "not-found",
    )
