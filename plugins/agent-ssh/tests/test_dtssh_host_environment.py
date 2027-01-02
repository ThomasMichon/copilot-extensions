"""The dtssh host does not pass an agent shell's GIT_EXEC_PATH to SSH sessions.

Every SSH session inherits the host launcher's environment. A GIT_EXEC_PATH that
names a bundled git without ``git-remote-https`` breaks git over SSH.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "transports" / "dtssh" / "scripts" / "install-host.ps1"
)
PWSH = shutil.which("pwsh")

pytestmark = pytest.mark.skipif(PWSH is None, reason="PowerShell 7 (pwsh) is not available")


def _function(name: str) -> str:
    text = SCRIPT.read_text(encoding="utf-8-sig")
    start = text.index(f"function {name} {{")
    end = text.index("\nfunction ", start + 1)
    return text[start:end]


def test_detached_host_environment_drops_git_exec_path(tmp_path: Path) -> None:
    assert PWSH is not None
    launcher = tmp_path / "dtssh-host-launcher.ps1"
    launcher.write_text("# launcher\n", encoding="utf-8")
    script = f"""
$ErrorActionPreference = 'Stop'
if (-not $env:SystemRoot) {{ $env:SystemRoot = '{tmp_path}' }}
$InstallDir = '{tmp_path}'
$LauncherDst = '{launcher}'
$Alias = 'box'; $Port = 2222; $Tunnel = $null; $User = $null
$script:hostUp = $false
function Get-HostProcess {{ if ($script:hostUp) {{ return @([pscustomobject]@{{ ProcessId = 1 }}) }} }}
function Start-Sleep {{ param($Seconds) $script:hostUp = $true }}
function Assert-HostLauncherPython {{ }}
function New-CimInstance {{
    param($ClassName, [switch]$ClientOnly, $Property, $ErrorAction)
    return [pscustomobject]@{{ ClassName = $ClassName; Property = $Property }}
}}
function Invoke-CimMethod {{
    param($ClassName, $MethodName, $Arguments, $ErrorAction)
    foreach ($entry in $Arguments.ProcessStartupInformation.Property.EnvironmentVariables) {{ Write-Host "env:$entry" }}
    return [pscustomobject]@{{ ReturnValue = 0; ProcessId = 4321 }}
}}
$env:GIT_EXEC_PATH = 'C:\\bundled-git\\libexec\\git-core'
$env:AIX_CALLER_ONLY = 'kept'
""" + _function("Start-DetachedHostLauncher") + "\n" + _function("Start-HostLauncher") + "\nStart-HostLauncher\n"
    proc = subprocess.run(
        [PWSH, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    env = [line.removeprefix("env:") for line in proc.stdout.splitlines() if line.startswith("env:")]
    assert "AIX_CALLER_ONLY=kept" in env
    assert not any(entry.upper().startswith("GIT_EXEC_PATH=") for entry in env)
