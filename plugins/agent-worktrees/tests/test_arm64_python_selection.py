"""Tests for preferring native ARM64 signed Python over emulated x64 on Windows ARM64."""

from __future__ import annotations

import json
import os
import re
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKTREES_INSTALL = REPO_ROOT / "plugins" / "agent-worktrees" / "scripts" / "install.ps1"
BRIDGE_INSTALL = REPO_ROOT / "plugins" / "agent-bridge" / "scripts" / "install.ps1"
ENGINE_PS1 = REPO_ROOT / "libs" / "installer-engine" / "installer-engine.ps1"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

PE_MACHINE_AMD64 = 0x8664
PE_MACHINE_ARM64 = 0xAA64


def _make_pe_stub(path: Path, machine: int) -> None:
    """Write a minimal valid DOS + PE header with the requested IMAGE_FILE_HEADER.Machine."""
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = bytearray(0x90)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, 0x80)
    buf[0x80:0x84] = b"PE\x00\x00"
    struct.pack_into("<H", buf, 0x84, machine)
    path.write_bytes(bytes(buf))


def _extract_function(script_path: Path, name: str) -> str:
    text = script_path.read_text(encoding="utf-8")
    match = re.search(rf"^function {re.escape(name)} \{{.*?^\}}", text, re.M | re.S)
    assert match is not None, f"function {name} not found in {script_path}"
    return match.group()


