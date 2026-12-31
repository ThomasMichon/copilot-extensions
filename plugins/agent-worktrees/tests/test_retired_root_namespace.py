"""A record left at a former worktree root keeps its namespace once its checkout is retired."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, replace
from pathlib import Path
from collections.abc import Callable
from typing import Any

import pytest
import yaml

from agent_worktrees import (
    activity, allocation_link_discovery, cleanup_gc_cli, cleanup_reap, config as cfg,
    disposition_history, execution_spaces, finalize_local, git_ops, handoff_trace, installer,
    permissions, prune, record_reporting, repos, retained_checkout, sessions, tracking,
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


@pytest.fixture(autouse=True)
def _fresh_caches() -> None:
    retained_checkout._PROJECTS.clear()
    retained_checkout._NAMES.clear()
    retained_checkout._INVENTORY.clear()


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
    monkeypatch.setattr(installer, "projects_yaml_path", lambda: tmp_path / "projects.yaml")
    monkeypatch.setattr(repos, "_repos_yaml_path", lambda: tmp_path / "repos.yaml")
    monkeypatch.setattr(cfg, "global_config_path", lambda: tmp_path / "config.yaml")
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


def _register_other(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> Path:
    project = tmp_path / "other"
    project.mkdir(exist_ok=True)
    (project / "config.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(allocation_link_discovery, "registered_projects", lambda: {"example", "other"})
    return project / "config.yaml"


def test_another_registered_projects_root_is_refused(
    relocated: _Relocated, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register_other(tmp_path, monkeypatch, yaml.safe_dump({"repos": {"other": {
        "anchor": str(tmp_path / "o"), "worktree_root": str(relocated.old_root),
    }}}))
    assert not _matches(relocated)

    def unreadable() -> set[str]:
        raise allocation_link_discovery.AllocationDiscoveryError("registry unreadable")

    monkeypatch.setattr(allocation_link_discovery, "registered_projects", unreadable)
    (tmp_path / "repos.yaml").write_text("changed\n", encoding="utf-8")
    assert not _matches(relocated)


def test_unreadable_project_settings_are_refused(
    relocated: _Relocated, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register_other(tmp_path, monkeypatch, "repos: [unclosed\n")
    assert not _matches(relocated)


def test_unreadable_receiving_project_settings_are_refused(
    relocated: _Relocated, tmp_path: Path,
) -> None:
    (tmp_path / "example" / "config.yaml").write_text("repos: [unclosed\n", encoding="utf-8")
    assert not _matches(relocated)


def test_a_project_with_no_path_on_this_platform_is_skipped(
    relocated: _Relocated, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register_other(tmp_path, monkeypatch, "{}\n")

    def no_local_path(name: str, platform: str, *, strict: bool = False) -> str | None:
        assert strict
        return None

    monkeypatch.setattr(cfg, "_resolve_anchor_from_registry", no_local_path)
    assert _matches(relocated)


def test_other_project_roots_are_reread_only_when_their_settings_change(
    relocated: _Relocated, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _register_other(tmp_path, monkeypatch, yaml.safe_dump({"repos": {"other": {
        "anchor": str(tmp_path / "o"), "worktree_root": str(tmp_path / "elsewhere"),
    }}}))
    reads: list[str] = []
    project_roots = retained_checkout._project_roots

    def counted(name: str) -> list[tuple[Path, Path]]:
        reads.append(name)
        return project_roots(name)

    monkeypatch.setattr(retained_checkout, "_project_roots", counted)
    assert _matches(relocated)
    assert _matches(relocated)
    assert reads == ["example", "other"]
    settings.write_text(yaml.safe_dump({"repos": {"other": {
        "anchor": str(tmp_path / "o"), "worktree_root": str(relocated.old_root),
    }}}), encoding="utf-8")
    assert not _matches(relocated)
    assert reads == ["example", "other", "other"]


def test_registered_names_are_reread_only_when_a_registry_changes(
    relocated: _Relocated, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def counted() -> set[str]:
        calls.append(1)
        return {"example"}

    monkeypatch.setattr(allocation_link_discovery, "registered_projects", counted)
    assert _matches(relocated)
    assert _matches(relocated)
    assert len(calls) == 1
    (tmp_path / "projects.yaml").write_text("projects: {}\n", encoding="utf-8")
    assert _matches(relocated)
    assert len(calls) == 2


def test_a_project_with_drop_ins_is_always_reread(
    relocated: _Relocated, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register_other(tmp_path, monkeypatch, "{}\n")
    dropins = tmp_path / "other" / "config.d"
    dropins.mkdir()
    (dropins / "pointer.yaml").write_text("{}\n", encoding="utf-8")
    reads: list[str] = []

    def counted(name: str) -> list[tuple[Path, Path]]:
        reads.append(name)
        return []

    monkeypatch.setattr(retained_checkout, "_project_roots", counted)
    record = tracking.load_record(relocated.ledger)
    assert retained_checkout.retired_matches(record, relocated.config)
    assert retained_checkout.retired_matches(record, relocated.config)
    assert reads == ["example", "other", "other"]


def test_a_drop_in_project_does_not_reread_the_others(
    relocated: _Relocated, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register_other(tmp_path, monkeypatch, "{}\n")
    third = tmp_path / "third" / "config.d"
    third.mkdir(parents=True)
    (third / "pointer.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(allocation_link_discovery, "registered_projects", lambda: {"example", "other", "third"})
    reads: list[str] = []

    def counted(name: str) -> list[tuple[Path, Path]]:
        reads.append(name)
        return []

    monkeypatch.setattr(retained_checkout, "_project_roots", counted)
    record = tracking.load_record(relocated.ledger)
    assert retained_checkout.retired_matches(record, relocated.config)
    assert retained_checkout.retired_matches(record, relocated.config)
    assert reads == ["example", "other", "third", "third"]


def test_an_anchor_only_repos_registry_change_is_seen(
    relocated: _Relocated, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register_other(tmp_path, monkeypatch, "{}\n")
    anchors = {"other": str(tmp_path / "elsewhere" / "other")}

    def from_registry(name: str, platform: str, *, strict: bool = False) -> str | None:
        return anchors.get(name)

    monkeypatch.setattr(cfg, "_resolve_anchor_from_registry", from_registry)
    assert _matches(relocated)
    anchors["other"] = str(relocated.old_root)
    (tmp_path / "repos.yaml").write_text("repos: {other: moved}\n", encoding="utf-8")
    assert not _matches(relocated)


def test_another_anchors_git_registration_is_refused_until_pruned(
    relocated: _Relocated, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = tmp_path / "other-anchor"
    other.mkdir()
    _git("init", cwd=other)
    _git("-c", "user.name=Example", "-c", "user.email=example@example.com",
         "commit", "--allow-empty", "-m", "fixture", cwd=other)
    _register_other(tmp_path, monkeypatch, yaml.safe_dump({"repos": {"other": {
        "anchor": str(other), "worktree_root": str(tmp_path / "other-root"),
    }}}))
    _git("worktree", "add", "-b", "worktree/other", str(relocated.checkout), cwd=other)
    shutil.rmtree(relocated.checkout)
    assert not _matches(relocated)
    _git("worktree", "prune", cwd=other)
    assert _matches(relocated)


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


def _quiet_retirement(relocated: _Relocated, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stub retirement side channels; returns the revoked trusted folders."""
    revoked: list[str] = []
    monkeypatch.setattr(execution_spaces, "project_record_config", lambda record: relocated.config)
    monkeypatch.setattr(cleanup_reap, "retirement_blocker", lambda record: None)
    monkeypatch.setattr(disposition_history, "remove", lambda worktree_id, *, tracking_path=None: None)
    monkeypatch.setattr(handoff_trace, "remove_trace", lambda project, worktree_id: None)
    monkeypatch.setattr(activity, "log_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(permissions, "remove_trusted_folder", revoked.append)
    return revoked


def _reap(relocated: _Relocated, monkeypatch: pytest.MonkeyPatch) -> tuple[int, list[str]]:
    info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED, retired_checkout=True)
    repo = relocated.config.repos["example"]
    record = tracking.load_record(relocated.ledger)
    return cleanup_reap._reap_locked(record, info, repo, relocated.ledger.parent)


