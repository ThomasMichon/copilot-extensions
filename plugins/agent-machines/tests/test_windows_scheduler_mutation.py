"""Execute composed Windows adapters against inert scheduler boundaries."""

from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agent_procutil import no_window_kwargs

from agent_machines import fleet_update_state, fleet_update_tasks, self_update_state, self_update_tasks
from agent_machines import scheduler_retirement as retirement
from agent_machines.windows_scheduler_query import (
    windows_root_task_presence_script,
    windows_scheduler_observation_script,
    windows_task_query_script,
)
from agent_machines.windows_scheduler_registration import windows_registration_script

from ._scheduler_safety_helpers import powershell_task_provider
from .test_windows_scheduler_lifecycle import windows_payload
from .test_windows_scheduler_presence import _PROVIDER

USER = r"EXAMPLE\User"
_IDENTITY = "[System.Security.Principal.WindowsIdentity]::GetCurrent().Name"


@pytest.fixture(scope="module")
def powershell() -> str:
    host = shutil.which("pwsh")
    if host is None:
        pytest.skip("PowerShell is required for isolated scheduler adapter contracts")
    return host


@pytest.fixture
def adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    def prepare(kind: str = "fleet", tier: str = "sweep", *, present: bool = True) -> Any:
        tasks = self_update_tasks if kind == "self" else fleet_update_tasks
        state = self_update_state if kind == "self" else fleet_update_state
        monkeypatch.setattr(tasks, "sys", SimpleNamespace(platform="win32"))
        nonce = uuid.uuid4().hex
        monkeypatch.setattr(state, "mutex_name", lambda tier: "ce-scheduler-test-" + nonce)
        hourly = tier == "watchdog"
        boundary = (
            "2026-01-02T00:05:00" if hourly
            else f"2026-01-02T0{3 if kind == 'self' else 4}:00:00"
        )
        payload = windows_payload(
            tmp_path, present=present, task_name=tasks.TIER_SPECS[tier].task_name,
            description=tasks.task_description(tier),
            arguments=tasks.task_action_arguments(tier, home=tmp_path),
            working_directory=tasks.task_working_directory(tmp_path),
            trigger_kind="hourly" if hourly else "daily",
            start_boundary=boundary, repetition_seconds=315360000 if hourly else 0,
        )
        snapshot = retirement.windows_task_snapshot(
            SimpleNamespace, tasks.TIER_SPECS[tier].task_name, payload,
        )
        snapshot.observed_user = USER
        provider = powershell_task_provider(
            tasks, tmp_path, tier=tier, trigger_type="time" if hourly else "daily",
            start_boundary=boundary,
            repetition_interval="PT1H" if hourly else None,
            repetition_duration="P3650D" if hourly else None,
        )
        return kind, tier, tasks, snapshot, provider

    return prepare


