"""Paired Sync advances both checkouts before changing their plugin setup."""

from __future__ import annotations
from typing import Any, cast, Protocol, TYPE_CHECKING
from collections.abc import Callable
from contextlib import AbstractContextManager

import argparse
import os
import threading
from types import TracebackType

if TYPE_CHECKING:
    from typing_extensions import Buffer
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_worktrees import config as cfg, git_ops, knowledge_plugins, local_cache_refresh
from agent_worktrees import sessions, state_root, tracking, worktree_git_facts, worktree_ops_cli, worktree_sync
from test_squash_abort import _git as _legacy_git, _make_repo as _legacy_make_repo

_git = cast(Callable[..., str], _legacy_git)
_make_repo = cast(Callable[[Path], Path], _legacy_make_repo)

# Captured before any test monkeypatches worktree_git_facts.apply_tracking_override,
# so tests that need the real behavior restored (after _pair's own no-op stub)
# can reference it without re-reading an already-patched module attribute.
_REAL_APPLY_TRACKING_OVERRIDE = worktree_git_facts.apply_tracking_override


class _Progress(Protocol):
    _thread: threading.Thread | None

    def __enter__(self) -> _Progress: ...
    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None,
                 traceback: TracebackType | None) -> None: ...
    def stage(self, message: str) -> None: ...
    def finish(self, result: dict[str, Any]) -> int: ...
    def _write(self, frame: dict[str, Any]) -> None: ...


def _progress() -> _Progress:
    from agent_worktrees.sync_progress import SyncProgress

    return cast(Callable[[], _Progress], SyncProgress)()


def _head(path: Path) -> str:
    # These private fixtures use loose refs; assertions need no extra Git child.
    directory = path / ".git"
    head = (directory / "HEAD").read_text().strip()
    if head.startswith("ref: "):
        return (directory / Path(*head[5:].split("/"))).read_text().strip()
    return head


def _pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, tracking.WorktreeRecord], dict[str, Path], dict[str, str], Path, list[str]]:
    monkeypatch.setattr("socket.gethostname", lambda: "test")
    configs: dict[str, cfg.Config] = {}
    records: dict[str, tracking.WorktreeRecord] = {}
    paths: dict[str, Path] = {}
    targets: dict[str, str] = {}
    template = _make_repo(tmp_path)
    for role in ("harness", "knowledge"):
        parent = tmp_path / role
        parent.mkdir()
        path = parent / "repo"
        shutil.copytree(template, path)
        old = _head(path)
        (path / "f.txt").write_text("new\n")
        _git(path, "add", "f.txt")
        _git(path, "commit", "-qm", "advance base")
        targets[role] = _head(path)
        _git(path, "update-ref", "refs/remotes/origin/base", targets[role])
        _git(path, "remote", "add", "origin", str(path))
        _git(path, "checkout", "-qb", f"worktree/{role}", old)
        paths[role] = path
        records[role] = tracking.WorktreeRecord(
            worktree_id=role, branch=f"worktree/{role}", worktree_path=str(path),
            repo=role, machine="test", platform=cast(Callable[[], str], getattr(cfg, "detect_platform"))(),
            started_at="2026-01-01T00:00:00", last_resumed_at="", resume_count=0,
            title=None, status="active", completed_at=None, pair_id="pair",
            pair_role=role, pair_kind="worktree",
            pair_ref=cast(Callable[[str, str, str], str], getattr(tracking, "format_claim_ref"))(
                "test", "knowledge" if role == "harness" else "harness",
                "knowledge" if role == "harness" else "harness",
            ),
        )
        configs[role] = cfg.Config(
            srcroot=str(tmp_path), machine="test", platform=cast(Callable[[], str], getattr(cfg, "detect_platform"))(),
            repo_name=role, knowledge_repo="knowledge",
            repos={role: cfg.RepoConfig(
                anchor=str(path), worktree_root=str(parent), remote="origin", default_branch="base",
            )},
        )
        directory = tmp_path / "tracking" / role / "worktrees"
        directory.mkdir(parents=True)
        tracking.save_record(records[role], directory / f"{role}.yaml")
    pair = state_root.StatePair(
        paired=True, pair_id="pair", pair_kind="worktree",
        current=state_root.PairCheckout("harness", str(paths["harness"]), "harness", "harness"),
        sibling=state_root.PairCheckout("knowledge", str(paths["knowledge"]), "knowledge", "knowledge"),
    )
    monkeypatch.setattr(cfg, "load_project_config", configs.__getitem__)
    monkeypatch.setattr(cfg, "load_config", lambda: configs["harness"])
    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", "harness")
    monkeypatch.setattr(cfg, "project_dir",
                        lambda name=None: tmp_path / "tracking" / cast(str, name or cfg.active_project()))
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: cfg.project_dir(name) / "worktrees")
    monkeypatch.setattr(state_root, "resolve_pair", lambda *args, **kwargs: pair)
    monkeypatch.setattr("agent_worktrees.execution_spaces.require_record_mutation", lambda *args: None)
    monkeypatch.setattr(worktree_ops_cli, "_build_active_paths", lambda *args, **kwargs: set())
    monkeypatch.setattr(worktree_git_facts, "apply_tracking_override", lambda record, info: info)
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda *args: None)
    overlay = paths["harness"] / "settings.local.json"
    (paths["harness"] / ".git" / "info" / "exclude").write_text("settings.local.json\n")
    overlay.write_text("existing setup")
    calls = []

    def compose(**kwargs: Any) -> dict[str, Any]:
        assert cfg.active_project() == "harness"
        assert all(_head(path) == targets[role] for role, path in paths.items())
        calls.append("compose")
        overlay.write_text("updated setup")
        return {"action": "composed", "paired": True}

    monkeypatch.setattr(knowledge_plugins, "compose_from_pair", compose)
    def prepare(*args: Any, **kwargs: Any) -> SimpleNamespace:
        assert cfg.active_project() == "harness"
        calls.append("instructions")
        return SimpleNamespace(status="ready")

    monkeypatch.setattr(local_cache_refresh, "prepare_for_launch", prepare)
    return records, paths, targets, overlay, calls


def test_sync_advances_both_repos_before_preparing_plugins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    records, paths, targets, overlay, calls = _pair(tmp_path, monkeypatch)
    from agent_worktrees import worktree_identity
    import json

    monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda value: value)
    assert worktree_ops_cli.cmd_sync(argparse.Namespace(
        worktree_id="harness", json=True, paired=True,
    )) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["ok"] and result["updated"] and result["plugins"] == "ready"
    assert len(result["pair_results"]) == 2
    assert calls == ["compose", "instructions"]
    assert overlay.read_text() == "updated setup"
    assert all(_head(path) == targets[role] for role, path in paths.items())
    calls.clear()
    result = worktree_sync.sync_pair(records["harness"])
    assert result["ok"] and result["reason"] == "up-to-date"
    assert calls == ["compose", "instructions"]


