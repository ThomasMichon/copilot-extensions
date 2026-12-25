"""Adopter-commit admission prepares another repository's declared applications."""
from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import local_install_source as local
from artifact_source_build import PromotionArtifactError
import prepare_runtime_source as preparation
import pytest

REF = "refs/remotes/origin/main"
_IDENTITY = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false")


@dataclass(frozen=True)
class Adopter:
    repository: Path
    merged: str
    tip: str
    unmerged: str


def _git(directory: Path, *arguments: str) -> str:
    return preparation._git(directory, *_IDENTITY, *arguments)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def adopter(tmp_path: Path) -> Adopter:
    repository = tmp_path / "adopter"
    repository.mkdir()
    _git(repository, "init", "--quiet")
    _write(
        repository / "pyproject.toml",
        '[tool.copilot-extensions.python-projects]\ndemo-tool = "apps/demo-tool"\n',
    )
    _write(
        repository / "apps/demo-tool/pyproject.toml",
        '[project]\nname = "demo-tool"\nversion = "1.0.0"\nrequires-python = ">=3.10"\n'
        '[project.scripts]\ndemo-tool = "demo_tool:main"\n',
    )
    _write(repository / "apps/demo-tool/src/demo_tool/__init__.py", "def main() -> None:\n    print('demo')\n")
    _write(repository / "plugins/undeclared/pyproject.toml", '[project]\nname = "undeclared"\nversion = "1.0"\n')
    # Configuration-only manifests are not projects; adopter inventory must never parse them.
    _write(repository / "plugins/lint-config/pyproject.toml", "[tool.ruff]\nline-length = 100\n")
    _write(repository / "tools/checks/pyproject.toml", "[tool.pytest.ini_options]\naddopts = '-q'\n")
    _git(repository, "add", ".")
    _git(repository, "commit", "--quiet", "-m", "Adopter application")
    merged = _git(repository, "rev-parse", "HEAD")
    _write(repository / "NOTES.md", "later\n")
    _git(repository, "add", ".")
    _git(repository, "commit", "--quiet", "-m", "Later adopter change")
    tip = _git(repository, "rev-parse", "HEAD")
    _git(repository, "update-ref", REF, tip)
    unmerged = _git(repository, "commit-tree", f"{merged}^{{tree}}", "-p", tip, "-m", "Unfetched")
    return Adopter(repository, merged, tip, unmerged)


def _tree(adopter: Adopter) -> str:
    return _git(adopter.repository, "rev-parse", f"{adopter.merged}^{{tree}}")


def test_linked_worktree_with_local_edits_admits_a_merged_commit(adopter: Adopter, tmp_path: Path) -> None:
    linked = tmp_path / "linked"
    _git(adopter.repository, "worktree", "add", "--quiet", "--detach", str(linked), adopter.merged)
    (linked / "pyproject.toml").write_text("dirty\n", encoding="utf-8")
    (linked / "untracked.txt").write_text("untracked\n", encoding="utf-8")
    expected = (adopter.tip, _tree(adopter))
    assert preparation.admit_adopter(linked, adopter.merged, REF) == expected
    assert preparation.admit_adopter(linked, adopter.merged, REF, deadline=time.monotonic() + 30) == expected


def test_bare_repository_admits_a_merged_commit(adopter: Adopter, tmp_path: Path) -> None:
    bare = tmp_path / "bare.git"
    _git(tmp_path, "clone", "--quiet", "--bare", str(adopter.repository), str(bare))
    _git(bare, "update-ref", REF, adopter.tip)
    assert preparation.admit_adopter(bare, adopter.merged, REF) == (adopter.tip, _tree(adopter))
    assert preparation.admit_adopter(bare, adopter.tip, REF)[0] == adopter.tip


@pytest.mark.parametrize("case", ["short", "unmerged", "missing-object", "subdirectory"])
def test_admission_refuses_inexact_or_unmerged_selection(adopter: Adopter, case: str) -> None:
    source, commit = adopter.repository, adopter.merged
    if case == "short":
        commit = commit[:12]
    elif case == "unmerged":
        commit = adopter.unmerged
    elif case == "missing-object":
        commit = "0" * len(commit)
    else:
        source = adopter.repository / "apps"
    with pytest.raises(preparation.SourcePreparationError):
        preparation.admit_adopter(source, commit, REF)


@pytest.mark.parametrize("ref", [
    "refs/heads/main", "origin/main", "refs/remotes/origin", "refs/remotes/origin/HEAD",
    "refs/remotes/origin/../main", "refs/remotes/origin/ma..in", "refs/remotes/--upload-pack=x/main",
    "refs/remotes/origin/main.lock", "refs/remotes/origin/ma in", "refs/remotes/origin/ma*",
    "refs/remotes/origin/main/", "refs/remotes//main", "-c", "refs/remotes/origin/absent",
])
def test_admission_refuses_ref_grammar_and_absent_refs(adopter: Adopter, ref: str) -> None:
    with pytest.raises(preparation.SourcePreparationError):
        preparation.admit_adopter(adopter.repository, adopter.merged, ref)


