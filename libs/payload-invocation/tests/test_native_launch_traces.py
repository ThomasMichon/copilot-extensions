"""PowerShell retained launch evidence without running the Manager journal."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, cast

import pytest

from test_command_evidence import ROOT, _run
from test_command_evidence import payload as command_payload

payload = command_payload
LAUNCHER = ROOT / "worktree-manager/bin/launch-session.ps1"


def _quote(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _section(start: str, end: str | None = None) -> str:
    source = LAUNCHER.read_text(encoding="utf-8")
    first = source.index(start)
    last = source.index(end, first) if end else len(source)
    return source[first:last].replace("$PSScriptRoot", _quote(LAUNCHER.parent))


@pytest.fixture(params=["powershell", "pwsh"])
def host(request: pytest.FixtureRequest) -> str:
    if os.name != "nt":
        pytest.skip("native Windows permissions and PowerShell control")
    executable = shutil.which(str(request.param))
    if not executable:
        pytest.skip(f"{request.param} unavailable")
    return executable


def _launch(
    host: str, payload: tuple[Path, dict[str, str]], source: str,
) -> subprocess.CompletedProcess[bytes]:
    # Extract actual launcher functions only. No operational launch, update,
    # process registration, policy mutation or Manager SQLite write is executed.
    provider = ROOT / "libs/process-telemetry/src/process_telemetry/native/command-errors.ps1"
    permissions = ROOT / "libs/agent-procutil/src/agent_procutil/private_paths.ps1"
    setup_log = Path(payload[1]["HOME"]) / "synthetic-setup.log"
    script = (
        "$ErrorActionPreference='Stop'; $tokens=$null; $errors=$null; "
        f"$text=[IO.File]::ReadAllText({_quote(LAUNCHER)},[Text.Encoding]::UTF8); "
        "$ast=[Management.Automation.Language.Parser]::ParseInput($text,[ref]$tokens,[ref]$errors); "
        "$names=@('Write-RetainedLaunchTrace','Initialize-RetainedLaunchTrace','Invoke-SetupCommand',"
        "'Write-ActivityLog','Write-AwMuxFailure','Join-AwExistingPsmuxSession'); "
        "$functions=($ast.FindAll({param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] "
        "-and $node.Name -in $names},$false) | ForEach-Object { $_.Extent.Text }) -join \"`n\"; "
        "$tokens=$null; $errors=$null; "
        "[void][Management.Automation.Language.Parser]::ParseInput($functions,[ref]$tokens,[ref]$errors); "
        "if($errors.Count -or -not $functions){throw 'Native trace functions invalid'}; "
        "Invoke-Expression $functions; "
        "$script:LaunchId='fixture-launch'; $script:LaunchAdmitted=$false; "
        "$script:RetainedTraceSequence=0L; $script:LaunchTimer=[Diagnostics.Stopwatch]::StartNew(); "
        "$script:RetainedTraceLinks=@{launch_id='fixture-launch';attempt_id='fixture-attempt'}; "
        "$script:RetainedTraceEvents=[Collections.Generic.List[hashtable]]::new(); "
        "$script:RetainedTraceWriter=$null; $script:RetainedTraceWarned=$false; "
        "$script:RetainedTraceFinished=$false; "
        "$script:RetainedTracePermissions=$null; "
        "$VenvPython=$null; function Resolve-RuntimePython { return $null }; "
        f"$script:FixtureLog={_quote(setup_log)}; "
        "function Write-SetupLog { param([string]$Message,[string]$Level,[double]$Seconds,[string]$Scope) "
        "[IO.File]::AppendAllText($script:FixtureLog,$Message+\"`n\") }; "
        "function Write-SetupStatus { param([string]$Message,[string]$Level,[double]$Seconds,"
        "[string]$Scope,[string]$State,[switch]$Completed) }; "
        "function Test-AutomaticMaintenance { return $true }; "
        f"$support=[pscustomobject]@{{version=1;available=$true;powershell={_quote(provider)};"
        f"permissions={_quote(permissions)}}}; "
        + source
    )
    return subprocess.run(
        [host, "-NoProfile", "-NonInteractive", "-Command", script],
        env=payload[1], input=b"unarchived stdin canary", capture_output=True,
        check=False, timeout=30, creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
    )


def _traces(payload: tuple[Path, dict[str, str]]) -> list[dict[str, Any]]:
    result = _run(payload, "traces", "--launch-id", "fixture-launch")
    assert result.returncode == 0 and not result.stderr, result.stderr
    return cast(list[dict[str, Any]], json.loads(result.stdout)["records"])


def test_admitted_launcher_buffers_real_times_and_setup_outcomes(
    host: str, payload: tuple[Path, dict[str, str]],
) -> None:
    result = _launch(host, payload, (
        "Write-RetainedLaunchTrace 'launcher-start'; "
        "Write-RetainedLaunchTrace 'resolve-start'; "
        "if(Test-Path (Join-Path $env:USERPROFILE '.copilot-extensions')){throw 'Pre-admission persistence'}; "
        "$script:LaunchAdmitted=$true; Initialize-RetainedLaunchTrace $support; "
        "Write-RetainedLaunchTrace 'target-admitted'; "
        "$global:LASTEXITCODE=41; "
        "$answer=Invoke-SetupCommand -CommandArgv @($env:ComSpec,'/d','/c','echo private-output-canary & exit 23') "
        "-Scope 'private-scope-canary' -Label 'private-label-canary'; "
        "if($answer -ne 23){throw 'Changed setup result'}; "
        "$answer=Invoke-SetupCommand -CommandArgv @('missing-fixture-executable') "
        "-Scope 'private-scope-canary' -Label 'private-label-canary'; "
        "if($answer -ne 1){throw 'Changed spawn failure'}; "
        "$global:LASTEXITCODE=41; Write-RetainedLaunchTrace 'launcher-returned' -ExitCode 23; "
        "Write-RetainedLaunchTrace 'launcher-unknown' -ExitCode 70; "
        "if($LASTEXITCODE -ne 41){throw 'Changed caller result'}; exit 23"
    ))
    assert result.returncode == 23 and not result.stdout and not result.stderr, result.stderr
    records = _traces(payload)
    root = sorted((r for r in records if r["correlation_id"] == "fixture-launch"), key=lambda r: r["sequence"])
    assert [r["code"] for r in root] == [
        "launcher-start", "resolve-start", "target-admitted", "launcher-returned",
    ]
    assert [r["sequence"] for r in root] == [0, 1, 2, 3]
    children = [r for r in records if r.get("parent_id") == "fixture-launch"]
    assert len(children) == 4
    assert {r["exit_code"] for r in children if r["event"] == "finish"} == {1, 23}
    assert len({r["correlation_id"] for r in children}) == 2
    assert all(r["attempt_id"] == "fixture-attempt" for r in records)
    assert "private-" not in json.dumps(records)
    assert root[0]["ts"] <= root[2]["ts"]


def test_nonadmitted_launcher_creates_no_diagnostics(
    host: str, payload: tuple[Path, dict[str, str]],
) -> None:
    result = _launch(host, payload, (
        "Write-RetainedLaunchTrace 'launcher-start'; Initialize-RetainedLaunchTrace $support; "
        "Write-RetainedLaunchTrace 'launcher-unknown' -ExitCode 70; exit 70"
    ))
    assert result.returncode == 70 and not result.stdout and not result.stderr, result.stderr
    assert not (Path(payload[1]["HOME"]) / ".copilot-extensions").exists()
    assert not (Path(payload[1]["HOME"]) / "synthetic-setup.log").exists()


def test_missing_provider_and_unsafe_storage_keep_results_and_streams(
    host: str, payload: tuple[Path, dict[str, str]],
) -> None:
    result = _launch(host, payload, (
        "$script:LaunchAdmitted=$true; Initialize-RetainedLaunchTrace $null; "
        "$global:LASTEXITCODE=37; Write-RetainedLaunchTrace 'launcher-start'; "
        "if($LASTEXITCODE -ne 37){throw 'Changed primary result'}; "
        "$support.available=$true; Initialize-RetainedLaunchTrace $support; "
        "$script:RetainedTraceLinks.prompt='private-prompt-canary'; "
        "Write-RetainedLaunchTrace 'launcher-start'; "
        "[Console]::OpenStandardInput().CopyTo([Console]::OpenStandardOutput()); exit 37"
    ))
    assert result.returncode == 37 and not result.stderr, result.stderr
    assert result.stdout == b"unarchived stdin canary"
    assert _traces(payload) == []
    log = (Path(payload[1]["HOME"]) / "synthetic-setup.log").read_text(encoding="utf-8-sig")
    assert "Retained command trace unavailable" in log
    assert "private-prompt-canary" not in log


def test_native_contention_is_nonblocking_and_interrupted_records_survive(
    host: str, payload: tuple[Path, dict[str, str]],
) -> None:
    result = _launch(host, payload, (
        "Write-RetainedLaunchTrace 'launcher-start'; "
        "$script:LaunchAdmitted=$true; Initialize-RetainedLaunchTrace $support; "
        "$directory=Join-Path $env:USERPROFILE '.copilot-extensions\\logs\\diagnostics\\commands'; "
        ". ([string]$support.permissions); "
        "$lock=Open-CEPrivateFile (Join-Path $directory '.command-errors.lock') -TokenOwner; "
        "$lock.Lock(1073741824,1); "
        "try { "
        "$timer=[Diagnostics.Stopwatch]::StartNew(); Write-RetainedLaunchTrace 'target-admitted'; "
        "if($timer.Elapsed.TotalSeconds -ge 1){throw 'Trace waited for custody'} "
        "} finally { $lock.Dispose() }; "
        "$active=Join-Path $directory 'command-errors.jsonl'; "
        "[IO.File]::AppendAllText($active,'{\"interrupted\":'); "
        "Write-RetainedLaunchTrace 'launcher-unknown' -ExitCode 70; "
        "exit 70"
    ))
    assert result.returncode == 70 and not result.stdout and not result.stderr, result.stderr
    records = sorted(_traces(payload), key=lambda r: r["sequence"])
    assert [r["sequence"] for r in records] == [0, 2]
    assert records[-1]["event"] == "unknown"
    assert records[-1]["completeness"] == "incomplete"
    directory = Path(payload[1]["HOME"]) / ".copilot-extensions/logs/diagnostics/commands"
    archives = list(directory.glob("command-errors.*.jsonl"))
    assert len(archives) == 1
    assert archives[0].read_bytes().endswith(b'{"interrupted":')


@pytest.mark.parametrize("outcome,exit_code", [
    ("returned", 0), ("failed", 23), ("interrupted", 130), ("nested", 0),
])
def test_existing_mux_join_retains_observed_attachment_not_backend_acceptance(
    host: str, payload: tuple[Path, dict[str, str]], outcome: str, exit_code: int,
) -> None:
    result = _launch(host, payload, (
        "$script:LaunchAdmitted=$true; Initialize-RetainedLaunchTrace $support; "
        "Write-RetainedLaunchTrace 'launcher-start'; "
        "$plan=@{worktree_id='fixture-worktree'}; $sessName='private-session-canary'; "
        f"$nested=${str(outcome == 'nested').lower()}; "
        "function Assert-AwColdResume {}; function Set-AwSessionOptionsSafe {}; "
        "function Invoke-AwPsmuxPassthroughSafe {}; function Set-AwPsmuxServerPrioritySafe {}; "
        "function Invoke-AwMuxCompanionBindSafe {}; function Invoke-ManagedMuxRegister {}; "
        "function Reset-SshConptyViewport {}; function Set-PsmuxLastSession {}; "
        "function Invoke-AwPsmuxAttach { "
        + ("Write-Error -Exception ([Management.Automation.PipelineStoppedException]::new("
           "'private-error-canary')) -Message 'private-error-canary' -ErrorAction Stop"
           if outcome == "interrupted" else
           f"$global:LASTEXITCODE={exit_code}")
        + " }; Join-AwExistingPsmuxSession"
    ))
    assert result.returncode == exit_code, result.stdout + result.stderr
    records = sorted(_traces(payload), key=lambda r: r["sequence"])
    expected = ["launcher-start", "mux-session-ready"]
    if outcome != "nested":
        expected += ["mux-attach-start", "mux-attach-returned"]
    if exit_code:
        expected += ["mux-attach-failed"]
    assert [r["code"] for r in records] == expected + ["launcher-returned"]
    assert records[-1]["exit_code"] == exit_code
    assert "private-" not in json.dumps(records)
    assert all(r["event"] != "finish" for r in records[:-1])


@pytest.mark.parametrize("outcome,exit_code,attempts", [
    ("created", 0, 1), ("rejected", 3, 3), ("unknown", 3, 1), ("lost", 1, 1),
])
def test_actual_mux_creation_tail_retains_retries_and_uncertainty_without_replay(
    host: str, payload: tuple[Path, dict[str, str]],
    outcome: str, exit_code: int, attempts: int,
) -> None:
    creation = _section(
        "    $savedPsmuxSession = ", "# \u2500\u2500 Direct launch",
    )
    result = _launch(host, payload, (
        "$script:LaunchAdmitted=$true; Initialize-RetainedLaunchTrace $support; "
        "Write-RetainedLaunchTrace 'launcher-start'; "
        "$plan=[pscustomobject]@{worktree_id='fixture-worktree';work_dir=$env:HOME}; "
        "$sessName='private-session-canary'; $nested=$true; $ahpArgs=@(); "
        "$muxCore=@{python='unused'}; $cmd=@('unarchived-command'); $envFlags=@(); "
        "$paneWrapper=Join-Path $env:HOME 'missing-fixture-wrapper'; "
        "function Assert-AwColdResume {}; function Read-AwMuxRetryChoice {return $false}; "
        "function Start-Sleep {}; function Set-AwSessionOptionsSafe {}; "
        "function Invoke-AwPsmuxPassthroughSafe {}; function Set-AwPsmuxServerPrioritySafe {}; "
        "function Invoke-AwMuxCompanionBindSafe {}; function Invoke-ManagedMuxRegister {}; "
        "function Invoke-SeedDeliverySafe {}; "
        "function Stop-AwOwnedPsmuxSession {throw 'Unexpected shared mux cleanup'}; "
        "function Enter-AwMuxCreation {throw 'Retried through a different creation owner'}; "
        "function Invoke-AwMuxCoreCreation { "
        + ("throw 'private-lost-reply-canary'" if outcome == "lost" else f"return '{outcome}'")
        + " }; if($true){\n" + creation
    ))
    assert result.returncode == exit_code, result.stdout + result.stderr
    records = sorted(_traces(payload), key=lambda r: r["sequence"])
    codes = [r["code"] for r in records]
    assert codes.count("mux-create-start") == attempts
    uncertain = outcome in ("unknown", "lost")
    assert codes.count("mux-create-unconfirmed" if uncertain else "mux-create-returned") == attempts
    assert ("mux-session-ready" in codes) is (outcome == "created")
    assert codes[-1] == ("launcher-unknown" if uncertain else "launcher-returned")
    assert records[-1]["exit_code"] == exit_code
    assert sum(r["phase"] == "completion" for r in records) == 1
    assert records[-1]["completeness"] == ("incomplete" if uncertain else "metadata-only")
    assert "private-" not in json.dumps(records)


@pytest.mark.parametrize("outcome,exit_code", [
    ("returned", 37), ("interrupted", 130), ("unhandled", 70),
])
def test_actual_direct_tail_preserves_streams_and_never_finishes_a_crashed_handoff(
    host: str, payload: tuple[Path, dict[str, str]], outcome: str, exit_code: int,
) -> None:
    trap = _section("trap {", "\n# --recovery:")
    direct = _section('Write-SetupLog "Handing off to setup script:')
    result = _launch(host, payload, (
        "$script:LaunchAdmitted=$true; Initialize-RetainedLaunchTrace $support; "
        "Write-RetainedLaunchTrace 'launcher-start'; "
        "$plan=@{worktree_id='fixture-worktree';post_exit=$false}; $ahpArgs=@(); "
        "$cmd=@('Invoke-FixtureChild','private-argument-canary'); "
        "function Invoke-FixtureChild { "
        + ("[Console]::OpenStandardInput().CopyTo([Console]::OpenStandardOutput()); "
           "[Console]::Error.WriteLine('unarchived stderr canary'); $global:LASTEXITCODE=37"
           if outcome == "returned" else
           "Write-Error -Exception ([Management.Automation.PipelineStoppedException]::new("
           "'private-error-canary')) -Message 'private-error-canary' -ErrorAction Stop"
           if outcome == "interrupted" else
           "throw 'private-error-canary'")
        + " }; \n" + trap + "\n" + direct
    ))
    assert result.returncode == exit_code, result.stdout + result.stderr
    if outcome == "returned":
        assert b"unarchived stdin canary" in result.stdout
        assert b"unarchived stderr canary" in result.stderr
    records = sorted(_traces(payload), key=lambda r: r["sequence"])
    codes = [r["code"] for r in records]
    assert codes[:2] == ["launcher-start", "direct-start"]
    if outcome == "unhandled":
        assert "direct-returned" not in codes and "launcher-returned" not in codes
        assert "launcher-unknown" in codes
    else:
        assert codes == ["launcher-start", "direct-start", "direct-returned", "launcher-returned"]
    terminal = [r for r in records if r["phase"] == "completion"]
    assert len(terminal) == 1 and terminal[0]["exit_code"] == exit_code
    assert "canary" not in json.dumps(records)