@pytest.mark.parametrize("deleted", [False, True])
def test_sync_fetches_the_selected_target_despite_a_narrow_refspec(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deleted: bool) -> None:
    records, paths, targets, overlay, calls = _pair(tmp_path, monkeypatch)
    heads = {role: _head(path) for role, path in paths.items()}
    for role, path in paths.items():
        _git(path, "config", "remote.origin.fetch",
             "+refs/heads/worktree/*:refs/remotes/origin/worktree/*")
        _git(path, "update-ref", "refs/remotes/origin/base", heads[role])
    if deleted:
        _git(paths["knowledge"], "branch", "-D", "base")
    result = worktree_sync.sync_pair(records["harness"])
    if deleted:
        assert not result["ok"] and result["reason"] == "fetch-failed"
        assert all(_head(path) == heads[role] for role, path in paths.items())
        assert overlay.read_text() == "existing setup" and calls == []
    else:
        assert result["ok"], result
        assert all(_head(path) == targets[role] for role, path in paths.items())
        assert calls == ["compose", "instructions"]


def test_legacy_sync_still_changes_only_the_selected_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import worktree_identity

    _records, paths, targets, overlay, calls = _pair(tmp_path, monkeypatch)
    original_knowledge = _head(paths["knowledge"])
    monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda value: value)
    assert worktree_ops_cli.cmd_sync(argparse.Namespace(
        worktree_id="harness", json=True, paired=False,
    )) == 0
    assert _head(paths["harness"]) == targets["harness"]
    assert _head(paths["knowledge"]) == original_knowledge
    assert overlay.read_text() == "existing setup" and calls == []


@pytest.mark.parametrize("paired", [False, True])
def test_unknown_session_ownership_blocks_sync_without_advancing_either_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], paired: bool,
) -> None:
    from agent_worktrees import worktree_identity

    _records, paths, _targets, overlay, calls = _pair(tmp_path, monkeypatch)
    heads = {role: _head(path) for role, path in paths.items()}
    monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda value: value)
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda *_a: sessions.SessionContext(
        unavailable_paths={sessions._normalize_path(str(paths["harness"]))},
    ))
    assert worktree_ops_cli.cmd_sync(argparse.Namespace(
        worktree_id="harness", json=True, paired=paired,
    )) == 1
    result = json.loads(capfd.readouterr().out)
    assert result["ok"] is False and result["reason"] == "session-observation-unavailable"
    assert all(_head(path) == heads[role] for role, path in paths.items())
    assert overlay.read_text() == "existing setup" and calls == []


@pytest.mark.parametrize("missing", ["pair_id", "pair_ref"])
def test_incomplete_pair_cannot_fall_back_to_single_repository_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], missing: str) -> None:
    from agent_worktrees import worktree_identity
    import json
    import yaml

    resolve_pair = state_root.resolve_pair
    records, paths, _targets, overlay, calls = _pair(tmp_path, monkeypatch)
    monkeypatch.setattr(state_root, "resolve_pair", resolve_pair)
    monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda value: value)
    record_path = records["harness"].yaml_path
    document = yaml.safe_load(record_path.read_text())
    document[missing] = None
    record_path.write_text(yaml.safe_dump(document))
    heads = {role: _head(path) for role, path in paths.items()}
    assert worktree_ops_cli.cmd_sync(argparse.Namespace(
        worktree_id="harness", json=True, paired=True,
    )) != 0
    result = json.loads(capfd.readouterr().out)
    assert not result["ok"] and result["reason"] == "pair-unavailable"
    assert all(_head(path) == heads[role] for role, path in paths.items())
    assert overlay.read_text() == "existing setup" and calls == []


@pytest.mark.parametrize("blocker", ["dirty", "ahead", "fetch", "active", "missing-remote"])
def test_blocked_member_preserves_both_heads_and_plugin_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocker: str) -> None:
    records, paths, targets, overlay, calls = _pair(tmp_path, monkeypatch)
    if blocker == "dirty":
        (paths["knowledge"] / "f.txt").write_text("local edits\n")
    elif blocker == "ahead":
        (paths["knowledge"] / "local.txt").write_text("local commit\n")
        _git(paths["knowledge"], "add", "local.txt")
        _git(paths["knowledge"], "commit", "-qm", "preserved local work")
    elif blocker == "fetch":
        monkeypatch.setattr(git_ops, "has_remote", lambda *args, **kwargs: True)
        def fetch(*args: Any, **kwargs: Any) -> None:
            raise git_ops.GitError(["git", "fetch"], 1, "unreachable")
        monkeypatch.setattr(git_ops, "fetch", fetch)
    elif blocker == "active":
        monkeypatch.setattr(worktree_ops_cli, "_build_active_paths", lambda *args, **kwargs: {
            str(paths["knowledge"]), str(paths["knowledge"]).replace("\\", "/"),
        })
    else:
        _git(paths["knowledge"], "remote", "remove", "origin")
        _git(paths["knowledge"], "update-ref", "refs/remotes/origin/base", targets["knowledge"])
    heads = {role: _head(path) for role, path in paths.items()}
    result = worktree_sync.sync_pair(records["harness"])
    assert not result["ok"] and result["plugins"] == "skipped"
    assert overlay.read_text() == "existing setup" and calls == []
    assert all(_head(path) == heads[role] for role, path in paths.items())


@pytest.mark.parametrize("state", [git_ops.WorktreeState.UNKNOWN, git_ops.WorktreeState.ORPHAN])
def test_tracking_completion_cannot_mask_raw_git_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: git_ops.WorktreeState) -> None:
    records, paths, _targets, overlay, calls = _pair(tmp_path, monkeypatch)
    records["knowledge"].status = "finalized"
    tracking.save_record(records["knowledge"], records["knowledge"].yaml_path)
    monkeypatch.setattr(git_ops, "_windows_observation", lambda: False)
    monkeypatch.setattr(worktree_git_facts, "apply_tracking_override",
                        _REAL_APPLY_TRACKING_OVERRIDE)
    original = git_ops.classify_worktree

    def classify(path: str | Path, *args: Any, **kwargs: Any) -> git_ops.WorktreeStateInfo:
        if str(path) == str(paths["knowledge"]):
            return git_ops.WorktreeStateInfo(state, current_branch=records["knowledge"].branch)
        return original(str(path), *args, **kwargs)

    monkeypatch.setattr(git_ops, "classify_worktree", classify)
    heads = {role: _head(path) for role, path in paths.items()}
    result = worktree_sync.sync_pair(records["harness"])
    assert not result["ok"] and state.value in result["detail"]
    assert overlay.read_text() == "existing setup" and calls == []
    assert all(_head(path) == heads[role] for role, path in paths.items())


