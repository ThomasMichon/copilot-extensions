from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
from types import ModuleType
from typing import Any

import pytest
from agent_procutil import no_window_kwargs
from configuration_context import RepositoryContextRequired
from configuration_layers import ConfigurationError

from agent_machines import __main__ as cli
from agent_machines import cli_fleet_update, configuration
from agent_machines.manifest import ManifestError, RequirementPackage

from ._helpers import base_package, write_package


def _args(*, repo: str | None = None, all_projects: bool = False) -> argparse.Namespace:
    return argparse.Namespace(repo=repo, all_projects=all_projects)


def test_reconcile_defaults_to_cwd_repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    package = RequirementPackage(name="example", schema_version=4, manage={})
    monkeypatch.setattr(
        cli._layout,
        "resolve_cwd_repo",
        lambda: ("current", tmp_path, tmp_path),
    )
    monkeypatch.setattr(
        cli._discover,
        "project_scope_repos",
        lambda name, path, **kwargs: None,
    )
    monkeypatch.setattr(
        cli._discover,
        "packages_in_repo",
        lambda path, name, machine, **kwargs: [package],
    )
    monkeypatch.setattr(
        cli,
        "_collect_all_packages",
        lambda machine: pytest.fail("default scope must not collect the machine union"),
    )

    packages, scope = cli._collect_reconcile_packages(_args(), "box")

    assert packages == [package]
    assert scope == "repo:current"


def test_reconcile_defaults_to_adopted_project_plus_supplement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    current = tmp_path / "current"
    supplement = tmp_path / "supplement"
    current.mkdir()
    supplement.mkdir()
    current_package = RequirementPackage(name="current", schema_version=4, manage={})
    supplemental_package = RequirementPackage(name="supplement", schema_version=4, manage={})
    calls = []
    monkeypatch.setattr(
        cli._layout,
        "resolve_cwd_repo",
        lambda: ("current", current, tmp_path / "anchor"),
    )
    monkeypatch.setattr(
        cli._discover,
        "project_scope_repos",
        lambda name, path, **kwargs: [
            cli._discover.RepoCandidate(name=name, path=path),
            cli._discover.RepoCandidate(
                name="supplement",
                path=supplement,
                required_by=("current",),
            ),
        ],
    )

    def packages_in_repo(
        path: Path, name: str, machine: str, **kwargs: Any,
    ) -> list[RequirementPackage]:
        calls.append((path, name, kwargs["source_anchor"]))
        return [current_package if name == "current" else supplemental_package]

    monkeypatch.setattr(cli._discover, "packages_in_repo", packages_in_repo)
    monkeypatch.setattr(
        cli,
        "_collect_all_packages",
        lambda machine: pytest.fail("project scope must not collect unrelated projects"),
    )

    packages, scope = cli._collect_reconcile_packages(_args(), "box")

    assert packages == [current_package, supplemental_package]
    assert scope == "project:current"
    assert calls == [
        (current, "current", tmp_path / "anchor"),
        (supplement, "supplement", supplement),
    ]


