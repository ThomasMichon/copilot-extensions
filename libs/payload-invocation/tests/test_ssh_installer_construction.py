"""SSH standalone construction keeps helper and application selectors separate."""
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


def install_section(seed: Seed, shell: str, *, construction_only: bool = False) -> str:
    source = (seed.scripts / ("install.sh" if shell == "bash" else "install.ps1")).read_text()
    if shell == "bash":
        section = source.split("_step 'agent-ssh install'\n", 1)[1]
        end = "if ! (cd --" if construction_only else "# Versioned layout (#581): health-gate"
        section = section.split(end, 1)[0]
        return section + ("fi\n" if construction_only else "")
    section = source.split("Write-Step 'agent-ssh install'\n", 1)[1]
    end = "$prevEAP = $ErrorActionPreference" if construction_only else "# Versioned layout (#581): health-gate"
    section = section.split(end, 1)[0]
    return section + ("}\n" if construction_only else "")


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-ssh",), indirect=True)
@pytest.mark.parametrize("scenario", ("install", "unprepared", "reuse"))
def test_ssh_application_construction(
    seed: Seed, shell: str, materialized: bool, scenario: str,
    record_property: Callable[[str, object], None],
) -> None:
    (seed.scripts.parent / "src/agent_ssh").mkdir(parents=True, exist_ok=True)
    (seed.support / "installer-instance-python-version.txt").write_text("cpython@3.10.20\n")
    proof = seed.root.parent / "application.json"
    helper_proof = seed.root.parent / "bootstrap.json"
    seed.env.update(APPLICATION_PROOF=str(proof), BOOTSTRAP_PROOF=str(helper_proof))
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
    helper_probe = (
        "import json,os,sys; from pathlib import Path; "
        "Path(os.environ['BOOTSTRAP_PROOF']).write_text(json.dumps(list(sys.version_info[:3])))"
    )
    samples = []
    for sample in range(2 if scenario == "install" else 1):
        candidate = seed.root / "versions" / f"candidate-{sample}"
        application = candidate / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if shell == "bash":
            program = (
                "set -euo pipefail\n"
                f". {_quote(seed.scripts / 'installer-bootstrap.sh', shell)}\n"
                + _function(seed, shell, "_create_application_venv") + "\n"
                "_initialize_ssh_bootstrap Inspect\n"
                f'"$SSH_BOOTSTRAP_PYTHON" -I -S -B -c {_quote(helper_probe, shell)}\n'
                f"SCRIPT_DIR={_quote(seed.scripts, shell)}\n"
                f"PLUGIN_DIR={_quote(seed.scripts.parent, shell)}\nPKG_SRC_DIR=\"$PLUGIN_DIR/src/agent_ssh\"\n"
                f"INSTALL_DIR={_quote(seed.root, shell)}\nLOCAL_BIN=\"$INSTALL_DIR/tools\"\n"
                f"VENV_DIR={_quote(candidate, shell)}\nVENV_PYTHON={_quote(application, shell)}\nFORCE=0\n"
                f"_RUNTIME_CONSTRUCTION_REUSE={int(scenario == 'reuse')}\n"
                "_versioned_slot_clean() { :; }\n_ensure_uv_index() { :; }\n"
                "_ok() { :; }\n_skip() { :; }\n"
                "_fail() { printf '%s\\n' \"$1\" >&2; }\n"
                f"export BASH_ENV={_quote(startup, shell)} ENV={_quote(startup, shell)}\n"
            )
            if scenario == "unprepared":
                program += f"export UV_PYTHON_INSTALL_DIR={_quote(empty_store, shell)}\n"
        else:
            program = (
                "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
                f". {_quote(seed.scripts / 'versioned_runtime_native.ps1', shell)}\n"
                f". {_quote(seed.support / 'installer-engine.ps1', shell)}\n"
                f". {_quote(seed.scripts / 'installer-bootstrap.ps1', shell)}\n"
                + _function(seed, shell, "New-SshApplicationVenv") + "\n"
                "Initialize-SshBootstrap -Operation Inspect\n"
                f"& $script:SshInstallerSelection.Python -I -S -B -c {_quote(helper_probe, shell)}\n"
                f"$InstallDir={_quote(seed.root, shell)}\n$LocalBin=Join-Path $InstallDir 'tools'\n"
                f"$PluginDir={_quote(seed.scripts.parent, shell)}\n$PkgSrcDir=Join-Path $PluginDir 'src/agent_ssh'\n"
                f"$VenvDir={_quote(candidate, shell)}\n$VenvPython={_quote(application, shell)}\n"
                "$Force=$false\n$WheelProfile=''\n"
                f"$script:RuntimeConstructionReuse=${str(scenario == 'reuse').lower()}\n"
                "function Invoke-VersionedSlotClean {}\n"
                f"function Ensure-Uv {{ {_quote(seed.uv, shell)} }}\n"
                "function Ensure-UvIndex {}\nfunction Write-Fail { param($Message) throw $Message }\n"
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
    record_property("ssh_application_construction", json.dumps({
        "shell": shell, "materialized": materialized, "scenario": scenario,
        "bootstrap_python": "3.10.20", "application_python": "3.11.18",
        "network": "disabled", "samples_seconds": samples, "ambient_calls": 0,
    }, sort_keys=True))
