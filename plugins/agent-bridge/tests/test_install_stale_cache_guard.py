"""Regression guard: agent-bridge installs itself and every local
`[tool.uv.sources]` path dep in ONE `uv pip install` transaction, and every
such vendored lib declares `[tool.uv] cache-keys` covering its sources.

`uv` reuses a cached wheel for a local path source until one of its cache
keys changes. With `cache-keys` naming each lib's `pyproject.toml` and source
files, an edited lib rebuilds even without a version bump (the #2863 stale
wheel class, which once shipped a stale `agent_procutil` to the session host),
while an unchanged lib is served from the wheel cache instead of being
rebuilt by unconditional `--refresh-package` / `--reinstall-package` flags.

These are static-text guards, checked at both call sites in each installer
(the initial-install path and the update path).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_INSTALL_SH = (_PLUGIN_ROOT / "scripts" / "install.sh").read_text(encoding="utf-8")
_INSTALL_PS1 = (_PLUGIN_ROOT / "scripts" / "install.ps1").read_text(encoding="utf-8")

_SOURCES = tomllib.loads((_PLUGIN_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["uv"][
    "sources"
]


@pytest.mark.guard
def test_plugin_root_declares_its_own_cache_keys() -> None:
    project = tomllib.loads((_PLUGIN_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    keys = {entry["file"] for entry in project["tool"]["uv"]["cache-keys"]}
    assert {"pyproject.toml", "readiness-isolation.json", "src/agent_bridge/**/*.py"} <= keys


@pytest.mark.guard
def test_local_path_sources_declare_cache_keys() -> None:
    for pkg, source in _SOURCES.items():
        pyproject = (_PLUGIN_ROOT / source["path"] / "pyproject.toml").resolve()
        keys = tomllib.loads(pyproject.read_text(encoding="utf-8"))["tool"]["uv"]["cache-keys"]
        assert {"file": "pyproject.toml"} in keys, f"{pkg} must key its wheel on pyproject.toml"
        assert any(key["file"].endswith(".py") for key in keys), f"{pkg} must key its wheel on sources"


@pytest.mark.guard
def test_sh_installs_plugin_closure_in_one_transaction() -> None:
    assert "--refresh-package" not in _INSTALL_SH
    assert "--reinstall-package" not in _INSTALL_SH
    assert _INSTALL_SH.count('_uv_pip_install_resilient "" --python "$VENV_DIR/bin/python" "$PLUGIN_DIR" --quiet') == 2
    assert _INSTALL_SH.count("_assert_vendored_libs || ") == 2


@pytest.mark.guard
def test_ps1_installs_plugin_closure_in_one_transaction() -> None:
    assert "--refresh-package" not in _INSTALL_PS1
    assert "--reinstall-package" not in _INSTALL_PS1
    assert _INSTALL_PS1.count("""Invoke-UvPipInstallResilient @('--python', $VenvPython, "$PluginDir", '--quiet')""") == 2
    assert _INSTALL_PS1.count("    Assert-BridgeVendoredLibs\n") + _INSTALL_PS1.count(
        "    Assert-BridgeVendoredLibs\r\n"
    ) == 2
