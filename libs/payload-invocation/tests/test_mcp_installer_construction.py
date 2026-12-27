"""MCP application construction retains independent managed helper selection."""
from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import re
import time

import pytest

from test_codespaces_installer_bootstrap import (
    Seed, _quote, prepared_uninstall_python as prepared_uninstall_python,
    seed as seed, support,
)
from test_codespaces_installer_construction import _run, measure_candidate_files
from test_mcp_installer_bootstrap import _function

pytestmark = [
    pytest.mark.portfolio_tier("T2"), pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
]


def install_section(seed: Seed, shell: str, *, construction_only: bool = False) -> str:
    source = (seed.scripts / ("init.sh" if shell == "bash" else "init.ps1")).read_text()
    if shell == "bash":
        section = source.split("_step 'agent-mcp init'\n", 1)[1]
        end = "_assert_source_runtime || exit 1\n\n# -- 3. Install" if construction_only else "_git_info()"
        section = section.split(end, 1)[0]
        return section + ("fi\n" if construction_only else "")
    section = source.split("Write-Step 'agent-mcp init'\n", 1)[1]
    end = "# -- 3. Install" if construction_only else "$sourceManifestPath ="
    section = section.split(end, 1)[0]
    return section + ("}\n" if construction_only else "")


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-mcp",), indirect=True)
@pytest.mark.parametrize("scenario", ("install", "unprepared", "reuse"))
def test_mcp_application_construction(
    seed: Seed, shell: str, materialized: bool, scenario: str,
    record_property: Callable[[str, object], None],
) -> None:
    (seed.scripts.parent / "src/agent_mcp").mkdir(parents=True, exist_ok=True)
    proof = seed.root.parent / "application.json"
    seed.env["APPLICATION_PROOF"] = str(proof)
    empty_store = seed.root.parent / "empty-store"
    empty_store.mkdir()
    startup = seed.root.parent / "foreign-startup.sh"
    startup.write_text('printf called > "$AMBIENT_MARKER"\nexit 91\n')
    before = {str(p): p.read_bytes() for p in seed.root.rglob("*") if p.is_file()}
    probe = (
        "import json,os,sys; from pathlib import Path; "
        "Path(os.environ['APPLICATION_PROOF']).write_text(json.dumps({"
        "'version':list(sys.version_info[:3]),'prefix':sys.prefix,'base':sys.base_prefix,"
        "'config':os.environ.get('UV_CONFIG_FILE'),'selector':os.environ.get('UV_PYTHON')}))"
    )
    samples = []
    footprints = []
    for sample in range(2 if scenario == "install" else 1):
        candidate = seed.root / "versions" / f"candidate-{sample}"
        application = candidate / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if shell == "bash":
            program = (
                "set -euo pipefail\n"
                f". {_quote(seed.scripts / 'installer-bootstrap.sh', shell)}\n"
                + _function(seed, "_create_application_venv", shell) + "\n"
                "_initialize_mcp_bootstrap Inspect\n"
                f"SCRIPT_DIR={_quote(seed.scripts, shell)}\n"
                f"PLUGIN_DIR={_quote(seed.scripts.parent, shell)}\nPKG_SRC_DIR=\"$PLUGIN_DIR/src/agent_mcp\"\n"
                f"INSTALL_DIR={_quote(seed.root, shell)}\nLOCAL_BIN=\"$INSTALL_DIR/tools\"\n"
                f"VENV_DIR={_quote(candidate, shell)}\nVENV_PYTHON={_quote(application, shell)}\n"
                "FORCE=0\nWHEEL_UV=''\n"
                f"_RUNTIME_CONSTRUCTION_REUSE={int(scenario == 'reuse')}\n"
                "_versioned_slot_clean() { :; }\n_ensure_uv_index() { :; }\n"
                "_ok() { :; }\n_skip() { :; }\n_step() { :; }\n"
                "_fail() { printf '%s\\n' \"$1\" >&2; }\n"
                f"export BASH_ENV={_quote(startup, shell)} ENV={_quote(startup, shell)}\n"
            )
            if scenario == "unprepared":
                program += f"export UV_PYTHON_INSTALL_DIR={_quote(empty_store, shell)}\n"
        else:
            program = (
                "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
                f". {_quote(seed.scripts / 'versioned_runtime_native.ps1', shell)}\n"
                f". {_quote(seed.scripts / 'installer-bootstrap.ps1', shell)}\n"
                + "\n".join(_function(seed, name, shell) for name in (
                    "Get-McpApplicationUv", "New-McpApplicationVenv",
                )) + "\nInitialize-McpBootstrap -Operation Inspect\n"
                f"$InstallDir={_quote(seed.root, shell)}\n$LocalBin=Join-Path $InstallDir 'tools'\n"
                f"$PluginDir={_quote(seed.scripts.parent, shell)}\n$PkgSrcDir=Join-Path $PluginDir 'src/agent_mcp'\n"
                f"$VenvDir={_quote(candidate, shell)}\n$VenvPython={_quote(application, shell)}\n"
                "$Force=$false\n$WheelProfile=''\n"
                f"$script:RuntimeConstructionReuse=${str(scenario == 'reuse').lower()}\n"
                "function Invoke-VersionedSlotClean {}\nfunction Ensure-UvIndex {}\n"
                "function Write-Fail { param($Message) throw $Message }\n"
                "function Write-Ok {}\nfunction Write-Skip {}\nfunction Write-Step {}\n"
                "function Write-Warn { param($Message) [Console]::Error.WriteLine($Message) }\n"
            )
            if scenario == "unprepared":
                program += f"$env:UV_PYTHON_INSTALL_DIR={_quote(empty_store, shell)}\n"
        program += install_section(seed, shell, construction_only=True)
        if scenario != "reuse":
            program += (
                f"{_quote(application, shell)} -I -B -c {_quote(probe, shell)}\n"
                if shell == "bash" else f"& $VenvPython -I -B -c {_quote(probe, shell)}\n"
            )
        started = time.monotonic()
        result = _run(seed, shell, program)
        samples.append(time.monotonic() - started)
        if scenario == "install":
            assert result.returncode == 0, result.stdout + result.stderr
            observed = json.loads(proof.read_text())
            assert observed["version"] == [3, 12, 16]
            assert Path(observed["prefix"]).is_relative_to(seed.root / "versions")
            expected_base = seed.python.parent if os.name == "nt" else seed.python.parent.parent
            assert Path(observed["base"]).resolve() == expected_base
            assert observed["config"] == "missing-relative.toml"
            assert observed["selector"] == "unrelated-python"
        elif scenario == "unprepared":
            assert result.returncode != 0, result.stdout + result.stderr
            assert not proof.exists() and not (candidate / "pyvenv.cfg").exists()
        else:
            assert result.returncode == 0, result.stdout + result.stderr
            assert not proof.exists() and not candidate.exists()
        assert all(Path(path).read_bytes() == value for path, value in before.items())
        assert not Path(seed.env["AMBIENT_MARKER"]).exists()
        footprint = measure_candidate_files(candidate)
        assert (footprint["logical_bytes"] > 0) == (scenario == "install")
        footprints.append(footprint)
    record_property("mcp_application_construction", json.dumps({
        "shell": shell, "materialized": materialized, "scenario": scenario,
        "bootstrap_request": "cpython@3.12.16", "application_request": "3.12",
        "network": "disabled", "samples_seconds": samples, "ambient_calls": 0,
        "candidate_files": footprints,
    }, sort_keys=True))


