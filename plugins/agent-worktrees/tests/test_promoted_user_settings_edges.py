"""Focused edge-case and compatibility tests for user-global marketplace reconciliation."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from agent_worktrees import _promoted_user_settings as pus
from agent_worktrees import promoted_footprint_overlay as pfo
from agent_worktrees._promoted_user_settings import (
    _user_ledger_path,
    sync_user_global_marketplace,
)
from agent_worktrees.promoted_footprint_ledger import PromotedFootprintOverlayError
from plugin_resolve import PromotedMarketplaceOverride


@pytest.fixture(autouse=True)
def _clean_promoted_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)


def _make_main_marketplace(home: Path) -> tuple[Path, Path, PromotedMarketplaceOverride]:
    suite = home / ".copilot-extensions"
    market = suite / "main-marketplace"
    (market / ".github" / "plugin").mkdir(parents=True)
    (market / "plugins" / "agent-worktrees").mkdir(parents=True)
    (market / "plugins" / "agent-worktrees" / "plugin.json").write_text(
        json.dumps({"name": "agent-worktrees", "version": "1.0.0"}), encoding="utf-8",
    )
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    (market / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({
            "name": "copilot-extensions",
            "plugins": [{"name": "agent-worktrees", "source": "./plugins/agent-worktrees"}],
        }),
        encoding="utf-8",
    )
    (market / ".github" / "release-pipeline-state.json").write_text(
        json.dumps({"last_promotion": {"dev_head": "a" * 40}}), encoding="utf-8",
    )
    (suite / "main-marketplace-state.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.main-marketplace",
            "version": 1,
            "commit": "a" * 40,
            "tree": "b" * 40,
            "source_repo": "https://github.com/ThomasMichon/copilot-extensions.git",
            "path": str(market),
        }),
        encoding="utf-8",
    )
    override = PromotedMarketplaceOverride(
        footprint_root=market,
        generation_root=market,
        marketplace_dir=market,
        generation_dir="main-marketplace",
        source_commit="a" * 40,
        plugins={},
    )
    return suite, market, override


@pytest.mark.parametrize("bad_selector", ["", "   \n", "corrupt\n", "unknown\n"])
def test_malformed_or_empty_install_footprint_never_triggers_rollback(
    tmp_path: Path, bad_selector: str,
) -> None:
    suite, _market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior}}),
        encoding="utf-8",
    )
    assert sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)["changed"] is True
    stamped_bytes = settings_path.read_bytes()

    (suite / "install-footprint").write_text(bad_selector, encoding="utf-8")
    res = sync_user_global_marketplace(None, suite_root=suite, copilot_home=copilot_home)
    assert res["action"] == "skipped_standing_new_footprint"
    assert res["changed"] is False
    assert settings_path.read_bytes() == stamped_bytes
    assert _user_ledger_path(suite).is_file()


@pytest.mark.parametrize("bad_ledger", [
    {"schema": pus.USER_LEDGER_SCHEMA, "version": 2, "entries": {}},
    {"schema": pus.USER_LEDGER_SCHEMA, "entries": {}},
    {
        "schema": pus.USER_LEDGER_SCHEMA,
        "version": 1,
        "entries": {
            "placeholder": {
                "settings_path": "placeholder",
                "prior_value": None,
                "stamped_value": {"source": {"source": "directory", "path": "/tmp/m"}},
            }
        },
    },
])
def test_rejects_unsupported_ledger_version_or_missing_had_prior(
    tmp_path: Path, bad_ledger: dict[str, Any],
) -> None:
    suite, _market, _override = _make_main_marketplace(tmp_path)
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "directory", "path": "/tmp/m"}}}}),
        encoding="utf-8",
    )
    before = settings_path.read_bytes()
    payload = json.loads(json.dumps(bad_ledger))
    if "placeholder" in payload.get("entries", {}):
        key = pus._normalize_settings_key(settings_path)
        entry = payload["entries"].pop("placeholder")
        entry["settings_path"] = str(settings_path)
        payload["entries"][key] = entry
    ledger = _user_ledger_path(suite)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(PromotedFootprintOverlayError):
        sync_user_global_marketplace(None, suite_root=suite, copilot_home=copilot_home)
    assert settings_path.read_bytes() == before


def test_unmatched_pending_record_is_retired_without_adopting_operator_equivalent_path(
    tmp_path: Path,
) -> None:
    suite, market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"

    # Simulate interruption after pending write (desired = market.as_posix()), before settings write,
    # followed by operator writing an equivalent path spelling (e.g. with trailing slash).
    operator_entry = {"source": {"source": "directory", "path": market.as_posix() + "/"}}
    assert operator_entry != override.marketplace_definition()
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": operator_entry}}),
        encoding="utf-8",
    )
    pus._update_user_ledger_entry(
        suite,
        settings_path,
        {
            "settings_path": str(settings_path),
            "had_prior": True,
            "prior_value": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}},
            "stamped_value": override.marketplace_definition(),
            "pending_stamped_value": override.marketplace_definition(),
            "pending": True,
        },
    )

    res = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res["action"] == "unchanged"
    # Unmatched pending record must be retired rather than adopting operator's equivalent path.
    assert not _user_ledger_path(suite).exists()
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    rb = sync_user_global_marketplace(None, suite_root=suite, copilot_home=copilot_home)
    assert rb["changed"] is False
    assert json.loads(settings_path.read_text(encoding="utf-8"))[
        "extraKnownMarketplaces"
    ]["copilot-extensions"] == operator_entry


def test_live_source_recheck_aborts_write_if_override_file_appears_after_pending_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite, market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior}}),
        encoding="utf-8",
    )
    before = settings_path.read_bytes()

    real_update = pus._update_user_ledger_entry

    def inject_override_on_pending(
        sr: Path, sp: Path, entry: dict[str, Any] | None, *, lock_timeout: float = 5.0,
    ) -> None:
        real_update(sr, sp, entry, lock_timeout=lock_timeout)
        if entry is not None and entry.get("pending") is True:
            (sr / "promoted-footprint-override.json").write_text(
                json.dumps({"schema": "copilot-extensions.promoted-footprint-override", "version": 1, "path": str(market)}),
                encoding="utf-8",
            )

    monkeypatch.setattr(pus, "_update_user_ledger_entry", inject_override_on_pending)
    res = sync_user_global_marketplace(
        override, suite_root=suite, copilot_home=copilot_home, source_is_standing_main=True,
    )
    monkeypatch.setattr(pus, "_update_user_ledger_entry", real_update)
    assert res["action"] == "skipped_non_main_override"
    assert res["changed"] is False
    assert settings_path.read_bytes() == before
    assert not _user_ledger_path(suite).exists()


def test_real_refresh_heals_managed_suite_generation_and_preserves_sibling_custom_fork(
    tmp_path: Path,
) -> None:
    suite, market, _override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"

    # Real refresh_managed_overlays resolves override rooted at main-marketplace (not suite_root).
    # Exact marketplace_dir declared in a validated local-promotion manifest is healed.
    (suite / "promoted-footprint.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "1" * 40,
            "source_tree": "2" * 40,
            "source_repo": "ThomasMichon/copilot-extensions",
            "marketplace_dir": "generations/20260101-stale",
        }),
        encoding="utf-8",
    )
    stale_gen = suite / "generations" / "20260101-stale"
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "directory", "path": str(stale_gen)}}}}),
        encoding="utf-8",
    )
    report = pfo.refresh_managed_overlays(
        checkouts=None, anchors=False, worktrees=False, suite_root=suite, env={}, copilot_home=copilot_home,
        include_user_settings=True, ensure_trust=False,
    )
    assert report["errors"] == []
    assert report["user_global_marketplace"]["action"] == "updated"
    assert Path(
        json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]
    ).resolve() == market.resolve()

    # Undeclared / missing custom forks inside suite_root (even under generations/ or main-marketplace/)
    # must be preserved untouched.
    _user_ledger_path(suite).unlink()
    for custom_dir in (
        suite / "my-custom-fork",
        suite / "main-marketplace" / "custom-fork",
        suite / "promoted-footprint" / "custom-fork",
        suite / "generations" / "custom-fork",
        suite / "generations" / "temporarily-unmounted-fork",
    ):
        if custom_dir.name != "temporarily-unmounted-fork":
            custom_dir.mkdir(parents=True, exist_ok=True)
        custom_entry = {"source": {"source": "directory", "path": str(custom_dir)}}
        settings_path.write_text(
            json.dumps({"extraKnownMarketplaces": {"copilot-extensions": custom_entry}}),
            encoding="utf-8",
        )
        rep_custom = pfo.refresh_managed_overlays(
            checkouts=None, anchors=False, worktrees=False, suite_root=suite, env={}, copilot_home=copilot_home,
            include_user_settings=True, ensure_trust=False,
        )
        assert rep_custom["errors"] == []
        assert rep_custom["user_global_marketplace"]["action"] == "preserved_operator_edit"
        assert json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == custom_entry


def test_refresh_and_rollback_succeed_while_shared_reader_holds_settings_open(tmp_path: Path) -> None:
    from plugin_activation.state import open_binary_shared

    suite, market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior}}),
        encoding="utf-8",
    )
    with open_binary_shared(settings_path):
        res = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
        assert res["action"] == "updated" and res["changed"] is True
    assert Path(
        json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]
    ).resolve() == market.resolve()

    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    with open_binary_shared(settings_path):
        rb = sync_user_global_marketplace(None, suite_root=suite, copilot_home=copilot_home)
        assert rb["action"] == "restored_prior" and rb["changed"] is True
    assert json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == prior


def test_targeted_checkout_refresh_on_legacy_does_not_implicitly_roll_back_user_settings(
    tmp_path: Path,
) -> None:
    suite, _market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior}}),
        encoding="utf-8",
    )
    assert sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)["changed"] is True
    stamped_bytes = settings_path.read_bytes()

    checkout = tmp_path / "repo"
    checkout.mkdir()
    subprocess.run(
        ["git", "init", "-q", str(checkout)], check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    rep = pfo.refresh_managed_overlays(
        checkouts=[checkout], suite_root=suite, env={}, copilot_home=copilot_home,
        ensure_trust=False,
    )
    assert "user_global_marketplace" not in rep
    assert settings_path.read_bytes() == stamped_bytes
    assert _user_ledger_path(suite).is_file()


def test_shared_binary_reader_allows_concurrent_atomic_replace_on_windows(tmp_path: Path) -> None:
    from plugin_activation.state import open_binary_shared, write_json_object_atomic

    target = tmp_path / "settings.json"
    target.write_text('{"a": 1}\n', encoding="utf-8")
    with open_binary_shared(target) as stream:
        write_json_object_atomic(target, {"a": 2})
        assert json.loads(stream.read().decode("utf-8")) == {"a": 1}
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 2}


def test_interleaved_activation_write_and_user_reconciliation_preserve_both_updates(
    tmp_path: Path,
) -> None:
    """Shared settings_mutation_lock serializes plugin_activation writes and user-marketplace reconciliation."""
    import threading
    from plugin_activation.state import ActivationSnapshot, restore, settings_mutation_lock

    suite, market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    config_path = copilot_home / "config.json"
    prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    settings_path.write_text(
        json.dumps({
            "enabledPlugins": {"other@mp": True},
            "extraKnownMarketplaces": {"copilot-extensions": prior},
        }),
        encoding="utf-8",
    )
    config_path.write_text(
        json.dumps({"installed_plugins": [{"name": "demo", "marketplace": "mp", "enabled": False}]}),
        encoding="utf-8",
    )
    snapshot = ActivationSnapshot(
        identity="demo@mp",
        settings_existed=True,
        enabled_plugins_existed=True,
        user_value_existed=True,
        user_value=True,
        inventory_enabled=True,
    )

    locked_evt = threading.Event()
    release_evt = threading.Event()

    def hold_lock() -> None:
        with settings_mutation_lock(settings_path, timeout=5.0):
            locked_evt.set()
            release_evt.wait(timeout=5.0)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    assert locked_evt.wait(timeout=5.0)

    errors: list[BaseException] = []

    def run_reconcile() -> None:
        try:
            sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home, lock_timeout=5.0)
        except BaseException as exc:
            errors.append(exc)

    def run_restore() -> None:
        try:
            restore(snapshot, copilot_home)
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=run_reconcile)
    t2 = threading.Thread(target=run_restore)
    t1.start()
    t2.start()
    release_evt.set()
    holder.join(timeout=5.0)
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert errors == []

    final = json.loads(settings_path.read_text(encoding="utf-8"))
    assert final["enabledPlugins"]["demo@mp"] is True
    assert final["enabledPlugins"]["other@mp"] is True
    assert Path(final["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]).resolve() == market.resolve()


def test_manager_rollback_capability_detection(tmp_path: Path) -> None:
    import os
    from agent_worktrees._promoted_overlay_cli import manager_supports_user_marketplace_rollback

    wm_root = tmp_path / "worktree-manager"
    slot = wm_root / "versions" / "0.1.0"
    (slot / ".venv").mkdir(parents=True)
    (wm_root / "current-version").write_text("0.1.0\n", encoding="utf-8")
    assert manager_supports_user_marketplace_rollback(wm_root) is False

    desc = (
        slot / ".venv" / "Lib" / "site-packages" / "worktree_manager" / "data" / "user-marketplace-rollback-v1.json"
        if os.name == "nt"
        else slot / ".venv" / "lib" / "python3.12" / "site-packages" / "worktree_manager" / "data" / "user-marketplace-rollback-v1.json"
    )
    desc.parent.mkdir(parents=True, exist_ok=True)
    desc.write_text(
        json.dumps({
            "contract": "worktree-manager.user-marketplace-rollback",
            "version": 1,
            "capabilities": ["promoted-user-marketplace-rollback"],
        }),
        encoding="utf-8",
    )
    assert manager_supports_user_marketplace_rollback(wm_root) is True


def test_ineligible_override_skips_profile_validation_for_non_dir_copilot_home(tmp_path: Path) -> None:
    suite, market, _override = _make_main_marketplace(tmp_path)
    bad_copilot_home = tmp_path / "not-a-directory"
    bad_copilot_home.write_text("file", encoding="utf-8")
    report = pfo.refresh_managed_overlays(
        checkouts=None,
        anchors=False,
        worktrees=False,
        suite_root=suite,
        env={"COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT": str(market)},
        copilot_home=bad_copilot_home,
        include_user_settings=True,
        ensure_trust=False,
    )
    assert report["errors"] == []
    assert report["user_global_marketplace"]["action"] == "skipped_non_main_override"


def test_lock_free_concurrent_replacement_retries_under_settings_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite, _market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}}}),
        encoding="utf-8",
    )

    real_read = pus._read_settings_bounded
    calls = 0

    def flake_once(path: Path) -> tuple[str, dict[str, Any], bool]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise pus._ConcurrentSettingsReplacement("simulated atomic replace race")
        return real_read(path)

    monkeypatch.setattr(pus, "_read_settings_bounded", flake_once)
    res = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res["action"] == "updated" and res["changed"] is True
    assert calls == 2


def test_old_manager_cli_without_include_user_settings_stays_checkout_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Old Manager invoking refresh-promoted-overlays --json (without --include-user-settings) leaves user settings untouched."""
    suite, _market, _override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior}}),
        encoding="utf-8",
    )
    before = settings_path.read_bytes()
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite)
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    pfo.add_parsers(sub)
    args = parser.parse_args(["refresh-promoted-overlays", "--json", "--no-anchors", "--no-worktrees"])
    assert pfo.cmd_refresh_promoted_overlays(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "user_global_marketplace" not in payload
    assert settings_path.read_bytes() == before
    assert not _user_ledger_path(suite).exists()


def test_retry_after_user_settings_failure_retains_old_checkout_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If user reconciliation fails after checkout moves, old checkout ledger evidence survives for the retry."""
    suite, market, _override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"

    old_market = suite / "generations" / "gen-old"
    (old_market / ".github" / "plugin").mkdir(parents=True)
    (suite / "promoted-footprint.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "1" * 40,
            "source_tree": "2" * 40,
            "source_repo": "ThomasMichon/copilot-extensions",
            "marketplace_dir": "generations/gen-old",
        }),
        encoding="utf-8",
    )
    old_override = PromotedMarketplaceOverride(
        footprint_root=suite,
        generation_root=old_market,
        marketplace_dir=old_market,
        generation_dir="generations/gen-old",
        source_commit="0" * 40,
        plugins={},
    )
    old_entry = old_override.marketplace_definition()

    checkout = tmp_path / "repo"
    checkout.mkdir()
    subprocess.run(
        ["git", "init", "-q", str(checkout)],
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert pfo.sync_checkout_overlay(checkout, override=old_override, suite_root=suite, ensure_trust=False)["changed"] is True
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": old_entry}}),
        encoding="utf-8",
    )

    real_sync = pus.sync_user_global_marketplace
    monkeypatch.setattr(
        pus,
        "sync_user_global_marketplace",
        lambda *_a, **_kw: (_ for _ in ()).throw(PromotedFootprintOverlayError("simulated lock timeout")),
    )
    monkeypatch.setattr(pfo, "_collect_managed_checkouts", lambda **_kw: ([checkout], []))
    first = pfo.refresh_managed_overlays(
        checkouts=None, suite_root=suite, env={}, copilot_home=copilot_home,
        include_user_settings=True, ensure_trust=False,
    )
    assert len(first["errors"]) == 1
    assert json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == old_entry

    # Retry succeeds: manifest-declared managed generation path heals user profile to main-marketplace.
    monkeypatch.setattr(pus, "sync_user_global_marketplace", real_sync)
    second = pfo.refresh_managed_overlays(
        checkouts=None, suite_root=suite, env={}, copilot_home=copilot_home,
        include_user_settings=True, ensure_trust=False,
    )
    assert second["errors"] == []
    assert second["user_global_marketplace"]["action"] == "updated"
    assert Path(
        json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]
    ).resolve() == market.resolve()


def test_agent_machines_settings_apply_preserves_banner_and_rejects_malformed_json(tmp_path: Path) -> None:
    import sys

    am_src = str(Path(__file__).resolve().parents[3] / "plugins" / "agent-machines" / "src")
    if am_src not in sys.path:
        sys.path.insert(0, am_src)
    from agent_machines.surfaces import settings as am_settings
    from agent_machines.surfaces._common import SurfaceStateError

    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    banner = "// operator settings banner\n"
    settings_path.write_text(
        banner + json.dumps({
            "theme": "dark",
            "extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "directory", "path": "/managed/mp"}}},
        }, indent=2) + "\n",
        encoding="utf-8",
    )
    res = am_settings.apply([("ensure-present", {"model": "gpt-5"})], home=copilot_home, dry_run=False)
    assert res.changed is True
    raw = settings_path.read_text(encoding="utf-8")
    assert raw.startswith(banner)
    parsed = json.loads(raw[len(banner):])
    assert parsed["theme"] == "dark"
    assert parsed["model"] == "gpt-5"
    assert parsed["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"] == "/managed/mp"

    settings_path.write_text("{broken-json", encoding="utf-8")
    with pytest.raises(SurfaceStateError):
        am_settings.apply([("ensure-present", {"model": "gpt-5"})], home=copilot_home, dry_run=False)


def test_case_equivalent_marketplace_key_preserved_in_lock_free_and_locked_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite, _market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    fork_doc = {
        "extraKnownMarketplaces": {
            "Copilot-Extensions": {"source": {"source": "github", "repo": "Example/custom-fork"}},
        }
    }
    settings_path.write_text(json.dumps(fork_doc, indent=2) + "\n", encoding="utf-8")
    before = settings_path.read_bytes()

    # 1. Lock-free path preserves case-equivalent key without creating settings.json.lock or ledger.
    res_lock_free = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_lock_free["action"] == "preserved_operator_edit"
    assert res_lock_free["changed"] is False
    assert settings_path.read_bytes() == before
    assert not (copilot_home / "settings.json.lock").exists()
    assert not _user_ledger_path(suite).exists()

    # 2. Locked path (after lock-free concurrent-replacement retry) also preserves without adding duplicate key.
    real_read = pus._read_settings_bounded
    calls = 0

    def force_locked_path(path: Path) -> tuple[str, dict[str, Any], bool]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise pus._ConcurrentSettingsReplacement("force locked re-read")
        return real_read(path)

    monkeypatch.setattr(pus, "_read_settings_bounded", force_locked_path)
    res_locked = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert calls == 2
    assert res_locked["action"] == "preserved_operator_edit"
    assert res_locked["changed"] is False
    assert settings_path.read_bytes() == before
    assert list(json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]) == ["Copilot-Extensions"]
    assert not _user_ledger_path(suite).exists()


def test_legacy_rollback_untouched_profile_never_creates_settings_lock_when_other_profile_in_ledger(
    tmp_path: Path,
) -> None:
    suite, _market, override = _make_main_marketplace(tmp_path)
    profile_a = tmp_path / "profile-a"
    profile_b = tmp_path / "profile-b"
    profile_a.mkdir()
    profile_b.mkdir()
    (profile_a / "settings.json").write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}}}),
        encoding="utf-8",
    )
    (profile_b / "settings.json").write_text(json.dumps({"theme": "light"}), encoding="utf-8")
    b_before = (profile_b / "settings.json").read_bytes()

    assert sync_user_global_marketplace(override, suite_root=suite, copilot_home=profile_a)["changed"] is True
    assert _user_ledger_path(suite).is_file()

    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    res_b = sync_user_global_marketplace(None, suite_root=suite, copilot_home=profile_b)
    assert res_b["action"] == "unchanged"
    assert res_b["changed"] is False
    assert (profile_b / "settings.json").read_bytes() == b_before
    assert not (profile_b / "settings.json.lock").exists()
    assert _user_ledger_path(suite).is_file()


def test_checkout_ledger_saves_and_prunes_despite_persistent_user_settings_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite, market, _override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    # Persistent malformed user settings.json must still report an error without blocking checkout ledger maintenance.
    (copilot_home / "settings.json").write_text("{malformed-user-json", encoding="utf-8")

    live_checkout = tmp_path / "live-repo"
    live_checkout.mkdir()
    subprocess.run(
        ["git", "init", "-q", str(live_checkout)],
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    live_settings = pfo._normalize_key(live_checkout / ".github" / "copilot" / "settings.local.json")
    stale_settings = pfo._normalize_key(tmp_path / "deleted-repo" / ".github" / "copilot" / "settings.local.json")
    checkout_ledger = suite / "agent-worktrees" / "promoted-footprint-overlays.json"
    checkout_ledger.parent.mkdir(parents=True, exist_ok=True)
    checkout_ledger.write_text(
        json.dumps({
            "schema": "copilot-extensions.promoted-footprint-overlays",
            "version": 1,
            "entries": {
                live_settings: {
                    "marketplace": "copilot-extensions",
                    "value": {"source": {"source": "directory", "path": str(suite / "stale-gen")}},
                },
                stale_settings: {
                    "marketplace": "copilot-extensions",
                    "value": {"source": {"source": "directory", "path": market.as_posix()}},
                },
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        pfo,
        "_collect_managed_checkouts",
        lambda **_kw: ([live_checkout], [stale_settings]),
    )

    report = pfo.refresh_managed_overlays(
        checkouts=None,
        suite_root=suite,
        env={},
        copilot_home=copilot_home,
        include_user_settings=True,
        ensure_trust=False,
    )
    assert any("settings.json" in err.get("checkout", "") for err in report["errors"]), report["errors"]
    assert report["pruned_stale_entries"] == 1
    saved = json.loads(checkout_ledger.read_text(encoding="utf-8"))["entries"]
    assert stale_settings not in saved
    live_entry = next(
        v for k, v in saved.items()
        if Path(k).resolve() == (live_checkout / ".github" / "copilot" / "settings.local.json").resolve()
    )
    assert Path(live_entry["value"]["source"]["path"]).resolve() == market.resolve()


def test_retained_older_installed_plugin_skips_global_stamp_and_keeps_github_binding(
    tmp_path: Path,
) -> None:
    """When any installed copilot-extensions plugin ships an older installation-context reader,
    reconciliation skips stamping so the retained plugin keeps resolving its GitHub binding outside a checkout."""
    suite, market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior}}),
        encoding="utf-8",
    )
    before = settings_path.read_bytes()

    old_ic = copilot_home / "installed-plugins" / "copilot-extensions" / "agent-bridge" / "scripts" / "installation-context"
    old_ic.mkdir(parents=True)
    (old_ic / "_installation_context_deployment.py").write_text("# pre-logical-identity reader\n", encoding="utf-8")
    (old_ic / "installation-context.sh").write_text("#!/usr/bin/env bash\n# old reader\n", encoding="utf-8")

    res_skip = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_skip["action"] == "skipped_incompatible_installed_plugins"
    assert res_skip["incompatible_plugins"] == ["agent-bridge"]
    assert "copilot plugin update" in res_skip["remediation"]
    assert res_skip["changed"] is False
    assert settings_path.read_bytes() == before
    assert not (copilot_home / "settings.json.lock").exists()
    assert not _user_ledger_path(suite).exists()

    # New installation-context.sh WITHOUT companion json-query.awk (or with older json-query.awk)
    # STILL defers stamping, and json-query.awk is tracked in installed_plugins_dir_fingerprint.
    (old_ic / "_installation_context_deployment.py").write_text("def _logical_standing_main_source(): pass\n", encoding="utf-8")
    (old_ic / "installation-context.sh").write_text("#!/usr/bin/env bash\nresolve_standing_main_logical_source() { :; }\n", encoding="utf-8")
    res_no_awk = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_no_awk["action"] == "skipped_incompatible_installed_plugins"
    assert res_no_awk["incompatible_plugins"] == ["agent-bridge"]
    (old_ic / "json-query.awk").write_text("# legacy awk without ledger mode\n", encoding="utf-8")
    fp_before = pus._installed_plugins_dir_fingerprint(copilot_home)
    assert any(item[0].endswith("/json-query.awk") for item in fp_before[3])
    res_old_awk = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_old_awk["action"] == "skipped_incompatible_installed_plugins"
    assert res_old_awk["incompatible_plugins"] == ["agent-bridge"]

    # Once companion json-query.awk declares ledger mode, reconciliation stamps cleanly.
    (old_ic / "json-query.awk").write_text('# mode=="ledger" INSTALLATION_CONTEXT_LEDGER_TARGET\n', encoding="utf-8")
    res_ok = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_ok["action"] == "updated" and res_ok["changed"] is True
    assert Path(
        json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]
    ).resolve() == market.resolve()

    # Unresolvable ~user in explicit env COPILOT_HOME must not raise (falls back without expanduser).
    resolved_ch = pus.resolve_user_copilot_home(
        copilot_home=None, suite_root=suite, effective_suite_root=suite,
        env={"COPILOT_HOME": "~nonexistent-user-xyz-99999"},
    )
    assert resolved_ch == suite.parent / ".copilot"


def test_user_local_fork_or_ref_pin_preserves_settings_in_lock_free_and_locked_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite, _market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    local_path = copilot_home / "settings.local.json"
    settings_path.write_text(json.dumps({"theme": "dark"}) + "\n", encoding="utf-8")
    local_path.write_text(
        json.dumps({
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "github", "repo": "Example/fork", "ref": "pin"}},
            }
        }),
        encoding="utf-8",
    )
    before = settings_path.read_bytes()

    # 1. Lock-free path skips without creating settings.json.lock.
    res1 = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res1["action"] == "preserved_operator_edit" and res1["changed"] is False
    assert settings_path.read_bytes() == before
    assert not (copilot_home / "settings.json.lock").exists()

    # 2. Locked path (if settings.local.json appears concurrently after lock-free check) still preserves.
    real_check = pus._has_incompatible_user_local_declaration
    seen = 0

    def appear_under_lock(ch: Path, mm: Path) -> bool:
        nonlocal seen
        seen += 1
        if seen == 1:
            return False
        return real_check(ch, mm)

    monkeypatch.setattr(pus, "_has_incompatible_user_local_declaration", appear_under_lock)
    res2 = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert seen == 2
    assert res2["action"] == "preserved_operator_edit" and res2["changed"] is False
    assert settings_path.read_bytes() == before


def test_monolithic_reader_guard_git_slug_normalization_and_lock_free_legacy_rollback(
    tmp_path: Path,
) -> None:
    """Monolithic installation_context.py compatibility guard + fingerprint invalidation,
    bare owner/repo.git canonicalization, and lock-free no-op legacy rollback."""
    from agent_worktrees import _promoted_user_settings_guards as guards

    suite, market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    prior_git_slug = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions.git"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior_git_slug}}),
        encoding="utf-8",
    )

    # 1. Bare GitHub slug with .git canonicalizes identically to HTTPS/plain slug,
    #    and default upstream detection folds case and strips trailing slashes before .git.
    from agent_worktrees._promoted_overlay_discovery import is_default_upstream_marketplace_entry

    assert guards._canonical_repo("ThomasMichon/copilot-extensions.git") == "github:thomasmichon/copilot-extensions"
    assert guards._canonical_repo("ThomasMichon/copilot-extensions/") == "github:thomasmichon/copilot-extensions"
    assert guards._canonical_repo("ThomasMichon/copilot-extensions.GIT/") == "github:thomasmichon/copilot-extensions"
    assert guards._canonical_repo("owner/.git") is None
    assert is_default_upstream_marketplace_entry({"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions.GIT"}}) is True
    assert is_default_upstream_marketplace_entry({"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions.git/"}}) is True
    assert is_default_upstream_marketplace_entry({"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions/"}}) is True

    # Full reconciliation with trailing-slash GitHub slug must match mirror provenance and stamp cleanly.
    slash_ch = tmp_path / ".copilot-slash"
    slash_ch.mkdir()
    (slash_ch / "settings.json").write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions/"}}}}),
        encoding="utf-8",
    )
    res_slash = sync_user_global_marketplace(override, suite_root=suite, copilot_home=slash_ch)
    assert res_slash["action"] == "updated" and res_slash["changed"] is True
    _user_ledger_path(suite).unlink(missing_ok=True)

    # 2. Older cached plugin bundling only monolithic installation_context.py is caught and fingerprinted.
    mono_ic = copilot_home / "installed-plugins" / "copilot-extensions" / "agent-ssh" / "scripts" / "installation-context"
    mono_ic.mkdir(parents=True)
    (mono_ic / "installation_context.py").write_text("# legacy monolithic reader\n", encoding="utf-8")
    fp1 = guards.installed_plugins_dir_fingerprint(copilot_home)
    assert any(item[0].endswith("/installation_context.py") for item in fp1[3])
    res_mono_bad = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_mono_bad["action"] == "skipped_incompatible_installed_plugins"
    assert res_mono_bad["incompatible_plugins"] == ["agent-ssh"]

    # Adding _logical_standing_main_source allows stamping (and bare .git slug matches mirror repo).
    (mono_ic / "installation_context.py").write_text("def _logical_standing_main_source(): pass\n", encoding="utf-8")
    res_stamp = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_stamp["action"] == "updated" and res_stamp["changed"] is True
    assert _user_ledger_path(suite).is_file()

    # 3. Legacy rollback retires ledger-only entries WITHOUT creating settings.json.lock.
    lock_file = copilot_home / "settings.json.lock"
    lock_file.unlink(missing_ok=True)
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    op_edit = {"source": {"source": "github", "repo": "Example/custom-fork"}}
    settings_path.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": op_edit}}), encoding="utf-8")
    res_op = sync_user_global_marketplace(None, suite_root=suite, copilot_home=copilot_home)
    assert res_op["action"] == "preserved_operator_edit" and res_op["changed"] is False
    assert not lock_file.exists()
    assert not _user_ledger_path(suite).exists()

    # Same for absent extraKnownMarketplaces (retired_absent) without creating settings.json.lock.
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    settings_path.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior_git_slug}}), encoding="utf-8")
    assert sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)["changed"] is True
    lock_file.unlink(missing_ok=True)
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    settings_path.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    res_abs = sync_user_global_marketplace(None, suite_root=suite, copilot_home=copilot_home)
    assert res_abs["action"] == "retired_absent" and res_abs["changed"] is False
    assert not lock_file.exists()
    assert not _user_ledger_path(suite).exists()
    assert Path(market).is_dir()

    # 4. Case-variant marketplace key alongside managed key preserves operator edit on legacy rollback.
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    settings_path.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior_git_slug}}), encoding="utf-8")
    assert sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)["changed"] is True
    stamped_def = json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"]
    lock_file.unlink(missing_ok=True)
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped_def, "Copilot-Extensions": op_edit}}),
        encoding="utf-8",
    )
    before_cv = settings_path.read_bytes()
    res_cv = sync_user_global_marketplace(None, suite_root=suite, copilot_home=copilot_home)
    assert res_cv["action"] == "preserved_operator_edit" and res_cv["changed"] is False
    assert settings_path.read_bytes() == before_cv
    assert not lock_file.exists() and not _user_ledger_path(suite).exists()

    # 5. First-stamp rollback removes empty extraKnownMarketplaces AND settings.json when stamp created both,
    #    while preserving operator-added keys or banners.
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    fresh_ch = tmp_path / ".copilot-fresh"
    fresh_ch.mkdir()
    fresh_sp = fresh_ch / "settings.json"
    assert not fresh_sp.exists()
    res_new = sync_user_global_marketplace(override, suite_root=suite, copilot_home=fresh_ch)
    assert res_new["action"] == "stamped" and res_new["changed"] is True and fresh_sp.is_file()
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    res_rb_rm = sync_user_global_marketplace(None, suite_root=suite, copilot_home=fresh_ch)
    assert res_rb_rm["action"] == "retired" and res_rb_rm["changed"] is True
    assert not fresh_sp.exists() and not _user_ledger_path(suite).exists()

    # When settings.json existed with other keys (no extraKnownMarketplaces), rollback removes empty container only.
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    fresh_sp.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    assert sync_user_global_marketplace(override, suite_root=suite, copilot_home=fresh_ch)["changed"] is True
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    assert sync_user_global_marketplace(None, suite_root=suite, copilot_home=fresh_ch)["action"] == "retired"
    assert json.loads(fresh_sp.read_text(encoding="utf-8")) == {"theme": "dark"}

    # Interrupted deletion (pending_delete=True persisted before unlink, ledger not yet cleared) settles on retry.
    fresh_sp.unlink(missing_ok=True)
    _user_ledger_path(suite).write_text(
        json.dumps({
            "schema": pus.USER_LEDGER_SCHEMA, "version": pus.USER_LEDGER_VERSION,
            "entries": {
                pus._normalize_settings_key(fresh_sp): {
                    "settings_path": str(fresh_sp), "had_prior": False, "prior_value": None,
                    "stamped_value": stamped_def, "pending": False, "existed_before": False,
                    "had_mps_key_before": False, "pending_delete": True,
                },
            },
        }),
        encoding="utf-8",
    )
    res_pdel = sync_user_global_marketplace(None, suite_root=suite, copilot_home=fresh_ch)
    assert res_pdel["action"] == "retired" and not _user_ledger_path(suite).exists()


def test_standing_main_handoff_env_reconciles_while_explicit_override_skips(
    tmp_path: Path,
) -> None:
    suite, market, _override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior}}),
        encoding="utf-8",
    )
    # Explicit COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT without handoff marker skips user settings.
    rep_temp = pfo.refresh_managed_overlays(
        checkouts=None, anchors=False, worktrees=False, suite_root=suite,
        env={"COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT": str(market)},
        copilot_home=copilot_home, include_user_settings=True, ensure_trust=False,
    )
    assert rep_temp["user_global_marketplace"]["action"] == "skipped_non_main_override"

    # Manager standing mirror handoff (OVERRIDE_ENV=main_mp + STANDING_MAIN_HANDOFF=1) reconciles.
    rep_handoff = pfo.refresh_managed_overlays(
        checkouts=None, anchors=False, worktrees=False, suite_root=suite,
        env={
            "COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT": str(market),
            "COPILOT_EXTENSIONS_STANDING_MAIN_HANDOFF": "1",
        },
        copilot_home=copilot_home, include_user_settings=True, ensure_trust=False,
    )
    assert rep_handoff["errors"] == []
    assert rep_handoff["user_global_marketplace"]["action"] == "updated"
    assert Path(
        json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]
    ).resolve() == market.resolve()


def test_targeted_checkout_cli_with_include_user_settings_stays_checkout_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    suite, _market, _override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior}}),
        encoding="utf-8",
    )
    before = settings_path.read_bytes()
    checkout = tmp_path / "repo"
    checkout.mkdir()
    subprocess.run(
        ["git", "init", "-q", str(checkout)], check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite)
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    pfo.add_parsers(sub)
    args = parser.parse_args([
        "refresh-promoted-overlays", "--json", "--checkout", str(checkout), "--include-user-settings",
    ])
    assert pfo.cmd_refresh_promoted_overlays(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "user_global_marketplace" not in payload
    assert settings_path.read_bytes() == before


def test_deeply_nested_user_settings_recursion_error_does_not_block_checkout_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite, market, _override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    # Deeply nested JSON well under the 2 MiB size limit triggers RecursionError in json.loads().
    (copilot_home / "settings.json").write_text('{"a":' * 2000 + "1" + "}" * 2000, encoding="utf-8")

    live_checkout = tmp_path / "live-rec"
    live_checkout.mkdir()
    subprocess.run(
        ["git", "init", "-q", str(live_checkout)], check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    stale_settings = pfo._normalize_key(tmp_path / "stale-rec" / ".github" / "copilot" / "settings.local.json")
    checkout_ledger = suite / "agent-worktrees" / "promoted-footprint-overlays.json"
    checkout_ledger.parent.mkdir(parents=True, exist_ok=True)
    checkout_ledger.write_text(
        json.dumps({
            "schema": "copilot-extensions.promoted-footprint-overlays",
            "version": 1,
            "entries": {
                stale_settings: {
                    "marketplace": "copilot-extensions",
                    "value": {"source": {"source": "directory", "path": market.as_posix()}},
                }
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(pfo, "_collect_managed_checkouts", lambda **_kw: ([live_checkout], [stale_settings]))
    report = pfo.refresh_managed_overlays(
        checkouts=None, suite_root=suite, env={}, copilot_home=copilot_home,
        include_user_settings=True, ensure_trust=False,
    )
    assert any("settings.json" in err.get("checkout", "") for err in report["errors"]), report["errors"]
    assert report["pruned_stale_entries"] == 1
    saved = json.loads(checkout_ledger.read_text(encoding="utf-8"))["entries"]
    assert stale_settings not in saved


def test_plugin_activation_restore_leaves_true_noop_lock_free_and_locks_config_write(tmp_path: Path) -> None:
    """Config-only restoration acquires settings.json.lock to serialize config writes,
    while a true no-op (both settings.json and config.json already match) stays lock-free."""
    from plugin_activation.state import ActivationSnapshot, restore

    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    config_path = copilot_home / "config.json"
    settings_path.write_text(
        json.dumps({"enabledPlugins": {"demo@mp": True}}, indent=2) + "\n",
        encoding="utf-8",
    )
    config_path.write_text(
        json.dumps({"installedPlugins": [{"name": "demo", "marketplace": "mp", "enabled": False}]}),
        encoding="utf-8",
    )
    snapshot = ActivationSnapshot(
        identity="demo@mp",
        settings_existed=True,
        enabled_plugins_existed=True,
        user_value_existed=True,
        user_value=True,
        inventory_enabled=True,
    )
    restore(snapshot, copilot_home)
    assert (copilot_home / "settings.json.lock").exists()
    assert json.loads(config_path.read_text(encoding="utf-8"))["installedPlugins"][0]["enabled"] is True

    # True no-op leaves the home lock-free.
    (copilot_home / "settings.json.lock").unlink()
    restore(snapshot, copilot_home)
    assert not (copilot_home / "settings.json.lock").exists()


def test_user_local_main_marketplace_skips_duplicate_global_stamp_and_disable_flag_skips_rollback(
    tmp_path: Path,
) -> None:
    suite, market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    local_path = copilot_home / "settings.local.json"
    settings_path.write_text(json.dumps({"theme": "dark"}) + "\n", encoding="utf-8")
    local_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "directory", "path": market.as_posix()}}}}),
        encoding="utf-8",
    )
    before = settings_path.read_bytes()
    res = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res["action"] == "preserved_operator_edit" and res["changed"] is False
    assert settings_path.read_bytes() == before
    assert not (copilot_home / "settings.json.lock").exists()

    # Direct sync_user_global_marketplace(None) on legacy respects DISABLE=1 without touching settings.json.
    local_path.unlink()
    assert sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)["changed"] is True
    stamped_bytes = settings_path.read_bytes()
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    res_dis = sync_user_global_marketplace(
        None, suite_root=suite, copilot_home=copilot_home,
        env={"COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE": "1"},
    )
    assert res_dis["action"] == "skipped_disabled" and res_dis["changed"] is False
    assert settings_path.read_bytes() == stamped_bytes
    assert _user_ledger_path(suite).is_file()

    # Plain refresh_managed_overlays() on legacy WITHOUT include_user_settings=True stays checkout-only.
    rep_plain = pfo.refresh_managed_overlays(
        checkouts=None, anchors=False, worktrees=False, suite_root=suite, env={}, copilot_home=copilot_home,
        ensure_trust=False,
    )
    assert "user_global_marketplace" not in rep_plain
    assert settings_path.read_bytes() == stamped_bytes
    assert _user_ledger_path(suite).is_file()


def test_noop_profile_skips_plugin_scan_and_legacy_cli_restores_without_manager_rollback_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import manager_launch_cli

    suite, market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior}}),
        encoding="utf-8",
    )
    assert sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)["changed"] is True

    # Already-stamped profile no-op skips installed-plugin scan AND ledger lock completely.
    with monkeypatch.context() as scoped:
        scoped.setattr(
            pus, "_incompatible_installed_plugins",
            lambda _ch: (_ for _ in ()).throw(AssertionError("plugin scan must not run on no-op")),
        )
        scoped.setattr(
            pus, "_file_mutation_lock",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("ledger lock must not be taken on no-op")),
        )
        res_noop = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
        assert res_noop["action"] == "unchanged" and res_noop["changed"] is False

    # On legacy rollback without Manager rollback descriptor, CLI --include-user-settings still restores.
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    wm_root = tmp_path / "old-wm"
    wm_root.mkdir()
    monkeypatch.setattr(manager_launch_cli, "_worktree_manager_root", lambda: wm_root)
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite)
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    pfo.add_parsers(sub)
    args = parser.parse_args([
        "refresh-promoted-overlays", "--no-anchors", "--no-worktrees", "--include-user-settings",
    ])
    assert pfo.cmd_refresh_promoted_overlays(args) == 0
    out_text = capsys.readouterr().out
    assert "User-global settings.json: restored_prior" in out_text
    assert json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == prior
    assert not _user_ledger_path(suite).exists()

    # Explicit "extraKnownMarketplaces": null is rejected in both lock-free and locked paths without writing.
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    (copilot_home / "settings.json.lock").unlink(missing_ok=True)
    settings_path.write_text('{"extraKnownMarketplaces": null}\n', encoding="utf-8")
    null_before = settings_path.read_bytes()
    with pytest.raises(PromotedFootprintOverlayError, match="must be a JSON object"):
        sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert settings_path.read_bytes() == null_before
    assert not (copilot_home / "settings.json.lock").exists()

    # Pending legacy restoration (absent settings.json) returns exit 1 and ok=False in CLI JSON mode.
    pus._update_user_ledger_entry(
        suite,
        settings_path,
        {
            "settings_path": str(settings_path),
            "had_prior": True,
            "prior_value": prior,
            "stamped_value": override.marketplace_definition(),
            "pending": False,
        },
    )
    settings_path.unlink()
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    args_pending = parser.parse_args([
        "refresh-promoted-overlays", "--json", "--no-anchors", "--no-worktrees", "--include-user-settings",
    ])
    assert pfo.cmd_refresh_promoted_overlays(args_pending) == 1
    pending_payload = json.loads(capsys.readouterr().out)
    assert pending_payload["ok"] is False
    assert pending_payload["user_global_marketplace"]["action"] == "pending_unavailable_settings"



def test_plugin_activation_capture_remove_and_restore_preserve_settings_banner(tmp_path: Path) -> None:
    from plugin_activation.state import capture, remove_user_activation, restore

    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    banner = "// operator settings header\n"
    settings_path = copilot_home / "settings.json"
    config_path = copilot_home / "config.json"
    settings_path.write_text(
        banner + json.dumps({"enabledPlugins": {"demo@mp": True}, "theme": "dark"}, indent=2) + "\n",
        encoding="utf-8",
    )
    config_path.write_text(
        json.dumps({"installedPlugins": [{"name": "demo", "marketplace": "mp", "enabled": True}]}),
        encoding="utf-8",
    )
    snap = capture("demo@mp", copilot_home)
    assert snap.user_value is True
    removed = remove_user_activation("demo@mp", copilot_home, apply=True)
    assert removed["changed"] is True
    assert settings_path.read_text(encoding="utf-8").startswith(banner)
    assert "demo@mp" not in json.loads(settings_path.read_text(encoding="utf-8")[len(banner):])["enabledPlugins"]

    restore(snap, copilot_home)
    raw_after = settings_path.read_text(encoding="utf-8")
    assert raw_after.startswith(banner)
    assert json.loads(raw_after[len(banner):])["enabledPlugins"]["demo@mp"] is True


def test_relative_copilot_home_absent_settings_on_rollback_and_symlink_alias_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    suite, market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / "rel-copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior}}),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    res = sync_user_global_marketplace(override, suite_root=suite, copilot_home=Path("rel-copilot"))
    assert res["changed"] is True
    # Ledger must store an absolute settings_path even when called with a relative copilot_home.
    entry = pus._read_user_ledger_entry(suite, settings_path)
    assert entry is not None and os.path.isabs(entry["settings_path"])

    # Missing settings.json inside an existing directory (e.g. unmounted volume) retains ledger pending.
    settings_path.unlink()
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    rb_pending = sync_user_global_marketplace(None, suite_root=suite, copilot_home=copilot_home)
    assert rb_pending["action"] == "pending_unavailable_settings"
    assert rb_pending["changed"] is False
    assert _user_ledger_path(suite).is_file()

    # User-managed symlink alias pointing to main-marketplace is preserved untouched on refresh.
    _user_ledger_path(suite).unlink()
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")

    # Parent traversal in copilot_home (e.g. link/../profile) is rejected before any link check/write.
    with pytest.raises(PromotedFootprintOverlayError, match="parent traversal"):
        sync_user_global_marketplace(override, suite_root=suite, copilot_home=tmp_path / "a" / ".." / "rel-copilot")

    # Incomplete first-stamp pending record (existed_before=False) retains ledger when settings.json
    # is absent inside an existing directory (e.g. unmounted volume mount point).
    pus._update_user_ledger_entry(
        suite,
        settings_path,
        {
            "settings_path": str(settings_path),
            "had_prior": False,
            "prior_value": None,
            "stamped_value": override.marketplace_definition(),
            "pending_stamped_value": override.marketplace_definition(),
            "pending": True,
            "existed_before": False,
        },
    )
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    rb_incomplete = sync_user_global_marketplace(None, suite_root=suite, copilot_home=copilot_home)
    assert rb_incomplete["action"] == "pending_unavailable_settings"
    assert _user_ledger_path(suite).is_file()

    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    alias = tmp_path / "user-alias"
    try:
        alias.symlink_to(market, target_is_directory=True)
    except (OSError, NotImplementedError):
        return
    alias_entry = {"source": {"source": "directory", "path": str(alias)}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": alias_entry}}),
        encoding="utf-8",
    )
    res_alias = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_alias["action"] == "preserved_operator_edit"
    assert res_alias["changed"] is False
    assert json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == alias_entry


@pytest.mark.skipif(sys.platform != "win32", reason="Windows install.ps1 absent-cache context staging")
def test_context_update_stages_verified_publication_source_when_cache_absent(tmp_path: Path) -> None:
    """During Manager-driven repair (`update`) with an absent plugin cache, install.ps1 probes
    with COPILOT_EXTENSIONS_RUNTIME_PUBLICATION_SOURCE, stages from that verified mirror, and
    preserves the absent cache path as COPILOT_PLUGIN_STAGED_FROM (receipt ownership)."""
    import os
    import shutil

    host = shutil.which("pwsh") or shutil.which("powershell")
    if host is None:
        pytest.skip("PowerShell is required for the Windows context stager")

    plugin_root = Path(__file__).resolve().parents[1]
    installer = (plugin_root / "scripts" / "install.ps1").read_text(encoding="utf-8")
    copy_start = installer.index("function Copy-InstallerStageDirectory {")
    copy_end = installer.index("# === end install-contract:v4 payload-copy ===", copy_start)
    pub_start = installer.index("    $script:cPub = $null")
    pub_end = installer.index("    if ($Action -ne 'status') { Assert-ContextPublication }", pub_start)
    stage_start = installer.index("        # Preserve ../../libs references")
    stage_end = installer.index("        $contextStagedEntry =", stage_start)
    env_start = installer.index("        $env:COPILOT_PLUGIN_INSTALL_STAGED = 'context-install'")
    env_end = installer.index("        $contextDeadline = 480", env_start)

    mirror_payload = tmp_path / "mirror" / "plugins" / "agent-worktrees"
    (mirror_payload / "scripts").mkdir(parents=True)
    (mirror_payload / "pyproject.toml").write_text("[project]\nname = 'agent-worktrees'\n", encoding="utf-8")
    absent_cache = tmp_path / "copilot-home" / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
    assert not absent_cache.exists()
    stage = tmp_path / "stage"
    install_dir = tmp_path / "install-dir"
    install_dir.mkdir()
    native_scripts = tmp_path / "native-scripts"
    (native_scripts / "installation-context").mkdir(parents=True)
    probe_script = native_scripts / "installation-context" / "installation_context.py"
    probe_args_out = tmp_path / "probe-args.json"
    probe_script.write_text(
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(probe_args_out)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
        f"print(json.dumps({{'managementPublication': True, 'runtimeRoot': {str(install_dir)!r}}}))\n",
        encoding="utf-8",
    )

    driver = tmp_path / "driver.ps1"
    driver.write_text(
        "param(\n"
        "    [string]$Action,\n"
        "    [string]$InstallDir,\n"
        "    [string]$BootstrapPython,\n"
        "    [string]$NativeScriptRoot,\n"
        "    [string]$contextPath,\n"
        "    [string]$contextDurableHome,\n"
        "    [string]$contextPayload,\n"
        "    [string]$RuntimeInputPlugin,\n"
        "    [string]$contextStage\n"
        ")\n"
        "$ErrorActionPreference = 'Stop'\n"
        + installer[copy_start:copy_end] + "\n"
        + installer[pub_start:pub_end] + "\n"
        + "Assert-ContextPublication\n"
        + installer[stage_start:stage_end] + "\n"
        + installer[env_start:env_end] + "\n"
        + "Write-Output (ConvertTo-Json -Compress @{\n"
        + "    stagedPayload = $contextStagedPayload\n"
        + "    stagedFrom = $env:COPILOT_PLUGIN_STAGED_FROM\n"
        + "    pubSource = $env:COPILOT_EXTENSIONS_RUNTIME_PUBLICATION_SOURCE\n"
        + "})\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["COPILOT_EXTENSIONS_RUNTIME_PUBLICATION"] = "1"
    env["COPILOT_EXTENSIONS_RUNTIME_PUBLICATION_SOURCE"] = str(mirror_payload)
    env.pop("COPILOT_PLUGIN_STAGED_FROM", None)
    result = subprocess.run(
        [
            host, "-NoProfile", "-File", str(driver),
            "update", str(install_dir), sys.executable, str(native_scripts),
            str(tmp_path / "ctx.json"), str(tmp_path / "durable"),
            str(absent_cache), str(mirror_payload), str(stage),
        ],
        env=env, capture_output=True, text=True, timeout=30, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    info = json.loads(result.stdout.strip().splitlines()[-1])
    staged = Path(info["stagedPayload"])
    assert staged.is_dir()
    assert (staged / "pyproject.toml").is_file()
    assert not absent_cache.exists()
    assert Path(info["stagedFrom"]) == absent_cache
    assert Path(info["pubSource"]) == mirror_payload
    probe_argv = json.loads(probe_args_out.read_text(encoding="utf-8"))
    assert "--payload-root" in probe_argv
    assert probe_argv[probe_argv.index("--payload-root") + 1] == str(absent_cache)
    assert "--source-payload-root" in probe_argv
    assert probe_argv[probe_argv.index("--source-payload-root") + 1] == str(mirror_payload)

    # Incomplete cache directory (directory exists on disk but lacks pyproject.toml/scripts)
    # must ALSO stage from the verified mirror while keeping cache path as COPILOT_PLUGIN_STAGED_FROM.
    absent_cache.mkdir(parents=True)
    stage2 = tmp_path / "stage-incomplete"
    res2 = subprocess.run(
        [
            host, "-NoProfile", "-File", str(driver),
            "update", str(install_dir), sys.executable, str(native_scripts),
            str(tmp_path / "ctx.json"), str(tmp_path / "durable"),
            str(absent_cache), str(mirror_payload), str(stage2),
        ],
        env=env, capture_output=True, text=True, timeout=30, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert res2.returncode == 0, res2.stdout + res2.stderr
    info2 = json.loads(res2.stdout.strip().splitlines()[-1])
    staged2 = Path(info2["stagedPayload"])
    assert (staged2 / "pyproject.toml").is_file()
    assert not (absent_cache / "pyproject.toml").exists()
    assert Path(info2["stagedFrom"]) == absent_cache


@pytest.mark.parametrize("cache_state", ["missing", "incomplete"])
def test_runtime_install_governance_passes_verified_mirror_through_both_publication_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cache_state: str,
) -> None:
    """Scoped Manager repair with a missing OR incomplete plugin cache passes
    COPILOT_EXTENSIONS_RUNTIME_PUBLICATION_SOURCE through both Governance.read()
    (resolve_runtime_deployment + borrow_runtime_publication) and Governance.held(),
    keeping the cache path as the receipt's payload_root owner."""
    import importlib.util

    scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
    spec = importlib.util.spec_from_file_location(
        "_test_runtime_install_governance", scripts_dir / "runtime_install_governance.py",
    )
    assert spec is not None and spec.loader is not None
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    rig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rig)

    durable = tmp_path / "home" / ".copilot-extensions"
    ctx_path = durable / "marketplaces" / "mp--abc" / "plugins" / "agent-worktrees" / "context.json"
    ctx_path.parent.mkdir(parents=True)
    ctx_path.write_text("{}", encoding="utf-8")
    install_root = ctx_path.parent / "runtime"
    install_root.mkdir()
    cache_payload = tmp_path / "copilot" / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
    if cache_state == "incomplete":
        cache_payload.mkdir(parents=True)
    mirror_payload = tmp_path / "mirror" / "plugins" / "agent-worktrees"
    mirror_payload.mkdir(parents=True)

    seen_deploy: list[dict[str, Any]] = []
    seen_borrow: list[dict[str, Any]] = []

    class _FakeLock:
        def assert_owned(self) -> None:
            pass

    class _FakeHelper:
        RUNTIME_PUBLICATION_ENV = "COPILOT_EXTENSIONS_RUNTIME_PUBLICATION"

        def validate_context_receipt(
            self, context: Any, durable_home: Any, *, expected_plugin_id: str, expected_payload_root: Path,
        ) -> dict[str, Any]:
            assert Path(expected_payload_root) == cache_payload.resolve(strict=False)
            return {
                "pluginRoot": str(install_root),
                "marketplaceId": "mp--abc",
                "namespaceGeneration": "1",
                "generation": "gen-1",
                "cellRoot": str(ctx_path.parent),
            }

        def resolve_installation_mode(self, **kw: Any) -> dict[str, Any]:
            assert Path(kw["payload_root"]) == cache_payload.resolve(strict=False)
            return {
                "actualMode": "namespaced",
                "desiredMode": "namespaced",
                "status": "ready",
                "reason": "namespaced-active",
                "runtimeRoot": str(install_root),
                "context": str(ctx_path),
                "activationGeneration": "1",
                "installGeneration": "gen-1",
                "allowMutation": True,
            }

        def resolve_runtime_deployment(self, **kw: Any) -> dict[str, Any]:
            seen_deploy.append(dict(kw))
            assert Path(kw["payload_root"]) == cache_payload.resolve(strict=False)
            assert Path(kw["source_payload_root"]) == mirror_payload.resolve(strict=True)
            return {
                "runtimeRoot": str(install_root),
                "deployment": {"allowPluginPublication": False, "state": "valid", "managed": True, "reason": "managed"},
            }

        def borrow_runtime_publication(self, **kw: Any) -> tuple[Any, Any]:
            seen_borrow.append(dict(kw))
            assert Path(kw["payload_root"]) == cache_payload.resolve(strict=False)
            assert Path(kw["source_payload_root"]) == mirror_payload.resolve(strict=True)
            return (_FakeLock(), _FakeLock())

    monkeypatch.setattr(rig, "_installation_context", lambda: _FakeHelper())
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(ctx_path))
    monkeypatch.setenv("COPILOT_EXTENSIONS_RUNTIME_PUBLICATION", '{"version":1,"tokens":[]}')
    monkeypatch.setenv("COPILOT_EXTENSIONS_RUNTIME_PUBLICATION_SOURCE", str(mirror_payload))

    gov = rig.Governance(install_root, cache_payload)
    assert len(seen_deploy) == 1
    assert len(seen_borrow) == 1
    with gov.held(timeout=5.0):
        pass
    assert len(seen_borrow) >= 2


