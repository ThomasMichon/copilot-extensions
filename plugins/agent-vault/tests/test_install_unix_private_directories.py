"""Verify private Vault directories using the Unix installer's real stamp path."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

INSTALLER = Path(__file__).resolve().parents[1] / "scripts" / "install.sh"
pytestmark = pytest.mark.skipif(os.name == "nt", reason="native POSIX installer")


@pytest.fixture
def stamp_home(tmp_path: Path) -> Path:
    home = tmp_path.resolve() / "home"
    home.mkdir()
    (home / "activation.json").write_text('{"enabled":true}', encoding="utf-8")
    return home


def _stamp(home: Path, *args: str, foreign: bool = False) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("POSIX Bash unavailable")
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "AGENT_VAULT_CONFIG": str(home / "activation.json"),
        "COPILOT_PLUGIN_INSTALL_LOCK_TIMEOUT_SEC": "1",
    }
    if "UV_PYTHON_INSTALL_DIR" in os.environ:
        env["UV_PYTHON_INSTALL_DIR"] = os.environ["UV_PYTHON_INSTALL_DIR"]
    script = 'umask 002; exec "$@"'
    if foreign:
        # Report a foreign entry from the ownership scan without requiring chown.
        script = 'find() { printf "./foreign\\n"; }; export -f find; ' + script
    return subprocess.run(
        [bash, "-c", script, "_", bash, str(INSTALLER), "stamp", *args],
        capture_output=True, text=True, timeout=120, env=env, cwd=home.parent,
    )


@pytest.mark.parametrize("custom", [False, True])
def test_stamp_creates_private_root_under_group_umask(stamp_home: Path, custom: bool) -> None:
    root = stamp_home.parent / "nested" / "vault" if custom else stamp_home / ".agent-vault"
    args = ("--install-dir", "nested/vault") if custom else ()
    result = _stamp(stamp_home, *args)
    assert result.returncode == 0, result.stdout + result.stderr
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert (root / "payload-dir").is_file()
    assert stat.S_IMODE((stamp_home / ".local" / "bin").stat().st_mode) == 0o775


@pytest.mark.parametrize("existing_mode", [0o755, 0o775])
def test_stamp_preserves_owned_state(stamp_home: Path, existing_mode: int) -> None:
    root = stamp_home / ".agent-vault"
    root.mkdir()
    root.chmod(existing_mode)
    state = root / "state"
    state.write_text("keep", encoding="utf-8")
    mode = stat.S_IMODE(state.stat().st_mode)

    result = _stamp(stamp_home)
    assert result.returncode == 0, result.stdout + result.stderr
    must_restrict = existing_mode == 0o775
    assert ("Restricted Vault directory" in result.stdout + result.stderr) is must_restrict
    assert stat.S_IMODE(root.stat().st_mode) == (0o700 if must_restrict else existing_mode)
    assert stat.S_IMODE(state.stat().st_mode) == mode
    assert state.read_text(encoding="utf-8") == "keep"


def test_stamp_refuses_redirected_root_before_opening_lock(stamp_home: Path) -> None:
    outside = stamp_home.parent / "outside"
    outside.mkdir()
    outside.chmod(0o775)
    (stamp_home / ".agent-vault").symlink_to(outside, target_is_directory=True)

    result = _stamp(stamp_home)
    assert result.returncode != 0
    assert "unredirected" in result.stdout + result.stderr
    assert stat.S_IMODE(outside.stat().st_mode) == 0o775
    assert not list(outside.iterdir())
    assert not (stamp_home / ".local").exists()


def test_stamp_refuses_foreign_contents_without_changing_permissions(stamp_home: Path) -> None:
    root = stamp_home / ".agent-vault"
    root.mkdir()
    root.chmod(0o775)

    result = _stamp(stamp_home, foreign=True)
    assert result.returncode != 0
    assert "foreign or unverified contents" in result.stdout + result.stderr
    assert stat.S_IMODE(root.stat().st_mode) == 0o775
    assert not list(root.iterdir())
    assert not (stamp_home / ".local").exists()
