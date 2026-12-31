"""Standalone feed discovery preserves the actual dependency caller's configuration."""
from __future__ import annotations

from collections.abc import Callable
import json
import os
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

SCENARIOS = (
    "pip-env", "caller-default", "payload-default", "relative-site", "absolute-site",
    "relative-config", "absolute-config", "explicit-uv", "invalid-config",
    "relative-uv-config", "absolute-uv-config",
    "relative-uv-working-dir", "absolute-uv-working-dir", "missing-support",
    "reuse-invalid-config",
)


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-logger", "agent-ssh", "agent-mcp", "agent-bridge"), indirect=True)
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_logger_feed_discovery(
    seed: Seed, shell: str, materialized: bool, scenario: str,
    record_property: Callable[[str, object], None],
) -> None:
    reuse = scenario == "reuse-invalid-config"
    caller = seed.root.parent / "caller"
    caller.mkdir()
    ssh = seed.scripts.parent.name == "agent-ssh"
    mcp = seed.scripts.parent.name == "agent-mcp"
    bridge = seed.scripts.parent.name == "agent-bridge"
    dependency_cwd = seed.scripts.parent if ssh else caller
    for name in tuple(seed.env):
        if name.startswith(("PIP_", "UV_")) and name not in (
            "UV_PYTHON_INSTALL_DIR", "UV_CACHE_DIR", "UV_OFFLINE", "UV_PYTHON_DOWNLOADS",
        ):
            seed.env.pop(name)
    seed.env.pop("VIRTUAL_ENV", None)
    seed.env.pop("CONDA_PREFIX", None)
    for name in ("pip", "pip3"):
        poison = seed.tools / (name + ".cmd" if os.name == "nt" else name)
        poison.write_text(
            '@echo off\n> "%AMBIENT_MARKER%" echo called\nexit /b 91\n' if os.name == "nt" else
            '#!/bin/sh\nprintf called > "$AMBIENT_MARKER"\nexit 91\n',
        )
        poison.chmod(0o700)
    expected = "https://pip.example.invalid/simple"
    selected_host = "pip.example.invalid"
    if scenario.endswith("uv-working-dir"):
        expected = "__absent__"
        selected_host = "selected-uv.example.invalid"
        context = dependency_cwd / "uv-context"
        context.mkdir()
        (context / "selected.toml").write_text(
            '[[index]]\nname="fixture"\nurl="https://selected-uv.example.invalid/simple"\ndefault=true\n',
        )
        (dependency_cwd / "selected.toml").write_text(
            '[[index]]\nname="wrong"\nurl="https://unintended.example.invalid/simple"\ndefault=true\n',
        )
        seed.env["UV_WORKING_DIR"] = (
            "uv-context" if scenario == "relative-uv-working-dir" else str(context)
        )
        seed.env["UV_CONFIG_FILE"] = "selected.toml"
    elif scenario.endswith("uv-config"):
        expected = "__absent__"
        selected_host = "explicit-uv.example.invalid"
        explicit = dependency_cwd / "explicit-uv.toml"
        explicit.write_text(
            '[[index]]\nname="fixture"\nurl="https://explicit-uv.example.invalid/simple"\ndefault=true\n',
        )
        seed.env["UV_CONFIG_FILE"] = (
            "explicit-uv.toml" if scenario == "relative-uv-config" else str(explicit)
        )
        seed.env["PIP_INDEX_URL"] = "https://unintended.example.invalid/simple"
    elif scenario.endswith("default"):
        seed.env["PIP_INDEX_URL"] = expected
        configured = caller if scenario == "caller-default" else seed.scripts.parent
        (configured / "uv.toml").write_text(
            '[[index]]\nname="fixture"\nurl="https://uv.example.invalid/simple"\ndefault=true\n',
        )
        if configured == dependency_cwd:
            expected = "__absent__"
            selected_host = "uv.example.invalid"
    elif scenario.endswith("config"):
        explicit = dependency_cwd / "pip.conf"
        expected = "https://explicit.example.invalid/simple"
        selected_host = "explicit.example.invalid"
        explicit.write_text(
            "[global]\nindex-url=" + expected + "\n" if scenario not in (
                "invalid-config", "reuse-invalid-config",
            ) else
            "[global\nindex-url=https://private.example.invalid/secret-value\n",
        )
        (caller if ssh else seed.scripts.parent).joinpath("pip.conf").write_text(
            "[global]\nindex-url=https://unintended.example.invalid/simple\n",
        )
        seed.env["PIP_CONFIG_FILE"] = (
            str(explicit) if scenario == "absolute-config" else "pip.conf"
        )
    elif scenario == "explicit-uv":
        seed.env["UV_DEFAULT_INDEX"] = expected
        seed.env["PIP_CONFIG_FILE"] = "missing"
    elif scenario.endswith("site"):
        prefix = caller / "site"
        prefix.mkdir()
        (prefix / "pyvenv.cfg").write_text("fixture\n")
        expected = "https://site.example.invalid/simple"
        selected_host = "site.example.invalid"
        (prefix / ("pip.ini" if os.name == "nt" else "pip.conf")).write_text(
            f"[global]\nindex-url={expected}\n",
        )
        seed.env["VIRTUAL_ENV"] = "site" if scenario == "relative-site" else str(prefix)
    else:
        seed.env["PIP_INDEX_URL"] = expected
    if scenario == "missing-support":
        (seed.support / "installer_pip_index.py").unlink(missing_ok=True)
    proof = seed.root.parent / "install-settings.txt"
    cwd_proof = seed.root.parent / "install-cwd.txt"
    reuse_proof = seed.root.parent / "reactivated.txt"
    seed.env.update(
        FEED_INSTALL_PROOF=str(proof), FEED_INSTALL_CWD=str(cwd_proof),
        FEED_REUSE_PROOF=str(reuse_proof),
    )
    if bridge:
        from test_bridge_installer_feed import feed_program
        program = feed_program(seed, shell, reuse)
    elif mcp:
        from test_mcp_installer_feed import feed_program
        program = feed_program(seed, shell, reuse)
    elif ssh:
        from test_ssh_installer_feed import feed_program
        program = feed_program(seed, shell, reuse)
    elif shell == "bash":
        construction = _function(seed, shell, "install_package").split("  # Local first-party")[0] + "}\n"
        program = (
            "set -euo pipefail\n"
            f". {_quote(seed.scripts / 'installer-bootstrap.sh', shell)}\n"
            "_initialize_logger_bootstrap Inspect\n"
            f"PLUGIN_DIR={_quote(seed.scripts.parent, shell)}\n"
            f"UV_CMD={_quote(seed.uv, shell)}\n"
            f"INSTALL_DIR={_quote(seed.root, shell)}\nLOCAL_BIN=\"$INSTALL_DIR/tools\"\n"
            f"VENV={_quote(seed.root / 'candidate', shell)}\nPUBLISH_GLOBAL_BINSTUBS=0\n"
            f"_RUNTIME_CONSTRUCTION_REUSE={int(reuse)}\n"
            "_fail() { printf '%s\\n' \"$1\" >&2; }\nchg() { :; }\n"
            "_assert_source_runtime() { :; }\n_versioned_slot_clean() { :; }\n"
            '_versioned_activate() { printf reactivated >"$FEED_REUSE_PROOF"; }\n'
            "publish_payload_snapshot() { :; }\n"
            "_create_application_venv() { :; }\n"
            f"ensure_uv() {{ printf '%s\\n' {_quote(seed.uv, shell)}; }}\n"
            + _function(seed, shell, "_bootstrap_python") + "\n"
            + _function(seed, shell, "_ensure_uv_index") + "\n"
            + construction + "\n"
            + "invoke_uv_pip_install_resilient() {\n"
            ' local uv="$1" argument; shift; local arguments=()\n'
            ' printf "%s\\n" "$PWD" >"$FEED_INSTALL_CWD"\n'
            ' for argument do [[ "$argument" == --quiet ]] || arguments+=("$argument"); done\n'
            ' "$uv" --show-settings pip install "${arguments[@]}" >"$FEED_INSTALL_PROOF" 2>&1\n'
            "}\ninstall_package\n"
            'printf "%s\\n" "${UV_DEFAULT_INDEX-__absent__}"\n'
        )
    else:
        construction = _function(seed, shell, "Install-Package").split("    # Local first-party")[0] + "}\n"
        program = (
            "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
            f". {_quote(seed.scripts / 'versioned_runtime_native.ps1', shell)}\n"
            f". {_quote(seed.support / 'installer-engine.ps1', shell)}\n"
            f". {_quote(seed.scripts / 'installer-bootstrap.ps1', shell)}\n"
            "Initialize-LoggerBootstrap -Operation Inspect\n"
            f"$InstallDir={_quote(seed.root, shell)}\n$LocalBin=Join-Path $InstallDir 'tools'\n"
            f"$PluginDir={_quote(seed.scripts.parent, shell)}\n"
            f"$VenvDir={_quote(seed.root / 'candidate', shell)}\n"
            "$VenvPython=$script:LoggerInstallerSelection.Python\n"
            f"$WheelProfile=''\n$script:RuntimeConstructionReuse=${str(reuse).lower()}\n"
            "$publishGlobalBinstubs=$false\n"
            f"function Ensure-Uv {{ {_quote(seed.uv, shell)} }}\n"
            "function Assert-SourceRuntime {}\nfunction Invoke-VersionedSlotClean {}\n"
            "function Invoke-VersionedActivate {\n"
            " [IO.File]::WriteAllText($env:FEED_REUSE_PROOF,'reactivated'); $true\n"
            "}\n"
            "function Publish-PayloadSnapshot {}\nfunction Write-SyncTaskLauncher {}\n"
            "function Write-LoggerDeployManifest {}\n"
            "function New-LoggerApplicationVenv { $true }\n"
            "function Remove-ConsoleTrampolines {}\nfunction Remove-LoggerTrampolines {}\n"
            "function Write-Changed {}\nfunction Write-Fail { param($Message) throw $Message }\n"
            + _function(seed, shell, "Get-BootstrapPython") + "\n"
            + _function(seed, shell, "Ensure-UvIndex") + "\n"
            + construction + "\n"
            + "function Invoke-UvPipInstallResilient {\n"
            " param($UvCommand,$Arguments)\n"
            " [IO.File]::WriteAllText($env:FEED_INSTALL_CWD,(Get-Location).Path)\n"
            " $selected=@($Arguments | Where-Object { $_ -cne '--quiet' })\n"
            " $settings=& $UvCommand --show-settings pip install @selected 2>&1\n"
            " [IO.File]::WriteAllText($env:FEED_INSTALL_PROOF,($settings | Out-String))\n"
            " [pscustomobject]@{ExitCode=$LASTEXITCODE;Output=''}\n"
            "}\nInstall-Package\n"
            "if ($env:UV_DEFAULT_INDEX) { $env:UV_DEFAULT_INDEX } else { '__absent__' }\n"
        )
    started = time.monotonic()
    result = _run(seed, shell, program, cwd=caller)
    elapsed = time.monotonic() - started
    if reuse:
        assert result.returncode == 0, result.stdout + result.stderr
        if not (ssh or mcp or bridge):
            assert reuse_proof.read_text() == "reactivated"
        assert not proof.exists() and not cwd_proof.exists()
        assert not (seed.root / "candidate").exists()
    elif scenario in ("invalid-config", "missing-support"):
        assert result.returncode != 0, result.stdout + result.stderr
        diagnostic = (
            "Cannot read package index configuration." if scenario == "invalid-config" else
            "The index reader is not prepared"
        )
        assert diagnostic in result.stdout + result.stderr
        assert "private.example.invalid" not in result.stdout + result.stderr
        assert "secret-value" not in result.stdout + result.stderr
        assert not proof.exists()
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == expected
        assert Path(cwd_proof.read_text().strip()) == dependency_cwd
        installation = proof.read_text()
        assert selected_host in installation, installation
        assert "unintended.example.invalid" not in installation
    assert not Path(seed.env["AMBIENT_MARKER"]).exists()
    property_name = (
        "bridge_feed_discovery" if bridge else "mcp_feed_discovery" if mcp else
        "ssh_feed_discovery" if ssh else "logger_feed_discovery"
    )
    record_property(property_name, json.dumps({
        "shell": shell, "materialized": materialized, "scenario": scenario,
        "network": "disabled", "samples_seconds": [elapsed], "ambient_calls": 0,
    }, sort_keys=True))
