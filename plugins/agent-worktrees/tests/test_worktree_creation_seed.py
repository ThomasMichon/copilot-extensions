"""New creation stages one intent; returned plans do not consume or duplicate it."""

from __future__ import annotations

from dataclasses import replace
from collections.abc import Callable
import argparse
from pathlib import Path
from types import SimpleNamespace
import json
import re
import socket
from typing import Any, cast

import pytest

import agent_worktrees.__main__ as m
from agent_worktrees import activity, config as cfg, git_ops, state_root, worktree_creation
from agent_worktrees.creation_contracts import ConfigPlatform
from agent_worktrees.launch_preflight import LaunchPreflight


def _create_config(tmp_path: Path) -> cfg.Config:
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    config = cfg.Config(
        srcroot=str(tmp_path),
        machine="test",
        platform=cast(ConfigPlatform, cfg).detect_platform(),
        repo_name="demo-repo",
        repos={
            "demo-repo": cfg.RepoConfig(
                anchor=str(anchor),
                worktree_root=str(tmp_path / "worktrees"),
            )
        },
    )
    project_dir = cfg.project_dir(config.repo_name)
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "config.yaml").write_text(json.dumps({
        "repo_name": config.repo_name, "machine": config.machine, "platform": config.platform,
        "repos": {config.repo_name: {
            "anchor": str(anchor), "worktree_root": config.default_repo.worktree_root,
        }},
    }), encoding="utf-8")
    return config


def _stub_create_worktree_core_internals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: cfg.Config,
) -> None:
    monkeypatch.setattr(git_ops, "resolve_start_point", lambda *_a, **_k: "HEAD")
    monkeypatch.setattr(
        m, "_prepare_worktree_source", lambda *_a, **_k: SimpleNamespace(start_point="HEAD"),
    )
    monkeypatch.setattr(
        git_ops, "create_worktree",
        lambda _anchor, path, *_a, **_k: Path(path).mkdir(parents=True, exist_ok=True),
    )
    monkeypatch.setattr(m.permissions, "clone_permissions", lambda *_a: False)
    monkeypatch.setattr(m.permissions, "ensure_trusted_folder", lambda *_a: False)
    monkeypatch.setattr(activity, "log_event", lambda *_a, **_k: None)
    monkeypatch.setattr(
        state_root,
        "resolve_state_root",
        lambda config, cwd=None: state_root.StateRoot(
            path=None, source="knowledge_repo", repo="", stateless=False,
            requires_external=False, bound=False, error=None,
        ),
    )
    monkeypatch.setattr(
        m, "_launch_profile_selection",
        lambda *_a, **_k: SimpleNamespace(profile=None, assignment=None),
    )
    monkeypatch.setattr(m, "_reflect_assignment", lambda *_a, **_k: None)
    monkeypatch.setattr(m, "_build_launch_cmd", lambda *_a, **_k: ["copilot"])
    monkeypatch.setattr(m, "_repo_session_env", lambda *_a, **_k: {})
    monkeypatch.setattr(m, "_build_env", lambda *_a, **_k: {})
    monkeypatch.setattr(m, "_apply_assignment_env", lambda env, _selection: env)
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: config)