def test_knowledge_side_sync_resolves_real_pair_in_harness_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    resolve_pair = state_root.resolve_pair
    records, paths, _targets, _overlay, calls = _pair(tmp_path, monkeypatch)
    monkeypatch.setattr(state_root, "resolve_pair", resolve_pair)
    compose = knowledge_plugins.compose_from_pair

    def compose_checked(*, cwd: str, config: cfg.Config) -> dict[str, Any]:
        pair = knowledge_plugins.resolve_pair(cwd=cwd, config=config)
        assert pair.harness_path == paths["harness"].resolve()
        assert pair.knowledge_path == paths["knowledge"].resolve()
        return compose(cwd=cwd, config=config)

    monkeypatch.setattr(knowledge_plugins, "compose_from_pair", compose_checked)
    cfg.set_active_project("knowledge")
    result = worktree_sync.sync_pair(records["knowledge"])
    assert result["ok"], result.get("detail", result)
    assert cfg.active_project() == "knowledge"
    assert calls == ["compose", "instructions"]


@pytest.mark.parametrize("policy", ["disabled", "different-knowledge"])
def test_knowledge_side_sync_reloads_fetched_policy_before_writing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: str) -> None:
    from dataclasses import replace
    import yaml

    resolve_pair = knowledge_plugins.resolve_pair
    records, paths, targets, overlay, calls = _pair(tmp_path, monkeypatch)
    load_project = cfg.load_project_config
    original_config = load_project("harness")
    path = paths["harness"]
    old = _head(path)
    _git(path, "checkout", "-q", "base")
    policy_path = path / ".agent-worktrees.yaml"
    policy_path.write_text(yaml.safe_dump({
        "compose_knowledge_plugins": policy != "disabled",
        "knowledge_repo": "other" if policy == "different-knowledge" else "knowledge",
    }))
    _git(path, "add", policy_path.name)
    _git(path, "commit", "-qm", "change incoming composition policy")
    targets["harness"] = _head(path)
    _git(path, "checkout", "-q", records["harness"].branch)
    assert _head(path) == old

    def load(name: str) -> cfg.Config:
        config = load_project(name)
        if name != "harness" or not policy_path.exists():
            return config
        incoming = yaml.safe_load(policy_path.read_text())
        return replace(
            config, knowledge_repo=incoming["knowledge_repo"],
            repos={"harness": replace(
                config.default_repo, compose_knowledge_plugins=incoming["compose_knowledge_plugins"],
            )},
        )

    monkeypatch.setattr(cfg, "load_project_config",
                        lambda name: cast(Callable[..., cfg.Config], getattr(cfg, "memoize_in_scope"))(load, name))
    monkeypatch.setattr(knowledge_plugins, "resolve_pair", resolve_pair)

    def compose(*, cwd: str, config: cfg.Config) -> dict[str, Any]:
        assert not config.default_repo.compose_knowledge_plugins
        calls.append("disabled")
        return {"action": "disabled", "paired": True}

    monkeypatch.setattr(knowledge_plugins, "compose_from_pair", compose)
    cfg.set_active_project("knowledge")
    with cast(Callable[[], AbstractContextManager[None]], getattr(cfg, "cached_load_config_scope"))():
        assert cfg.load_project_config("harness") is original_config
        result = worktree_sync.sync_pair(records["knowledge"])
        assert cfg.load_project_config("harness") is not original_config
    assert cfg.active_project() == "knowledge"
    assert all(_head(path) == targets[role] for role, path in paths.items())
    assert overlay.read_text() == "existing setup"
    if policy == "disabled":
        assert result["ok"], result
        assert calls == ["disabled", "instructions"]
    else:
        assert not result["ok"] and result["plugins"] == "failed"
        assert calls == []


def test_late_fast_forward_failure_never_recomposes_plugins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    records, paths, _targets, overlay, calls = _pair(tmp_path, monkeypatch)
    original = git_ops.fast_forward_worktree
    def advance(path: str | Path, **kwargs: Any) -> git_ops.FastForwardResult:
        if str(path) == str(paths["knowledge"]):
            return git_ops.FastForwardResult(False, "ff-failed")
        return original(path, **kwargs)
    monkeypatch.setattr(git_ops, "fast_forward_worktree", advance)
    result = worktree_sync.sync_pair(records["harness"])
    assert not result["ok"] and result["pair_results"][0]["updated"]
    assert overlay.read_text() == "existing setup" and calls == []


@pytest.mark.parametrize("role,target", [
    ("harness", "default_branch"), ("knowledge", "default_branch"), ("knowledge", "remote"),
])
def test_incoming_sync_target_change_requires_retry_before_plugin_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str, target: str) -> None:
    from dataclasses import replace

    records, paths, targets, overlay, calls = _pair(tmp_path, monkeypatch)
    load_project = cfg.load_project_config
    path = paths[role]
    _git(path, "checkout", "-q", "base")
    (path / "sync-target.txt").write_text("new-target\n")
    _git(path, "add", "sync-target.txt")
    _git(path, "commit", "-qm", "select a new synchronization target")
    targets[role] = _head(path)
    _git(path, "checkout", "-q", records[role].branch)

    def load(name: str) -> cfg.Config:
        config = load_project(name)
        if name == role and (path / "sync-target.txt").exists():
            return replace(config, repos={name: replace(config.default_repo, **cast(dict[str, Any], {target: "new-target"}))})
        return config

    monkeypatch.setattr(cfg, "load_project_config", lambda name: cast(Callable[..., cfg.Config], getattr(cfg, "memoize_in_scope"))(load, name))
    with cast(Callable[[], AbstractContextManager[None]], getattr(cfg, "cached_load_config_scope"))():
        for name in paths:
            cfg.load_project_config(name)
        result = worktree_sync.sync_pair(records["knowledge"])
    assert not result["ok"] and result["reason"] == "pair-sync-policy-changed"
    assert "retry Sync" in result["detail"]
    assert all(_head(path) == targets[name] for name, path in paths.items())
    assert len(result["pair_results"]) == 2
    assert overlay.read_text() == "existing setup" and calls == []


