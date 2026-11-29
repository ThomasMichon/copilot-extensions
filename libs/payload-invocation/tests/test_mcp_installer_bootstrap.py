"""MCP early helpers retain exact managed selection and source-action caching."""
from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import re
import subprocess
import time

import pytest

import test_codespaces_installer_bootstrap as shared
from test_codespaces_installer_bootstrap import prepared_uninstall_python  # noqa: F401

pytestmark = shared.pytestmark
seed = shared.seed


def _function(seed: shared.Seed, name: str, shell: str, *, source: bool = False) -> str:
    suffix = "sh" if shell == "bash" else "ps1"
    entry = seed.scripts / (("source-runtime." if source else "init.") + suffix)
    pattern = rf"^{name}\(\) [{{(].*?^[}})]" if shell == "bash" else rf"^function {name} \{{.*?^\}}"
    match = re.search(pattern, entry.read_text(), re.M | re.S)
    assert match is not None
    return match.group()


def _run(seed: shared.Seed, shell: str, operation: str) -> subprocess.CompletedProcess[str]:
    quote = shared._quote
    probe = (
        "import json,sys; print(json.dumps({'python':sys.executable,"
        "'version':list(sys.version_info[:3]),'stdin':sys.stdin.read(),"
        "'isolated':sys.flags.isolated,'bytecode':sys.dont_write_bytecode}))"
    )
    if shell == "bash":
        code = (
            f". {quote(seed.scripts / 'installer-bootstrap.sh', shell)}\n"
            "WHEEL_PROFILE=''\n"
            + _function(seed, "_bootstrap_python", shell) + "\n"
            f"_initialize_mcp_bootstrap {operation} || exit $?\n"
            f'"$(_bootstrap_python)" -I -B -c {quote(probe, shell)}\n'
        )
        command = [shared.support._host(shell), "--noprofile", "--norc", "-c", code]
    else:
        code = (
            "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
            f". {quote(seed.scripts / 'versioned_runtime_native.ps1', shell)}\n"
            f". {quote(seed.scripts / 'installer-bootstrap.ps1', shell)}\n"
            "$WheelProfile=''\n$script:McpInstallerSelection=$null\n"
            + _function(seed, "Get-BootstrapPython", shell) + "\n"
            f"Initialize-McpBootstrap -Operation {operation}\n"
            f"& (Get-BootstrapPython -ExternalOnly) -I -B -c {quote(probe, shell)}\n"
            "exit $LASTEXITCODE\n"
        )
        harness = seed.scripts / "seed-probe.ps1"
        harness.write_text(code, encoding="utf-8")
        command = [shared.support._host(shell), "-NoProfile", "-File", str(harness)]
    return subprocess.run(
        command, input="caller input\n", capture_output=True, text=True, env=seed.env,
        cwd=seed.root.parent, timeout=40, creationflags=shared.support.FLAGS,
    )


