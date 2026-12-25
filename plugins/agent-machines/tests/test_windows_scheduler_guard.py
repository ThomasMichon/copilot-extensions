"""Execute unwired guards using inert task providers, never a native scheduler."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from agent_procutil import no_window_kwargs

from agent_machines import fleet_update_tasks, self_update_tasks
from agent_machines import scheduler_retirement as retirement
from agent_machines.windows_scheduler_guard import windows_present_task_guard_script
from agent_machines.windows_scheduler_query import windows_task_query_script

from ._scheduler_safety_helpers import powershell_task_provider

HOME = Path("C:/Users/Example's \u2019 User")
USER = r"EXAMPLE\User"


@pytest.fixture(scope="module")
def powershell() -> str:
    host = shutil.which("pwsh")
    if host is None:
        pytest.skip("PowerShell is required for isolated task-guard contracts")
    return host


def run_script(host: str, script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [host, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, encoding="utf-8", timeout=10, **no_window_kwargs(),
    )


@pytest.fixture(scope="module", params=[("self", "sweep"), ("self", "watchdog"), ("fleet", "sweep")])
def captured_evidence(
    request: pytest.FixtureRequest, powershell: str,
) -> tuple[str, str, SimpleNamespace, str]:
    kind, tier = request.param
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    hourly = tier == "watchdog"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(tasks, "sys", SimpleNamespace(platform="win32"))
        provider = powershell_task_provider(
            tasks, HOME, tier=tier, trigger_type="time" if hourly else "daily",
            repetition_interval="PT1H" if hourly else None,
            repetition_duration="P3650D" if hourly else None,
            start_boundary=(
                "2026-01-02T00:05:00" if hourly
                else f"2026-01-02T0{3 if kind == 'self' else 4}:00:00"
            ),
        )
    name = tasks.TIER_SPECS[tier].task_name
    observed = run_script(
        powershell, provider + windows_task_query_script(name, ambiguity_error="ambiguous"),
    )
    assert observed.returncode == 0, observed.stderr
    snapshot = retirement.windows_task_snapshot(SimpleNamespace, name, json.loads(observed.stdout))
    return kind, tier, snapshot, provider


@pytest.fixture
def evidence(
    captured_evidence: tuple[str, str, SimpleNamespace, str], monkeypatch: pytest.MonkeyPatch,
) -> tuple[str, str, SimpleNamespace, str]:
    for tasks in (self_update_tasks, fleet_update_tasks):
        monkeypatch.setattr(tasks, "sys", SimpleNamespace(platform="win32"))
    kind, tier, snapshot, provider = captured_evidence
    return kind, tier, SimpleNamespace(**vars(snapshot)), provider


def guarded(
    host: str, evidence: tuple[str, str, SimpleNamespace, str], *, change: str = "",
) -> subprocess.CompletedProcess[str]:
    kind, tier, snapshot, provider = evidence
    guard = windows_present_task_guard_script(
        kind, snapshot, tier, home=HOME, expected_user=USER,
    )
    wrapper = f"""