@pytest.mark.parametrize("shell", support.HOSTS[:2])
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-mcp",), indirect=True)
def test_mcp_driver_uv_does_not_reselect_python(
    seed: Seed, shell: str, materialized: bool,
    record_property: Callable[[str, object], None],
) -> None:
    program = (
        "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
        f". {_quote(seed.scripts / 'versioned_runtime_native.ps1', shell)}\n"
        f". {_quote(seed.scripts / 'installer-bootstrap.ps1', shell)}\n"
        "$WheelProfile=''\n$script:McpInstallerSelection=$null\n"
        "$script:McpBootstrapPython='admitted-driver-python'\n"
        + _function(seed, "Get-McpApplicationUv", shell) + "\n"
        "$uv=Get-McpApplicationUv\n"
        "if ($script:McpBootstrapPython -cne 'admitted-driver-python') { throw 'Driver selection changed' }\n"
        "if ($script:McpInstallerSelection) { throw 'Unnecessary helper Python selection' }\n"
        "$uv\n"
    )
    result = _run(seed, shell, program)
    assert result.returncode == 0, result.stdout + result.stderr
    assert Path(result.stdout.strip()) == seed.uv
    calls = seed.log.read_text().splitlines() if seed.log.exists() else []
    assert calls and not any("python" in line for line in calls), calls
    assert not Path(seed.env["AMBIENT_MARKER"]).exists()
    record_property("mcp_driver_uv", json.dumps({
        "shell": shell, "materialized": materialized, "managed_python_lookups": 0,
    }, sort_keys=True))


