"""An application slot reads its sibling Worktrees owner and the suite registry."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_logger import _peer_launch, configuration_layers, repo_trust, tenancy


def _application_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *modules: Any,
) -> tuple[Path, dict[str, Path]]:
    home = tmp_path / "home"
    apps = home / ".copilot-extensions" / "apps"
    slot = apps / "agent-logger" / "versions" / "1.0.0"
    for module in modules:
        installed = slot / ".venv" / "lib" / "agent_logger" / Path(module.__file__).name
        installed.parent.mkdir(parents=True, exist_ok=True)
        installed.touch()
        monkeypatch.setattr(module, "__file__", str(installed))
    bootstrap = slot / ".runtime-bootstrap"
    bootstrap.mkdir()
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    for source in scripts.glob("versioned_runtime*.py"):
        shutil.copy2(source, bootstrap / source.name)
    runtime = _peer_launch._load_primitive(
        bootstrap / "versioned_runtime.py", "_test_logger_application_runtime",
    )
    pythons: dict[str, Path] = {}
    for name, peer in (("app", apps / "agent-worktrees"), ("legacy", home / ".agent-worktrees")):
        pythons[name] = peer / "versions" / "1.0.0" / "Scripts" / "python.exe"
        pythons[name].parent.mkdir(parents=True)
        pythons[name].touch()
        runtime.mark_complete(peer, "1.0.0")
        (peer / "current-version").write_text("1.0.0", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(sys, "prefix", str(slot / ".venv"))
    for key in (
        "AGENT_HOME", "AGENT_RT_ROOT", "COPILOT_EXTENSIONS_CONTEXT",
        "AGENT_CONFIGURATION_CONTEXT",
    ):
        monkeypatch.delenv(key, raising=False)
    return home, pythons


@pytest.mark.no_autotrust
def test_application_footprint_reads_the_suite_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, pythons = _application_slot(tmp_path, monkeypatch, configuration_layers, repo_trust)
    registry = home / ".copilot-extensions" / "registry"

    assert repo_trust._default_repos_yaml_root() == registry
    assert tenancy._aw_home() == registry

    # An inherited legacy pin must not split trust from the owner and tenancy:
    # the application owner ignores it, so every registry reader does too.
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "override"))
    assert repo_trust._default_repos_yaml_root() == registry
    assert tenancy._aw_home() == registry
    prefix, environment, _ = configuration_layers.worktrees_owner_command(
        home / ".copilot-extensions" / "apps" / "agent-logger",
    )
    assert prefix and prefix[0] == str(pythons["app"])
    assert environment is not None and "AGENT_HOME" not in environment


# The suite default stubs the owner prefix; this test exercises the real selection.
@pytest.mark.no_autotrust
def test_application_footprint_launches_the_sibling_worktrees_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, pythons = _application_slot(tmp_path, monkeypatch, configuration_layers, repo_trust)

    prefix, environment, own = configuration_layers.worktrees_owner_command(
        home / ".copilot-extensions" / "apps" / "agent-logger",
    )

    assert own is None
    assert prefix and prefix[0] == str(pythons["app"])
    assert environment is not None
    # The application owner finds the suite registry itself; a legacy home pin
    # would redirect it to the retired registry.
    assert "AGENT_HOME" not in environment


def _owner_report_for(repository: Path, cell: Path) -> dict[str, Any]:
    return {"schema": "agent-worktrees.configuration", "version": 1, "context": {
        "repository_id": "selected-repository", "execution_machine": "worker",
        "installation_cell": str(cell), "binding": "unbound", "base_root": str(repository),
    }}


@pytest.mark.no_autotrust
@pytest.mark.parametrize("delivered", [None, "legacy-registry", "foreign"])
def test_application_footprint_owner_report_accepts_the_same_cell_on_either_footprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delivered: str | None,
) -> None:
    home, pythons = _application_slot(tmp_path, monkeypatch, configuration_layers, repo_trust)
    repository = tmp_path / "repository"
    repository.mkdir()
    fresh = _owner_report_for(repository, home / ".copilot-extensions" / "registry")
    if delivered is not None:
        # A session that started on the legacy footprint carries the legacy registry cell.
        cell = home / ".agent-worktrees" if delivered == "legacy-registry" else tmp_path / "foreign-cell"
        monkeypatch.setenv(
            "AGENT_CONFIGURATION_CONTEXT", json.dumps(_owner_report_for(repository, cell)),
        )
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert argv[0] == str(pythons["app"])
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps(fresh).encode(), b"")

    monkeypatch.setattr(subprocess, "run", run)
    owner_home = home / ".copilot-extensions" / "apps" / "agent-logger"
    if delivered == "foreign":
        with pytest.raises(ValueError, match="differs from the current owner"):
            configuration_layers._owner_report(repository, owner_home)
    else:
        assert configuration_layers._owner_report(repository, owner_home) == fresh
    assert len(calls) == 1