def test_pair_sync_cannot_race_a_member_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import launch_admission

    records, paths, _targets, overlay, calls = _pair(tmp_path, monkeypatch)
    heads = {role: _head(path) for role, path in paths.items()}
    with launch_admission.guard(records["knowledge"].yaml_path):
        result = worktree_sync.sync_pair(records["harness"])
    assert not result["ok"] and "admission is busy" in result["detail"]
    assert overlay.read_text() == "existing setup" and calls == []
    assert all(_head(path) == heads[role] for role, path in paths.items())


@pytest.mark.parametrize("failure", ["composition", "instructions"])
def test_local_preparation_failure_is_not_reported_as_success_or_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    records, paths, targets, _overlay, calls = _pair(tmp_path, monkeypatch)
    if failure == "composition":
        monkeypatch.setattr(knowledge_plugins, "compose_from_pair", lambda **kwargs: {
            "paired": False, "action": "no-op", "pair_error": "pair changed",
        })
    else:
        monkeypatch.setattr(local_cache_refresh, "prepare_for_launch",
                            lambda *args, **kwargs: SimpleNamespace(status="failed", detail="copy refused"))
    result = worktree_sync.sync_pair(records["harness"])
    assert not result["ok"] and result["plugins"] == "failed"
    assert all(_head(path) == targets[role] for role, path in paths.items())
    assert calls == ([] if failure == "composition" else ["compose"])


@pytest.mark.parametrize("blocked", [False, True])
def test_streamed_sync_retains_complete_pair_result_and_reports_before_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], blocked: bool,
) -> None:
    from agent_worktrees import worktree_identity

    _records, paths, targets, overlay, calls = _pair(tmp_path, monkeypatch)
    if blocked:
        monkeypatch.setattr(local_cache_refresh, "prepare_for_launch",
                            lambda *args, **kwargs: SimpleNamespace(
                                status="failed", detail="instruction copy refused",
                            ))
    monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda value: value)
    fetch = git_ops.fetch
    before_fetch: list[dict[str, Any]] = []

    def observe_fetch(*args: Any, **kwargs: Any) -> None:
        before_fetch.extend(json.loads(line) for line in capfd.readouterr().out.splitlines())
        assert any(frame.get("type") == "progress" for frame in before_fetch)
        assert not any(frame.get("type") in {"done", "error"} for frame in before_fetch)
        return fetch(*args, **kwargs)

    monkeypatch.setattr(git_ops, "fetch", observe_fetch)
    result_code = worktree_ops_cli.cmd_sync(argparse.Namespace(
        worktree_id="harness", json=True, paired=True, stream=True,
    ))
    frames = before_fetch + [json.loads(line) for line in capfd.readouterr().out.splitlines()]
    terminal = frames[-1]
    assert terminal["type"] == ("error" if blocked else "done")
    assert result_code == (1 if blocked else 0)
    result = terminal["result"]
    assert result["ok"] is not blocked
    assert result["updated"] is not blocked
    assert len(result["pair_results"]) == 2
    assert all(member["updated"] for member in result["pair_results"])
    assert result["plugins"] == ("failed" if blocked else "ready")
    if blocked:
        assert result["reason"] == "plugin-preparation-failed"
        assert result["detail"] == "instruction copy refused"
    assert all(_head(path) == targets[role] for role, path in paths.items())
    assert overlay.read_text() == "updated setup"
    assert calls == (["compose"] if blocked else ["compose", "instructions"])


def test_sync_stream_requires_json_before_loading_configuration(monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    def unexpected() -> None:
        pytest.fail("invalid progress syntax must fail before loading configuration")

    monkeypatch.setattr(cfg, "load_config", unexpected)
    assert worktree_ops_cli.cmd_sync(argparse.Namespace(stream=True, json=False)) == 2
    output = capfd.readouterr()
    assert output.out == "" and "--stream requires --json" in output.err


def test_sync_stream_parser_remains_strict() -> None:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    worktree_ops_cli.add_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["sync", "--stream", "--json", "--worktree-id", "example"])
    assert args.stream and args.json and args.worktree_id == "example"
    for option in ("--streaming", "--str"):
        with pytest.raises(SystemExit) as failure:
            parser.parse_args(["sync", option, "--json"])
        assert failure.value.code == 2


def test_sync_stream_matches_the_complete_baseline_json_envelope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cfg, "load_config", lambda: SimpleNamespace(default_repo=object()))
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    assert worktree_ops_cli.cmd_sync(argparse.Namespace(
        stream=False, json=True, worktree_id="missing",
    )) == 1
    baseline = json.loads(capfd.readouterr().out)
    assert worktree_ops_cli.cmd_sync(argparse.Namespace(
        stream=True, json=True, worktree_id="missing",
    )) == 1
    frames = [json.loads(line) for line in capfd.readouterr().out.splitlines()]
    assert frames[-1]["type"] == "error"
    assert frames[-1]["result"] == baseline
    assert worktree_ops_cli.cmd_sync(argparse.Namespace(
        stream=False, json=False, worktree_id="missing",
    )) == 1
    assert capfd.readouterr().out == "missing: not-found\n"


