"""Application-footprint path arithmetic and owner-cell equivalence."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TypeAlias

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SOURCE))
from configuration_context import CONTEXT_ENV, delivered_context  # noqa: E402
from configuration_context.footprint import (  # noqa: E402
    application_root,
    registry_root,
    retained_runtime_sdk,
    same_installation_cell,
    same_owner,
    worktrees_runtime_root,
)
from configuration_layers import ConfigurationError  # noqa: E402


def _slot(home: Path, application: str) -> Path:
    environment = home / ".copilot-extensions/apps" / application / "versions/1.0.0/.venv"
    environment.mkdir(parents=True)
    return environment


def test_application_root_follows_the_running_slot(tmp_path: Path) -> None:
    environment = _slot(tmp_path, "agent-mcp")
    module = environment / "Lib/site-packages/agent_mcp/configuration.py"
    module.parent.mkdir(parents=True)
    module.write_text("")
    root = application_root("agent-mcp", prefix=environment, origin=module)
    assert root == tmp_path / ".copilot-extensions/apps/agent-mcp"
    assert worktrees_runtime_root(root) == tmp_path / ".copilot-extensions/apps/agent-worktrees"
    assert registry_root(root) == tmp_path / ".copilot-extensions/registry"


def test_application_root_rejects_other_layouts_and_borrowed_sources(tmp_path: Path) -> None:
    environment = _slot(tmp_path, "agent-mcp")
    assert application_root("agent-vault", prefix=environment) is None
    assert application_root("agent-mcp", prefix=tmp_path / ".agent-mcp/venv") is None
    checkout = tmp_path / "src/agent_mcp/configuration.py"
    assert application_root("agent-mcp", prefix=environment, origin=checkout) is None


def test_retained_runtime_sdk_requires_the_slot_resolver(tmp_path: Path) -> None:
    environment = _slot(tmp_path, "agent-mcp")
    assert retained_runtime_sdk(environment) is None
    resolver = environment.parent / ".runtime-bootstrap/versioned_runtime.py"
    resolver.parent.mkdir()
    resolver.write_text("")
    assert retained_runtime_sdk(environment) == resolver


@pytest.mark.parametrize("linked", [False, True])
def test_retained_runtime_sdk_reads_a_legacy_root_venv_in_place(tmp_path: Path, linked: bool) -> None:
    root = tmp_path / ".agent-index"
    target = root / "versions/1.0.0"
    resolver = target / ".runtime-bootstrap/versioned_runtime.py"
    resolver.parent.mkdir(parents=True)
    resolver.write_text("")
    decoy = root / ".runtime-bootstrap/versioned_runtime.py"
    decoy.parent.mkdir()
    decoy.write_text("")
    environment = root / ".venv"
    expected = environment / ".runtime-bootstrap/versioned_runtime.py"
    if linked:
        try:
            environment.symlink_to(Path("versions/1.0.0"), target_is_directory=True)
        except OSError:
            pytest.skip("symlinks are unavailable")
    else:
        expected.parent.mkdir(parents=True)
        expected.write_text("")
    assert retained_runtime_sdk(environment) == expected


def test_relocated_registry_is_the_same_native_cell(tmp_path: Path) -> None:
    legacy = tmp_path / ".agent-worktrees"
    relocated = tmp_path / ".copilot-extensions/registry"
    assert same_installation_cell(legacy, relocated)
    assert same_installation_cell(relocated, legacy)
    assert not same_installation_cell(tmp_path / "other/registry", legacy)
    assert not same_installation_cell(relocated, tmp_path / "elsewhere/.agent-worktrees")


def test_same_owner_matches_a_legacy_delivered_context(tmp_path: Path) -> None:
    fresh = {"repository_id": "r", "installation_cell": str(tmp_path / ".copilot-extensions/registry")}
    delivered = {"repository_id": "r", "installation_cell": str(tmp_path / ".agent-worktrees")}
    assert same_owner(fresh, delivered)
    assert not same_owner(fresh, {**delivered, "repository_id": "other"})


_Inherited: TypeAlias = tuple[dict[str, Any], Path, Path, dict[str, Any]]


@pytest.fixture
def inherited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Inherited:
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    suite = home / ".copilot-extensions"
    old_registry, new_registry = home / ".agent-worktrees", suite / "registry"
    old_repo, new_repo = home / "configured-project-state", suite / "repos" / "example"
    selector = suite / "install-footprint"
    receipt = suite / "footprint-migration" / "selected.json"
    receipt.parent.mkdir(parents=True)
    record = {
        "schema": "copilot-extensions.footprint-follow",
        "version": 1,
        "migrationId": "fixture",
        "selector": "legacy",
        "roots": [
            {
                "app": "agent-worktrees", "kind": "registry",
                "legacy": str(old_registry), "new": str(new_registry),
                "only": ["config.yaml"],
            },
            {
                "app": "example", "kind": "project",
                "legacy": str(old_repo), "new": str(new_repo),
            },
        ],
    }
    receipt.write_text(json.dumps(record), encoding="utf-8")
    selector.write_text("new\n", encoding="ascii")
    report = {
        "schema": "agent-worktrees.configuration",
        "version": 1,
        "context": {
            "repository_id": "repository:test", "execution_machine": "fixture",
            "installation_cell": str(old_registry), "binding": "bound",
            "base_root": str(tmp_path / "checkout"), "knowledge_root": str(tmp_path / "knowledge"),
        },
        "repository_machine_root": str(old_repo),
    }
    return report, selector, receipt, record


def test_inherited_report_routes_only_recorded_roots_then_reverses(inherited: _Inherited) -> None:
    report, selector, receipt, record = inherited
    new_root = Path(record["roots"][1]["new"])
    old_root = Path(record["roots"][1]["legacy"])
    for root, color in ((old_root, "orange"), (new_root, "blue")):
        root.mkdir(parents=True, exist_ok=True)
        (root / "fixture.txt").write_text(color, encoding="ascii")
    before = receipt.read_bytes()
    env = {CONTEXT_ENV: json.dumps(report)}
    moved = delivered_context(env, repository_root=report["context"]["base_root"])
    assert moved is not None
    assert moved == {
        **report,
        "context": {**report["context"], "installation_cell": record["roots"][0]["new"]},
        "repository_machine_root": str(new_root),
    }
    assert (Path(moved["repository_machine_root"]) / "fixture.txt").read_text() == "blue"
    assert json.loads(env[CONTEXT_ENV]) == report

    selector.write_text("legacy\n", encoding="ascii")
    assert delivered_context(env) == report
    assert delivered_context({CONTEXT_ENV: json.dumps(moved)}) == report
    selector.unlink()
    assert delivered_context({CONTEXT_ENV: json.dumps(moved)}) == report
    assert receipt.read_bytes() == before
    receipt.unlink()
    with pytest.raises(ConfigurationError, match="routing is unconfirmed"):
        delivered_context({CONTEXT_ENV: json.dumps(moved)})


@pytest.mark.parametrize("problem", ["missing", "ambiguous", "linked", "bad-selector"])
def test_inherited_report_refuses_unconfirmed_transition(
    inherited: _Inherited, problem: str,
) -> None:
    report, selector, receipt, record = inherited
    if problem == "missing":
        receipt.unlink()
    elif problem == "ambiguous":
        record["roots"].append(dict(record["roots"][1]))
        receipt.write_text(json.dumps(record), encoding="utf-8")
    elif problem == "linked":
        new_root = Path(record["roots"][1]["new"])
        new_root.parent.mkdir()
        try:
            new_root.symlink_to(new_root.parent / "another-project", target_is_directory=True)
        except OSError:
            pytest.skip("symlinks are unavailable")
    else:
        selector.write_text("unknown\n", encoding="ascii")
    with pytest.raises(ConfigurationError, match="routing is unconfirmed"):
        delivered_context({CONTEXT_ENV: json.dumps(report)})


def test_inherited_report_does_not_rebind_namespace_or_another_profile(
    inherited: _Inherited,
) -> None:
    report, _, _, _ = inherited
    assert delivered_context({
        CONTEXT_ENV: json.dumps(report), "COPILOT_EXTENSIONS_CONTEXT": "isolated",
    }) == report

    other = Path(report["context"]["base_root"]).parent / "other-profile" / ".agent-worktrees"
    report["context"]["installation_cell"] = str(other)
    assert delivered_context({CONTEXT_ENV: json.dumps(report)}) == report


def test_inherited_report_allows_profile_under_aliased_home_ancestor(
    inherited: _Inherited, monkeypatch: pytest.MonkeyPatch,
) -> None:
    report, selector, receipt, record = inherited
    home = selector.parent.parent
    physical = home.parent / "physical"
    physical.mkdir()
    moved = physical / home.name
    home.rename(moved)
    alias = home.parent / "alias"
    try:
        alias.symlink_to(physical, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are unavailable")
    alias_home = alias / home.name
    monkeypatch.setattr(Path, "home", lambda: alias_home)

    def path_at_alias(raw: str) -> str:
        return str(alias_home / Path(raw).relative_to(home))

    for root in record["roots"]:
        for field in ("legacy", "new"):
            root[field] = path_at_alias(root[field])
    (alias_home / receipt.relative_to(home)).write_text(json.dumps(record), encoding="utf-8")
    report["context"]["installation_cell"] = path_at_alias(report["context"]["installation_cell"])
    report["repository_machine_root"] = path_at_alias(report["repository_machine_root"])
    result = delivered_context({CONTEXT_ENV: json.dumps(report)})
    assert result is not None
    assert result["repository_machine_root"] == record["roots"][1]["new"]


def test_inherited_report_routes_only_the_manager_filtered_suite_project(
    inherited: _Inherited,
) -> None:
    report, selector, receipt, record = inherited
    pair = record["roots"][1]
    original = pair["legacy"]
    suite = str(selector.parent)
    exclusions = [
        "apps", "registry", "repos", "footprint-migration", "footprint-writers", "maintenance",
        "maintenance.json", "install-footprint", "update", "update-driver",
        "installer-diagnostics", "bin", "logs",
    ]
    pair.update(legacy=suite, skip=exclusions)
    report["repository_machine_root"] = suite
    receipt.write_text(json.dumps(record), encoding="utf-8")
    moved = delivered_context({CONTEXT_ENV: json.dumps(report)})
    assert moved is not None and moved["repository_machine_root"] == pair["new"]
    selector.write_text("legacy\n", encoding="ascii")
    assert delivered_context({CONTEXT_ENV: json.dumps(moved)}) == report

    selector.write_text("new\n", encoding="ascii")
    pair["legacy"] = original
    report["repository_machine_root"] = original
    receipt.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ConfigurationError, match="routing is unconfirmed"):
        delivered_context({CONTEXT_ENV: json.dumps(report)})
