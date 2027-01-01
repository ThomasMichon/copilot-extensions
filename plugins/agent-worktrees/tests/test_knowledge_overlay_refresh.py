"""Regression tests for automatic paired knowledge-overlay reconciliation."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Sequence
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
    harness_plugins: Sequence[str] = ("core",),
    knowledge_plugins: Sequence[str] = ("active-tool",),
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
    from agent_worktrees import manager_recovery, output, update_events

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
        update_events,
        "enter",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        update_events,
        "record",
        lambda phase, step, detail, **_k: recorded.append((phase, step, detail)),
    )
    monkeypatch.setattr(output, "warn", lambda *_a, **_k: None)
    monkeypatch.setattr(manager_recovery, "recover", lambda: {"status": "current"})
    monkeypatch.setattr(
        installer,
        "reconcile_binstubs",
        lambda: {"blocked": [], "preserved": [], "registered": []},
    )

    payload = tmp_path / "payload"
    payload.mkdir()
    ok = update_integration.finish(payload, "linux", {})
    assert ok is True
    assert calls == ["promoted", "knowledge"]
    assert any(step == "knowledge-overlays" and "1 updated" in detail for _p, step, detail in recorded)


def test_stale_knowledge_pair_ref_does_not_rewrite_other_valid_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, knowledge, _h_rec, _k_rec, _h_cfg, k_cfg = _setup_paired_fixture(
        tmp_path, monkeypatch,
    )
    _seed_stale_retired_plugin_overlay(harness, knowledge)
    before = (harness / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8")

    # Create a stale knowledge record whose pair_ref points at harness (which belongs to pair-1),
    # but carries a mismatched pair_id ("stale-pair") and non-reciprocal worktree_id.
    stale_k = _init_git_repo(tmp_path / "stale-knowledge-wt")
    machine_name = cfg.detect_machine()
    stale_rec = tracking.WorktreeRecord(
        worktree_id="wt-stale-k",
        repo="knowledge",
        branch="worktree/wt-stale-k",
        worktree_path=str(stale_k),
        machine=machine_name,
        platform=cfg.detect_platform(),
        status="active",
        started_at="2026-01-01T00:00:00",
        last_resumed_at="2026-01-01T00:00:00",
        resume_count=0,
        title="Stale knowledge",
        completed_at=None,
        pair_id="stale-pair",
        pair_role="knowledge",
        pair_kind="worktree",
        pair_ref=f"{machine_name}/harness/wt-harness",
    )
    tracking.save_record(stale_rec, cfg.tracking_dir("knowledge") / "wt-stale-k.yaml")
    stale_rec = tracking.load_record(cfg.tracking_dir("knowledge") / "wt-stale-k.yaml")

    result = kor.compose_for_record_best_effort(stale_rec, k_cfg, log_stderr=False)
    assert result["action"] == "no-op"
    assert result["changed"] is False
    assert (harness / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8") == before


def test_refresh_for_checkout_avoids_loading_unrelated_projects_or_admitting_unrelated_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, knowledge, _h_rec, _k_rec, harness_cfg, knowledge_cfg = _setup_paired_fixture(
        tmp_path, monkeypatch,
    )
    _seed_stale_retired_plugin_overlay(harness, knowledge)

    # Register two unrelated projects and two unrelated worktrees.
    state_home = tmp_path / "state"
    extra_dirs = {
        name: state_home / name for name in ("unrelated-a", "unrelated-b")
    }
    all_dirs = {
        "harness": state_home / "harness",
        "knowledge": state_home / "knowledge",
        **extra_dirs,
    }
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: all_dirs[name or "harness"])
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: all_dirs[name or "harness"] / "worktrees")

    machine_name = cfg.detect_machine()
    platform_name = cfg.detect_platform()
    for name, pdir in extra_dirs.items():
        (pdir / "worktrees").mkdir(parents=True)
        wt_path = tmp_path / f"{name}-wt"
        wt_path.mkdir()
        rec = tracking.WorktreeRecord(
            worktree_id=f"wt-{name}",
            repo=name,
            branch=f"worktree/wt-{name}",
            worktree_path=str(wt_path),
            machine=machine_name,
            platform=platform_name,
            status="active",
            started_at="2026-01-01T00:00:00",
            last_resumed_at="2026-01-01T00:00:00",
            resume_count=0,
            title=name,
            completed_at=None,
        )
        tracking.save_record(rec, pdir / "worktrees" / f"wt-{name}.yaml")

    # Add a remote-style record in an unrelated project to prove non-local paths
    # are never resolved via Path.resolve() during checkout matching.
    remote_rec = tracking.WorktreeRecord(
        worktree_id="wt-remote",
        repo="unrelated-b",
        branch="worktree/wt-remote",
        worktree_path="//remote-host/share/worktrees/remote-wt",
        machine="remote-host",
        platform="linux",
        status="active",
        started_at="2026-01-01T00:00:00",
        last_resumed_at="2026-01-01T00:00:00",
        resume_count=0,
        title="remote",
        completed_at=None,
    )
    tracking.save_record(remote_rec, extra_dirs["unrelated-b"] / "worktrees" / "wt-remote.yaml")

    configs = {"harness": harness_cfg, "knowledge": knowledge_cfg}
    config_loads: list[str] = []
    admission_checks: list[str] = []
    resolved_paths: list[Path] = []

    monkeypatch.setattr(
        installer,
        "read_projects_registry",
        lambda strict=False: {
            "projects": {k: {"anchor": str(tmp_path / f"{k}-wt")} for k in all_dirs}
        },
    )

    def _spy_load_config(path: Path | None = None, *, project: str | None = None, **_k: object) -> cfg.Config:
        key = project or (Path(path).parent.name if path else "harness")
        config_loads.append(key)
        return configs[key]

    def _spy_admitted(rec: tracking.WorktreeRecord, _c: cfg.Config) -> bool:
        admission_checks.append(rec.worktree_id)
        return rec.status == "active"

    orig_resolve = Path.resolve

    def _spy_resolve(self: Path, strict: bool = False) -> Path:
        resolved_paths.append(self)
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(cfg, "load_config", _spy_load_config)
    monkeypatch.setattr(kor, "is_local_admitted_record", _spy_admitted)
    monkeypatch.setattr(Path, "resolve", _spy_resolve)

    found = kor._find_admitted_record_for_checkout(harness)
    assert found is not None
    assert found[0].worktree_id == "wt-harness"
    # Deterministic work bounds: never loads unrelated projects, admits
    # unrelated records, or resolves unrelated/remote checkout paths.
    assert config_loads == ["harness"]
    assert admission_checks == ["wt-harness"]
    tracked_checkouts = {
        harness,
        knowledge,
        tmp_path / "unrelated-a-wt",
        tmp_path / "unrelated-b-wt",
        Path("//remote-host/share/worktrees/remote-wt"),
    }
    resolved_checkouts = [p for p in resolved_paths if p in tracked_checkouts]
    assert resolved_checkouts == [harness]
    assert not any(
        token in str(p)
        for p in resolved_paths
        for token in ("unrelated-a-wt", "unrelated-b-wt", "remote-host", "knowledge-wt")
    )


def test_local_cache_worker_pending_rerun_refreshes_newly_paired_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, _knowledge, harness_rec, _k_rec, _h_cfg, _k_cfg = _setup_paired_fixture(
        tmp_path, monkeypatch,
    )
    # Start with no harness record on disk so pass 1 observes a lookup miss.
    harness_yaml = cfg.tracking_dir("harness") / "wt-harness.yaml"
    harness_yaml.unlink()
    assert not (harness / ".github" / "copilot" / "settings.local.json").exists()

    from agent_worktrees import guarded_anchors

    h_dir = tmp_path / "h-worker-newly-paired"
    h_dir.mkdir()
    calls = 0

    def _refresh_and_pair(_root: Path, *, timeout: float = 0.0) -> lcr.RefreshResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            assert not (harness / ".github" / "copilot" / "settings.local.json").exists()
            tracking.save_record(harness_rec, harness_yaml)
            req = worker._read(h_dir / "request.json")
            assert req is not None
            req["pending_rerun"] = True
            worker._save(h_dir, req)
        return lcr.RefreshResult("ready", changed=0)

    monkeypatch.setattr(pfo, "sync_checkout_overlay_best_effort", lambda *_a, **_k: {"changed": False})
    monkeypatch.setattr(guarded_anchors, "prepare", lambda *_a, **_k: "")
    monkeypatch.setattr(lcr, "refresh_local_cache", _refresh_and_pair)

    assert worker.run(harness, h_dir) == 0
    assert calls == 2
    state = worker._read(h_dir / "request.json")
    assert state is not None
    assert state["phase"] == "done"
    assert state["result"]["restart_required"] is True
    composed = _read_local_settings(harness)
    assert composed["enabledPlugins"]["active-tool@personal-local"] is True


def test_local_cache_worker_pending_rerun_refreshes_changed_composition_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, _knowledge, harness_rec, _k_rec, harness_cfg, knowledge_cfg = _setup_paired_fixture(
        tmp_path, monkeypatch,
    )
    # Pre-compose cleanly so pass 1 is a no-op (changed=False), then disable
    # composition during pass 1 and request a coalesced rerun.
    initial = kor.compose_for_record_best_effort(harness_rec, harness_cfg, log_stderr=False)
    assert initial["changed"] is True
    assert _read_local_settings(harness)["enabledPlugins"]["active-tool@personal-local"] is True

    configs: dict[str, cfg.Config] = {"harness": harness_cfg, "knowledge": knowledge_cfg}
    monkeypatch.setattr(
        cfg,
        "load_config",
        lambda path=None, *, project=None, **_k: configs[
            project or Path(path).parent.name
        ],
    )

    from agent_worktrees import guarded_anchors

    h_dir = tmp_path / "h-worker-policy-change"
    h_dir.mkdir()
    calls = 0

    def _refresh_and_disable(_root: Path, *, timeout: float = 0.0) -> lcr.RefreshResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            configs["harness"] = cfg.Config(
                srcroot=harness_cfg.srcroot,
                repo_name="harness",
                platform=harness_cfg.platform,
                machine=harness_cfg.machine,
                knowledge_repo="knowledge",
                repos={
                    "harness": cfg.RepoConfig(
                        anchor=str(harness),
                        worktree_root=str(tmp_path),
                        stateless=True,
                        compose_knowledge_plugins=False,
                    ),
                },
            )
            req = worker._read(h_dir / "request.json")
            assert req is not None
            req["pending_rerun"] = True
            worker._save(h_dir, req)
        return lcr.RefreshResult("ready", changed=0)

    monkeypatch.setattr(pfo, "sync_checkout_overlay_best_effort", lambda *_a, **_k: {"changed": False})
    monkeypatch.setattr(guarded_anchors, "prepare", lambda *_a, **_k: "")
    monkeypatch.setattr(lcr, "refresh_local_cache", _refresh_and_disable)

    assert worker.run(harness, h_dir) == 0
    assert calls == 2
    state = worker._read(h_dir / "request.json")
    assert state is not None
    assert state["phase"] == "done"
    assert state["result"]["restart_required"] is True
    settings_local = harness / ".github" / "copilot" / "settings.local.json"
    if settings_local.exists():
        data = _read_local_settings(harness)
        assert "_agentWorktreesKnowledgePluginOverlay" not in data
        assert "active-tool@personal-local" not in data.get("enabledPlugins", {})


def test_config_cache_session_coalesces_concurrent_misses() -> None:
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    from agent_worktrees import config_cache

    session = config_cache.ConfigCacheSession(ttl=None)
    calls = 0
    calls_lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()

    def _compute() -> str:
        nonlocal calls
        with calls_lock:
            calls += 1
        entered.set()
        assert release.wait(timeout=5.0)
        return "marketplace-id"

    def _worker() -> str:
        with session.scope():
            return config_cache.memoize_in_scope(_compute)

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(_worker) for _ in range(8)]
        assert entered.wait(timeout=5.0)
        release.set()
        results = [f.result(timeout=5.0) for f in futs]

    assert results == ["marketplace-id"] * 8
    assert calls == 1

    # Finite TTL: computation longer than TTL still shares the completed value
    # across coalesced callers and timestamps the cache entry at completion.
    ttl_session = config_cache.ConfigCacheSession(ttl=0.05)
    ttl_calls = 0
    ttl_entered = threading.Event()
    ttl_release = threading.Event()

    def _slow_compute() -> str:
        nonlocal ttl_calls
        with calls_lock:
            ttl_calls += 1
        ttl_entered.set()
        assert ttl_release.wait(timeout=5.0)
        return "ttl-value"

    def _ttl_worker() -> str:
        with ttl_session.scope():
            return config_cache.memoize_in_scope(_slow_compute)

    with ThreadPoolExecutor(max_workers=4) as pool:
        ttl_futs = [pool.submit(_ttl_worker) for _ in range(4)]
        assert ttl_entered.wait(timeout=5.0)
        time.sleep(0.08)
        ttl_release.set()
        ttl_results = [f.result(timeout=5.0) for f in ttl_futs]

    assert ttl_results == ["ttl-value"] * 4
    assert ttl_calls == 1
    with ttl_session.scope():
        assert config_cache.memoize_in_scope(_slow_compute) == "ttl-value"
    assert ttl_calls == 1


def test_resolve_pair_keeps_cwd_lookup_independent_of_harness_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import state_root

    harness, knowledge, _h_rec, _k_rec, harness_cfg, _k_cfg = _setup_paired_fixture(
        tmp_path, monkeypatch,
    )
    # Simulate ambient active project = knowledge while caller passes harness_cfg.
    monkeypatch.setattr(cfg, "active_project", lambda: "knowledge")
    monkeypatch.setattr(
        cfg,
        "tracking_dir",
        lambda name=None: (tmp_path / "state" / (name or "knowledge") / "worktrees"),
    )

    resolved = state_root.resolve_pair(harness_cfg, cwd=str(knowledge))
    assert resolved.error is None
    assert resolved.paired is True
    assert resolved.current is not None and resolved.current.role == "knowledge"
    assert resolved.sibling is not None and resolved.sibling.role == "harness"
    assert Path(resolved.sibling.path).resolve() == harness.resolve()


def _replace_copilot_dir_with_link_or_file(harness: Path, outside: Path) -> bool:
    """Replace ``harness/.github/copilot`` with a symlink to ``outside`` (or file fallback)."""
    import shutil

    copilot_dir = harness / ".github" / "copilot"
    if copilot_dir.is_symlink() or copilot_dir.is_file():
        copilot_dir.unlink()
    elif copilot_dir.exists():
        shutil.rmtree(copilot_dir)
    copilot_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        copilot_dir.symlink_to(outside, target_is_directory=True)
        return True
    except OSError:
        copilot_dir.write_text("not a directory", encoding="utf-8")
        return False


def test_compose_retirement_and_update_sweep_reject_parent_path_change_during_lock_acquisition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, knowledge, harness_rec, _k_rec, harness_cfg, _k_cfg = _setup_paired_fixture(
        tmp_path, monkeypatch,
    )
    _seed_stale_retired_plugin_overlay(harness, knowledge)
    outside = tmp_path / "outside-target"
    outside.mkdir()

    orig_enter = tracking._RecordLock.__enter__
    armed = {"swap": True}

    def _swap_on_lock_enter(self: tracking._RecordLock) -> Any:
        entered = orig_enter(self)
        if armed["swap"]:
            armed["swap"] = False
            _replace_copilot_dir_with_link_or_file(harness, outside)
        return entered

    monkeypatch.setattr(tracking._RecordLock, "__enter__", _swap_on_lock_enter)

    # 1. Compose path (compose_for_record_best_effort): pre-lock check passes,
    #    then parent directory changes during lock acquisition -> must refuse.
    res = kor.compose_for_record_best_effort(harness_rec, harness_cfg, log_stderr=False)
    assert res["action"] == "error"
    assert res["changed"] is False
    assert not (outside / "settings.local.json").exists()

    # Restore clean directory + stale overlay, then test update sweep path.
    copilot_dir = harness / ".github" / "copilot"
    if copilot_dir.is_symlink() or copilot_dir.is_file():
        copilot_dir.unlink()
    _seed_stale_retired_plugin_overlay(harness, knowledge)
    armed["swap"] = True

    sweep = kor.refresh_paired_overlays()
    assert sweep["processed"] == 0
    assert sweep["changed"] == 0
    assert len(sweep["errors"]) == 1
    assert not (outside / "settings.local.json").exists()

    # Restore clean directory + stale overlay, remove sibling to take the
    # invalid-pair retirement transaction, and swap parent during lock enter.
    if copilot_dir.is_symlink() or copilot_dir.is_file():
        copilot_dir.unlink()
    _seed_stale_retired_plugin_overlay(harness, knowledge)
    (cfg.tracking_dir("knowledge") / "wt-knowledge.yaml").unlink()
    armed["swap"] = True

    retire_res = kor.compose_for_record_best_effort(harness_rec, harness_cfg, log_stderr=False)
    assert retire_res["action"] == "error"
    assert retire_res["changed"] is False
    assert not (outside / "settings.local.json").exists()


def test_refresh_paired_overlays_checks_pair_state_before_git_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, knowledge, _h_rec, _k_rec, harness_cfg, _k_cfg = _setup_paired_fixture(
        tmp_path, monkeypatch,
    )
    _seed_stale_retired_plugin_overlay(harness, knowledge)

    # Create an unpaired ordinary checkout with an unrelated settings.local.json
    # under a non-stateless repo. It must be filtered by pair resolution BEFORE
    # _assert_safe_automatic_target (which spawns git ls-files) runs.
    ordinary = _init_git_repo(tmp_path / "ordinary-wt")
    _write_settings(ordinary, {"extraKnownMarketplaces": {}}, local=True)
    ordinary_dir = tmp_path / "state" / "ordinary"
    (ordinary_dir / "worktrees").mkdir(parents=True)
    platform_name = cfg.detect_platform()
    machine_name = cfg.detect_machine()
    ordinary_cfg = cfg.Config(
        srcroot=str(tmp_path),
        repo_name="ordinary",
        platform=platform_name,
        machine=machine_name,
        repos={"ordinary": cfg.RepoConfig(anchor=str(ordinary), worktree_root=str(tmp_path), stateless=False)},
    )
    ordinary_rec = tracking.WorktreeRecord(
        worktree_id="wt-ordinary",
        repo="ordinary",
        branch="worktree/wt-ordinary",
        worktree_path=str(ordinary),
        machine=machine_name,
        platform=platform_name,
        status="active",
        started_at="2026-01-01T00:00:00",
        last_resumed_at="2026-01-01T00:00:00",
        resume_count=0,
        title="Ordinary fixture",
        completed_at=None,
    )
    project_dirs = {
        "harness": tmp_path / "state" / "harness",
        "knowledge": tmp_path / "state" / "knowledge",
        "ordinary": ordinary_dir,
    }
    configs = {"harness": harness_cfg, "ordinary": ordinary_cfg}
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: project_dirs[name or "harness"])
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: project_dirs[name or "harness"] / "worktrees")
    monkeypatch.setattr(
        cfg,
        "load_config",
        lambda path=None, *, project=None, **_k: configs[project or Path(path).parent.name],
    )
    monkeypatch.setattr(
        installer,
        "read_projects_registry",
        lambda strict=False: {
            "projects": {
                "harness": {"anchor": str(harness)},
                "ordinary": {"anchor": str(ordinary)},
            }
        },
    )
    tracking.save_record(ordinary_rec, ordinary_dir / "worktrees" / "wt-ordinary.yaml")

    probed: list[Path] = []
    real_assert = kor._assert_safe_automatic_target

    def _spy_assert(checkout: Path) -> None:
        probed.append(checkout.resolve())
        real_assert(checkout)

    monkeypatch.setattr(kor, "_assert_safe_automatic_target", _spy_assert)

    report = kor.refresh_paired_overlays()
    assert report["errors"] == []
    assert report["processed"] == 1
    assert probed == [harness.resolve()]
    assert ordinary.resolve() not in probed


def test_refresh_paired_overlays_gives_each_project_fresh_probe_deadline_under_snapshot_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import inrepo_config_source

    harness, knowledge, _h_rec, _k_rec, harness_cfg, _k_cfg = _setup_paired_fixture(
        tmp_path, monkeypatch,
    )
    _seed_stale_retired_plugin_overlay(harness, knowledge)

    second_harness = _init_git_repo(tmp_path / "harness2-wt")
    _write_marketplace(second_harness, "harness-local", ["core"])
    _write_settings(
        second_harness,
        {
            "extraKnownMarketplaces": {
                "harness-local": {"source": {"source": "directory", "path": "./.ai"}},
            },
            "enabledPlugins": {"core@harness-local": True},
        },
    )
    second_dir = tmp_path / "state" / "harness2"
    (second_dir / "worktrees").mkdir(parents=True)
    platform_name = cfg.detect_platform()
    machine_name = cfg.detect_machine()
    second_cfg = cfg.Config(
        srcroot=str(tmp_path),
        repo_name="harness2",
        platform=platform_name,
        machine=machine_name,
        knowledge_repo="knowledge",
        repos={
            "harness2": cfg.RepoConfig(
                anchor=str(second_harness),
                worktree_root=str(tmp_path),
                stateless=True,
                compose_knowledge_plugins=False,
            ),
        },
    )
    second_rec = tracking.WorktreeRecord(
        worktree_id="wt-harness2",
        repo="harness2",
        branch="worktree/wt-harness2",
        worktree_path=str(second_harness),
        machine=machine_name,
        platform=platform_name,
        status="active",
        started_at="2026-01-01T00:00:00",
        last_resumed_at="2026-01-01T00:00:00",
        resume_count=0,
        title="Second harness",
        completed_at=None,
        pair_id="pair-2",
        pair_role="harness",
        pair_kind="worktree",
        pair_ref=f"{machine_name}/knowledge/wt-knowledge",
    )

    project_dirs = {
        "harness": tmp_path / "state" / "harness",
        "harness2": second_dir,
        "knowledge": tmp_path / "state" / "knowledge",
    }
    configs = {"harness": harness_cfg, "harness2": second_cfg}
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: project_dirs[name or "harness"])
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: project_dirs[name or "harness"] / "worktrees")
    tracking.save_record(second_rec, second_dir / "worktrees" / "wt-harness2.yaml")

    clock = [1000.0]
    monkeypatch.setattr("time.monotonic", lambda: clock[0])

    # Count actual committed-config probes for a shared anchor across two projects
    # entering real resolution_budget(reuse_snapshots=True) 500s apart.
    shared_anchor = tmp_path / "shared-knowledge-anchor"
    shared_anchor.mkdir()
    probe_calls = 0
    real_head_probe = inrepo_config_source._offline_remote_head_branch

    def _counting_head_probe(anchor: Path, remote: str, deadline: float, *, strict: bool = False) -> str | None:
        nonlocal probe_calls
        assert deadline > clock[0]
        probe_calls += 1
        return "main"

    def _fake_read_batch(
        anchor: Path, remote: str, branch: str, candidates: tuple[Path, ...], deadline: float,
        *, strict: bool = False,
    ) -> dict[Path, str]:
        assert deadline > clock[0]
        return {candidates[0]: "default_branch: main\n"}

    monkeypatch.setattr(inrepo_config_source, "_offline_remote_head_branch", _counting_head_probe)
    monkeypatch.setattr(inrepo_config_source, "_offline_remote_branch_exists", lambda *_a, **_k: True)
    monkeypatch.setattr(inrepo_config_source, "_read_committed_batch", _fake_read_batch)

    observed_deadlines: list[tuple[str, float | None, int]] = []

    def _spy_load_config(path: Path | None = None, *, project: str | None = None, **_k: object) -> cfg.Config:
        name = project or (Path(path).parent.name if path else "harness")
        with inrepo_config_source.resolution_budget(reuse_snapshots=True):
            dl = inrepo_config_source._shared_deadline.get()
            inrepo_config_source.load_inrepo_config_from_committed_ref(
                shared_anchor, (Path(".agent-worktrees/config.yaml"),),
            )
            observed_deadlines.append((name, dl, probe_calls))
            assert dl is not None and dl > clock[0]
        return configs[name]

    # Advance clock between project 1 and project 2 *before* load_config_cached runs
    # so project 2 gets a fresh per-load deadline while reusing project 1's snapshot.
    from agent_worktrees._promoted_overlay_discovery import load_config_cached as real_load_cached

    def _clock_advancing_load_cached(
        repo_name: str, cache: dict[str, cfg.Config | None],
    ) -> cfg.Config | None:
        if repo_name == "harness2":
            clock[0] += 500.0
        return real_load_cached(repo_name, cache)

    monkeypatch.setattr(kor, "load_config_cached", _clock_advancing_load_cached)
    monkeypatch.setattr(cfg, "load_config", _spy_load_config)
    monkeypatch.setattr(
        installer,
        "read_projects_registry",
        lambda strict=False: {
            "projects": {
                "harness": {"anchor": str(harness)},
                "harness2": {"anchor": str(second_harness)},
            }
        },
    )

    report = kor.refresh_paired_overlays()
    assert report["errors"] == []
    assert [name for name, _, _ in observed_deadlines] == ["harness", "harness2"]
    # Second project received a fresh deadline relative to the advanced clock,
    # AND reused project 1's cached committed-config snapshot (only 1 probe total!).
    assert observed_deadlines[1][1] is not None and observed_deadlines[1][1] >= 1529.0
    assert probe_calls == 1
    assert real_head_probe is not None


def test_has_knowledge_overlay_marker_skips_promoted_only_overlays_and_fails_closed(
    tmp_path: Path,
) -> None:
    from agent_worktrees import knowledge_overlay as ko

    missing = tmp_path / "missing.json"
    assert kor._has_knowledge_overlay_marker(missing) is False

    promoted_only = tmp_path / "promoted.json"
    promoted_only.write_text('{"extraKnownMarketplaces": {"copilot-extensions": {}}}\n', encoding="utf-8")
    assert kor._has_knowledge_overlay_marker(promoted_only) is False

    with_marker = tmp_path / "knowledge.json"
    with_marker.write_text(f'{{"{ko._OVERLAY_KEY}": {{"marketplaces": {{}}}}}}\n', encoding="utf-8")
    assert kor._has_knowledge_overlay_marker(with_marker) is True

    escaped_marker = tmp_path / "escaped.json"
    escaped_marker.write_text(r'{"\u005fagentWorktreesKnowledgePluginOverlay": {"marketplaces": {}}}' + "\n", encoding="utf-8")
    assert kor._has_knowledge_overlay_marker(escaped_marker) is True

    oversized = tmp_path / "oversized.json"
    oversized.write_bytes(b" " * ((1 << 20) + 1))
    assert kor._has_knowledge_overlay_marker(oversized) is True


def test_assert_untracked_uses_dirc_v2_fast_path_and_refuses_tracked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import _promoted_overlay_discovery as disc
    from agent_worktrees import git_ops, promoted_footprint_overlay as pfo

    repo = _init_git_repo(tmp_path / "fast-index-repo")
    assert disc.git_index_confirms_untracked(repo, ".github/copilot/settings.local.json") is True

    # Untracked file must confirm via DIRC v2/v3 index without spawning git ls-files.
    def _forbidden_git(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("git ls-files should not run when DIRC v2/v3 index confirms untracked")

    monkeypatch.setattr(git_ops, "git", _forbidden_git)
    assert pfo._assert_untracked(repo) is True

    # Once tracked, fast path returns False and authoritative git ls-files refuses.
    monkeypatch.undo()
    _write_settings(repo, {"enabledPlugins": {}}, local=True)
    _git(repo, "add", "-f", ".github/copilot/settings.local.json")
    assert disc.git_index_confirms_untracked(repo, ".github/copilot/settings.local.json") is False
    with pytest.raises(pfo.PromotedFootprintOverlayError, match="Refusing to modify tracked"):
        pfo._assert_untracked(repo)


def test_git_index_confirms_untracked_fails_closed_on_v4_split_and_sparse(
    tmp_path: Path,
) -> None:
    import struct

    from agent_worktrees import _promoted_overlay_discovery as disc

    repo = _init_git_repo(tmp_path / "v4-repo")
    idx = repo / ".git" / "index"
    orig = idx.read_bytes()

    # DIRC v4 index -> must return False (fail closed to git ls-files).
    v4 = struct.pack(">4sII", b"DIRC", 4, 1) + orig[12:]
    idx.write_bytes(v4)
    assert disc.git_index_confirms_untracked(repo, ".github/copilot/settings.local.json") is False

    # Restore v2, add split-index sharedindex.* -> must return False.
    idx.write_bytes(orig)
    assert disc.git_index_confirms_untracked(repo, ".github/copilot/settings.local.json") is True
    shared = repo / ".git" / "sharedindex.deadbeef"
    shared.write_bytes(b"")
    assert disc.git_index_confirms_untracked(repo, ".github/copilot/settings.local.json") is False
    shared.unlink()

    # Sparse ancestor directory entry ".github/\x00" -> must return False.
    idx.write_bytes(orig + b".github/\x00")
    assert disc.git_index_confirms_untracked(repo, ".github/copilot/settings.local.json") is False

    # Truncated DIRC v2 header declaring 1 entry with 20 zero bytes -> must fail closed.
    truncated = struct.pack(">4sII", b"DIRC", 2, 1) + b"\x00" * 20
    idx.write_bytes(truncated)
    assert disc.git_index_confirms_untracked(repo, ".github/copilot/settings.local.json") is False

    # Valid-checksum truncated index (header declares 1 entry, zero entry bytes) -> must fail closed.
    import hashlib

    bad_body = struct.pack(">4sII", b"DIRC", 2, 1)
    idx.write_bytes(bad_body + hashlib.sha1(bad_body).digest())
    assert disc.git_index_confirms_untracked(repo, ".github/copilot/settings.local.json") is False

    # Unknown mandatory extension ('test', lowercase first byte) with valid checksum -> must fail closed.
    ext_body = orig[:-20] + b"test" + struct.pack(">I", 0)
    idx.write_bytes(ext_body + hashlib.sha1(ext_body).digest())
    assert disc.git_index_confirms_untracked(repo, ".github/copilot/settings.local.json") is False

    # Entry with mismatched 12-bit pathname length (valid checksum) -> must fail closed.
    name_bytes = b".github/copilot/settings.local.jsonX\x00"
    pad = (8 - ((62 + len(name_bytes)) % 8)) % 8
    mismatched_body = (
        struct.pack(">4sII", b"DIRC", 2, 1)
        + b"\x00" * 60 + struct.pack(">H", len(name_bytes) - 2) + name_bytes + b"\x00" * pad
    )
    idx.write_bytes(mismatched_body + hashlib.sha1(mismatched_body).digest())
    assert disc.git_index_confirms_untracked(repo, ".github/copilot/settings.local.json") is False

    # DIRC v3 entry with unsupported reserved extended flag bit 0x0001 -> must fail closed.
    ok_name = b"readme.txt\x00"
    v3_pad = (8 - ((64 + len(ok_name)) % 8)) % 8
    v3_bad_ext = (
        struct.pack(">4sII", b"DIRC", 3, 1)
        + b"\x00" * 60 + struct.pack(">HH", 0x4000 | (len(ok_name) - 1), 0x0001) + ok_name + b"\x00" * v3_pad
    )
    idx.write_bytes(v3_bad_ext + hashlib.sha1(v3_bad_ext).digest())
    assert disc.git_index_confirms_untracked(repo, ".github/copilot/settings.local.json") is False

    # DIRC v2 entry with extended flag bit 0x4000 set -> must fail closed.
    v2_pad = (8 - ((62 + len(ok_name)) % 8)) % 8
    v2_bad_flag = (
        struct.pack(">4sII", b"DIRC", 2, 1)
        + b"\x00" * 60 + struct.pack(">H", 0x4000 | (len(ok_name) - 1)) + ok_name + b"\x00" * v2_pad
    )
    idx.write_bytes(v2_bad_flag + hashlib.sha1(v2_bad_flag).digest())
    assert disc.git_index_confirms_untracked(repo, ".github/copilot/settings.local.json") is False

    # Tracked descendant nested under .github/copilot/settings.local.json/ -> must fail closed.
    idx.write_bytes(orig)
    nested = repo / ".github" / "copilot" / "settings.local.json" / "tracked-child.json"
    nested.parent.mkdir(parents=True, exist_ok=True)
    nested.write_text("{}\n", encoding="utf-8")
    _git(repo, "add", "-f", ".github/copilot/settings.local.json/tracked-child.json")
    assert disc.git_index_confirms_untracked(repo, ".github/copilot/settings.local.json") is False


def test_collect_managed_checkouts_runs_multi_anchor_discovery_in_parallel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from agent_worktrees import promoted_footprint_overlay as pfo

    a1 = tmp_path / "anchor-1"
    a2 = tmp_path / "anchor-2"
    a1.mkdir()
    a2.mkdir()
    barrier = threading.Barrier(2, timeout=5.0)
    monkeypatch.setattr(
        installer,
        "read_projects_registry",
        lambda strict=False: {
            "projects": {"p1": {"anchor": str(a1)}, "p2": {"anchor": str(a2)}},
        },
    )
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: None)
    monkeypatch.setattr(pfo, "_list_live_git_worktrees", lambda anchor: (barrier.wait(), [anchor])[1])

    targets, _stale = pfo._collect_managed_checkouts(
        suite_root=tmp_path / "suite", anchors=True, worktrees=True, retiring=False,
    )
    assert {p.resolve() for p in targets} == {a1.resolve(), a2.resolve()}


def test_refresh_paired_overlays_active_only_loads_only_live_projection_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3
    import time as _time
    from agent_worktrees import app_footprint, config as cfg, installer, knowledge_plugins, repos, state_root, tracking

    live_wt = _init_git_repo(tmp_path / "live-harness")
    dormant_wt = _init_git_repo(tmp_path / "dormant-harness")
    tdir = tmp_path / "tracking"
    tdir.mkdir()
    live_rec = tracking.WorktreeRecord(
        worktree_id="wt-live", branch="worktree/wt-live", worktree_path=str(live_wt),
        repo="harness", machine="test-host", platform="windows", status="active",
        started_at="2026-12-31T00:00:00", last_resumed_at="2026-12-31T00:00:00",
        resume_count=1, title=None, completed_at=None,
        pair_id="pair-live", pair_role="harness", pair_kind="worktree", pair_ref="test-host/knowledge/k-live",
    )
    dormant_rec = tracking.WorktreeRecord(
        worktree_id="wt-dormant", branch="worktree/wt-dormant", worktree_path=str(dormant_wt),
        repo="harness", machine="test-host", platform="windows", status="active",
        started_at="2026-12-31T00:00:00", last_resumed_at="2026-12-31T00:00:00",
        resume_count=0, title=None, completed_at=None,
        pair_id="pair-dormant", pair_role="harness", pair_kind="worktree", pair_ref="test-host/knowledge/k-dormant",
    )
    (tdir / "wt-live.yaml").write_text("worktree_id: wt-live\n", encoding="utf-8")
    (tdir / "wt-dormant.yaml").write_text("worktree_id: wt-dormant\n", encoding="utf-8")

    db_path = tmp_path / "worktrees-current.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE worktrees_projection_head "
        "(project TEXT, schema_version INTEGER, generation TEXT, revision INTEGER, observed_at REAL, row_count INTEGER)"
    )
    conn.execute("CREATE TABLE worktrees_projection_row (project TEXT, worktree_id TEXT, payload TEXT)")
    conn.execute("INSERT INTO worktrees_projection_head VALUES ('harness', 1, 'g', 1, ?, 2)", (_time.time(),))
    conn.execute(
        "INSERT INTO worktrees_projection_row VALUES ('harness', 'wt-live', ?)",
        (json.dumps({"status": "active", "session_lock_live": True, "path": str(live_wt)}),),
    )
    conn.execute(
        "INSERT INTO worktrees_projection_row VALUES ('harness', 'wt-dormant', ?)",
        (json.dumps({"status": "active", "session_lock_live": False, "live_rest": "idle", "path": str(dormant_wt)}),),
    )
    conn.commit()
    conn.close()

    by_name = {"wt-live.yaml": live_rec, "wt-dormant.yaml": dormant_rec}
    monkeypatch.setattr(app_footprint, "projection_path", lambda _root: db_path)
    monkeypatch.setattr(installer, "read_projects_registry", lambda strict=False: {"projects": {"harness": {}}})
    monkeypatch.setattr(repos, "list_repos", lambda strict=False: [])
    monkeypatch.setattr(cfg, "tracking_dir", lambda _repo=None: tdir)
    monkeypatch.setattr(
        tracking, "list_records",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("active_only must not scan all YAMLs")),
    )
    monkeypatch.setattr(tracking, "load_record", lambda path, **_kw: by_name[Path(path).name])
    monkeypatch.setattr(kor, "load_config_cached", lambda _r, _c: object())
    monkeypatch.setattr(kor, "is_local_admitted_record", lambda _rec, _cfg: True)
    monkeypatch.setattr(state_root, "resolve_pair", lambda _cfg, record=None: type("R", (), {"paired": True})())
    composed: list[str] = []

    def _fake_compose(**kw: Any) -> dict[str, Any]:
        composed.append(str(kw["cwd"]))
        return {"action": "updated", "changed": True}

    monkeypatch.setattr(knowledge_plugins, "compose_from_pair", _fake_compose)

    report = kor.refresh_paired_overlays(active_only=True)
    assert report["errors"] == []
    assert composed == [str(live_wt)]


def test_refresh_paired_overlays_active_only_expands_live_knowledge_to_dormant_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3
    import time as _time
    from agent_worktrees import app_footprint, config as cfg, installer, knowledge_plugins, repos, state_root, tracking

    dormant_harness = _init_git_repo(tmp_path / "dormant-harness")
    live_knowledge = _init_git_repo(tmp_path / "live-knowledge")
    tdirs = {
        "harness": tmp_path / "t-harness",
        "knowledge": tmp_path / "t-knowledge",
    }
    for d in tdirs.values():
        d.mkdir()
    harness_rec = tracking.WorktreeRecord(
        worktree_id="wt-h", branch="worktree/wt-h", worktree_path=str(dormant_harness),
        repo="harness", machine="test-host", platform="windows", status="active",
        started_at="2026-12-31T00:00:00", last_resumed_at="2026-12-31T00:00:00",
        resume_count=0, title=None, completed_at=None,
        pair_id="pair-asym", pair_role="harness", pair_kind="worktree", pair_ref="test-host/knowledge/wt-k",
    )
    knowledge_rec = tracking.WorktreeRecord(
        worktree_id="wt-k", branch="worktree/wt-k", worktree_path=str(live_knowledge),
        repo="knowledge", machine="test-host", platform="windows", status="active",
        started_at="2026-12-31T00:00:00", last_resumed_at="2026-12-31T00:00:00",
        resume_count=1, title=None, completed_at=None,
        pair_id="pair-asym", pair_role="knowledge", pair_kind="worktree", pair_ref="test-host/harness/wt-h",
    )
    (tdirs["harness"] / "wt-h.yaml").write_text("worktree_id: wt-h\n", encoding="utf-8")
    (tdirs["knowledge"] / "wt-k.yaml").write_text("worktree_id: wt-k\n", encoding="utf-8")

    db_path = tmp_path / "worktrees-current.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE worktrees_projection_head "
        "(project TEXT, schema_version INTEGER, generation TEXT, revision INTEGER, observed_at REAL, row_count INTEGER)"
    )
    conn.execute("CREATE TABLE worktrees_projection_row (project TEXT, worktree_id TEXT, payload TEXT)")
    now = _time.time()
    conn.execute("INSERT INTO worktrees_projection_head VALUES ('harness', 2, 'g', 1, ?, 1)", (now,))
    conn.execute("INSERT INTO worktrees_projection_head VALUES ('knowledge', 2, 'g', 1, ?, 1)", (now,))
    conn.execute(
        "INSERT INTO worktrees_projection_row VALUES ('harness', 'wt-h', ?)",
        (json.dumps({"status": "active", "session_lock_live": False, "live_rest": "busy", "path": str(dormant_harness)}),),
    )
    conn.execute(
        "INSERT INTO worktrees_projection_row VALUES ('knowledge', 'wt-k', ?)",
        (json.dumps({"status": "active", "session_bound_live": True, "live_rest": "idle", "path": str(live_knowledge)}),),
    )
    conn.commit()
    conn.close()

    by_name = {"wt-h.yaml": harness_rec, "wt-k.yaml": knowledge_rec}
    monkeypatch.setattr(app_footprint, "projection_path", lambda _root: db_path)
    monkeypatch.setattr(
        installer, "read_projects_registry",
        lambda strict=False: {"projects": {"harness": {}, "knowledge": {}}},
    )
    monkeypatch.setattr(repos, "list_repos", lambda strict=False: [])
    monkeypatch.setattr(cfg, "tracking_dir", lambda repo=None: tdirs[str(repo)])
    monkeypatch.setattr(
        tracking, "list_records",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("active_only must not scan all YAMLs")),
    )
    monkeypatch.setattr(tracking, "load_record", lambda path, **_kw: by_name[Path(path).name])
    monkeypatch.setattr(tracking, "find_paired_record", lambda rec: harness_rec if rec is knowledge_rec else None)
    harness_cfg = object()
    knowledge_cfg = object()
    monkeypatch.setattr(cfg, "load_config", lambda _p, project=None: harness_cfg if project == "harness" else knowledge_cfg)
    monkeypatch.setattr(kor, "load_config_cached", lambda r, _c: harness_cfg if r == "harness" else knowledge_cfg)
    monkeypatch.setattr(kor, "is_local_admitted_record", lambda _rec, _cfg: True)
    sibling_obj = type("S", (), {"role": "harness"})()
    monkeypatch.setattr(
        state_root, "resolve_pair",
        lambda _cfg, record=None: type("R", (), {"error": None, "paired": True, "sibling": sibling_obj})(),
    )
    composed: list[str] = []

    def _fake_compose(**kw: Any) -> dict[str, Any]:
        composed.append(str(kw["cwd"]))
        return {"action": "updated", "changed": True}

    monkeypatch.setattr(knowledge_plugins, "compose_from_pair", _fake_compose)

    report = kor.refresh_paired_overlays(active_only=True)
    assert report["errors"] == []
    assert composed == [str(dormant_harness)]