@pytest.mark.parametrize("blocked", [False, True])
def test_real_cli_pair_stream_matches_the_entire_ordinary_result(tmp_path: Path, blocked: bool) -> None:
    import sys
    import textwrap

    from agent_procutil.owned_process import run_caller_owned

    script = textwrap.dedent("""
        import argparse,json,sys
        from pathlib import Path
        import pytest
        from test_worktree_sync import _pair,_head
        from test_squash_abort import _git
        from agent_worktrees import git_ops,output,worktree_identity,worktree_ops_cli
        blocked=sys.argv[2]=='True'
        parser=argparse.ArgumentParser(allow_abbrev=False)
        worktree_ops_cli.add_parsers(parser.add_subparsers(dest='command'))
        with pytest.MonkeyPatch.context() as patch:
            records,paths,targets,overlay,calls=_pair(Path(sys.argv[1]),patch)
            patch.setattr(worktree_identity,'_resolve_worktree_id',lambda value:value)
            original_heads={role:_head(path) for role,path in paths.items()}
            original_file=(paths['harness']/'f.txt').read_bytes()
            if blocked:
                advance=git_ops.fast_forward_worktree
                def refuse(path,**kwargs):
                    if str(path)==str(paths['knowledge']):
                        return git_ops.FastForwardResult(False,'ff-failed')
                    return advance(path,**kwargs)
                patch.setattr(git_ops,'fast_forward_worktree',refuse)
            else:
                for role,path in paths.items():
                    _git(path,'update-ref','refs/heads/worktree/'+role,targets[role])
                    _git(path,'read-tree',targets[role])
                    (path/'f.txt').write_text('new\\n')
            arguments=['sync','--paired','--json','--worktree-id','harness']
            with output.capture_json_output() as captured:
                baseline_code=worktree_ops_cli.cmd_sync(parser.parse_args(arguments))
            baseline=json.loads(captured.getvalue())
            if blocked:
                assert _head(paths['harness'])==targets['harness']
                assert _head(paths['knowledge'])==original_heads['knowledge']
                _git(paths['harness'],'update-ref','refs/heads/worktree/harness',
                     original_heads['harness'])
                _git(paths['harness'],'read-tree',original_heads['harness'])
                (paths['harness']/'f.txt').write_bytes(original_file)
            with output.capture_json_output() as captured:
                streamed_code=worktree_ops_cli.cmd_sync(parser.parse_args([*arguments,'--stream']))
            frames=[json.loads(line) for line in captured.getvalue().splitlines()]
            heads={role:_head(path) for role,path in paths.items()}
        print(json.dumps(dict(baseline=baseline,frames=frames,
                              baseline_code=baseline_code,streamed_code=streamed_code,
                              heads=heads,targets=targets,original_heads=original_heads)))
    """)
    result = run_caller_owned(
        [sys.executable, "-B", "-c", script, str(tmp_path), str(blocked)],
        cwd=str(Path(__file__).parent), timeout=25,
        max_stdout_bytes=128 * 1024, max_stderr_bytes=64 * 1024,
    )
    assert result.returncode == 0, result.stderr
    evidence = json.loads(result.stdout)
    terminal = evidence["frames"][-1]
    assert terminal["result"] == evidence["baseline"]
    assert evidence["baseline_code"] == evidence["streamed_code"] == (1 if blocked else 0)
    assert terminal["type"] == ("error" if blocked else "done")
    native = terminal["result"]
    assert native["version"] == 1 and len(native["pair_results"]) == 2
    assert native["ok"] is not blocked
    if blocked:
        assert native["pair_results"][0]["updated"] and not native["pair_results"][1]["updated"]
        assert native["plugins"] == "skipped" and native["reason"] == "pair-sync-blocked"
        assert evidence["heads"]["harness"] == evidence["targets"]["harness"]
        assert evidence["heads"]["knowledge"] == evidence["original_heads"]["knowledge"]
    else:
        assert not native["updated"] and native["reason"] == "up-to-date"
        assert native["plugins"] == "ready" and evidence["heads"] == evidence["targets"]


def test_sync_stream_malformed_tracking_has_a_terminal_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cfg, "load_config", lambda: SimpleNamespace(default_repo=object()))
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    (tmp_path / "selected.yaml").write_text("[]")
    assert worktree_ops_cli.cmd_sync(argparse.Namespace(
        stream=True, json=True, worktree_id="selected",
    )) == 1
    frames = [json.loads(line) for line in capfd.readouterr().out.splitlines()]
    assert frames[-1]["type"] == "error"
    assert frames[-1]["result"]["ok"] is False
    assert "YAML mapping" in frames[-1]["result"]["detail"]


def test_sync_stream_does_not_retry_a_failed_terminal_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import sys

    class Output(io.StringIO):
        terminal_attempts = 0

        def write(self, text: str) -> int:
            if '"type": "error"' in text:
                self.terminal_attempts += 1
                raise OSError("fixture stdout write is unconfirmed")
            return super().write(text)

    output = Output()
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setattr(sys, "__stdout__", output)
    monkeypatch.setattr(cfg, "load_config", lambda: SimpleNamespace(default_repo=object()))
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    with pytest.raises(OSError, match="stdout write is unconfirmed"):
        worktree_ops_cli.cmd_sync(argparse.Namespace(
            stream=True, json=True, worktree_id="missing",
        ))
    assert output.terminal_attempts == 1


def test_sync_stream_shutdown_flush_never_replays_a_failed_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import sys


    class Raw(io.RawIOBase):
        failing = True

        def __init__(self) -> None:
            super().__init__()
            self.attempts: list[bytes] = []

        def writable(self) -> bool:
            return True

        def write(self, data: Buffer) -> int:
            self.attempts.append(bytes(data))
            if self.failing:
                raise OSError("fixture buffered flush failed")
            return len(bytes(data))

    raw = Raw()
    stream = io.TextIOWrapper(io.BufferedWriter(raw), encoding="utf-8")
    native_attempts = []
    native_write = os.write

    def fail_native_stdout(fd: int, payload: bytes) -> int:
        if fd == 1:
            native_attempts.append(payload)
            raise OSError("fixture unbuffered write failed")
        return native_write(fd, payload)

    frame = {"type": "error", "message": "fixture refusal"}
    try:
        with monkeypatch.context() as patch:
            patch.setattr(sys, "stdout", stream)
            patch.setattr(sys, "__stdout__", stream)
            patch.setattr(os, "write", fail_native_stdout)
            progress = _progress()
            with pytest.raises((OSError, SystemExit)):
                progress._write(frame)
            raw.failing = False
            stream.flush()
            assert raw.attempts == []
            with pytest.raises((OSError, SystemExit)):
                progress.stage("must not write after failure")
            assert len(native_attempts) == 1
            assert json.loads(native_attempts[0]) == frame
    finally:
        raw.failing = False
        stream.close()


@pytest.mark.parametrize("selector", ["tail", "../invalid"])
def test_streamed_sync_selector_refusal_is_a_terminal_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], selector: str) -> None:
    monkeypatch.setattr(cfg, "load_config", lambda: SimpleNamespace(default_repo=object()))
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    for name in ("first-tail", "second-tail"):
        (tmp_path / f"{name}.yaml").write_text("{}")
    assert worktree_ops_cli.cmd_sync(argparse.Namespace(
        stream=True, json=True, worktree_id=selector,
    )) == 1
    frames = [json.loads(line) for line in capfd.readouterr().out.splitlines()]
    assert frames[-1]["type"] == "error"
    result = frames[-1]["result"]
    assert result["worktree_id"] == selector and result["ok"] is False
    assert result["reason"] == "worktree-id-rejected"
    assert ("Ambiguous short ID" if selector == "tail" else "Invalid worktree ID") in result["detail"]
    assert result["outcome"] == "not-started"


