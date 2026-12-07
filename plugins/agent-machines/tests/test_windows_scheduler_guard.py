"""Execute unwired guards using inert task providers, never a native scheduler."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from agent_procutil import no_window_kwargs

from agent_machines import fleet_update_tasks, self_update_tasks
from agent_machines import scheduler_retirement as retirement
from agent_machines.windows_scheduler_guard import windows_present_task_guard_script
from agent_machines.windows_scheduler_query import windows_task_query_script

from ._scheduler_safety_helpers import powershell_task_provider
from .test_windows_scheduler_presence import _PROVIDER

HOME = Path("C:/Users/Example's \u2019 User")
USER = r"EXAMPLE\User"


def observation_provider(tasks: ModuleType, home: Path, *, user: str = USER) -> str:
    return (
        _PROVIDER
        + "\n$stage = ''; $failure = ''; $returnedPath = '\\'\n"
        + powershell_task_provider(
            tasks, home, user_id=user,
            start_boundary=(
                "2026-01-02T04:00:00" if tasks is fleet_update_tasks
                else "2026-01-02T03:00:00"
            ),
        )
    )


def run_mutation_script(
    host: str, script: str, kind: str, tmp_path: Path,
) -> subprocess.CompletedProcess[str]:
    from agent_machines import fleet_update_state, self_update_state
    from agent_machines.windows_scheduler_query import _ps_literal

    state = fleet_update_state if kind == "fleet" else self_update_state
    script = script.replace(
        _ps_literal(state.mutex_name("sweep")), _ps_literal("ce-test-" + tmp_path.name),
    )
    runtime = tmp_path / "ipc"
    runtime.mkdir(mode=0o700, exist_ok=True)
    return subprocess.run(
        [host, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=10,
        env={**os.environ, "XDG_RUNTIME_DIR": str(runtime)}, **no_window_kwargs(),
    )


@pytest.mark.parametrize("kind", ["fleet", "self"])
@pytest.mark.parametrize("present", [False, True])
def test_adapter_observes_principal_independently_and_retires_under_fresh_guard(
    tmp_path: Path, powershell: str, monkeypatch: pytest.MonkeyPatch, kind: str, present: bool,
) -> None:
    from agent_machines.fleet_update import CommandResult
    from agent_machines.windows_scheduler_query import _ps_literal

    tasks = fleet_update_tasks if kind == "fleet" else self_update_tasks
    monkeypatch.setattr(tasks, "sys", SimpleNamespace(platform="win32"))
    scripts: list[str] = []
    provider = observation_provider(tasks, tmp_path)
    if not present:
        provider += "\n$stage = 'task'; $failure = '-2147024894'\n"

    def runner(argv: list[str], **kwargs: object) -> CommandResult:
        script = argv[-1]
        scripts.append(script)
        inert = script.replace(
            "[System.Security.Principal.WindowsIdentity]::GetCurrent().Name", _ps_literal(USER),
        )
        remove = """