def test_create_worktree_core_does_not_embed_pending_seed_in_its_own_launch_cmd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-owner invariant: this plan's own `cmd` must NOT also carry
    `--interactive <pending_seed>` -- only the Picker's real delivery point
    (the later --worktree-id re-resolve) does, so there is never a window
    where both this plan's direct execution AND a later fallback claim
    could deliver the same prompt twice."""
    config = _create_config(tmp_path)
    tracking_path = cfg.project_dir(config.repo_name) / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tracking_path)
    _stub_create_worktree_core_internals(monkeypatch, tmp_path, config)

    result = worktree_creation._create_worktree_core(config, pending_seed="do the thing")

    assert "--interactive" not in result["launch"]["cmd"]


@pytest.mark.parametrize("drift", [False, True])
def test_new_creation_retains_checked_profile_through_both_staging_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drift: bool,
) -> None:
    from agent_worktrees import application_admission, copilot_plugin_profile, guarded_anchors, local_cache_refresh, tracking
    from agent_worktrees.worktree_creation import LaunchSeedStagingFailure

    config = _create_config(tmp_path)
    tracking_path = cfg.project_dir(config.repo_name) / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tracking_path)
    _stub_create_worktree_core_internals(monkeypatch, tmp_path, config)
    preflight = LaunchPreflight(checked_profile="checked-input")
    monkeypatch.setattr(m, "_preflight_launch", lambda *a, **kw: preflight)
    staged: list[tuple[str, cfg.Config, str]] = []
    received: list[str] = []

    def observe(
        config_arg: cfg.Config, *, source: str, checked_profile: str,
    ) -> LaunchPreflight:
        assert config_arg is config and checked_profile == "checked-input"
        received.append(source)
        return LaunchPreflight(checked_profile=checked_profile)

    def prepare(path: str, *, config: cfg.Config, checked_profile: str) -> dict[str, str]:
        staged.append((str(path), config, checked_profile))
        if drift and len(staged) == 2:
            raise RuntimeError("profile changed after application admission")
        return {"action": "no-op"}

    monkeypatch.setattr(copilot_plugin_profile, "prepare_checkout", prepare)
    monkeypatch.setattr(application_admission, "new_application_preflight", observe)
    monkeypatch.setattr(guarded_anchors, "prepare", lambda *a: None)
    monkeypatch.setattr(local_cache_refresh, "refresh_local_cache", lambda *a, **kw:
                        local_cache_refresh.RefreshResult("ready"))
    if drift:
        monkeypatch.setattr(m, "_build_launch_cmd", lambda *a, **kw: pytest.fail("unobserved roster launch"))
        with pytest.raises(LaunchSeedStagingFailure, match="profile changed"):
            worktree_creation._create_worktree_core(config)
        assert len(tracking.list_records(tracking_path)) == 1
        assert received == []
    else:
        result = worktree_creation._create_worktree_core(config)
        assert staged == [(result["worktree"]["path"], config, "checked-input")] * 2
        assert received == [result["worktree"]["path"]]


def test_create_worktree_core_with_no_seed_has_execution_admission_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _create_config(tmp_path)
    tracking_path = cfg.project_dir(config.repo_name) / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tracking_path)
    _stub_create_worktree_core_internals(monkeypatch, tmp_path, config)
    monkeypatch.setenv("WORKTREE_NO_PROVISION", "1")

    result = worktree_creation._create_worktree_core(config)

    assert result["launch"]["env"]["WORKTREE_NO_PROVISION"] == "0"
    assert Path(result["launch"]["record_path"]) == (
        tracking_path / f'{result["worktree"]["id"]}.yaml'
    )
    assert type(result["launch"]["pane_shell_version"]) is int
    assert result["launch"]["pane_shell_version"] == 1
    assert "--interactive" not in result["launch"]["cmd"]
    assert "--admission-only" in result["launch"]["cmd"]
    assert result["launch"]["cmd"][-2:] == ["--", "copilot"]


def test_create_worktree_core_stages_seed_in_worktree_state_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Picker's own two-hop new-worktree flow discards THIS plan and
    re-resolves by --worktree-id moments later -- it needs pending_seed
    still sitting on the record for that re-resolve to pick up and deliver
    (see test_resolve_seed_delivery.py). Confirms persistence is unaffected
    by the single-owner fix above."""
    from agent_worktrees import launch_seed_state, tracking

    config = _create_config(tmp_path)
    tracking_path = cfg.project_dir(config.repo_name) / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tracking_path)
    _stub_create_worktree_core_internals(monkeypatch, tmp_path, config)

    result = worktree_creation._create_worktree_core(config, pending_seed="do the thing")

    worktree_id = result["worktree"]["id"]
    rec = tracking.load_record_by_id(worktree_id, tracking_path=tracking_path)
    assert rec is not None
    assert rec.pending_seed is None
    saved = launch_seed_state.peek(rec.yaml_path)
    assert saved is not None
    assert saved.kind == "new" and saved.text == "do the thing"
    assert result["launch"]["seed_id"] == saved.seed_id