def test_reconcile_unavailable_supplement_names_exact_repo_escape(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    current = tmp_path / "current"
    current.mkdir()
    missing = tmp_path / "missing"
    monkeypatch.setattr(
        cli._layout,
        "resolve_cwd_repo",
        lambda: ("current", current, current),
    )
    monkeypatch.setattr(
        cli._discover,
        "project_scope_repos",
        lambda name, path, **kwargs: [
            cli._discover.RepoCandidate(name=name, path=path),
            cli._discover.RepoCandidate(
                name="supplement",
                path=missing,
                required_by=("current",),
            ),
        ],
    )

    with pytest.raises(ManifestError, match=r"pass --repo .*current"):
        cli._collect_reconcile_packages(_args(), "box")


def test_reconcile_all_projects_is_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    package = RequirementPackage(name="example", schema_version=4, manage={})
    monkeypatch.setattr(
        cli,
        "_collect_all_packages",
        lambda machine, accepted_machines=None: [package],
    )

    packages, scope = cli._collect_reconcile_packages(
        _args(all_projects=True),
        "box",
    )

    assert packages == [package]
    assert scope == "all-projects"


def _raise_not_git_repository() -> None:
    raise cli._layout.NotGitRepositoryError("not inside a Git repository")


@pytest.mark.parametrize("all_projects", [False, True])
def test_reconcile_machine_union_succeeds_without_cwd_repository_context(
    monkeypatch: pytest.MonkeyPatch, all_projects: bool,
) -> None:
    package = RequirementPackage(name="example", schema_version=4, manage={})
    accepted_machines = ("box", "box-alias")

    def collect(machine: str, accepted: tuple[str, ...]) -> list[RequirementPackage]:
        assert machine == "box"
        assert accepted == accepted_machines
        return [package]

    monkeypatch.setattr(cli._layout, "resolve_cwd_repo", _raise_not_git_repository)
    monkeypatch.setattr(cli, "_collect_all_packages", collect)
    monkeypatch.setattr(
        configuration,
        "owner_report",
        lambda _root: (_ for _ in ()).throw(RepositoryContextRequired()),
    )

    packages, scope = cli._collect_reconcile_packages(
        _args(all_projects=all_projects), "box", accepted_machines,
    )

    assert packages == [package]
    assert packages[0].ordinary_defaults is None
    assert scope == "all-projects"


@pytest.mark.parametrize("all_projects", [False, True])
def test_reconcile_machine_union_still_fails_closed_on_other_configuration_errors(
    monkeypatch: pytest.MonkeyPatch, all_projects: bool,
) -> None:
    package = RequirementPackage(name="example", schema_version=4, manage={})
    monkeypatch.setattr(cli._layout, "resolve_cwd_repo", _raise_not_git_repository)
    monkeypatch.setattr(
        cli,
        "_collect_all_packages",
        lambda machine, accepted_machines=None: [package],
    )
    monkeypatch.setattr(
        configuration,
        "owner_report",
        lambda _root: (_ for _ in ()).throw(ConfigurationError("owner refused context")),
    )

    with pytest.raises(ConfigurationError, match="owner refused context"):
        cli._collect_reconcile_packages(_args(all_projects=all_projects), "box")


def test_reconcile_does_not_fall_back_when_git_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raise_git_unavailable() -> None:
        raise cli._layout.GitUnavailableError("git is required to infer repository scope")

    monkeypatch.setattr(cli._layout, "resolve_cwd_repo", raise_git_unavailable)
    monkeypatch.setattr(
        cli, "_collect_all_packages",
        lambda *args: pytest.fail("missing Git must not select the machine union"),
    )

    with pytest.raises(cli._layout.GitUnavailableError, match="git is required"):
        cli._collect_reconcile_packages(_args(), "box")


def test_restore_refuses_implicit_machine_union_after_git_probe_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    git = shutil.which("git")
    assert git is not None
    subprocess.run(
        [git, "init", "--quiet", str(tmp_path)],
        capture_output=True, check=True, timeout=10, **no_window_kwargs(),
    )
    run = subprocess.run
    detail = "fatal: detected dubious ownership in repository"

    def probe(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args == [git, "-C", str(tmp_path.resolve()), "rev-parse", "--show-toplevel"]:
            return subprocess.CompletedProcess(args, 128, "", f"{detail}\n")
        return run(args, **kwargs)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(subprocess, "run", probe)
    monkeypatch.setattr(cli._discover, "candidate_repos", lambda: [])
    monkeypatch.setattr(
        cli, "_collect_all_packages",
        lambda *args: pytest.fail("a Git probe failure must not select the machine union"),
    )

    with pytest.raises(cli._layout.GitProbeError, match=detail):
        cli._collect_reconcile_packages(_args(), "box")

    assert cli.main(["restore", "--dry-run", "--machine", "fixture"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert detail in captured.err


@pytest.mark.parametrize("conflict", [False, True], ids=["compatible", "conflict"])
def test_reconcile_cli_uses_machine_union_outside_git(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    conflict: bool,
) -> None:
    repos = ("first", "second")
    for name in repos:
        repo = tmp_path / name
        subprocess.run(
            ["git", "init", "--quiet", str(repo)],
            capture_output=True, check=True, timeout=10, **no_window_kwargs(),
        )
        model = "other" if conflict and name == "second" else "example"
        write_package(repo, "settings.yaml", base_package(
            name=f"{name}/settings", schema_version=4, gate=["fixture"],
            manage={"copilot.settings": {"disposition": "enforce", "values": {"model": model}}},
        ))

    registry_dir = tmp_path / "registry"
    registry_dir.mkdir()
    platform = cli._discover.current_platform()
    registry = {"repos": {name: {platform: str(tmp_path / name)} for name in repos}}
    (registry_dir / "repos.yaml").write_text(json.dumps(registry), encoding="utf-8")
    (registry_dir / "projects.yaml").write_text(
        json.dumps({"projects": {name: {} for name in repos}}), encoding="utf-8",
    )
    monkeypatch.setattr(cli._discover, "_registry_dir", lambda _home: registry_dir)
    monkeypatch.setattr(
        cli._discover, "user_package_root", lambda _home=None: tmp_path / "user-packages",
    )
    monkeypatch.setattr(
        configuration, "owner_report",
        lambda _root: (_ for _ in ()).throw(RepositoryContextRequired()),
    )
    cwd = tmp_path / "outside"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "copilot"))

    options = ["--json", "--machine", "fixture"]
    expected_names = ["first/settings", "second/settings"]
    if not conflict:
        assert cli.main(["plan", *options]) == 0
        plan = json.loads(capsys.readouterr().out)
        assert plan["scope"] == "all-projects"
        assert plan["packages"] == expected_names

    expected_exit = 1 if conflict else 0
    assert cli.main(["validate", *options]) == expected_exit
    findings = json.loads(capsys.readouterr().out)
    assert cli.main(["restore", "--dry-run", *options]) == expected_exit
    restored = capsys.readouterr()

    if conflict:
        assert any(finding["code"] == "enforce-conflict" for finding in findings)
        assert "restore refused: validator reported errors" in restored.err
        assert "enforce-conflict" in restored.err
    else:
        assert findings == []
        restore = json.loads(restored.out)
        assert restore["scope"] == "all-projects"
        assert restore["plan"]["packages"] == expected_names


def test_reconcile_explicit_repo_queries_owner_report_for_selected_repo_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    seen_roots: list[Path] = []
    package = RequirementPackage(name="example", schema_version=4, manage={})
    monkeypatch.setattr(
        cli._discover,
        "resolve_registered_repo",
        lambda _name: ("canonical", tmp_path),
    )
    monkeypatch.setattr(
        cli._discover,
        "packages_in_repo",
        lambda path, name, machine, **kwargs: [package],
    )
    def _record_owner_report(root: Path) -> None:
        seen_roots.append(root)

    monkeypatch.setattr(configuration, "owner_report", _record_owner_report)

    packages, scope = cli._collect_reconcile_packages(_args(repo="canonical"), "box")

    assert packages == [package]
    assert scope == "repo:canonical"
    assert seen_roots == [tmp_path]


def test_reconcile_standalone_repo_succeeds_when_owner_reports_no_adopted_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    package = RequirementPackage(name="example", schema_version=4, manage={})
    monkeypatch.setattr(cli._layout, "resolve_cwd_repo", lambda: ("current", tmp_path, tmp_path))
    monkeypatch.setattr(cli._discover, "project_scope_repos", lambda *a, **k: None)
    monkeypatch.setattr(cli._discover, "packages_in_repo", lambda *a, **k: [package])
    monkeypatch.setattr(
        configuration,
        "owner_report",
        lambda _root: (_ for _ in ()).throw(RepositoryContextRequired()),
    )

    packages, scope = cli._collect_reconcile_packages(_args(), "box")

    assert packages == [package]
    assert packages[0].ordinary_defaults is None
    assert scope == "repo:current"


def test_reconcile_accepts_registered_repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    package = RequirementPackage(name="example", schema_version=4, manage={})
    monkeypatch.setattr(
        cli._discover,
        "project_scope_repos",
        lambda name, path, **kwargs: pytest.fail("explicit --repo must remain exact"),
    )
    monkeypatch.setattr(
        cli._discover,
        "resolve_registered_repo",
        lambda name: ("canonical", tmp_path),
    )
    monkeypatch.setattr(
        cli._discover,
        "packages_in_repo",
        lambda path, name, machine, **kwargs: [package],
    )

    packages, scope = cli._collect_reconcile_packages(
        _args(repo="CANONICAL"),
        "box",
    )

    assert packages == [package]
    assert scope == "repo:canonical"


def test_reconcile_accepts_explicit_repo_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    package = RequirementPackage(name="example", schema_version=4, manage={})
    monkeypatch.setattr(cli._discover, "resolve_registered_repo", lambda name: None)
    monkeypatch.setattr(
        cli._layout,
        "resolve_cwd_repo",
        lambda path: ("canonical", path.resolve(), path.resolve()),
    )
    monkeypatch.setattr(
        cli._discover,
        "packages_in_repo",
        lambda path, name, machine, **kwargs: [package],
    )

    packages, scope = cli._collect_reconcile_packages(
        _args(repo=str(tmp_path)),
        "box",
    )

    assert packages == [package]
    assert scope == "repo:canonical"


def test_reconcile_unknown_repo_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli._discover, "resolve_registered_repo", lambda name: None)

    with pytest.raises(ManifestError, match="neither a directory nor a registered repo"):
        cli._collect_reconcile_packages(_args(repo="missing"), "box")


def test_reconcile_explicit_non_git_directory_is_specific(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(cli._discover, "resolve_registered_repo", lambda name: None)
    monkeypatch.setattr(
        cli._layout,
        "resolve_cwd_repo",
        lambda path: (_ for _ in ()).throw(
            cli._layout.NotGitRepositoryError(
                f"{path} is not inside a Git repository"
            )
        ),
    )

    with pytest.raises(ManifestError, match=r"repo path .* is not a Git repository"):
        cli._collect_reconcile_packages(_args(repo=str(tmp_path)), "box")


def test_scope_flags_are_mutually_exclusive() -> None:
    with pytest.raises(SystemExit):
        cli.main(["plan", "--repo", "one", "--all-projects"])


def test_explicit_repo_identity_does_not_validate_unrelated_projects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        cli._discover,
        "candidate_repos",
        lambda: pytest.fail("explicit repo must not scan unrelated projects"),
    )
    monkeypatch.setattr(
        cli._discover,
        "resolve_registered_repo",
        lambda _selector: None,
    )
    args = argparse.Namespace(repo=str(tmp_path), machine="fixture")

    identity = cli._resolve_machine_identity(args)

    assert identity.canonical == "fixture"


@pytest.mark.parametrize("entrypoint", [cli, cli_fleet_update])
@pytest.mark.parametrize("explicit_path", [False, True])
def test_machine_identity_uses_registered_anchor_not_worktree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    entrypoint: ModuleType, explicit_path: bool,
) -> None:
    anchor = tmp_path / "anchor"
    worktree = tmp_path / "worktree"
    for root, platform_name in ((anchor, "linux"), (worktree, "windows")):
        topology = root / ".agent-worktrees" / "machines.yaml"
        topology.parent.mkdir(parents=True)
        topology.write_text(
            f"machines:\n  fixture:\n    execution_platform: {platform_name}\n",
            encoding="utf-8",
        )
    monkeypatch.setattr(
        entrypoint._discover,
        "candidate_repos",
        lambda: [entrypoint._discover.RepoCandidate(name="current", path=anchor)],
    )
    monkeypatch.setattr(
        entrypoint._discover, "resolve_registered_repo", lambda _selector: None
    )
    monkeypatch.setattr(
        entrypoint._layout,
        "resolve_cwd_repo",
        lambda path=None: ("current", worktree, anchor),
    )
    args = argparse.Namespace(
        repo=str(worktree) if explicit_path else None, machine="fixture"
    )

    identity = entrypoint._resolve_machine_identity(args)

    assert identity.canonical == "fixture"
    assert identity.execution_platform == "linux"
    assert identity.topology_path == anchor / ".agent-worktrees" / "machines.yaml"


