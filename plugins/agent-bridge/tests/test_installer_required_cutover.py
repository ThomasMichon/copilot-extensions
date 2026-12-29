"""Execute guarded installer cutover branches without controlling host services."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _function(shell: str, name: str) -> str:
    text = (_SCRIPTS / f"install.{shell}").read_text(encoding="utf-8")
    prefix = f"{name}() {{" if shell == "sh" else f"function {name} {{"
    start = text.index(prefix)
    return text[start:text.index("\n}\n", start) + 2]


def _shell_executable(shell: str) -> str:
    if shell == "sh" and os.name == "nt":
        git = shutil.which("git")
        bash = Path(git).parent.parent / "bin" / "bash.exe" if git else None
        if bash is None or not bash.is_file():
            pytest.skip("Git Bash is unavailable in this environment")
        return str(bash)
    executable = shutil.which("bash" if shell == "sh" else "pwsh")
    if not executable:
        pytest.skip(f"{shell} is unavailable in this environment")
    return executable


def _run(
    tmp_path: Path, shell: str, script: str, *args: str,
) -> subprocess.CompletedProcess[str]:
    executable = _shell_executable(shell)
    path = tmp_path / f"exercise.{shell}"
    path.write_text(script, encoding="utf-8", newline="\n")
    prefix = [] if shell == "sh" else ["-NoProfile", "-NonInteractive", "-File"]
    return subprocess.run(
        [executable, *prefix, path.as_posix(), *args], capture_output=True, text=True,
        timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )


@pytest.mark.parametrize("shell", ["sh", "ps1"])
@pytest.mark.parametrize("action", ["update", "install", "stop"])
def test_required_cutover_argument_is_bound_and_validated(
    tmp_path: Path, shell: str, action: str,
) -> None:
    text = (_SCRIPTS / f"install.{shell}").read_text(encoding="utf-8")
    if shell == "sh":
        source = text[text.index('ACTION="${1:-status}"'):text.index('. "$SCRIPT_DIR/installer-bootstrap.sh"')]
        script = "set -eu\n" + source + '\necho "BOUND:$REQUIRE_GRACEFUL_CUTOVER"\n'
        flag = "--require-graceful-cutover"
    else:
        source = text[text.index("[CmdletBinding()]"):text.index("if ($env:COPILOT_EXTENSIONS_HUMAN_UTF8")]
        start = text.index("if ($RequireGracefulCutover -and $Action")
        source += text[start:text.index("\n}\n", start) + 2]
        script = source + '\nWrite-Output "BOUND:$RequireGracefulCutover"\n'
        flag = "-RequireGracefulCutover"
    result = _run(tmp_path, shell, script, action, flag)
    assert (result.returncode == 0) is (action == "update"), result.stdout + result.stderr
    assert ("BOUND:" in result.stdout) is (action == "update")


def _helper_script(
    tmp_path: Path, shell: str, output: str, rc: int, *, ordinary: bool = False,
    readiness: str | None = None, readiness_rc: int | None = None,
) -> str:
    _shell_executable(shell)
    if shell == "sh":
        (tmp_path / "bin").mkdir(exist_ok=True)
        python = tmp_path / "bin" / "python"
        if os.name == "nt":
            python.write_text(
                f"#!/bin/sh\nexec {shlex.quote(Path(sys.executable).as_posix())} \"$@\"\n",
                encoding="utf-8", newline="\n",
            )
        else:
            python.symlink_to(sys.executable)
        return "\n".join([
            "set -euo pipefail",
            f"VENV_DIR={shlex.quote(tmp_path.as_posix())}",
            '_ok() { :; }; _fail() { echo "$1"; }',
            f"ordinary={int(ordinary)}",
            "_bridge_cli() {",
            '[[ "$*" != *--force* ]] || return 99',
            'if [[ "$*" == *--probe-serving* ]]; then',
            f'printf "%s" {shlex.quote(readiness if readiness is not None else output)}',
            f'return {rc if readiness_rc is None else readiness_rc}',
            'elif [[ "$ordinary" == 1 ]]; then',
            '[[ "$*" != *--require-live-predecessor* ]] || return 99',
            f'printf "%s" {shlex.quote(output)}',
            'else',
            '[[ "$*" == "deploy --require-live-predecessor --json --health-timeout 180 --drain-timeout 300" ]] || return 99',
            f'printf "%s" {shlex.quote(output)}',
            'fi',
            f"return {rc}; }}",
            _function(shell, "_confirm_serving_activation"),
            _function(shell, "_required_graceful_cutover"),
            f"if _required_graceful_cutover {'ordinary' if ordinary else ''}; then echo accepted; else echo rejected; fi",
        ])
    return "\n".join([
        "Set-StrictMode -Version 2.0",
        "$ErrorActionPreference = 'Stop'; $LinkPython = 'FakePython'",
        "function Write-Ok { param($m) }; function Write-Warn { param($m) Write-Host $m }",
        "function FakePython {",
        "if ($args -contains '--force') { throw 'unsafe deploy arguments' }",
        f"if ($args -notcontains '--probe-serving' -and (($args -contains '--require-live-predecessor') -eq ${str(ordinary).lower()})) {{ throw 'wrong predecessor mode' }}",
        f"$global:LASTEXITCODE = if ($args -contains '--probe-serving') {{ {rc if readiness_rc is None else readiness_rc} }} else {{ {rc} }}",
        "if ($args -contains '--probe-serving') { '" + (readiness if readiness is not None else output).replace("'", "''") + "' }",
        "else { '" + output.replace("'", "''") + "' }",
        "}",
        _function(shell, "Confirm-ServingActivation"),
        _function(shell, "Invoke-RequiredGracefulCutover"),
        f"try {{ Invoke-RequiredGracefulCutover {'-Ordinary' if ordinary else ''}; 'accepted' }} catch {{ Write-Host $_; 'rejected' }}",
    ])


@pytest.mark.parametrize("unavailable", ["windows", "missing-shell"])
def test_helper_checks_shell_before_creating_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unavailable: str,
) -> None:
    from types import SimpleNamespace

    module = sys.modules[__name__]
    if unavailable == "windows":
        monkeypatch.setattr(module, "os", SimpleNamespace(name="nt"))
        monkeypatch.setattr(shutil, "which", lambda _: None)
    else:
        monkeypatch.setattr(shutil, "which", lambda _: None)
    before = set(tmp_path.iterdir())
    with pytest.raises(pytest.skip.Exception):
        _helper_script(tmp_path, "sh", '{"ok":true}', 0)
    assert set(tmp_path.iterdir()) == before
    assert not (tmp_path / "bin").exists()


@pytest.mark.parametrize("shell", ["sh", "ps1"])
@pytest.mark.parametrize("ordinary", [False, True])
@pytest.mark.parametrize("output,rc,accepted", [
    ('{"ok":true}', 0, True),
    ('{\n"ok":true\n}', 0, True),
    ('{"ok":true}', 1, False),
    ('{"ok":false}', 0, False),
    ('{"ok":"true"}', 0, False),
    ('{"ok":1}', 0, False),
    ('{"ok":true,"skipped":true}', 0, False),
    ('{"other":true}', 0, False),
    ('[{"ok":true}]', 0, False),
    ('{"ok":false}\n{"ok":true}', 0, False),
    ("not json", 0, False),
    ("", 0, False),
])
def test_required_cutover_requires_boolean_success_and_zero_exit(
    tmp_path: Path, shell: str, output: str, rc: int, accepted: bool, ordinary: bool,
) -> None:
    result = _run(tmp_path, shell, _helper_script(tmp_path, shell, output, rc, ordinary=ordinary))
    assert result.returncode == 0, result.stdout + result.stderr
    assert ("accepted" if accepted else "rejected") in result.stdout.splitlines()


@pytest.mark.parametrize("shell", ["sh", "ps1"])
@pytest.mark.parametrize("readiness,rc", [
    ('{"ok":false}', 0), ('{"ok":true,"skipped":true}', 0), ("not json", 0),
    ('{"ok":true}', 10),
])
def test_ordinary_cutover_requires_current_serving_readiness(
    tmp_path: Path, shell: str, readiness: str, rc: int,
) -> None:
    result = _run(
        tmp_path, shell,
        _helper_script(
            tmp_path, shell, '{"ok":true}', 0, ordinary=True,
            readiness=readiness, readiness_rc=rc,
        ),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "rejected" in result.stdout.splitlines()


def _update_script(
    tmp_path: Path, shell: str, strict: bool, outcome: str,
    *, start_mode: str = "ok", probe_ok: bool = True,
) -> str:
    if shell == "sh":
        if start_mode == "failed":
            start_fn = "_update_lifecycle_start() { _UPDATE_START_SKIPPED=0; echo UNSAFE-START; return 1; }"
        elif start_mode == "skipped":
            start_fn = "_update_lifecycle_start() { _UPDATE_START_SKIPPED=1; return 1; }"
        else:
            start_fn = "_update_lifecycle_start() { _UPDATE_START_SKIPPED=0; echo UNSAFE-START; return 0; }"
        confirm_fn = (
            "_confirm_serving_activation() { echo confirmed-serving; return 0; }"
            if probe_ok else
            "_confirm_serving_activation() { echo probe-rejected; return 1; }"
        )
        return "\n".join([
            "set -euo pipefail",
            f"INSTALL_DIR={shlex.quote(str(tmp_path))}",
            'VENV_DIR="$INSTALL_DIR"',
            f"REQUIRE_GRACEFUL_CUTOVER={int(strict)}; VERSIONED_RUNTIME={0 if outcome == 'legacy' else 1}",
            "SRC_VERSION=2; _RUNTIME_CONSTRUCTION_REUSE=0; SYSTEMD_UNIT=test",
            "_step() { :; }; _ok() { echo \"$1\"; }; _skip() { :; }; _warn() { echo \"$1\"; }; _fail() { echo \"$1\"; }",
            "_ensure_uv() { :; }; _ensure_uv_index() { :; }; _downgrade_guard() { :; }",
            "_require_install_lock() { echo locked; }; _exit_install_lock() { echo unlocked; }",
            "_payload_unchanged_since_admission() { :; }",
            _function(shell, "_reconcile_serving_runtime") if strict else "_reconcile_serving_runtime() { :; }",
            f"_guard_published_slot() {{ return {0 if outcome == 'complete' else 1}; }}",
            f"_active_is_forward() {{ return {0 if outcome == 'forward' else 1}; }}",
            "_write_update_marker() { echo marked; }; _clear_update_marker() { echo cleared; }",
            "_lifecycle_finish() { :; }; _active_signature() { echo signature; }",
            f"_get_pid() {{ return {1 if outcome == 'stopped' else 0}; }}",
            "systemctl() { return 1; }",
            f"_versioned_current() {{ echo {2 if outcome == 'same-slot' else 1}; }}",
            "_runtime_healthy() { return 1; }; _versioned_slot_clean() { echo candidate; }",
            "_update_core() { echo built; }; _versioned_mark_complete() { :; }",
            "_versioned_activate() { echo selected; }; _remove_venv_backup() { :; }",
            "deploy_binstub() { :; }; _install_systemd_unit() { :; }; _write_deploy_manifest() { echo manifest; }",
            f"_required_graceful_cutover() {{ echo strict-cutover; return {1 if outcome == 'failed' else 0}; }}",
            confirm_fn,
            f"_bridge_cli() {{ echo legacy-cutover; return {1 if outcome == 'failed' else 0}; }}",
            "_update_lifecycle_drain_stop() { echo UNSAFE-STOP; }",
            f"{start_fn}; _versioned_gc() {{ echo gc; }}",
            _function(shell, "do_update"),
            "do_update",
        ])
    if start_mode == "failed":
        ps_start_fn = "function Invoke-UpdateStart { Write-Host UNSAFE-START; throw 'start failed' }"
    elif start_mode == "skipped":
        ps_start_fn = "function Invoke-UpdateStart { return $false }"
    else:
        ps_start_fn = "function Invoke-UpdateStart { Write-Host UNSAFE-START; return $true }"
    ps_confirm_fn = (
        "function Confirm-ServingActivation { Write-Host confirmed-serving }"
        if probe_ok else
        "function Confirm-ServingActivation { Write-Host probe-rejected; throw 'Update activation was not confirmed' }"
    )
    return "\n".join([
        "Set-StrictMode -Version 2.0",
        "$ErrorActionPreference = 'Stop'",
        "$NoService = $false",
        f"$RequireGracefulCutover = ${str(strict).lower()}",
        f"$VersionedRuntime = ${str(outcome != 'legacy').lower()}",
        "$script:RuntimeConstructionReuse = $false",
        f"$InstallDir = '{tmp_path}'; $SrcVersion = '2'; $VenvPython = 'FakePython'; $LinkPython = 'FakePython'",
        "function Write-Step { param($m) }; function Write-Ok { param($m) Write-Host $m }; function Write-Skip { param($m) }",
        "function Write-Warn { param($m) Write-Host $m }; function Write-Fail { param($m) Write-Host $m }",
        "function Ensure-Uv { return $true }; function Enter-InstallLock { Write-Host locked; return $true }",
        "function Initialize-BridgeBootstrapPython {}",
        "function Ensure-UvIndex {}",
        "function Exit-InstallLock { Write-Host unlocked }; function Test-PayloadUnchangedSinceAdmission { return $true }",
        "function Get-PayloadHash { return 'hash' }",
        f"function Test-SlotContentCurrent {{ return ${str(outcome == 'complete').lower()} }}",
        "function Get-SlotAdmission { return 'construct' }; function Invoke-VersionedSlotClean {}",
        f"function Test-ActiveIsForward {{ return ${str(outcome == 'forward').lower()} }}",
        "function Write-UpdateMarker { Write-Host marked }; function Clear-UpdateMarker { Write-Host cleared }",
        "function Get-ActiveSignature { return 'signature' }",
        f"function Get-RunningProcess {{ {'return $null' if outcome == 'stopped' else 'return 1234'} }}",
        f"function Get-VersionedCurrent {{ return '{2 if outcome == 'same-slot' else 1}' }}",
        "function Test-RuntimeHealthy { return $true }; function Backup-Venv { return $true }",
        "function Invoke-UpdateSlotBuild { Write-Host built }",
        f"function Invoke-VersionedMarkComplete {{ return ${str(outcome != 'completion-failed').lower()} }}",
        "function Ensure-RuntimeSlotRetention { Write-Host retained }",
        "function Invoke-RuntimeBrokerAdoption { throw 'UNEXPECTED-BROKER-ADOPTION' }",
        "function Invoke-VersionedActivate { Write-Host selected; return $true }; function Remove-VenvBackup {}",
        "function Write-Binstubs {}; function Write-DeployManifest { Write-Host manifest }; function Ensure-ScheduledTask {}",
        "function Get-BridgeScheduledTask { $null }",
        _function(shell, "Test-BridgeTaskDisabled"),
        "function FakePython {",
        "if ($args -contains 'deploy') { Write-Host legacy-cutover }",
        f"$global:LASTEXITCODE = {1 if outcome == 'failed' else 0}",
        "}",
        "function Invoke-RequiredGracefulCutover { Write-Host strict-cutover;",
        "throw 'Required graceful cutover was not confirmed'" if outcome == "failed" else "return",
        "}",
        ps_confirm_fn,
        _function(shell, "Invoke-ServingRuntimeReconcile") if strict else "function Invoke-ServingRuntimeReconcile {}",
        "function Invoke-UpdateDrainStop { Write-Host UNSAFE-STOP; return $true }",
        f"{ps_start_fn}; function Invoke-VersionedGc {{ Write-Host gc }}",
        _function(shell, "Invoke-Update"),
        "try { Invoke-Update } catch { Write-Host $_; exit 1 } finally { Exit-InstallLock }",
    ])


@pytest.mark.parametrize("shell", ["sh", "ps1"])
@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("outcome", ["success", "failed", "stopped", "forward", "same-slot", "legacy", "complete"])
def test_update_preserves_required_cutover_without_fresh_slot_fallback(
    tmp_path: Path, shell: str, strict: bool, outcome: str,
) -> None:
    result = _run(tmp_path, shell, _update_script(tmp_path, shell, strict, outcome))
    output = result.stdout + result.stderr
    refused = outcome == "failed" or (
        strict and outcome in {"stopped", "forward", "same-slot", "legacy"}
    )
    assert (result.returncode != 0) is refused, output
    if strict:
        assert "UNSAFE-" not in output, output
        if refused:
            assert "gc" not in result.stdout.splitlines(), output
            if outcome != "failed":
                assert "built" not in result.stdout.splitlines(), output
        else:
            assert "strict-cutover" in output
    elif outcome in {"failed", "success"}:
        assert "strict-cutover" in output and "UNSAFE-" not in output, output
    if outcome == "failed":
        assert "Update complete" not in output
        assert "gc" not in result.stdout.splitlines()
    if "marked" in result.stdout.splitlines():
        assert "cleared" in output, output


@pytest.mark.parametrize("shell", ["sh", "ps1"])
@pytest.mark.parametrize("outcome", ["stopped", "same-slot", "legacy"])
@pytest.mark.parametrize("start_mode,probe_ok,succeeds", [
    ("ok", True, True),
    ("ok", False, False),
    ("failed", True, False),
    ("skipped", False, True),
])
def test_classic_and_cold_update_require_confirmed_serving_activation(
    tmp_path: Path, shell: str, outcome: str, start_mode: str, probe_ok: bool, succeeds: bool,
) -> None:
    result = _run(
        tmp_path, shell,
        _update_script(tmp_path, shell, False, outcome, start_mode=start_mode, probe_ok=probe_ok),
    )
    output = result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert (result.returncode == 0) is succeeds, output
    if succeeds:
        assert "Update complete" in output, output
        if start_mode == "ok":
            assert "confirmed-serving" in lines, output
        else:
            assert "confirmed-serving" not in lines and "probe-rejected" not in lines, output
    else:
        assert "Update complete" not in output, output
        assert "gc" not in lines, output
        if start_mode == "ok":
            assert "probe-rejected" in lines, output
        else:
            assert "confirmed-serving" not in lines and "probe-rejected" not in lines, output
    if "marked" in lines:
        assert "cleared" in output, output


@pytest.mark.parametrize("shell", ["sh", "ps1"])
@pytest.mark.parametrize("becomes_ready", [True, False])
def test_cold_start_confirmation_waits_boundedly_for_unready_to_ready(
    tmp_path: Path, shell: str, becomes_ready: bool,
) -> None:
    _shell_executable(shell)
    counter = tmp_path / "attempts"
    if shell == "sh":
        (tmp_path / "bin").mkdir(exist_ok=True)
        python = tmp_path / "bin" / "python"
        if os.name == "nt":
            python.write_text(
                f"#!/bin/sh\nexec {shlex.quote(Path(sys.executable).as_posix())} \"$@\"\n",
                encoding="utf-8", newline="\n",
            )
        else:
            python.symlink_to(sys.executable)
        script = "\n".join([
            "set -euo pipefail",
            f"VENV_DIR={shlex.quote(tmp_path.as_posix())}",
            "export AGENT_BRIDGE_READINESS_WAIT_TIMEOUT=5",
            "export AGENT_BRIDGE_READINESS_POLL_SECONDS=0.05",
            '_ok() { echo "$1"; }; _fail() { echo "$1"; }',
            f"COUNT_FILE={shlex.quote(counter.as_posix())}",
            "_bridge_cli() {",
            'n=$(cat "$COUNT_FILE" 2>/dev/null || echo 0)',
            'n=$((n + 1)); printf "%s" "$n" > "$COUNT_FILE"',
            (
                'if (( n >= 3 )); then printf \'{"ok":true,"serving_reconcile":"current","skipped":false}\'; return 0; fi'
                if becomes_ready else
                'true'
            ),
            'printf \'{"ok":false,"error":"routed daemon health, version or ownership is unverified"}\'; return 1',
            "}",
            _function(shell, "_confirm_serving_activation"),
            "if _confirm_serving_activation 180; then echo accepted; else echo rejected; fi",
        ])
    else:
        script = "\n".join([
            "Set-StrictMode -Version 2.0",
            "$ErrorActionPreference = 'Stop'; $LinkPython = 'FakePython'",
            "$env:AGENT_BRIDGE_READINESS_WAIT_TIMEOUT = '1'",
            "$env:AGENT_BRIDGE_READINESS_POLL_MS = '50'",
            "$script:attempts = 0",
            f"$script:countFile = '{counter}'",
            "function Write-Ok { param($m) Write-Host $m }; function Write-Warn { param($m) Write-Host $m }",
            "function FakePython {",
            "$script:attempts++",
            "Set-Content -LiteralPath $script:countFile -Value $script:attempts -NoNewline",
            (
                "if ($script:attempts -ge 3) { $global:LASTEXITCODE = 0; '{\"ok\":true,\"serving_reconcile\":\"current\",\"skipped\":false}'; return }"
                if becomes_ready else ""
            ),
            "$global:LASTEXITCODE = 1",
            "'{\"ok\":false,\"error\":\"routed daemon health, version or ownership is unverified\"}'",
            "}",
            _function(shell, "Confirm-ServingActivation"),
            "try { Confirm-ServingActivation -WaitSeconds 180; 'accepted' } catch { Write-Host $_; 'rejected' }",
        ])
    result = _run(tmp_path, shell, script)
    assert result.returncode == 0, result.stdout + result.stderr
    attempts = int(counter.read_text(encoding="utf-8").strip())
    if becomes_ready:
        assert "accepted" in result.stdout.splitlines(), result.stdout + result.stderr
        assert attempts == 3
    else:
        assert "rejected" in result.stdout.splitlines(), result.stdout + result.stderr
        assert attempts >= 2


@pytest.mark.parametrize("strict", [False, True])
def test_windows_completion_failure_preserves_update_rollback(tmp_path: Path, strict: bool) -> None:
    result = _run(tmp_path, "ps1", _update_script(tmp_path, "ps1", strict, "completion-failed"))
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "built" in output and "Versioned completion publication failed" in output, output
    assert "kept the previous runtime" in output and "cleared" in output and "unlocked" in output, output
    for forbidden in ("selected", "manifest", "gc", "UNSAFE-"):
        assert forbidden not in output, output


@pytest.mark.parametrize("reusable,complete", [(True, True), (False, True), (True, False)])
def test_windows_reused_slot_retains_completion_without_broker(
    tmp_path: Path, reusable: bool, complete: bool,
) -> None:
    script = "\n".join([
        "$ErrorActionPreference='Stop'",
        "$env:OS='Windows_NT'; $env:COPILOT_EXTENSIONS_TEST_CONTAINED=''",
        f"$script:RuntimeConstructionReuse=${str(reusable).lower()}",
        "$script:Events=[Collections.Generic.List[string]]::new()",
        "function Invoke-VersionedSlotClean { param($PayloadHash); $script:Events.Add('retain') }",
        "function Invoke-VersionedMarkComplete { param($PayloadHash); $script:Events.Add('complete'); "
        f"return ${str(complete).lower()} }}",
        "function Invoke-RuntimeBrokerAdoption { throw 'UNEXPECTED-BROKER-ADOPTION' }",
        _function("ps1", "Ensure-RuntimeSlotRetention"),
        "try { Ensure-RuntimeSlotRetention -PayloadHash fixture; 'accepted' } catch { Write-Host $_; 'refused' }",
        "$script:Events -join ','",
    ])
    result = _run(tmp_path, "ps1", script)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "UNEXPECTED-BROKER" not in output
    assert ("accepted" in output) is (reusable and complete), output
    assert ("refused" in output) is not (reusable and complete), output
    assert ("retain,complete" in output) is reusable, output