def _unpublished_commit(relocated: _Relocated) -> str:
    tree = git_ops.git("rev-parse", "worktree/retired^{tree}", cwd=relocated.anchor).stdout.strip()
    commit = git_ops.git(
        "-c", "user.name=Example", "-c", "user.email=example@example.com",
        "commit-tree", tree, "-p", "worktree/retired", "-m", "unpublished", cwd=relocated.anchor,
    ).stdout.strip()
    _git("update-ref", "refs/heads/worktree/retired", commit, cwd=relocated.anchor)
    return commit


def test_retiring_the_record_preserves_a_branch_with_unpublished_commits(
    relocated: _Relocated, monkeypatch: pytest.MonkeyPatch,
) -> None:
    revoked = _quiet_retirement(relocated, monkeypatch)
    commit = _unpublished_commit(relocated)
    assert _reap(relocated, monkeypatch) == (0, [])
    assert git_ops.git("rev-parse", "worktree/retired", cwd=relocated.anchor).stdout.strip() == commit
    assert tracking.load_record(relocated.ledger).status == "archived"
    assert revoked == [str(relocated.checkout)]


def test_a_checkout_that_appears_after_admission_is_not_reaped(
    relocated: _Relocated, monkeypatch: pytest.MonkeyPatch,
) -> None:
    revoked = _quiet_retirement(relocated, monkeypatch)

    def unexpected(*args: Any, **kwargs: Any) -> bool:
        pytest.fail("a retired record must not remove its former path or branch")

    monkeypatch.setattr(git_ops, "remove_worktree", unexpected)
    monkeypatch.setattr(git_ops, "delete_branch", unexpected)
    relocated.checkout.mkdir(parents=True)
    marker = relocated.checkout / "replacement.txt"
    marker.write_text("replacement", encoding="utf-8")
    failures, warnings = _reap(relocated, monkeypatch)
    assert failures == 1 and "retirement deferred" in warnings[0]
    assert marker.read_text(encoding="utf-8") == "replacement"
    assert tracking.load_record(relocated.ledger).status == "finalized"
    assert revoked == []


