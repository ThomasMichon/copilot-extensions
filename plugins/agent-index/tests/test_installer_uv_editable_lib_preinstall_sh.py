"""Source-attributable procutil preinstalls retain canonical dependency policy.

With uv, the vendored libs resolve through [tool.uv.sources] in the single
package transaction, so no lib is preinstalled; only the non-uv fallback
preinstalls each resolved lib through the dependency policy.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_install_engine_adoption import environment, fake_uv, stage_procutil_layout


PLUGIN = Path(__file__).resolve().parents[1]
INSTALLER = PLUGIN / "scripts" / "install.sh"

pytestmark = pytest.mark.guard

_RESOLVE_VENDORED_LIB_START = "_resolve_vendored_lib() {"
_RESOLVE_VENDORED_LIB_END = "\n}\n\n"

_BLOCKS = {
    "service": (
        "    # Required vendored sources. uv resolves every one of them through",
        "\n\n    _pip_install() {",
    ),
    "engine": (
        "    # uv resolves the vendored libs through [tool.uv.sources] in the single",
        "\n\n    # agent-index-engine",
    ),
}

# A wider span than `_BLOCKS["engine"]`: includes the `rc`-gate and the
# main-package install calls, so a test can prove a failed `agent-procutil`
# preinstall actually SKIPS the main install rather than merely being
# logged (PR #4465 review).
_ENGINE_WITH_GATE_START = _BLOCKS["engine"][0]
_ENGINE_WITH_GATE_END = "\n    if [[ \"$rc\" -ne 0 ]]; then\n        _warn 'Engine runtime install failed"


def _extract(text: str, start: str, end: str) -> str:
    return start + text.split(start, 1)[1].split(end, 1)[0]


def _resolve_vendored_lib_fn(text: str) -> str:
    return _extract(text, _RESOLVE_VENDORED_LIB_START, _RESOLVE_VENDORED_LIB_END) + "\n}"


def _run(
    bash: str, block_name: str, plugin_dir: Path, have_uv: bool, *, isolated_home: Path
) -> tuple[subprocess.CompletedProcess[str], Path]:
    text = INSTALLER.read_text(encoding="utf-8")
    start, end = _BLOCKS[block_name]
    block = _extract(text, start, end)
    # The engine block references $ENGINE_VENV_PYTHON, the service block
    # $VENV_PYTHON -- normalize both to the same stub variable name.
    block = block.replace("$VENV_PYTHON", "$THE_VENV_PYTHON").replace(
        "$ENGINE_VENV_PYTHON", "$THE_VENV_PYTHON"
    )
    # The engine block redirects its whole install call to `>/dev/null
    # 2>&1` (deliberately, in the real script, to keep noisy output out of
    # the main install log) -- so stub output must go to a marker FILE,
    # never stdout, or the engine variant's own redirect would silently
    # swallow the proof of what was installed.
    marker = isolated_home.parent / "marker.txt"
    base_python = str(getattr(sys, "_base_executable", sys.executable))
    # The non-uv fallback may preinstall zdd and dropin-registry too: map each
    # private policy mirror back to the one source library it copies.
    libraries = [str(root / "libs") for root in (plugin_dir, plugin_dir.parents[1])]
    uv = fake_uv(
        isolated_home.parent,
        "import tomllib\n"
        "candidate = pathlib.Path(sys.argv[sys.argv.index('--python') + 2])\n"
        "project = tomllib.loads((candidate / 'pyproject.toml').read_text())['project']\n"
        f"originals = next((m for root in {libraries!r} if (m := [path.parent for path in pathlib.Path(root).glob('*/pyproject.toml') if tomllib.loads(path.read_text()).get('project') == project])), [])\n"
        "assert len(originals) == 1, originals\n"
        "original = originals[0]\n"
        "private = pathlib.Path(sys.argv[sys.argv.index('--config-file') + 1]).parent\n"
        "assert candidate.resolve().is_relative_to(private.resolve())\n"
        "assert candidate.resolve() != original.resolve()\n"
        "for member in original.rglob('*.py'):\n"
        " assert (candidate / member.relative_to(original)).read_bytes() == member.read_bytes()\n"
        "sys.argv[sys.argv.index('--python') + 2] = str(original)\n"
        f"with pathlib.Path({str(marker)!r}).open('a', encoding='utf-8') as stream:\n"
        " stream.write('UV_INSTALL_ARGS:' + ' '.join(sys.argv[1:]) + '\\n')\n",
    )
    policy = plugin_dir / "scripts/installer_dependency_policy.py"
    policy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(PLUGIN / "scripts/installer_dependency_policy.py", policy)
    shutil.copy2(
        PLUGIN / "scripts/installer_dependency_config.py",
        policy.with_name("installer_dependency_config.py"),
    )
    shutil.copy2(
        PLUGIN / "scripts/installer_dependency_arguments.py",
        policy.with_name("installer_dependency_arguments.py"),
    )
    shutil.copy2(
        PLUGIN / "scripts/installer_retained_content.py",
        policy.with_name("installer_retained_content.py"),
    )
    script = f"""
