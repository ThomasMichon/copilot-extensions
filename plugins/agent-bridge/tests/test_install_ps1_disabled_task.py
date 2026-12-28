"""A disabled Windows task inhibits activation without discarding a usable runtime."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
from typing import Literal

import pytest

from test_install_ps1_forwarded_route import _extract_function

_POWERSHELL = shutil.which("powershell") if os.name == "nt" else None
pytestmark = pytest.mark.skipif(_POWERSHELL is None, reason="requires Windows PowerShell")

_DISABLED_TASKS = ("state-disabled", "settings-disabled")
_TASK_FUNCTIONS = (
    "Test-BridgeTaskDisabled", "Get-BridgeScheduledTask", "Get-SchedulingPolicyTask",
    "Assert-OwnedBridgeTask", "Ensure-ScheduledTask",
)
_MARKER_FUNCTIONS = ("Get-UpdateMarkerMutex", "Write-UpdateMarker", "Clear-UpdateMarker")
_LIFECYCLE_FUNCTIONS = (
    "Invoke-Install", "Invoke-Update", "Invoke-Provision", "Invoke-UpdateStart",
    "Invoke-ServingRuntimeReconcile",
)
_PUBLICATION = ["build", "complete", "activate", "binstubs", "manifest"]
_START_REFUSAL = "Bridge scheduled task is disabled; refusing direct-start fallback"
_QUERY_FAILURES = ("access-denied", "cim-failure", "other-not-found")

_TASK_HARNESS = r"""
param([string]$TaskKind, [string]$Policy, [switch]$Current, [switch]$Live, [switch]$FailConfirm)
Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
$TaskName = 'fixture-only'
$InstallDir = Join-Path $PSScriptRoot 'runtime'
$UpdateMarker = Join-Path $InstallDir 'update-in-progress'
$UpdateMarkerTtlDefault = 1200
$script:UpdateMarkerHeld = $false
$LinkPython = Join-Path $PSScriptRoot 'python.ps1'
$script:queries = 0
$script:waits = 0
$script:task = [pscustomobject]@{
    State = 'Ready'
    Principal = [pscustomobject]@{LogonType = 'Interactive'}
    Actions = @([pscustomobject]@{
        Execute = 'powershell.exe'
        Arguments = "-File `"$(Join-Path $InstallDir 'start-agent-bridge.ps1')`""
    })
}
switch ($TaskKind) {
    'state-disabled'    { $script:task.State = 'Disabled' }
    'settings-disabled' { Add-Member -InputObject $script:task -NotePropertyName Settings `
                              -NotePropertyValue ([pscustomobject]@{Enabled = $false}) }
    'enabled'           { Add-Member -InputObject $script:task -NotePropertyName Settings `
                              -NotePropertyValue ([pscustomobject]@{Enabled = $true}) }
    'missing-enabled'   { Add-Member -InputObject $script:task -NotePropertyName Settings `
                              -NotePropertyValue ([pscustomobject]@{WakeToRun = $false}) }
}
function Event([string]$Name) { Write-Host "event:$Name" }
function Write-Ok([string]$Message) { Write-Host $Message }
function Write-Skip([string]$Message) { Write-Host $Message }
function Write-Step([string]$Message) { Write-Host $Message }
function Write-Warn([string]$Message) { Write-Host $Message }
function Write-Fail([string]$Message) { Write-Host $Message }
function Get-WindowsScheduledTaskPolicy { $Policy }
function Get-ScheduledTask($TaskName, $ErrorAction) {
    if ($TaskName -cne 'fixture-only' -or $ErrorAction -cne 'Stop') {
        throw 'Expected a terminating query for the selected task'
    }
    $script:queries++
    Event 'query'
    $id = switch ($TaskKind) {
        'absent'          { 'CmdletizationQuery_NotFound_TaskName' }
        'access-denied'   { 'CimAccessDenied' }
        'cim-failure'     { 'CimTransportFailure' }
        'other-not-found' { 'CmdletizationQuery_NotFound_TaskPath' }
        'late-query-failure' { if ($script:waits -eq 30) { 'CimTransportFailure' } }
    }
    if ($id) {
        throw [Management.Automation.ErrorRecord]::new(
            [Exception]::new("task query error: $id"), $id,
            [Management.Automation.ErrorCategory]::NotSpecified, $TaskName)
    }
    return $script:task
}
function Write-BridgeServiceLauncher { Event 'refresh-launcher' }
function New-ScheduledTaskAction { throw 'task definition change forbidden' }
function Register-ScheduledTask_ { throw 'task registration forbidden' }
function Register-ScheduledTask { throw 'task registration forbidden' }
function Unregister-ScheduledTask { throw 'task retirement forbidden' }
function Enable-ScheduledTask { throw 'task enablement forbidden' }
function Set-ScheduledTask { throw 'task mutation forbidden' }
function Test-ActiveIsForward { $false }
function Get-RunningProcess { if ($Live) { [pscustomobject]@{Id = 123} } }
function Stop-DaemonProcesses { throw 'daemon stop forbidden' }
"""

_LIFECYCLE_HARNESS = r"""
$SrcVersion = '2'
$LocalBin = Join-Path $PSScriptRoot 'bin'
$publishGlobalBinstubs = $false
$VenvPython = $LinkPython
$VersionedRuntime = $true
$RequireGracefulCutover = $false
$NoService = $false
$ForceTaskRepair = $false
$NonInteractive = $false
$env:COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY = Join-Path $PSScriptRoot 'no-policy.json'
$script:RuntimeConstructionReuse = $false
function Ensure-Uv { $true }
function Initialize-BridgeBootstrapPython {}
function Ensure-UvIndex {}
function Enter-InstallLock { $true }
function Exit-InstallLock { Event 'unlock' }
function Get-PayloadHash { 'fixture-hash' }
function Test-PayloadUnchangedSinceAdmission { $true }
function Test-SlotContentCurrent { [bool]$Current }
function Get-SlotAdmission { 'construct' }
function Invoke-VersionedSlotClean {}
function Invoke-MigrationCheck {}
function Ensure-RuntimeSlotRetention { Event 'retention' }
function Get-ActiveSignature { '' }
function Get-VersionedCurrent { if ($Live) { $SrcVersion } else { '1' } }
function Invoke-UpdateDrainStop { Event 'drain-stop'; throw 'daemon drain forbidden' }
function Invoke-UpdateSlotBuild {
    if (-not (Test-Path -LiteralPath $UpdateMarker)) { throw 'update marker missing during build' }
    Event 'build'
}
function Invoke-InstallSlotBuild { Event 'build' }
function Test-RuntimeHealthy { $true }
function Invoke-VersionedMarkComplete { Event 'complete'; $true }
function Remove-VenvBackup {}
function Invoke-VersionedActivate { Event 'activate'; $true }
function Write-Binstubs { Event 'binstubs' }
function Write-DeployManifest { Event 'manifest' }
function Get-CopilotPersistentEnvironmentVariable { '' }
function Get-ActiveEndpoint { @{Bind = '127.0.0.1'; Port = 13} }
function Test-UpdateLifecycleStillTargetsPredecessor { $true }
function Invoke-Start { Event 'start' }
function Start-ScheduledTask { throw 'unexpected task startup' }
function Confirm-ServingActivation {
    param([int]$WaitSeconds)
    if ($WaitSeconds -ne 180) { throw 'expected the update readiness window' }
    Event 'confirm'
    if ($FailConfirm) { throw 'serving activation failed' }
}
function Invoke-VersionedGc {
    param([string]$KeepPrev)
    if ($KeepPrev -ne '1') { throw 'previous version not protected' }
    Event 'gc'
}
"""

_START_HARNESS = r"""
function Start-ScheduledTask { Event 'task-start' }
function Test-HealthOnce { $TaskKind -eq 'missing-enabled' }
function Get-ActiveEndpoint { @{Bind = '127.0.0.1'; Port = 13} }
function Start-Sleep {
    $script:waits++
    if ($TaskKind -eq 'disabled-during-wait') { $script:task.State = 'Disabled' }
}
"""


def _run(
    tmp_path: Path,
    command: Literal["Invoke-Update", "Invoke-Install", "Invoke-Provision",
                     "Ensure-ScheduledTask", "Invoke-Start"],
    task: str,
    *options: str,
    policy: str = "preserve",
) -> subprocess.CompletedProcess[str]:
    host = _POWERSHELL
    assert host is not None
    script = tmp_path / "harness.ps1"
    (tmp_path / "python.ps1").write_text(
        "if ($args -contains 'service') { Write-Host 'event:direct-start' }\n"
        "if ($args -contains '--probe-serving') { Write-Host 'event:probe' }\n"
        "$global:LASTEXITCODE = 0\n",
        encoding="utf-8-sig",
    )
    names: tuple[str, ...]
    if command == "Invoke-Start":
        harness = _START_HARNESS
        names = ("Invoke-Start",)
    else:
        harness = _LIFECYCLE_HARNESS
        names = _LIFECYCLE_FUNCTIONS
    script.write_text(
        "\n".join([
            _TASK_HARNESS, harness,
            *(_extract_function(name) for name in (*_TASK_FUNCTIONS, *_MARKER_FUNCTIONS, *names)),
            command,
        ]),
        encoding="utf-8-sig",
    )
    result = subprocess.run(
        [host, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(script), "-TaskKind", task, "-Policy", policy, *options],
        capture_output=True, text=True, timeout=30, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    marker = tmp_path / "runtime" / "update-in-progress"
    assert not marker.exists()
    assert not marker.with_name("update-in-progress.refcount").exists()
    return result


def _events(result: subprocess.CompletedProcess[str]) -> list[str]:
    return [line.removeprefix("event:") for line in result.stdout.splitlines() if line.startswith("event:")]


@pytest.mark.parametrize("task", _DISABLED_TASKS)
def test_cold_update_selects_runtime_but_preserves_disabled_hold(tmp_path: Path, task: str) -> None:
    result = _run(tmp_path, "Invoke-Update", task, policy="enabled")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _events(result) == [*_PUBLICATION, "query", "refresh-launcher", "query", "gc"]
    assert "left disabled; startup hold preserved" in result.stdout
    assert "runtime built and selected; service start inhibited" in result.stdout
    assert "Update complete (runtime selected; service start inhibited by disabled scheduled task)" in result.stdout


@pytest.mark.parametrize("task", ["enabled", "absent"])
@pytest.mark.parametrize("fail_confirm", [False, True])
def test_cold_update_confirms_actual_start_before_gc(tmp_path: Path, task: str, fail_confirm: bool) -> None:
    options = ("-FailConfirm",) if fail_confirm else ()
    result = _run(tmp_path, "Invoke-Update", task, *options)
    events = [event for event in _events(result) if event not in {"query", "refresh-launcher"}]
    assert events == [*_PUBLICATION, "start", "confirm", *([] if fail_confirm else ["gc"])]
    if fail_confirm:
        assert result.returncode != 0
        assert "serving activation failed" in result.stderr
        assert "Update complete" not in result.stdout
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Update complete" in result.stdout.splitlines()


@pytest.mark.parametrize("task", ["enabled", "settings-disabled", "absent"])
def test_current_update_does_not_cold_start(tmp_path: Path, task: str) -> None:
    result = _run(tmp_path, "Invoke-Update", task, "-Current")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _events(result) == ["retention", "query", "refresh-launcher", "probe", "manifest", "unlock"]
    assert ("left disabled; startup hold preserved" in result.stdout) is (task == "settings-disabled")


@pytest.mark.parametrize("task", _DISABLED_TASKS)
def test_classic_update_refuses_before_draining_live_daemon(tmp_path: Path, task: str) -> None:
    result = _run(tmp_path, "Invoke-Update", task, "-Live")
    assert result.returncode != 0
    assert "refusing classic stop-and-restart while service activation is inhibited" in result.stderr
    assert _events(result) == ["query"]
    assert "Update complete" not in result.stdout


@pytest.mark.parametrize("task", _DISABLED_TASKS)
def test_install_selects_runtime_without_starting_disabled_task(tmp_path: Path, task: str) -> None:
    result = _run(tmp_path, "Invoke-Install", task, policy="enabled")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _events(result) == [*_PUBLICATION, "query", "refresh-launcher", "query"]
    assert "left disabled; startup hold preserved" in result.stdout
    assert "runtime installed and selected; service start inhibited" in result.stdout


@pytest.mark.parametrize("policy", ["absent", "preserve", "enabled"])
def test_scheduling_cannot_erase_settings_only_hold(tmp_path: Path, policy: str) -> None:
    result = _run(tmp_path, "Ensure-ScheduledTask", "settings-disabled", policy=policy)
    assert _events(result) == ["query"]
    if policy == "absent":
        assert result.returncode != 0
        assert "clear that intent explicitly before task retirement" in result.stderr
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "left disabled; startup hold preserved" in result.stdout


def test_provision_leaves_settings_only_hold_in_place(tmp_path: Path) -> None:
    result = _run(tmp_path, "Invoke-Provision", "settings-disabled", policy="enabled")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _events(result) == ["retention", "query", "unlock"]
    assert "startup hold preserved" in result.stdout


@pytest.mark.parametrize("task", _QUERY_FAILURES)
def test_query_failure_does_not_allow_direct_start(tmp_path: Path, task: str) -> None:
    result = _run(tmp_path, "Invoke-Start", task)
    assert result.returncode != 0
    assert "task query error:" in result.stderr
    assert _events(result) == ["query"]


@pytest.mark.parametrize(
    ("task", "error"),
    [
        ("disabled-during-wait", "was disabled during startup wait; refusing direct-start fallback"),
        ("late-query-failure", "task query error: CimTransportFailure"),
    ],
)
def test_logon_timeout_rechecks_task_before_direct_start(tmp_path: Path, task: str, error: str) -> None:
    result = _run(tmp_path, "Invoke-Start", task)
    assert result.returncode != 0
    assert error in result.stderr
    assert _events(result) == ["query", "task-start", "query"]


@pytest.mark.parametrize("task", _DISABLED_TASKS)
def test_start_refuses_disabled_task(tmp_path: Path, task: str) -> None:
    result = _run(tmp_path, "Invoke-Start", task)
    assert result.returncode != 0
    assert _START_REFUSAL in result.stderr
    assert _events(result) == ["query"]


def test_start_accepts_task_without_enabled_projection(tmp_path: Path) -> None:
    result = _run(tmp_path, "Invoke-Start", "missing-enabled")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _events(result) == ["query", "task-start"]