@pytest.mark.parametrize("machine,platform,prefix", [
    ("test", "windows", "test-win"),
    ("test-win", "windows", "test-win"),
    ("test-windows", "windows", "test-windows"),
    ("test-wsl", "wsl", "test-wsl"),
    ("test-linux", "linux", "test-linux"),
    ("test-wsl", "linux", "test-wsl-linux"),
])
@pytest.mark.parametrize("seed", [None, "new task"])
def test_creation_uses_one_environment_suffix_and_short_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    machine: str, platform: str, prefix: str, seed: str | None,
) -> None:
    config = replace(_create_config(tmp_path), machine=machine, platform=platform)
    monkeypatch.setattr(cfg, "detect_platform", lambda: platform)
    monkeypatch.setattr(socket, "gethostname", lambda: machine)
    tracking_path = cfg.project_dir(config.repo_name) / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tracking_path)
    _stub_create_worktree_core_internals(monkeypatch, tmp_path, config)

    result = worktree_creation._create_worktree_core(config, pending_seed=seed)

    identity = result["worktree"]["id"]
    assert re.fullmatch(rf"{re.escape(prefix)}-\d{{8}}-\d{{6}}-[0-9a-f]{{4}}", identity)
    assert result["worktree"]["machine"] == machine
    assert result["worktree"]["platform"] == platform


@pytest.mark.parametrize("committed", [False, True])
def test_post_creation_staging_failure_returns_existing_identity_for_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], committed: bool,
) -> None:
    from agent_worktrees import launch_seed_state, resolve_cli, tracking, tracking_write
    from test_resolve_seed_delivery import _args, _stub_launch_plumbing
    resolver_args = cast(Callable[..., argparse.Namespace], _args)

    config = _create_config(tmp_path)
    tracking_path = cfg.project_dir(config.repo_name) / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tracking_path)
    _stub_create_worktree_core_internals(monkeypatch, tmp_path, config)
    real_stage = launch_seed_state.stage
    created: list[Path] = []
    def fail_stage(path: Path, **kwargs: Any) -> None:
        created.append(path)
        if committed:
            real_stage(path, **kwargs)
            raise tracking_write.AmbiguousWriteOutcome("response was lost")
        raise OSError("state storage unavailable")
    monkeypatch.setattr(launch_seed_state, "stage", fail_stage)
    assert resolve_cli.cmd_resolve(resolver_args(new_worktree=True, worktree_id=None, seed="New task")) == 3
    failure = json.loads(capfd.readouterr().out)
    assert failure["created"] is True
    assert failure["worktree"]["id"] == created[0].stem
    assert failure["recovery"]["worktree_id"] == created[0].stem
    assert failure["recovery"]["repeat_new"] is False
    assert "--worktree-id" in failure["error"] and "Do not retry --new" in failure["error"]
    assert len(tracking.list_records(tracking_path)) == 1
    if committed:
        saved = launch_seed_state.peek(created[0])
        assert saved is not None
        assert saved.seed_id == failure["launch_seed"]["seed_id"]
        assert failure["launch_seed"]["status"] == "unknown"
        monkeypatch.setattr(launch_seed_state, "stage", real_stage)
        _stub_launch_plumbing(monkeypatch, config)
        assert resolve_cli.cmd_resolve(resolver_args(worktree_id=created[0].stem)) == 0
        recovered = json.loads(capfd.readouterr().out)
        assert recovered["launch"]["seed_id"] == saved.seed_id
        assert len(tracking.list_records(tracking_path)) == 1


@pytest.mark.parametrize("failure_site", ["pair-stamp", "launch-plan"])
def test_any_post_record_tail_failure_preserves_recovery_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], failure_site: str,
) -> None:
    from agent_worktrees import launch_seed_state, resolve_cli, tracking
    from test_resolve_seed_delivery import _args
    resolver_args = cast(Callable[..., argparse.Namespace], _args)

    config = _create_config(tmp_path)
    records = cfg.project_dir(config.repo_name) / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: records)
    _stub_create_worktree_core_internals(monkeypatch, tmp_path, config)
    def fail(*a: Any, **k: Any) -> None:
        raise OSError("post-record tail failed")
    if failure_site == "pair-stamp":
        monkeypatch.setattr(m, "_stamp_and_compose_paired_knowledge", fail)
    else:
        monkeypatch.setattr(m, "_build_launch_cmd", fail)
    assert resolve_cli.cmd_resolve(resolver_args(new_worktree=True, worktree_id=None, seed="New task")) == 3
    payload = json.loads(capfd.readouterr().out)
    assert payload["created"] is True and payload["recovery"]["repeat_new"] is False
    path = records / f"{payload['worktree']['id']}.yaml"
    saved = launch_seed_state.peek(path)
    assert path.exists() and saved is not None and saved.text == "New task"
    assert len(tracking.list_records(records)) == 1


