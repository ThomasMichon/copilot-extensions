"""Isolated Codespaces application construction and canonical feed discovery."""
from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
from typing import TypedDict

import pytest

from test_codespaces_installer_bootstrap import (
    Seed, _quote, prepared_uninstall_python as prepared_uninstall_python,
    seed as seed, support,
)

pytestmark = [
    pytest.mark.portfolio_tier("T2"), pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
]


def _function(seed: Seed, shell: str, name: str) -> str:
    entry = seed.scripts / ("install.sh" if shell == "bash" else "install.ps1")
    pattern = rf"^{name}\(\) [{{(].*?^[}})]" if shell == "bash" else rf"^function {name} \{{.*?^\}}"
    match = re.search(pattern, entry.read_text(), re.M | re.S)
    assert match is not None
    return match.group()


def _run(seed: Seed, shell: str, program: str, *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    if shell == "bash":
        command = [support._host(shell), "--noprofile", "--norc", "-c", program]
    else:
        harness = seed.scripts / "construction-probe.ps1"
        harness.write_text(program, encoding="utf-8")
        command = [support._host(shell), "-NoProfile", "-File", str(harness)]
    return subprocess.run(
        command, capture_output=True, text=True, env=seed.env,
        cwd=cwd or seed.root.parent, timeout=40, creationflags=support.FLAGS,
    )


class CandidateFiles(TypedDict):
    logical_bytes: int
    allocated_bytes: int | None


def measure_candidate_files(root: Path) -> CandidateFiles:
    """Count regular-file allocations once per inode, without following venv symlinks."""
    seen: set[tuple[int, int]] = set()
    logical = 0
    allocated: int | None = 0 if os.name == "posix" else None
    for path in root.rglob("*"):
        info = path.lstat()
        identity = (info.st_dev, info.st_ino)
        if not stat.S_ISREG(info.st_mode) or identity in seen:
            continue
        seen.add(identity)
        logical += info.st_size
        if allocated is not None:
            blocks = getattr(info, "st_blocks", None)
            allocated = allocated + blocks * 512 if blocks is not None else None
    return {"logical_bytes": logical, "allocated_bytes": allocated}


@pytest.mark.skipif(os.name != "posix", reason="POSIX inode and allocation accounting")
def test_candidate_file_measurement_counts_hardlinks_but_not_symlink_targets(
    tmp_path: Path,
) -> None:
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    source = candidate / "owned"
    source.write_bytes(b"sample")
    (candidate / "hardlink").hardlink_to(source)
    outside = tmp_path / "outside"
    outside.write_bytes(b"not part of the candidate")
    (candidate / "symlink").symlink_to(outside)

    blocks = getattr(source.stat(), "st_blocks", None)
    assert type(blocks) is int
    assert measure_candidate_files(candidate) == {
        "logical_bytes": len(b"sample"),
        "allocated_bytes": blocks * 512,
    }


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("scenario", ("install", "dev", "unprepared", "reuse"))
def test_codespaces_application_construction(
    seed: Seed, shell: str, materialized: bool, scenario: str,
    record_property: Callable[[str, object], None],
) -> None:
    (seed.support / "installer-instance-python-version.txt").write_text("cpython@3.10.20\n")
    proof = seed.root.parent / "application.json"
    bootstrap_proof = seed.root.parent / "bootstrap.json"
    seed.env.update(APPLICATION_PROOF=str(proof), BOOTSTRAP_PROOF=str(bootstrap_proof))
    empty_store = seed.root.parent / "empty-store"
    empty_store.mkdir()
    shell_startup = seed.root.parent / "foreign-shell-startup.sh"
    shell_startup.write_text('printf called > "$AMBIENT_MARKER"\nexit 91\n')
    before = {str(p): p.read_bytes() for p in seed.root.rglob("*") if p.is_file()}
    probe = (
        "import json,os,sys; from pathlib import Path; "
        "Path(os.environ['APPLICATION_PROOF']).write_text(json.dumps({"
        "'version':list(sys.version_info[:3]),'prefix':sys.prefix,'base':sys.base_prefix}))"
    )
    helper_probe = (
        "import json,os,sys; from pathlib import Path; "
        "Path(os.environ['BOOTSTRAP_PROOF']).write_text(json.dumps(list(sys.version_info[:3])))"
    )
    (seed.scripts / "versioned_runtime.py").write_text("print('')\n")
    samples = []
    for sample in range(2 if scenario in ("install", "dev") else 1):
        candidate = seed.root / "versions" / f"candidate-{sample}"
        application = candidate / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if shell == "bash":
            functions = "\n".join(_function(seed, shell, name) for name in (
                "_bootstrap_python", "_create_application_venv", "deploy_venv", "do_dev",
            ))
            program = (
                "set -euo pipefail\n"
                f". {_quote(seed.scripts / 'installer-bootstrap.sh', shell)}\n"
                f"SCRIPT_DIR={_quote(seed.scripts, shell)}\n"
                f"{functions}\n_initialize_codespaces_bootstrap Inspect\n"
                f'"$CODESPACES_BOOTSTRAP_PYTHON" -I -S -B -c {_quote(helper_probe, shell)}\n'
                f"UV_CMD={_quote(seed.uv, shell)}\n"
                f"INSTALL_DIR={_quote(seed.root, shell)}\nLOCAL_BIN=\"$INSTALL_DIR/tools\"\n"
                f"PLUGIN_DIR={_quote(seed.scripts.parent, shell)}\n"
                f"VENV_DIR={_quote(candidate, shell)}\nVENV_PYTHON={_quote(application, shell)}\n"
                "SRC_VERSION=fixture\nSERVICE_NAME=fixture\n"
                f"_RUNTIME_CONSTRUCTION_REUSE={int(scenario == 'reuse')}\n"
                "_assert_source_runtime() { :; }\n_versioned_slot_clean() { :; }\n"
                "_assert_uv() { :; }\n_ensure_uv_index() { :; }\n"
                "_step() { :; }\n_ok() { :; }\n_fail() { printf '%s\\n' \"$1\" >&2; }\n"
                "_run_versioned_runtime() { :; }\n_resolve_dev_slot_owner() { printf fixture; }\n"
                "_payload_hash() { printf fixture; }\n_runtime_construction_begin() { :; }\n"
                f"_install_package_into() {{ \"$1\" -I -B -c {_quote(probe, shell)}; return 74; }}\n"
                f"export BASH_ENV={_quote(shell_startup, shell)} ENV={_quote(shell_startup, shell)}\n"
            )
            if scenario == "unprepared":
                program += f"export UV_PYTHON_INSTALL_DIR={_quote(empty_store, shell)}\n"
            if scenario == "dev":
                program += "do_dev\n"
            else:
                program += "deploy_venv\n"
                if scenario != "reuse":
                    program += f'"$VENV_PYTHON" -I -B -c {_quote(probe, shell)}\n'
        else:
            functions = "\n".join(_function(seed, shell, name) for name in (
                "New-CodespacesApplicationVenv", "Deploy-Venv", "Invoke-Dev",
            ))
            program = (
                "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
                f". {_quote(seed.scripts / 'versioned_runtime_native.ps1', shell)}\n"
                f". {_quote(seed.support / 'installer-engine.ps1', shell)}\n"
                f". {_quote(seed.scripts / 'installer-bootstrap.ps1', shell)}\n"
                f"{functions}\nInitialize-CodespacesBootstrap -Operation Inspect\n"
                f"& $script:CodespacesInstallerSelection.Python -I -S -B -c {_quote(helper_probe, shell)}\n"
                f"$UvCommand={_quote(seed.uv, shell)}\n$InstallDir={_quote(seed.root, shell)}\n"
                "$LocalBin=Join-Path $InstallDir 'tools'\n"
                f"$PluginDir={_quote(seed.scripts.parent, shell)}\n"
                f"$VenvDir={_quote(candidate, shell)}\n$VenvPython={_quote(application, shell)}\n"
                "$SrcVersion='fixture'\n$VersionedRuntime=$true\n$Force=$false\n"
                f"$script:RuntimeConstructionReuse=${str(scenario == 'reuse').lower()}\n"
                "function Assert-SourceRuntime {}\nfunction Invoke-VersionedSlotClean {}\n"
                "function Assert-Uv {}\nfunction Write-ServiceOk {}\nfunction Write-Step {}\n"
                "function Write-Ok {}\nfunction Write-Warn {}\n"
                "function Write-ServiceErr { param($Message) [Console]::Error.WriteLine($Message) }\n"
                "function Resolve-DevSlotOwner { 'fixture' }\n"
                "function Get-BootstrapPython { $script:CodespacesInstallerSelection.Python }\n"
                "function Invoke-VersionedRuntime { [pscustomobject]@{ExitCode=0;Output=''} }\n"
                "function Get-PayloadHash { 'fixture' }\nfunction Start-RuntimeConstruction {}\n"
                "function Stop-RuntimeConstruction {}\n"
                "function Test-PythonVenv { param($Dir,$Python) Test-Path (Join-Path $Dir 'pyvenv.cfg') }\n"
                f"function Install-PackageInto {{ param($Python) & $Python -I -B -c {_quote(probe, shell)}; $false }}\n"
            )
            if scenario == "unprepared":
                program += f"$env:UV_PYTHON_INSTALL_DIR={_quote(empty_store, shell)}\n"
            program += (
                "if (Invoke-Dev) { throw 'Fixture must stop before package installation' }\n"
                if scenario == "dev" else
                "if (-not (Deploy-Venv)) { exit 1 }\n"
            )
            if scenario not in ("dev", "reuse"):
                program += f"& $VenvPython -I -B -c {_quote(probe, shell)}\n"
            program += (
                "if ($env:UV_PYTHON -cne 'unrelated-python' -or $env:UV_NO_MANAGED_PYTHON -cne '1' "
                "-or $env:UV_CONFIG_FILE -cne 'missing-relative.toml') { throw 'Caller selectors changed' }\n"
            )
        started = time.monotonic()
        result = _run(seed, shell, program)
        samples.append(time.monotonic() - started)
        assert json.loads(bootstrap_proof.read_text()) == [3, 10, 20]
        if scenario in ("install", "dev"):
            assert (result.returncode == 0) == (scenario == "install" or shell != "bash"), result.stdout + result.stderr
            observed = json.loads(proof.read_text())
            assert observed["version"] == [3, 12, 16]
            assert Path(observed["prefix"]).is_relative_to(seed.root / "versions")
            expected_base = seed.python.parent if os.name == "nt" else seed.python.parent.parent
            assert Path(observed["base"]).resolve() == expected_base
        elif scenario == "unprepared":
            assert result.returncode != 0, result.stdout + result.stderr
            assert not proof.exists() and not (candidate / "pyvenv.cfg").exists()
        else:
            assert result.returncode == 0, result.stdout + result.stderr
            assert not proof.exists() and not candidate.exists()
        assert all(Path(path).read_bytes() == value for path, value in before.items())
        assert not Path(seed.env["AMBIENT_MARKER"]).exists()
    record_property("codespaces_application_construction", json.dumps({
        "shell": shell, "materialized": materialized, "scenario": scenario,
        "bootstrap_python": "3.10.20", "application_python": "3.12.16",
        "network": "disabled", "samples_seconds": samples, "ambient_calls": 0,
    }, sort_keys=True))


@pytest.mark.parametrize("shell", ("bash",))
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("scenario", (
    "caller-default", "payload-default", "relative-site", "absolute-site",
    "relative-config", "absolute-config", "explicit-uv", "invalid-config",
    "relative-uv-config", "absolute-uv-config",
    "relative-uv-working-dir", "absolute-uv-working-dir", "relative-constraint", "relative-tls",
))
def test_codespaces_feed_discovery(
    seed: Seed, shell: str, materialized: bool, scenario: str,
    record_property: Callable[[str, object], None],
) -> None:
    caller = seed.root.parent / "caller"
    caller.mkdir()
    for name in tuple(seed.env):
        if name.startswith(("PIP_", "UV_")) and name not in (
            "UV_PYTHON_INSTALL_DIR", "UV_CACHE_DIR", "UV_OFFLINE", "UV_PYTHON_DOWNLOADS",
        ):
            seed.env.pop(name)
    seed.env.pop("VIRTUAL_ENV", None)
    seed.env.pop("CONDA_PREFIX", None)
    seed.env.pop("SSL_CERT_FILE", None)
    seed.env.pop("SSL_CERT_DIR", None)
    for name in ("pip", "pip3"):
        poison = seed.tools / name
        poison.write_text('#!/bin/sh\nprintf called > "$AMBIENT_MARKER"\nexit 91\n')
        poison.chmod(0o700)
    expected = "https://pip.example.invalid/simple"
    if scenario.endswith("uv-working-dir"):
        expected = "__absent__"
        context = caller / "uv-context"
        context.mkdir()
        (context / "selected.toml").write_text(
            '[[index]]\nname="fixture"\nurl="https://selected-uv.example.invalid/simple"\ndefault=true\n',
        )
        (caller / "selected.toml").write_text(
            '[[index]]\nname="wrong"\nurl="https://unintended.example.invalid/simple"\ndefault=true\n',
        )
        seed.env["UV_WORKING_DIR"] = (
            "uv-context" if scenario == "relative-uv-working-dir" else str(context)
        )
        seed.env["UV_CONFIG_FILE"] = "selected.toml"
    elif scenario in ("relative-constraint", "relative-tls"):
        seed.env["PIP_INDEX_URL"] = expected
        if scenario == "relative-constraint":
            (caller / "constraints.txt").write_text("fixture-package==1.0\n")
            seed.env["UV_CONSTRAINT"] = "constraints.txt"
        else:
            (caller / "certs").mkdir()
            shutil.copyfile(
                Path(__file__).resolve().parents[3] / "tools/fixtures/wheel-feed-localhost.pem",
                caller / "certs/ca.pem",
            )
            for name in ("trust-one", "trust-two"):
                (caller / name).mkdir()
            seed.env["SSL_CERT_FILE"] = "certs/ca.pem"
            seed.env["SSL_CERT_DIR"] = "trust-one:trust-two"
    elif scenario.endswith("uv-config"):
        expected = "__absent__"
        explicit = caller / "explicit-uv.toml"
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
        if scenario == "payload-default":
            expected = "__absent__"
    elif scenario.endswith("config"):
        explicit = caller / "pip.conf"
        expected = "https://explicit.example.invalid/simple"
        explicit.write_text(
            "[global]\nindex-url=" + expected + "\n" if scenario != "invalid-config" else
            "[global\nindex-url=https://private.example.invalid/secret-value\n",
        )
        (seed.scripts.parent / "pip.conf").write_text(
            "[global]\nindex-url=https://unintended.example.invalid/simple\n",
        )
        seed.env["PIP_CONFIG_FILE"] = (
            str(explicit) if scenario == "absolute-config" else "pip.conf"
        )
    elif scenario == "explicit-uv":
        seed.env["UV_DEFAULT_INDEX"] = expected
        seed.env["PIP_CONFIG_FILE"] = "missing"
    else:
        user = Path(seed.env["HOME"]) / (
            "data/pip/pip.conf" if sys.platform == "darwin" else "config/pip/pip.conf"
        )
        user.parent.mkdir(parents=True, exist_ok=True)
        user.write_text("[global]\nindex-url=https://user.example.invalid/simple\n")
        prefix = caller / "site"
        prefix.mkdir()
        (prefix / "pyvenv.cfg").write_text("fixture\n")
        expected = "https://site.example.invalid/simple"
        (prefix / "pip.conf").write_text(f"[global]\nindex-url={expected}\n")
        seed.env["VIRTUAL_ENV"] = "site" if scenario == "relative-site" else str(prefix)
    install_proof = seed.root.parent / "install-settings.txt"
    install_cwd = seed.root.parent / "install-cwd.txt"
    seed.env["FEED_INSTALL_PROOF"] = str(install_proof)
    seed.env["FEED_INSTALL_CWD"] = str(install_cwd)
    libraries = "\n".join(
        f"{name}={_quote(seed.scripts.parent, shell)}" for name in (
            "SSH_MGR_DIR", "CRED_RELAY_DIR", "CFG_MIGRATE_DIR", "ZDD_DIR",
            "VENUE_COPILOT_DIR", "SESSION_LIVENESS_PROBE_DIR", "SINGLE_INSTANCE_LEASE_DIR",
            "REMOTE_LOGIN_SHELL_DIR", "UPDATE_DRIVER_DIR", "PROCESS_TELEMETRY_DIR",
            "CLI_CORE_DIR", "KILLSWITCH_DIR",
        )
    )
    program = (
        "set -euo pipefail\n"
        f". {_quote(seed.scripts / 'installer-bootstrap.sh', shell)}\n"
        "_initialize_codespaces_bootstrap Inspect\n"
        f"PLUGIN_DIR={_quote(seed.scripts.parent, shell)}\n"
        f"UV_CMD={_quote(seed.uv, shell)}\n"
        "_fail() { printf '%s\\n' \"$1\" >&2; }\n_step() { :; }\n"
        + _function(seed, shell, "_bootstrap_python") + "\n"
        + _function(seed, shell, "_ensure_uv_index")
        + "\n" + _function(seed, shell, "_install_package_into") + "\n" + libraries + "\n"
        + "_assert_source_runtime() { :; }\n"
        # Keep the actual install caller/argv/context, but ask UV only for settings.
        + "invoke_uv_pip_install_resilient() {\n"
        ' local uv="$1" argument; shift; local arguments=()\n'
        ' printf "%s\\n" "$PWD" >"$FEED_INSTALL_CWD"\n'
        ' if [[ -n "${UV_CONSTRAINT:-}" ]]; then\n'
        '  [[ "$(cat -- "$UV_CONSTRAINT")" == "fixture-package==1.0" ]] || return 92\n'
        " fi\n"
        ' if [[ -n "${SSL_CERT_FILE:-}" ]]; then\n'
        '  [[ -f "$SSL_CERT_FILE" ]] || return 93\n'
        '  local directory; local directories=(); IFS=: read -ra directories <<<"$SSL_CERT_DIR"\n'
        '  for directory in "${directories[@]}"; do [[ -d "$directory" ]] || return 94; done\n'
        " fi\n"
        ' for argument do [[ "$argument" == --quiet ]] || arguments+=("$argument"); done\n'
        ' "$uv" --show-settings pip install "${arguments[@]}" >"$FEED_INSTALL_PROOF" 2>&1\n'
        "}\n_ensure_uv_index\n"
        '_install_package_into "$CODESPACES_BOOTSTRAP_PYTHON"\n'
        'printf "%s\\n" "${UV_DEFAULT_INDEX-__absent__}"\n'
    )
    started = time.monotonic()
    result = _run(seed, shell, program, cwd=caller)
    elapsed = time.monotonic() - started
    if scenario == "invalid-config":
        assert result.returncode != 0, result.stdout + result.stderr
        assert "Cannot read package index configuration." in result.stderr
        assert "private.example.invalid" not in result.stdout + result.stderr
        assert "secret-value" not in result.stdout + result.stderr
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == expected
        assert Path(install_cwd.read_text().strip()) == caller
        installation = install_proof.read_text()
        selected_host = (
            "selected-uv.example.invalid" if scenario.endswith("uv-working-dir") else
            "explicit-uv.example.invalid" if scenario.endswith("uv-config") else
            "uv.example.invalid" if scenario == "payload-default" else
            expected.split("/")[2]
        )
        assert selected_host in installation, installation
        assert "unintended.example.invalid" not in installation
        if scenario != "caller-default":
            assert "caller.example.invalid" not in installation
    assert not Path(seed.env["AMBIENT_MARKER"]).exists()
    record_property("codespaces_feed_discovery", json.dumps({
        "shell": shell, "materialized": materialized, "scenario": scenario,
        "network": "disabled", "samples_seconds": [elapsed], "ambient_calls": 0,
    }, sort_keys=True))


@pytest.mark.parametrize("failure", (False, True), ids=("success", "failure"))
@pytest.mark.parametrize("shell", ("pwsh",))
def test_construction_restores_caller_environment(tmp_path: Path, shell: str, failure: bool) -> None:
    host = shutil.which(shell)
    if not host:
        pytest.skip("This control requires PowerShell Core")
    root = Path(__file__).resolve().parents[3]
    script = root / "plugins/agent-codespaces/scripts/install.ps1"
    source = script.read_text()
    match = re.search(r"^function New-CodespacesApplicationVenv \{.*?^\}", source, re.M | re.S)
    assert match is not None
    program = (
        "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
        f"function Get-CodespacesInstallerSupport {{ {_quote(root / 'libs/installer-engine', 'pwsh')} }}\n"
        f". {_quote(root / 'libs/installer-engine/bootstrap-uv.ps1', 'pwsh')}\n"
        "$keys=@((Get-UvBootstrapEnvironment).Keys)+@('UV_CONFIG_FILE','UV_NO_CONFIG')\n"
        "foreach ($key in $keys) { [Environment]::SetEnvironmentVariable($key,'foreign','Process') }\n"
        "Remove-Item Env:CONDA_PREFIX -ErrorAction SilentlyContinue\n"
        "$UvCommand='fixture'\n"
        "function New-SignedVenv {\n"
        " $remaining=@($keys | Where-Object { $_ -ne 'UV_NO_CONFIG' -and "
        "[Environment]::GetEnvironmentVariables('Process').Contains($_) })\n"
        " if ($remaining.Count) { throw ('Foreign selectors remain: '+($remaining -join ',')) }\n"
        " if ($env:UV_NO_CONFIG -cne '1') { throw 'UV configuration is not isolated' }\n"
        + (" throw 'fixture-construction-failure'\n" if failure else " return $true\n")
        + "}\n" + match.group() + "\n"
        "try { $created=New-CodespacesApplicationVenv -Directory 'fixture' -Python 'fixture' }\n"
        "catch { if ($_.Exception.Message -cne 'fixture-construction-failure') { throw } }\n"
        "$changed=@($keys | Where-Object { $_ -ne 'CONDA_PREFIX' -and "
        "[Environment]::GetEnvironmentVariable($_,'Process') -cne 'foreign' })\n"
        "if ($changed.Count) { throw ('Caller environment changed: '+($changed -join ',')) }\n"
        "if (Test-Path Env:CONDA_PREFIX) { throw 'Absent caller selector was created' }\n"
        "'restored'\n"
    )
    harness = tmp_path / "restore-environment.ps1"
    harness.write_text(program, encoding="utf-8")
    result = subprocess.run(
        [host, "-NoProfile", "-File", str(harness)], capture_output=True, text=True,
        timeout=15, creationflags=support.FLAGS,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "restored"
