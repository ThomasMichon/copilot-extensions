"""Compile read-only Scheduled Task evidence for literal named identities.

Empty names and PowerShell wildcard syntax are rejected before execution.
"""

from __future__ import annotations

from base64 import b64encode


def _ps_literal(value: str) -> str:
    # PowerShell also recognizes typographic apostrophes as string delimiters.
    encoded = b64encode(value.encode("utf-8")).decode("ascii")
    return f"([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{encoded}')))"


def windows_task_lookup_script(task_name: str, *, ambiguity_error: str) -> str:
    if not task_name or any(character in task_name for character in "*?[]`"):
        raise ValueError("Scheduled Task name must be a nonempty literal without wildcard syntax")
    return f"""
if (-not (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue)) {{
  throw 'ScheduledTasks cmdlets are unavailable'
}}
try {{
  $matches = @(Get-ScheduledTask -TaskName {_ps_literal(task_name)} -ErrorAction Stop)
}} catch {{
  if ($_.CategoryInfo.Category -ne [System.Management.Automation.ErrorCategory]::ObjectNotFound -or
      $_.FullyQualifiedErrorId -ne 'CmdletizationQuery_NotFound_TaskName,Get-ScheduledTask') {{
    throw
  }}
  $matches = @()
}}
if ($matches.Count -gt 1) {{ throw {_ps_literal(ambiguity_error)} }}
if ($matches.Count -eq 1) {{
  $returnedName = $matches[0].PSObject.Properties['TaskName']
  if ($null -eq $returnedName -or $returnedName.Value -isnot [string] -or
      -not [string]::Equals($returnedName.Value, {_ps_literal(task_name)},
                           [StringComparison]::OrdinalIgnoreCase)) {{
    throw 'Scheduled Task query returned a different or unknown task name'
  }}
}}
""".strip()


def windows_trigger_definition_script() -> str:
    return """
$triggerKind = $null
$triggerValue = $null
$repetitionSeconds = $null
$randomDelaySeconds = $null
$endBoundary = $null
$intervalObserved = $false
$durationObserved = $false
$intervalText = $null
$durationText = $null
$repetitionProperty = $trigger.PSObject.Properties['Repetition']
if ($null -ne $repetitionProperty) {
  if ($null -eq $repetitionProperty.Value) {
    $intervalObserved = $true
    $durationObserved = $true
    $intervalText = ''
    $durationText = ''
  } else {
    $intervalProperty = $repetitionProperty.Value.PSObject.Properties['Interval']
    $durationProperty = $repetitionProperty.Value.PSObject.Properties['Duration']
    if ($null -ne $intervalProperty) {
      $intervalObserved = $true
      $intervalText = [string]$intervalProperty.Value
    }
    if ($null -ne $durationProperty) {
      $durationObserved = $true
      $durationText = [string]$durationProperty.Value
    }
  }
}
if (($trigger.PSObject.TypeNames -contains
     'Microsoft.Management.Infrastructure.CimInstance#MSFT_TaskDailyTrigger') -and
    $intervalObserved -and $intervalText -eq '') {
  $triggerKind = 'daily'
  $triggerValue = [int]$trigger.DaysInterval
} elseif (($trigger.PSObject.TypeNames -contains
           'Microsoft.Management.Infrastructure.CimInstance#MSFT_TaskTimeTrigger') -and
          $intervalObserved) {
  try {
    $interval = [System.Xml.XmlConvert]::ToTimeSpan($intervalText)
    if ($interval -eq [TimeSpan]::FromHours(1)) {
      $triggerKind = 'hourly'
      $triggerValue = 1
    }
  } catch {
    $triggerKind = $null
    $triggerValue = $null
  }
}
if ($durationObserved) {
  if ($durationText -eq '') {
    if ($triggerKind -eq 'daily') { $repetitionSeconds = 0 }
  } else {
    try {
      $duration = [System.Xml.XmlConvert]::ToTimeSpan($durationText)
      if ($duration.Ticks % [TimeSpan]::TicksPerSecond -eq 0) {
        $repetitionSeconds = [long]$duration.TotalSeconds
      }
    } catch {
      $repetitionSeconds = $null
    }
  }
}
$delayProperty = $trigger.PSObject.Properties['RandomDelay']
if ($null -ne $delayProperty) {
  try {
    if ([string]$delayProperty.Value -eq '') {
      $randomDelaySeconds = 0
    } else {
      $delay = [System.Xml.XmlConvert]::ToTimeSpan([string]$delayProperty.Value)
      if ($delay.Ticks % [TimeSpan]::TicksPerSecond -eq 0) {
        $randomDelaySeconds = [long]$delay.TotalSeconds
      }
    }
  } catch {
    $randomDelaySeconds = $null
  }
}
$endProperty = $trigger.PSObject.Properties['EndBoundary']
if ($null -ne $endProperty) {
  $endBoundary = [string]$endProperty.Value
}
""".strip()


def windows_task_query_script(task_name: str, *, ambiguity_error: str) -> str:
    return f"""
{windows_task_lookup_script(task_name, ambiguity_error=ambiguity_error)}
if ($matches.Count -eq 0) {{
  throw 'Scheduled Task absence cannot be verified by this lookup'
}}
$task = $matches[0]
$actions = @($task.Actions | Where-Object {{ $null -ne $_ }})
$triggers = @($task.Triggers | Where-Object {{ $null -ne $_ }})
if ($actions.Count -ne 1 -or $triggers.Count -ne 1) {{
  [ordered]@{{
    present = $true
    task_name = {_ps_literal(task_name)}
    task_path = [string]$task.TaskPath
    state = [string]$task.State
    action_count = $actions.Count
    trigger_count = $triggers.Count
  }} | ConvertTo-Json -Compress
  exit 0
}}
$action = $actions[0]
$trigger = $triggers[0]
$enabled = $null
$executionSeconds = $null
try {{
  $enabled = [bool]$task.Settings.Enabled
}} catch {{
  $enabled = [string]$task.State -ne 'Disabled'
}}
try {{
  $executionLimit = [System.Xml.XmlConvert]::ToTimeSpan([string]$task.Settings.ExecutionTimeLimit)
  if ($executionLimit.Ticks % [TimeSpan]::TicksPerSecond -eq 0) {{
    $executionSeconds = [long]$executionLimit.TotalSeconds
  }}
}} catch {{
  $executionSeconds = $null
}}
{windows_trigger_definition_script()}
[ordered]@{{
  present = $true
  task_name = {_ps_literal(task_name)}
  task_path = [string]$task.TaskPath
  action_count = $actions.Count
  trigger_count = $triggers.Count
  run_level = [string]$task.Principal.RunLevel
  user_id = [string]$task.Principal.UserId
  enabled = $enabled
  execution_limit_seconds = $executionSeconds
  disallow_start_if_on_batteries = $task.Settings.DisallowStartIfOnBatteries
  stop_if_going_on_batteries = $task.Settings.StopIfGoingOnBatteries
  start_when_available = $task.Settings.StartWhenAvailable
  state = [string]$task.State
  logon_type = [string]$task.Principal.LogonType
  description = [string]$task.Description
  execute = [string]$action.Execute
  arguments = [string]$action.Arguments
  working_directory = [string]$action.WorkingDirectory
  trigger_kind = $triggerKind
  trigger_value = $triggerValue
  repetition_seconds = $repetitionSeconds
  start_boundary = [string]$trigger.StartBoundary
  end_boundary = $endBoundary
  random_delay_seconds = $randomDelaySeconds
}} | ConvertTo-Json -Compress
""".strip()