def test_profile_only_refresh_with_disable_flag_skips_checkout_discovery_and_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--include-user-settings --no-anchors --no-worktrees with DISABLE=1 is still profile-only
    and must never enter checkout discovery or touch/prune the checkout ledger."""
    suite, market, _override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    checkout_ledger = pfo.ledger_path(suite)
    checkout_ledger.parent.mkdir(parents=True, exist_ok=True)
    stale_key = pfo._normalize_key(tmp_path / "gone" / ".github" / "copilot" / "settings.local.json")
    ledger_content = json.dumps({
        "schema": "copilot-extensions.promoted-footprint-overlays",
        "version": 1,
        "entries": {stale_key: {"marketplace": "copilot-extensions", "value": {"source": {"source": "directory", "path": market.as_posix()}}}},
    })
    checkout_ledger.write_text(ledger_content, encoding="utf-8")

    monkeypatch.setattr(
        pfo, "_collect_managed_checkouts",
        lambda **_kw: (_ for _ in ()).throw(AssertionError("checkout discovery must not run")),
    )
    report = pfo.refresh_managed_overlays(
        checkouts=None,
        anchors=False,
        worktrees=False,
        suite_root=suite,
        copilot_home=copilot_home,
        env={"COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE": "1"},
        include_user_settings=True,
        ensure_trust=False,
    )
    assert report["errors"] == []
    assert report["processed"] == 0
    assert report["pruned_stale_entries"] == 0
    assert "user_global_marketplace" not in report
    assert checkout_ledger.read_text(encoding="utf-8") == ledger_content
    assert not checkout_ledger.with_name(checkout_ledger.name + ".lock").exists()


