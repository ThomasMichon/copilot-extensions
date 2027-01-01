"""Tests for pure-schema promoted-footprint settings.local.json overlays."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import (
    config as cfg,
    git_ops,
    installer,
    knowledge_plugins,
    permissions,
    promoted_footprint_overlay as pfo,
    repos,
    tracking,
)
from plugin_resolve.promoted_override import (
    LOCAL_MANIFEST_NAME,
    LOCAL_MANIFEST_SCHEMA,
    LOCAL_MANIFEST_VERSION,
    OVERRIDE_ENV,
    OVERRIDE_FILE_NAME,
    OVERRIDE_SCHEMA,
    OVERRIDE_VERSION,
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


def _make_promoted_footprint(
    root: Path, *, gen_id: str, commit: str, plugins: tuple[str, ...] = ("agent-worktrees", "efforts"),
) -> Path:
    gen_root = root / "generations" / gen_id
    market = gen_root / "marketplace"
    (market / ".github" / "plugin").mkdir(parents=True, exist_ok=True)
    (market / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({
            "name": "copilot-extensions",
            "plugins": [{"name": name, "source": f"plugins/{name}"} for name in plugins],
        }),
        encoding="utf-8",
    )
    for name in plugins:
        pdir = market / "plugins" / name
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")

    manifest: dict[str, Any] = {
        "schema": LOCAL_MANIFEST_SCHEMA,
        "version": LOCAL_MANIFEST_VERSION,
        "kind": "local-promotion",
        "source_commit": commit,
        "source_tree": "b" * 40,
        "generation_dir": f"generations/{gen_id}",
        "marketplace_dir": f"generations/{gen_id}/marketplace",
        "wheels_dir": f"generations/{gen_id}/wheels",
        "apps": ["agent-worktrees"],
    }
    (root / LOCAL_MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    return market.resolve()


def _write_override_config(suite_root: Path, footprint_root: Path) -> Path:
    suite_root.mkdir(parents=True, exist_ok=True)
    cfg = suite_root / OVERRIDE_FILE_NAME
    cfg.write_text(
        json.dumps({"schema": OVERRIDE_SCHEMA, "version": OVERRIDE_VERSION, "path": str(footprint_root)}),
        encoding="utf-8",
    )
    return cfg


def test_pure_schema_stamp_trust_generation_update_and_clean_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    copilot_home = tmp_path / "copilot-home"
    copilot_home.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))

    suite_root = tmp_path / "suite-state"
    footprint = tmp_path / "local-promoted"
    gen1_market = _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40)
    override_file = _write_override_config(suite_root, footprint)
    checkout = _init_git_repo(tmp_path / "repo-worktree")

    # 1. Stamp overlay + trust folder.
    first = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=True)
    assert first["action"] == "stamped"
    assert first["changed"] is True
    assert first["trusted"] is True

    # Pure Copilot schema ONLY in settings.local.json (zero _agentWorktrees* or non-Copilot keys).
    settings_path = checkout / ".github" / "copilot" / "settings.local.json"
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    assert set(data) == {"extraKnownMarketplaces"}
    assert data["extraKnownMarketplaces"] == {
        "copilot-extensions": {
            "source": {"source": "directory", "path": gen1_market.as_posix()}
        }
    }

    # ZERO non-Copilot files under ~/.copilot/ (only Copilot's own config.json + config.lock).
    copilot_entries = {entry.name for entry in copilot_home.iterdir()}
    assert copilot_entries <= {"config.json", "config.lock"}
    config_data = json.loads((copilot_home / "config.json").read_text(encoding="utf-8"))
    assert str(checkout.resolve()) in config_data["trustedFolders"]

    # Ownership ledger lives strictly in suite_root/agent-worktrees/.
    ledger = pfo.ledger_path(suite_root)
    assert ledger.is_file()
    assert not ledger.resolve().is_relative_to(copilot_home.resolve())

    # Git working tree stays 100% clean (excluded via .git/info/exclude).
    assert _git(checkout, "status", "--porcelain") == ""

    # 2. Idempotent re-sync is unchanged.
    second = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=True)
    assert second["action"] == "unchanged"
    assert second["changed"] is False

    # 3. Advancing to gen-2 updates settings.local.json cleanly in place.
    gen2_market = _make_promoted_footprint(footprint, gen_id="gen-2", commit="2" * 40)
    updated = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=True)
    assert updated["action"] == "updated"
    assert updated["changed"] is True
    data2 = json.loads(settings_path.read_text(encoding="utf-8"))
    assert set(data2) == {"extraKnownMarketplaces"}
    assert data2["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"] == gen2_market.as_posix()

    # 4. Removing machine override retires the overlay and removes empty settings.local.json + ledger.
    override_file.unlink()
    retired = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=True)
    assert retired["action"] == "retired"
    assert retired["changed"] is True
    assert not settings_path.exists()
    assert not ledger.exists()


def test_preserves_operator_edits_and_unrelated_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    copilot_home = tmp_path / "copilot-home"
    copilot_home.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))

    suite_root = tmp_path / "suite-state"
    footprint = tmp_path / "local-promoted"
    gen1_market = _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40)
    override_file = _write_override_config(suite_root, footprint)
    checkout = tmp_path / "checkout"
    settings_path = checkout / ".github" / "copilot" / "settings.local.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps({
            "extraKnownMarketplaces": {"other-mp": {"source": {"source": "directory", "path": "/tmp/other"}}},
            "enabledPlugins": {"custom@other-mp": True},
        }),
        encoding="utf-8",
    )

    stamped = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert stamped["action"] == "stamped"
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    assert set(data) == {"extraKnownMarketplaces", "enabledPlugins"}
    assert data["extraKnownMarketplaces"]["other-mp"]["source"]["path"] == "/tmp/other"
    assert data["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"] == gen1_market.as_posix()

    # Hand-editing copilot-extensions protects it from later updates AND retirement.
    data["extraKnownMarketplaces"]["copilot-extensions"] = {
        "source": {"source": "directory", "path": "/custom/operator/path"}
    }
    settings_path.write_text(json.dumps(data), encoding="utf-8")

    _make_promoted_footprint(footprint, gen_id="gen-2", commit="2" * 40)
    preserved = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert preserved["action"] == "preserved_operator_edit"
    assert preserved["changed"] is False
    live = json.loads(settings_path.read_text(encoding="utf-8"))
    assert live["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"] == "/custom/operator/path"

    override_file.unlink()
    retired = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert retired["action"] == "no-op"
    live_after = json.loads(settings_path.read_text(encoding="utf-8"))
    assert live_after["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"] == "/custom/operator/path"


def test_refuses_tracked_settings_local_json_on_stamp_and_retirement(tmp_path: Path) -> None:
    suite_root = tmp_path / "suite-state"
    footprint = tmp_path / "local-promoted"
    _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40)
    override_file = _write_override_config(suite_root, footprint)

    # Case 1: Already tracked before stamping -> refused fail-closed.
    checkout = _init_git_repo(tmp_path / "tracked-repo")
    settings_path = checkout / ".github" / "copilot" / "settings.local.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text("{}\n", encoding="utf-8")
    _git(checkout, "add", ".github/copilot/settings.local.json")
    _git(checkout, "-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-m", "Track local")

    with pytest.raises(pfo.PromotedFootprintOverlayError, match="tracked"):
        pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=False)

    # Case 2: Managed untracked overlay subsequently tracked via `git add -f` -> retirement refuses mutation.
    managed_repo = _init_git_repo(tmp_path / "managed-then-tracked")
    stamped = pfo.sync_checkout_overlay(managed_repo, suite_root=suite_root, env={}, ensure_trust=False)
    assert stamped["action"] == "stamped"
    managed_settings = managed_repo / ".github" / "copilot" / "settings.local.json"
    before_bytes = managed_settings.read_bytes()
    _git(managed_repo, "add", "-f", ".github/copilot/settings.local.json")
    _git(managed_repo, "-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-m", "Force track")

    override_file.unlink()
    with pytest.raises(pfo.PromotedFootprintOverlayError, match="tracked"):
        pfo.sync_checkout_overlay(managed_repo, suite_root=suite_root, env={}, ensure_trust=False)
    assert managed_settings.read_bytes() == before_bytes


def test_git_probe_failures_abort_and_git_runs_outside_ledger_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite_root = tmp_path / "suite-state"
    footprint = tmp_path / "local-promoted"
    _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40)
    _write_override_config(suite_root, footprint)
    checkout = _init_git_repo(tmp_path / "probe-repo")

    # Timeout in Git tracking probe aborts fail-closed without writing settings.local.json.
    def timeout_git(*_args: object, **_kwargs: object) -> Any:
        raise subprocess.TimeoutExpired(cmd="git", timeout=10)

    monkeypatch.setattr(pfo, "_git_index_confirms_untracked", lambda *_a, **_k: False)
    monkeypatch.setattr(git_ops, "git", timeout_git)
    with pytest.raises(pfo.PromotedFootprintOverlayError, match="Cannot verify Git tracking state"):
        pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert not (checkout / ".github" / "copilot" / "settings.local.json").exists()

    # Unexpected exit code from git check-ignore also aborts fail-closed.
    monkeypatch.undo()
    real_git = git_ops.git

    def bad_check_ignore(*args: str, **kwargs: Any) -> Any:
        if args and args[0] == "check-ignore":
            return subprocess.CompletedProcess(args=["git", *args], returncode=128, stdout=b"", stderr=b"fatal")
        return real_git(*args, **kwargs)

    monkeypatch.setattr(git_ops, "git", bad_check_ignore)
    with pytest.raises(pfo.PromotedFootprintOverlayError, match="Unexpected Git check-ignore status"):
        pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert not (checkout / ".github" / "copilot" / "settings.local.json").exists()

    # Verify ledger lock is NOT held while _ensure_git_ignored runs (non-blocking lock probe succeeds).
    monkeypatch.setattr(git_ops, "git", real_git)
    real_ensure = pfo._ensure_git_ignored
    ledger_lock_acquirable: list[bool] = []

    def spy_ensure(target: Path) -> None:
        ledger_file = pfo.ledger_path(suite_root)
        ledger_file.parent.mkdir(parents=True, exist_ok=True)
        with tracking._RecordLock(ledger_file, timeout=0.2, require_sidecar=True):
            ledger_lock_acquirable.append(True)
        real_ensure(target)

    monkeypatch.setattr(pfo, "_ensure_git_ignored", spy_ensure)
    result = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert result["action"] == "stamped"
    assert ledger_lock_acquirable == [True]


def test_absent_override_and_ledger_under_symlinked_profile_is_noop(tmp_path: Path) -> None:
    real_home = tmp_path / "real-home"
    (real_home / ".copilot-extensions").mkdir(parents=True)
    linked_home = tmp_path / "linked-home"
    try:
        linked_home.symlink_to(real_home, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    linked_suite = linked_home / ".copilot-extensions"
    checkout = tmp_path / "plain-checkout"
    checkout.mkdir()

    res = pfo.sync_checkout_overlay(checkout, suite_root=linked_suite, env={}, ensure_trust=False)
    assert res["action"] == "no-op"
    assert res["changed"] is False


def test_knowledge_overlay_cooperates_when_both_paired_checkouts_stamped_across_recompose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite_root = tmp_path / "suite-state"
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)

    footprint = tmp_path / "local-promoted"
    gen1_market = _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40)
    _write_override_config(suite_root, footprint)

    harness = _init_git_repo(tmp_path / "harness")
    (harness / ".github" / "copilot").mkdir(parents=True)
    (harness / ".github" / "copilot" / "settings.json").write_text(
        json.dumps({
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
            },
            "enabledPlugins": {"agent-worktrees@copilot-extensions": True},
        }),
        encoding="utf-8",
    )

    knowledge = _init_git_repo(tmp_path / "knowledge")
    (knowledge / ".github" / "copilot").mkdir(parents=True)
    (knowledge / ".github" / "copilot" / "settings.json").write_text(
        json.dumps({
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
            },
            "enabledPlugins": {"efforts@copilot-extensions": True},
        }),
        encoding="utf-8",
    )

    # Stamp BOTH harness and knowledge checkouts (exact paired-worktree creation behavior).
    pfo.sync_checkout_overlay(harness, suite_root=suite_root, env={}, ensure_trust=False)
    pfo.sync_checkout_overlay(knowledge, suite_root=suite_root, env={}, ensure_trust=False)

    # Compose TWICE: both first and subsequent compositions must keep zero conflicts,
    # keep efforts@copilot-extensions enabled, never adopt copilot-extensions into
    # knowledge's marker, and preserve the local promoted directory override.
    for _ in range(2):
        composed = knowledge_plugins.compose(harness, knowledge)
        assert composed["conflicts"]["marketplaces"] == []
        assert composed["conflicts"]["enabled_plugins"] == []
        assert "copilot-extensions" in composed["harness_owned_marketplaces"]
        assert "efforts@copilot-extensions" in composed["enabled_plugins"]

        final_settings = json.loads(
            (harness / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8")
        )
        assert (
            final_settings["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]
            == gen1_market.as_posix()
        )
        assert final_settings["enabledPlugins"]["efforts@copilot-extensions"] is True
        marker = final_settings.get("_agentWorktreesKnowledgePluginOverlay", {})
        assert "copilot-extensions" not in marker.get("marketplaces", {})


def test_refresh_managed_overlays_and_cli_prunes_stale_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    suite_root = tmp_path / "suite-state"
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    footprint = tmp_path / "local-promoted"
    gen1_market = _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40)
    monkeypatch.setenv(OVERRIDE_ENV, str(footprint))

    keep = tmp_path / "keep-checkout"
    keep.mkdir()
    ephemeral = tmp_path / "ephemeral-checkout"
    ephemeral.mkdir()

    report = pfo.refresh_managed_overlays(
        checkouts=[keep, ephemeral], suite_root=suite_root, ensure_trust=False,
    )
    assert report["override_active"] is True
    assert report["processed"] == 2
    assert report["changed"] == 2
    assert report["errors"] == []

    # Delete ephemeral checkout and run managed refresh (via CLI) -> prunes stale ledger entry.
    import shutil
    shutil.rmtree(ephemeral)
    monkeypatch.setattr(pfo, "_collect_managed_checkouts", lambda **_kw: ([keep], [
        pfo._normalize_key(ephemeral / ".github" / "copilot" / "settings.local.json")
    ]))

    rc = pfo.cmd_refresh_promoted_overlays(
        argparse.Namespace(checkout=[], no_anchors=False, no_worktrees=False, no_trust=True, json=True)
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["marketplace_dir"] == str(gen1_market)
    assert payload["pruned_stale_entries"] == 1


def test_preserves_unowned_matching_entry_across_updates_and_retirement(tmp_path: Path) -> None:
    suite_root = tmp_path / "suite-state"
    footprint = tmp_path / "local-promoted"
    gen1_market = _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40)
    override_file = _write_override_config(suite_root, footprint)

    checkout = tmp_path / "operator-authored"
    settings_path = checkout / ".github" / "copilot" / "settings.local.json"
    settings_path.parent.mkdir(parents=True)
    operator_entry = {"source": {"source": "directory", "path": gen1_market.as_posix()}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": operator_entry}}),
        encoding="utf-8",
    )

    # Even though value equals desired, there is no ledger ownership -> must not claim it.
    res = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert res["action"] == "preserved_operator_edit"
    assert not pfo.ledger_path(suite_root).exists()

    # Generation advance and override retirement leave the operator-authored entry intact.
    _make_promoted_footprint(footprint, gen_id="gen-2", commit="2" * 40)
    res2 = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert res2["action"] == "preserved_operator_edit"
    override_file.unlink()
    res3 = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert res3["action"] == "no-op"
    final = json.loads(settings_path.read_text(encoding="utf-8"))
    assert final["extraKnownMarketplaces"]["copilot-extensions"] == operator_entry


def test_transfers_knowledge_owned_copilot_extensions_entry_to_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite_root = tmp_path / "suite-state"
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)

    harness = _init_git_repo(tmp_path / "harness-pre")
    knowledge = _init_git_repo(tmp_path / "knowledge-pre")
    (knowledge / ".github" / "copilot").mkdir(parents=True)
    (knowledge / ".github" / "copilot" / "settings.json").write_text(
        json.dumps({
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
            },
            "enabledPlugins": {"efforts@copilot-extensions": True},
        }),
        encoding="utf-8",
    )

    # Compose knowledge BEFORE promoted override exists: knowledge owns copilot-extensions in its marker.
    composed = knowledge_plugins.compose(harness, knowledge)
    assert "copilot-extensions" in composed["marketplaces"]

    # Now enable promoted-footprint override and stamp: ownership transfers cleanly to external ledger.
    footprint = tmp_path / "local-promoted"
    gen1_market = _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40)
    _write_override_config(suite_root, footprint)

    stamped = pfo.sync_checkout_overlay(harness, suite_root=suite_root, env={}, ensure_trust=False)
    assert stamped["action"] == "stamped"
    assert stamped["changed"] is True
    data = json.loads((harness / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8"))
    assert data["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"] == gen1_market.as_posix()
    assert "copilot-extensions" not in data["_agentWorktreesKnowledgePluginOverlay"]["marketplaces"]
    assert data["enabledPlugins"]["efforts@copilot-extensions"] is True


def test_refuses_overlay_when_gitignore_negation_keeps_settings_unignored(tmp_path: Path) -> None:
    suite_root = tmp_path / "suite-state"
    footprint = tmp_path / "local-promoted"
    _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40)
    _write_override_config(suite_root, footprint)

    checkout = _init_git_repo(tmp_path / "negated-ignore-repo")
    (checkout / ".gitignore").write_text("!/.github/copilot/settings.local.json\n", encoding="utf-8")
    _git(checkout, "add", ".gitignore")
    _git(checkout, "-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-m", "Negate ignore")

    with pytest.raises(pfo.PromotedFootprintOverlayError, match="remains unignored"):
        pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert not (checkout / ".github" / "copilot" / "settings.local.json").exists()


def test_discovery_excludes_inventory_repos_foreign_records_and_honors_filters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite_root = tmp_path / "suite-state"
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    footprint = tmp_path / "local-promoted"
    _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40)
    _write_override_config(suite_root, footprint)

    admitted_anchor = tmp_path / "admitted-anchor"
    admitted_anchor.mkdir()
    inventory_only = tmp_path / "inventory-reference"
    inventory_only.mkdir()
    foreign_wt = tmp_path / "foreign-wt"
    foreign_wt.mkdir()
    terminal_wt = tmp_path / "terminal-wt"
    terminal_wt.mkdir()

    # Only admitted_anchor is in projects registry; inventory_only is only in repos.list_repos().
    monkeypatch.setattr(
        installer,
        "read_projects_registry",
        lambda strict=False: {"projects": {"demo": {"anchor": str(admitted_anchor)}}},
    )
    monkeypatch.setattr(
        repos,
        "list_repos",
        lambda strict=False: [
            repos.RepoEntry(name="ref-only", repo_class="reference", paths={"linux": str(inventory_only)})
        ],
    )
    foreign_record = tracking.WorktreeRecord(
        worktree_id="wt-foreign",
        branch="worktree/wt-foreign",
        worktree_path=str(foreign_wt),
        repo="demo",
        machine="other-host",
        platform=cfg.detect_platform(),
        status="active",
        started_at="2026-12-10T00:00:00Z",
        last_resumed_at="",
        resume_count=0,
        title="",
        completed_at=None,
    )
    terminal_record = tracking.WorktreeRecord(
        worktree_id="wt-term",
        branch="worktree/wt-term",
        worktree_path=str(terminal_wt),
        repo="demo",
        machine="local-host",
        platform=cfg.detect_platform(),
        status="finalized",
        started_at="2026-12-10T00:00:00Z",
        last_resumed_at="",
        resume_count=0,
        title="",
        completed_at="2026-12-10T01:00:00Z",
    )
    monkeypatch.setattr(cfg, "load_config", lambda _path=None, *, project=None: cfg.Config(
        machine="local-host", platform=cfg.detect_platform(), srcroot=str(tmp_path), repo_name=project or "demo",
    ))
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: tmp_path / "tracking")
    monkeypatch.setattr(
        tracking,
        "list_records",
        lambda _path, copy_records=False: [foreign_record, terminal_record],
    )

    targets, _stale = pfo._collect_managed_checkouts(
        anchors=True, worktrees=True, retiring=False, suite_root=suite_root,
    )
    assert targets == [admitted_anchor.resolve()]
    assert inventory_only.resolve() not in targets
    assert foreign_wt.resolve() not in targets
    assert terminal_wt.resolve() not in targets

    # Stamp admitted_anchor so ledger has an entry, then verify --no-anchors --no-worktrees touches 0 targets.
    pfo.sync_checkout_overlay(admitted_anchor, suite_root=suite_root, env={}, ensure_trust=False)
    filtered = pfo.refresh_managed_overlays(
        anchors=False, worktrees=False, suite_root=suite_root, env={}, ensure_trust=False,
    )
    assert filtered["processed"] == 0
    assert filtered["changed"] == 0


def test_folder_trust_error_caught_per_checkout_in_json_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    suite_root = tmp_path / "suite-state"
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    footprint = tmp_path / "local-promoted"
    _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40)
    monkeypatch.setenv(OVERRIDE_ENV, str(footprint))

    first = tmp_path / "first-checkout"
    first.mkdir()
    second = tmp_path / "second-checkout"
    second.mkdir()

    def flaky_trust(path: str) -> bool:
        if Path(path).resolve() == first.resolve():
            raise permissions.FolderTrustError("simulated config.lock timeout")
        return True

    monkeypatch.setattr(permissions, "ensure_trusted_folder", flaky_trust)
    rc = pfo.cmd_refresh_promoted_overlays(
        argparse.Namespace(
            checkout=[str(first), str(second)],
            no_anchors=False,
            no_worktrees=False,
            no_trust=False,
            json=True,
        )
    )
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["processed"] == 1
    assert len(payload["errors"]) == 1
    assert "simulated config.lock timeout" in payload["errors"][0]["error"]
    assert (second / ".github" / "copilot" / "settings.local.json").is_file()


def test_cli_argv_dispatch_reaches_refresh_promoted_overlays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import __main__ as aw_main

    suite_root = tmp_path / "suite-state"
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    footprint = tmp_path / "local-promoted"
    gen1_market = _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40)
    monkeypatch.setenv(OVERRIDE_ENV, str(footprint))

    checkout = tmp_path / "cli-target"
    checkout.mkdir()

    monkeypatch.setattr(
        sys,
        "argv",
        ["agent-worktrees", "refresh-promoted-overlays", "--checkout", str(checkout), "--no-trust", "--json"],
    )
    rc = aw_main.main()
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["marketplace_dir"] == str(gen1_market)
    assert payload["changed"] == 1
    assert (checkout / ".github" / "copilot" / "settings.local.json").is_file()


def test_hosting_denied_blocks_active_stamp_and_trust_but_retains_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    copilot_home = tmp_path / "copilot-home"
    copilot_home.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))

    suite_root = tmp_path / "suite-state"
    footprint = tmp_path / "local-promoted"
    _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40)
    override_file = _write_override_config(suite_root, footprint)

    checkout = tmp_path / "denied-repo"
    checkout.mkdir()
    # First stamp while hosting is allowed so ledger owns the entry.
    stamped = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert stamped["action"] == "stamped"
    settings_path = checkout / ".github" / "copilot" / "settings.local.json"
    assert settings_path.is_file()

    # Now project sets expose_agent: false -> active refresh must skip mutation & trust.
    policy_dir = checkout / ".copilot-extensions" / "agent-worktrees"
    policy_dir.mkdir(parents=True)
    (policy_dir / "config.yaml").write_text("expose_agent: false\n", encoding="utf-8")

    _make_promoted_footprint(footprint, gen_id="gen-2", commit="2" * 40)
    denied = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=True)
    assert denied["action"] == "hosting_denied"
    assert denied["changed"] is False
    assert denied["trusted"] is False
    assert not (copilot_home / "config.json").exists()

    # Ownership-based retirement still succeeds cleanly when the machine override is removed.
    override_file.unlink()
    retired = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=True)
    assert retired["action"] == "retired"
    assert retired["changed"] is True
    assert not settings_path.exists()


def test_discovery_uses_project_scoped_config_and_follows_paired_knowledge_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite_root = tmp_path / "suite-state"
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)

    proj_a_wt = tmp_path / "proj-a-wt"
    proj_a_wt.mkdir()
    proj_b_wt = tmp_path / "proj-b-wt"
    proj_b_wt.mkdir()
    paired_k_wt = tmp_path / "paired-knowledge-wt"
    paired_k_wt.mkdir()

    # Knowledge repo is intentionally ABSENT from projects.yaml.
    monkeypatch.setattr(
        installer,
        "read_projects_registry",
        lambda strict=False: {"projects": {"proj-a": {}, "proj-b": {}}},
    )
    monkeypatch.setattr(repos, "list_repos", lambda strict=False: [])

    seen_config_paths: list[tuple[Path | None, str | None]] = []
    machine_by_project = {"proj-a": "machine-a", "proj-b": "machine-b", "knowledge-only": "machine-a"}

    def scoped_load(path: Path | None = None, *, project: str | None = None) -> cfg.Config:
        seen_config_paths.append((path, project))
        name = project or "proj-a"
        return cfg.Config(
            machine=machine_by_project[name],
            platform=cfg.detect_platform(),
            srcroot=str(tmp_path),
            repo_name=name,
        )

    monkeypatch.setattr(cfg, "load_config", scoped_load)
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_path / "projects" / (name or "default"))

    tracking_root = tmp_path / "tracking"
    (tracking_root / "knowledge-only").mkdir(parents=True)
    pair_yaml = tracking_root / "knowledge-only" / "wt-k1.yaml"
    pair_yaml.write_text("placeholder\n", encoding="utf-8")
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: tracking_root / (name or "default"))

    rec_a = tracking.WorktreeRecord(
        worktree_id="wt-a1",
        branch="worktree/wt-a1",
        worktree_path=str(proj_a_wt),
        repo="proj-a",
        machine="machine-a",
        platform=cfg.detect_platform(),
        status="active",
        started_at="2026-12-10T00:00:00Z",
        last_resumed_at="",
        resume_count=0,
        title="",
        completed_at=None,
        pair_ref=tracking.format_claim_ref("machine-a", "knowledge-only", "wt-k1"),
        pair_kind="worktree",
    )
    rec_b = tracking.WorktreeRecord(
        worktree_id="wt-b1",
        branch="worktree/wt-b1",
        worktree_path=str(proj_b_wt),
        repo="proj-b",
        machine="machine-b",
        platform=cfg.detect_platform(),
        status="active",
        started_at="2026-12-10T00:00:00Z",
        last_resumed_at="",
        resume_count=0,
        title="",
        completed_at=None,
    )
    rec_k = tracking.WorktreeRecord(
        worktree_id="wt-k1",
        branch="worktree/wt-k1",
        worktree_path=str(paired_k_wt),
        repo="knowledge-only",
        machine="machine-a",
        platform=cfg.detect_platform(),
        status="active",
        started_at="2026-12-10T00:00:00Z",
        last_resumed_at="",
        resume_count=0,
        title="",
        completed_at=None,
    )

    records_by_dir = {
        tracking_root / "proj-a": [rec_a],
        tracking_root / "proj-b": [rec_b],
    }
    monkeypatch.setattr(
        tracking,
        "list_records",
        lambda path, copy_records=False: records_by_dir.get(path, []),
    )
    monkeypatch.setattr(
        tracking,
        "load_record",
        lambda path: rec_k if path == pair_yaml else rec_a,
    )

    targets, _stale = pfo._collect_managed_checkouts(
        anchors=False, worktrees=True, retiring=False, suite_root=suite_root,
    )
    assert set(targets) == {proj_a_wt.resolve(), proj_b_wt.resolve(), paired_k_wt.resolve()}
    assert (tmp_path / "projects" / "proj-a" / "config.yaml", "proj-a") in seen_config_paths
    assert (tmp_path / "projects" / "proj-b" / "config.yaml", "proj-b") in seen_config_paths
    assert (tmp_path / "projects" / "knowledge-only" / "config.yaml", "knowledge-only") in seen_config_paths


def test_refresh_managed_overlays_skips_discovery_when_inactive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite_root = tmp_path / "empty-suite"
    discovery_calls = 0

    def forbid_discovery(**_kwargs: Any) -> tuple[list[Path], list[str]]:
        nonlocal discovery_calls
        discovery_calls += 1
        raise AssertionError("discovery must not run when neither override nor ledger exists")

    monkeypatch.setattr(pfo, "_collect_managed_checkouts", forbid_discovery)
    report = pfo.refresh_managed_overlays(suite_root=suite_root, env={}, ensure_trust=False)
    assert report == {
        "override_active": False,
        "marketplace_dir": None,
        "processed": 0,
        "changed": 0,
        "pruned_stale_entries": 0,
        "results": [],
        "errors": [],
    }
    assert discovery_calls == 0


def _make_constant_promoted_footprint(
    root: Path, *, commit: str, plugins: tuple[str, ...] = ("agent-worktrees", "efforts"),
) -> Path:
    market = root / "marketplace"
    (market / ".github" / "plugin").mkdir(parents=True, exist_ok=True)
    (market / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({
            "name": "copilot-extensions",
            "plugins": [{"name": name, "source": f"plugins/{name}"} for name in plugins],
        }),
        encoding="utf-8",
    )
    for name in plugins:
        pdir = market / "plugins" / name
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    (root / "wheels").mkdir(parents=True, exist_ok=True)
    (root / "apps" / "agent-worktrees").mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "schema": LOCAL_MANIFEST_SCHEMA,
        "version": LOCAL_MANIFEST_VERSION,
        "kind": "local-promotion",
        "source_commit": commit,
        "source_tree": "b" * 40,
        "marketplace_dir": "marketplace",
        "wheels_dir": "wheels",
        "apps": ["agent-worktrees"],
    }
    (root / LOCAL_MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    return market.resolve()


def test_discovery_includes_live_git_worktree_list_checkouts_unindexed_and_detached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite_root = tmp_path / "suite-state"
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    footprint = tmp_path / "local-promoted"
    const_market = _make_constant_promoted_footprint(footprint, commit="c" * 40)
    _write_override_config(suite_root, footprint)

    anchor = _init_git_repo(tmp_path / "demo-anchor")
    unindexed_wt = tmp_path / "unindexed-wt"
    detached_wt = tmp_path / "detached-wt"
    _git(anchor, "worktree", "add", "-b", "feature/unindexed", str(unindexed_wt))
    _git(anchor, "worktree", "add", "--detach", str(detached_wt))

    monkeypatch.setattr(
        installer,
        "read_projects_registry",
        lambda strict=False: {"projects": {"demo": {"anchor": str(anchor)}}},
    )
    monkeypatch.setattr(repos, "list_repos", lambda strict=False: [])
    monkeypatch.setattr(cfg, "load_config", lambda _path=None, *, project=None: cfg.Config(
        machine="local-host", platform=cfg.detect_platform(), srcroot=str(tmp_path), repo_name=project or "demo",
    ))
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: tmp_path / "empty-tracking")
    monkeypatch.setattr(tracking, "list_records", lambda _path, copy_records=False: [])

    # Both anchors and worktrees -> anchor + unindexed + detached all discovered and stamped.
    report = pfo.refresh_managed_overlays(
        anchors=True, worktrees=True, suite_root=suite_root, env={}, ensure_trust=False,
    )
    assert report["errors"] == []
    discovered = {Path(item["checkout"]).resolve() for item in report["results"]}
    assert discovered == {anchor.resolve(), unindexed_wt.resolve(), detached_wt.resolve()}
    for wt in (anchor, unindexed_wt, detached_wt):
        data = json.loads((wt / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8"))
        assert data["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"] == const_market.as_posix()

    # --no-anchors discovers only the linked worktrees (excluding the anchor itself).
    wt_only, _ = pfo._collect_managed_checkouts(
        anchors=False, worktrees=True, retiring=False, suite_root=suite_root,
    )
    assert set(wt_only) == {unindexed_wt.resolve(), detached_wt.resolve()}

    # Pure bare anchors (HEAD + objects/, no .git directory) also discover linked worktrees.
    bare_anchor = tmp_path / "bare-anchor.git"
    _git(anchor, "clone", "--bare", str(anchor), str(bare_anchor))
    bare_wt = tmp_path / "bare-linked-wt"
    _git(bare_anchor, "worktree", "add", "--detach", str(bare_wt))
    assert not (bare_anchor / ".git").exists()
    assert [p.resolve() for p in pfo._list_live_git_worktrees(bare_anchor)] == [bare_wt.resolve()]


def test_surgically_reconciles_stale_or_repaired_footprint_entry_preserving_enabled_plugins(
    tmp_path: Path,
) -> None:
    suite_root = tmp_path / "suite-state"
    footprint = tmp_path / "local-promoted"
    const_market = _make_constant_promoted_footprint(footprint, commit="d" * 40)
    _write_override_config(suite_root, footprint)

    # Case 1: Unindexed checkout pointing at a PRUNED generations/<old>/marketplace alongside enabledPlugins.
    pruned_checkout = _init_git_repo(tmp_path / "pruned-wt")
    pruned_settings = pruned_checkout / ".github" / "copilot" / "settings.local.json"
    pruned_settings.parent.mkdir(parents=True)
    pruned_settings.write_text(
        json.dumps({
            "enabledPlugins": {"custom@other-mp": True, "efforts@copilot-extensions": True},
            "extraKnownMarketplaces": {
                "other-mp": {"source": {"source": "directory", "path": "/opt/other"}},
                "copilot-extensions": {
                    "source": {
                        "source": "directory",
                        "path": (footprint / "generations" / "pruned-deadbeef" / "marketplace").as_posix(),
                    }
                },
            },
        }),
        encoding="utf-8",
    )
    res1 = pfo.sync_checkout_overlay(pruned_checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert res1["action"] == "stamped"
    assert res1["changed"] is True
    repaired1 = json.loads(pruned_settings.read_text(encoding="utf-8"))
    assert repaired1["enabledPlugins"] == {"custom@other-mp": True, "efforts@copilot-extensions": True}
    assert repaired1["extraKnownMarketplaces"]["other-mp"]["source"]["path"] == "/opt/other"
    assert repaired1["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"] == const_market.as_posix()

    # Case 2: Checkout manually repointed to constant <footprint>/marketplace with stale/missing ledger.
    manual_checkout = _init_git_repo(tmp_path / "manual-wt")
    manual_settings = manual_checkout / ".github" / "copilot" / "settings.local.json"
    manual_settings.parent.mkdir(parents=True)
    manual_settings.write_text(
        json.dumps({
            "enabledPlugins": {"my-plugin@custom": True},
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": const_market.as_posix()}
                }
            },
        }),
        encoding="utf-8",
    )
    res2 = pfo.sync_checkout_overlay(manual_checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert res2["action"] != "preserved_operator_edit"
    repaired2 = json.loads(manual_settings.read_text(encoding="utf-8"))
    assert repaired2["enabledPlugins"] == {"my-plugin@custom": True}
    assert repaired2["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"] == const_market.as_posix()

    # Case 3: Genuine operator override OUTSIDE footprint_root remains preserved untouched.
    custom_checkout = _init_git_repo(tmp_path / "custom-wt")
    custom_settings = custom_checkout / ".github" / "copilot" / "settings.local.json"
    custom_settings.parent.mkdir(parents=True)
    custom_settings.write_text(
        json.dumps({
            "enabledPlugins": {"my-plugin@custom": True},
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": "/custom/operator/fork"}
                }
            },
        }),
        encoding="utf-8",
    )
    res3 = pfo.sync_checkout_overlay(custom_checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert res3["action"] == "preserved_operator_edit"
    assert res3["changed"] is False
    kept3 = json.loads(custom_settings.read_text(encoding="utf-8"))
    assert kept3["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"] == "/custom/operator/fork"


def test_promoted_marketplace_override_skips_github_auth_probe_and_routes_global_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import update_auth_sources as sources, update_events, update_runtime

    copilot_home = tmp_path / "copilot-home"
    copilot_home.mkdir()
    (copilot_home / "settings.json").write_text(
        json.dumps({
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "github", "repo": "example-org/copilot-extensions"}
                }
            },
            "enabledPlugins": {"agent-vault@copilot-extensions": True},
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg, "copilot_home", lambda **_kw: copilot_home)

    fp = tmp_path / "local-promoted"
    mp = _make_constant_promoted_footprint(fp, commit="e" * 40, plugins=("agent-vault",))
    monkeypatch.setenv(OVERRIDE_ENV, str(fp))

    # Even with context=None (user-global target), copilot-extensions resolves as local directory -> no GitHub auth source.
    effective = sources.settings(None)
    assert effective.marketplaces["copilot-extensions"]["source"] == {
        "source": "directory",
        "path": mp.as_posix(),
    }
    assert sources.marketplaces(None) == []

    # And _update_registered_plugins materializes the local overlay on anchor BEFORE acquisition
    # and routes context=None targets through that materialized context (never falling back to GitHub).
    suite_root = tmp_path / "suite-state"
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    anchor = _init_git_repo(tmp_path / "project-anchor")
    seen_cwds: list[Path | None] = []
    seen_overlay_paths: list[str] = []
    monkeypatch.setattr(update_runtime, "_core_helper", lambda _name, local: local)
    monkeypatch.setattr(update_runtime, "_project_update_context", lambda: anchor)

    def _fake_refresh(_mp_name: str, *, cwd: Path | None = None) -> bool:
        seen_cwds.append(cwd)
        assert cwd is not None
        doc = json.loads((cwd / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8"))
        seen_overlay_paths.append(doc["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"])
        return True

    def _fake_browse(_mp_name: str, *, cwd: Path | None = None) -> set[str]:
        return {"agent-vault"}

    def _fake_update(_name: str, _mp_name: str, *, cwd: Path | None = None) -> str:
        seen_cwds.append(cwd)
        return "OK"

    monkeypatch.setattr(update_runtime, "_refresh_marketplace", _fake_refresh)
    monkeypatch.setattr(update_runtime, "_browse_marketplace_plugins", _fake_browse)
    monkeypatch.setattr(update_runtime, "_update_one_plugin_payload", _fake_update)
    monkeypatch.setattr(update_events, "enter", lambda *_a, **_kw: None)
    monkeypatch.setattr(update_events, "record", lambda *_a, **_kw: None)

    targets = {
        "agent-vault": update_runtime._RegisteredPluginTarget(
            None, update_runtime._PluginActivation.ACTIVE, (),
        )
    }
    assert update_runtime._update_registered_plugins(targets=targets) is True
    assert seen_cwds == [anchor.resolve(), anchor.resolve()]
    assert seen_overlay_paths == [mp.as_posix()]

    # When no project anchor is available, promoted_acquisition_contexts falls back to an isolated temp dir
    # AND holds the shared .rw.lock for the duration of acquisition (blocking exclusive writers).
    rw_lock_path = fp.parent / f".{fp.name}.rw.lock"

    def _can_acquire_exclusive(lock_file: Path) -> bool:
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if sys.platform == "win32":
                import msvcrt

                os.lseek(fd, 1 << 30, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                except OSError:
                    return False
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                return True
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return False
            fcntl.flock(fd, fcntl.LOCK_UN)
            return True
        finally:
            os.close(fd)

    with pfo.promoted_acquisition_contexts([None], fallback_resolver=lambda: None) as ctx_map:
        iso_ctx = ctx_map[None]
        assert iso_ctx is not None and iso_ctx.is_dir()
        iso_doc = json.loads((iso_ctx / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8"))
        assert iso_doc["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"] == mp.as_posix()
        assert rw_lock_path.is_file()
        assert _can_acquire_exclusive(rw_lock_path) is False
    assert _can_acquire_exclusive(rw_lock_path) is True

    # Preserved remote (GitHub) operator override MUST NOT be used for local acquisition -> routes to isolated_dir
    # without modifying the operator's settings.local.json.
    remote_checkout = _init_git_repo(tmp_path / "remote-op-checkout")
    remote_cfg = remote_checkout / ".github" / "copilot" / "settings.local.json"
    remote_cfg.parent.mkdir(parents=True)
    remote_doc = {
        "extraKnownMarketplaces": {
            "copilot-extensions": {
                "source": {"source": "github", "repo": "custom-org/copilot-extensions"}
            }
        }
    }
    remote_cfg.write_text(json.dumps(remote_doc), encoding="utf-8")
    with pfo.promoted_acquisition_contexts([remote_checkout], fallback_resolver=lambda: None) as rmap:
        selected = rmap[remote_checkout]
        assert selected is not None and selected.resolve() != remote_checkout.resolve()
        sel_doc = json.loads((selected / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8"))
        assert sel_doc["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"] == mp.as_posix()
    assert json.loads(remote_cfg.read_text(encoding="utf-8")) == remote_doc



def test_cli_json_handles_permission_error_during_override_resolution(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def raise_perm(**_kwargs: Any) -> Any:
        raise PermissionError("override file unreadable")

    monkeypatch.setattr(pfo, "resolve_promoted_marketplace_override", raise_perm)
    rc = pfo.cmd_refresh_promoted_overlays(
        argparse.Namespace(checkout=[], no_anchors=False, no_worktrees=False, no_trust=True, json=True)
    )
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "override file unreadable" in payload["error"]


def test_discovery_includes_worktree_and_knowledge_class_repos_from_repos_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite_root = tmp_path / "suite-state"
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    footprint = tmp_path / "local-promoted"
    const_market = _make_constant_promoted_footprint(footprint, commit="f" * 40)
    _write_override_config(suite_root, footprint)

    wt_repo_anchor = _init_git_repo(tmp_path / "copilot-extensions-anchor")
    wt_repo_child = tmp_path / "copilot-extensions-wt1"
    _git(wt_repo_anchor, "worktree", "add", "-b", "worktree/child-1", str(wt_repo_child))

    knowledge_anchor = _init_git_repo(tmp_path / "dotfiles-anchor")
    reference_anchor = _init_git_repo(tmp_path / "reference-anchor")
    singleton_anchor = _init_git_repo(tmp_path / "singleton-anchor")

    plat = cfg.detect_platform()
    # None of these repos are listed in projects.yaml — discovery must still include
    # worktree/knowledge classes from repos.yaml while strictly excluding reference/singleton.
    monkeypatch.setattr(installer, "read_projects_registry", lambda strict=False: {"projects": {}})
    monkeypatch.setattr(
        repos,
        "list_repos",
        lambda strict=False: [
            repos.RepoEntry(name="copilot-extensions", repo_class="worktree", paths={plat: str(wt_repo_anchor)}),
            repos.RepoEntry(name="dotfiles", repo_class="knowledge", paths={plat: str(knowledge_anchor)}),
            repos.RepoEntry(name="odsp-web", repo_class="reference", paths={plat: str(reference_anchor)}),
            repos.RepoEntry(name="solo", repo_class="singleton", paths={plat: str(singleton_anchor)}),
        ],
    )
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: tmp_path / "empty-tracking")
    monkeypatch.setattr(tracking, "list_records", lambda _path, copy_records=False: [])

    report = pfo.refresh_managed_overlays(
        anchors=True, worktrees=True, suite_root=suite_root, env={}, ensure_trust=False,
    )
    assert report["errors"] == []
    discovered = {Path(item["checkout"]).resolve() for item in report["results"]}
    assert discovered == {
        wt_repo_anchor.resolve(),
        wt_repo_child.resolve(),
        knowledge_anchor.resolve(),
    }
    assert reference_anchor.resolve() not in discovered
    assert singleton_anchor.resolve() not in discovered
    for checkout in (wt_repo_anchor, wt_repo_child, knowledge_anchor):
        doc = json.loads((checkout / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8"))
        assert doc["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"] == const_market.as_posix()


def test_heals_main_marketplace_and_default_github_entries_while_preserving_custom_forks(
    tmp_path: Path,
) -> None:
    suite_root = tmp_path / "suite-state"
    footprint = tmp_path / "local-promoted"
    const_market = _make_constant_promoted_footprint(footprint, commit="a" * 40)
    _write_override_config(suite_root, footprint)

    # 1. Existing worktree pointing to Manager-owned main-marketplace without a prior ledger
    #    heals cleanly when switching to a local-promotion override.
    wt_main = _init_git_repo(tmp_path / "wt-from-main-mp")
    wt_main_settings = wt_main / ".github" / "copilot" / "settings.local.json"
    wt_main_settings.parent.mkdir(parents=True)
    wt_main_settings.write_text(
        json.dumps({
            "enabledPlugins": {"efforts@copilot-extensions": True},
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": (suite_root / "main-marketplace").as_posix()}
                }
            },
        }),
        encoding="utf-8",
    )
    res_main = pfo.sync_checkout_overlay(wt_main, suite_root=suite_root, env={}, ensure_trust=False)
    assert res_main["action"] == "stamped"
    assert res_main["changed"] is True
    doc_main = json.loads(wt_main_settings.read_text(encoding="utf-8"))
    assert doc_main["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"] == const_market.as_posix()
    assert doc_main["enabledPlugins"] == {"efforts@copilot-extensions": True}

    # 2. Existing worktree with default upstream GitHub ThomasMichon/copilot-extensions
    #    heals cleanly to the local promotion footprint.
    wt_gh = _init_git_repo(tmp_path / "wt-from-github")
    wt_gh_settings = wt_gh / ".github" / "copilot" / "settings.local.json"
    wt_gh_settings.parent.mkdir(parents=True)
    wt_gh_settings.write_text(
        json.dumps({
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}
                }
            },
        }),
        encoding="utf-8",
    )
    res_gh = pfo.sync_checkout_overlay(wt_gh, suite_root=suite_root, env={}, ensure_trust=False)
    assert res_gh["action"] == "stamped"
    assert res_gh["changed"] is True
    doc_gh = json.loads(wt_gh_settings.read_text(encoding="utf-8"))
    assert doc_gh["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"] == const_market.as_posix()

    # 3. Custom GitHub fork remains strictly preserved.
    wt_fork = _init_git_repo(tmp_path / "wt-custom-fork")
    wt_fork_settings = wt_fork / ".github" / "copilot" / "settings.local.json"
    wt_fork_settings.parent.mkdir(parents=True)
    wt_fork_settings.write_text(
        json.dumps({
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "github", "repo": "custom-org/copilot-extensions"}
                }
            },
        }),
        encoding="utf-8",
    )
    res_fork = pfo.sync_checkout_overlay(wt_fork, suite_root=suite_root, env={}, ensure_trust=False)
    assert res_fork["action"] == "preserved_operator_edit"
    assert res_fork["changed"] is False


def test_dynamic_repair_runs_at_launch_and_background_refresh_and_fails_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import local_cache_refresh, worktree_trust

    suite_root = tmp_path / "suite-state"
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    footprint = tmp_path / "local-promoted"
    const_market = _make_constant_promoted_footprint(footprint, commit="e" * 40)
    _write_override_config(suite_root, footprint)
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)

    wt_harness = _init_git_repo(tmp_path / "existing-harness-wt")
    wt_knowledge = _init_git_repo(tmp_path / "existing-knowledge-wt")

    tracking_root = tmp_path / "tracking"
    (tracking_root / "dotfiles").mkdir(parents=True)
    pair_yaml = tracking_root / "dotfiles" / "wt-k.yaml"
    pair_yaml.write_text("placeholder\n", encoding="utf-8")
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: tracking_root / (name or "demo"))
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_path / "projects" / (name or "demo"))
    test_cfg = cfg.Config(
        machine="local-host", platform=cfg.detect_platform(), srcroot=str(tmp_path), repo_name="demo",
    )
    monkeypatch.setattr(cfg, "load_config", lambda _p=None, *, project=None: cfg.Config(
        machine="local-host", platform=cfg.detect_platform(), srcroot=str(tmp_path), repo_name=project or "demo",
    ))

    rec_h = tracking.WorktreeRecord(
        worktree_id="wt-h",
        branch="worktree/wt-h",
        worktree_path=str(wt_harness),
        repo="demo",
        machine="local-host",
        platform=cfg.detect_platform(),
        status="active",
        started_at="2026-12-10T00:00:00Z",
        last_resumed_at="",
        resume_count=0,
        title="",
        completed_at=None,
        pair_ref=tracking.format_claim_ref("local-host", "dotfiles", "wt-k"),
        pair_kind="worktree",
    )
    rec_k = tracking.WorktreeRecord(
        worktree_id="wt-k",
        branch="worktree/wt-k",
        worktree_path=str(wt_knowledge),
        repo="dotfiles",
        machine="local-host",
        platform=cfg.detect_platform(),
        status="active",
        started_at="2026-12-10T00:00:00Z",
        last_resumed_at="",
        resume_count=0,
        title="",
        completed_at=None,
    )
    monkeypatch.setattr(tracking, "load_record", lambda path: rec_k if path == pair_yaml else rec_h)
    monkeypatch.setattr(worktree_trust, "ensure_record_trusted", lambda _r, _c=None: True)
    monkeypatch.setattr(local_cache_refresh, "prepare_tool_roster", lambda *_a, **_k: None)

    # 1. worktree_trust.prepare_for_launch dynamically repairs BOTH harness & paired knowledge worktrees.
    worktree_trust.prepare_for_launch(rec_h, test_cfg, defer_projections=True)
    for wt in (wt_harness, wt_knowledge):
        doc = json.loads((wt / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8"))
        assert doc["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"] == const_market.as_posix()

    # 2. local_cache_refresh.prepare_for_launch dynamically repairs an existing checkout.
    wt_sync = _init_git_repo(tmp_path / "existing-sync-wt")
    local_cache_refresh.prepare_for_launch(wt_sync, config=test_cfg)
    doc_sync = json.loads((wt_sync / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8"))
    assert doc_sync["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"] == const_market.as_posix()

    # 3. sync_checkout_overlay_best_effort fails open with stderr warning instead of breaking launch.
    missing = tmp_path / "does-not-exist"
    err_res = pfo.sync_checkout_overlay_best_effort(missing, suite_root=suite_root, env={})
    assert err_res["action"] == "error"
    assert err_res["changed"] is False
    assert "[promoted-overlay] skipped repair" in capsys.readouterr().err


def test_tool_profile_owned_github_entry_preserved_and_subdirectory_normalizes_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import knowledge_overlay as k_overlay, local_cache_refresh

    suite_root = tmp_path / "suite-state"
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    footprint = tmp_path / "local-promoted"
    const_market = _make_constant_promoted_footprint(footprint, commit="c" * 40)
    _write_override_config(suite_root, footprint)
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)

    # 1. Tool-profile-owned upstream GitHub entry must NOT be healed (avoids tool plugin conflicts
    #    on consecutive preparations).
    tool_wt = _init_git_repo(tmp_path / "tool-owned-wt")
    tool_settings = tool_wt / ".github" / "copilot" / "settings.local.json"
    tool_settings.parent.mkdir(parents=True)
    gh_entry = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    tool_doc = {
        "extraKnownMarketplaces": {"copilot-extensions": gh_entry},
        k_overlay.KEY: {
            "version": 1,
            "extraKnownMarketplaces": {"copilot-extensions": gh_entry},
        },
    }
    tool_settings.write_text(json.dumps(tool_doc), encoding="utf-8")
    for _ in range(2):
        res = pfo.sync_checkout_overlay(tool_wt, suite_root=suite_root, env={}, ensure_trust=False)
        assert res["action"] == "preserved_operator_edit"
        assert res["changed"] is False
        assert json.loads(tool_settings.read_text(encoding="utf-8")) == tool_doc

    # 2. Subdirectory path passed to local_cache_refresh.prepare_for_launch repairs checkout root,
    #    never writing src/.github/copilot/settings.local.json.
    sub_wt = _init_git_repo(tmp_path / "subdir-wt")
    src_dir = sub_wt / "src" / "nested"
    src_dir.mkdir(parents=True)
    monkeypatch.setattr(local_cache_refresh, "prepare_tool_roster", lambda *_a, **_k: None)
    local_cache_refresh.prepare_for_launch(src_dir)
    assert not (src_dir / ".github" / "copilot" / "settings.local.json").exists()
    root_settings = sub_wt / ".github" / "copilot" / "settings.local.json"
    assert root_settings.is_file()
    assert json.loads(root_settings.read_text(encoding="utf-8"))["extraKnownMarketplaces"][
        "copilot-extensions"
    ]["source"]["path"] == const_market.as_posix()


def test_unchanged_sync_fast_path_skips_git_and_ledger_writes_and_worker_marks_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import local_cache_worker

    suite_root = tmp_path / "suite-state"
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    footprint = tmp_path / "local-promoted"
    const_market = _make_constant_promoted_footprint(footprint, commit="b" * 40)
    _write_override_config(suite_root, footprint)
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)

    # 1. Fast path on already-stamped checkout performs 0 git calls and 0 ledger writes.
    wt = _init_git_repo(tmp_path / "fast-path-wt")
    first = pfo.sync_checkout_overlay(wt, suite_root=suite_root, env={}, ensure_trust=False)
    assert first["action"] == "stamped" and first["changed"] is True

    git_calls = 0
    ledger_writes = 0
    real_git = git_ops.git
    real_commit = pfo._commit_ledger_entry

    def count_git(*args: Any, **kwargs: Any) -> Any:
        nonlocal git_calls
        git_calls += 1
        return real_git(*args, **kwargs)

    def count_commit(*args: Any, **kwargs: Any) -> Any:
        nonlocal ledger_writes
        ledger_writes += 1
        return real_commit(*args, **kwargs)

    monkeypatch.setattr(git_ops, "git", count_git)
    monkeypatch.setattr(pfo, "_commit_ledger_entry", count_commit)
    second = pfo.sync_checkout_overlay(wt, suite_root=suite_root, env={}, ensure_trust=False)
    assert second["action"] == "unchanged" and second["changed"] is False
    assert git_calls == 0
    assert ledger_writes == 0

    # 2. Background SessionStart worker marks restart_required=True when overlay changes.
    from agent_worktrees import guarded_anchors

    monkeypatch.setattr(git_ops, "git", real_git)
    monkeypatch.setattr(pfo, "_commit_ledger_entry", real_commit)
    monkeypatch.setattr(guarded_anchors, "prepare", lambda _root: "")
    worker_wt = _init_git_repo(tmp_path / "worker-wt")
    meta_dir = local_cache_worker.metadata_directory(worker_wt)
    assert meta_dir is not None
    meta_dir.mkdir(parents=True, exist_ok=True)
    rc = local_cache_worker.run(worker_wt, meta_dir)
    assert rc == 0
    state = json.loads((meta_dir / "request.json").read_text(encoding="utf-8"))
    assert state["phase"] == "done"
    assert state["result"]["restart_required"] is True
    doc = json.loads((worker_wt / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8"))
    assert doc["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"] == const_market.as_posix()


def test_non_utf8_git_exclude_falls_back_cleanly_and_checkout_lock_respects_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    suite_root = tmp_path / "suite-state"
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    footprint = tmp_path / "local-promoted"
    _make_constant_promoted_footprint(footprint, commit="f" * 40)
    _write_override_config(suite_root, footprint)
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)

    # 1. Non-UTF-8 bytes in .git/info/exclude fall back cleanly instead of raising UnicodeDecodeError.
    wt = _init_git_repo(tmp_path / "non-utf8-exclude-wt")
    first = pfo.sync_checkout_overlay(wt, suite_root=suite_root, env={}, ensure_trust=False)
    assert first["action"] == "stamped"
    exclude_file = wt / ".git" / "info" / "exclude"
    exclude_file.write_bytes(b"# Windows-1252 comment: caf\xe9\n/.github/copilot/settings.local.json\n")
    assert pfo._git_exclude_already_present(wt) is False
    second = pfo.sync_checkout_overlay_best_effort(wt, suite_root=suite_root, env={}, ensure_trust=False)
    assert second["action"] == "unchanged"
    assert second["changed"] is False

    # 2. Contention on the checkout overlay transaction lock honors short lock_timeout without stalling 30s.
    import threading

    settings_path = wt / ".github" / "copilot" / "settings.local.json"
    lock_target = knowledge_plugins._overlay_lock_target(settings_path)
    lock_held = threading.Event()
    release_lock = threading.Event()

    def _hold_lock() -> None:
        with tracking._RecordLock(lock_target, timeout=5.0, require_sidecar=True):
            lock_held.set()
            release_lock.wait(timeout=10.0)

    holder = threading.Thread(target=_hold_lock, daemon=True)
    holder.start()
    assert lock_held.wait(timeout=5.0)
    try:
        started = time.monotonic()
        contended = pfo.sync_checkout_overlay_best_effort(
            wt, suite_root=suite_root, env={}, ensure_trust=False, lock_timeout=0.05,
        )
        elapsed = time.monotonic() - started
    finally:
        release_lock.set()
        holder.join(timeout=5.0)
    assert contended["action"] == "error"
    assert elapsed < 5.0


def test_source_commit_only_metadata_refresh_skips_git_probes_and_batches_ledger_and_trust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    copilot_home = tmp_path / "copilot-home"
    copilot_home.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))

    suite_root = tmp_path / "suite-state"
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    footprint = tmp_path / "local-promoted"
    _make_constant_promoted_footprint(footprint, commit="1" * 40)
    _write_override_config(suite_root, footprint)
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)

    checkouts = [_init_git_repo(tmp_path / f"wt-{idx}") for idx in range(3)]

    ledger_writes = 0
    real_write_ledger = pfo._write_ledger_unlocked

    def _count_ledger_writes(*args: Any, **kwargs: Any) -> Any:
        nonlocal ledger_writes
        ledger_writes += 1
        return real_write_ledger(*args, **kwargs)

    trust_batches = 0
    real_trust_batch = permissions._ensure_trusted_folders

    def _count_trust_batches(*args: Any, **kwargs: Any) -> Any:
        nonlocal trust_batches
        trust_batches += 1
        return real_trust_batch(*args, **kwargs)

    monkeypatch.setattr(pfo, "_write_ledger_unlocked", _count_ledger_writes)
    monkeypatch.setattr(permissions, "_ensure_trusted_folders", _count_trust_batches)

    # 1. Initial refresh across 3 checkouts batches folder trust into 1 write.
    first = pfo.refresh_managed_overlays(
        checkouts=checkouts, suite_root=suite_root, env={}, ensure_trust=True,
    )
    assert first["errors"] == []
    assert first["processed"] == 3
    assert first["changed"] == 3
    assert trust_batches == 1

    # 2. Advancing source_commit while marketplace_dir stays identical (e.g. main-marketplace)
    #    updates ledger metadata in ONE batched write and performs ZERO git subprocesses.
    _make_constant_promoted_footprint(footprint, commit="2" * 40)
    git_calls = 0
    real_git = git_ops.git

    def _forbid_git(*args: Any, **kwargs: Any) -> Any:
        nonlocal git_calls
        git_calls += 1
        return real_git(*args, **kwargs)

    monkeypatch.setattr(git_ops, "git", _forbid_git)
    ledger_writes = 0
    second = pfo.refresh_managed_overlays(
        checkouts=checkouts, suite_root=suite_root, env={}, ensure_trust=True,
    )
    assert second["errors"] == []
    assert second["processed"] == 3
    assert second["changed"] == 0
    assert git_calls == 0
    assert ledger_writes == 1
    ledger_doc = json.loads(pfo.ledger_path(suite_root).read_text(encoding="utf-8"))
    assert all(entry["source_commit"] == "2" * 40 for entry in ledger_doc["entries"].values())


def test_refuses_first_stamp_when_info_exclude_negates_or_has_leading_space_or_bom_gitignore(
    tmp_path: Path,
) -> None:
    suite_root = tmp_path / "suite-state"
    footprint = tmp_path / "local-promoted"
    _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40)
    _write_override_config(suite_root, footprint)

    # 1. Negated rule inside .git/info/exclude must fall back to git and refuse.
    checkout = _init_git_repo(tmp_path / "negated-exclude-repo")
    exclude_file = checkout / ".git" / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    exclude_file.write_text(
        "/.github/copilot/settings.local.json\n!/.github/copilot/settings.local.json\n",
        encoding="utf-8",
    )
    assert pfo._git_exclude_already_present(checkout) is False
    with pytest.raises(pfo.PromotedFootprintOverlayError, match="path remains unignored"):
        pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert not (checkout / ".github" / "copilot" / "settings.local.json").exists()

    # 2. Leading-space rule in info/exclude is NOT treated as matching the canonical rule.
    spaced = _init_git_repo(tmp_path / "spaced-exclude-repo")
    spaced_exclude = spaced / ".git" / "info" / "exclude"
    spaced_exclude.parent.mkdir(parents=True, exist_ok=True)
    spaced_exclude.write_text(" /.github/copilot/settings.local.json\n", encoding="utf-8")
    assert pfo._git_exclude_already_present(spaced) is False

    # 3. UTF-8 BOM on .gitignore before first-line negation must be detected and refused.
    bom_repo = _init_git_repo(tmp_path / "bom-gitignore-repo")
    bom_exclude = bom_repo / ".git" / "info" / "exclude"
    bom_exclude.parent.mkdir(parents=True, exist_ok=True)
    bom_exclude.write_text("/.github/copilot/settings.local.json\n", encoding="utf-8")
    (bom_repo / ".gitignore").write_bytes(b"\xef\xbb\xbf!/.github/copilot/settings.local.json\n")
    with pytest.raises(pfo.PromotedFootprintOverlayError, match="path remains unignored"):
        pfo.sync_checkout_overlay(bom_repo, suite_root=suite_root, env={}, ensure_trust=False)
    assert not (bom_repo / ".github" / "copilot" / "settings.local.json").exists()

    # 4. Adding a .gitignore negation after initial stamp must cause a metadata-only
    #    source_commit refresh to fall back to _ensure_git_ignored and fail closed.
    stamped_repo = _init_git_repo(tmp_path / "post-stamp-negation-repo")
    const_fp = tmp_path / "const-fp"
    _make_constant_promoted_footprint(const_fp, commit="a" * 40)
    _write_override_config(suite_root, const_fp)
    first = pfo.sync_checkout_overlay(stamped_repo, suite_root=suite_root, env={}, ensure_trust=False)
    assert first["action"] == "stamped"
    (stamped_repo / ".gitignore").write_text("!/.github/copilot/settings.local.json\n", encoding="utf-8")
    _make_constant_promoted_footprint(const_fp, commit="b" * 40)
    with pytest.raises(pfo.PromotedFootprintOverlayError, match="path remains unignored"):
        pfo.sync_checkout_overlay(stamped_repo, suite_root=suite_root, env={}, ensure_trust=False)


def test_refresh_managed_overlays_keeps_settings_and_ledger_consistent_on_concurrent_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite_root = tmp_path / "suite-state"
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    footprint = tmp_path / "local-promoted"
    gen1_market = _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40)
    _write_override_config(suite_root, footprint)
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)

    wt1 = _init_git_repo(tmp_path / "wt-1")
    wt2 = _init_git_repo(tmp_path / "wt-2")
    pfo.sync_checkout_overlay(wt1, suite_root=suite_root, env={}, ensure_trust=False)
    pfo.sync_checkout_overlay(wt2, suite_root=suite_root, env={}, ensure_trust=False)

    # Interleaving A (after checkout lock): wt1 metadata-only update is queued, then
    # a concurrent writer advances wt1 to gen-2 before batch flush -> CAS keeps gen-2.
    # Interleaving B (before checkout lock): a concurrent writer advances wt2 to gen-2
    # after the batch snapshot was taken but before wt2's checkout lock is acquired ->
    # wt2 re-reads live ledger and commits settings + ledger consistently under lock.
    from plugin_resolve import resolve_promoted_marketplace_override as real_resolve

    gen2_market: Path | None = None
    real_sync = pfo.sync_checkout_overlay
    injected = {"done": False}

    def _interleaving_sync(checkout_path: str | Path, *args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal gen2_market
        result = real_sync(checkout_path, *args, **kwargs)
        if not injected["done"] and Path(checkout_path).resolve() == wt1.resolve():
            injected["done"] = True
            gen2_market = _make_promoted_footprint(footprint, gen_id="gen-2", commit="2" * 40)
            gen2_override = real_resolve(root=suite_root, env={})
            assert gen2_override is not None
            # Concurrent sync advances wt1 (already processed) AND wt2 (not yet processed) to gen-2.
            real_sync(wt1, override=gen2_override, suite_root=suite_root, env={}, ensure_trust=False)
            real_sync(wt2, override=gen2_override, suite_root=suite_root, env={}, ensure_trust=False)
        return result

    monkeypatch.setattr(pfo, "sync_checkout_overlay", _interleaving_sync)
    _make_promoted_footprint(footprint, gen_id="gen-1", commit="3" * 40)
    stale_batch_override = real_resolve(root=suite_root, env={})
    assert stale_batch_override is not None
    monkeypatch.setattr(pfo, "resolve_promoted_marketplace_override", lambda **_k: stale_batch_override)

    report = pfo.refresh_managed_overlays(
        checkouts=[wt1, wt2], suite_root=suite_root, env={}, ensure_trust=False,
    )
    assert report["errors"] == []
    assert gen2_market is not None

    ledger_doc = json.loads(pfo.ledger_path(suite_root).read_text(encoding="utf-8"))
    wt1_key = pfo._normalize_key(wt1 / pfo._SETTINGS_REL)
    wt2_key = pfo._normalize_key(wt2 / pfo._SETTINGS_REL)
    # wt1 (concurrent update after lock): CAS preserves gen-2 in ledger matching gen-2 settings.
    assert ledger_doc["entries"][wt1_key]["source_commit"] == "2" * 40
    assert ledger_doc["entries"][wt1_key]["value"]["source"]["path"] == gen2_market.as_posix()
    # wt2 (concurrent update before lock): settings.local.json and ledger remain 100% consistent
    # (never gen-1 settings paired with a gen-2 ledger record).
    wt2_settings = json.loads((wt2 / pfo._SETTINGS_REL).read_text(encoding="utf-8"))
    assert wt2_settings["extraKnownMarketplaces"]["copilot-extensions"] == ledger_doc["entries"][wt2_key]["value"]
    assert gen1_market != gen2_market


def test_refresh_managed_overlays_active_only_uses_projection_skips_dormant_and_falls_back_on_stale_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3
    import time as _time
    from agent_worktrees import _promoted_overlay_discovery as disc, app_footprint, config as cfg, installer, repos, tracking

    suite_root = tmp_path / "suite"
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    footprint = tmp_path / "promoted"
    _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40)
    _write_override_config(suite_root, footprint)
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)

    anchor = _init_git_repo(tmp_path / "demo-anchor")
    live_wt = _init_git_repo(tmp_path / "live-wt")
    live_idle_bridge_wt = _init_git_repo(tmp_path / "live-idle-bridge-wt")
    unobserved_wt = _init_git_repo(tmp_path / "unobserved-wt")
    foreign_wt = _init_git_repo(tmp_path / "foreign-wt")
    missing_rec_wt = _init_git_repo(tmp_path / "missing-rec-wt")
    exited_busy_wt = _init_git_repo(tmp_path / "exited-busy-wt")
    dormant_wt = _init_git_repo(tmp_path / "dormant-wt")

    tdir = tmp_path / "tracking"
    tdir.mkdir()

    def _rec(wid: str, path: Path) -> tracking.WorktreeRecord:
        (tdir / f"{wid}.yaml").write_text(f"worktree_id: {wid}\n", encoding="utf-8")
        return tracking.WorktreeRecord(
            worktree_id=wid, branch=f"worktree/{wid}", worktree_path=str(path),
            repo="demo", machine="test-host", platform="windows", status="active",
            started_at="2026-12-31T00:00:00", last_resumed_at="2026-12-31T00:00:00",
            resume_count=1, title=None, completed_at=None,
        )

    by_name = {
        "wt-live.yaml": _rec("wt-live", live_wt),
        "wt-live-bridge.yaml": _rec("wt-live-bridge", live_idle_bridge_wt),
        "wt-unobserved.yaml": _rec("wt-unobserved", unobserved_wt),
        "wt-foreign.yaml": _rec("wt-foreign", foreign_wt),
    }

    db_path = tmp_path / "worktrees-current.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE worktrees_projection_head "
        "(project TEXT, schema_version INTEGER, generation TEXT, revision INTEGER, observed_at REAL, row_count INTEGER)"
    )
    conn.execute(
        "CREATE TABLE worktrees_projection_row (project TEXT, worktree_id TEXT, payload TEXT)"
    )
    now = _time.time()
    # Resident production writer persists schema_version = 2 (NAMING_FREE_STORAGE_VERSION).
    conn.execute("INSERT INTO worktrees_projection_head VALUES (?, 2, 'g', 1, ?, 8)", ("demo", now))
    conn.execute(
        "INSERT INTO worktrees_projection_row VALUES (?, ?, ?)",
        ("demo", "wt-live", json.dumps({"status": "active", "session_lock_live": True, "path": str(live_wt)})),
    )
    conn.execute(
        "INSERT INTO worktrees_projection_row VALUES (?, ?, ?)",
        ("demo", "wt-live-bridge", json.dumps({"status": "active", "session_bridge_live": True, "live_rest": "idle", "path": str(live_idle_bridge_wt)})),
    )
    conn.execute(
        "INSERT INTO worktrees_projection_row VALUES (?, ?, ?)",
        ("demo", "wt-unobserved", json.dumps({"status": "active", "session_lock_live": None, "session_lock_observation_unavailable": True, "mux_observation_unavailable": True, "path": str(unobserved_wt)})),
    )
    conn.execute(
        "INSERT INTO worktrees_projection_row VALUES (?, ?, ?)",
        ("demo", "wt-foreign", json.dumps({"status": "active", "session_lock_live": True, "path": str(foreign_wt)})),
    )
    conn.execute(
        "INSERT INTO worktrees_projection_row VALUES (?, ?, ?)",
        ("demo", "wt-missing-rec", json.dumps({"status": "active", "session_lock_live": True, "path": str(missing_rec_wt)})),
    )
    conn.execute(
        "INSERT INTO worktrees_projection_row VALUES (?, ?, ?)",
        ("demo", "wt-exited-busy", json.dumps({"status": "active", "session_lock_live": False, "session_bound_live": False, "session_bridge_live": False, "mux_session": False, "live_rest": "busy", "path": str(exited_busy_wt)})),
    )
    conn.execute(
        "INSERT INTO worktrees_projection_row VALUES (?, ?, ?)",
        ("demo", "wt-dormant", json.dumps({"status": "active", "session_lock_live": False, "mux_session": False, "live_rest": "idle", "path": str(dormant_wt)})),
    )
    conn.execute(
        "INSERT INTO worktrees_projection_row VALUES (?, ?, ?)",
        ("demo", "wt-archived", json.dumps({"status": "archived", "session_lock_live": True, "path": str(dormant_wt)})),
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(app_footprint, "projection_path", lambda _root: db_path)
    monkeypatch.setattr(
        installer, "read_projects_registry",
        lambda strict=False: {"projects": {"demo": {"anchor": str(anchor)}}},
    )
    monkeypatch.setattr(repos, "list_repos", lambda strict=False: [])
    monkeypatch.setattr(cfg, "tracking_dir", lambda _repo=None: tdir)
    monkeypatch.setattr(
        tracking, "list_records",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("active_only must not scan all YAMLs for covered repo")),
    )
    monkeypatch.setattr(tracking, "load_record", lambda path, **_kw: by_name[Path(path).name])
    monkeypatch.setattr(disc, "load_config_cached", lambda _r, _c: object())
    monkeypatch.setattr(disc, "is_local_admitted_record", lambda rec, _cfg: rec.worktree_id != "wt-foreign")
    list_wt_calls: list[Path] = []

    def _fake_list_wt(a: Path) -> list[Path]:
        list_wt_calls.append(a)
        return [anchor, live_wt, live_idle_bridge_wt, unobserved_wt, exited_busy_wt, dormant_wt]

    monkeypatch.setattr(pfo, "_list_live_git_worktrees", _fake_list_wt)

    report = pfo.refresh_managed_overlays(
        suite_root=suite_root, env={}, ensure_trust=False, active_only=True,
    )
    assert report["errors"] == []
    assert list_wt_calls == []
    checked = {Path(item["checkout"]).resolve() for item in report["results"]}
    assert checked == {anchor.resolve(), live_wt.resolve(), live_idle_bridge_wt.resolve(), unobserved_wt.resolve()}
    assert not (foreign_wt / pfo._SETTINGS_REL).exists()
    assert not (missing_rec_wt / pfo._SETTINGS_REL).exists()
    assert not (dormant_wt / pfo._SETTINGS_REL).exists()
    assert not (exited_busy_wt / pfo._SETTINGS_REL).exists()

    # Stale projection (>24h) falls back to normal discovery including dormant worktrees.
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE worktrees_projection_head SET observed_at = ?", (now - 90000.0,))
    conn.commit()
    conn.close()
    monkeypatch.setattr(tracking, "list_records", lambda *_a, **_kw: [])
    fallback = pfo.refresh_managed_overlays(
        suite_root=suite_root, env={}, ensure_trust=False, active_only=True,
    )
    assert fallback["errors"] == []
    assert list_wt_calls == [anchor.resolve()]
    assert dormant_wt.resolve() in {Path(item["checkout"]).resolve() for item in fallback["results"]}


def test_checkout_refresh_restores_unpinned_upstream_declaration_on_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Takeover of an unpinned default Git/URL declaration records original_value, carries it
    across refreshes, and restores it on rollback only if the live entry still matches."""
    copilot_home = tmp_path / "copilot-home"
    copilot_home.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))

    suite_root = tmp_path / "suite-state"
    footprint = tmp_path / "local-promoted"
    gen1_market = _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40)
    override_file = _write_override_config(suite_root, footprint)
    checkout = _init_git_repo(tmp_path / "repo-wt")

    orig_decl = {
        "source": {
            "source": "git",
            "url": "https://github.com/ThomasMichon/copilot-extensions.git",
        }
    }
    settings_path = checkout / ".github" / "copilot" / "settings.local.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": orig_decl}}, indent=2) + "\n",
        encoding="utf-8",
    )

    # 1. First takeover records original_value.
    first = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert first["action"] == "stamped"
    assert first["changed"] is True
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    assert data["extraKnownMarketplaces"]["copilot-extensions"] == {
        "source": {"source": "directory", "path": gen1_market.as_posix()}
    }

    # 2. Subsequent refresh to Gen 2 carries original_value forward.
    gen2_market = _make_promoted_footprint(footprint, gen_id="gen-2", commit="2" * 40)
    second = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert second["action"] == "updated"
    assert second["changed"] is True
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    assert data["extraKnownMarketplaces"]["copilot-extensions"] == {
        "source": {"source": "directory", "path": gen2_market.as_posix()}
    }

    # 3. Rollback restores the original unpinned Git/URL declaration when still stamped.
    override_file.unlink()
    retired = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert retired["action"] == "retired"
    assert retired["changed"] is True
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    assert data["extraKnownMarketplaces"]["copilot-extensions"] == orig_decl

    # 4. If operator deletes the entry before rollback, rollback does NOT re-insert original_value.
    _write_override_config(suite_root, footprint)
    pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=False)
    settings_path.write_text(json.dumps({"theme": "dark"}, indent=2) + "\n", encoding="utf-8")
    override_file.unlink()
    retired_absent = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, env={}, ensure_trust=False)
    assert retired_absent["action"] == "retired"
    assert retired_absent["changed"] is False
    assert json.loads(settings_path.read_text(encoding="utf-8")) == {"theme": "dark"}

