"""Bridge construction retains managed application identity and caller selectors."""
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
from test_codespaces_installer_construction import _function, _run, measure_candidate_files

pytestmark = [
    pytest.mark.portfolio_tier("T2"), pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
]


def construction_section(seed: Seed, shell: str, action: str) -> str:
    """Keep actual install/update construction, stopping before package installation."""
    name = (
        "_install_slot_build" if action == "install" else "_update_core"
    ) if shell == "bash" else (
        "Invoke-InstallSlotBuild" if action == "install" else "Invoke-UpdateSlotBuild"
    )
    section = _function(seed, shell, name)
    boundary = (
        "    # Install package via uv" if action == "install" else
        '    _step "Updating agent-bridge package..."'
    ) if shell == "bash" else (
        "    # Install package via uv" if action == "install" else
        "    # Reinstall package via uv"
    )
    assert boundary in section
    return section.split(boundary, 1)[0] + "}\n"


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-bridge",), indirect=True)
@pytest.mark.parametrize("action", ("install", "update", "legacy"))
@pytest.mark.parametrize("scenario", ("build", "unprepared"))
def test_bridge_application_construction(
    seed: Seed, shell: str, materialized: bool, action: str, scenario: str,
    record_property: Callable[[str, object], None],
) -> None:
    (seed.support / "installer-instance-python-version.txt").write_text("cpython@3.10.20\n")
    proof = seed.root.parent / "application.json"
    helper_proof = seed.root.parent / "bootstrap.json"
    seed.env.update(APPLICATION_PROOF=str(proof), BOOTSTRAP_PROOF=str(helper_proof))
    empty = seed.root.parent / "empty-store"
    empty.mkdir()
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
    footprints = []
    for sample in range(2 if scenario == "build" else 1):
        candidate = seed.root / "versions" / f"candidate-{sample}"
        if action == "legacy":
            candidate.mkdir(parents=True)
        application = candidate / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        section = construction_section(seed, shell, action)
        if shell == "bash":
            program = (
                "set -euo pipefail\n"
                f". {_quote(seed.scripts / 'installer-bootstrap.sh', shell)}\n"
                f"SCRIPT_DIR={_quote(seed.scripts, shell)}\n"
                f"PLUGIN_DIR={_quote(seed.scripts.parent, shell)}\n"
                f"INSTALL_DIR={_quote(seed.root, shell)}\n"
                "_initialize_bridge_bootstrap Inspect\n"
                f'"$BRIDGE_BOOTSTRAP_PYTHON" -I -S -B -c {_quote(helper_probe, shell)}\n'
                + "\n".join(_function(seed, shell, name) for name in (
                    "_create_application_venv", "_venv_healthy",
                )) + "\n" + section
                + f"VENV_DIR={_quote(candidate, shell)}\nSRC_VERSION=fixture\n"
                f"VERSIONED_RUNTIME={int(action != 'legacy')}\n"
                "_ensure_uv_index() { :; }\n_step() { :; }\n_ok() { :; }\n_skip() { :; }\n"
                "_fail() { printf '%s\\n' \"$1\" >&2; }\n"
                f"export BASH_ENV={_quote(startup, shell)} ENV={_quote(startup, shell)}\n"
            )
            if scenario == "unprepared":
                program += f"export UV_PYTHON_INSTALL_DIR={_quote(empty, shell)}\n"
            program += "_install_slot_build\n" if action == "install" else "_update_core\n"
            program += f"{_quote(application, shell)} -I -B -c {_quote(probe, shell)}\n"
        else:
            program = (
                "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
                f". {_quote(seed.scripts / 'versioned_runtime_native.ps1', shell)}\n"
                f". {_quote(seed.support / 'installer-engine.ps1', shell)}\n"
                f". {_quote(seed.scripts / 'installer-bootstrap.ps1', shell)}\n"
                "Set-Item Function:New-SignedVenvShared ${function:New-SignedVenv}\n"
                + _function(seed, shell, "New-SignedVenv") + "\n" + section
                + "Initialize-BridgeBootstrap -Operation Inspect\n"
                f"& $script:BridgeInstallerSelection.Python -I -S -B -c {_quote(helper_probe, shell)}\n"
                f"$VenvDir={_quote(candidate, shell)}\n$VenvPython={_quote(application, shell)}\n"
                f"$VersionedRuntime=${str(action != 'legacy').lower()}\n$SrcVersion='fixture'\n"
                "function Ensure-UvIndex {}\nfunction Write-Step {}\nfunction Write-Ok {}\n"
                "function Write-Skip {}\nfunction Write-Warn {}\n"
                "function Write-Fail { param($Message) throw $Message }\n"
            )
            if scenario == "unprepared":
                program += f"$env:UV_PYTHON_INSTALL_DIR={_quote(empty, shell)}\n"
            program += (
                "Invoke-InstallSlotBuild\n" if action == "install" else
                "Invoke-UpdateSlotBuild -UseCutover $false\n"
            )
            program += f"& $VenvPython -I -B -c {_quote(probe, shell)}\n"
        started = time.monotonic()
        result = _run(seed, shell, program)
        samples.append(time.monotonic() - started)
        assert json.loads(helper_proof.read_text()) == [3, 10, 20]
        if scenario == "build":
            assert result.returncode == 0, result.stdout + result.stderr
            observed = json.loads(proof.read_text())
            assert observed["version"] == [3, 12, 16]
            assert Path(observed["prefix"]).is_relative_to(seed.root / "versions")
            expected_base = seed.python.parent if os.name == "nt" else seed.python.parent.parent
            assert Path(observed["base"]).resolve() == expected_base
            assert observed["config"] == "missing-relative.toml"
            assert observed["selector"] == "unrelated-python"
        else:
            assert result.returncode != 0, result.stdout + result.stderr
            assert not proof.exists() and not (candidate / "pyvenv.cfg").exists()
        assert all(Path(path).read_bytes() == value for path, value in before.items())
        assert not Path(seed.env["AMBIENT_MARKER"]).exists()
        footprint = measure_candidate_files(candidate)
        assert (footprint["logical_bytes"] > 0) == (scenario == "build")
        footprints.append(footprint)
    record_property("bridge_application_construction", json.dumps({
        "shell": shell, "materialized": materialized, "action": action, "scenario": scenario,
        "bootstrap_python": "3.10.20", "application_python": "3.12.16",
        "network": "disabled", "samples_seconds": samples, "ambient_calls": 0,
        "candidate_files": footprints,
    }, sort_keys=True))