def _revalidate(
    relocated: _Relocated, monkeypatch: pytest.MonkeyPatch, *, cleanup_error: str | None,
    force: bool = False, reap_locked: bool = False, scanned: Callable[[], None] | None = None,
    mux_scanned: Callable[[], None] | None = None,
) -> tuple[cleanup_gc_cli.RevalidationResult, list[git_ops.WorktreeStateInfo]]:
    reaped: list[git_ops.WorktreeStateInfo] = []
    monkeypatch.setattr(cleanup_gc_cli, "_hosted_session_blocks_cleanup", lambda record: False)

    def mux() -> set[str]:
        if mux_scanned is not None:
            mux_scanned()
        return set()

    monkeypatch.setattr(sessions, "_list_mux_sessions", mux)
    monkeypatch.setattr(
        sessions, "scan_sessions_fast",
        lambda records: sessions.SessionContext(active_sessions={}, turn_count={}),
    )

    def active_paths(*args: Any, **kwargs: Any) -> set[str]:
        if scanned is not None:
            scanned()
        return set()

    monkeypatch.setattr(cleanup_gc_cli, "_build_active_paths", active_paths)
    monkeypatch.setattr(
        prune, "cleanup_disposition",
        lambda *args, **kwargs: prune.CleanupDisposition(True, "clean", "finalized"),
    )
    monkeypatch.setattr(finalize_local, "cleanup_error", lambda repo, path, branch: cleanup_error)

    def reap(record: tracking.WorktreeRecord, info: git_ops.WorktreeStateInfo) -> tuple[int, list[str]]:
        reaped.append(info)
        if reap_locked:
            return cleanup_reap._reap_locked(record, info, relocated.config.repos["example"], relocated.ledger.parent)
        return 0, []

    result = cleanup_gc_cli._revalidate_cleanup_safety(
        relocated.checkout.name, repo=relocated.config.repos["example"],
        tracking_path=relocated.ledger.parent, reap=reap, force=force,
    )
    return result, reaped


