"""Regression tests for automatic paired knowledge-overlay reconciliation."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from agent_worktrees import (
    config as cfg,
    installer,
    knowledge_overlay_refresh as kor,
    local_cache_refresh as lcr,
    local_cache_worker as worker,
    promoted_footprint_overlay as pfo,
    repos,
    tracking,
    update_integration,
    worktree_trust,
)

_CREATION_FLAGS: int = int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if sys.platform == "win32" else 0


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, env=env, check=False, creationflags=_CREATION_FLAGS,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr}")
    return res.stdout.strip()


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    (path / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-m", "Init")
    return path


def _write_settings(repo: Path, data: dict[str, Any], *, local: bool = False) -> Path:
    directory = repo / ".github" / "copilot"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / ("settings.local.json" if local else "settings.json")
    target.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return target


def _write_marketplace(repo: Path, name: str, plugins: list[str]) -> Path:
    manifest = repo / ".ai" / ".claude-plugin" / "marketplace.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        json.dumps({
            "name": name,
            "plugins": [{"name": plugin, "source": f"./plugins/{plugin}"} for plugin in plugins],
        }),
        encoding="utf-8",
    )
    return manifest


def _read_local_settings(repo: Path) -> dict[str, Any]:
    return cast(
        dict[str, Any],
        json.loads((repo / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8")),
    )


def _setup_paired_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    harness_plugins: list[str] = ("core",),
    knowledge_plugins: list[str] = ("active-tool",),
    knowledge_enabled: dict[str, bool] | None = None,
) -> tuple[Path, Path, tracking.WorktreeRecord, tracking.WorktreeRecord, cfg.Config, cfg.Config]:
    """Create a paired harness + knowledge repo with tracked records and NO ambient project."""
    harness = _init_git_repo(tmp_path / "harness-wt")
    knowledge = _init_git_repo(tmp_path / "knowledge-wt")
    _write_marketplace(harness, "harness-local", list(harness_plugins))
    _write_marketplace(knowledge, "personal-local", list(knowledge_plugins))
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "harness-local": {"source": {"source": "directory", "path": "./.ai"}},
            },
            "enabledPlugins": {"core@harness-local": True},
        },
    )
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal-local": {"source": {"source": "directory", "path": "./.ai"}},
            },
            "enabledPlugins": (
                knowledge_enabled
                if knowledge_enabled is not None
                else {"active-tool@personal-local": True}
            ),
        },
    )

    state_home = tmp_path / "state"
    harness_dir = state_home / "harness"
    knowledge_dir = state_home / "knowledge"
    (harness_dir / "worktrees").mkdir(parents=True)
    (knowledge_dir / "worktrees").mkdir(parents=True)

    platform_name = cfg.detect_platform()
    machine_name = cfg.detect_machine()
    harness_cfg = cfg.Config(
        srcroot=str(tmp_path),
        repo_name="harness",
        platform=platform_name,
        machine=machine_name,
        knowledge_repo="knowledge",
        repos={"harness": cfg.RepoConfig(anchor=str(harness), worktree_root=str(tmp_path), stateless=True)},
    )
    knowledge_cfg = cfg.Config(
        srcroot=str(tmp_path),
        repo_name="knowledge",
        platform=platform_name,
        machine=machine_name,
        repos={"knowledge": cfg.RepoConfig(anchor=str(knowledge), worktree_root=str(tmp_path))},
    )

    harness_rec = tracking.WorktreeRecord(
        worktree_id="wt-harness",
        repo="harness",
        branch="worktree/wt-harness",
        worktree_path=str(harness),
        machine=machine_name,
        platform=platform_name,
        status="active",
        started_at="2026-01-01T00:00:00",
        last_resumed_at="2026-01-01T00:00:00",
        resume_count=0,
        title="Harness fixture",
        completed_at=None,
        pair_id="pair-1",
        pair_role="harness",
        pair_kind="worktree",
        pair_ref=f"{machine_name}/knowledge/wt-knowledge",
    )
    knowledge_rec = tracking.WorktreeRecord(
        worktree_id="wt-knowledge",
        repo="knowledge",
        branch="worktree/wt-knowledge",
        worktree_path=str(knowledge),
        machine=machine_name,
        platform=platform_name,
        status="active",
        started_at="2026-01-01T00:00:00",
        last_resumed_at="2026-01-01T00:00:00",
        resume_count=0,
        title="Knowledge fixture",
        completed_at=None,
        pair_id="pair-1",
        pair_role="knowledge",
        pair_kind="worktree",
        pair_ref=f"{machine_name}/harness/wt-harness",
    )
    tracking.save_record(harness_rec, harness_dir / "worktrees" / "wt-harness.yaml")
    tracking.save_record(knowledge_rec, knowledge_dir / "worktrees" / "wt-knowledge.yaml")
    harness_rec = tracking.load_record(harness_dir / "worktrees" / "wt-harness.yaml")
    knowledge_rec = tracking.load_record(knowledge_dir / "worktrees" / "wt-knowledge.yaml")

    project_dirs = {"harness": harness_dir, "knowledge": knowledge_dir}
    configs = {"harness": harness_cfg, "knowledge": knowledge_cfg}

    monkeypatch.setattr(cfg, "project_dir", lambda name=None: project_dirs[name or "harness"])
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: project_dirs[name or "harness"] / "worktrees")
    monkeypatch.setattr(
        cfg,
        "load_config",
        lambda path=None, *, project=None, **_k: configs[
            project or Path(path).parent.name
        ],
    )
    monkeypatch.setattr(
        installer,
        "read_projects_registry",
        lambda strict=False: {"projects": {"harness": {"anchor": str(harness)}, "knowledge": {"anchor": str(knowledge)}}},
    )
    monkeypatch.setattr(repos, "list_repos", lambda strict=False: [])
    monkeypatch.setattr(repos, "resolve_path", lambda _name: None)
    monkeypatch.setattr(kor, "is_local_admitted_record", lambda rec, _c: rec.status == "active")
    # Ensure ambient project is explicitly NOT set to "harness".
    monkeypatch.setattr(cfg, "active_project", lambda: None)

    return harness, knowledge, harness_rec, knowledge_rec, harness_cfg, knowledge_cfg


def _seed_stale_retired_plugin_overlay(harness: Path, knowledge: Path) -> None:
    """Seed an overlay containing a retired plugin that no longer exists in knowledge."""
    k_ai = (knowledge / ".ai").resolve().as_posix()
    _write_settings(
        harness,
        {
            "_agentWorktreesKnowledgePluginOverlay": {
                "version": 1,
                "pairId": "pair-1",
                "pairKind": "worktree",
                "marketplaces": {
                    "personal-local": {"source": {"source": "directory", "path": k_ai}},
                },
                "enabledPlugins": {
                    "active-tool@personal-local": True,
                    "retired-agent@personal-local": True,
                },
            },
            "extraKnownMarketplaces": {
                "personal-local": {"source": {"source": "directory", "path": k_ai}},
            },
            "enabledPlugins": {
                "active-tool@personal-local": True,
                "retired-agent@personal-local": True,
            },
        },
        local=True,
    )


def test_prepare_for_launch_recomposes_stale_paired_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, knowledge, harness_rec, _k_rec, harness_cfg, _k_cfg = _setup_paired_fixture(
        tmp_path, monkeypatch,
    )
    _seed_stale_retired_plugin_overlay(harness, knowledge)

    monkeypatch.setattr(worktree_trust, "ensure_record_trusted", lambda *_a, **_k: None)
    monkeypatch.setattr(lcr, "prepare_tool_roster", lambda *_a, **_k: None)
    monkeypatch.setattr(pfo, "sync_record_and_pair_overlays", lambda *_a, **_k: [])

    worktree_trust.prepare_for_launch(harness_rec, harness_cfg, defer_projections=False)

    repaired = _read_local_settings(harness)
    assert "retired-agent@personal-local" not in repaired["enabledPlugins"]
    assert repaired["enabledPlugins"]["active-tool@personal-local"] is True


def test_refresh_paired_overlays_repairs_stale_worktree_without_ambient_project_and_skips_bare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, knowledge, _h_rec, _k_rec, _h_cfg, _k_cfg = _setup_paired_fixture(
        tmp_path, monkeypatch,
    )
    _seed_stale_retired_plugin_overlay(harness, knowledge)

    bare = tmp_path / "bare-anchor.git"
    bare.mkdir()
    _git(bare, "init", "--bare")

    report = kor.refresh_paired_overlays()
    assert report["errors"] == []
    assert report["processed"] == 1
    assert report["changed"] == 1
    repaired = _read_local_settings(harness)
    assert "retired-agent@personal-local" not in repaired["enabledPlugins"]
    assert repaired["enabledPlugins"]["active-tool@personal-local"] is True

    # Explicit checkout filter for a bare repo produces no write and no error.
    bare_report = kor.refresh_paired_overlays(checkouts=[bare])
    assert bare_report["processed"] == 0
    assert bare_report["errors"] == []
    assert not (bare / ".github").exists()


def test_automatic_refresh_refuses_tracked_settings_local_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, knowledge, harness_rec, _k_rec, harness_cfg, _k_cfg = _setup_paired_fixture(
        tmp_path, monkeypatch,
    )
    _seed_stale_retired_plugin_overlay(harness, knowledge)
    _git(harness, "add", "-f", ".github/copilot/settings.local.json")
    _git(harness, "-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-m", "Track local settings")

    result = kor.compose_for_record_best_effort(harness_rec, harness_cfg, log_stderr=False)
    assert result["action"] == "error"
    assert result["changed"] is False
    assert "tracked" in result["error"].lower()
    # Original tracked file remains untouched.
    assert "retired-agent@personal-local" in _read_local_settings(harness)["enabledPlugins"]


def test_compose_for_record_best_effort_honors_bounded_lock_timeout_on_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, knowledge, harness_rec, _k_rec, harness_cfg, _k_cfg = _setup_paired_fixture(
        tmp_path, monkeypatch,
    )
    _seed_stale_retired_plugin_overlay(harness, knowledge)
    # Remove sibling record so compose_from_pair takes the invalid-pair retirement path.
    (cfg.tracking_dir("knowledge") / "wt-knowledge.yaml").unlink()

    observed_timeouts: list[float] = []

    class _ContendedLock:
        def __init__(self, _path: Path, *, timeout: float = 30.0, **_k: object) -> None:
            observed_timeouts.append(timeout)

        def __enter__(self) -> None:
            raise TimeoutError("lock busy")

        def __exit__(self, *_a: object) -> None:
            return None

    monkeypatch.setattr(tracking, "_RecordLock", _ContendedLock)
    result = kor.compose_for_record_best_effort(
        harness_rec, harness_cfg, lock_timeout=0.05, log_stderr=False,
    )
    assert observed_timeouts == [0.05]
    assert result["action"] == "error"
    assert result["changed"] is False
    assert "cannot lock knowledge plugin overlay" in result["error"]


def test_local_cache_worker_recomposes_and_flags_restart_only_for_changed_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, knowledge, _h_rec, _k_rec, _h_cfg, _k_cfg = _setup_paired_fixture(
        tmp_path, monkeypatch,
    )
    _seed_stale_retired_plugin_overlay(harness, knowledge)

    from agent_worktrees import guarded_anchors

    monkeypatch.setattr(pfo, "sync_checkout_overlay_best_effort", lambda *_a, **_k: {"changed": False})
    monkeypatch.setattr(guarded_anchors, "prepare", lambda *_a, **_k: "")
    monkeypatch.setattr(lcr, "refresh_local_cache", lambda *_a, **_k: lcr.RefreshResult("ready", changed=0))

    # Running worker on the knowledge checkout repairs harness, but does NOT flag
    # restart_required for the knowledge checkout itself.
    k_dir = tmp_path / "k-worker"
    k_dir.mkdir()
    assert worker.run(knowledge, k_dir) == 0
    k_state = worker._read(k_dir / "request.json")
    assert k_state is not None
    assert k_state["phase"] == "done"
    assert k_state["result"]["restart_required"] is False
    assert "retired-agent@personal-local" not in _read_local_settings(harness)["enabledPlugins"]

    # Re-seed stale overlay and run worker on the harness checkout itself:
    # must repair AND set restart_required=True.
    _seed_stale_retired_plugin_overlay(harness, knowledge)
    h_dir = tmp_path / "h-worker"
    h_dir.mkdir()
    assert worker.run(harness, h_dir) == 0
    h_state = worker._read(h_dir / "request.json")
    assert h_state is not None
    assert h_state["phase"] == "done"
    assert h_state["result"]["restart_required"] is True
    assert "retired-agent@personal-local" not in _read_local_settings(harness)["enabledPlugins"]


def test_update_integration_refreshes_paired_knowledge_overlays_even_if_promoted_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import manager_recovery

    recorded: list[tuple[str, str, str]] = []
    calls: list[str] = []

    def _boom() -> dict[str, Any]:
        calls.append("promoted")
        raise RuntimeError("promoted boom")

    monkeypatch.setattr(pfo, "refresh_managed_overlays", _boom)

    def fake_refresh() -> dict[str, Any]:
        calls.append("knowledge")
        return {"processed": 2, "changed": 1, "results": [], "errors": []}

    monkeypatch.setattr(kor, "refresh_paired_overlays", fake_refresh)
    monkeypatch.setattr(
        update_integration.update_events,
        "enter",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        update_integration.update_events,
        "record",
        lambda phase, step, detail, **_k: recorded.append((phase, step, detail)),
    )
    monkeypatch.setattr(update_integration.output, "warn", lambda *_a, **_k: None)
    monkeypatch.setattr(manager_recovery, "recover", lambda: {"status": "current"})
    monkeypatch.setattr(
        update_integration.installer,
        "reconcile_binstubs",
        lambda: {"blocked": [], "preserved": [], "registered": []},
    )

    payload = tmp_path / "payload"
    payload.mkdir()
    ok = update_integration.finish(payload, "linux", {})
    assert ok is True
    assert calls == ["promoted", "knowledge"]
    assert any(step == "knowledge-overlays" and "1 updated" in detail for _p, step, detail in recorded)
