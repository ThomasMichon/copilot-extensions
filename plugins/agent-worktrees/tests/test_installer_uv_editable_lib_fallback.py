"""Guard for install.ps1's required pr-filters source and single install.

uv installs agent-worktrees and every vendored lib in one transaction through
`[tool.uv.sources]`. pr-filters must still resolve locally (plugin-local copy
first, repo-root canonical copy second), and the install must refuse when
neither exists rather than fall back to a package index.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from agent_procutil import no_window_kwargs

PLUGIN = Path(__file__).resolve().parents[1]
INSTALLER = PLUGIN / "scripts" / "install.ps1"
_START = "# Shared PR filter semantics must resolve locally, never from an index."
_END = "# One transaction installs agent-worktrees"
_MAIN_INSTALL = "$installRes = Invoke-VenvPackageInstall -VenvPython $VenvPython -PkgDir $PluginDir"

pytestmark = pytest.mark.guard


def _run_block(plugin_dir: Path) -> subprocess.CompletedProcess[str]:
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell is unavailable")
    installer = INSTALLER.read_text(encoding="utf-8")
    block = _START + installer.split(_START, 1)[1].split(_END, 1)[0]
    script = f"""
function Write-ServiceErr {{ param([string]$Message) }}
$PluginDir = '{plugin_dir}'
$ErrorActionPreference = 'Stop'
$prevEAP = $ErrorActionPreference
{block}
[Console]::Out.Write($prFiltersDir)
"""
    return subprocess.run(
        [pwsh, "-NoProfile", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", timeout=30, **no_window_kwargs(),
    )


def test_single_transaction_follows_required_filter_check() -> None:
    installer = INSTALLER.read_text(encoding="utf-8")
    assert installer.index(_START) < installer.index(_MAIN_INSTALL)
    assert "-PkgName" not in installer


@pytest.mark.parametrize("layout", ["payload", "canonical"])
def test_filter_library_resolves_locally(tmp_path: Path, layout: str) -> None:
    plugin_dir = tmp_path / "plugins" / "agent-worktrees"
    plugin_dir.mkdir(parents=True)
    library = (plugin_dir / "libs" if layout == "payload" else tmp_path / "libs") / "pr-filters"
    library.mkdir(parents=True)
    (library / "pyproject.toml").write_text("[project]\n", encoding="utf-8")

    result = _run_block(plugin_dir)

    assert result.returncode == 0, result.stderr
    # `Join-Path` does not normalize "..", so compare resolved real paths.
    assert os.path.realpath(result.stdout) == os.path.realpath(library)


def test_missing_required_filter_library_refuses_without_index_fallback(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "plugins" / "agent-worktrees"
    plugin_dir.mkdir(parents=True)

    result = _run_block(plugin_dir)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"