@pytest.mark.parametrize("shell", shared.support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-mcp",), indirect=True)
@pytest.mark.parametrize(
    "mode", ("Prepare", "Inspect", "missing-uv", "missing-request", "unprepared",
             "cold-uv", "source-install", "source-stamp"),
)
def test_mcp_installer_seed(
    seed: shared.Seed, shell: str, materialized: bool, mode: str,
    record_property: Callable[[str, object], None],
) -> None:
    if mode in ("missing-uv", "cold-uv"):
        hidden = seed.uv.with_name("unavailable-" + seed.uv.name)
        seed.uv.rename(hidden)
        seed.env["SEED_TEST_UV"] = str(hidden)
    if mode == "missing-request":
        (seed.support / "installer-instance-python-version.txt").unlink()
    if mode == "unprepared":
        store = seed.root.parent / "empty-store"
        store.mkdir()
        seed.env["UV_PYTHON_INSTALL_DIR"] = str(store)
    if mode == "cold-uv":
        seed.env["UV_INSTALL_DIR"] = str(seed.root.parent / "user tools")
        if shell == "bash":
            downloader = seed.tools / "curl"
            downloader.write_text(
                "#!/bin/sh\ncat <<'INERT_INSTALLER'\n"
                'mkdir -p "$UV_INSTALL_DIR"\ncp "$SEED_TEST_UV" "$UV_INSTALL_DIR/uv"\n'
                'chmod +x "$UV_INSTALL_DIR/uv"\nINERT_INSTALLER\n', encoding="utf-8",
            )
            downloader.chmod(0o700)
        else:
            entry = seed.scripts / "installer-bootstrap.ps1"
            text = entry.read_text()
            entry.write_text(text[:text.index("if ($PrepareUv) {")] + (
                "if ($PrepareUv) {\n"
                " [void][IO.Directory]::CreateDirectory($env:UV_INSTALL_DIR)\n"
                f" [IO.File]::Copy($env:SEED_TEST_UV, (Join-Path $env:UV_INSTALL_DIR '{seed.uv.name}'))\n"
                " exit 0\n}\n"
            ), encoding="utf-8")
    before = {str(p): p.read_bytes() for p in seed.root.rglob("*") if p.is_file()}
    samples = []
    for _ in range(2 if mode in ("Prepare", "Inspect") else 1):
        started = time.monotonic()
        if mode.startswith("source-"):
            proof = seed.root.parent / "source-proof.json"
            seed.env["SEED_SOURCE_PROOF"] = str(proof)
            (seed.scripts / "versioned_runtime_source.py").write_text(
                "import json,os,sys\nfrom pathlib import Path\n"
                "target=Path(os.environ['SEED_SOURCE_PROOF'])\n"
                "calls=json.loads(target.read_text())['calls'] if target.exists() else 0\n"
                "target.write_text(json.dumps({'calls':calls+1,"
                "'python':sys.executable,'isolated':sys.flags.isolated,"
                "'bytecode':sys.dont_write_bytecode}),encoding='utf-8')\n"
                "print(json.dumps({'runtime_version':'1.0.0'}))\n", encoding="utf-8",
            )
            seed.env.update(
                COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN="fixture",
                COPILOT_EXTENSIONS_RUNTIME_SOURCE_TARGET="fixture",
            )
            action = mode.removeprefix("source-")
            entry = seed.scripts / ("init.sh" if shell == "bash" else "init.ps1")
            text = entry.read_text()
            marker = "    _initialize_source_runtime || exit 1\n" if shell == "bash" else "    Initialize-SourceRuntime\n"
            assert text.count(marker) == 1
            stop = "_assert_source_runtime || exit 1\n" * 2 if shell == "bash" else "Assert-SourceRuntime\n" * 2
            entry.write_text(text.replace(marker, marker + stop + "exit 0\n"), encoding="utf-8")
            command = (
                [shared.support._host(shell), str(entry), action, "--install-dir", str(seed.root)]
                if shell == "bash" else
                [shared.support._host(shell), "-NoProfile", "-File", str(entry),
                 "-Action", action, "-InstallDir", str(seed.root)]
            )
            result = subprocess.run(
                command, capture_output=True, text=True, env=seed.env,
                cwd=seed.root.parent, timeout=40, creationflags=shared.support.FLAGS,
            )
        else:
            result = _run(seed, shell, "Prepare" if mode in ("Prepare", "cold-uv") else "Inspect")
        samples.append(time.monotonic() - started)
        success = mode not in ("missing-uv", "missing-request", "unprepared")
        assert (result.returncode == 0) == success, result.stdout + result.stderr
        assert not Path(seed.env["AMBIENT_MARKER"]).exists()
        if mode in ("Prepare", "Inspect", "cold-uv"):
            observed = json.loads(result.stdout)
            assert Path(observed["python"]).resolve() == seed.python
            assert observed["version"] == [3, 11, 18]
            assert observed["stdin"] == "caller input\n"
            assert observed["isolated"] == 1 and observed["bytecode"]
        elif mode.startswith("source-"):
            observed = json.loads(proof.read_text())
            assert Path(observed["python"]).resolve() == seed.python
            assert observed["calls"] == 3 and observed["isolated"] == 1 and observed["bytecode"]
        assert {str(p): p.read_bytes() for p in seed.root.rglob("*") if p.is_file()} == before
    calls = seed.log.read_text().splitlines() if seed.log.exists() else []
    assert not any(" pip " in call or " run " in call for call in calls)
    if mode not in ("Prepare", "cold-uv", "source-install"):
        assert not any("python install" in call for call in calls)
    if mode in ("Prepare", "Inspect", "cold-uv", "source-install", "source-stamp"):
        assert sum("python find" in call for call in calls) == len(samples), calls
        assert any(
            "python find --no-project --system --managed-python --no-python-downloads cpython@3.11.18"
            in call for call in calls
        )
    record_property("mcp_installer_seed", json.dumps({
        "plugin": "agent-mcp", "shell": shell, "materialized": materialized, "mode": mode,
        "network": "disabled", "bootstrap_python": "3.11.18", "ambient_calls": 0,
        "uv_calls": calls, "samples_seconds": samples,
    }, sort_keys=True))


@pytest.mark.parametrize("shell", (
    pytest.param("powershell", marks=pytest.mark.skipif(
        os.name != "nt", reason="Windows PowerShell is Windows-only",
    )),
    "pwsh",
))
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-mcp",), indirect=True)
def test_mcp_stamp_retains_bootstrap_after_checkout_removal(
    seed: shared.Seed, shell: str, materialized: bool,
    record_property: Callable[[str, object], None],
) -> None:
    quote = shared._quote
    code = (
        "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
        f". {quote(seed.scripts / 'installer-bootstrap.ps1', shell)}\n"
        f"$PluginDir={quote(seed.scripts.parent, shell)}\n"
        f"$InstallDir={quote(seed.root, shell)}\n"
        f"$LocalBin={quote(seed.tools, shell)}\n"
        "$SrcVersion='1.0.0'\n$script:SourceRuntimeIdentity=$null\n"
        "$utf8NoBom=New-Object System.Text.UTF8Encoding($false)\n"
        "function Write-Step {}\nfunction Write-Ok {}\n"
        "function Assert-SourceRuntime {}\nfunction Assert-SourceSnapshot {}\n"
        "function Deploy-SelfProvisioningBinstub {}\n"
        + _function(seed, "Invoke-Stamp", shell) + "\nInvoke-Stamp\n"
    )
    harness = seed.scripts / "stamp-probe.ps1"
    harness.write_text(code, encoding="utf-8")
    started = time.monotonic()
    result = subprocess.run(
        [shared.support._host(shell), "-NoProfile", "-File", str(harness)],
        capture_output=True, text=True, env=seed.env, cwd=seed.root.parent,
        timeout=40, creationflags=shared.support.FLAGS,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not seed.log.exists(), "Stamp acquired or selected an interpreter"
    snapshot = Path((seed.root / "payload-dir").read_text().strip())
    for name in (
        "bootstrap-uv.sh", "bootstrap-uv.ps1", "installer-instance-python-version.txt",
        "native_owned.sh", "native_capture.sh", "bootstrap-capture.ps1", "bootstrap-capture.exe",
        "installer-engine.sh", "installer-engine.ps1", "installer_pip_index.py",
        "installer_dependency_policy.py", "installer_dependency_config.py",
        "installer_dependency_arguments.py", "installer_retained_content.py",
    ):
        assert (snapshot / "scripts" / name).is_file(), name
    source = seed.scripts.parents[2]
    source.rename(source.with_name("unavailable-source"))
    entry = snapshot / "scripts/init.ps1"
    text = entry.read_text()
    marker = "    Initialize-SourceRuntime\n"
    assert text.count(marker) == 1
    probe = "import json,sys; print(json.dumps(sys.executable))"
    text = text.replace(marker, marker + (
        "function Write-Step {}\n"
        "foreach ($name in @('UV_CONFIG_FILE','UV_INDEX_URL','UV_DEFAULT_INDEX','UV_INDEX')) {\n"
        " Remove-Item -LiteralPath \"Env:\\$name\" -ErrorAction SilentlyContinue\n"
        "}\n$env:UV_NO_CONFIG='1'\n"
        "$env:PIP_INDEX_URL='https://snapshot.example.invalid/simple'\n"
        "Ensure-UvIndex -UvCommand (Get-McpApplicationUv)\n"
        "if ($env:UV_DEFAULT_INDEX -cne $env:PIP_INDEX_URL) { throw 'Snapshot reader closure failed' }\n"
        f"& (Get-BootstrapPython -ExternalOnly) -I -B -c {quote(probe, shell)}\n"
        "exit $LASTEXITCODE\n"
    ))
    entry.write_text(text, encoding="utf-8")
    result = subprocess.run(
        [shared.support._host(shell), "-NoProfile", "-File", str(entry),
         "-Action", "provision", "-InstallDir", str(seed.root)],
        capture_output=True, text=True, env=seed.env, cwd=seed.root.parent,
        timeout=40, creationflags=shared.support.FLAGS,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert Path(json.loads(result.stdout)).resolve() == seed.python
    assert not Path(seed.env["AMBIENT_MARKER"]).exists()
    record_property("mcp_installer_seed", json.dumps({
        "plugin": "agent-mcp", "shell": shell, "materialized": materialized, "mode": "snapshot",
        "network": "disabled", "bootstrap_python": "3.11.18", "ambient_calls": 0,
        "samples_seconds": [time.monotonic() - started],
    }, sort_keys=True))
