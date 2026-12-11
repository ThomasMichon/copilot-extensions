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

from agent_worktrees import git_ops, knowledge_plugins, promoted_footprint_overlay as pfo, tracking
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