@pytest.mark.parametrize("seed", [None, "New task"])
def test_companion_trust_failure_cannot_return_a_successful_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], seed: str | None,
) -> None:
    from agent_worktrees import launch_seed_state, permissions, resolve_cli, tracking
    from test_resolve_seed_delivery import _args
    resolver_args = cast(Callable[..., argparse.Namespace], _args)

    config = _create_config(tmp_path)
    records = cfg.project_dir(config.repo_name) / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: records)
    _stub_create_worktree_core_internals(monkeypatch, tmp_path, config)
    companion = str(tmp_path / "companion")
    trust_calls: list[str] = []

    def trust(path: str) -> bool:
        trust_calls.append(path)
        if path == companion:
            raise permissions.FolderTrustError("companion trust update refused")
        return False

    def carve(*args: Any, **kwargs: Any) -> None:
        permissions.ensure_trusted_folder(companion)

    monkeypatch.setattr(permissions, "ensure_trusted_folder", trust)
    monkeypatch.setattr(m, "_carve_paired_knowledge", carve)
    monkeypatch.setattr(
        m, "_stamp_and_compose_paired_knowledge",
        lambda *a, **k: pytest.fail("companion trust failed; do not continue the launch tail"),
    )
    assert resolve_cli.cmd_resolve(
        resolver_args(new_worktree=True, worktree_id=None, seed=seed),
    ) == 3
    payload = json.loads(capfd.readouterr().out)
    assert payload["created"] is True
    assert payload["recovery"]["repeat_new"] is False
    assert "companion trust update refused" in payload["error"]
    assert "launch" not in payload
    assert len(trust_calls) == 2 and trust_calls[-1] == companion
    retained = tracking.list_records(records)
    assert len(retained) == 1
    staged = launch_seed_state.peek(retained[0].yaml_path)
    assert (staged.text if staged else None) == seed


@pytest.mark.parametrize("malformed_ledger", [False, True])
def test_missing_required_marketplace_cannot_return_a_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], malformed_ledger: bool,
) -> None:
    from agent_worktrees import local_marketplace_redirects, promoted_footprint_overlay, resolve_cli, tracking
    from test_resolve_seed_delivery import _args

    resolver_args = cast(Callable[..., argparse.Namespace], _args)
    config = _create_config(tmp_path)
    records = cfg.project_dir(config.repo_name) / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: records)
    _stub_create_worktree_core_internals(monkeypatch, tmp_path, config)
    monkeypatch.setattr(promoted_footprint_overlay, "default_suite_root", lambda: tmp_path / "suite")
    if malformed_ledger:
        ledger = promoted_footprint_overlay.ledger_path(tmp_path / "suite")
        ledger.parent.mkdir(parents=True)
        ledger.write_text("{", encoding="utf-8")

    def create(_anchor: str, path: str, *_args: Any, **_kwargs: Any) -> None:
        checkout = Path(path)
        settings = checkout / ".github" / "copilot" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"extraKnownMarketplaces": {
            "suite": {"source": {"source": "github", "repo": "example-org/example-suite"}},
        }}), encoding="utf-8")
        policy = checkout / local_marketplace_redirects.POLICY_REL
        policy.parent.mkdir(parents=True)
        policy.write_text(json.dumps({"schema_version": 1, "redirects": [{
            "id": "suite-local",
            "match": {"source": "github", "repo": "example-org/example-suite"},
            "target": {"local_source_id": "suite-local"},
            "on_missing": "fail",
        }]}), encoding="utf-8")

    monkeypatch.setattr(git_ops, "create_worktree", create)
    assert resolve_cli.cmd_resolve(resolver_args(new_worktree=True, worktree_id=None, seed="New task")) == 3
    payload = json.loads(capfd.readouterr().out)
    assert payload["created"] is True
    assert payload["recovery"]["repeat_new"] is False
    expected = "Cannot read promoted-footprint overlay ledger" if malformed_ledger else "Local source 'suite-local' is not registered"
    assert expected in payload["error"]
    assert "launch" not in payload
    retained = tracking.list_records(records)
    assert len(retained) == 1
    assert not (Path(retained[0].worktree_path) / ".github" / "copilot" / "settings.local.json").exists()