def test_streamed_sync_batch_exception_retains_completed_results(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    records = []
    for name in ("first", "interrupted", "unstarted"):
        path = tmp_path / name
        path.mkdir()
        records.append(SimpleNamespace(
            worktree_id=name, repo="example", kind="session", worktree_path=str(path),
            pair_id=None, pair_ref=None,
        ))
    monkeypatch.setattr(cfg, "load_config", lambda: SimpleNamespace(
        default_repo=SimpleNamespace(remote="origin", anchor=str(tmp_path)),
    ))
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(tracking, "list_records", lambda *args, **kwargs: records)
    monkeypatch.setattr(git_ops, "has_remote", lambda *args, **kwargs: False)
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda *args: None)
    monkeypatch.setattr(worktree_ops_cli, "_build_active_paths", lambda *args, **kwargs: set())
    completed = {"worktree_id": "first", "updated": True, "reason": "updated", "behind": 1}
    calls = []

    def synchronize(record: tracking.WorktreeRecord, *_args: Any) -> dict[str, Any]:
        calls.append(record.worktree_id)
        if record.worktree_id != "first":
            raise OSError("fixture checkout disappeared")
        return completed

    monkeypatch.setattr(worktree_ops_cli._core(), "_sync_one_record", synchronize)
    assert worktree_ops_cli.cmd_sync(argparse.Namespace(
        stream=True, json=True, worktree_id=None,
    )) == 1
    frames = [json.loads(line) for line in capfd.readouterr().out.splitlines()]
    assert frames[-1]["type"] == "error"
    results = frames[-1]["result"]["results"]
    assert results[0] == completed
    assert results[1] == {
        "worktree_id": "interrupted", "ok": False, "reason": "sync-interrupted",
        "detail": "fixture checkout disappeared", "outcome": "unknown",
    }
    assert calls == ["first", "interrupted"]


def test_sync_stream_waiting_frames_stop_before_the_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import sys
    import threading

    from agent_worktrees import sync_progress

    received = threading.Event()

    class Output(io.StringIO):
        def write(self, text: str) -> int:
            written = super().write(text)
            if "Waiting: fixture fetch" in text:
                received.set()
            return written

    output = Output()
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setattr(sys, "__stdout__", output)
    monkeypatch.setattr(sync_progress, "HEARTBEAT_SECONDS", 0.01)
    with _progress() as progress:
        progress.stage("fixture fetch")
        try:
            assert received.wait(2), "the operation owner must report its current wait"
        finally:
            progress.finish({"updated": False, "reason": "up-to-date"})
    frames = [json.loads(line) for line in output.getvalue().splitlines()]
    assert any(frame.get("msg") == "Waiting: fixture fetch" for frame in frames)
    assert frames[-1]["type"] == "done"
    assert progress._thread is not None and not progress._thread.is_alive()


def test_sync_stream_real_parser_process_retains_pair_result(tmp_path: Path) -> None:
    import sys
    import textwrap

    from agent_procutil.owned_process import run_caller_owned

    script = textwrap.dedent("""
        import argparse
        import sys
        from pathlib import Path
        import pytest
        from test_worktree_sync import _pair
        from agent_worktrees import worktree_identity, worktree_ops_cli
        parser = argparse.ArgumentParser(allow_abbrev=False)
        worktree_ops_cli.add_parsers(parser.add_subparsers(dest="command"))
        args = parser.parse_args(sys.argv[2:])
        with pytest.MonkeyPatch.context() as patch:
            _pair(Path(sys.argv[1]), patch)
            patch.setattr(worktree_identity, "_resolve_worktree_id", lambda value: value)
            code = worktree_ops_cli.cmd_sync(args)
        raise SystemExit(code)
    """)
    result = run_caller_owned(
        [sys.executable, "-c", script, str(tmp_path),
         "sync", "--stream", "--json", "--paired", "--worktree-id", "harness"],
        cwd=str(Path(__file__).parent), timeout=30,
        max_stdout_bytes=128 * 1024, max_stderr_bytes=64 * 1024,
    )
    assert result.returncode == 0, result.stderr
    frames = [json.loads(line) for line in result.stdout.splitlines()]
    assert frames[0]["type"] == "progress"
    terminal = frames[-1]
    assert terminal["type"] == "done"
    assert terminal["result"]["ok"] and terminal["result"]["plugins"] == "ready"
    assert len(terminal["result"]["pair_results"]) == 2


