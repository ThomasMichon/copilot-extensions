"""Source-resolution guard for the canonical dependency-policy preinstall loop.

Both resolver-discovery branches must use the policy adapter and preserve
plugin-local/canonical resolution and activation-library install ordering.
The adapter spy does not exercise dependency-age admission.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from agent_procutil import no_window_kwargs


PLUGIN = Path(__file__).resolve().parents[1]
INSTALLER = PLUGIN / "scripts" / "init.ps1"

pytestmark = pytest.mark.guard


def _extract_loop() -> str:
    text = INSTALLER.read_text(encoding="utf-8")
    start = "foreach ($lib in @(\n    @{ Dir = 'dropin-registry';"
    end = "\n\n# -- 3. Install the package"
    return "$workspaceRefresh = @()\n" + start + text.split(start, 1)[1].split(end, 1)[0]


def _run(pwsh: str, plugin_dir: Path, have_uv: bool) -> subprocess.CompletedProcess[str]:
    loop = _extract_loop()
    text = INSTALLER.read_text(encoding="utf-8")
    install = text.split("# -- 3. Install the package", 1)[1].split("\n", 1)[1].split(
        "$pkgResult =", 1
    )[0]
    assert "--uv uv -- --python $VenvPython" in loop
    scripts = plugin_dir / "scripts"
    scripts.mkdir(parents=True)
    policy = scripts / "installer_dependency_policy.py"
    shutil.copyfile(INSTALLER.parent / policy.name, policy)
    shutil.copyfile(
        INSTALLER.parent / "installer_dependency_config.py",
        scripts / "installer_dependency_config.py",
    )
    shutil.copyfile(
        INSTALLER.parent / "installer_retained_content.py",
        scripts / "installer_retained_content.py",
    )
    script = f"""
$ErrorActionPreference = 'Stop'
function Write-Fail {{ param([string]$Message) }}
function Write-Ok {{ param([string]$Message) [Console]::Out.Write($Message + "|") }}
function Invoke-StubVenvPython {{
    if ($args[0] -ne '-I' -or $args[1] -ne '-B' -or $args[2] -ne '{policy}' -or
        -not (Test-Path -LiteralPath $args[2]) -or
        $args[3] -ne '--uv' -or $args[4] -ne 'uv' -or
        $args[5] -ne '--python' -or $args[6] -ne 'Invoke-StubVenvPython') {{
        throw 'Preinstall bypassed canonical dependency policy'
    }}
    # PowerShell consumes the standalone separator when binding a function spy.
    $pathIndex = if ($haveUv) {{ 9 }} else {{ 8 }}
    if ($haveUv -and $args[7] -ne '--reinstall-package') {{
        throw 'Preinstall omitted package reinstall'
    }}
    if ($haveUv) {{
        if ($args[-2] -ne $PluginDir -or @($args | Where-Object {{$_ -eq '--reinstall-package'}}).Count -ne 10) {{
            throw 'Root transaction lost workspace refresh inputs'
        }}
        [Console]::Out.Write('ROOT_INSTALL:' + $args[-2] + '|')
        $global:LASTEXITCODE = 0
        return
    }}
    [Console]::Out.Write("POLICY_INSTALL:" + $args[$pathIndex] + "|")
    $global:LASTEXITCODE = 0
}}
$PSScriptRoot = '{scripts}'
$VenvPython = 'Invoke-StubVenvPython'
$PluginDir = '{plugin_dir}'
$haveUv = ${str(have_uv).lower()}
function Get-Command {{ param($Name) if ($Name -eq 'uv' -and $haveUv) {{'fixture-uv'}} }}
function Remove-ConsoleTrampolines {{}}
$CellMode=$false
{loop}
{install if have_uv else ""}
"""
    return subprocess.run(
        [pwsh, "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ},
        timeout=30,
        **no_window_kwargs(),
    )


def _make_libs(root: Path) -> None:
    for lib in (
        "dropin-registry", "plugin-resolve", "agent-procutil",
        "remote-login-shell", "machine-transport", "plugin-activation",
        "installation-context", "installer-readiness", "cli-core", "killswitch",
    ):
        lib_dir = root / lib
        lib_dir.mkdir(parents=True)
        (lib_dir / "pyproject.toml").write_text("[project]\n", encoding="utf-8")


@pytest.mark.parametrize("have_uv", [True, False])
def test_preinstall_loop_resolves_plugin_local_copy_and_orders_correctly(
    have_uv: bool, tmp_path: Path
) -> None:
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell is unavailable")

    plugin_dir = tmp_path / "plugins" / "agent-machines"
    _make_libs(plugin_dir / "libs")

    proc = _run(pwsh, plugin_dir, have_uv)
    assert proc.returncode == 0, proc.stderr

    marker = "POLICY_INSTALL:"
    installs = [
        seg.split(":", 1)[1] for seg in proc.stdout.split("|") if seg.startswith(marker)
    ]
    if have_uv:
        assert not installs
        assert proc.stdout.count("ROOT_INSTALL:") == 1
        return
    assert len(installs) == 10
    order = [Path(p).name for p in installs]
    assert "machine-transport" in order
    assert order.index("remote-login-shell") < order.index("machine-transport")
    assert order.index("plugin-activation") > order.index("dropin-registry")
    assert order.index("plugin-activation") > order.index("plugin-resolve")
    assert order.index("machine-transport") > order.index("remote-login-shell")
    assert order.index("installer-readiness") > order.index("installation-context")


@pytest.mark.parametrize("have_uv", [True, False])
def test_preinstall_loop_falls_back_to_repo_root_canonical_when_absent(
    have_uv: bool, tmp_path: Path
) -> None:
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell is unavailable")

    plugin_dir = tmp_path / "plugins" / "agent-machines"
    plugin_dir.mkdir(parents=True)
    canonical = tmp_path / "libs"
    _make_libs(canonical)

    proc = _run(pwsh, plugin_dir, have_uv)
    assert proc.returncode == 0, proc.stderr

    marker = "POLICY_INSTALL:"
    installs = [
        seg.split(":", 1)[1] for seg in proc.stdout.split("|") if seg.startswith(marker)
    ]
    if have_uv:
        assert not installs
        assert proc.stdout.count("ROOT_INSTALL:") == 1
        return
    assert len(installs) == 10
    order = [Path(p).name for p in installs]
    assert order.index("remote-login-shell") < order.index("machine-transport")
    assert order.index("installation-context") < order.index("installer-readiness")
    for resolved in installs:
        assert os.path.realpath(resolved).startswith(os.path.realpath(str(canonical)))