set -uo pipefail
_fail() {{ echo "FAIL:$1"; exit 1; }}
_uv_pip_install() {{ '{base_python}' -I '{policy}' --uv '{uv}' -- "$@"; }}
THE_VENV_PYTHON=venv_python_stub
venv_python_stub() {{
    [[ "$1" == -I && "$2" == '{policy}' && "$3" == --uv && "$4" == uv ]] || return 97
    echo "POLICY_INSTALL_ARGS:$*" >> '{marker}'
    local policy_args=("$@")
    policy_args[3]='{uv}'
    '{base_python}' "${{policy_args[@]}}"
}}
SCRIPT_DIR='{plugin_dir / "scripts"}'
PLUGIN_DIR='{plugin_dir}'
have_uv={1 if have_uv else 0}
{_resolve_vendored_lib_fn(text)}
_resolve_zdd() {{ _resolve_vendored_lib zdd; }}
_zdd_installed() {{ return 0; }}
run_block() {{
{block}
}}
run_block
"""
    env = environment(isolated_home.parent)
    env["HOME"] = str(isolated_home)
    proc = subprocess.run(
        [bash, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=plugin_dir,
        timeout=30,
    )
    return proc, marker


def _install_path(marker: Path) -> str | None:
    """The agent-procutil source the policy preinstalled, if any."""
    if not marker.exists():
        return None
    for line in marker.read_text(encoding="utf-8").splitlines():
        if not line.startswith("UV_INSTALL_ARGS:"):
            continue
        args = line[len("UV_INSTALL_ARGS:"):].split()
        assert args[:2] == ["pip", "install"]
        assert "--show-settings" not in args
        assert "--exclude-newer" in args
        assert "--no-deps" not in args and "--no-build-isolation" not in args
        source = args[args.index("--python") + 2]
        if Path(source).name == "agent-procutil":
            return source
    return None


@pytest.mark.parametrize("block_name", ["service", "engine"])
@pytest.mark.parametrize("have_uv", [True, False])
def test_procutil_preinstall_resolves_plugin_local_copy(
    block_name: str, have_uv: bool, tmp_path: Path
) -> None:
    bash = shutil.which("bash")
    if os.name == "nt" or not bash:
        pytest.skip("native POSIX bash is unavailable")

    plugin_dir = stage_procutil_layout(tmp_path, materialized=True)
    lib_dir = plugin_dir / "libs" / "agent-procutil"

    proc, marker = _run(bash, block_name, plugin_dir, have_uv, isolated_home=tmp_path / "home")
    assert proc.returncode == 0, proc.stdout + proc.stderr

    resolved = _install_path(marker)
    if have_uv:
        assert resolved is None  # uv resolves it in the single package transaction
        return
    assert resolved is not None
    assert os.path.realpath(resolved) == os.path.realpath(lib_dir)


@pytest.mark.parametrize("block_name", ["service", "engine"])
@pytest.mark.parametrize("have_uv", [True, False])
def test_procutil_preinstall_falls_back_to_repo_root_canonical_when_absent(
    block_name: str, have_uv: bool, tmp_path: Path
) -> None:
    bash = shutil.which("bash")
    if os.name == "nt" or not bash:
        pytest.skip("native POSIX bash is unavailable")

    plugin_dir = stage_procutil_layout(tmp_path, materialized=False)
    canonical = tmp_path / "libs" / "agent-procutil"
    assert not (plugin_dir / "libs" / "agent-procutil").exists()

    proc, marker = _run(bash, block_name, plugin_dir, have_uv, isolated_home=tmp_path / "home")
    assert proc.returncode == 0, proc.stdout + proc.stderr

    resolved = _install_path(marker)
    if have_uv:
        assert resolved is None  # uv resolves it in the single package transaction
        return
    assert resolved is not None
    assert os.path.realpath(resolved) == os.path.realpath(canonical)


@pytest.mark.parametrize("block_name", ["service", "engine"])
@pytest.mark.parametrize("have_uv", [True, False])
def test_procutil_preinstall_is_a_noop_when_neither_copy_exists(
    block_name: str, have_uv: bool, tmp_path: Path
) -> None:
    bash = shutil.which("bash")
    if os.name == "nt" or not bash:
        pytest.skip("native POSIX bash is unavailable")

    # Keep dropin-registry attributable as a standalone payload while neither
    # agent-procutil (nor zdd, which depends on ../agent-procutil) exists.
    plugin_dir = stage_procutil_layout(tmp_path, materialized=True)
    shutil.rmtree(tmp_path / ".github", ignore_errors=True)
    for absent in ("agent-procutil", "zdd"):
        shutil.rmtree(plugin_dir / "libs" / absent, ignore_errors=True)
        shutil.rmtree(tmp_path / "libs" / absent, ignore_errors=True)
    pyproject = plugin_dir / "pyproject.toml"
    pyproject.write_text(
        "".join(
            line for line in pyproject.read_text(encoding="utf-8").splitlines(keepends=True)
            if 'path = "libs/' not in line or 'libs/dropin-registry' in line
        ),
        encoding="utf-8",
    )

    proc, marker = _run(bash, block_name, plugin_dir, have_uv, isolated_home=tmp_path / "home")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not (plugin_dir / "libs" / "agent-procutil").exists()
    assert _install_path(marker) is None


def test_engine_skips_main_install_when_procutil_preinstall_fails(tmp_path: Path) -> None:
    """`agent-index` declares only an UNVERSIONED `agent-procutil`
    requirement, so if the preinstall refresh fails, the subsequent main-
    package install could otherwise still "succeed" against a stale copy
    already present in a preserved engine venv (PR #4465 review). Proves
    the main install is genuinely SKIPPED, not merely logged."""
    bash = shutil.which("bash")
    if os.name == "nt" or not bash:
        pytest.skip("native POSIX bash is unavailable")

    text = INSTALLER.read_text(encoding="utf-8")
    block = _extract(text, _ENGINE_WITH_GATE_START, _ENGINE_WITH_GATE_END)
    block = block.replace("$ENGINE_VENV_PYTHON", "$THE_VENV_PYTHON")

    plugin_dir = tmp_path / "plugins" / "agent-index"
    lib_dir = plugin_dir / "libs" / "agent-procutil"
    lib_dir.mkdir(parents=True)
    (lib_dir / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    marker = tmp_path / "marker.txt"

    script = f"""
set -uo pipefail
_fail() {{ echo "FAIL:$1"; exit 1; }}
_step() {{ :; }}
_uv_pip_install() {{ echo "UV_CALL:$*" >> '{marker}'; return 0; }}
THE_VENV_PYTHON=venv_python_stub
# The non-uv fallback preinstall of agent-procutil fails.
venv_python_stub() {{ echo "PIP_CALL:$*" >> '{marker}'; [[ "$*" != *agent-procutil* ]]; }}
SCRIPT_DIR='{plugin_dir / "scripts"}'
_resolve_vendored_lib() {{
    local candidate="$PLUGIN_DIR/libs/$1"
    if [[ -f "$candidate/pyproject.toml" ]]; then
        echo "$candidate"
        return 0
    fi
    return 1
}}
_resolve_zdd() {{ _resolve_vendored_lib zdd; }}
run_it() {{
    local PLUGIN_DIR='{plugin_dir}'
    local have_uv=0
    local upgrade=0
{block}
    echo "RC:$rc"
}}
run_it
"""
    proc = subprocess.run(
        [bash, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=environment(tmp_path),
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "RC:1" in proc.stdout, proc.stdout
    calls = marker.read_text(encoding="utf-8").splitlines() if marker.exists() else []
    # Only the failed preinstall ran: neither the main nor any uv install followed.
    assert not [line for line in calls if line.startswith("UV_CALL:")], calls
    pip_calls = [line for line in calls if line.startswith("PIP_CALL:")]
    assert len(pip_calls) == 1, pip_calls
    assert pip_calls[0].endswith(str(lib_dir))
