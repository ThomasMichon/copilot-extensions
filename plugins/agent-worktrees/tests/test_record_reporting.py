"""Canonical records contain no reporter naming snapshots."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from machine_transport import LocalExecutionContext

from agent_worktrees import config as cfg, record_reporting, tracking


def mapping(path: Path) -> dict[str, Any]:
    return {
        "worktree_id": path.stem, "repo": "project", "branch": "worktree/example",
        "worktree_path": str(path.parent / "trees" / path.stem), "status": "active",
        "machine": {"invalid": "obsolete"}, "platform": ["obsolete"],
        "machine_identity_version": 999, "environment": False, "execution_machine": None,
    }


def test_pure_parser_ignores_all_legacy_naming_without_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "example.yaml"
    monkeypatch.setattr(record_reporting, "local_context", lambda *a: pytest.fail("parser did I/O"))
    record = tracking.parse_record_data(mapping(path), path=path)
    assert (record.machine, record.platform, record.machine_identity) == ("", "", None)
    assert not path.exists()
    remote = LocalExecutionContext("remote", "reporter", "wsl", "reporter-wsl")
    record = tracking.parse_record_data(mapping(path), path=path, reporting_context=remote)
    assert (record.machine, record.platform, record.execution_machine) == (
        "reporter", "wsl", "reporter-wsl",
    )


def test_strict_liveness_snapshot_keeps_current_reporter_outside_its_subject_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import record_liveness_refresh

    path = tmp_path / "example.yaml"
    path.write_text(yaml.safe_dump(mapping(path)), encoding="utf-8")
    context = LocalExecutionContext("observed", "current", "linux", "current")
    monkeypatch.setattr(record_reporting, "local_context", lambda *a: context)
    first = record_liveness_refresh._read(path)  # type: ignore[no-untyped-call]
    context = LocalExecutionContext("observed", "renamed", "linux", "renamed")
    second = record_liveness_refresh._read(path)  # type: ignore[no-untyped-call]
    assert first.execution_machine == "current" and second.execution_machine == "renamed"
    first_fence = record_liveness_refresh._fence(first)  # type: ignore[no-untyped-call]
    second_fence = record_liveness_refresh._fence(second)  # type: ignore[no-untyped-call]
    assert first_fence == second_fence


@pytest.mark.parametrize("copy_records", [False, True])
@pytest.mark.parametrize("environment", ["windows", "wsl", "linux"])
def test_cached_local_reads_reflect_registry_rename_without_record_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, copy_records: bool, environment: str,
) -> None:
    root = tmp_path / "project"
    directory = root / "worktrees"
    directory.mkdir(parents=True)
    monkeypatch.setattr(cfg, "project_dir", lambda project=None: root)
    monkeypatch.setattr(record_reporting, "configured_repository_paths", lambda project: {"project": tmp_path})
    monkeypatch.setattr(cfg.socket, "gethostname", lambda: "observed-host")
    monkeypatch.setattr(cfg, "detect_platform", lambda: environment)
    # Other repository/config discovery is not part of this metadata lookup.
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: pytest.fail("full Config loaded"))
    registry = tmp_path / "machines.yaml"

    def rename(name: str) -> None:
        registry.write_text(yaml.safe_dump({"machines": {name: {
            "hostname": "observed-host", "physical_host": "physical",
            "execution_platform": environment,
        }}}), encoding="utf-8")

    for name in ("first", "second"):
        path = directory / f"{name}.yaml"
        path.write_text(yaml.safe_dump(mapping(path)), encoding="utf-8")
    before = {path: path.read_bytes() for path in directory.glob("*.yaml")}
    original = record_reporting.current_context
    calls = []

    def counted(project: str) -> LocalExecutionContext:
        calls.append(project)
        return original(project)

    monkeypatch.setattr(record_reporting, "current_context", counted)
    rename("first-name")
    rows = tracking.list_records(directory, copy_records=copy_records)
    assert len(rows) == 2 and {row.execution_machine for row in rows} == {"first-name"}
    rename("renamed")
    rows = tracking.list_records(directory, copy_records=copy_records)
    assert len(rows) == 2 and {row.execution_machine for row in rows} == {"renamed"}
    assert calls == ["project", "project"]
    assert {path: path.read_bytes() for path in before} == before
    record = tracking.load_record(next(iter(before)))
    record.title = "ordinary update"
    tracking.save_record(record)
    assert not {
        "machine", "platform", "machine_identity_version", "environment", "execution_machine",
    }.intersection(yaml.safe_load(record.yaml_path.read_text(encoding="utf-8")))
    assert record.execution_machine == "renamed"


@pytest.mark.parametrize("defect", ["invalid", "ambiguous"])
def test_invalid_current_registry_is_not_a_legacy_label_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defect: str,
) -> None:
    monkeypatch.setattr(record_reporting, "configured_repository_paths", lambda project: {"project": tmp_path})
    monkeypatch.setattr(cfg.socket, "gethostname", lambda: "observed-host")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "linux")
    data: dict[str, Any] = {"machines": []} if defect == "invalid" else {"machines": {
        name: {"hostname": "observed-host", "execution_platform": "linux", "physical_host": "physical"}
        for name in ("first", "second")
    }}
    (tmp_path / "machines.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ValueError):
        record_reporting.current_context("project")
    path = tmp_path / "example.yaml"
    path.write_text(yaml.safe_dump(mapping(path)), encoding="utf-8")
    record = tracking.load_record(path)
    assert record.execution_machine == "observed-host"
    assert record.machine_fields["machine_context"] == {
        "status": "unavailable", "reason": "invalid-machine-registry",
    }


def test_filesystem_registry_discovery_ignores_machine_binding_and_keeps_knowledge_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import repos

    root, anchor, knowledge = (tmp_path / name for name in ("state", "checkout", "knowledge"))
    for path in (root, anchor, knowledge):
        path.mkdir()
    monkeypatch.setattr(cfg, "project_dir", lambda project=None: root)
    monkeypatch.setattr(cfg, "global_config_path", lambda: tmp_path / "global.yaml")
    monkeypatch.setattr(repos, "_repos_yaml_path", lambda: tmp_path / "repos.yaml")
    monkeypatch.setattr(cfg.socket, "gethostname", lambda: "observed-host")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "linux")
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: pytest.fail("full Config loaded"))
    (root / "config.yaml").write_text(yaml.safe_dump({
        "machine": "obsolete-binding", "platform": "windows", "knowledge_repo": "knowledge",
        "repos": {"project": {"anchor": str(anchor)}},
    }), encoding="utf-8")
    repos.write_registry(repos.ReposRegistry(repos={
        "knowledge": repos.RepoEntry(name="knowledge", repo_class="knowledge", paths={"linux": str(knowledge)}),
    }))
    (knowledge / "machines.yaml").write_text(yaml.safe_dump({"machines": {
        "current": {"hostname": "observed-host", "execution_platform": "linux", "physical_host": "physical"},
        "obsolete-binding": {"hostname": "another-host", "execution_platform": "linux", "physical_host": "other"},
    }}), encoding="utf-8")
    assert record_reporting.current_context("project").execution_machine == "current"
    (anchor / "machines.yaml").write_text(yaml.safe_dump({"machines": {
        "primary": {"hostname": "observed-host", "execution_platform": "linux", "physical_host": "physical"},
    }}), encoding="utf-8")
    assert record_reporting.current_context("project").execution_machine == "primary"


def _two_ledgers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, list[str]]:
    directory = tmp_path / "worktrees"
    directory.mkdir()
    for name in ("first", "second"):
        path = directory / f"{name}.yaml"
        path.write_text(yaml.safe_dump(mapping(path)), encoding="utf-8")
    calls: list[str] = []
    context = LocalExecutionContext("observed", "reporter", "linux", "reporter")
    monkeypatch.setattr(cfg, "tracking_dir", lambda project=None: directory)

    def lookup(*_args: object) -> LocalExecutionContext:
        calls.append("lookup")
        return context

    monkeypatch.setattr(record_reporting, "local_context", lookup)
    return directory, calls


def test_allocation_discovery_resolves_reporter_once_per_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import allocation_link_discovery as discovery

    _, calls = _two_ledgers(tmp_path, monkeypatch)
    rows = discovery.current_records("project")
    assert [row.execution_machine for row in rows] == ["reporter", "reporter"]
    assert calls == ["lookup"]


def test_status_record_lookup_returns_an_independent_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import status_bar_cli

    directory, calls = _two_ledgers(tmp_path, monkeypatch)
    target = str(directory / "trees" / "second")
    found = status_bar_cli._find_record_for_path(target)
    assert found is not None and found.worktree_id == "second"
    assert found.execution_machine == "reporter" and calls == ["lookup"]
    found.title = "mutated"
    again = status_bar_cli._find_record_for_path(target)
    assert again is not None and again.title != "mutated"


def test_reporter_lookup_is_reused_only_inside_a_config_cache_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees.config_cache import ConfigCacheSession

    monkeypatch.setattr(record_reporting, "configured_repository_paths", lambda project: {"project": tmp_path})
    monkeypatch.setattr(cfg.socket, "gethostname", lambda: "observed-host")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "linux")
    registry = tmp_path / "machines.yaml"

    def rename(name: str) -> None:
        registry.write_text(yaml.safe_dump({"machines": {name: {
            "hostname": "observed-host", "physical_host": "physical", "execution_platform": "linux",
        }}}), encoding="utf-8")

    rename("first")
    session = ConfigCacheSession(ttl=None)
    with session.scope():
        assert record_reporting.current_context("project").execution_machine == "first"
        rename("second")
        assert record_reporting.current_context("project").execution_machine == "first"
    assert record_reporting.current_context("project").execution_machine == "second"
    session.invalidate()
    with session.scope():
        assert record_reporting.current_context("project").execution_machine == "second"


def test_local_context_reuses_directory_resolution_inside_config_cache_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees.config_cache import ConfigCacheSession

    proj_dir = tmp_path / ".project"
    wt_dir = proj_dir / "worktrees"
    wt_dir.mkdir(parents=True)
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: proj_dir)
    monkeypatch.setattr(cfg, "project_name", lambda: "project")
    monkeypatch.setattr(record_reporting, "configured_repository_paths", lambda project: {"project": tmp_path})
    monkeypatch.setattr(cfg.socket, "gethostname", lambda: "observed-host")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "linux")

    calls = 0
    real_resolve = record_reporting._resolve_dir

    def counted_resolve(path: Path) -> Path:
        nonlocal calls
        calls += 1
        return real_resolve(path)

    monkeypatch.setattr(record_reporting, "_resolve_dir", counted_resolve)
    session = ConfigCacheSession(ttl=None)
    with session.scope():
        for index in range(5):
            record_reporting.local_context(wt_dir / f"wt-{index}.yaml", "project")
    assert calls == 1
    record_reporting.local_context(wt_dir / "wt-outside.yaml", "project")
    assert calls == 2