def test_admission_refuses_a_symbolic_remote_tracking_ref(adopter: Adopter) -> None:
    _git(adopter.repository, "symbolic-ref", "refs/remotes/origin/alias", REF)
    with pytest.raises(preparation.SourcePreparationError, match="symbolic"):
        preparation.admit_adopter(adopter.repository, adopter.merged, "refs/remotes/origin/alias")


@dataclass
class _Stubs:
    records: list[dict[str, Any]]
    projects: list[tuple[str, ...]]
    versions: list[dict[str, str]]


def _stub_construction(
    monkeypatch: pytest.MonkeyPatch, *, move: tuple[Path, str] | None = None,
) -> _Stubs:
    stubs = _Stubs([], [], [])

    def reused(_built: Path, record: dict[str, Any], *_args: object, **_options: object) -> None:
        stubs.records.append(dict(record))
        return None

    @contextmanager
    def built(
        output: Path, record: dict[str, Any], *, projects: tuple[str, ...], **_options: object,
    ) -> Iterator[tuple[dict[str, Any], None]]:
        stubs.projects.append(projects)
        roster, _selected, _payloads, identities = local._source_projects(output / "source", record, projects)
        stubs.versions.append({key: roster[key] for key in identities})
        yield record, None

    def profiles(
        _built: Path, _record: dict[str, Any], output: Path, components: tuple[str, ...],
        *_args: object, **_options: object,
    ) -> dict[str, str]:
        if move is not None:
            _git(move[0], "update-ref", REF, move[1])
        snapshots = {}
        for name in components:
            snapshot = output / "profiles" / name / "snapshot"
            snapshot.mkdir(parents=True)
            (snapshot / "marker").write_text(name, encoding="utf-8")
            snapshots[name] = str(snapshot)
        return snapshots

    monkeypatch.setattr(local, "_reused_applications", reused)
    monkeypatch.setattr(local, "_built_projects", built)
    monkeypatch.setattr(local, "_prepare_profiles", profiles)
    return stubs