@pytest.mark.parametrize(("deferred", "phase"), [
    (False, "anchor"), (True, "anchor"), (True, "composition"), (True, "tracked-projection"),
])
def test_new_anchor_pair_cannot_launch_when_a_required_redirect_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
    deferred: bool, phase: str,
) -> None:
    import subprocess

    from agent_worktrees import knowledge_plugins, local_cache_refresh, local_marketplace_redirects, promoted_footprint_overlay
    from agent_worktrees import repos, resolve_cli, tracking
    from test_resolve_seed_delivery import _args

    resolver_args = cast(Callable[..., argparse.Namespace], _args)
    config = replace(_create_config(tmp_path), knowledge_repo="records")
    records = cfg.project_dir(config.repo_name) / "worktrees"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: records)
    _stub_create_worktree_core_internals(monkeypatch, tmp_path, config)
    monkeypatch.setattr(promoted_footprint_overlay, "default_suite_root", lambda: tmp_path / "suite")

    anchor = tmp_path / "records"
    settings = anchor / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"extraKnownMarketplaces": {
        "suite": {"source": {"source": "github", "repo": "example-org/example-suite"}},
    }}), encoding="utf-8")
    policy = anchor / local_marketplace_redirects.POLICY_REL
    policy.parent.mkdir(parents=True)
    policy.write_text(json.dumps({"schema_version": 1, "redirects": [{
        "id": "suite-local",
        "match": {"source": "github", "repo": "example-org/example-suite"},
        "target": {"local_source_id": "suite-local"},
        "on_missing": "preserve-remote" if phase == "composition" else "fail",
    }]}), encoding="utf-8")
    monkeypatch.setattr(state_root, "resolve_state_root", lambda *_a, **_kw: state_root.StateRoot(
        path=str(anchor), source="knowledge_repo", repo="records", stateless=True,
        requires_external=True, bound=True, error=None,
    ))
    monkeypatch.setattr(repos, "find_repo", lambda name: (
        repos.RepoEntry(name="records", repo_class="singleton") if name == "records" else None
    ))
    if phase == "composition":
        def fail_composition(**_kwargs: object) -> dict[str, Any]:
            raise knowledge_plugins.KnowledgeRedirectError([
                {"on_missing": "fail", "message": "required anchor composition failed"},
            ])

        monkeypatch.setattr(knowledge_plugins, "compose_from_pair", fail_composition)
    if phase == "tracked-projection":
        catalog = tmp_path / "catalog" / ".claude-plugin" / "marketplace.json"
        catalog.parent.mkdir(parents=True)
        catalog.write_text(json.dumps({"name": "suite", "plugins": []}), encoding="utf-8")
        drop_in = tmp_path / "suite" / local_marketplace_redirects.REGISTRY_DIR / "suite-local.json"
        drop_in.parent.mkdir(parents=True)
        drop_in.write_text(json.dumps({
            "schemaVersion": 1, "id": "suite-local", "path": str(catalog.parent.parent),
            "owner": {"installer": "example", "suiteId": "example-suite"},
            "updatedAt": "2026-01-01T00:00:00Z",
        }), encoding="utf-8")

        def create_tracked_checkout(_anchor: str, path: str, *_a: Any, **_kw: Any) -> None:
            checkout = Path(path)
            checkout.mkdir(parents=True)
            subprocess.run(["git", "init", "--quiet", str(checkout)], check=True, timeout=10)
            relative = ".github/copilot/settings.local.json"
            local = checkout / relative
            local.parent.mkdir(parents=True)
            local.write_text('{"enabledPlugins":{"keep@other":true}}', encoding="utf-8")
            subprocess.run(["git", "-C", str(checkout), "add", "-f", "--", relative], check=True, timeout=10)

        monkeypatch.setattr(git_ops, "create_worktree", create_tracked_checkout)
        monkeypatch.setattr(local_cache_refresh, "prepare_tool_roster", lambda *_a, **_kw: None)

    assert resolve_cli.cmd_resolve(resolver_args(
        new_worktree=True, worktree_id=None, seed="New task", defer_projections=deferred,
    )) == 3
    payload = json.loads(capfd.readouterr().out)
    assert payload["created"] is True
    assert payload["recovery"]["repeat_new"] is False
    expected = {
        "anchor": "is not registered",
        "composition": "required anchor composition failed",
        "tracked-projection": "must be untracked",
    }[phase]
    assert expected in payload["error"]
    assert "launch" not in payload
    assert len(tracking.list_records(records)) == 1
    if phase == "tracked-projection":
        assert (anchor / ".github" / "copilot" / "settings.local.json").is_file()
