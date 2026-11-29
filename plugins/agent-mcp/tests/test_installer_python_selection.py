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
@pytest.mark.parametrize("uv", ["available", "fails", "missing"])
def test_venv_fallback_retains_selected_python(tmp_path: Path, host: str, uv: str) -> None:
    start = SOURCE.index("# -- 2. Create venv")
    start = SOURCE.index("if ($Force -or -not (Test-Path $VenvPython)) {", start)
    end = SOURCE.index("# -- 3. Install the package", start)
    selected = tmp_path / "supported" / "python.exe"
    venv = tmp_path / "candidate"
    venv_python = venv / "Scripts" / "python.exe"
    script = f"""
$env:OS='Windows_NT'
$pythonCmd={_ps(selected)}
$VenvDir={_ps(venv)}
$VenvPython={_ps(venv_python)}
$Force=$false
$script:RuntimeConstructionReuse=$false
$calls=New-Object 'System.Collections.Generic.List[object]'
function Invoke-VersionedSlotClean {{}}
function Write-Step {{}}
function Write-Ok {{}}
function Write-Skip {{}}
function Write-Fail {{ param($Message); throw $Message }}
function Get-Command {{
    param($Name, $ErrorAction)
    if ($Name -eq 'uv' -and {_ps(uv)} -ne 'missing') {{ return 'uv' }}
}}
function Invoke-Hidden {{
    param($FilePath, $ArgList)
    $calls.Add(@{{file=$FilePath;args=@($ArgList)}})
    $global:LASTEXITCODE=0
    if ($FilePath -eq 'uv' -and {_ps(uv)} -eq 'fails') {{ $global:LASTEXITCODE=1; return }}
    [void][IO.Directory]::CreateDirectory((Split-Path -Parent $VenvPython))
    [IO.File]::WriteAllText($VenvPython, '')
}}
{SOURCE[start:end]}
ConvertTo-Json -InputObject @($calls.ToArray()) -Depth 4 -Compress
"""
    calls = _run(host, script, tmp_path)
    assert isinstance(calls, list)
    if uv != "missing":
        arguments = calls[0]["args"]
        assert arguments[arguments.index("--python") + 1] == str(selected)
    if uv != "available":
        assert calls[-1]["file"] == str(selected)
        assert calls[-1]["args"] == ["-m", "venv", str(venv)]
