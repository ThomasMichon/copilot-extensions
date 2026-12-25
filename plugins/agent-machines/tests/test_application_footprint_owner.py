"""An application slot reads its sibling Worktrees owner and the suite registry."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_machines import _peer_launch, configuration, discover, runtime_repair
from configuration_layers import ConfigurationError


def _application_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *modules: Any,
) -> tuple[Path, dict[str, Path]]:
    home = tmp_path / "home"
    apps = home / ".copilot-extensions" / "apps"
    slot = apps / "agent-machines" / "versions" / "1.0.0"
    for module in modules:
        installed = slot / ".venv" / "lib" / "agent_machines" / Path(module.__file__).name
        installed.parent.mkdir(parents=True, exist_ok=True)
        installed.touch()
        monkeypatch.setattr(module, "__file__", str(installed))
    bootstrap = slot / ".runtime-bootstrap"
    bootstrap.mkdir()
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    for source in scripts.glob("versioned_runtime*.py"):
        shutil.copy2(source, bootstrap / source.name)
    runtime = _peer_launch._load_primitive(
        bootstrap / "versioned_runtime.py", "_test_machines_application_runtime",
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
        "AGENT_RT_ROOT", "COPILOT_EXTENSIONS_CONTEXT", "AGENT_CONFIGURATION_CONTEXT",
    ):
        monkeypatch.delenv(key, raising=False)
    return home, pythons


@pytest.mark.parametrize("delivered", [None, "legacy-registry", "foreign"])
def test_application_footprint_resolves_sibling_worktrees_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delivered: str | None,
) -> None:
    home, pythons = _application_slot(tmp_path, monkeypatch, configuration)
    repository = tmp_path / "repository"
    repository.mkdir()
    report: dict[str, Any] = {"schema": "agent-worktrees.configuration", "version": 1, "context": {
        "repository_id": "selected-repository", "execution_machine": "worker",
        "installation_cell": str(home / ".copilot-extensions" / "registry"),
        "binding": "unbound", "base_root": str(repository),
    }}
    if delivered is not None:
        # A session that started on the legacy footprint carries the legacy registry cell.
        inherited = json.loads(json.dumps(report))
        inherited["context"]["installation_cell"] = str(
            home / ".agent-worktrees" if delivered == "legacy-registry" else tmp_path / "foreign-cell"
        )
        monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", json.dumps(inherited))
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert argv[0] == str(pythons["app"])
        assert "AGENT_CONFIGURATION_CONTEXT" not in kwargs["env"]
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps(report).encode(), b"")

    monkeypatch.setattr(subprocess, "run", run)
    if delivered == "foreign":
        with pytest.raises(ConfigurationError, match="matching qualified owner"):
            configuration.owner_report(repository)
    else:
        assert configuration.owner_report(repository) == report
    assert len(calls) == 1


def test_application_footprint_owner_refuses_cell_owned_peer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, _pythons = _application_slot(tmp_path, monkeypatch, configuration)
    peer = home / ".copilot-extensions" / "apps" / "agent-worktrees"
    (peer / ".installation-ownership.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("refused owner ran"))
    with pytest.raises(_peer_launch.ContextRefused, match="installation-cell ownership"):
        configuration.owner_report(tmp_path)


def test_application_footprint_reads_the_suite_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, _pythons = _application_slot(tmp_path, monkeypatch, discover)
    registry = home / ".copilot-extensions" / "registry"
    assert discover.registry_path() == registry / "repos.yaml"
    assert discover.projects_path() == registry / "projects.yaml"
    assert discover.global_config_path() == registry / discover.PROJECT_CONFIG_FILE
    # An explicit home stays an explicit legacy-layout request.
    assert discover.registry_path(tmp_path) == tmp_path / ".agent-worktrees" / "repos.yaml"


def test_application_footprint_repair_selects_sibling_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, pythons = _application_slot(tmp_path, monkeypatch, runtime_repair)
    monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", "caller-only")
    root = home / ".copilot-extensions" / "apps" / "agent-worktrees"

    def identity(selected: Path, executable: Path, module: str) -> str:
        assert (selected, executable, module) == (root, pythons["app"], "agent_worktrees")
        return "retained-build"

    def prefix(
        selected: Path, executable: Path, module: str, *, runtime_identity: str,
    ) -> list[str]:
        assert (selected, runtime_identity) == (root, "retained-build")
        return ["retained", str(executable)]

    monkeypatch.setattr(_peer_launch, "retained_runtime_identity", identity)
    monkeypatch.setattr(_peer_launch, "retained_runtime_prefix", prefix)
    monkeypatch.setattr(
        runtime_repair, "deployed_runtime_python",
        lambda *args, **kwargs: pytest.fail("application repair must not use the legacy resolver"),
    )
    selected = runtime_repair.select_engine(home)
    assert selected.root == root
    assert selected.prefix == ["retained", str(pythons["app"])]
    assert "AGENT_CONFIGURATION_CONTEXT" not in selected.environment
    (root / ".installation-ownership.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="installation-cell ownership"):
        runtime_repair.select_engine(home)
