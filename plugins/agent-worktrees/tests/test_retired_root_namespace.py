"""A record left at a former worktree root keeps its namespace once its checkout is retired."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from agent_worktrees import (
    allocation_link_discovery, config as cfg, execution_spaces, git_ops, record_reporting, retained_checkout,
    tracking,
)
from agent_worktrees.legacy_wsl_record_locality import record_namespace_matches


@dataclass
class _Relocated:
    anchor: Path
    checkout: Path
    ledger: Path
    data: dict[str, Any]
    config: cfg.Config
    old_root: Path


def _git(*args: str, cwd: Path) -> None:
    git_ops.git(*args, cwd=cwd)


@pytest.fixture
def relocated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Relocated:
    """A finalized record left at a former worktree root whose checkout is gone."""
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    _git("init", cwd=anchor)
    _git("-c", "user.name=Example", "-c", "user.email=example@example.com",
         "commit", "--allow-empty", "-m", "fixture", cwd=anchor)
    old_root, new_root = tmp_path / "old-root", tmp_path / "new-root"
    checkout = old_root / "retired-worktree"
    _git("worktree", "add", "-b", "worktree/retired", str(checkout), cwd=anchor)
    _git("worktree", "remove", "--force", str(checkout), cwd=anchor)
    records = tmp_path / "example" / "worktrees"
    records.mkdir(parents=True)
    platform = cfg.detect_platform()
    data: dict[str, Any] = {
        "worktree_id": checkout.name, "branch": "worktree/retired",
        "worktree_path": str(checkout), "repo": "example",
        "machine": "new-host", "platform": platform, "status": "finalized",
        "creation_nonce": "retired-incarnation", "sessions": [], "resources": [],
    }
    ledger = records / f"{checkout.name}.yaml"
    ledger.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_path / (name or "example"))
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: tmp_path / (name or "example") / "worktrees")
    monkeypatch.setattr(allocation_link_discovery, "registered_projects", lambda: {"example"})
    config = cfg.Config(
        srcroot=str(tmp_path), machine="new-host", platform=platform, repo_name="example",
        repos={"example": cfg.RepoConfig(anchor=str(anchor), worktree_root=str(new_root))},
    )
    return _Relocated(anchor, checkout, ledger, data, config, old_root)


def _matches(fixture: _Relocated, config: cfg.Config | None = None) -> bool:
    record = tracking.load_record(fixture.ledger)
    config = config or fixture.config
    matched = record_namespace_matches(record, config)
    if matched:
        record_reporting.require_current_subject(record, config)
    return matched


def test_retired_checkout_at_a_former_root_keeps_its_namespace(relocated: _Relocated) -> None:
    assert not relocated.checkout.exists()
    assert _matches(relocated)


def test_a_prunable_git_registration_is_refused_until_pruned(relocated: _Relocated) -> None:
    _git("worktree", "add", str(relocated.checkout), "worktree/retired", cwd=relocated.anchor)
    shutil.rmtree(relocated.checkout)
    assert not _matches(relocated)
    _git("worktree", "prune", cwd=relocated.anchor)
    assert _matches(relocated)


def test_a_plain_directory_at_the_path_is_refused(relocated: _Relocated) -> None:
    relocated.checkout.mkdir(parents=True)
    assert not _matches(relocated)


def test_a_link_at_the_path_is_refused(relocated: _Relocated, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    relocated.old_root.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(elsewhere, relocated.checkout, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create a symlink here")
    assert not _matches(relocated)


def test_a_path_named_for_another_id_is_refused(relocated: _Relocated) -> None:
    relocated.data["worktree_path"] = str(relocated.old_root / "another-id")
    relocated.ledger.write_text(yaml.safe_dump(relocated.data), encoding="utf-8")
    assert not _matches(relocated)


def test_a_path_inside_another_live_namespace_is_refused(relocated: _Relocated, tmp_path: Path) -> None:
    config = replace(relocated.config, repos={
        **relocated.config.repos,
        "other": cfg.RepoConfig(anchor=str(tmp_path / "other-anchor"), worktree_root=str(relocated.old_root)),
    })
    assert not _matches(relocated, config)


def test_only_the_local_receiving_ledger_is_accepted(relocated: _Relocated) -> None:
    record = tracking.load_record(relocated.ledger)
    record.creation_nonce = "replacement-incarnation"
    assert not record_namespace_matches(record, relocated.config)
    foreign = replace(relocated.config, platform="wsl" if cfg.detect_platform() != "wsl" else "windows")
    assert not record_namespace_matches(tracking.load_record(relocated.ledger), foreign)


def test_another_registered_projects_root_is_refused(
    relocated: _Relocated, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = cfg.Config(
        srcroot=str(tmp_path), machine="new-host", platform=relocated.config.platform, repo_name="other",
        repos={"other": cfg.RepoConfig(anchor=str(tmp_path / "o"), worktree_root=str(relocated.old_root))},
    )

    def load(name: str, **kwargs: Any) -> cfg.Config:
        return other

    monkeypatch.setattr(allocation_link_discovery, "registered_projects", lambda: {"example", "other"})
    monkeypatch.setattr(cfg, "load_project_config", load)
    assert not _matches(relocated)

    def unreadable() -> set[str]:
        raise allocation_link_discovery.AllocationDiscoveryError("registry unreadable")

    monkeypatch.setattr(allocation_link_discovery, "registered_projects", unreadable)
    assert not _matches(relocated)


def test_an_anchor_that_is_no_longer_a_git_root_is_refused(relocated: _Relocated) -> None:
    nested = relocated.anchor / "nested"
    nested.mkdir()
    repo = replace(relocated.config.repos["example"], anchor=str(nested))
    assert not _matches(relocated, replace(relocated.config, repos={"example": repo}))


def test_an_unreadable_path_is_not_absent(relocated: _Relocated, monkeypatch: pytest.MonkeyPatch) -> None:
    lstat = Path.lstat

    def denied(path: Path) -> os.stat_result:
        if path == relocated.checkout:
            raise PermissionError(path)
        return lstat(path)

    record = tracking.load_record(relocated.ledger)
    monkeypatch.setattr(Path, "lstat", denied)
    assert not retained_checkout.retired_matches(record, relocated.config)


def test_the_registration_inventory_is_reused_until_git_changes(relocated: _Relocated) -> None:
    first = retained_checkout._registered_checkouts(relocated.anchor)
    assert retained_checkout._registered_checkouts(relocated.anchor) is first
    _git("worktree", "add", str(relocated.checkout), "worktree/retired", cwd=relocated.anchor)
    expected = os.path.normcase(str(relocated.checkout.resolve()))
    assert expected in retained_checkout._registered_checkouts(relocated.anchor)
    assert expected not in first


def test_cleanup_identity_accepts_a_retired_checkout(
    relocated: _Relocated, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(execution_spaces, "project_record_config", lambda record: relocated.config)
    record = tracking.load_record(relocated.ledger)
    execution_spaces.require_cleanup_identity(record, relocated.anchor)
    relocated.checkout.mkdir(parents=True)
    with pytest.raises(execution_spaces.ExecutionSpaceError):
        execution_spaces.require_cleanup_identity(record, relocated.anchor)
