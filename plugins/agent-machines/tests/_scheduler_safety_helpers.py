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
    repetition_duration: str | None = None,
    user_id: str | None = r"EXAMPLE\User",
    start_boundary: str | None = None,
    end_boundary: str | None = None,
    random_delay: str | None = None,
    execution_time_limit: str | None = "PT0S",
    disallow_start_if_on_batteries: bool | None = False,
    stop_if_going_on_batteries: bool | None = False,
    start_when_available: bool | None = True,
    strict_mode: bool = True,
    returned_name: object = None,
    omit_task_name: bool = False,
) -> str:
    payload = {
        "execute": "conhost.exe",
        "arguments": tasks.task_action_arguments(tier, home=home),
        "working_directory": tasks.task_working_directory(home),
        "description": tasks.task_description(tier),
        "task_path": "\\Foreign\\" if case == "foreign_path" else "\\",
        "execution_time_limit": execution_time_limit,
        "disallow_start_if_on_batteries": disallow_start_if_on_batteries,
        "stop_if_going_on_batteries": stop_if_going_on_batteries,
        "start_when_available": start_when_available,
    }
    trigger_name = {
        "daily": "MSFT_TaskDailyTrigger",
        "time": "MSFT_TaskTimeTrigger",
        "event": "MSFT_TaskEventTrigger",
    }[trigger_type]
    interval = "$null" if repetition_interval is None else tasks._ps_literal(repetition_interval)
    duration = "$null" if repetition_duration is None else tasks._ps_literal(repetition_duration)
    principal_user = "$null" if user_id is None else tasks._ps_literal(user_id)
    boundary = "$null" if start_boundary is None else tasks._ps_literal(start_boundary)
    expiry = "$null" if end_boundary is None else tasks._ps_literal(end_boundary)
    delay = "$null" if random_delay is None else tasks._ps_literal(random_delay)
    strict = "Set-StrictMode -Version Latest" if strict_mode else "Set-StrictMode -Off"
    name = "$TaskName" if returned_name is None else (
        f"(ConvertFrom-Json {tasks._ps_literal(json.dumps(returned_name))})"
    )
    return f"""
{strict}
$ErrorActionPreference = 'Stop'
$fixture = ConvertFrom-Json {tasks._ps_literal(json.dumps(payload))}
$scenario = '{case}'
function Get-ScheduledTask {{
  [CmdletBinding()]
  param([string]$TaskName, [string]$TaskPath)
  if ($PSBoundParameters.ContainsKey('TaskPath') -and $TaskPath -cne '\\') {{
    throw 'unexpected task folder'
  }}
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
    StartBoundary = {boundary}
    EndBoundary = {expiry}
    RandomDelay = {delay}
    Repetition = [pscustomobject]@{{ Interval = {interval}; Duration = {duration} }}
  }}
  $trigger.PSObject.TypeNames.Insert(
    0, 'Microsoft.Management.Infrastructure.CimInstance#{trigger_name}')
  if ($scenario -eq 'missing_delay') {{ $trigger.PSObject.Properties.Remove('RandomDelay') }}
  if ($scenario -eq 'missing_end') {{ $trigger.PSObject.Properties.Remove('EndBoundary') }}
  if ($scenario -eq 'missing_repetition') {{ $trigger.PSObject.Properties.Remove('Repetition') }}
  if ($scenario -eq 'null_repetition') {{ $trigger.Repetition = $null }}
  if ($scenario -eq 'missing_interval') {{ $trigger.Repetition.PSObject.Properties.Remove('Interval') }}
  if ($scenario -eq 'missing_duration') {{ $trigger.Repetition.PSObject.Properties.Remove('Duration') }}
  $actions, $triggers = @($action), @($trigger)
  if ($scenario -eq 'empty_actions') {{ $actions = @() }}
  if ($scenario -eq 'empty_triggers') {{ $triggers = @() }}
  if ($scenario -eq 'multiple_actions') {{ $actions = @($action, $action) }}
  if ($scenario -eq 'multiple_triggers') {{ $triggers = @($trigger, $trigger) }}
  if ($scenario -eq 'null_actions') {{ $actions = $null }}
  if ($scenario -eq 'null_triggers') {{ $triggers = $null }}
  $task = [pscustomobject]@{{
    TaskName = {name}
    TaskPath = $fixture.task_path
    Actions = $actions
    Triggers = $triggers
    Settings = [pscustomobject]@{{
      Enabled = $true
      ExecutionTimeLimit = $fixture.execution_time_limit
      DisallowStartIfOnBatteries = $fixture.disallow_start_if_on_batteries
      StopIfGoingOnBatteries = $fixture.stop_if_going_on_batteries
      StartWhenAvailable = $fixture.start_when_available
    }}
    Principal = [pscustomobject]@{{
      RunLevel = 'Limited'; LogonType = 'Interactive'; UserId = {principal_user}
    }}
    State = 'Ready'
    Description = $fixture.description
  }}
  if ({'$true' if omit_task_name else '$false'}) {{ $task.PSObject.Properties.Remove('TaskName') }}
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
        "NeedDaemonReload": "no",
    }
    if not timer:
        properties["MainPID"] = str(pid)
        properties["ControlPID"] = "0"
        properties["ControlGroup"] = ""
    return "\n".join(f"{key}={value}" for key, value in properties.items()) + "\n"


def fixture_unit_properties(unit: str, directory: Path) -> str:
    return unit_properties(
        unit,
        directory,
        load="loaded" if (directory / unit).is_file() else "not-found",
    )