def _quote(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell ARM64 PE selection test")
@pytest.mark.parametrize("shell_name", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize("scenario", ["both-via-dirs", "both-via-py", "x64-only-fallback"])
def test_worktrees_signed_base_python_prefers_arm64_on_arm64_host(
    tmp_path: Path, shell_name: str, scenario: str,
) -> None:
    shell = shutil.which(shell_name)
    if not shell:
        pytest.skip(f"{shell_name} unavailable")

    local_app = tmp_path / "LocalAppData"
    x64_py = local_app / "Programs" / "Python" / "Python313-x64" / "python.exe"
    arm64_py = local_app / "Programs" / "Python" / "Python313-arm64" / "python.exe"
    _make_pe_stub(x64_py, PE_MACHINE_AMD64)
    if scenario != "x64-only-fallback":
        _make_pe_stub(arm64_py, PE_MACHINE_ARM64)

    fn_src = _extract_function(WORKTREES_INSTALL, "Get-SignedBasePython")
    use_py = "$true" if scenario == "both-via-py" else "$false"
    harness = f"""
$ErrorActionPreference = 'Stop'
$env:OS = 'Windows_NT'
$env:PROCESSOR_ARCHITECTURE = 'ARM64'
Remove-Item Env:PROCESSOR_ARCHITEW6432 -ErrorAction SilentlyContinue
$env:ProgramFiles = {_quote(tmp_path / 'empty-pf')}
${{env:ProgramFiles(x86)}} = {_quote(tmp_path / 'empty-pf86')}
$env:LOCALAPPDATA = {_quote(local_app)}
$script:PyCalls = @()
function Get-Command {{
    param($Name, [switch]$All, $ErrorAction)
    if ($Name -eq 'py' -and {use_py}) {{
        return [pscustomobject]@{{ Source = 'py.exe'; Path = 'py.exe' }}
    }}
    return $null
}}
function py {{
    param([Parameter(ValueFromRemainingArguments)]$ArgsRest)
    $sel = $ArgsRest[0]
    $script:PyCalls += $sel
    if ($sel -eq '-3.13') {{
        $global:LASTEXITCODE = 0
        return {_quote(x64_py)}
    }}
    if ($sel -eq '-3.13-arm64' -and (Test-Path {_quote(arm64_py)})) {{
        $global:LASTEXITCODE = 0
        return {_quote(arm64_py)}
    }}
    $global:LASTEXITCODE = 103
    return ''
}}
function Invoke-NativeCapture {{
    param([scriptblock]$ScriptBlock)
    $text = $ScriptBlock.ToString()
    if ($text -match 'sys\\.version_info') {{
        return [pscustomobject]@{{ ExitCode = 0; Output = '3.13' }}
    }}
    $out = & $ScriptBlock
    $trimmed = ($out | Out-String).Trim()
    return [pscustomobject]@{{ ExitCode = $global:LASTEXITCODE; Output = $trimmed }}
}}
function Get-AuthenticodeSignature {{
    param($FilePath)
    return [pscustomobject]@{{ Status = 'Valid' }}
}}
{fn_src}
$selected = Get-SignedBasePython
$payload = @{{ selected = $selected; pyCalls = $script:PyCalls }} | ConvertTo-Json -Compress
[Console]::Out.Write($payload)
"""
    script_file = tmp_path / "run.ps1"
    script_file.write_text(harness, encoding="utf-8")
    proc = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", str(script_file)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        creationflags=NO_WINDOW,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    expected = str(x64_py) if scenario == "x64-only-fallback" else str(arm64_py)
    assert data["selected"] == expected, data
    if scenario == "both-via-py":
        assert data["pyCalls"][0] == "-3.13-arm64"


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell ARM64 PE selection test")
@pytest.mark.parametrize("source_path", [ENGINE_PS1, BRIDGE_INSTALL])
@pytest.mark.parametrize("host_arch", ["ARM64", "AMD64"])
def test_shared_and_bridge_signed_base_python_respect_arm64_vs_amd64(
    tmp_path: Path, source_path: Path, host_arch: str,
) -> None:
    shell = shutil.which("pwsh") or shutil.which("powershell.exe")
    if not shell:
        pytest.skip("PowerShell unavailable")

    x64_py = tmp_path / "Python313-x64" / "python.exe"
    arm64_py = tmp_path / "Python313-arm64" / "python.exe"
    _make_pe_stub(x64_py, PE_MACHINE_AMD64)
    _make_pe_stub(arm64_py, PE_MACHINE_ARM64)

    fn_src = _extract_function(source_path, "Get-SignedBasePython")
    harness = f"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
$env:OS = 'Windows_NT'
$env:PROCESSOR_ARCHITECTURE = {_quote(host_arch)}
Remove-Item Env:PROCESSOR_ARCHITEW6432 -ErrorAction SilentlyContinue
$script:PyCalls = @()
function Get-Command {{
    param($Name, $ErrorAction)
    if ($Name -eq 'py') {{ return [pscustomobject]@{{ Source = 'py.exe' }} }}
    return $null
}}
function py {{
    param([Parameter(ValueFromRemainingArguments)]$ArgsRest)
    $sel = $ArgsRest[0]
    $script:PyCalls += $sel
    if ($sel -eq '-3.13') {{ $global:LASTEXITCODE = 0; return {_quote(x64_py)} }}
    if ($sel -eq '-3.13-arm64') {{ $global:LASTEXITCODE = 0; return {_quote(arm64_py)} }}
    $global:LASTEXITCODE = 103
    return ''
}}
function Invoke-NativeCapture {{
    param([scriptblock]$ScriptBlock)
    $out = & $ScriptBlock
    $trimmed = ($out | Out-String).Trim()
    return [pscustomobject]@{{ ExitCode = $global:LASTEXITCODE; Output = $trimmed }}
}}
function Invoke-Hidden {{
    param($FilePath, $ArgList, [ref]$ErrorOutput)
    $sel = $ArgList[0]
    $script:PyCalls += $sel
    if ($sel -eq '-3.13') {{ $global:LASTEXITCODE = 0; return {_quote(x64_py)} }}
    if ($sel -eq '-3.13-arm64') {{ $global:LASTEXITCODE = 0; return {_quote(arm64_py)} }}
    $global:LASTEXITCODE = 103
    return ''
}}
function Get-AuthenticodeSignature {{
    param($FilePath)
    return [pscustomobject]@{{ Status = 'Valid' }}
}}
{fn_src}
$selected = Get-SignedBasePython
$payload = @{{ selected = $selected; pyCalls = $script:PyCalls }} | ConvertTo-Json -Compress
[Console]::Out.Write($payload)
"""
    script_file = tmp_path / "run.ps1"
    script_file.write_text(harness, encoding="utf-8")
    proc = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", str(script_file)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        creationflags=NO_WINDOW,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    if host_arch == "ARM64":
        assert data["selected"] == str(arm64_py), data
        assert data["pyCalls"][0] == "-3.13-arm64"
    else:
        assert data["selected"] == str(x64_py), data
        assert "-3.13-arm64" not in data["pyCalls"]