function Unregister-ScheduledTask {
  [CmdletBinding(SupportsShouldProcess=$true)]
  param([string]$TaskName, [string]$TaskPath)
  [Console]::Error.WriteLine('removed=' + $TaskPath + $TaskName)
}
"""
        result = run_mutation_script(powershell, provider + remove + inert, kind, tmp_path)
        if "Unregister-ScheduledTask" in script:
            assert (f"removed=\\{tasks.TIER_SPECS['sweep'].task_name}" in result.stderr) is present
        return CommandResult(argv, result.returncode, result.stdout, result.stderr)

    snapshot = tasks.query_scheduled_task(
        "sweep", home=tmp_path, runner=runner, resolve_binary=lambda name: name,
    )
    assert snapshot.matching is present and snapshot.observed_user == USER
    result = tasks.unregister_scheduled_task(
        "sweep", home=tmp_path, runner=runner, resolve_binary=lambda name: name,
    )
    assert result.returncode == 0, result.output
    assert len(scripts) == 3


@pytest.mark.parametrize("case", ["absent", "denied", "different_user", "missing_user"])
def test_composed_observation_keeps_absence_and_principal_evidence_independent(
    tmp_path: Path, powershell: str, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from agent_machines.fleet_update import CommandResult
    from agent_machines.windows_scheduler_query import _ps_literal

    tasks = fleet_update_tasks
    monkeypatch.setattr(tasks, "sys", SimpleNamespace(platform="win32"))
    provider = observation_provider(tasks, tmp_path, user=r"EXAMPLE\Foreign")
    if case in {"absent", "denied"}:
        failure = "-2147024894" if case == "absent" else "-2147024891"
        provider += f"\n$stage = 'task'; $failure = '{failure}'\n"
        provider += "\nfunction Get-ScheduledTask { throw 'UNEXPECTED DEFINITION QUERY' }\n"

    def runner(argv: list[str], **kwargs: object) -> CommandResult:
        script = argv[-1].replace(
            "[System.Security.Principal.WindowsIdentity]::GetCurrent().Name",
            _ps_literal("" if case == "missing_user" else USER),
        )
        result = run_script(powershell, provider + script)
        assert "UNEXPECTED DEFINITION QUERY" not in result.stderr
        return CommandResult(argv, result.returncode, result.stdout, result.stderr)

    if case in {"denied", "missing_user"}:
        with pytest.raises(RuntimeError):
            tasks.query_scheduled_task(
                "sweep", home=tmp_path, runner=runner, resolve_binary=lambda name: name,
            )
        return
    snapshot = tasks.query_scheduled_task(
        "sweep", home=tmp_path, runner=runner, resolve_binary=lambda name: name,
    )
    assert snapshot.present is (case != "absent")
    assert snapshot.observed_user == USER
    assert not snapshot.matching
    if case == "different_user":
        assert snapshot.user_id == r"EXAMPLE\Foreign"
        with pytest.raises(retirement.RetirementRefused):
            retirement.windows_retirement_script("fleet", tasks, "sweep", snapshot, home=tmp_path)


@pytest.mark.parametrize("case", ["changed_task", "changed_principal", "new_lock", "new_task"])
def test_composed_mutation_guard_refuses_changes_before_effect(
    tmp_path: Path, powershell: str, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from agent_machines.windows_scheduler_query import (
        _ps_literal, windows_scheduler_observation_script,
    )

    tasks = fleet_update_tasks
    monkeypatch.setattr(tasks, "sys", SimpleNamespace(platform="win32"))
    provider = observation_provider(tasks, tmp_path)
    identity = "[System.Security.Principal.WindowsIdentity]::GetCurrent().Name"
    query = windows_scheduler_observation_script(tasks.TIER_SPECS["sweep"].task_name)
    result = run_script(powershell, provider + query.replace(identity, _ps_literal(USER)))
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    if case == "new_task":
        payload["present"] = False
    snapshot = tasks._snapshot_from_payload("sweep", payload, home=tmp_path)
    script = retirement.windows_retirement_script(
        "fleet", tasks, "sweep", snapshot, home=tmp_path,
    )
    if case == "new_lock":
        from agent_machines.fleet_update_state import lock_path

        path = lock_path("sweep", tmp_path)
        path.parent.mkdir(parents=True)
        path.write_text('{"pid":123}', encoding="utf-8")
    elif case == "changed_task":
        provider = observation_provider(tasks, tmp_path, user=r"EXAMPLE\Foreign")
    current_user = r"EXAMPLE\Other" if case == "changed_principal" else USER
    script = script.replace(identity, _ps_literal(current_user))
    result = run_mutation_script(
        powershell, provider
        + "\nfunction Unregister-ScheduledTask { throw 'UNSAFE MUTATION' }\n"
        + script,
        "fleet", tmp_path,
    )
    assert result.returncode != 0
    assert "UNSAFE MUTATION" not in result.stderr
    assert "changed" in result.stderr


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