$fixtureProvider = ${{function:Get-ScheduledTask}}
function Get-ScheduledTask {{
  [CmdletBinding()]
  param([string]$TaskName, [string]$TaskPath)
  $task = & $fixtureProvider -TaskName $TaskName -TaskPath $TaskPath
  {change}
  $task
}}
try {{
  {guard}
  'guard-passed'
}} catch {{
  [Console]::Error.WriteLine($_.Exception.Message)
  exit 7
}}
'caller-finished'
"""
    return run_script(host, provider + wrapper)


def test_guard_accepts_complete_unchanged_definition_without_date_parsing(
    powershell: str, evidence: tuple[str, str, SimpleNamespace, str],
) -> None:
    result = guarded(powershell, evidence)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["guard-passed", "caller-finished"]
    assert "queried=" in result.stderr


@pytest.mark.parametrize("change", [
    "$task.TaskName = 'foreign-task'",
    "$task.TaskPath = '\\Foreign\\'",
    "$task.Actions[0].Execute = 'CONHOST.EXE'",
    "$task.Actions[0].Arguments = $task.Actions[0].Arguments.Replace('update', 'UPDATE')",
    "$task.Actions[0].WorkingDirectory += ' '",
    "$task.Description += ' foreign'",
    "$task.Principal.UserId = 'EXAMPLE\\Other'",
    "$task.Principal.RunLevel = 'Highest'",
    "$task.Principal.LogonType = 'Password'",
    "$task.Settings.Enabled = $false",
    "$task.Settings.Enabled = 'true'",
    "$task.Settings.PSObject.Properties.Remove('Enabled')",
    "$task.Settings.ExecutionTimeLimit = 'PT1M'",
    "$task.Settings.DisallowStartIfOnBatteries = $true",
    "$task.Settings.StopIfGoingOnBatteries = $true",
    "$task.Settings.StartWhenAvailable = $false",
    "$task.Triggers[0].StartBoundary = '2027-01-02T03:00:00'",
    "$task.Triggers[0].EndBoundary = '2027-01-02T03:00:00'",
    "$task.Triggers[0].RandomDelay = 'PT1S'",
    "$task.Triggers[0].Repetition.Duration = 'PT1H'",
    "$task.Triggers[0].DaysInterval = 2; $task.Triggers[0].Repetition.Interval = 'PT2H'",
    "$task.State = 'Running'",
    "$task.State = 'Queued'",
    "$task.State = 'Disabled'",
    "$task.Actions = @()",
    "$task.Triggers = @($task.Triggers[0], $task.Triggers[0])",
    "return",
    "throw 'controlled read failure'",
])
def test_guard_refuses_stale_partial_busy_or_unknown_live_evidence(
    powershell: str, evidence: tuple[str, str, SimpleNamespace, str], change: str,
) -> None:
    result = guarded(powershell, evidence, change=change)
    assert result.returncode == 7, (result.stdout, result.stderr)
    assert not result.stdout.strip()


def test_guard_accepts_unchanged_disabled_task(
    powershell: str, evidence: tuple[str, str, SimpleNamespace, str],
) -> None:
    evidence[2].state = "Disabled"
    evidence[2].enabled = False
    result = guarded(
        powershell, evidence, change="$task.State = 'Disabled'; $task.Settings.Enabled = $false",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["guard-passed", "caller-finished"]


@pytest.mark.parametrize(("field", "value"), [
    ("present", False), ("present", 1), ("unavailable", True),
    ("state", "Running"), ("state", "Queued"), ("state", None),
    ("enabled", None), ("enabled", 1), ("user_id", r"EXAMPLE\Other"),
    ("action_count", 2), ("trigger_value", True), ("start_boundary", None),
])
def test_compiler_refuses_unqualified_captured_evidence(
    evidence: tuple[str, str, SimpleNamespace, str], field: str, value: object,
) -> None:
    kind, tier, snapshot, _ = evidence
    setattr(snapshot, field, value)
    with pytest.raises(retirement.RetirementRefused):
        windows_present_task_guard_script(
            kind, snapshot, tier, home=HOME, expected_user=USER,
        )


def test_compiler_requires_independently_trusted_principal(
    evidence: tuple[str, str, SimpleNamespace, str],
) -> None:
    kind, tier, snapshot, _ = evidence
    with pytest.raises(retirement.RetirementRefused, match="exact owned"):
        windows_present_task_guard_script(kind, snapshot, tier, home=HOME)


@pytest.mark.parametrize("xml_case", ["matching", "changed", "missing", "unreadable"])
def test_guard_verifies_task_principal_sid_via_com_xml(
    powershell: str, evidence: tuple[str, str, SimpleNamespace, str], xml_case: str,
) -> None:
    kind, tier, snapshot, provider = evidence
    sid = "S-1-12-1-100-200-300-400"
    snapshot.observed_user = USER
    snapshot.observed_user_sid = sid
    snapshot.principal_sid = sid
    guard = windows_present_task_guard_script(
        kind, snapshot, tier, home=HOME, expected_user=USER,
    )
    if xml_case == "matching":
        com_body = (
            f"$script:taskXml = '<Task><Principals><Principal><UserId>{sid}</UserId></Principal></Principals></Task>'\n"
        )
    elif xml_case == "changed":
        com_body = (
            "$script:taskXml = '<Task><Principals><Principal><UserId>S-1-5-21-9-9-9-1001</UserId></Principal></Principals></Task>'\n"
        )
    elif xml_case == "missing":
        com_body = "$script:taskXml = '<Task><Principals><Principal></Principal></Principals></Task>'\n"
    else:
        com_body = "$script:taskXml = '<Task><unclosed'\n"

    com_stub = (
        com_body
        + """
function New-Object {
  [CmdletBinding()]param([string]$ComObject)
  if ($ComObject -cne 'Schedule.Service') { throw 'unexpected COM class' }
  $taskObj = [pscustomobject]@{ Xml = $script:taskXml }
  $folderObj = [pscustomobject]@{ _task = $taskObj }
  $folderObj | Add-Member -MemberType ScriptMethod -Name GetTask -Value { param($n) $this._task }
  $svcObj = [pscustomobject]@{ _folder = $folderObj }
  $svcObj | Add-Member -MemberType ScriptMethod -Name Connect -Value {}
  $svcObj | Add-Member -MemberType ScriptMethod -Name GetFolder -Value { param($p) $this._folder }
  return $svcObj
}
"""
    )
    wrapper = f"""
{com_stub}
try {{
  {guard}
  'guard-passed'
}} catch {{
  [Console]::Error.WriteLine($_.Exception.Message)
  exit 7
}}
'caller-finished'
"""
    result = run_script(powershell, provider + wrapper)
    if xml_case == "matching":
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == ["guard-passed", "caller-finished"]
    else:
        assert result.returncode == 7, (result.stdout, result.stderr)
        assert not result.stdout.strip()
        if xml_case in {"changed", "missing"}:
            assert "principal SID changed" in result.stderr
        else:
            assert "Cannot convert value" in result.stderr or "xml" in result.stderr.lower()