@pytest.mark.parametrize("entrypoint", [cli, cli_fleet_update])
def test_machine_identity_uses_registered_topology_when_cwd_probe_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, entrypoint: ModuleType,
) -> None:
    topology = tmp_path / "machines.yaml"
    topology.write_text(
        "machines:\n  fixture:\n    execution_platform: linux\n", encoding="utf-8"
    )

    def fail_probe() -> None:
        raise cli._layout.GitProbeError("Git probe timed out")

    monkeypatch.setattr(
        entrypoint._discover, "candidate_repos",
        lambda: [entrypoint._discover.RepoCandidate(name="registered", path=tmp_path)],
    )
    monkeypatch.setattr(entrypoint._layout, "resolve_cwd_repo", fail_probe)

    identity = entrypoint._resolve_machine_identity(
        argparse.Namespace(repo=None, machine="fixture")
    )

    assert identity.topology_path == topology


@pytest.mark.parametrize("entrypoint", [cli, cli_fleet_update])
def test_machine_identity_preserves_standalone_topology(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, entrypoint: ModuleType,
) -> None:
    topology = tmp_path / "machines.yaml"
    topology.write_text(
        "machines:\n  fixture:\n    execution_platform: linux\n", encoding="utf-8"
    )
    monkeypatch.setattr(entrypoint._discover, "candidate_repos", lambda: [])
    monkeypatch.setattr(
        entrypoint._layout,
        "resolve_cwd_repo",
        lambda: ("standalone", tmp_path, tmp_path),
    )

    identity = entrypoint._resolve_machine_identity(
        argparse.Namespace(repo=None, machine="fixture")
    )

    assert identity.execution_platform == "linux"
    assert identity.topology_path == topology