def test_cleanup_carries_the_retired_disposition_past_a_no_remote_branch_check(
    relocated: _Relocated, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(execution_spaces, "project_record_config", lambda record: relocated.config)
    result, reaped = _revalidate(relocated, monkeypatch, cleanup_error="branch has no remote")
    assert result.cleanable, result.reason
    assert [info.retired_checkout for info in reaped] == [True]


def test_a_paired_retired_member_keeps_the_branch_check(
    relocated: _Relocated, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(execution_spaces, "project_record_config", lambda record: relocated.config)
    relocated.data["pair_id"] = "pair-1"
    relocated.ledger.write_text(yaml.safe_dump(relocated.data), encoding="utf-8")
    monkeypatch.setattr(
        "agent_worktrees.paired_cleanup_state.authorizes_retired_member", lambda record, config: True,
    )
    result, reaped = _revalidate(relocated, monkeypatch, cleanup_error="branch has no remote")
    assert not result.cleanable and result.bucket == "unmerged"
    assert reaped == []


def test_a_forced_paired_retired_member_refused_joint_cleanup_is_deferred(
    relocated: _Relocated, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(execution_spaces, "project_record_config", lambda record: relocated.config)
    relocated.data["pair_id"] = "pair-1"
    relocated.ledger.write_text(yaml.safe_dump(relocated.data), encoding="utf-8")
    monkeypatch.setattr(
        "agent_worktrees.paired_cleanup_state.authorizes_retired_member", lambda record, config: True,
    )
    result, reaped = _revalidate(relocated, monkeypatch, cleanup_error=None, force=True, reap_locked=True)
    assert [info.retired_checkout for info in reaped] == [False]
    assert not result.cleanable and result.bucket == "retirement-deferred"
    assert result.failures == 1
    assert tracking.load_record(relocated.ledger).status == "finalized"


@pytest.mark.parametrize("force", [False, True])
def test_a_replacement_that_appears_during_the_scan_is_not_reaped(
    relocated: _Relocated, monkeypatch: pytest.MonkeyPatch, force: bool,
) -> None:
    revoked = _quiet_retirement(relocated, monkeypatch)
    commit = _unpublished_commit(relocated)

    def unexpected(*args: Any, **kwargs: Any) -> bool:
        pytest.fail("a retired record must not remove a replacement path or the branch")

    monkeypatch.setattr(git_ops, "remove_worktree", unexpected)
    monkeypatch.setattr(git_ops, "delete_branch", unexpected)
    marker = relocated.checkout / "replacement.txt"

    def appear() -> None:
        relocated.checkout.mkdir(parents=True, exist_ok=True)
        marker.write_text("replacement", encoding="utf-8")

    result, reaped = _revalidate(
        relocated, monkeypatch, cleanup_error=None, force=force, reap_locked=True, scanned=appear,
    )
    assert all(info.retired_checkout for info in reaped)
    assert not result.cleanable
    assert marker.read_text(encoding="utf-8") == "replacement"
    assert git_ops.git("rev-parse", "worktree/retired", cwd=relocated.anchor).stdout.strip() == commit
    assert tracking.load_record(relocated.ledger).status == "finalized"
    assert revoked == []


@pytest.mark.parametrize("force", [False, True])
def test_a_linked_checkout_that_appears_during_the_mux_scan_is_not_reaped(
    relocated: _Relocated, monkeypatch: pytest.MonkeyPatch, force: bool,
) -> None:
    revoked = _quiet_retirement(relocated, monkeypatch)
    commit = _unpublished_commit(relocated)

    def unexpected(*args: Any, **kwargs: Any) -> bool:
        pytest.fail("a retired record must not remove a replacement checkout or the branch")

    monkeypatch.setattr(git_ops, "remove_worktree", unexpected)
    monkeypatch.setattr(git_ops, "delete_branch", unexpected)

    def appear() -> None:
        _git("worktree", "add", str(relocated.checkout), "worktree/retired", cwd=relocated.anchor)

    result, reaped = _revalidate(
        relocated, monkeypatch, cleanup_error=None, force=force, reap_locked=True, mux_scanned=appear,
    )
    assert [info.retired_checkout for info in reaped] == [True]
    assert not result.cleanable and result.bucket == "retirement-deferred"
    assert (relocated.checkout / ".git").exists()
    assert git_ops.git("rev-parse", "worktree/retired", cwd=relocated.anchor).stdout.strip() == commit
    assert tracking.load_record(relocated.ledger).status == "finalized"
    assert revoked == []


def test_a_path_that_becomes_unreadable_after_admission_defers_retirement(
    relocated: _Relocated, monkeypatch: pytest.MonkeyPatch,
) -> None:
    revoked = _quiet_retirement(relocated, monkeypatch)
    original = Path.lstat

    def denied(path: Path) -> os.stat_result:
        if path == relocated.checkout:
            raise PermissionError("denied")
        return original(path)

    monkeypatch.setattr(Path, "lstat", denied)
    failures, warnings = _reap(relocated, monkeypatch)
    assert failures == 1 and "cannot be proven absent" in warnings[0]
    assert tracking.load_record(relocated.ledger).status == "finalized"
    assert revoked == []


def test_a_dangling_link_that_appears_during_the_scan_defers_retirement(
    relocated: _Relocated, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    revoked = _quiet_retirement(relocated, monkeypatch)
    relocated.old_root.mkdir(parents=True, exist_ok=True)

    def appear() -> None:
        os.symlink(tmp_path / "missing", relocated.checkout, target_is_directory=True)

    try:
        appear()
        relocated.checkout.unlink()
    except (OSError, NotImplementedError):
        pytest.skip("cannot create a symlink here")
    result, _ = _revalidate(relocated, monkeypatch, cleanup_error=None, reap_locked=True, scanned=appear)
    assert not relocated.checkout.exists() and relocated.checkout.is_symlink()
    assert not result.cleanable and result.bucket == "retirement-deferred"
    assert tracking.load_record(relocated.ledger).status == "finalized"
    assert revoked == []


def test_a_refused_tombstone_write_defers_retirement(
    relocated: _Relocated, monkeypatch: pytest.MonkeyPatch,
) -> None:
    revoked = _quiet_retirement(relocated, monkeypatch)
    monkeypatch.setattr(tracking, "retire_record", lambda record, tracking_path: False)
    failures, warnings = _reap(relocated, monkeypatch)
    assert failures == 1 and "retirement deferred" in warnings[0]
    assert tracking.load_record(relocated.ledger).status == "finalized"
    assert revoked == []


def test_retired_matches_refuses_dangling_dehydrated_entry_symlink(
    relocated: _Relocated, tmp_path: Path,
) -> None:
    record = tracking.load_record(relocated.ledger)
    assert retained_checkout.retired_matches(record, relocated.config) is True

    catalog_dir = relocated.old_root / ".dehydrated"
    catalog_dir.mkdir(parents=True, exist_ok=True)
    entry_link = catalog_dir / f"{record.worktree_id}.json"
    try:
        os.symlink(tmp_path / "missing-entry.json", entry_link)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create a symlink here")

    assert retained_checkout.retired_matches(record, relocated.config) is False
    assert record_namespace_matches(record, relocated.config) is False


def test_retired_matches_refuses_symlinked_dehydrated_directory(
    relocated: _Relocated, tmp_path: Path,
) -> None:
    record = tracking.load_record(relocated.ledger)
    assert retained_checkout.retired_matches(record, relocated.config) is True

    relocated.old_root.mkdir(parents=True, exist_ok=True)
    real_empty_dir = tmp_path / "empty-catalog-target"
    real_empty_dir.mkdir()
    catalog_link = relocated.old_root / ".dehydrated"
    try:
        os.symlink(real_empty_dir, catalog_link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create a symlink here")

    assert retained_checkout.retired_matches(record, relocated.config) is False
    assert record_namespace_matches(record, relocated.config) is False