def test_adopter_mode_composes_the_exact_commit_without_main_seed(
    adopter: Adopter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stubs = _stub_construction(monkeypatch)
    monkeypatch.setattr(preparation, "_admit", lambda *a, **k: pytest.fail("suite admission used"))
    output = tmp_path / "prepared" / "attempt"
    output.parent.mkdir()
    snapshots = local.prepare_applications(
        adopter.repository, adopter.merged, None, output, components=("demo-tool",),
        uv="unused-uv", deadline=time.monotonic() + 120, adopter_ref=REF,
    )
    assert list(snapshots) == ["demo-tool"]
    assert Path(snapshots["demo-tool"]).samefile(output / "profiles" / "demo-tool" / "snapshot")
    [record] = stubs.records
    assert record["kind"] == "source" and record["main_head"] is None and "composition" not in record
    assert (record["source_commit"], record["source_tree"]) == (adopter.merged, _tree(adopter))
    assert stubs.projects == [("demo-tool",)] and stubs.versions == [{"demo-tool": "1.0.0"}]
    source = output / "inputs" / "source"
    assert (source / "apps/demo-tool/src/demo_tool/__init__.py").is_file()
    assert not (source / "NOTES.md").exists()
    completion = json.loads((output / "applications.json").read_text(encoding="utf-8"))
    assert completion["snapshots"] == snapshots


def _prepared_adopter(
    adopter: Adopter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, dict[str, Any], _Stubs]:
    stubs = _stub_construction(monkeypatch)
    output = tmp_path / "attempt"
    local.prepare_applications(
        adopter.repository, adopter.merged, None, output, components=("demo-tool",),
        uv="unused-uv", deadline=time.monotonic() + 120, adopter_ref=REF,
    )
    [record] = stubs.records
    return output / "inputs", record, stubs


def test_adopter_construction_ignores_unrelated_configuration_only_manifests(
    adopter: Adopter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs, record, stubs = _prepared_adopter(adopter, tmp_path, monkeypatch)
    source = inputs / "source"
    assert (source / "plugins/lint-config/pyproject.toml").is_file()
    assert (source / "tools/checks/pyproject.toml").is_file()
    assert record["project_inventory"] == local.DECLARED_INVENTORY
    assert stubs.versions == [{"demo-tool": "1.0.0"}]
    suite = {key: value for key, value in record.items() if key != "project_inventory"}
    with pytest.raises(PromotionArtifactError, match="invalid Python project"):
        local._source_projects(source, suite, ("demo-tool",))
    with pytest.raises(ValueError, match="unknown project inventory"):
        local._source_projects(source, {**record, "project_inventory": "suite"}, ("demo-tool",))
    with pytest.raises(ValueError, match="unique declared"):
        local._source_projects(source, record, ("undeclared",))


def test_adopter_reuse_worker_inventories_only_declared_projects(
    adopter: Adopter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import local_install_profile as profile
    from runtime_profile import ProfileUnavailable

    inputs, record, _stubs = _prepared_adopter(adopter, tmp_path, monkeypatch)

    def reuse(selected: dict[str, Any]) -> None:
        (inputs / local.MANIFEST).write_text(json.dumps(selected, sort_keys=True) + "\n", encoding="utf-8")
        profile.reuse_applications(
            inputs, tmp_path / "no-prior-output", ["demo-tool"], extras={},
            deadline=time.monotonic() + 60, toolchain_record={},
            source_record_sha256=hashlib.sha256(json.dumps(selected, sort_keys=True).encode("utf-8")).hexdigest(),
        )

    # The declared inventory reaches prior-output validation; only the absent prior output refuses.
    with pytest.raises(ProfileUnavailable, match="not reusable"):
        reuse(record)
    with pytest.raises(PromotionArtifactError, match="invalid Python project"):
        reuse({key: value for key, value in record.items() if key != "project_inventory"})


def test_adopter_ref_moving_during_preparation_refuses_completion(
    adopter: Adopter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    advanced = _git(adopter.repository, "commit-tree", f"{adopter.tip}^{{tree}}", "-p", adopter.tip, "-m", "Moved")
    _stub_construction(monkeypatch, move=(adopter.repository, advanced))
    output = tmp_path / "attempt"
    with pytest.raises(ValueError, match="changed during application preparation"):
        local.prepare_applications(
            adopter.repository, adopter.merged, None, output, components=("demo-tool",),
            uv="unused-uv", deadline=time.monotonic() + 120, adopter_ref=REF,
        )
    assert not (output / "applications.json").exists()


@pytest.mark.parametrize("case", ["component", "worktree-manager", "branch", "main-head", "published"])
def test_adopter_mode_refuses_suite_identity_before_admission(
    adopter: Adopter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    monkeypatch.setattr(preparation, "admit_adopter", lambda *a, **k: pytest.fail("admitted"))
    options: dict[str, Any] = {"components": ("demo-tool",)}
    main_head: str | None = None
    if case == "component":
        options["components"] = ("demo-tool", "pr-service")
    elif case == "worktree-manager":
        options["components"] = ("worktree-manager",)
    elif case == "branch":
        options["branch"] = "dev"
    elif case == "main-head":
        main_head = adopter.tip
    else:
        options["published_applications"] = True
    output = tmp_path / "attempt"
    with pytest.raises(ValueError):
        local.prepare_applications(
            adopter.repository, adopter.merged, main_head, output, uv="unused-uv",
            deadline=time.monotonic() + 30, adopter_ref=REF, **options,
        )
    assert not output.exists()


def test_adopter_mode_refuses_an_undeclared_suite_layout_project(
    adopter: Adopter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stubs = _stub_construction(monkeypatch)
    with pytest.raises(ValueError, match="not declared"):
        local.prepare_applications(
            adopter.repository, adopter.merged, None, tmp_path / "attempt", components=("undeclared",),
            uv="unused-uv", deadline=time.monotonic() + 120, adopter_ref=REF,
        )
    assert stubs.records == [] and stubs.projects == []


_CLI = ["--source-checkout", "checkout", "--source-commit", "a" * 40, "--output", "out",
        "--prepare-applications", "--uv", "uv", "--project", "demo-tool"]


@pytest.mark.parametrize("extra", [
    ["--branch", "dev"], ["--main-head", "c" * 40], ["--branch", "main", "--main-head", "c" * 40],
])
def test_cli_refuses_mixing_adopter_ref_with_suite_selection(
    monkeypatch: pytest.MonkeyPatch, extra: list[str],
) -> None:
    monkeypatch.setattr(local, "prepare_applications", lambda *a, **k: pytest.fail("prepared"))
    with pytest.raises(SystemExit) as exited:
        local.main([*_CLI, "--adopter-ref", REF, *extra])
    assert exited.value.code == 2


@pytest.mark.parametrize("argv", [
    ["--source-checkout", "c", "--source-commit", "a" * 40, "--output", "o", "--adopter-ref", REF],
    [*_CLI[:-1], "standalone:demo-tool", "--adopter-ref", REF],
])
def test_cli_refuses_adopter_ref_outside_ordinary_application_preparation(
    monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    monkeypatch.setattr(local, "compose", lambda *a, **k: pytest.fail("composed"))
    monkeypatch.setattr(local, "prepare_applications", lambda *a, **k: pytest.fail("prepared"))
    with pytest.raises(SystemExit) as exited:
        local.main(argv)
    assert exited.value.code == 2


def test_cli_forwards_adopter_ref_without_suite_branch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def prepare(*args: object, **options: object) -> dict[str, str]:
        calls.append((args, options))
        return {"demo-tool": "snapshot"}

    monkeypatch.setattr(local, "prepare_applications", prepare)
    assert local.main([*_CLI, "--adopter-ref", REF, "--deadline", str(time.monotonic() + 30)]) == 0
    [(args, options)] = calls
    assert args[2] is None
    assert options["adopter_ref"] == REF and options["branch"] is None
    assert options["components"] == ("demo-tool",)
    assert json.loads(capsys.readouterr().out) == {"demo-tool": "snapshot"}
