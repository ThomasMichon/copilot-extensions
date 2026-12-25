"""MCP bootstrap selection and propagation under native PowerShell hosts."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SOURCE = (SCRIPTS / "init.ps1").read_text(encoding="utf-8")
HOSTS = ["powershell.exe", "pwsh"] if os.name == "nt" else ["pwsh"]
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows bootstrap candidate selection")


def _ps(value: object) -> str:
    if not str(value).isascii():
        return "(ConvertFrom-Json " + _ps(json.dumps(str(value))) + ")"
    return "'" + str(value).replace("'", "''") + "'"


def _run(host: str, script: str, tmp_path: Path) -> object:
    executable = shutil.which(host)
    if executable is None:
        pytest.skip(f"{host} unavailable")
    harness = tmp_path / "selection.ps1"
    harness.write_text(
        "Set-StrictMode -Version 2.0\n$ErrorActionPreference='Stop'\n" + script,
        encoding="utf-8",
    )
    result = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-File", str(harness)],
        capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("scenario", ["driver", "closed-wheel", "prepared"])
def test_bootstrap_reuses_owned_selection_without_ambient_discovery(
    tmp_path: Path, host: str, scenario: str,
) -> None:
    selected = tmp_path / chr(0x4F8B) / "prepared Python" / "python.exe"
    function = re.search(r"(?ms)^function Get-BootstrapPython \{.*?^\}", SOURCE)
    assert function is not None
    script = f"""
$WheelProfile=''
$WheelPython=''
$script:McpInstallerSelection=$null
function Initialize-McpBootstrap {{ throw 'Existing selection was rediscovered' }}
function Get-Command {{
    param($Name, [switch]$All, $CommandType, $ErrorAction)
    throw 'Ambient command discovery was attempted'
}}
{function.group()}
"""
    if scenario == "driver":
        script += f"$script:McpBootstrapPython={_ps(selected)}\n"
    elif scenario == "closed-wheel":
        script += f"$WheelProfile='profile.json'\n$WheelPython={_ps(selected)}\n"
    else:
        script += f"$script:McpInstallerSelection=[pscustomobject]@{{Python={_ps(selected)}}}\n"
    script += (
        "$normal=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes((Get-BootstrapPython)))\n"
        "$external=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes((Get-BootstrapPython -ExternalOnly)))\n"
        "@{normal=$normal;external=$external} | ConvertTo-Json -Compress\n"
    )
    details = _run(host, script, tmp_path)
    assert isinstance(details, dict)
    details = {key: base64.b64decode(value).decode("utf-8") for key, value in details.items()}
    assert details == {"normal": str(selected), "external": str(selected)}


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("scenario", ["created", "failed", "existing"])
def test_application_construction_retains_managed_owner(
    tmp_path: Path, host: str, scenario: str,
) -> None:
    start = SOURCE.index("# -- 2. Create venv")
    start = SOURCE.index("if ($Force -or -not (Test-Path $VenvPython)) {", start)
    end = SOURCE.index("# -- 3. Install the package", start)
    venv = tmp_path / "candidate"
    venv_python = venv / "Scripts" / "python.exe"
    if scenario == "existing":
        venv_python.parent.mkdir(parents=True)
        venv_python.write_text("")
    script = f"""
$env:OS='Windows_NT'
$VenvDir={_ps(venv)}
$VenvPython={_ps(venv_python)}
$Force=$false
$script:RuntimeConstructionReuse=$false
$calls=New-Object 'System.Collections.Generic.List[string]'
$failure=$null
function Invoke-VersionedSlotClean {{}}
function Write-Step {{}}
function Write-Ok {{}}
function Write-Skip {{}}
function Write-Fail {{ param($Message); throw $Message }}
function Get-Command {{
    param($Name, $ErrorAction)
    throw 'Ambient command discovery was attempted'
}}
function Invoke-Hidden {{
    param($FilePath, $ArgList)
    throw 'Constructor bypassed the managed owner'
}}
function New-McpApplicationVenv {{
    $calls.Add('managed-owner')
    if ({_ps(scenario)} -eq 'failed') {{ return $false }}
    [void][IO.Directory]::CreateDirectory((Split-Path -Parent $VenvPython))
    [IO.File]::WriteAllText($VenvPython, '')
    return $true
}}
try {{
{SOURCE[start:end]}
}} catch {{ $failure=$_.Exception.Message }}
@{{calls=@($calls.ToArray());failure=$failure;exists=(Test-Path $VenvPython)}} |
    ConvertTo-Json -Depth 4 -Compress
"""
    details = _run(host, script, tmp_path)
    assert isinstance(details, dict)
    assert details["calls"] == ([] if scenario == "existing" else ["managed-owner"])
    assert details["exists"] == (scenario != "failed")
    assert bool(details["failure"]) == (scenario == "failed")
