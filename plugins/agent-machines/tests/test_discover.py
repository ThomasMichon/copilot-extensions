from __future__ import annotations

import platform
from pathlib import Path
from typing import Any

import pytest
import yaml

from agent_machines import discover, reconcile, validator
from agent_machines.manifest import ManifestError

from ._helpers import base_package, enable_plugin, write_package

#: Captured before the autouse `_isolated_user_scope` fixture below patches
#: ``discover.user_package_root`` on every test, so the one test that checks
#: the real implementation can still reach it.
_REAL_USER_PACKAGE_ROOT = discover.user_package_root


@pytest.fixture(autouse=True)
def _isolated_user_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirect ``user_package_root()`` -- always scanned by ``discover()`` --
    so it never reads this developer/CI machine's real
    ``~/.agent-machines/config``. Tests that exercise the user-scoped source
    itself override this with their own ``monkeypatch`` as needed. Patches
    ``user_package_root`` itself (not ``discover.home``, which other tests
    rely on for unrelated ``~/.agent-worktrees/config.yaml`` resolution)."""
    monkeypatch.setattr(
        discover, "user_package_root", lambda home_dir=None: tmp_path / "isolated-user-scope"
    )


def _registry(srcroot: Path | str, **repos: Any) -> dict[str, Any]:
    return {"schema_version": 1, "srcroot": {"windows": str(srcroot), "linux": str(srcroot),
            "wsl": str(srcroot)}, "repos": repos}


def _projects(*names: str) -> dict[str, Any]:
    return {"schema_version": 2, "projects": {n: {"config_dir": f"~/.{n}"} for n in names}}


def _bind_knowledge(tmp_path: Path, project: str, knowledge: str) -> dict[str, str]:
    config_dir = tmp_path / f".{project}"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        yaml.safe_dump({"knowledge_repo": knowledge}),
        encoding="utf-8",
    )
    return {"config_dir": str(config_dir)}


def _mark_external_state(repo: Path) -> None:
    config = repo / ".agent-worktrees" / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("stateless: true\n", encoding="utf-8")


@pytest.mark.parametrize("environment", ["windows", "wsl", "linux"])
@pytest.mark.parametrize("hostname", ["example-host", "example-host-wsl"])
def test_current_machine_is_execution_identity(
    monkeypatch: pytest.MonkeyPatch, environment: str, hostname: str,
) -> None:
    from agent_machines import identity

    monkeypatch.setattr(platform, "node", lambda: hostname)
    monkeypatch.setattr(identity, "detect_platform", lambda: environment)
    monkeypatch.setattr(discover, "candidate_repos", lambda *_args, **_kwargs: [])
    from machine_transport import split_machine_environment
    encoded = split_machine_environment(hostname).environment
    if encoded and encoded != environment:
        with pytest.raises(ManifestError, match="conflicts"):
            discover.current_machine()
        return
    expected = "example-host-wsl" if environment == "wsl" else hostname
    assert discover.current_machine() == expected


@pytest.fixture
def execution_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    from agent_machines import identity

    repo = tmp_path / "acme"
    write_package(repo, "shared.yaml", base_package(name="acme/shared", gate=["*"]))
    write_package(
        repo, "host.yaml", base_package(name="acme/host", gate=["example-host"]),
        machine="example-host",
    )
    write_package(
        repo, "guest.yaml", base_package(name="acme/guest", gate=["guest-label"]),
        machine="example-host-wsl",
    )
    (repo / "machines.yaml").write_text(yaml.safe_dump({"machines": {
        "example-host": {"hostname": "generated-host"},
        "example-host-wsl": {"hostname": "generated-host", "alias": "guest-label"},
    }}), encoding="utf-8")
    registry = _registry(tmp_path, acme={"class": "worktree"})
    projects = _projects("acme")
    monkeypatch.setattr(discover, "read_registry", lambda *_args: registry)
    monkeypatch.setattr(discover, "read_projects", lambda *_args: projects)
    monkeypatch.setattr(platform, "node", lambda: "generated-host")
    monkeypatch.setattr(identity, "detect_platform", lambda: "wsl")
    monkeypatch.setattr(discover, "current_platform", lambda: "wsl")
    return repo, registry, projects


@pytest.mark.parametrize("hostname", ["generated-host", "example-host"])
def test_default_discovery_uses_guest_topology_and_gates(
    execution_packages: tuple[Path, dict[str, Any], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    hostname: str,
) -> None:
    _repo, registry, projects = execution_packages
    monkeypatch.setattr(platform, "node", lambda: hostname)
    found = discover.discover(registry=registry, projects=projects)
    assert [package.name for item in found for package in item.packages] == (
        ["acme/shared", "acme/guest"]
    )
    assert discover.current_machine() == "example-host-wsl"


def test_explicit_discovery_target_is_not_guest_qualified(
    execution_packages: tuple[Path, dict[str, Any], dict[str, Any]],
) -> None:
    _repo, registry, projects = execution_packages
    found = discover.discover(machine="example-host", registry=registry, projects=projects)
    assert [package.name for item in found for package in item.packages] == (
        ["acme/shared", "acme/host"]
    )


def test_automatic_discovery_preserves_unique_legacy_display_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_machines import identity

    repo = tmp_path / "acme"
    display = "Example workstation"
    write_package(repo, "gated.yaml", base_package(name="acme/gated", gate=[display]))
    write_package(
        repo, "overlay.yaml", base_package(name="acme/overlay", gate=[display]), machine=display,
    )
    (repo / "machines.yaml").write_text(yaml.safe_dump({"machines": {
        "example-host": {"hostname": "generated-host", "display_name": display},
    }}), encoding="utf-8")
    registry, projects = _registry(tmp_path, acme={"class": "worktree"}), _projects("acme")
    monkeypatch.setattr(platform, "node", lambda: "generated-host")
    monkeypatch.setattr(identity, "detect_platform", lambda: "linux")
    found = discover.discover(registry=registry, projects=projects)
    assert [package.name for item in found for package in item.packages] == [
        "acme/gated", "acme/overlay",
    ]


def test_direct_discovery_output_reports_execution_not_hardware(
    execution_packages: tuple[Path, dict[str, Any], dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert discover._main() == 0
    output = capsys.readouterr().out
    assert "machine: example-host-wsl" in output
    assert "raw: generated-host" in output
    assert "package acme/guest" in output
    assert "package acme/host" not in output


def test_discover_finds_gated_packages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    srcroot = tmp_path / "Src"
    repo = srcroot / "acme"
    write_package(repo, "defaults.yaml", base_package(gate=["box-1"]))
    enable_plugin(repo)

    reg = _registry(srcroot, acme={"class": "worktree"})
    found = discover.discover(machine="box-1", registry=reg, projects=_projects("acme"))
    assert len(found) == 1
    assert found[0].name == "acme"
    assert found[0].enabled is True
    assert found[0].packages[0].name == "acme/copilot-defaults"


def test_discover_respects_gate(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    repo = srcroot / "acme"
    write_package(repo, "defaults.yaml", base_package(gate=["box-1"]))
    reg = _registry(srcroot, acme={"class": "worktree"})
    assert discover.discover(machine="other-box", registry=reg, projects=_projects("acme")) == []


def test_discover_combines_all_and_matching_machine_packages(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    repo = srcroot / "acme"
    write_package(repo, "shared.yaml", base_package(name="acme/shared", gate=["*"]))
    write_package(
        repo,
        "specific.yaml",
        base_package(name="acme/specific", gate=["*"]),
        machine="Box-1",
    )
    write_package(
        repo,
        "other.yaml",
        base_package(name="acme/other", gate=["*"]),
        machine="box-2",
    )
    reg = _registry(srcroot, acme={"class": "worktree"})
    found = discover.discover(machine="box-1", registry=reg, projects=_projects("acme"))
    assert [pkg.name for pkg in found[0].packages] == ["acme/shared", "acme/specific"]


def test_discover_machine_directory_accepts_topology_alias(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    repo = srcroot / "acme"
    write_package(
        repo,
        "specific.yaml",
        base_package(name="acme/specific", gate=["generated-host"]),
        machine="owner-workstation",
    )
    reg = _registry(srcroot, acme={"class": "worktree"})

    found = discover.discover(
        machine="owner-workstation",
        accepted_machines=(
            "owner-workstation",
            "generated-host",
            "workstation",
        ),
        registry=reg,
        projects=_projects("acme"),
    )

    assert [pkg.name for pkg in found[0].packages] == ["acme/specific"]


def test_discover_rejects_multiple_alias_machine_directories(tmp_path: Path) -> None:
    repo = tmp_path / "acme"
    write_package(
        repo,
        "canonical.yaml",
        base_package(name="acme/canonical", gate=["*"]),
        machine="owner-workstation",
    )
    write_package(
        repo,
        "hostname.yaml",
        base_package(name="acme/hostname", gate=["*"]),
        machine="generated-host",
    )

    with pytest.raises(ManifestError, match="multiple machine directories"):
        discover.packages_in_repo(
            repo,
            "acme",
            "owner-workstation",
            accepted_machines=("owner-workstation", "generated-host"),
        )


def test_machine_directory_rejects_contradictory_explicit_gate(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    repo = srcroot / "acme"
    write_package(
        repo,
        "specific.yaml",
        base_package(name="acme/specific", gate=["box-2"]),
        machine="box-1",
    )
    reg = _registry(srcroot, acme={"class": "worktree"})
    with pytest.raises(ManifestError, match="gate excludes its containing machine"):
        discover.discover(machine="box-1", registry=reg, projects=_projects("acme"))


def test_retired_github_layout_is_not_discovered(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    repo = srcroot / "acme"
    write_package(
        repo,
        "legacy.yaml",
        base_package(name="acme/legacy", gate=["*"]),
        retired=True,
    )
    reg = _registry(srcroot, acme={"class": "worktree"})
    found = discover.discover(machine="box-1", registry=reg, projects=_projects("acme"))
    assert all(not result.packages for result in found)


def test_canonical_root_ignores_retired_github_layout(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    repo = srcroot / "acme"
    write_package(
        repo,
        "legacy.yaml",
        base_package(name="acme/legacy", gate=["*"]),
        retired=True,
    )
    write_package(repo, "current.yaml", base_package(name="acme/current", gate=["*"]))
    reg = _registry(srcroot, acme={"class": "worktree"})
    found = discover.discover(machine="box-1", registry=reg, projects=_projects("acme"))
    assert [pkg.name for pkg in found[0].packages] == ["acme/current"]


def test_repo_legacy_root_is_fallback_when_canonical_root_absent(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    repo = srcroot / "acme"
    write_package(
        repo,
        "legacy.yaml",
        base_package(name="acme/legacy", gate=["*"]),
        repo_legacy=True,
    )
    reg = _registry(srcroot, acme={"class": "worktree"})
    found = discover.discover(machine="box-1", registry=reg, projects=_projects("acme"))
    assert [pkg.name for pkg in found[0].packages] == ["acme/legacy"]


def test_marketplace_overlay_replaces_base_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    srcroot = tmp_path / "Src"
    repo = srcroot / "acme"
    write_package(
        repo,
        "base.yaml",
        base_package(name="acme/shared", gate=["*"], manage={"copilot.settings": {"values": {"model": "base"}}}),
    )
    overlay = (
        repo
        / ".copilot-extensions"
        / "agent-machines"
        / "marketplaces"
        / "mp-test"
        / "all"
    )
    overlay.mkdir(parents=True, exist_ok=True)
    (overlay / "overlay.yaml").write_text(
        yaml.safe_dump(
            base_package(
                name="acme/shared",
                gate=["*"],
                manage={"copilot.settings": {"values": {"model": "overlay"}}},
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", '{"marketplaceId":"mp-test"}')
    packages = discover.packages_in_repo(repo, "acme", "box-1")
    assert [pkg.name for pkg in packages] == ["acme/shared"]
    assert packages[0].manage["copilot.settings"]["values"]["model"] == "overlay"


def test_flat_package_under_canonical_root_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "acme"
    path = repo / ".copilot-extensions" / "agent-machines" / "defaults.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("schema_version: 1\npackage: acme/defaults\n", encoding="utf-8")
    with pytest.raises(ManifestError, match="packages belong directly under all/"):
        discover.packages_in_repo(repo, "acme", "box-1")


def test_nested_package_under_all_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "acme"
    path = repo / ".copilot-extensions" / "agent-machines" / "all" / "nested" / "defaults.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("schema_version: 1\npackage: acme/defaults\n", encoding="utf-8")
    with pytest.raises(ManifestError, match="must be direct children"):
        discover.packages_in_repo(repo, "acme", "box-1")


def test_retired_github_layout_packages_are_not_loaded(tmp_path: Path) -> None:
    repo = tmp_path / "acme"
    write_package(
        repo,
        "one.yaml",
        base_package(name="acme/duplicate", gate=["*"]),
        retired=True,
    )
    write_package(
        repo,
        "two.yaml",
        base_package(name="acme/duplicate", gate=["*"]),
        retired=True,
    )
    assert discover.packages_in_repo(repo, "acme", "box-1") == []


def test_duplicate_package_names_across_scopes_fail(tmp_path: Path) -> None:
    repo = tmp_path / "acme"
    write_package(repo, "shared.yaml", base_package(name="acme/duplicate", gate=["*"]))
    write_package(
        repo,
        "specific.yaml",
        base_package(name="acme/duplicate", gate=["*"]),
        machine="box-1",
    )
    with pytest.raises(ManifestError, match="independent complete packages"):
        discover.packages_in_repo(repo, "acme", "box-1")


def test_discover_only_considers_adopted_projects(tmp_path: Path) -> None:
    # A repo carrying packages but NOT registered as a project is ignored.
    srcroot = tmp_path / "Src"
    repo = srcroot / "acme"
    write_package(repo, "defaults.yaml", base_package(gate=["*"]))
    reg = _registry(srcroot, acme={"class": "worktree"})
    assert discover.discover(machine="box-1", registry=reg, projects=_projects("other")) == []
    assert len(discover.discover(machine="box-1", registry=reg, projects=_projects("acme"))) == 1


def test_user_package_root_is_home_relative_no_repo_needed(tmp_path: Path) -> None:
    home_dir = tmp_path / "home"
    assert _REAL_USER_PACKAGE_ROOT(home_dir) == home_dir / ".agent-machines" / "config"


def test_discover_finds_no_user_scoped_packages_when_root_absent(tmp_path: Path) -> None:
    # The autouse `_isolated_user_scope` fixture already points
    # `user_package_root()` at a directory that does not exist.
    assert discover.discover(machine="box-1", registry={}, projects={}) == []


def test_discover_includes_user_scoped_packages_with_no_adopted_repo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    root = tmp_path / "user-scope"
    monkeypatch.setattr(discover, "user_package_root", lambda home_dir=None: root)
    (root / "all").mkdir(parents=True)
    (root / "all" / "self-update.yaml").write_text(
        yaml.safe_dump(base_package(name="user/self-update-defaults", gate=["*"])),
        encoding="utf-8",
    )

    # No registry, no projects -- no adopted repo of any kind -- yet the
    # user-scoped source still surfaces, unlike every repo-based source.
    found = discover.discover(machine="box-1", registry={}, projects={})
    assert len(found) == 1
    assert found[0].name == discover.USER_SCOPE_NAME
    assert found[0].enabled is True
    assert found[0].packages[0].name == "user/self-update-defaults"


def test_discover_gates_user_scoped_packages_like_any_other_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    root = tmp_path / "user-scope"
    monkeypatch.setattr(discover, "user_package_root", lambda home_dir=None: root)
    (root / "all").mkdir(parents=True)
    (root / "all" / "self-update.yaml").write_text(
        yaml.safe_dump(base_package(name="user/self-update-defaults", gate=["other-box"])),
        encoding="utf-8",
    )
    assert discover.discover(machine="box-1", registry={}, projects={}) == []


def test_discover_combines_adopted_repo_and_user_scoped_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "user-scope"
    monkeypatch.setattr(discover, "user_package_root", lambda home_dir=None: root)
    (root / "all").mkdir(parents=True)
    (root / "all" / "self-update.yaml").write_text(
        yaml.safe_dump(base_package(name="user/self-update-defaults", gate=["*"])),
        encoding="utf-8",
    )

    srcroot = tmp_path / "Src"
    repo = srcroot / "acme"
    write_package(repo, "defaults.yaml", base_package(gate=["*"]))
    reg = _registry(srcroot, acme={"class": "worktree"})

    found = discover.discover(machine="box-1", registry=reg, projects=_projects("acme"))
    assert {repo.name for repo in found} == {"acme", discover.USER_SCOPE_NAME}


def test_discover_grafts_bound_supplemental_repo(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    harness = srcroot / "harness"
    knowledge = srcroot / "knowledge"
    write_package(harness, "harness.yaml", base_package(name="harness/base", gate=["*"]))
    _mark_external_state(harness)
    write_package(
        knowledge,
        "knowledge.yaml",
        base_package(name="knowledge/preferences", gate=["*"]),
    )
    reg = _registry(
        srcroot,
        harness={"class": "worktree"},
        knowledge={"class": "worktree"},
    )
    projects = {
        "projects": {
            "harness": _bind_knowledge(tmp_path, "harness", "knowledge"),
        }
    }

    found = discover.discover(machine="box-1", registry=reg, projects=projects)

    assert [repo.name for repo in found] == ["harness", "knowledge"]
    assert [pkg.source_repo for repo in found for pkg in repo.packages] == [
        "harness",
        "knowledge",
    ]


def test_discover_grafts_bound_supplemental_repo_from_canonical_worktrees_config(
    tmp_path: Path,
) -> None:
    srcroot = tmp_path / "Src"
    harness = srcroot / "harness"
    knowledge = srcroot / "knowledge"
    write_package(harness, "harness.yaml", base_package(name="harness/base", gate=["*"]))
    config = harness / ".copilot-extensions" / "agent-worktrees" / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("stateless: true\n", encoding="utf-8")
    write_package(
        knowledge,
        "knowledge.yaml",
        base_package(name="knowledge/preferences", gate=["*"]),
    )
    reg = _registry(
        srcroot,
        harness={"class": "worktree"},
        knowledge={"class": "worktree"},
    )
    projects = {
        "projects": {
            "harness": _bind_knowledge(tmp_path, "harness", "knowledge"),
        }
    }

    found = discover.discover(machine="box-1", registry=reg, projects=projects)

    assert [repo.name for repo in found] == ["harness", "knowledge"]


def test_project_scope_resolves_only_direct_bound_supplement(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    harness = srcroot / "harness"
    knowledge = srcroot / "knowledge"
    _mark_external_state(harness)
    _mark_external_state(knowledge)
    reg = _registry(
        srcroot,
        harness={"class": "worktree"},
        knowledge={"class": "worktree"},
        archive={"class": "worktree"},
    )
    projects = {
        "projects": {
            "harness": _bind_knowledge(tmp_path, "harness", "knowledge"),
            "knowledge": _bind_knowledge(tmp_path, "knowledge", "archive"),
        }
    }

    selected = discover.project_scope_repos(
        "harness",
        harness,
        project_anchor=harness,
        registry=reg,
        projects=projects,
        global_config={},
    )

    assert selected is not None
    assert [candidate.name for candidate in selected] == ["harness", "knowledge"]
    assert selected[1].required_by == ("harness",)


def test_project_scope_returns_none_for_non_adopted_supplement(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    knowledge = srcroot / "knowledge"
    reg = _registry(
        srcroot,
        harness={"class": "worktree"},
        knowledge={"class": "worktree"},
    )

    selected = discover.project_scope_repos(
        "knowledge",
        knowledge,
        project_anchor=knowledge,
        registry=reg,
        projects={"projects": {"harness": {}}},
        global_config={},
    )

    assert selected is None


def test_project_scope_requires_canonical_supplement_registration(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    harness = srcroot / "harness"
    _mark_external_state(harness)
    reg = _registry(srcroot, harness={"class": "worktree"})
    projects = {
        "projects": {
            "harness": _bind_knowledge(tmp_path, "harness", "knowledge"),
        }
    }

    with pytest.raises(ManifestError, match=r"no canonical repos\.yaml entry"):
        discover.project_scope_repos(
            "harness",
            harness,
            project_anchor=harness,
            registry=reg,
            projects=projects,
            global_config={},
        )


def test_project_scope_for_normal_adopted_project_is_repo_only(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    project = srcroot / "project"
    project.mkdir(parents=True)
    reg = _registry(srcroot, project={"class": "worktree"})
    projects: dict[str, Any] = {"projects": {"project": {}}}

    selected = discover.project_scope_repos(
        "project",
        project,
        project_anchor=project,
        registry=reg,
        projects=projects,
        global_config={},
    )

    assert selected == [discover.RepoCandidate(name="project", path=project)]


def test_project_scope_rejects_same_named_unregistered_clone(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    registered = srcroot / "project"
    clone = tmp_path / "other" / "project"
    registered.mkdir(parents=True)
    clone.mkdir(parents=True)
    reg = _registry(srcroot, project={"class": "worktree"})
    projects: dict[str, Any] = {"projects": {"project": {}}}

    selected = discover.project_scope_repos(
        "project",
        clone,
        project_anchor=clone,
        registry=reg,
        projects=projects,
        global_config={},
    )

    assert selected is None


def test_bound_supplemental_repo_is_deduplicated_when_adopted(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    harness = srcroot / "harness"
    knowledge = srcroot / "knowledge"
    write_package(harness, "harness.yaml", base_package(name="harness/base", gate=["*"]))
    _mark_external_state(harness)
    write_package(
        knowledge,
        "knowledge.yaml",
        base_package(name="knowledge/preferences", gate=["*"]),
    )
    reg = _registry(
        srcroot,
        harness={"class": "worktree"},
        knowledge={"class": "worktree"},
    )
    projects = {
        "projects": {
            "harness": _bind_knowledge(tmp_path, "harness", "knowledge"),
            "KNOWLEDGE": {"config_dir": str(tmp_path / ".knowledge")},
        }
    }

    found = discover.discover(machine="box-1", registry=reg, projects=projects)

    assert [repo.name for repo in found] == ["harness", "knowledge"]


def test_normal_project_ignores_inactive_knowledge_pointer(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    project = srcroot / "project"
    write_package(project, "project.yaml", base_package(name="project/base", gate=["*"]))
    reg = _registry(srcroot, project={"class": "worktree"})
    projects = {
        "projects": {
            "project": _bind_knowledge(tmp_path, "project", "missing"),
        }
    }

    found = discover.discover(machine="box-1", registry=reg, projects=projects)

    assert [repo.name for repo in found] == ["project"]


def test_stateless_project_uses_global_knowledge_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    global_config = tmp_path / ".agent-worktrees" / "config.yaml"
    global_config.parent.mkdir()
    global_config.write_text("knowledge_repo: knowledge\n", encoding="utf-8")
    srcroot = tmp_path / "Src"
    harness = srcroot / "harness"
    knowledge = srcroot / "knowledge"
    write_package(harness, "harness.yaml", base_package(name="harness/base", gate=["*"]))
    _mark_external_state(harness)
    write_package(
        knowledge,
        "knowledge.yaml",
        base_package(name="knowledge/preferences", gate=["*"]),
    )
    reg = _registry(
        srcroot,
        harness={"class": "worktree"},
        knowledge={"class": "worktree"},
    )
    projects = {"projects": {"harness": {"config_dir": str(tmp_path / ".harness")}}}

    found = discover.discover(machine="box-1", registry=reg, projects=projects)

    assert [repo.name for repo in found] == ["harness", "knowledge"]


def test_bound_supplemental_repo_requires_canonical_registration(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    harness = srcroot / "harness"
    write_package(harness, "harness.yaml", base_package(name="harness/base", gate=["*"]))
    _mark_external_state(harness)
    reg = _registry(srcroot, harness={"class": "worktree"})
    projects = {
        "projects": {
            "harness": _bind_knowledge(tmp_path, "harness", "knowledge"),
        }
    }

    with pytest.raises(ManifestError, match=r"no canonical repos\.yaml entry"):
        discover.discover(machine="box-1", registry=reg, projects=projects)


def test_bound_supplemental_repo_unavailable_fails_loudly(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    harness = srcroot / "harness"
    write_package(harness, "harness.yaml", base_package(name="harness/base", gate=["*"]))
    _mark_external_state(harness)
    reg = _registry(
        srcroot,
        harness={"class": "worktree"},
        knowledge={"class": "worktree"},
    )
    projects = {
        "projects": {
            "harness": _bind_knowledge(tmp_path, "harness", "knowledge"),
        }
    }

    with pytest.raises(ManifestError, match="required by harness is unavailable"):
        discover.discover(machine="box-1", registry=reg, projects=projects)


def test_grafted_packages_participate_in_cross_repo_conflict_validation(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    harness = srcroot / "harness"
    knowledge = srcroot / "knowledge"
    write_package(harness, "harness.yaml", base_package(name="harness/base", gate=["*"]))
    _mark_external_state(harness)
    conflicting = base_package(name="knowledge/preferences", gate=["*"])
    conflicting["manage"]["copilot.settings"]["values"]["model"] = "other"
    write_package(knowledge, "knowledge.yaml", conflicting)
    reg = _registry(
        srcroot,
        harness={"class": "worktree"},
        knowledge={"class": "worktree"},
    )
    projects = {
        "projects": {
            "harness": _bind_knowledge(tmp_path, "harness", "knowledge"),
        }
    }

    packages = [
        pkg
        for repo in discover.discover(machine="box-1", registry=reg, projects=projects)
        for pkg in repo.packages
    ]
    findings = validator.validate(reconcile.resolve_union(packages, "box-1"), "box-1")

    assert any(finding.level == "error" for finding in findings)


def test_discover_uses_explicit_path_key(tmp_path: Path) -> None:
    repo = tmp_path / "elsewhere" / "acme"
    write_package(repo, "d.yaml", base_package(gate=["*"]))
    reg = {"repos": {"acme": {"class": "worktree", "windows": str(repo),
           "linux": str(repo), "wsl": str(repo)}}}
    found = discover.discover(machine="box-1", registry=reg, projects=_projects("acme"))
    assert len(found) == 1
    assert found[0].path == repo


def test_resolve_repo_path_expands_tilde(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A ~-shorthand path in repos.yaml must be expanded, else is_dir() is False
    # in discover() and the repo is silently skipped.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    resolved = discover.resolve_repo_path(
        "acme", {"wsl": "~/src/acme"}, {}, "wsl")
    assert resolved == tmp_path / "src" / "acme"
    # srcroot fallback expands too.
    resolved_root = discover.resolve_repo_path(
        "acme", {}, {"wsl": "~/src"}, "wsl")
    assert resolved_root == tmp_path / "src" / "acme"


def test_discover_expands_tilde_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # End-to-end: a registry entry using ~ still discovers the repo's packages.
    # Pin the platform so the test is deterministic on any runner (the wsl key
    # is only consulted when current_platform() == "wsl").
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(discover, "current_platform", lambda: "wsl")
    repo = tmp_path / "src" / "acme"
    write_package(repo, "d.yaml", base_package(gate=["*"]))
    reg = {"repos": {"acme": {"class": "worktree", "wsl": "~/src/acme"}}}
    found = discover.discover(machine="box-1", registry=reg, projects=_projects("acme"))
    assert len(found) == 1
    assert found[0].path == repo


def test_discover_missing_registry_degrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No projects.yaml -> empty read -> empty set (a la carte independence).
    monkeypatch.setattr(discover, "read_projects", lambda path=None: {})
    monkeypatch.setattr(discover, "read_registry", lambda path=None: {})
    assert discover.discover(machine="box-1") == []


@pytest.mark.parametrize(
    ("registry", "projects"),
    [
        ([], _projects("acme")),
        (_registry("C:/src"), []),
        ({"repos": [], "srcroot": []}, _projects("acme")),
        (_registry("C:/src"), {"projects": []}),
    ],
)
def test_discover_malformed_registry_shapes_degrade(registry: Any, projects: Any) -> None:
    assert discover.discover(
        machine="box-1",
        registry=registry,
        projects=projects,
    ) == []


def test_require_enable_filters_unenabled(tmp_path: Path) -> None:
    srcroot = tmp_path / "Src"
    repo = srcroot / "acme"
    write_package(repo, "d.yaml", base_package(gate=["*"]))
    # no enable_plugin() call
    reg = _registry(srcroot, acme={"class": "worktree"})
    kw: dict[str, Any] = {"machine": "box-1", "registry": reg, "projects": _projects("acme")}
    assert discover.discover(require_enable=True, **kw) == []
    assert len(discover.discover(**kw)) == 1
