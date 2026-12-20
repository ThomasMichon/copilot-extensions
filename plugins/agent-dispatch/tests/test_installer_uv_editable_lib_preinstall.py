"""Guard for install.ps1's vendored-lib preinstall loop.

With uv, the single package transaction resolves every vendored lib through
`[tool.uv.sources]` (each lib's `[tool.uv] cache-keys` rebuilds it when its
source changes), so the loop runs only on the non-uv policy fallback. There it
must resolve the plugin-local copy first, fall back to the repo-root canonical
copy, and install plugin-activation after the libs it imports.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
INSTALLER = PLUGIN / "scripts" / "install.ps1"
LIBS = (
    "dropin-registry", "plugin-resolve", "single-instance-lease", "agent-procutil",
    "update-driver", "worktree-identity", "process-telemetry", "cli-core", "killswitch",
    "plugin-activation",
)

pytestmark = pytest.mark.guard


def _extract(start: str, end: str) -> str:
    text = INSTALLER.read_text(encoding="utf-8")
    return start + text.split(start, 1)[1].split(end, 1)[0]


def _preinstall_loop() -> str:
    return _extract(
        "foreach ($lib in @(\n        @{ Dir = 'dropin-registry';",
        "\n\n    }\n\n    $installPkg",
    )


def test_preinstall_loop_runs_only_without_uv() -> None:
    text = INSTALLER.read_text(encoding="utf-8")
    loop = _preinstall_loop()
    assert text.index("    if (-not $UvCommand) {") < text.index(loop)
    assert "Invoke-UvPipInstallResilient" not in loop
    assert "--reinstall-package" not in loop and "--refresh-package" not in loop


def _installs(plugin_dir: Path) -> list[Path]:
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell is unavailable")
    resolver = _extract("function Resolve-VendoredLib {", "\nfunction Resolve-Zdd")
    script = f"""
$ErrorActionPreference = 'Stop'
function Remove-PluginBuildArtifacts {{ param([string]$PluginDir, [string]$ExtraDir) }}
function Write-Fail {{ param([string]$Message) throw $Message }}
function Write-Ok {{ param([string]$Message) }}
function Invoke-StubVenvPython {{
    [Console]::Out.Write('INSTALL:' + $args[-1] + '|')
    $global:LASTEXITCODE = 0
}}
{resolver}
$PluginDir = '{plugin_dir}'
$BuildSrcDir = '{plugin_dir}'
$VenvPython = 'Invoke-StubVenvPython'
$script:InstallerDependencyPolicy = 'installer_dependency_policy.py'
$prevEAP = 'Stop'
{_preinstall_loop()}
"""
    proc = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return [
        Path(segment.removeprefix("INSTALL:"))
        for segment in proc.stdout.split("|")
        if segment.startswith("INSTALL:")
    ]


@pytest.mark.parametrize("layout", ["payload", "canonical"])
def test_non_uv_preinstall_resolves_each_lib_in_order(tmp_path: Path, layout: str) -> None:
    plugin_dir = tmp_path / "plugins" / "agent-dispatch"
    plugin_dir.mkdir(parents=True)
    root = plugin_dir / "libs" if layout == "payload" else tmp_path / "libs"
    for lib in LIBS:
        (root / lib).mkdir(parents=True)
        (root / lib / "pyproject.toml").write_text("[project]\n", encoding="utf-8")

    installs = _installs(plugin_dir)

    assert [path.name for path in installs] == list(LIBS)
    assert all(path.resolve().parent == root.resolve() for path in installs)
