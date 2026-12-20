"""Bridge feed fixtures retain actual admission, package argv and caller context."""
from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import time

import pytest

from test_codespaces_installer_bootstrap import (
    Seed, _quote, prepared_uninstall_python as prepared_uninstall_python,
    seed as seed, support,
)
from test_codespaces_installer_construction import _function, _run

pytestmark = [
    pytest.mark.portfolio_tier("T2"), pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
]


def feed_program(seed: Seed, shell: str, reuse: bool) -> str:
    if shell == "bash":
        entry = _function(seed, shell, "do_install").split("    # The build read", 1)[0] + "}\n"
        build = _function(seed, shell, "_install_slot_build").split("    # Prune any stale vendored provider", 1)[0] + "}\n"
        program = (
            "set -euo pipefail\n"
            f". {_quote(seed.scripts / 'installer-bootstrap.sh', shell)}\n"
            f"SCRIPT_DIR={_quote(seed.scripts, shell)}\n"
            f"PLUGIN_DIR={_quote(seed.scripts.parent, shell)}\n"
            f"INSTALL_DIR={_quote(seed.root, shell)}\nLOCAL_BIN=\"$INSTALL_DIR/tools\"\n"
            f"VENV_DIR={_quote(seed.root / 'candidate', shell)}\n"
            "SRC_VERSION=fixture\nPUBLISH_GLOBAL_BINSTUBS=false\n"
            "_initialize_bridge_bootstrap Inspect\n"
            "_step() { :; }\n_ok() { :; }\n_skip() { :; }\n"
            "_fail() { printf '%s\\n' \"$1\" >&2; }\n"
            "_ensure_uv() { :; }\n_migration_check() { :; }\n_downgrade_guard() { :; }\n"
            "_require_install_lock() { :; }\n_payload_unchanged_since_admission() { :; }\n"
            f"_guard_published_slot() {{ SLOT_ADMISSION={'reuse' if reuse else 'construct'}; return 1; }}\n"
            "_versioned_slot_clean() { :; }\n_create_application_venv() { :; }\n"
            "_venv_healthy() { return 0; }\n_scrub_payload_build_artifacts() { :; }\n"
            '_resolve_ssh_manager() { printf "%s" "$PLUGIN_DIR"; }\n'
            "_assert_vendored_libs() { :; }\n"
            + "\n".join(_function(seed, shell, name) for name in (
                "_bootstrap_python", "_ensure_uv_index", "_uv_pip_install_resilient",
            )) + "\n" + entry + build
            + "invoke_uv_pip_install_resilient() {\n"
            ' local uv="$1" argument; shift; local arguments=()\n'
            ' printf "%s\\n" "$PWD" >"$FEED_INSTALL_CWD"\n'
            ' for argument do [[ "$argument" == --quiet ]] || arguments+=("$argument"); done\n'
            ' "$uv" --show-settings pip install "${arguments[@]}" >>"$FEED_INSTALL_PROOF" 2>&1\n'
            "}\n"
        )
        if not reuse:
            program += 'mkdir -p "$VENV_DIR/bin"\nln -s "$BRIDGE_BOOTSTRAP_PYTHON" "$VENV_DIR/bin/python"\n'
        return program + 'do_install\nprintf "%s\\n" "${UV_DEFAULT_INDEX-__absent__}"\n'
    entry = _function(seed, shell, "Invoke-Install").split("    # The build read", 1)[0] + "}\n"
    build = _function(seed, shell, "Invoke-InstallSlotBuild").split("    # Install sibling plugins", 1)[0] + "}\n"
    return (
        "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
        f". {_quote(seed.scripts / 'versioned_runtime_native.ps1', shell)}\n"
        f". {_quote(seed.support / 'installer-engine.ps1', shell)}\n"
        f". {_quote(seed.scripts / 'installer-bootstrap.ps1', shell)}\n"
        f"$PluginDir={_quote(seed.scripts.parent, shell)}\n"
        f"$InstallDir={_quote(seed.root, shell)}\n$LocalBin=Join-Path $InstallDir 'tools'\n"
        f"$VenvDir={_quote(seed.root / 'candidate', shell)}\n"
        "Initialize-BridgeBootstrap -Operation Inspect\n"
        "$VenvPython=$script:BridgeInstallerSelection.Python\n"
        "$WheelProfile=''\n$script:driverPython=$null\n$Action='install'\n$NoService=$true\n"
        "$SrcVersion='fixture'\n$script:SourceRuntimeIdentity='fixture'\n"
        f"$script:RuntimeConstructionReuse=${str(reuse).lower()}\n"
        "function Ensure-Uv { $true }\nfunction Initialize-BridgeBootstrapPython {}\n"
        "function Get-PayloadHash { 'fixture' }\nfunction Test-SlotContentCurrent { $false }\n"
        "function Enter-InstallLock { $true }\nfunction Test-PayloadUnchangedSinceAdmission { $true }\n"
        f"function Get-SlotAdmission {{ '{'reuse' if reuse else 'construct'}' }}\n"
        "function Invoke-VersionedSlotClean {}\nfunction New-SignedVenv { $true }\n"
        "function Remove-ConsoleTrampolines {}\nfunction Remove-PluginBuildArtifacts {}\n"
        "function Resolve-SshManager { $PluginDir }\nfunction Assert-BridgeVendoredLibs {}\n"
        "function Write-Step {}\nfunction Write-Ok {}\nfunction Write-Skip {}\n"
        "function Write-Fail { param($Message) throw $Message }\n"
        + "\n".join(_function(seed, shell, name) for name in (
            "Get-BootstrapPython", "Ensure-UvIndex", "Invoke-UvPipInstallResilient",
        )) + "\n" + entry + build
        + "function Invoke-UvPipInstallResilientShared {\n"
        " param($Arguments,$BeforeAttempt)\n"
        " [IO.File]::WriteAllText($env:FEED_INSTALL_CWD,(Get-Location).Path)\n"
        " $selected=@($Arguments | Where-Object { $_ -cne '--quiet' })\n"
        " $settings=& $script:BridgeInstallerSelection.Uv --show-settings pip install @selected 2>&1\n"
        " [IO.File]::AppendAllText($env:FEED_INSTALL_PROOF,($settings | Out-String))\n"
        " [pscustomobject]@{ExitCode=$LASTEXITCODE;Output=''}\n"
        "}\ntry { Invoke-Install } catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }\n"
        "if ($env:UV_DEFAULT_INDEX) { $env:UV_DEFAULT_INDEX } else { '__absent__' }\n"
    )


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-bridge",), indirect=True)
@pytest.mark.parametrize("reuse", (False, True), ids=("construct", "reuse"))
@pytest.mark.parametrize("action", ("install", "update"))
def test_bridge_feed_precedes_service_transition(
    seed: Seed, shell: str, materialized: bool, reuse: bool,
    action: str,
    record_property: Callable[[str, object], None],
) -> None:
    config = seed.root.parent / "invalid-pip.conf"
    config.write_text("[global\nindex-url=https://private.example.invalid/secret-value\n")
    for name in ("UV_CONFIG_FILE", "UV_INDEX_URL", "UV_DEFAULT_INDEX", "PIP_INDEX_URL"):
        seed.env.pop(name, None)
    seed.env["PIP_CONFIG_FILE"] = str(config)
    migration = seed.root.parent / "migration-started"
    seed.env["MIGRATION_PROOF"] = str(migration)
    if shell == "bash":
        function = "do_install" if action == "install" else "do_update"
        boundary = '    mkdir -p "$INSTALL_DIR"' if action == "install" else "    local active_forward=false"
        entry = _function(seed, shell, function).split(boundary, 1)[0] + "}\n"
        program = (
            "set -euo pipefail\n"
            f". {_quote(seed.scripts / 'installer-bootstrap.sh', shell)}\n"
            f"INSTALL_DIR={_quote(seed.root, shell)}\n"
            "_initialize_bridge_bootstrap Inspect\n"
            "_step() { :; }\n_ensure_uv() { :; }\n_downgrade_guard() { :; }\n"
            "_require_install_lock() { :; }\n_payload_unchanged_since_admission() { :; }\n"
            "_versioned_slot_clean() { :; }\n"
            '_migration_check() { printf started >"$MIGRATION_PROOF"; }\n'
            "_fail() { printf '%s\\n' \"$1\" >&2; }\nVERSIONED_RUNTIME=1\n"
            f"_guard_published_slot() {{ SLOT_ADMISSION={'reuse' if reuse else 'construct'}; return 1; }}\n"
            + _function(seed, shell, "_bootstrap_python") + "\n"
            + _function(seed, shell, "_ensure_uv_index") + "\n" + entry
            + f"{function}\nprintf admitted\n"
        )
    else:
        function = "Invoke-Install" if action == "install" else "Invoke-Update"
        boundary = (
            "    # Create directories" if action == "install" else
            "    # Mark the live-service update lifecycle"
        )
        entry = _function(seed, shell, function).split(boundary, 1)[0] + "}\n"
        program = (
            "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
            f". {_quote(seed.scripts / 'versioned_runtime_native.ps1', shell)}\n"
            f". {_quote(seed.support / 'installer-engine.ps1', shell)}\n"
            f". {_quote(seed.scripts / 'installer-bootstrap.ps1', shell)}\n"
            f"$InstallDir={_quote(seed.root, shell)}\n"
            "$WheelProfile=''\n$script:driverPython=$null\n$script:BridgeInstallerSelection=$null\n"
            "$RequireGracefulCutover=$false\n$VersionedRuntime=$true\n$NoService=$false\n"
            "$script:SourceRuntimeIdentity='fixture'\n"
            f"$script:RuntimeConstructionReuse=${str(reuse).lower()}\n"
            "function Ensure-Uv { $true }\nfunction Initialize-BridgeBootstrapPython {}\n"
            "function Enter-InstallLock { $true }\nfunction Test-PayloadUnchangedSinceAdmission { $true }\n"
            "function Get-PayloadHash { 'fixture' }\nfunction Test-SlotContentCurrent { $false }\n"
            f"function Get-SlotAdmission {{ '{'reuse' if reuse else 'construct'}' }}\n"
            "function Invoke-VersionedSlotClean {}\nfunction Write-Step {}\n"
            "function Invoke-MigrationCheck { [IO.File]::WriteAllText($env:MIGRATION_PROOF,'started') }\n"
            + _function(seed, shell, "Get-BootstrapPython") + "\n"
            + _function(seed, shell, "Ensure-UvIndex") + "\n" + entry
            + f"try {{ {function}; 'admitted' }} catch {{ [Console]::Error.WriteLine($_.Exception.Message); exit 1 }}\n"
        )
    started = time.monotonic()
    result = _run(seed, shell, program)
    elapsed = time.monotonic() - started
    if reuse:
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == "admitted"
    else:
        assert result.returncode != 0, result.stdout + result.stderr
        assert "Cannot read package index configuration." in result.stdout + result.stderr
        assert "private.example.invalid" not in result.stdout + result.stderr
        assert "secret-value" not in result.stdout + result.stderr
        assert not migration.exists()
    if reuse and action == "install":
        assert migration.read_text() == "started"
    assert not (seed.root / "candidate").exists()
    assert not Path(seed.env["AMBIENT_MARKER"]).exists()
    record_property("bridge_feed_preflight", json.dumps({
        "shell": shell, "materialized": materialized, "reuse": reuse,
        "action": action,
        "network": "disabled", "ambient_calls": 0, "samples_seconds": [elapsed],
    }, sort_keys=True))