def test_unpaired_sync_propagates_fetch_failure_instead_of_reporting_stale_up_to_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = _make_repo(tmp_path)
    wt_dir = tmp_path / "wt-unpaired"
    shutil.copytree(repo_dir, wt_dir)
    tracking_dir = tmp_path / "tracking"
    tracking_dir.mkdir()
    local_machine = cast(Callable[[], str], getattr(cfg, "detect_machine"))()
    rec = tracking.WorktreeRecord(
        worktree_id="wt-unpaired",
        branch="worktree/wt-unpaired",
        worktree_path=str(wt_dir),
        repo="demo",
        machine=local_machine,
        platform=cast(Callable[[], str], getattr(cfg, "detect_platform"))(),
        started_at="2026-01-01T00:00:00",
        last_resumed_at="",
        resume_count=0,
        title=None,
        status="active",
        completed_at=None,
    )
    yaml_path = tracking_dir / "wt-unpaired.yaml"
    yaml_path.write_text("id: wt-unpaired\n", encoding="utf-8")

    fake_repo = SimpleNamespace(remote="origin", anchor=repo_dir, default_branch="main")
    fake_cfg = SimpleNamespace(default_repo=fake_repo, machine=local_machine)
    monkeypatch.setattr(cfg, "load_config", lambda: fake_cfg)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a: tracking_dir)
    monkeypatch.setattr(tracking, "load_record", lambda _p: rec)
    monkeypatch.setattr(git_ops, "has_remote", lambda _r, cwd=None: True)

    def _boom(_remote: str, cwd: Path | None = None, branch: str | None = None) -> None:
        assert branch == "main"
        raise git_ops.GitError(["git", "fetch"], 128, "network unreachable")

    monkeypatch.setattr(git_ops, "fetch", _boom)
    monkeypatch.setattr(
        sessions,
        "scan_sessions_fast",
        lambda _recs: SimpleNamespace(unavailable_paths=set()),
    )
    monkeypatch.setattr(worktree_ops_cli, "_build_active_paths", lambda *_a, **_kw: set())
    from agent_worktrees import output as aw_output, worktree_identity

    monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda value: value)
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(aw_output, "_json_output", captured.append)
    args = argparse.Namespace(worktree_id="wt-unpaired", paired=True, json=True, stream=False)
    rc = worktree_sync.cmd_sync(args)
    assert rc == 1
    assert len(captured) == 1
    payload = captured[0]
    assert payload["ok"] is False
    assert payload["reason"] == "fetch-failed"
    assert "network unreachable" in str(payload["fetch_error"])

    # When no remote is configured on a drifted unpaired worktree, branch-identity
    # guard MUST still refuse BEFORE _sync_one_record can mutate Git.
    captured.clear()
    called_sync_one: list[object] = []
    monkeypatch.setattr(git_ops, "has_remote", lambda _r, cwd=None: False)

    def _unexpected_sync_one(*_a: Any, **_kw: Any) -> dict[str, Any]:
        called_sync_one.append(True)
        return {"worktree_id": "wt-unpaired", "updated": True, "reason": "updated"}

    core_mod = worktree_ops_cli._core()
    monkeypatch.setattr(worktree_ops_cli, "_sync_one_record", _unexpected_sync_one)
    monkeypatch.setattr(core_mod, "_sync_one_record", _unexpected_sync_one)
    rc_no_remote_drift = worktree_sync.cmd_sync(args)
    assert rc_no_remote_drift == 1
    assert called_sync_one == []
    assert len(captured) == 1
    assert captured[0]["ok"] is False and captured[0]["reason"] == "branch-drift"

    # When no remote is configured and branch identity matches, unpaired sync
    # MUST NOT emit fetch_verified=True.
    captured.clear()
    monkeypatch.setattr(
        git_ops,
        "classify_worktree",
        lambda *_a, **_kw: SimpleNamespace(current_branch="worktree/wt-unpaired", branch_drift=False, behind=0),
    )
    monkeypatch.setattr(
        worktree_git_facts,
        "apply_tracking_override",
        lambda _rec, raw: raw,
    )
    def _up_to_date(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {"worktree_id": "wt-unpaired", "updated": False, "reason": "up-to-date", "behind": 0}

    monkeypatch.setattr(worktree_ops_cli, "_sync_one_record", _up_to_date)
    monkeypatch.setattr(core_mod, "_sync_one_record", _up_to_date)
    rc_no_remote = worktree_sync.cmd_sync(args)
    assert rc_no_remote == 0
    assert len(captured) == 1
    assert captured[0].get("fetch_verified") is not True

    # When branch drift is detected on an unpaired worktree with a remote, refuse BEFORE mutating Git!
    captured.clear()
    called_sync_one.clear()
    monkeypatch.setattr(git_ops, "has_remote", lambda _r, cwd=None: True)
    monkeypatch.setattr(git_ops, "fetch", lambda _r, cwd=None, branch=None: None)
    monkeypatch.setattr(
        git_ops,
        "classify_worktree",
        lambda *_a, **_kw: SimpleNamespace(current_branch="other-branch", branch_drift=True, behind=2),
    )
    monkeypatch.setattr(worktree_ops_cli, "_sync_one_record", _unexpected_sync_one)
    monkeypatch.setattr(core_mod, "_sync_one_record", _unexpected_sync_one)
    rc_drift = worktree_sync.cmd_sync(args)
    assert rc_drift == 1
    assert called_sync_one == []
    assert len(captured) == 1
    assert captured[0]["ok"] is False and captured[0]["reason"] == "branch-drift"


@pytest.mark.parametrize("deleted", [False, True])
def test_unpaired_sync_fetches_default_branch_despite_narrow_refspec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deleted: bool,
) -> None:
    from agent_worktrees import local_cache_refresh, output as aw_output, worktree_identity

    remote_dir = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(remote_dir))
    seed_dir = tmp_path / "seed"
    _git(tmp_path, "clone", str(remote_dir), str(seed_dir))
    _git(seed_dir, "config", "user.email", "test@example.com")
    _git(seed_dir, "config", "user.name", "Test")
    (seed_dir / "file.txt").write_text("v1\n", encoding="utf-8")
    _git(seed_dir, "add", "file.txt")
    _git(seed_dir, "commit", "-m", "v1")
    _git(seed_dir, "push", "-u", "origin", "main")

    anchor_dir = tmp_path / "anchor"
    _git(tmp_path, "clone", str(remote_dir), str(anchor_dir))
    _git(anchor_dir, "config", "user.email", "test@example.com")
    _git(anchor_dir, "config", "user.name", "Test")
    wt_dir = tmp_path / "wt-narrow"
    _git(anchor_dir, "worktree", "add", "-b", "worktree/wt-narrow", str(wt_dir), "origin/main")

    def _rev_parse_head(path: Path) -> str:
        import subprocess

        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=path, check=True, capture_output=True, text=True,
        ).stdout.strip()

    initial_head = _rev_parse_head(wt_dir)

    # Configure a narrow fetch refspec that EXCLUDES the default branch `main`.
    _git(anchor_dir, "config", "remote.origin.fetch", "+refs/heads/worktree/*:refs/remotes/origin/worktree/*")
    if deleted:
        _git(seed_dir, "checkout", "--orphan", "other")
        (seed_dir / "other.txt").write_text("keep\n", encoding="utf-8")
        _git(seed_dir, "add", "other.txt")
        _git(seed_dir, "commit", "-m", "other")
        _git(seed_dir, "push", "-u", "origin", "other")
        _git(tmp_path, "--git-dir", str(remote_dir), "symbolic-ref", "HEAD", "refs/heads/other")
        _git(seed_dir, "push", "origin", ":main")
        target_sha = initial_head
    else:
        (seed_dir / "file.txt").write_text("v2\n", encoding="utf-8")
        _git(seed_dir, "add", "file.txt")
        _git(seed_dir, "commit", "-m", "v2")
        _git(seed_dir, "push", "origin", "main")
        target_sha = _rev_parse_head(seed_dir)

    tracking_dir = tmp_path / "tracking"
    tracking_dir.mkdir()
    local_machine = cast(Callable[[], str], getattr(cfg, "detect_machine"))()
    rec = tracking.WorktreeRecord(
        worktree_id="wt-narrow",
        branch="worktree/wt-narrow",
        worktree_path=str(wt_dir),
        repo="demo",
        machine=local_machine,
        platform=cast(Callable[[], str], getattr(cfg, "detect_platform"))(),
        started_at="2026-01-01T00:00:00",
        last_resumed_at="",
        resume_count=0,
        title=None,
        status="active",
        completed_at=None,
    )
    (tracking_dir / "wt-narrow.yaml").write_text("id: wt-narrow\n", encoding="utf-8")
    fake_repo = SimpleNamespace(remote="origin", anchor=anchor_dir, default_branch="main")
    fake_cfg = SimpleNamespace(default_repo=fake_repo, machine=local_machine)
    monkeypatch.setattr(cfg, "load_config", lambda: fake_cfg)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a: tracking_dir)
    monkeypatch.setattr(tracking, "load_record", lambda _p: rec)
    monkeypatch.setattr(tracking, "record_repo_fetch_confirmed", lambda _r: None)
    monkeypatch.setattr(
        sessions,
        "scan_sessions_fast",
        lambda _recs: SimpleNamespace(unavailable_paths=set()),
    )
    monkeypatch.setattr(worktree_ops_cli, "_build_active_paths", lambda *_a, **_kw: set())
    monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda value: value)
    monkeypatch.setattr(
        local_cache_refresh,
        "prepare_for_launch",
        lambda *_a, **_kw: SimpleNamespace(status="ready", detail=""),
    )
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(aw_output, "_json_output", captured.append)

    rc = worktree_sync.cmd_sync(
        argparse.Namespace(worktree_id="wt-narrow", paired=True, json=True, stream=False)
    )
    assert len(captured) == 1
    res = captured[0]
    if deleted:
        assert rc == 1
        assert res["ok"] is False and res["reason"] == "fetch-failed"
        assert res.get("fetch_verified") is not True
        assert _rev_parse_head(wt_dir) == initial_head
    else:
        assert rc == 0, res
        assert res.get("fetch_verified") is True
        assert res["updated"] is True and res["reason"] == "updated"
        assert _rev_parse_head(wt_dir) == target_sha

        # Calling with --require-verified-sync WITHOUT --paired MUST still run plugin
        # preparation and fail closed when preparation fails.
        captured.clear()
        monkeypatch.setattr(
            local_cache_refresh,
            "prepare_for_launch",
            lambda *_a, **_kw: SimpleNamespace(status="failed", detail="plugin prep refused"),
        )
        rc_unprep = worktree_sync.cmd_sync(
            argparse.Namespace(
                worktree_id="wt-narrow",
                paired=False,
                require_verified_sync=True,
                json=True,
                stream=False,
            )
        )
        assert rc_unprep == 1
        assert len(captured) == 1
        assert captured[0]["ok"] is False
        assert captured[0]["reason"] == "plugin-preparation-failed"
        assert captured[0]["plugins"] == "failed"

        # Reloaded post-sync config MUST be passed to prepare_for_launch (not stale pre-sync config).
        captured.clear()
        seen_configs: list[Any] = []
        reloaded_cfg = SimpleNamespace(
            default_repo=fake_repo, machine=local_machine, marker="reloaded-after-sync"
        )
        load_calls = {"n": 0}

        def _load_config_advancing() -> Any:
            load_calls["n"] += 1
            return fake_cfg if load_calls["n"] == 1 else reloaded_cfg

        monkeypatch.setattr(cfg, "load_config", _load_config_advancing)
        def _record_prepare(_path: Path, config: Any = None) -> SimpleNamespace:
            seen_configs.append(config)
            return SimpleNamespace(status="ready", detail="")

        monkeypatch.setattr(local_cache_refresh, "prepare_for_launch", _record_prepare)
        rc_reload = worktree_sync.cmd_sync(
            argparse.Namespace(
                worktree_id="wt-narrow", paired=False, require_verified_sync=True, json=True, stream=False,
            )
        )
        assert rc_reload == 0
        assert seen_configs == [reloaded_cfg]

        # When per-worktree launch_admission is occupied, unpaired verified sync MUST return
        # a typed launch-admission-busy refusal without mutating Git.
        from contextlib import contextmanager
        from agent_worktrees import launch_admission

        guarded_paths: list[Path] = []

        @contextmanager
        def _busy_guard(path: Path, **_kw: Any) -> Any:
            guarded_paths.append(path)
            raise launch_admission.LaunchAdmissionBusy("occupied by concurrent launch")
            yield

        captured.clear()
        monkeypatch.setattr(launch_admission, "guard", _busy_guard)
        rc_busy = worktree_sync.cmd_sync(
            argparse.Namespace(
                worktree_id="wt-narrow", paired=False, require_verified_sync=True, json=True, stream=False,
            )
        )
        assert guarded_paths == [rec.yaml_path]
        assert rc_busy == 1
        assert len(captured) == 1
        assert captured[0]["ok"] is False
        assert captured[0]["reason"] == "launch-admission-busy"

        # A record belonging to another execution platform MUST be refused under the
        # admission guard BEFORE Git mutation or plugin preparation!
        monkeypatch.undo()
        monkeypatch.setattr(cfg, "load_config", lambda: fake_cfg)
        monkeypatch.setattr(cfg, "tracking_dir", lambda *_a: tracking_dir)
        foreign_rec = tracking.WorktreeRecord(
            worktree_id="wt-narrow",
            branch="worktree/wt-narrow",
            worktree_path=str(wt_dir),
            repo="demo",
            machine="test",
            platform="wsl" if rec.platform != "wsl" else "windows",
            started_at="2026-01-01T00:00:00",
            last_resumed_at="",
            resume_count=0,
            title=None,
            status="active",
            completed_at=None,
        )
        monkeypatch.setattr(tracking, "load_record", lambda _p: foreign_rec)
        monkeypatch.setattr(tracking, "record_repo_fetch_confirmed", lambda _r: None)
        monkeypatch.setattr(
            sessions,
            "scan_sessions_fast",
            lambda _recs: SimpleNamespace(unavailable_paths=set()),
        )
        monkeypatch.setattr(worktree_ops_cli, "_build_active_paths", lambda *_a, **_kw: set())
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda value: value)
        foreign_sync_calls: list[bool] = []

        def _fail_if_mutated(*_a: Any, **_kw: Any) -> dict[str, Any]:
            foreign_sync_calls.append(True)
            return {"worktree_id": "wt-narrow", "updated": True, "reason": "updated"}

        core_mod = worktree_ops_cli._core()
        monkeypatch.setattr(worktree_ops_cli, "_sync_one_record", _fail_if_mutated)
        monkeypatch.setattr(core_mod, "_sync_one_record", _fail_if_mutated)
        captured.clear()
        monkeypatch.setattr(aw_output, "_json_output", captured.append)
        rc_foreign = worktree_sync.cmd_sync(
            argparse.Namespace(
                worktree_id="wt-narrow", paired=False, require_verified_sync=True, json=True, stream=False,
            )
        )
        assert rc_foreign == 1
        assert foreign_sync_calls == []
        assert len(captured) == 1
        assert captured[0]["ok"] is False
        assert captured[0]["reason"] == "record-mutation-refused"
