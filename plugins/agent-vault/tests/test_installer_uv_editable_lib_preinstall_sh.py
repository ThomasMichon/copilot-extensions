"""Guard for install.sh's canonical-policy preinstall loop covering the
`[tool.uv.sources]` workspace path deps: zdd (real local copy),
agent-procutil, single-instance-lease (both `uv`-editable canonical
references, vendor-pointer-generalization effort). Exercises the loop via
real bash execution for both the shared UV path and the policy-helper path,
confirming plugin-local/repo-root-canonical resolution -- a regression
here would still pass every other installer guard while silently
reintroducing the bare-pip dependency failure the review on PR #4465
caught."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest


PLUGIN = Path(__file__).resolve().parents[1]
INSTALLER = PLUGIN / "scripts" / "install.sh"

pytestmark = pytest.mark.guard

_LOOP_START = "    for _lib in configuration-layers zdd agent-procutil single-instance-lease; do"
_LOOP_END = "\n    done"


def _extract_loop() -> str:
    text = INSTALLER.read_text(encoding="utf-8")
    return _LOOP_START + text.split(_LOOP_START, 1)[1].split(_LOOP_END, 1)[0] + "\n    done"


def _run(
    bash: str, plugin_dir: Path, have_uv: bool, *, marker: Path
) -> subprocess.CompletedProcess[str]:
    loop = _extract_loop()
    script = f"""
set -uo pipefail
_fail() {{ echo "FAIL:$1"; exit 1; }}
uv() {{ echo "UV_INSTALL_ARGS:$*" >> '{marker}'; }}
invoke_uv_pip_install_resilient() {{ local uv_cmd=\"$1\"; shift; \"$uv_cmd\" pip install \"$@\"; }}
VENV_PYTHON=venv_python_stub
SCRIPT_DIR='{PLUGIN / "scripts"}'
venv_python_stub() {{ echo "PIP_INSTALL_ARGS:$*" >> '{marker}'; }}
PLUGIN_DIR='{plugin_dir}'
have_uv={1 if have_uv else 0}
{loop}
"""
    return subprocess.run(
        [bash, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ},
        timeout=30,
    )


def _installed_paths(marker: Path) -> list[str]:
    if not marker.exists():
        return []
    out = []
    for line in marker.read_text(encoding="utf-8").splitlines():
        if line.startswith("PIP_INSTALL_ARGS:"):
            out.append(line[len("PIP_INSTALL_ARGS:"):].split()[-1])
        elif line.startswith("UV_INSTALL_ARGS:"):
            args = line[len("UV_INSTALL_ARGS:"):].split()
            for arg in args:
                if arg not in {"pip", "install", "--python", "venv_python_stub", "--quiet"}:
                    out.append(arg)
                    break
    return out


def _make_libs(root: Path) -> None:
    for lib in ("configuration-layers", "zdd", "agent-procutil", "single-instance-lease"):
        lib_dir = root / lib
        lib_dir.mkdir(parents=True)
        (lib_dir / "pyproject.toml").write_text("[project]\n", encoding="utf-8")


@pytest.mark.parametrize("have_uv", [True, False])
def test_preinstall_loop_resolves_plugin_local_copy(have_uv: bool, tmp_path: Path) -> None:
    bash = shutil.which("bash")
    if os.name == "nt" or not bash:
        pytest.skip("native POSIX bash is unavailable")

    plugin_dir = tmp_path / "plugins" / "agent-vault"
    _make_libs(plugin_dir / "libs")
    marker = tmp_path / "marker.txt"

    proc = _run(bash, plugin_dir, have_uv, marker=marker)
    assert proc.returncode == 0, proc.stderr
    if not have_uv:
        assert "installer_dependency_policy.py" in marker.read_text()
        assert "--uv uv -- --python" in marker.read_text()

    installs = _installed_paths(marker)
    if have_uv:  # uv resolves the libs via [tool.uv.sources] in the package install
        assert not installs
        return
    assert len(installs) == 4
    for resolved in installs:
        assert os.path.realpath(resolved).startswith(os.path.realpath(str(plugin_dir / "libs")))


@pytest.mark.parametrize("have_uv", [True, False])
def test_preinstall_loop_falls_back_to_repo_root_canonical_when_absent(
    have_uv: bool, tmp_path: Path
) -> None:
    bash = shutil.which("bash")
    if os.name == "nt" or not bash:
        pytest.skip("native POSIX bash is unavailable")

    plugin_dir = tmp_path / "plugins" / "agent-vault"
    plugin_dir.mkdir(parents=True)
    canonical = tmp_path / "libs"
    _make_libs(canonical)
    marker = tmp_path / "marker.txt"

    proc = _run(bash, plugin_dir, have_uv, marker=marker)
    assert proc.returncode == 0, proc.stderr
    if not have_uv:
        assert "installer_dependency_policy.py" in marker.read_text()
        assert "--uv uv -- --python" in marker.read_text()

    installs = _installed_paths(marker)
    if have_uv:  # uv resolves the libs via [tool.uv.sources] in the package install
        assert not installs
        return
    assert len(installs) == 4
    for resolved in installs:
        assert os.path.realpath(resolved).startswith(os.path.realpath(str(canonical)))