@pytest.mark.parametrize("entrypoint", [cli, cli_fleet_update])
def test_machine_identity_retains_cross_anchor_conflict_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, entrypoint: ModuleType,
) -> None:
    anchors = [tmp_path / "first", tmp_path / "second"]
    for root, platform_name in zip(anchors, ("linux", "windows")):
        root.mkdir()
        (root / "machines.yaml").write_text(
            f"machines:\n  fixture:\n    execution_platform: {platform_name}\n",
            encoding="utf-8",
        )
    monkeypatch.setattr(
        entrypoint._discover,
        "candidate_repos",
        lambda: [
            entrypoint._discover.RepoCandidate(name=root.name, path=root)
            for root in anchors
        ],
    )
    monkeypatch.setattr(
        entrypoint._layout,
        "resolve_cwd_repo",
        lambda: ("first", anchors[0], anchors[0]),
    )

    with pytest.raises(ManifestError, match="conflicting topology declarations"):
        entrypoint._resolve_machine_identity(argparse.Namespace(repo=None, machine="fixture"))


def test_validate_json_preserves_findings_array(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        cli,
        "_collect_reconcile_packages",
        lambda args, machine, accepted_machines=None: ([], "repo:current"),
    )
    monkeypatch.setattr(
        cli._reconcile,
        "resolve_union",
        lambda packages, machine, accepted_machines=None: [],
    )
    monkeypatch.setattr(cli._validator, "validate", lambda resolved, machine: [])

    rc = cli.main(["validate", "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert payload == []


def test_validate_human_reports_scope_with_findings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    finding = type(
        "Finding",
        (),
        {"level": "advisory", "code": "example", "message": "detail"},
    )()
    monkeypatch.setattr(
        cli,
        "_collect_reconcile_packages",
        lambda args, machine, accepted_machines=None: ([], "repo:current"),
    )
    monkeypatch.setattr(
        cli._reconcile,
        "resolve_union",
        lambda packages, machine, accepted_machines=None: [],
    )
    monkeypatch.setattr(
        cli._validator,
        "validate",
        lambda resolved, machine: [finding],
    )
    monkeypatch.setattr(cli._validator, "has_errors", lambda findings: False)

    rc = cli.main(["validate"])
    output = capsys.readouterr().out

    assert rc == 0
    assert "validator [repo:current]" in output
    assert "[advisory] example: detail" in output
