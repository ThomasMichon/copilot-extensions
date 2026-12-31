"""Verify Windows stamp and reconcile agree on the identity of a released payload."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from agent_procutil import no_window_kwargs

PLUGIN = Path(__file__).resolve().parents[1]
VERSION = "1.2.3"
HOSTS = [
    host for name in ("powershell.exe", "pwsh.exe") if (host := shutil.which(name))
] if os.name == "nt" else []
pytestmark = [
    pytest.mark.skipif(not HOSTS, reason="Windows PowerShell required"),
    pytest.mark.parametrize("host", HOSTS, ids=lambda host: Path(host).stem),
]

# Execute the production functions without entering installation or activation.
PROBE = r"""
param([string]$Payload, [string]$InstallDir, [string]$Stage, [string]$Snapshot, [switch]$Admit)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
$PayloadScripts = Join-Path $Payload 'scripts'
$PluginDir = $Payload
$NativeWheelSelection = $SourceRuntimeIdentity = $WheelProfile = $WheelDirectory = $WheelUv = $null
$VersionedRuntime = $true
$CellMode = $false
$Force = $false
$SrcVersion = '1.2.3'
$LinkDir = Join-Path (Join-Path $InstallDir 'versions') $SrcVersion
. (Join-Path $PayloadScripts 'versioned_runtime_native.ps1')
function Get-MachinesBootstrapPython { $env:FIXTURE_PYTHON }
$names = @(
    'Copy-InstallerStageDirectory', 'Get-PayloadHash', 'Get-BootstrapPython',
    'Assert-SourceRuntimeIdentity', 'Assert-CellPayloadIdentity',
    'Invoke-VersionedSlotClean', 'Write-LegacyPayloadConflict'
)
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    (Join-Path $PayloadScripts 'init.ps1'), [ref]$null, [ref]$null
)
foreach ($node in $ast.FindAll({
    param($item)
    $item -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $item.Name -in $names
}, $true)) {
    Invoke-Expression ($node.Extent.Text.Replace('$PSScriptRoot', '$PayloadScripts'))
}
if ($Admit) {
    try {
        Invoke-VersionedSlotClean
        if ($script:RuntimeConstructionReuse) { 'reuse' } else { 'construct' }
    } finally {
        if (Get-Command Stop-RuntimeConstruction -ErrorAction SilentlyContinue) {
            Stop-RuntimeConstruction
        }
    }
} else {
    Get-PayloadHash
    if ($Stage) {
        Copy-InstallerStageDirectory $PluginDir $Stage
        foreach ($PluginDir in @($Stage, $Snapshot)) { Get-PayloadHash }
    }
}
"""

SOURCE_RECEIPT = """
import json, runpy, sys
from pathlib import Path
source = runpy.run_path(sys.argv[1])
payload, version = Path(sys.argv[2]), sys.argv[3]
digest = source['assembly_hash'](payload)
runtime = source['runtime_version'](version, 'a' * 40, digest)
identity = source['SourceIdentity']('agent-machines', version, 'a' * 40, 'b' * 40, digest, runtime)
(payload / 'runtime-source.json').write_text(json.dumps(identity.document()), encoding='utf-8')
print(runtime)
"""


@pytest.fixture
def isolated_env(tmp_path: Path) -> dict[str, str]:
    env = {
        name: value for name, value in os.environ.items()
        if not name.startswith(("COPILOT_", "AGENT_MACHINES_", "PYTHON"))
    }
    for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        directory = tmp_path / name.lower()
        directory.mkdir()
        env[name] = str(directory)
    env.update(FIXTURE_PYTHON=sys.executable, UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never")
    return env


def _make_payload(payload: Path) -> None:
    scripts = payload / "scripts"
    context = scripts / "installation-context"
    context.mkdir(parents=True)
    for path in (PLUGIN / "scripts").glob("versioned_runtime*"):
        shutil.copyfile(path, scripts / path.name)
    for name in ("init.ps1", "legacy-transaction.ps1", "resolve-runtime.ps1"):
        shutil.copyfile(PLUGIN / "scripts" / name, scripts / name)

    # Isolate host prerequisite selection and policy from the real installer.
    (scripts / "installer-bootstrap.ps1").write_text(
        "function Initialize-MachinesBootstrap {\n"
        "    $script:MachinesInstallerSelection = @{ Python = $env:FIXTURE_PYTHON }\n"
        "}\n"
        "function Get-MachinesInstallerSupport { $PSScriptRoot }\n",
        encoding="utf-8",
    )
    (context / "legacy-entrypoint-probe.ps1").write_text("exit 0\n", encoding="utf-8")
    (scripts / "installer-instance-reconcile.ps1").write_text(
        "function Invoke-InstallerInstanceReconcile {}\n", encoding="utf-8",
    )
    (scripts / "bootstrap-uv.ps1").write_text(
        "throw 'Unexpected runtime build'\n", encoding="utf-8",
    )
    (scripts / "installer_dependency_policy.py").write_text(
        "raise SystemExit('Unexpected package installation')\n", encoding="utf-8",
    )
    (payload / "plugin.json").write_text(
        json.dumps({"name": "agent-machines", "version": VERSION}), encoding="utf-8",
    )
    (payload / "pyproject.toml").write_text(
        f'[project]\nname = "agent-machines"\nversion = "{VERSION}"\n', encoding="utf-8",
    )
    package = payload / "src" / "agent_machines"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    tests = payload / "tests"
    tests.mkdir()
    (tests / "test_sample.py").write_text("def test_sample():\n    assert True\n", encoding="utf-8")
    (tests / "test_other.py").write_text("def test_other():\n    assert True\n", encoding="utf-8")


def _run(
    executable: str, *args: str, cwd: Path, env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [executable, *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, encoding="utf-8", errors="replace", timeout=60, **no_window_kwargs(),
    )


def _powershell(
    host: str, script: Path, *args: str, cwd: Path, env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return _run(
        host, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", str(script), *args, cwd=cwd, env=env,
    )


def _output(result: subprocess.CompletedProcess[str]) -> str:
    assert result.returncode == 0, (result.stdout, result.stderr)
    return result.stdout.strip()


def _files(root: Path) -> dict[Path, bytes]:
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


@pytest.mark.timeout(90)
def test_stamped_release_reuses_its_slot_and_refuses_changed_payloads(
    tmp_path: Path, host: str, isolated_env: dict[str, str],
) -> None:
    home = Path(isolated_env["USERPROFILE"])
    root = home / ".agent-machines"
    marketplace = home / ".copilot" / "installed-plugins" / "example" / "agent-machines"
    _make_payload(marketplace)
    init = marketplace / "scripts" / "init.ps1"
    _output(_powershell(host, init, "-Action", "stamp", cwd=tmp_path, env=isolated_env))
    snapshot = root / "snapshots" / VERSION
    assert _files(snapshot / "tests") == _files(marketplace / "tests")

    harness = tmp_path / "probe.ps1"
    harness.write_text(PROBE, encoding="utf-8")

    def probe(*args: str) -> str:
        return _output(_powershell(
            host, harness, str(marketplace), str(root), *args, cwd=tmp_path, env=isolated_env,
        ))

    staged = tmp_path / "self-stage"
    marketplace_hash, staged_hash, snapshot_hash = probe(
        "-Stage", str(staged), "-Snapshot", str(snapshot),
    ).splitlines()
    assert snapshot_hash == staged_hash == marketplace_hash

    def runtime(payload: Path, command: str, digest: str) -> str:
        return _output(_run(
            sys.executable, "-I", "-B", str(payload / "scripts" / "versioned_runtime.py"),
            "--root", str(root), command, VERSION, "--payload-hash", digest,
            cwd=tmp_path, env=isolated_env,
        ))

    slot = root / "versions" / VERSION
    slot.mkdir(parents=True)
    (slot / "installed-package.txt").write_text("installed package\n", encoding="utf-8")
    runtime(snapshot, "mark-complete", snapshot_hash)
    complete_files = _files(slot)
    assert runtime(marketplace, "check-admission", marketplace_hash) == "reuse"
    assert probe("-Admit") == "reuse"
    assert _files(slot) == complete_files

    for relative in ("src/agent_machines/__init__.py", "tests/test_sample.py"):
        candidate = marketplace / relative
        original = candidate.read_bytes()
        candidate.write_bytes(original + b"\n# changed without a version bump\n")
        try:
            candidate_hash = probe()
            assert candidate_hash != snapshot_hash
            assert runtime(marketplace, "check-admission", candidate_hash) == "content-conflict"
            for flags in ((), ("-Force",)):
                result = _powershell(
                    host, init, "-Action", "init", *flags, cwd=tmp_path, env=isolated_env,
                )
                output = result.stdout + result.stderr
                assert result.returncode != 0, output
                assert "content-conflict" in output
                assert f"Existing payload SHA-256: {snapshot_hash}" in output
                assert f"Candidate payload SHA-256: {candidate_hash}" in output
                assert "Use the original release payload or install a newer version." in output
                assert "Unexpected runtime build" not in output
                assert "Unexpected package installation" not in output
                assert _files(slot) == complete_files
        finally:
            candidate.write_bytes(original)


@pytest.mark.parametrize("source_qualified", [False, True], ids=["legacy", "source-qualified"])
def test_stamp_keeps_the_existing_checkout_exclude_policy(
    tmp_path: Path, host: str, isolated_env: dict[str, str], source_qualified: bool,
) -> None:
    checkout = tmp_path / "checkout" / "plugins" / "agent-machines"
    _make_payload(checkout)
    excludes = (".git", "__pycache__", ".venv", "node_modules", "build", "dist", ".pytest_cache", ".mypy_cache")
    for name in excludes:
        directory = checkout / name
        directory.mkdir()
        (directory / "sample").write_text("checkout artifact\n", encoding="utf-8")
    runtime_version = VERSION
    if source_qualified:
        runtime_version = _output(_run(
            sys.executable, "-I", "-B", "-c", SOURCE_RECEIPT,
            str(checkout / "scripts" / "versioned_runtime_source.py"), str(checkout), VERSION,
            cwd=tmp_path, env=isolated_env,
        ))
    _output(_powershell(
        host, checkout / "scripts" / "init.ps1", "-Action", "stamp", cwd=tmp_path, env=isolated_env,
    ))
    snapshot = Path(isolated_env["USERPROFILE"]) / ".agent-machines" / "snapshots" / runtime_version
    if source_qualified:
        assert _files(snapshot) == _files(checkout)
    else:
        assert _files(snapshot) == {
            path: data for path, data in _files(checkout).items() if path.parts[0] not in excludes
        }