def execute(host: str, script: str, provider: str, *, present: bool = True) -> dict[str, Any]:
    # Native Windows providers are inert; execute the generated control flow
    # and fixture-file checks without relying on Unix named-mutex semantics.
    script = script.replace(_IDENTITY, "'" + USER + "'")
    script = script.replace("[Threading.Mutex]::new", "[SchedulerFixtureMutex]::new")
    preamble = (
        _PROVIDER
        + "\n$stage = " + ("''" if present else "'task'")
        + "\n$failure = " + ("''" if present else "'-2147024894'")
        + "\n$returnedPath = '\\'\n"
        + """
Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
public class SchedulerFixtureMutex : IDisposable {
    public static bool Busy;
    public static List<string> Calls = new List<string>();
    public SchedulerFixtureMutex(bool owned, string name) { Calls.Add("construct"); }
    public bool WaitOne(int timeout) { Calls.Add("wait"); return !Busy; }
    public void ReleaseMutex() { Calls.Add("release"); }
    public void Dispose() { Calls.Add("dispose"); }
}
'@
"""
        + """
$effects = [Collections.Generic.List[string]]::new()
function New-ScheduledTaskAction {
  param($Execute, $Argument, $WorkingDirectory)
  [pscustomobject]@{ Execute=$Execute; Argument=$Argument; WorkingDirectory=$WorkingDirectory }
}
function New-ScheduledTaskTrigger {
  param([switch]$Once, [switch]$Daily, $At, $RepetitionInterval, $RepetitionDuration, $DaysInterval)
  [pscustomobject]@{ Once=$Once.IsPresent; Daily=$Daily.IsPresent; At=$At
    Interval=$RepetitionInterval; Duration=$RepetitionDuration; DaysInterval=$DaysInterval }
}
function New-ScheduledTaskSettingsSet {
  param([switch]$AllowStartIfOnBatteries, [switch]$DontStopIfGoingOnBatteries,
        $ExecutionTimeLimit, [switch]$StartWhenAvailable)
  [pscustomobject]@{ Limit=$ExecutionTimeLimit }
}
function New-ScheduledTaskPrincipal {
  param($UserId, $LogonType, $RunLevel)
  [pscustomobject]@{ UserId=$UserId }
}
function Register-ScheduledTask {
  [CmdletBinding()]
  param($TaskName, $TaskPath, $Action, $Trigger, $Settings, $Principal,
        [switch]$Force, $Description)
  if ($TaskPath -cne '\\') { throw 'unexpected registration folder' }
  $script:registeredTrigger = $Trigger
  $effects.Add('register')
}
function Enable-ScheduledTask {
  [CmdletBinding()]param($TaskName, $TaskPath)
  if ($TaskPath -cne '\\') { throw 'unexpected enablement folder' }
  $effects.Add('enable')
}
function Unregister-ScheduledTask {
  [CmdletBinding(SupportsShouldProcess=$true)]param($TaskName, $TaskPath)
  if ($TaskPath -cne '\\') { throw 'unexpected retirement folder' }
  $effects.Add('unregister')
}
$failureDetail = ''
"""
        + provider
    )
    command = preamble + "\ntry { & {\n" + script + """
} } catch { $failureDetail = $_.Exception.Message }
[ordered]@{
  effects = @($effects.ToArray())
  failure = $failureDetail
  mutex = @([SchedulerFixtureMutex]::Calls.ToArray())
  trigger = $(if (Get-Variable registeredTrigger -ErrorAction SilentlyContinue) {
    $registeredTrigger
  } else { $null })
} | ConvertTo-Json -Depth 5 -Compress
"""
    result = subprocess.run(
        [host, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True, encoding="utf-8", timeout=10, **no_window_kwargs(),
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    lines = result.stdout.splitlines()
    report: dict[str, Any] = json.loads(lines[-1])
    report["receipts"] = lines[:-1]
    return report


@pytest.mark.parametrize(("kind", "tier"), [
    ("self", "watchdog"), ("self", "sweep"), ("fleet", "sweep"),
])
def test_composed_registration_executes_guard_and_native_constructor(
    powershell: str, adapter: Any, tmp_path: Path, kind: str, tier: str,
) -> None:
    kind, tier, tasks, snapshot, provider = adapter(kind, tier, present=False)
    script = windows_registration_script(kind, tasks, tier, snapshot, home=tmp_path)
    result = execute(powershell, script, provider, present=False)
    assert result["failure"] == ""
    assert result["effects"] == ["register", "enable"]
    assert result["receipts"] == [retirement.WINDOWS_MUTATION_MARKER]
    assert result["mutex"] == ["construct", "wait", "release", "dispose"]
    trigger = result["trigger"]
    if tier == "watchdog":
        assert trigger["Once"] and not trigger["Daily"]
        assert trigger["Interval"]["TotalSeconds"] == 3600
        assert trigger["Duration"]["TotalDays"] == 3650
    else:
        assert trigger["Daily"] and not trigger["Once"]
        assert trigger["DaysInterval"] == 1


@pytest.mark.parametrize("present", [False, True])
def test_composed_retirement_only_removes_an_unchanged_present_task(
    powershell: str, adapter: Any, tmp_path: Path, present: bool,
) -> None:
    kind, tier, tasks, snapshot, provider = adapter(present=present)
    script = retirement.windows_retirement_script(kind, tasks, tier, snapshot, home=tmp_path)
    result = execute(powershell, script, provider, present=present)
    assert result["failure"] == ""
    assert result["effects"] == (["unregister"] if present else [])
    assert result["receipts"] == ([retirement.WINDOWS_MUTATION_MARKER] if present else [])
    assert result["mutex"] == ["construct", "wait", "release", "dispose"]


@pytest.mark.parametrize("change", ["presence", "arguments", "lock", "busy"])
def test_composed_retirement_refuses_changed_inputs_without_effects(
    powershell: str, adapter: Any, tmp_path: Path, change: str,
) -> None:
    kind, tier, tasks, snapshot, provider = adapter()
    script = retirement.windows_retirement_script(kind, tasks, tier, snapshot, home=tmp_path)
    if change == "arguments":
        provider += "\n$fixture.arguments += ' foreign'\n"
    elif change == "busy":
        provider += "\n[SchedulerFixtureMutex]::Busy = $true\n"
    elif change == "lock":
        path = fleet_update_state.lock_path(tier, tmp_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"pid":1}', encoding="utf-8")
    result = execute(powershell, script, provider, present=change != "presence")
    assert result["failure"]
    assert {
        "presence": "Scheduled Task presence changed",
        "arguments": "Scheduled Task changed or cannot be verified",
        "lock": "Legacy update lock changed",
        "busy": "Legacy update tier is busy",
    }[change] in result["failure"]
    assert result["effects"] == []
    assert result["receipts"] == (
        [retirement.WINDOWS_BUSY_MARKER] if change == "busy" else []
    )
    assert result["mutex"] == (
        ["construct", "wait", "dispose"] if change == "busy"
        else ["construct", "wait", "release", "dispose"]
    )


def test_composed_observation_keeps_independent_principal_and_complete_definition(
    powershell: str, adapter: Any,
) -> None:
    _kind, _tier, tasks, snapshot, provider = adapter()
    script = windows_scheduler_observation_script(snapshot.task_name)
    result = execute(
        powershell, "$observed = & {\n" + script
        + "\n}; $effects.Add($observed)", provider,
    )
    assert result["failure"] == ""
    observed = json.loads(result["effects"][0])
    assert observed["observed_user"] == USER
    assert observed["user_id"] == USER
    assert observed["action_count"] == observed["trigger_count"] == 1
    assert observed["arguments"] == tasks.task_action_arguments("sweep", home=Path(
        observed["working_directory"],
    ).parent)


def test_composed_registration_reports_possible_partial_effect_before_enable_failure(
    powershell: str, adapter: Any, tmp_path: Path,
) -> None:
    kind, tier, tasks, snapshot, provider = adapter(present=False)
    provider += """
function Enable-ScheduledTask {
  [CmdletBinding()]param($TaskName, $TaskPath)
  throw 'controlled enable failure'
}
"""
    script = windows_registration_script(kind, tasks, tier, snapshot, home=tmp_path)
    result = execute(powershell, script, provider, present=False)
    assert "controlled enable failure" in result["failure"]
    assert result["effects"] == ["register"]
    assert result["receipts"] == [retirement.WINDOWS_MUTATION_MARKER]
    assert result["mutex"] == ["construct", "wait", "release", "dispose"]


@pytest.mark.parametrize("operation", ["observe", "retire"])
def test_lifecycle_definition_and_mutation_guard_share_root_scope(
    powershell: str, adapter: Any, tmp_path: Path, operation: str,
) -> None:
    kind, tier, tasks, snapshot, provider = adapter()
    provider += """
$rootDefinitionProvider = ${function:Get-ScheduledTask}
function Get-ScheduledTask {
  [CmdletBinding()]param([string]$TaskName, [string]$TaskPath)
  $rootTask = & $rootDefinitionProvider -TaskName $TaskName
  if ($TaskPath -ceq '\\') { return $rootTask }
  $foreignTask = $rootTask.PSObject.Copy()
  $foreignTask.TaskPath = '\\Foreign\\'
  return @($rootTask, $foreignTask)
}
"""
    if operation == "observe":
        script = "$observed = & {\n" + windows_scheduler_observation_script(snapshot.task_name)
        script += "\n}; $effects.Add($observed)"
    else:
        script = retirement.windows_retirement_script(kind, tasks, tier, snapshot, home=tmp_path)
    result = execute(powershell, script, provider)
    assert result["failure"] == ""
    if operation == "observe":
        assert json.loads(result["effects"][0])["task_path"] == "\\"
    else:
        assert result["effects"] == ["unregister"]


@pytest.mark.parametrize("producer", ["presence", "definition", "observation"])
def test_json_producers_preserve_unicode_under_a_non_utf8_console(
    powershell: str, adapter: Any, producer: str,
) -> None:
    _kind, _tier, _tasks, snapshot, provider = adapter()
    if producer == "presence":
        name = "ce-fixture-caf\u00e9"
        query = windows_root_task_presence_script(name)
        expected = ("task_name", name)
    else:
        provider += "\n$fixture.working_directory = 'C:/Users/caf\u00e9'\n"
        query = (
            windows_task_query_script(snapshot.task_name, ambiguity_error="ambiguous")
            if producer == "definition"
            else windows_scheduler_observation_script(snapshot.task_name)
        )
        expected = ("working_directory", "C:/Users/caf\u00e9")
    script = "[Console]::OutputEncoding = [Text.Encoding]::ASCII\n$observed = & {\n"
    script += query + "\n}; $effects.Add($observed)"
    result = execute(powershell, script, provider)
    assert result["failure"] == ""
    assert json.loads(result["effects"][0])[expected[0]] == expected[1]


@pytest.mark.parametrize("case", ["matching", "caller_sid_changed", "task_sid_changed", "task_sid_missing", "task_xml_unreadable"])
def test_composed_retirement_enforces_task_and_caller_sid_guards(
    powershell: str, adapter: Any, tmp_path: Path, case: str,
) -> None:
    kind, tier, tasks, snapshot, provider = adapter()
    expected_sid = "S-1-12-1-100-200-300-400"
    snapshot.observed_user = USER
    snapshot.observed_user_sid = expected_sid
    snapshot.principal_sid = expected_sid
    script = retirement.windows_retirement_script(kind, tasks, tier, snapshot, home=tmp_path)
    caller_sid = "S-1-5-21-9-9-9-1001" if case == "caller_sid_changed" else expected_sid
    script = script.replace(
        "[string][System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value",
        "'" + caller_sid + "'",
    )
    if case == "task_sid_changed":
        xml_text = "<Task><Principals><Principal><UserId>S-1-5-21-9-9-9-1001</UserId></Principal></Principals></Task>"
    elif case == "task_sid_missing":
        xml_text = "<Task><Principals><Principal></Principal></Principals></Task>"
    elif case == "task_xml_unreadable":
        xml_text = "<Task><unclosed"
    else:
        xml_text = f"<Task><Principals><Principal><UserId>{expected_sid}</UserId></Principal></Principals></Task>"
    provider += (
        "\n$script:guardTaskXml = '" + xml_text + "'\n"
        + """
$origNewObject = ${function:New-Object}
function New-Object {
  [CmdletBinding()]param([string]$ComObject)
  $svc = & $origNewObject -ComObject $ComObject
  $wrapped = [pscustomobject]@{ _svc = $svc }
  $wrapped | Add-Member -MemberType ScriptMethod -Name Connect -Value { $this._svc.Connect() }
  $wrapped | Add-Member -MemberType ScriptMethod -Name GetFolder -Value {
    param($p)
    $folder = $this._svc.GetFolder($p)
    $wf = [pscustomobject]@{ _f = $folder; Path = $folder.Path }
    $wf | Add-Member -MemberType ScriptMethod -Name GetTask -Value {
      param($n)
      $t = $this._f.GetTask($n)
      [pscustomobject]@{ Path = $t.Path; Xml = $script:guardTaskXml }
    }
    return $wf
  }
  return $wrapped
}
"""
    )
    result = execute(powershell, script, provider)
    if case == "matching":
        assert result["failure"] == ""
        assert result["effects"] == ["unregister"]
        assert result["receipts"] == [retirement.WINDOWS_MUTATION_MARKER]
    else:
        assert result["failure"]
        assert result["effects"] == []
        assert result["receipts"] == []


@pytest.mark.parametrize("xml_case", ["namespaced_sid", "non_sid_userid", "missing_userid", "unreadable_xml"])
def test_composed_observation_emits_verified_caller_and_namespaced_xml_sids(
    powershell: str, adapter: Any, xml_case: str,
) -> None:
    _kind, _tier, _tasks, snapshot, provider = adapter()
    expected_sid = "S-1-12-1-100-200-300-400"
    script = "$observed = & {\n" + windows_scheduler_observation_script(snapshot.task_name)
    script += "\n}; $effects.Add($observed)"
    script = script.replace(
        "[string][System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value",
        "'" + expected_sid + "'",
    )
    if xml_case == "namespaced_sid":
        xml_text = (
            '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
            f'<Principals><Principal id="Author"><UserId>{expected_sid}</UserId></Principal></Principals>'
            "</Task>"
        )
    elif xml_case == "non_sid_userid":
        xml_text = (
            '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
            '<Principals><Principal id="Author"><UserId>CORP\\alice</UserId></Principal></Principals>'
            "</Task>"
        )
    elif xml_case == "missing_userid":
        xml_text = (
            '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
            '<Principals><Principal id="Author"></Principal></Principals>'
            "</Task>"
        )
    else:
        xml_text = "<Task><unclosed"
    provider += (
        "\n$script:obsTaskXml = '" + xml_text + "'\n"
        + """
$origNewObject = ${function:New-Object}
function New-Object {
  [CmdletBinding()]param([string]$ComObject)
  $svc = & $origNewObject -ComObject $ComObject
  $wrapped = [pscustomobject]@{ _svc = $svc }
  $wrapped | Add-Member -MemberType ScriptMethod -Name Connect -Value { $this._svc.Connect() }
  $wrapped | Add-Member -MemberType ScriptMethod -Name GetFolder -Value {
    param($p)
    $folder = $this._svc.GetFolder($p)
    $wf = [pscustomobject]@{ _f = $folder; Path = $folder.Path }
    $wf | Add-Member -MemberType ScriptMethod -Name GetTask -Value {
      param($n)
      $t = $this._f.GetTask($n)
      [pscustomobject]@{ Path = $t.Path; Xml = $script:obsTaskXml }
    }
    return $wf
  }
  return $wrapped
}
"""
    )
    result = execute(powershell, script, provider)
    assert result["failure"] == ""
    observed = json.loads(result["effects"][0])
    assert observed["observed_user"] == USER
    assert observed["observed_user_sid"] == expected_sid
    if xml_case == "namespaced_sid":
        assert observed["principal_sid"] == expected_sid
    else:
        assert "principal_sid" not in observed
