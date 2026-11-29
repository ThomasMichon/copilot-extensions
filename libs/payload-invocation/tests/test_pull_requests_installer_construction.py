"""Standalone Pull Requests construction isolates selectors, not feed policy."""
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
from test_codespaces_installer_construction import _function, _run

pytestmark = [
    pytest.mark.portfolio_tier("T2"), pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
]


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-pull-requests",), indirect=True)
@pytest.mark.parametrize("scenario", ("install", "unprepared", "reuse"))
def test_pull_requests_application_construction(
    seed: Seed, shell: str, materialized: bool, scenario: str,
    record_property: Callable[[str, object], None],
) -> None:
    (seed.support / "installer-instance-python-version.txt").write_text("cpython@3.10.20\n")
    proof = seed.root.parent / "application.json"
    helper_proof = seed.root.parent / "bootstrap.json"
    seed.env.update(APPLICATION_PROOF=str(proof), BOOTSTRAP_PROOF=str(helper_proof))
    empty_store = seed.root.parent / "empty-store"
    empty_store.mkdir()
    startup = seed.root.parent / "foreign-startup.sh"
    startup.write_text('printf called > "$AMBIENT_MARKER"\nexit 91\n')
    source = (seed.scripts / ("install.sh" if shell == "bash" else "install.ps1")).read_text()
    before = {str(p): p.read_bytes() for p in seed.root.rglob("*") if p.is_file()}
    probe = (
        "import json,os,sys; from pathlib import Path; "
        "Path(os.environ['APPLICATION_PROOF']).write_text(json.dumps({"
        "'version':list(sys.version_info[:3]),'prefix':sys.prefix,'base':sys.base_prefix,"
        "'config':os.environ.get('UV_CONFIG_FILE'),'selector':os.environ.get('UV_PYTHON')}))"
    )
    helper_probe = (
        "import json,os,sys; from pathlib import Path; "
        "Path(os.environ['BOOTSTRAP_PROOF']).write_text(json.dumps(list(sys.version_info[:3])))"
    )
    samples = []
    for sample in range(2 if scenario == "install" else 1):
        candidate = seed.root / "versions" / f"candidate-{sample}"
        application = candidate / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if shell == "bash":
            start = source.index('if [[ "$SLOT_ALREADY_COMPLETE" -eq 0 &&')
            construction = source[start:source.index("# Source manifest inputs", start)]
            adapter = (
                _function(seed, shell, "_create_application_venv")
                if "_create_application_venv() (" in source else ""
            )
            program = (
                "set -euo pipefail\n"
                f". {_quote(seed.scripts / 'installer-bootstrap.sh', shell)}\n"
                f". {_quote(seed.support / 'installer-engine.sh', shell)}\n"
                f"SCRIPT_DIR={_quote(seed.scripts, shell)}\n{adapter}\n"
                "_initialize_pull_requests_bootstrap Inspect\n"
                f'"$PULL_REQUESTS_BOOTSTRAP_PYTHON" -I -S -B -c {_quote(helper_probe, shell)}\n'
                f"UV_CMD={_quote(seed.uv, shell)}\n"
                f"PLUGIN_DIR={_quote(seed.scripts.parent, shell)}\n"
                f"VENV_DIR={_quote(candidate, shell)}\nVENV_PYTHON={_quote(application, shell)}\n"
                f"SLOT_ALREADY_COMPLETE={int(scenario == 'reuse')}\nFORCE=0\n"
                "_ok() { :; }\n_skip() { :; }\n"
                "_fail() { printf '%s\\n' \"$1\" >&2; }\n_warn() { _fail \"$1\"; }\n"
                f"invoke_uv_pip_install_resilient() {{ \"$VENV_PYTHON\" -I -B -c {_quote(probe, shell)}; }}\n"
                f"export BASH_ENV={_quote(startup, shell)} ENV={_quote(startup, shell)}\n"
            )
            if scenario == "unprepared":
                program += f"export UV_PYTHON_INSTALL_DIR={_quote(empty_store, shell)}\n"
            program += construction
        else:
            start = source.index("    if (-not $slotAlreadyComplete) {")
            construction = source[start:source.index("    # Source manifest inputs", start)]
            adapter = (
                _function(seed, shell, "New-PullRequestsApplicationVenv")
                if "function New-PullRequestsApplicationVenv {" in source else ""
            )
            program = (
                "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
                f". {_quote(seed.scripts / 'versioned_runtime_native.ps1', shell)}\n"
                f". {_quote(seed.support / 'installer-engine.ps1', shell)}\n"
                f". {_quote(seed.scripts / 'installer-bootstrap.ps1', shell)}\n"
                f"{adapter}\nInitialize-PullRequestsBootstrap -Operation Inspect\n"
                f"& $script:PullRequestsInstallerSelection.Python -I -S -B -c {_quote(helper_probe, shell)}\n"
                f"$uvPath={_quote(seed.uv, shell)}\n"
                f"$PluginDir={_quote(seed.scripts.parent, shell)}\n"
                f"$VenvDir={_quote(candidate, shell)}\n$VenvPython={_quote(application, shell)}\n"
                f"$slotAlreadyComplete=${str(scenario == 'reuse').lower()}\n$Force=$false\n"
                "function Write-Ok {}\nfunction Write-Step {}\n"
                "function Write-Warn { param($Message) [Console]::Error.WriteLine($Message) }\n"
                "function Write-Fail { param($Message) [Console]::Error.WriteLine($Message) }\n"
                "function Remove-ConsoleTrampolines {}\n"
                f"function Invoke-UvPipInstallResilient {{ & $VenvPython -I -B -c {_quote(probe, shell)}; "
                "[pscustomobject]@{ExitCode=$LASTEXITCODE;Output=''} }\n"
            )
            if scenario == "unprepared":
                program += f"$env:UV_PYTHON_INSTALL_DIR={_quote(empty_store, shell)}\n"
            program += construction
        started = time.monotonic()
        result = _run(seed, shell, program)
        samples.append(time.monotonic() - started)
        assert json.loads(helper_proof.read_text()) == [3, 10, 20]
        if scenario == "install":
            assert result.returncode == 0, result.stdout + result.stderr
            observed = json.loads(proof.read_text())
            assert observed["version"] == [3, 11, 18]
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
    record_property("pull_requests_application_construction", json.dumps({
        "shell": shell, "materialized": materialized, "scenario": scenario,
        "bootstrap_python": "3.10.20", "application_python": "3.11.18",
        "network": "disabled", "samples_seconds": samples, "ambient_calls": 0,
    }, sort_keys=True))


@pytest.mark.parametrize("shell", ("pwsh",))
@pytest.mark.parametrize("failure", (False, True), ids=("success", "failure"))
def test_pull_requests_construction_restores_environment(
    tmp_path: Path, shell: str, failure: bool,
) -> None:
    root = Path(__file__).resolve().parents[3]
    script = root / "plugins/agent-pull-requests/scripts/install.ps1"
    match = re.search(
        r"^function New-PullRequestsApplicationVenv \{.*?^\}", script.read_text(), re.M | re.S,
    )
    assert match is not None
    program = (
        "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
        f"function Get-PullRequestsInstallerSupport {{ {_quote(root / 'libs/installer-engine', shell)} }}\n"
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
        "try { $created=New-PullRequestsApplicationVenv }\n"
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
