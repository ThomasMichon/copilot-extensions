"""The POSIX installer's project-name fallback reads one selected registry."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.test_action_native_sh import BASH, _function

pytestmark = pytest.mark.skipif(not BASH or os.name == "nt", reason="native POSIX bash")


def _projects(path: Path, name: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"projects:\n  {name}:\n    adopted: true\n", encoding="utf-8")


def _read(home: Path, **env: str) -> list[str]:
    script = "set -uo pipefail\n" + "\n".join(map(
        _function, ("_registry_path_key", "_adopted_projects"),
    )) + "\n_adopted_projects\n"
    result = subprocess.run(
        [BASH, "-c", script], capture_output=True, check=True, text=True, timeout=10,
        env={"PATH": os.environ["PATH"], "HOME": str(home), **env},
    )
    assert not result.stderr
    return result.stdout.splitlines()


def test_installer_uses_only_the_selected_default_registry(tmp_path: Path) -> None:
    suite = tmp_path / ".copilot-extensions"
    legacy = tmp_path / ".agent-worktrees" / "projects.yaml"
    projects = suite / "registry" / "projects.yaml"
    selector = suite / "install-footprint"
    _projects(legacy, "legacy-project")
    _projects(projects, "new-project")

    assert _read(tmp_path) == ["legacy-project"]
    selector.write_bytes(b"new\r\n")
    assert _read(tmp_path) == ["new-project"]
    assert _read(tmp_path, INSTALL_DIR=str(suite / "apps" / "agent-dispatch")) == ["new-project"]
    projects.unlink()
    assert _read(tmp_path) == []
    projects.symlink_to(legacy)
    assert _read(tmp_path) == []
    projects.unlink()
    projects.parent.rmdir()
    projects.parent.symlink_to(legacy.parent, target_is_directory=True)
    assert _read(tmp_path) == []
    selector.write_bytes(b"new\0")
    assert _read(tmp_path) == []
    if hasattr(os, "getuid") and os.getuid() != 0:
        selector.write_bytes(b"new\n")
        suite.chmod(0o600)
        try:
            assert _read(tmp_path) == []
        finally:
            suite.chmod(0o700)
    selector.write_bytes(b"legacy\n")
    assert _read(tmp_path) == ["legacy-project"]
    indirect = tmp_path / "other-selector"
    indirect.write_bytes(b"legacy\n")
    selector.unlink()
    selector.symlink_to(indirect)
    assert _read(tmp_path) == []


def test_installer_preserves_explicit_and_scoped_registry_boundaries(tmp_path: Path) -> None:
    suite = tmp_path / "scoped-suite"
    alternate = tmp_path / "alternate-home"
    worktrees = tmp_path / "explicit-registry"
    explicit = tmp_path / "projects-explicit.yaml"
    _projects(tmp_path / ".agent-worktrees" / "projects.yaml", "legacy-project")
    _projects(suite / "registry" / "projects.yaml", "scoped-project")
    _projects(alternate / ".agent-worktrees" / "projects.yaml", "alternate-project")
    _projects(worktrees / "projects.yaml", "directory-project")
    _projects(explicit, "explicit-project")
    scoped = str(suite / "apps" / "agent-dispatch")
    assert _read(tmp_path, INSTALL_DIR=scoped) == ["scoped-project"]
    assert _read(tmp_path, INSTALL_DIR=scoped + "//") == ["scoped-project"]
    assert _read(tmp_path, INSTALL_DIR=scoped.replace("/apps/", "/apps/./")) == ["scoped-project"]
    assert _read(tmp_path, INSTALL_DIR=scoped + "/.") == ["scoped-project"]
    assert _read(tmp_path, INSTALL_DIR=scoped + "/../agent-dispatch") == []
    assert _read(tmp_path, AGENT_HOME=str(alternate)) == ["alternate-project"]
    assert _read(tmp_path, AGENT_HOME=str(alternate), INSTALL_DIR=scoped) == ["alternate-project"]
    assert _read(tmp_path, AGENT_HOME=str(tmp_path) + "/.", INSTALL_DIR=scoped) == ["scoped-project"]
    assert _read(tmp_path, INSTALL_DIR=scoped, COPILOT_EXTENSIONS_CONTEXT="cell") == []
    assert _read(tmp_path, AGENT_WORKTREES_HOME=str(worktrees)) == ["directory-project"]
    assert _read(
        tmp_path, AGENT_WORKTREES_HOME=str(worktrees),
        AGENT_WORKTREES_PROJECTS_YAML=str(explicit),
    ) == ["explicit-project"]
    scoped_projects = suite / "registry" / "projects.yaml"
    scoped_projects.unlink()
    scoped_projects.symlink_to(explicit)
    assert _read(tmp_path, INSTALL_DIR=scoped) == []
    assert _read(tmp_path, AGENT_WORKTREES_PROJECTS_YAML=str(scoped_projects)) == ["explicit-project"]
    assert _read(tmp_path, AGENT_WORKTREES_PROJECTS_YAML=str(explicit.with_suffix(".absent"))) == []