@pytest.mark.parametrize("shell", ("pwsh",))
@pytest.mark.parametrize("failure", (False, True), ids=("success", "failure"))
def test_mcp_construction_restores_environment(
    tmp_path: Path, shell: str, failure: bool,
) -> None:
    root = Path(__file__).resolve().parents[3]
    script = root / "plugins/agent-mcp/scripts/init.ps1"
    match = re.search(r"^function New-McpApplicationVenv \{.*?^\}", script.read_text(), re.M | re.S)
    assert match is not None
    program = (
        "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
        f"function Get-McpInstallerSupport {{ {_quote(root / 'libs/installer-engine', shell)} }}\n"
        f". {_quote(root / 'libs/installer-engine/bootstrap-uv.ps1', shell)}\n"
        "$keys=@((Get-UvBootstrapEnvironment).Keys)+@('UV_CONFIG_FILE','UV_NO_CONFIG')\n"
        "foreach ($key in $keys) { [Environment]::SetEnvironmentVariable($key,'foreign','Process') }\n"
        "Remove-Item Env:CONDA_PREFIX -ErrorAction SilentlyContinue\n"
        "$uvPath='fixture'\n$VenvDir='fixture'\n$VenvPython='fixture'\n"
        "function New-SignedVenv {\n"
        " $remaining=@($keys | Where-Object { $_ -ne 'UV_NO_CONFIG' -and "
        "[Environment]::GetEnvironmentVariables('Process').Contains($_) })\n"
        " if ($remaining.Count) { throw ('Foreign selectors remain: '+($remaining -join ',')) }\n"
        " if ($env:UV_NO_CONFIG -cne '1') { throw 'UV configuration is not isolated' }\n"
        + (" throw 'fixture-construction-failure'\n" if failure else " return $true\n")
        + "}\n" + match.group() + "\n"
        "try { $created=New-McpApplicationVenv }\n"
        "catch { if ($_.Exception.Message -cne 'fixture-construction-failure') { throw } }\n"
        "$changed=@($keys | Where-Object { $_ -ne 'CONDA_PREFIX' -and "
        "[Environment]::GetEnvironmentVariable($_,'Process') -cne 'foreign' })\n"
        "if ($changed.Count) { throw ('Caller environment changed: '+($changed -join ',')) }\n"
        "if (Test-Path Env:CONDA_PREFIX) { throw 'Absent caller selector was created' }\n"
        "'restored'\n"
    )
    fixture = Seed(tmp_path, tmp_path, tmp_path, tmp_path, tmp_path, tmp_path, dict(os.environ), tmp_path)
    result = _run(fixture, shell, program)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "restored"
