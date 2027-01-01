"""Focused tests for user-global ~/.copilot/settings.json marketplace reconciliation."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest

from agent_worktrees import promoted_footprint_overlay as pfo
from agent_worktrees import _promoted_user_settings as pus
from agent_worktrees._promoted_overlay_discovery import is_default_upstream_marketplace_entry
from agent_worktrees._promoted_user_settings import (
    _user_ledger_path,
    sync_user_global_marketplace,
)
from agent_worktrees.promoted_footprint_ledger import (
    LEDGER_FILE_NAME as CHECKOUT_LEDGER_FILE_NAME,
    LEDGER_SCHEMA as CHECKOUT_LEDGER_SCHEMA,
    PromotedFootprintOverlayError,
)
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
        footprint_root=suite,
        generation_root=market,
        marketplace_dir=market,
        generation_dir="main-marketplace",
        source_commit="a" * 40,
        plugins={},
    )
    return suite, market, override


@pytest.mark.parametrize("prior_entry", [
    None,
    {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}},
    {"source": {"source": "git", "url": "https://github.com/ThomasMichon/copilot-extensions.git"}},
    {"source": {"source": "url", "url": "https://github.com/ThomasMichon/copilot-extensions/"}},
])
def test_heals_absent_github_and_legacy_https_entries_preserving_banner_and_keys(
    tmp_path: Path, prior_entry: dict[str, Any] | None,
) -> None:
    suite, _market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    initial: dict[str, Any] = {
        "theme": "dark",
        "extraKnownMarketplaces": {"other": {"source": {"source": "github", "repo": "org/other"}}},
    }
    if prior_entry is not None:
        initial["extraKnownMarketplaces"]["copilot-extensions"] = prior_entry
    banner = "// operator comment banner\n"
    settings_path.write_text(banner + json.dumps(initial, indent=2) + "\n", encoding="utf-8")

    result = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert result["changed"] is True
    assert result["action"] == ("stamped" if prior_entry is None else "updated")

    raw = settings_path.read_text(encoding="utf-8")
    assert raw.startswith(banner)
    parsed = json.loads(raw[len(banner):])
    assert parsed["theme"] == "dark"
    assert parsed["extraKnownMarketplaces"]["other"] == {"source": {"source": "github", "repo": "org/other"}}
    assert parsed["extraKnownMarketplaces"]["copilot-extensions"] == override.marketplace_definition()
    assert _user_ledger_path(suite).is_file()

    # Re-running is idempotent with zero writes.
    before = settings_path.read_bytes()
    again = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert again["action"] == "unchanged"
    assert again["changed"] is False
    assert settings_path.read_bytes() == before


    # Unterminated // comment-only banner (no trailing newline) produces valid parseable JSON.
    unterm_home = tmp_path / ".copilot-unterminated"
    unterm_home.mkdir()
    unterm_settings = unterm_home / "settings.json"
    unterm_settings.write_text("// unterminated comment banner", encoding="utf-8")
    res_unterm = sync_user_global_marketplace(override, suite_root=suite, copilot_home=unterm_home)
    assert res_unterm["action"] == "stamped" and res_unterm["changed"] is True
    raw_unterm = unterm_settings.read_text(encoding="utf-8")
    assert raw_unterm.startswith("// unterminated comment banner\n{")
    again_unterm = sync_user_global_marketplace(override, suite_root=suite, copilot_home=unterm_home)
    assert again_unterm["action"] == "unchanged" and again_unterm["changed"] is False


@pytest.mark.parametrize("custom_entry", [
    {"source": {"source": "directory", "path": "relative/fork"}},
    {"source": {"source": "github", "repo": "someone-else/copilot-extensions"}},
    {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions", "ref": "dev"}},
    {"source": {"source": "git", "url": "https://user:pass@github.com/ThomasMichon/copilot-extensions"}},
    {"source": {"source": "git", "url": "https://github.com/ThomasMichon/copilot-extensions", "ref": "canary"}},
])
def test_preserves_custom_operator_entries_untouched(
    tmp_path: Path, custom_entry: dict[str, Any],
) -> None:
    assert not is_default_upstream_marketplace_entry(custom_entry)
    suite, _market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": custom_entry}}),
        encoding="utf-8",
    )
    before = settings_path.read_bytes()

    result = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert result["action"] == "preserved_operator_edit"
    assert result["changed"] is False
    assert settings_path.read_bytes() == before
    assert not (copilot_home / "settings.json.lock").exists()


def test_preserves_custom_absolute_directory_fork(tmp_path: Path) -> None:
    suite, _market, override = _make_main_marketplace(tmp_path)
    custom_dir = tmp_path / "operator-custom-fork"
    custom_dir.mkdir()
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "directory", "path": str(custom_dir)}}}}),
        encoding="utf-8",
    )
    before = settings_path.read_bytes()
    result = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert result["action"] == "preserved_operator_edit"
    assert result["changed"] is False
    assert settings_path.read_bytes() == before


def test_skips_temporary_non_main_marketplace_override(tmp_path: Path) -> None:
    suite, _market, _main_override = _make_main_marketplace(tmp_path)
    canary = tmp_path / "canary-generation"
    canary.mkdir()
    canary_override = PromotedMarketplaceOverride(
        footprint_root=canary,
        generation_root=canary,
        marketplace_dir=canary,
        generation_dir="canary",
        source_commit="c" * 40,
        plugins={},
    )
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}}}),
        encoding="utf-8",
    )
    before = settings_path.read_bytes()
    result = sync_user_global_marketplace(canary_override, suite_root=suite, copilot_home=copilot_home)
    assert result["action"] == "skipped_non_main_override"
    assert result["changed"] is False
    assert settings_path.read_bytes() == before


@pytest.mark.parametrize("prior_entry", [
    None,
    {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}},
])
def test_rollback_restores_prior_value_or_absence_and_respects_intervening_operator_edit(
    tmp_path: Path, prior_entry: dict[str, Any] | None,
) -> None:
    suite, _market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    initial: dict[str, Any] = {"extraKnownMarketplaces": {}}
    if prior_entry is not None:
        initial["extraKnownMarketplaces"]["copilot-extensions"] = prior_entry
    settings_path.write_text(json.dumps(initial), encoding="utf-8")

    stamped = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert stamped["changed"] is True

    # Rollback while selector is still "new" must not undo user settings or delete ledger.
    skipped_new = sync_user_global_marketplace(None, suite_root=suite, copilot_home=copilot_home)
    assert skipped_new["action"] == "skipped_standing_new_footprint"
    assert skipped_new["changed"] is False
    assert _user_ledger_path(suite).is_file()

    # Rollback (selector=legacy, override=None) restores exact prior state.
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    rolled = sync_user_global_marketplace(None, suite_root=suite, copilot_home=copilot_home)
    assert rolled["changed"] is True
    assert rolled["action"] == ("restored_prior" if prior_entry is not None else "retired")
    after = json.loads(settings_path.read_text(encoding="utf-8"))
    if prior_entry is None:
        assert "copilot-extensions" not in after["extraKnownMarketplaces"]
    else:
        assert after["extraKnownMarketplaces"]["copilot-extensions"] == prior_entry
    assert not _user_ledger_path(suite).exists()

    # Stamp again, then simulate an intervening operator edit; rollback must preserve the edit.
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    assert sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)["changed"] is True
    custom = {"source": {"source": "github", "repo": "custom/fork"}}
    settings_path.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": custom}}), encoding="utf-8")
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    preserved = sync_user_global_marketplace(None, suite_root=suite, copilot_home=copilot_home)
    assert preserved["action"] == "preserved_operator_edit"
    assert preserved["changed"] is False
    assert json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == custom


def test_fails_closed_on_malformed_json_non_dict_and_non_finite_numbers(tmp_path: Path) -> None:
    suite, _market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"

    settings_path.write_text("{broken", encoding="utf-8")
    before = settings_path.read_bytes()
    with pytest.raises(PromotedFootprintOverlayError, match="Malformed JSON"):
        sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert settings_path.read_bytes() == before

    settings_path.write_text(json.dumps({"extraKnownMarketplaces": ["not-a-dict"]}), encoding="utf-8")
    before2 = settings_path.read_bytes()
    with pytest.raises(PromotedFootprintOverlayError, match="must be a JSON object"):
        sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert settings_path.read_bytes() == before2

    # Valid JSON 1e400 parses as float('inf') in Python; refusing allow_nan keeps settings intact.
    settings_path.write_text('{"huge": 1e400, "extraKnownMarketplaces": {}}', encoding="utf-8")
    before3 = settings_path.read_bytes()
    with pytest.raises(PromotedFootprintOverlayError, match="non-finite JSON"):
        sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert settings_path.read_bytes() == before3
    assert not _user_ledger_path(suite).exists()


def test_fails_closed_on_malformed_or_oversized_user_ledger(tmp_path: Path) -> None:
    suite, _market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    (copilot_home / "settings.json").write_text("{}", encoding="utf-8")
    ledger = _user_ledger_path(suite)
    ledger.parent.mkdir(parents=True, exist_ok=True)

    ledger.write_text("{not-json", encoding="utf-8")
    with pytest.raises(PromotedFootprintOverlayError, match="Malformed user marketplace ledger JSON"):
        sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)

    ledger.write_bytes(b" " * (pus.MAX_LEDGER_BYTES + 10))
    with pytest.raises(PromotedFootprintOverlayError, match="exceeds size limit"):
        sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)


def test_fails_closed_on_symlinked_settings(tmp_path: Path) -> None:
    suite, _market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    real_target = tmp_path / "real-settings.json"
    real_target.write_text("{}", encoding="utf-8")
    settings_path = copilot_home / "settings.json"
    try:
        settings_path.symlink_to(real_target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform/privilege level")

    with pytest.raises(PromotedFootprintOverlayError, match="linked/reparse"):
        sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert real_target.read_text(encoding="utf-8") == "{}"


def test_multi_profile_ledger_isolates_rollback_per_settings_path(tmp_path: Path) -> None:
    suite, _market, override = _make_main_marketplace(tmp_path)
    profile_a = tmp_path / "profile-a"
    profile_b = tmp_path / "profile-b"
    profile_a.mkdir()
    profile_b.mkdir()
    prior_a = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    (profile_a / "settings.json").write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior_a}}),
        encoding="utf-8",
    )
    (profile_b / "settings.json").write_text(json.dumps({"extraKnownMarketplaces": {}}), encoding="utf-8")

    assert sync_user_global_marketplace(override, suite_root=suite, copilot_home=profile_a)["changed"] is True
    assert sync_user_global_marketplace(override, suite_root=suite, copilot_home=profile_b)["changed"] is True

    # Rolling back profile A restores profile A's prior value and preserves profile B's ledger record.
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    rolled_a = sync_user_global_marketplace(None, suite_root=suite, copilot_home=profile_a)
    assert rolled_a["action"] == "restored_prior"
    assert json.loads((profile_a / "settings.json").read_text(encoding="utf-8"))[
        "extraKnownMarketplaces"
    ]["copilot-extensions"] == prior_a
    assert _user_ledger_path(suite).is_file()

    # Rolling back profile B retires its stamped entry and deletes the now-empty ledger.
    rolled_b = sync_user_global_marketplace(None, suite_root=suite, copilot_home=profile_b)
    assert rolled_b["action"] == "retired"
    assert "copilot-extensions" not in json.loads((profile_b / "settings.json").read_text(encoding="utf-8"))[
        "extraKnownMarketplaces"
    ]
    assert not _user_ledger_path(suite).exists()


def test_symlinked_profile_does_not_block_other_recorded_profiles(tmp_path: Path) -> None:
    suite, _market, override = _make_main_marketplace(tmp_path)
    profile_a = tmp_path / "profile-a"
    profile_b = tmp_path / "profile-b"
    profile_a.mkdir()
    profile_b.mkdir()
    (profile_a / "settings.json").write_text(json.dumps({"extraKnownMarketplaces": {}}), encoding="utf-8")
    (profile_b / "settings.json").write_text(json.dumps({"extraKnownMarketplaces": {}}), encoding="utf-8")
    assert sync_user_global_marketplace(override, suite_root=suite, copilot_home=profile_a)["changed"] is True
    assert sync_user_global_marketplace(override, suite_root=suite, copilot_home=profile_b)["changed"] is True

    moved_a = tmp_path / "moved-a"
    profile_a.rename(moved_a)
    try:
        profile_a.symlink_to(moved_a, target_is_directory=True)
    except (OSError, NotImplementedError):
        moved_a.rename(profile_a)
        pytest.skip("symlinks unavailable on this platform/privilege level")

    # Profile A is rejected by link checks, while profile B still rolls back cleanly.
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    with pytest.raises(PromotedFootprintOverlayError, match="linked/reparse"):
        sync_user_global_marketplace(None, suite_root=suite, copilot_home=profile_a)
    rolled_b = sync_user_global_marketplace(None, suite_root=suite, copilot_home=profile_b)
    assert rolled_b["action"] == "retired"
    assert rolled_b["changed"] is True


def test_heals_stale_managed_footprint_paths_without_replacing_custom_fork(tmp_path: Path) -> None:
    suite, market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"

    # Case 1: exact marketplace_dir declared by a validated local-promotion manifest (including generations/<id>/marketplace).
    stale_gen = suite / "generations" / "20260101-stale" / "marketplace"
    (suite / "promoted-footprint.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "1" * 40,
            "source_tree": "2" * 40,
            "source_repo": "ThomasMichon/copilot-extensions",
            "marketplace_dir": "generations/20260101-stale/marketplace",
        }),
        encoding="utf-8",
    )
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "directory", "path": str(stale_gen)}}}}),
        encoding="utf-8",
    )
    res1 = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res1["action"] == "updated"
    assert res1["changed"] is True
    assert json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == override.marketplace_definition()

    # Case 2: a temporary checkout stamp in promoted-footprint-overlays.json does NOT grant ownership over an external user fork.
    _user_ledger_path(suite).unlink()
    old_external_fp = tmp_path / "old-promoted-footprint"
    old_external_market = old_external_fp / "generations" / "gen-1"
    checkout_ledger = suite / "agent-worktrees" / CHECKOUT_LEDGER_FILE_NAME
    checkout_ledger.parent.mkdir(parents=True, exist_ok=True)
    checkout_ledger.write_text(
        json.dumps({
            "schema": CHECKOUT_LEDGER_SCHEMA,
            "version": 1,
            "entries": {
                "repo-1": {
                    "footprint_root": str(old_external_fp),
                    "value": {"source": {"source": "directory", "path": str(old_external_market)}},
                }
            },
        }),
        encoding="utf-8",
    )
    external_entry = {"source": {"source": "directory", "path": str(old_external_market)}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": external_entry}}),
        encoding="utf-8",
    )
    res2 = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res2["action"] == "preserved_operator_edit"
    assert res2["changed"] is False
    assert json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == external_entry

    # Case 3: explicit "copilot-extensions": null and custom forks stay untouched.
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": None}}),
        encoding="utf-8",
    )
    res_null = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_null["action"] == "preserved_operator_edit"
    assert res_null["changed"] is False
    assert json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] is None

    custom_fork = tmp_path / "operator-fork"
    custom_fork.mkdir()
    custom_entry = {"source": {"source": "directory", "path": str(custom_fork)}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": custom_entry}}),
        encoding="utf-8",
    )
    res3 = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res3["action"] == "preserved_operator_edit"
    assert res3["changed"] is False
    assert json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == custom_entry


def test_single_refresh_moves_both_last_checkout_and_user_profile_from_old_footprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When checkout and user profile point at a manifest-declared legacy generation, one refresh heals both."""
    suite, market, _override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"

    old_market = suite / "generations" / "gen-old" / "marketplace"
    (old_market / ".github" / "plugin").mkdir(parents=True)
    (suite / "promoted-footprint.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "1" * 40,
            "source_tree": "2" * 40,
            "source_repo": "ThomasMichon/copilot-extensions",
            "marketplace_dir": "generations/gen-old/marketplace",
        }),
        encoding="utf-8",
    )
    old_override = PromotedMarketplaceOverride(
        footprint_root=suite,
        generation_root=old_market,
        marketplace_dir=old_market,
        generation_dir="generations/gen-old/marketplace",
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
    stamped_co = pfo.sync_checkout_overlay(
        checkout, override=old_override, suite_root=suite, ensure_trust=False,
    )
    assert stamped_co["action"] == "stamped" and stamped_co["changed"] is True

    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": old_entry}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(pfo, "_collect_managed_checkouts", lambda **_kw: ([checkout], []))
    report = pfo.refresh_managed_overlays(
        checkouts=None,
        suite_root=suite,
        env={},
        copilot_home=copilot_home,
        include_user_settings=True,
        ensure_trust=False,
    )
    assert report["errors"] == []
    assert report["changed"] == 1
    assert report["user_global_marketplace"]["action"] == "updated"
    assert report["user_global_marketplace"]["changed"] is True
    assert Path(
        json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]
    ).resolve() == market.resolve()


def test_env_override_and_deploy_lease_pointing_to_main_marketplace_skip_user_settings(
    tmp_path: Path,
) -> None:
    """Even when a temporary env override or deploy lease points at main-marketplace, user settings are skipped."""
    from datetime import datetime, timedelta, timezone

    suite, market, _override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior}}),
        encoding="utf-8",
    )
    before = settings_path.read_bytes()

    # Env override pointing at main-marketplace.
    rep_env = pfo.refresh_managed_overlays(
        checkouts=None,
        anchors=False,
        worktrees=False,
        suite_root=suite,
        env={"COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT": str(market)},
        copilot_home=copilot_home,
        include_user_settings=True,
        ensure_trust=False,
    )
    assert rep_env["user_global_marketplace"]["action"] == "skipped_non_main_override"
    assert settings_path.read_bytes() == before

    # Deploy lease pointing at main-marketplace.
    now_utc = datetime.now(timezone.utc)
    lease_path = suite / "promoted-footprint-lease.json"
    lease_path.write_text(
        json.dumps({
            "schema": "copilot-extensions.promoted-footprint-lease",
            "version": 1,
            "lease_id": "lease-1",
            "owner_ref": "test-owner",
            "worktree_id": "wt-1",
            "path": str(market),
            "acquired_at": (now_utc - timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "expires_at": (now_utc + timedelta(seconds=3600)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }),
        encoding="utf-8",
    )
    rep_lease = pfo.refresh_managed_overlays(
        checkouts=None,
        anchors=False,
        worktrees=False,
        suite_root=suite,
        env={},
        copilot_home=copilot_home,
        include_user_settings=True,
        ensure_trust=False,
    )
    assert rep_lease["user_global_marketplace"]["action"] == "skipped_non_main_override"
    assert settings_path.read_bytes() == before


def test_interruption_between_ledger_and_settings_writes_recovers_on_retry_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Scenario A: crash AFTER settings.json write, BEFORE ledger finalization.
    home_a = tmp_path / "crash-after-settings"
    suite_a, _market_a, override_a = _make_main_marketplace(home_a)
    copilot_a = home_a / ".copilot"
    copilot_a.mkdir()
    prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    (copilot_a / "settings.json").write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior}}),
        encoding="utf-8",
    )

    real_update = pus._update_user_ledger_entry
    calls = 0

    def fail_finalize(
        sr: Path, sp: Path, entry: dict[str, Any] | None, *, lock_timeout: float = 5.0,
    ) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated interruption before ledger finalize")
        real_update(sr, sp, entry, lock_timeout=lock_timeout)

    monkeypatch.setattr(pus, "_update_user_ledger_entry", fail_finalize)
    with pytest.raises(OSError, match="simulated interruption"):
        sync_user_global_marketplace(override_a, suite_root=suite_a, copilot_home=copilot_a)
    monkeypatch.setattr(pus, "_update_user_ledger_entry", real_update)

    # Pending entry survived; retry finalizes it, and rollback still restores the exact prior value.
    pending_entry = pus._read_user_ledger_entry(suite_a, copilot_a / "settings.json")
    assert pending_entry is not None and pending_entry.get("pending") is True
    retry = sync_user_global_marketplace(override_a, suite_root=suite_a, copilot_home=copilot_a)
    assert retry["action"] == "unchanged"
    finalized = pus._read_user_ledger_entry(suite_a, copilot_a / "settings.json")
    assert finalized is not None and finalized.get("pending") is False

    (suite_a / "install-footprint").write_text("legacy\n", encoding="utf-8")
    rolled = sync_user_global_marketplace(None, suite_root=suite_a, copilot_home=copilot_a)
    assert rolled["action"] == "restored_prior"
    assert json.loads((copilot_a / "settings.json").read_text(encoding="utf-8"))[
        "extraKnownMarketplaces"
    ]["copilot-extensions"] == prior

    # Scenario B: direct rollback after crash-after-settings (without retry first).
    (suite_a / "install-footprint").write_text("new\n", encoding="utf-8")
    calls = 0
    monkeypatch.setattr(pus, "_update_user_ledger_entry", fail_finalize)
    with pytest.raises(OSError, match="simulated interruption"):
        sync_user_global_marketplace(override_a, suite_root=suite_a, copilot_home=copilot_a)
    monkeypatch.setattr(pus, "_update_user_ledger_entry", real_update)
    (suite_a / "install-footprint").write_text("legacy\n", encoding="utf-8")
    rolled_direct = sync_user_global_marketplace(None, suite_root=suite_a, copilot_home=copilot_a)
    assert rolled_direct["action"] == "restored_prior"
    assert json.loads((copilot_a / "settings.json").read_text(encoding="utf-8"))[
        "extraKnownMarketplaces"
    ]["copilot-extensions"] == prior

    # Scenario C: crash AFTER pending ledger write, BEFORE settings.json write.
    (suite_a / "install-footprint").write_text("new\n", encoding="utf-8")
    def fail_settings(_path: Path, _rendered: bytes) -> None:
        raise OSError("simulated interruption before settings write")

    real_write = pus._write_settings_bytes_atomic
    monkeypatch.setattr(pus, "_write_settings_bytes_atomic", fail_settings)
    with pytest.raises(OSError, match="simulated interruption before settings write"):
        sync_user_global_marketplace(override_a, suite_root=suite_a, copilot_home=copilot_a)
    monkeypatch.setattr(pus, "_write_settings_bytes_atomic", real_write)

    # Rollback sees settings.json is still at prior_value and cleans up the pending entry safely.
    (suite_a / "install-footprint").write_text("legacy\n", encoding="utf-8")
    rolled_c = sync_user_global_marketplace(None, suite_root=suite_a, copilot_home=copilot_a)
    assert rolled_c["action"] == "unchanged"
    assert rolled_c["changed"] is False
    assert not _user_ledger_path(suite_a).exists()
    assert json.loads((copilot_a / "settings.json").read_text(encoding="utf-8"))[
        "extraKnownMarketplaces"
    ]["copilot-extensions"] == prior

    # Scenario D: selector switches to legacy right after pending record is published -> skips write.
    (suite_a / "install-footprint").write_text("new\n", encoding="utf-8")
    before_d = (copilot_a / "settings.json").read_bytes()

    def flip_selector_on_pending(
        sr: Path, sp: Path, entry: dict[str, Any] | None, *, lock_timeout: float = 5.0,
    ) -> None:
        real_update(sr, sp, entry, lock_timeout=lock_timeout)
        if entry is not None and entry.get("pending") is True:
            (sr / "install-footprint").write_text("legacy\n", encoding="utf-8")

    monkeypatch.setattr(pus, "_update_user_ledger_entry", flip_selector_on_pending)
    res_d = sync_user_global_marketplace(override_a, suite_root=suite_a, copilot_home=copilot_a)
    monkeypatch.setattr(pus, "_update_user_ledger_entry", real_update)
    assert res_d["action"] == "skipped_non_main_override"
    assert res_d["changed"] is False
    assert (copilot_a / "settings.json").read_bytes() == before_d
    assert not _user_ledger_path(suite_a).exists()


def test_explicit_env_without_copilot_home_and_no_suite_root_ignores_ambient_copilot_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    decoy_copilot = tmp_path / "decoy-copilot"
    decoy_copilot.mkdir()
    decoy_settings = decoy_copilot / "settings.json"
    decoy_settings.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}}}),
        encoding="utf-8",
    )
    decoy_before = decoy_settings.read_bytes()
    monkeypatch.setenv("COPILOT_HOME", str(decoy_copilot))

    target_home = tmp_path / "target-home"
    suite, market, _override = _make_main_marketplace(target_home)
    target_copilot = target_home / ".copilot"
    target_copilot.mkdir()
    target_settings = target_copilot / "settings.json"
    target_settings.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: target_home))
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite)

    report = pfo.refresh_managed_overlays(
        checkouts=None,
        anchors=False,
        worktrees=False,
        suite_root=None,
        env={},
        include_user_settings=True,
        ensure_trust=False,
    )
    assert report["errors"] == []
    assert report["user_global_marketplace"]["action"] == "updated"
    assert decoy_settings.read_bytes() == decoy_before
    updated = json.loads(target_settings.read_text(encoding="utf-8"))
    assert Path(updated["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]).resolve() == market.resolve()


def test_standing_new_footprint_does_not_retire_user_settings_on_disable_flag_or_missing_marketplace(
    tmp_path: Path,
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
    assert sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)["changed"] is True
    stamped_bytes = settings_path.read_bytes()

    # One-off disable flag while install-footprint still reads "new" must NOT retire settings or ledger.
    report_disabled = pfo.refresh_managed_overlays(
        checkouts=None,
        anchors=False,
        worktrees=False,
        suite_root=suite,
        env={"COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE": "1"},
        include_user_settings=True,
        ensure_trust=False,
    )
    assert "user_global_marketplace" not in report_disabled
    assert settings_path.read_bytes() == stamped_bytes
    assert _user_ledger_path(suite).is_file()

    # Temporarily missing main-marketplace while install-footprint still reads "new" must NOT retire either.
    import shutil

    shutil.rmtree(market)
    report_missing = pfo.refresh_managed_overlays(
        checkouts=None,
        anchors=False,
        worktrees=False,
        suite_root=suite,
        env={},
        include_user_settings=True,
        ensure_trust=False,
    )
    assert report_missing.get("user_global_marketplace", {}).get("action") in (None, "skipped_standing_new_footprint")
    assert settings_path.read_bytes() == stamped_bytes
    assert _user_ledger_path(suite).is_file()

    # Switching install-footprint to "legacy" with DISABLE=1 still skips rollback on refresh.
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    report_legacy_disabled = pfo.refresh_managed_overlays(
        checkouts=None,
        anchors=False,
        worktrees=False,
        suite_root=suite,
        env={"COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE": "1"},
        include_user_settings=True,
        ensure_trust=False,
    )
    assert "user_global_marketplace" not in report_legacy_disabled
    assert settings_path.read_bytes() == stamped_bytes
    assert _user_ledger_path(suite).is_file()

    # Switching install-footprint to "legacy" without DISABLE=1 retires cleanly and restores prior.
    report_legacy = pfo.refresh_managed_overlays(
        checkouts=None,
        anchors=False,
        worktrees=False,
        suite_root=suite,
        env={},
        include_user_settings=True,
        ensure_trust=False,
    )
    assert report_legacy["user_global_marketplace"]["action"] == "restored_prior"
    assert json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == prior
    assert not _user_ledger_path(suite).exists()


def test_explicit_suite_root_does_not_touch_decoy_ambient_copilot_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    decoy_copilot = tmp_path / "decoy-copilot"
    decoy_copilot.mkdir()
    decoy_settings = decoy_copilot / "settings.json"
    decoy_settings.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}}}),
        encoding="utf-8",
    )
    decoy_before = decoy_settings.read_bytes()
    monkeypatch.setenv("COPILOT_HOME", str(decoy_copilot))

    target_home = tmp_path / "target-home"
    suite, market, _override = _make_main_marketplace(target_home)
    target_copilot = target_home / ".copilot"
    target_copilot.mkdir()
    target_settings = target_copilot / "settings.json"
    target_settings.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}}}),
        encoding="utf-8",
    )

    report = pfo.refresh_managed_overlays(
        checkouts=None,
        anchors=False,
        worktrees=False,
        suite_root=suite,
        env={},
        include_user_settings=True,
        ensure_trust=False,
    )
    assert report["errors"] == []
    assert report["user_global_marketplace"]["action"] == "updated"
    assert decoy_settings.read_bytes() == decoy_before
    updated = json.loads(target_settings.read_text(encoding="utf-8"))
    assert updated["extraKnownMarketplaces"]["copilot-extensions"]["source"]["source"] == "directory"
    assert Path(updated["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]).resolve() == market.resolve()


def test_cli_include_user_settings_flag_works_with_explicit_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    suite, market, _override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}}}),
        encoding="utf-8",
    )
    checkout = tmp_path / "repo"
    checkout.mkdir()
    subprocess.run(
        ["git", "init", "-q", str(checkout)],
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    from agent_worktrees import manager_launch_cli
    import os

    wm_root = tmp_path / "wm-root"
    wm_slot = wm_root / "versions" / "0.1.0"
    wm_desc = (
        wm_slot / ".venv" / "Lib" / "site-packages" / "worktree_manager" / "data" / "user-marketplace-rollback-v1.json"
        if os.name == "nt"
        else wm_slot / ".venv" / "lib" / "python3.12" / "site-packages" / "worktree_manager" / "data" / "user-marketplace-rollback-v1.json"
    )
    wm_desc.parent.mkdir(parents=True, exist_ok=True)
    (wm_root / "current-version").write_text("0.1.0\n", encoding="utf-8")
    monkeypatch.setattr(manager_launch_cli, "_worktree_manager_root", lambda: wm_root)
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite)
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    pfo.add_parsers(sub)
    args = parser.parse_args([
        "refresh-promoted-overlays", "--json", "--include-user-settings",
        "--no-trust", "--no-anchors", "--no-worktrees",
    ])
    # Without rollback-capable Manager descriptor:
    # - When promotion is disabled (DISABLE=1) or a temporary override makes user settings ineligible,
    #   --include-user-settings exits 0 with the normal skip outcome (no spurious upgrade error).
    before_legacy_mgr = settings_path.read_bytes()
    monkeypatch.setenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", "1")
    assert pfo.cmd_refresh_promoted_overlays(args) == 0
    payload_disabled = json.loads(capsys.readouterr().out)
    assert payload_disabled["ok"] is True
    assert "user_global_marketplace" not in payload_disabled
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)

    monkeypatch.setenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", str(market))
    assert pfo.cmd_refresh_promoted_overlays(args) == 0
    payload_temp = json.loads(capsys.readouterr().out)
    assert payload_temp["ok"] is True
    assert payload_temp["user_global_marketplace"]["action"] == "skipped_non_main_override"
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", raising=False)

    # - On the eligible standing main-marketplace write path, --include-user-settings keeps user settings
    #   untouched AND reports an incomplete request (exit 1, ok=False, actionable upgrade guidance).
    assert pfo.cmd_refresh_promoted_overlays(args) == 1
    payload_old = json.loads(capsys.readouterr().out)
    assert payload_old["ok"] is False
    assert payload_old["user_global_marketplace"]["action"] == "skipped_manager_lacks_rollback_support"
    assert any("Upgrade worktree-manager" in err["error"] for err in payload_old["errors"])
    assert settings_path.read_bytes() == before_legacy_mgr

    # With rollback-capable Manager descriptor, --include-user-settings reconciles user settings.
    wm_desc.write_text(
        json.dumps({
            "contract": "worktree-manager.user-marketplace-rollback",
            "version": 1,
            "capabilities": ["promoted-user-marketplace-rollback"],
        }),
        encoding="utf-8",
    )
    rc = pfo.cmd_refresh_promoted_overlays(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["user_global_marketplace"]["action"] == "updated"
    updated = json.loads(settings_path.read_text(encoding="utf-8"))
    assert Path(updated["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]).resolve() == market.resolve()


def test_two_process_concurrent_settings_write_preserves_unrelated_edit(tmp_path: Path) -> None:
    suite, _market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    settings_path.write_text(
        json.dumps({"theme": "light", "extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}}}),
        encoding="utf-8",
    )
    ready_file = tmp_path / "lock-held"
    worker_code = f"""
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, {str(Path(__file__).resolve().parents[1] / "src")!r})
sys.path.insert(0, {str(Path(__file__).resolve().parents[3] / "libs" / "plugin-resolve" / "src")!r})
from agent_worktrees._promoted_user_settings import _settings_mutation_lock, _read_settings_bounded, _write_settings_atomic

settings_path = Path({str(settings_path)!r})
with _settings_mutation_lock(settings_path, timeout=5.0):
    Path({str(ready_file)!r}).write_text("1", encoding="utf-8")
    prefix, data, _ = _read_settings_bounded(settings_path)
    data["concurrent_pref"] = "preserved"
    time.sleep(0.3)
    _write_settings_atomic(settings_path, prefix, data)
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", worker_code],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        deadline = 10.0
        waited = 0.0
        while not ready_file.exists() and waited < deadline:
            if proc.poll() is not None:
                err_msg = proc.stderr.read() if proc.stderr is not None else ""
                raise AssertionError(err_msg)
            time.sleep(0.02)
            waited += 0.02
        assert ready_file.exists()
        # Runs while worker holds settings.json.lock; must wait and preserve concurrent_pref.
        res = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home, lock_timeout=10.0)
        assert res["changed"] is True
        out, err = proc.communicate(timeout=10)
        assert proc.returncode == 0, err + out
        final = json.loads(settings_path.read_text(encoding="utf-8"))
        assert final["concurrent_pref"] == "preserved"
        assert final["extraKnownMarketplaces"]["copilot-extensions"] == override.marketplace_definition()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_rollback_reads_ledger_inside_settings_lock(tmp_path: Path) -> None:
    """If another refresh updates the ledger while rollback waits on settings.json.lock, rollback reads the updated ledger."""
    suite, _market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    old_prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    new_prior = {"source": {"source": "git", "url": "https://github.com/ThomasMichon/copilot-extensions.git"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": old_prior}}),
        encoding="utf-8",
    )
    assert sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)["changed"] is True
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")

    ready_file = tmp_path / "rollback-lock-held"
    worker_code = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(Path(__file__).resolve().parents[1] / "src")!r})
sys.path.insert(0, {str(Path(__file__).resolve().parents[3] / "libs" / "plugin-resolve" / "src")!r})
from agent_worktrees._promoted_user_settings import _settings_mutation_lock, _update_user_ledger_entry

suite = Path({str(suite)!r})
settings_path = Path({str(settings_path)!r})
with _settings_mutation_lock(settings_path, timeout=5.0):
    Path({str(ready_file)!r}).write_text("1", encoding="utf-8")
    time.sleep(0.3)
    _update_user_ledger_entry(
        suite,
        settings_path,
        {{
            "settings_path": str(settings_path),
            "had_prior": True,
            "prior_value": {new_prior!r},
            "stamped_value": {override.marketplace_definition()!r},
            "pending": False,
        }},
    )
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", worker_code],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        waited = 0.0
        while not ready_file.exists() and waited < 10.0:
            if proc.poll() is not None:
                err_msg = proc.stderr.read() if proc.stderr is not None else ""
                raise AssertionError(err_msg)
            time.sleep(0.02)
            waited += 0.02
        assert ready_file.exists()
        res = sync_user_global_marketplace(None, suite_root=suite, copilot_home=copilot_home, lock_timeout=10.0)
        assert res["action"] == "restored_prior"
        out, err = proc.communicate(timeout=10)
        assert proc.returncode == 0, err + out
        assert json.loads(settings_path.read_text(encoding="utf-8"))[
            "extraKnownMarketplaces"
        ]["copilot-extensions"] == new_prior
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_legacy_rollback_reports_pending_unavailable_profile_without_locking_offline_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline recorded profile returns pending_unavailable_profile (exit 1) without creating settings.json.lock."""
    suite, _market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / "offline-copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior}}),
        encoding="utf-8",
    )
    assert sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)["changed"] is True
    assert _user_ledger_path(suite).is_file()

    # Profile directory goes offline (removed/unmounted) and host rolls back to legacy.
    import shutil

    shutil.rmtree(copilot_home)
    assert not copilot_home.exists()
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")

    res = sync_user_global_marketplace(None, suite_root=suite, copilot_home=copilot_home)
    assert res["action"] == "pending_unavailable_profile"
    assert res["changed"] is False
    assert not copilot_home.exists()
    assert _user_ledger_path(suite).is_file()

    # CLI exits 1 with ok=False so callers know restoration is still pending.
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite)
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    pfo.add_parsers(sub)
    args = parser.parse_args([
        "refresh-promoted-overlays", "--json", "--include-user-settings",
        "--no-trust", "--no-anchors", "--no-worktrees",
    ])
    assert pfo.cmd_refresh_promoted_overlays(args) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["user_global_marketplace"]["action"] == "pending_unavailable_profile"
    assert any("pending_unavailable_profile" in err["error"] for err in payload["errors"])
    assert not copilot_home.exists()

    # Unrecorded absent profile still skips cleanly (exit 0).
    unrecorded_home = tmp_path / "never-stamped-copilot"
    monkeypatch.setenv("COPILOT_HOME", str(unrecorded_home))
    assert pfo.cmd_refresh_promoted_overlays(args) == 0
    ok_payload = json.loads(capsys.readouterr().out)
    assert ok_payload["ok"] is True
    assert ok_payload["user_global_marketplace"]["action"] == "skipped_absent_copilot_home"


def test_user_only_refresh_skips_checkout_discovery_and_checkout_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Profile-only refresh (--no-anchors --no-worktrees --include-user-settings) skips checkout discovery and ledger."""
    suite, market, _override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}}}),
        encoding="utf-8",
    )

    def forbidden_collect(**_kwargs: object) -> tuple[list[Path], list[str]]:
        raise AssertionError("user-only refresh must not call _collect_managed_checkouts")

    def forbidden_load_ledger(_path: Path) -> dict[str, dict[str, object]]:
        raise AssertionError("user-only refresh must not read the checkout overlay ledger")

    monkeypatch.setattr(pfo, "_collect_managed_checkouts", forbidden_collect)
    monkeypatch.setattr(pfo, "_load_ledger_unlocked", forbidden_load_ledger)
    # Seed a checkout ledger file so we prove it is neither opened nor locked.
    checkout_ledger = pfo.ledger_path(suite)
    checkout_ledger.parent.mkdir(parents=True, exist_ok=True)
    checkout_ledger.write_text("not-even-valid-json-must-not-be-read", encoding="utf-8")

    report = pfo.refresh_managed_overlays(
        checkouts=None,
        anchors=False,
        worktrees=False,
        suite_root=suite,
        copilot_home=copilot_home,
        env={},
        include_user_settings=True,
        ensure_trust=False,
    )
    assert report["errors"] == []
    assert report["processed"] == 0
    assert report["user_global_marketplace"]["action"] == "updated"
    updated = json.loads(settings_path.read_text(encoding="utf-8"))
    assert Path(updated["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]).resolve() == market.resolve()


def test_managed_directory_migration_records_upstream_source_while_retaining_prior_value(
    tmp_path: Path,
) -> None:
    """Migrating a stale Manager-owned promoted-footprint directory preserves the verified prior
    directory identity in upstream_source (matching pre-reconciliation bindings) and prior_value."""
    suite, _market, override = _make_main_marketplace(tmp_path)
    pf_root = suite / "promoted-footprint"
    pf_root.mkdir(parents=True)
    (pf_root / "promoted-footprint.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "a" * 40,
            "source_tree": "b" * 40,
            "source_repo": "ThomasMichon/copilot-extensions",
            "marketplace_dir": "marketplace",
        }),
        encoding="utf-8",
    )
    stale_dir_prior = {"source": {"source": "directory", "path": (pf_root / "marketplace").as_posix()}}
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stale_dir_prior}}),
        encoding="utf-8",
    )

    res = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res["action"] == "updated" and res["changed"] is True
    ledger_doc = json.loads(_user_ledger_path(suite).read_text(encoding="utf-8"))
    entry = next(iter(ledger_doc["entries"].values()))
    assert entry["had_prior"] is True
    assert entry["prior_value"] == stale_dir_prior
    assert entry["upstream_source"] == stale_dir_prior["source"]
    assert entry["upstream_repo"] == "github:thomasmichon/copilot-extensions"

    # Real local_promoted_footprint.py manifest shape (no source_repo in promoted-footprint.json,
    # verified repository provenance in install-source.json source_descriptor) reconciles cleanly!
    _user_ledger_path(suite).unlink(missing_ok=True)
    (pf_root / "promoted-footprint.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "a" * 40,
            "source_tree": "b" * 40,
            "install_source": "install-source.json",
            "marketplace_dir": "marketplace",
        }),
        encoding="utf-8",
    )
    (pf_root / "install-source.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.local-install-source",
            "version": 1,
            "source_commit": "a" * 40,
            "source_tree": "b" * 40,
            "source_descriptor": {
                "kind": "github",
                "canonical": "github:thomasmichon/copilot-extensions",
                "ref": "",
            },
        }),
        encoding="utf-8",
    )
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stale_dir_prior}}),
        encoding="utf-8",
    )
    res_is = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_is["action"] == "updated" and res_is["changed"] is True
    is_entry = next(iter(json.loads(_user_ledger_path(suite).read_text(encoding="utf-8"))["entries"].values()))
    assert is_entry["upstream_repo"] == "github:thomasmichon/copilot-extensions"
    (pf_root / "install-source.json").unlink()

    # Non-GitHub locator fallback preserves case-sensitive paths.
    from agent_worktrees import _promoted_user_settings_guards as guards

    assert guards._canonical_repo("https://git.example.com/Org/RepoA.git") == "https://git.example.com/Org/RepoA"
    assert guards._canonical_repo("https://git.example.com/Org/RepoA") != guards._canonical_repo("https://git.example.com/org/repoa")

    # Managed directory from a fork or lacking source_repo provenance must NOT migrate to official mirror.
    for bad_manifest in (
        {
            "schema": "copilot-extensions.promoted-footprint", "version": 1, "kind": "local-promotion",
            "source_commit": "a" * 40, "source_tree": "b" * 40, "marketplace_dir": "marketplace",
        },
        {
            "schema": "copilot-extensions.promoted-footprint", "version": 1, "kind": "local-promotion",
            "source_commit": "a" * 40, "source_tree": "b" * 40, "source_repo": "Example/fork-repo",
            "marketplace_dir": "marketplace",
        },
    ):
        _user_ledger_path(suite).unlink(missing_ok=True)
        (pf_root / "promoted-footprint.json").write_text(json.dumps(bad_manifest), encoding="utf-8")
        settings_path.write_text(
            json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stale_dir_prior}}),
            encoding="utf-8",
        )
        res_skip = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
        assert res_skip["action"] == "skipped_mismatched_mirror_repo" and res_skip["changed"] is False
        assert json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == stale_dir_prior


def test_manifest_symlink_to_operator_fork_and_oversized_selector_rejected(
    tmp_path: Path,
) -> None:
    """Manifest-declared paths are checked for symlinks/reparse points before lexical comparison,
    and write-time recheck enforces the 32-byte install-footprint selector bound."""
    import os

    suite, _market, override = _make_main_marketplace(tmp_path)
    pf_root = suite / "promoted-footprint"
    pf_root.mkdir(parents=True)
    (pf_root / "promoted-footprint.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "a" * 40,
            "source_tree": "b" * 40,
            "source_repo": "ThomasMichon/copilot-extensions",
            "marketplace_dir": "marketplace",
        }),
        encoding="utf-8",
    )
    # 1. If the old managed path links to an operator's directory fork (even inside suite_root),
    #    neither the fork path nor the link path is treated as Manager-owned.
    operator_fork = suite / "operator-fork"
    operator_fork.mkdir(parents=True)
    link_path = pf_root / "marketplace"
    link_created = False
    try:
        link_path.symlink_to(operator_fork, target_is_directory=True)
        link_created = True
    except OSError:
        if os.name == "nt":
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path), str(operator_fork)],
                capture_output=True, text=True, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            link_created = proc.returncode == 0
    assert link_created, "Could not create directory symlink/junction for test"

    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    fork_entry = {"source": {"source": "directory", "path": operator_fork.as_posix()}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": fork_entry}}),
        encoding="utf-8",
    )
    before = settings_path.read_bytes()
    res_fork = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_fork["action"] == "preserved_operator_edit" and res_fork["changed"] is False
    assert settings_path.read_bytes() == before

    # Removing the link leaves a genuinely missing plain managed path, which still qualifies.
    if os.name == "nt" and not link_path.is_symlink():
        os.rmdir(link_path)
    else:
        link_path.unlink()
    missing_managed = {"source": {"source": "directory", "path": link_path.as_posix()}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": missing_managed}}),
        encoding="utf-8",
    )
    res_missing = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_missing["action"] == "updated" and res_missing["changed"] is True

    # 2. Oversized (>32 bytes) install-footprint ("new" + trailing whitespace) is rejected.
    copilot_oversized = tmp_path / ".copilot-oversized"
    copilot_oversized.mkdir()
    sp_ov = copilot_oversized / "settings.json"
    gh_prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    sp_ov.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": gh_prior}}),
        encoding="utf-8",
    )
    before_ov = sp_ov.read_bytes()
    (suite / "install-footprint").write_text("new" + (" " * 40) + "\n", encoding="utf-8")
    res_ov = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_oversized)
    assert res_ov["action"] == "skipped_non_main_override" and res_ov["changed"] is False
    assert sp_ov.read_bytes() == before_ov


def test_case_variant_container_key_and_concurrent_legacy_to_new_switch_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Case-variant ExtraKnownMarketplaces is preserved before and under settings.json.lock,
    and CLI refresh defaults rollback_capable=False so a concurrent legacy->new flip cannot stamp
    without checking Manager rollback support."""
    suite, _market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"

    # 1. Pre-lock check preserves case-variant container key.
    settings_path.write_text(
        json.dumps({"ExtraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}}}),
        encoding="utf-8",
    )
    before = settings_path.read_bytes()
    res_pre = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_pre["action"] == "preserved_operator_edit" and res_pre["changed"] is False
    assert settings_path.read_bytes() == before
    assert not _user_ledger_path(suite).exists()

    # 2. Under-lock re-read also preserves ExtraKnownMarketplaces introduced concurrently after pre-check.
    settings_path.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    from agent_worktrees import _promoted_user_settings as pus

    orig_read = pus._read_settings_bounded
    calls = {"n": 0}

    def flipping_read(path: Path) -> tuple[str, dict[str, object], bool]:
        if path == settings_path:
            calls["n"] += 1
            if calls["n"] == 2:
                settings_path.write_text(json.dumps({"ExtraKnownMarketplaces": {}}), encoding="utf-8")
        return orig_read(path)

    monkeypatch.setattr(pus, "_read_settings_bounded", flipping_read)
    res_locked = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_locked["action"] == "preserved_operator_edit" and res_locked["changed"] is False
    assert "extraKnownMarketplaces" not in json.loads(settings_path.read_text(encoding="utf-8"))
    monkeypatch.setattr(pus, "_read_settings_bounded", orig_read)

    # 3. CLI concurrent legacy -> new switch: selector reads legacy during CLI precheck, then
    #    switches to new before refresh_managed_overlays resolves; unchecked rollback_capable=False blocks write.
    from agent_worktrees import _promoted_overlay_cli as cli_mod

    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}}}),
        encoding="utf-8",
    )
    before_cli = settings_path.read_bytes()
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite)
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)
    # Simulate CLI observing legacy right before a concurrent migration flips install-footprint to new.
    monkeypatch.setattr(cli_mod, "is_standing_legacy_footprint", lambda _sr: True)

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    pfo.add_parsers(sub)
    args = parser.parse_args([
        "refresh-promoted-overlays", "--json", "--include-user-settings",
        "--no-trust", "--no-anchors", "--no-worktrees",
    ])
    assert pfo.cmd_refresh_promoted_overlays(args) == 1
    out_doc = json.loads(capsys.readouterr().out)
    assert out_doc["ok"] is False
    assert out_doc["user_global_marketplace"]["action"] == "skipped_manager_lacks_rollback_support"
    assert settings_path.read_bytes() == before_cli


def test_multiline_banner_without_trailing_newline_and_missing_prior_dir_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Multi-line comment-only settings without a trailing newline reconcile cleanly, and legacy
    rollback keeps the ledger pending instead of restoring a deleted prior directory path."""
    import shutil

    suite, _market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"

    # 1. Multi-line // banner with NO trailing newline on the final line.
    settings_path.write_text("// header line 1\n// header line 2", encoding="utf-8")
    res_banner = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_banner["action"] == "stamped" and res_banner["changed"] is True
    rendered = settings_path.read_text(encoding="utf-8")
    assert rendered.startswith("// header line 1\n// header line 2\n{")

    # 2. Deleted prior managed directory stays pending_missing_prior_directory on legacy rollback.
    pf_root = suite / "promoted-footprint"
    stale_mp = pf_root / "marketplace"
    stale_mp.mkdir(parents=True)
    (pf_root / "promoted-footprint.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "a" * 40,
            "source_tree": "b" * 40,
            "source_repo": "ThomasMichon/copilot-extensions",
            "marketplace_dir": "marketplace",
        }),
        encoding="utf-8",
    )
    copilot2 = tmp_path / ".copilot-stale"
    copilot2.mkdir()
    sp2 = copilot2 / "settings.json"
    stale_prior = {"source": {"source": "directory", "path": stale_mp.as_posix()}}
    sp2.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stale_prior}}), encoding="utf-8")
    assert sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot2)["changed"] is True
    stamped_bytes = sp2.read_bytes()

    # Delete the old managed directory and switch selector to legacy.
    shutil.rmtree(pf_root)
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    rb_res = sync_user_global_marketplace(None, suite_root=suite, copilot_home=copilot2)
    assert rb_res["action"] == "pending_missing_prior_directory" and rb_res["changed"] is False
    assert "remediation" in rb_res and str(stale_mp.as_posix()) in rb_res["remediation"]
    assert sp2.read_bytes() == stamped_bytes
    assert _user_ledger_path(suite).is_file()

    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite)
    monkeypatch.setenv("COPILOT_HOME", str(copilot2))
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    pfo.add_parsers(sub)
    args = parser.parse_args([
        "refresh-promoted-overlays", "--json", "--include-user-settings",
        "--no-trust", "--no-anchors", "--no-worktrees",
    ])
    assert pfo.cmd_refresh_promoted_overlays(args) == 1
    cli_doc = json.loads(capsys.readouterr().out)
    assert cli_doc["ok"] is False
    assert cli_doc["user_global_marketplace"]["action"] == "pending_missing_prior_directory"
    assert sp2.read_bytes() == stamped_bytes


def test_inplace_cached_reader_replacement_between_scan_and_lock_triggers_rescan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """settings.json.lock never walks installed-plugins directories; both O(1) cache-revision
    changes (config.json) and out-of-band in-place reader replacements skip/revert stamping
    while keeping all directory scans strictly outside settings.json.lock."""
    from collections.abc import Iterator
    from contextlib import contextmanager
    from agent_worktrees import _promoted_user_settings as pus

    suite, _market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    config_path = copilot_home / "config.json"
    gh_prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": gh_prior}}, indent=2) + "\n",
        encoding="utf-8",
    )
    config_path.write_text(json.dumps({"installedPlugins": []}) + "\n", encoding="utf-8")

    ic_dir = copilot_home / "installed-plugins" / "copilot-extensions" / "agent-bridge" / "scripts" / "installation-context"
    ic_dir.mkdir(parents=True)
    py_reader = ic_dir / "_installation_context_deployment.py"
    py_reader.write_text("def _logical_standing_main_source(): pass\n", encoding="utf-8")

    orig_lock = pus._settings_mutation_lock
    orig_scan = pus._incompatible_installed_plugins
    orig_iterdir = Path.iterdir
    in_lock = {"held": False}
    iterdir_under_lock = {"seen": False}
    scan_under_lock = {"seen": False}

    def guarded_iterdir(self: Path) -> Iterator[Path]:
        if in_lock["held"]:
            iterdir_under_lock["seen"] = True
        return orig_iterdir(self)

    def tracking_scan(ch: Path) -> list[str]:
        if in_lock["held"]:
            scan_under_lock["seen"] = True
        return orig_scan(ch)

    # 1. Concurrent plugin install updating config.json + reader between scan and lock:
    #    caught inside settings.json.lock via O(1) cache revision (no iterdir under lock).
    replaced = {"done": False}

    @contextmanager
    def mutating_config_and_reader(sp: Path, *, timeout: float = 5.0) -> Iterator[None]:
        if not replaced["done"]:
            replaced["done"] = True
            py_reader.write_text("# legacy reader without standing main support\n", encoding="utf-8")
            config_path.write_text(json.dumps({"installedPlugins": [{"name": "agent-bridge"}]}) + "\n", encoding="utf-8")
        with orig_lock(sp, timeout=timeout):
            in_lock["held"] = True
            try:
                yield
            finally:
                in_lock["held"] = False

    monkeypatch.setattr(Path, "iterdir", guarded_iterdir)
    monkeypatch.setattr(pus, "_settings_mutation_lock", mutating_config_and_reader)
    monkeypatch.setattr(pus, "_incompatible_installed_plugins", tracking_scan)
    res_cfg = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_cfg["action"] == "skipped_incompatible_installed_plugins"
    assert res_cfg["changed"] is False
    assert res_cfg["incompatible_plugins"] == ["agent-bridge"]
    assert scan_under_lock["seen"] is False
    assert iterdir_under_lock["seen"] is False
    assert json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == gh_prior
    assert not _user_ledger_path(suite).exists()

    # 2. Out-of-band in-place reader replacement WITHOUT touching config.json or marketplace dir:
    #    still performs zero iterdir under settings.json.lock, detects the change outside the lock,
    #    reverts the stamp cleanly, and returns skipped_incompatible_installed_plugins.
    py_reader.write_text("def _logical_standing_main_source(): pass\n", encoding="utf-8")
    replaced["done"] = False

    @contextmanager
    def mutating_reader_only(sp: Path, *, timeout: float = 5.0) -> Iterator[None]:
        if not replaced["done"]:
            replaced["done"] = True
            py_reader.write_text("# legacy reader replaced in place\n", encoding="utf-8")
        with orig_lock(sp, timeout=timeout):
            in_lock["held"] = True
            try:
                yield
            finally:
                in_lock["held"] = False

    monkeypatch.setattr(pus, "_settings_mutation_lock", mutating_reader_only)
    res_inplace = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_inplace["action"] == "skipped_incompatible_installed_plugins"
    assert res_inplace["changed"] is False
    assert res_inplace["incompatible_plugins"] == ["agent-bridge"]
    assert scan_under_lock["seen"] is False
    assert iterdir_under_lock["seen"] is False
    assert json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == gh_prior
    assert not _user_ledger_path(suite).exists()


def test_write_path_holds_shared_mirror_lease_before_settings_lock_and_aborts_on_interrupted_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Write path acquires .main-marketplace.rw.lock shared lease before settings.json.lock,
    holds it through the settings write, blocks while Manager holds the exclusive mirror lock,
    and aborts cleanly if .local-promotion-in-progress.json is present."""
    from collections.abc import Iterator
    from contextlib import contextmanager
    import os
    from agent_worktrees import _promoted_user_settings as pus
    from worktree_manager import main_marketplace as mm

    suite, market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    gh_prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": gh_prior}}, indent=2) + "\n",
        encoding="utf-8",
    )
    before = settings_path.read_bytes()

    # 1. Exclusive Manager mirror lock blocks stamping on the write path.
    lock_path = suite / mm.MAIN_MARKETPLACE_LOCK_NAME
    with mm._exclusive_lock(lock_path, timeout=2.0):
        with pytest.raises(PromotedFootprintOverlayError, match="Timed out waiting for mirror read lease"):
            sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home, lock_timeout=0.1)
    assert settings_path.read_bytes() == before
    assert not _user_ledger_path(suite).exists()

    # 2. Interrupted promotion marker aborts stamping cleanly (both before and under the mirror lease).
    marker = market / mm.IN_PROGRESS_MARKER_NAME
    marker.write_text("{}", encoding="utf-8")
    res_interrupted = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_interrupted["action"] == "skipped_non_main_override"
    assert res_interrupted["changed"] is False
    assert settings_path.read_bytes() == before
    assert not _user_ledger_path(suite).exists()
    os.unlink(marker)

    # 3. Normal write acquires mirror lease BEFORE settings.json.lock and holds it through the write.
    events: list[str] = []
    orig_lease = pus._hold_main_marketplace_read_lease
    orig_lock = pus._settings_mutation_lock
    orig_write = pus._write_settings_bytes_atomic

    @contextmanager
    def traced_lease(mp: Path, *, timeout: float = 5.0) -> Iterator[Path]:
        events.append("mirror_lease_enter")
        with orig_lease(mp, timeout=timeout) as yielded:
            yield yielded
        events.append("mirror_lease_exit")

    @contextmanager
    def traced_lock(sp: Path, *, timeout: float = 5.0) -> Iterator[None]:
        events.append("settings_lock_enter")
        with orig_lock(sp, timeout=timeout):
            yield
        events.append("settings_lock_exit")

    def traced_write(path: Path, data: bytes) -> None:
        events.append("settings_write")
        orig_write(path, data)

    monkeypatch.setattr(pus, "_hold_main_marketplace_read_lease", traced_lease)
    monkeypatch.setattr(pus, "_settings_mutation_lock", traced_lock)
    monkeypatch.setattr(pus, "_write_settings_bytes_atomic", traced_write)
    res_ok = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_ok["action"] == "updated" and res_ok["changed"] is True
    assert events == [
        "mirror_lease_enter",
        "settings_lock_enter",
        "settings_write",
        "settings_lock_exit",
        "mirror_lease_exit",
    ]


def test_older_retained_mirror_with_empty_cache_defers_stamp_under_mirror_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When installed-plugins cache is empty but main-marketplace contains an older plugin reader
    lacking logical-source support, stamping is deferred under the mirror read lease (and outside
    settings.json.lock) until the mirror is updated."""
    from collections.abc import Iterator
    from contextlib import contextmanager
    from agent_worktrees import _promoted_user_settings as pus

    suite, market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    assert not (copilot_home / "installed-plugins").exists()
    settings_path = copilot_home / "settings.json"
    gh_prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": gh_prior}}, indent=2) + "\n",
        encoding="utf-8",
    )
    before = settings_path.read_bytes()

    mirror_ic = market / "plugins" / "agent-bridge" / "scripts" / "installation-context"
    mirror_ic.mkdir(parents=True)
    py_reader = mirror_ic / "_installation_context_deployment.py"
    py_reader.write_text("# pre-logical-source mirror reader\n", encoding="utf-8")

    lease_held = {"active": False}
    checked_under_lease = {"ok": False}
    orig_lease = pus._hold_main_marketplace_read_lease
    orig_mirror_scan = pus._incompatible_mirror_plugins

    @contextmanager
    def tracking_lease(mp: Path, *, timeout: float = 5.0) -> Iterator[Path]:
        with orig_lease(mp, timeout=timeout) as target:
            lease_held["active"] = True
            try:
                yield target
            finally:
                lease_held["active"] = False

    def tracking_mirror_scan(mp: Path) -> list[str]:
        checked_under_lease["ok"] = lease_held["active"]
        return orig_mirror_scan(mp)

    monkeypatch.setattr(pus, "_hold_main_marketplace_read_lease", tracking_lease)
    monkeypatch.setattr(pus, "_incompatible_mirror_plugins", tracking_mirror_scan)
    res_skip = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_skip["action"] == "skipped_incompatible_installed_plugins"
    assert res_skip["changed"] is False
    assert res_skip["incompatible_plugins"] == ["agent-bridge"]
    assert res_skip["incompatible_source"] == "mirror"
    assert "main-marketplace mirror" in res_skip["remediation"]
    assert "copilot plugin update" not in res_skip["remediation"]
    assert checked_under_lease["ok"] is True
    assert settings_path.read_bytes() == before
    assert not (copilot_home / "settings.json.lock").exists()

    # Once the mirror's reader supports the logical-source contract, stamping proceeds.
    py_reader.write_text("def _logical_standing_main_source(): pass\n", encoding="utf-8")
    res_ok = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_ok["action"] == "updated" and res_ok["changed"] is True
    assert Path(
        json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]
    ).resolve() == market.resolve()


def test_mismatched_mirror_source_repo_skips_stamp_while_matching_repo_succeeds(
    tmp_path: Path,
) -> None:
    """When main-marketplace-state.json records a different acquisition repo than the profile's
    upstream registration, reconciliation skips stamping instead of misattributing the mirror."""
    suite, market, override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    gh_prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": gh_prior}}, indent=2) + "\n",
        encoding="utf-8",
    )
    before = settings_path.read_bytes()
    state_path = suite / "main-marketplace-state.json"
    state_path.write_text(
        json.dumps({
            "schema": "copilot-extensions.main-marketplace",
            "version": 1,
            "commit": "a" * 40,
            "tree": "b" * 40,
            "source_repo": "https://github.com/OtherOrg/copilot-extensions.git",
        }),
        encoding="utf-8",
    )
    res_mismatch = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_mismatch["action"] == "skipped_mismatched_mirror_repo"
    assert res_mismatch["changed"] is False
    assert "remediation" in res_mismatch and "--include-user-settings" in res_mismatch["remediation"]
    assert settings_path.read_bytes() == before
    assert not _user_ledger_path(suite).exists()
    assert not (copilot_home / "settings.json.lock").exists()

    # Missing source_repo or absent main-marketplace-state.json ALSO defers user stamping
    # without creating settings.json.lock so a retained fork mirror cannot be misattributed.
    state_path.write_text(
        json.dumps({
            "schema": "copilot-extensions.main-marketplace",
            "version": 1,
            "commit": "a" * 40,
            "tree": "b" * 40,
        }),
        encoding="utf-8",
    )
    res_no_repo = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_no_repo["action"] == "skipped_mismatched_mirror_repo"
    assert res_no_repo["changed"] is False
    assert settings_path.read_bytes() == before
    assert not (copilot_home / "settings.json.lock").exists()

    state_path.unlink()
    res_no_state = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_no_state["action"] == "skipped_mismatched_mirror_repo"
    assert res_no_state["changed"] is False
    assert settings_path.read_bytes() == before
    assert not (copilot_home / "settings.json.lock").exists()

    # Once mirror state matches the profile's upstream repository, stamping proceeds cleanly.
    state_path.write_text(
        json.dumps({
            "schema": "copilot-extensions.main-marketplace",
            "version": 1,
            "commit": "a" * 40,
            "tree": "b" * 40,
            "source_repo": "https://github.com/ThomasMichon/copilot-extensions.git",
        }),
        encoding="utf-8",
    )
    res_ok = sync_user_global_marketplace(override, suite_root=suite, copilot_home=copilot_home)
    assert res_ok["action"] == "updated" and res_ok["changed"] is True
    assert Path(
        json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]
    ).resolve() == market.resolve()


def test_cli_surfaces_mismatched_mirror_repo_deferral_without_blocking_checkout_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI surfaces skipped_mismatched_mirror_repo as a deferral warning with guidance, while
    checkout overlay refresh remains independent and succeeds."""
    suite, _market, _override = _make_main_marketplace(tmp_path)
    copilot_home = tmp_path / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    gh_prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": gh_prior}}, indent=2) + "\n",
        encoding="utf-8",
    )
    (suite / "main-marketplace-state.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.main-marketplace",
            "version": 1,
            "commit": "a" * 40,
            "tree": "b" * 40,
            "source_repo": "https://github.com/OtherOrg/copilot-extensions.git",
        }),
        encoding="utf-8",
    )
    # Seed a rollback-capable Manager slot so --include-user-settings runs user reconciliation.
    wm_root = suite / "apps" / "worktree-manager"
    desc_rel = (
        "Lib/site-packages/worktree_manager/data/user-marketplace-rollback-v1.json"
        if sys.platform == "win32"
        else "lib/python3.12/site-packages/worktree_manager/data/user-marketplace-rollback-v1.json"
    )
    desc = wm_root / "versions" / "1.0.0" / ".venv" / desc_rel
    desc.parent.mkdir(parents=True)
    desc.write_text(
        json.dumps({
            "contract": "worktree-manager.user-marketplace-rollback",
            "version": 1,
            "capabilities": ["promoted-user-marketplace-rollback"],
        }),
        encoding="utf-8",
    )
    (wm_root / "current-version").write_text("1.0.0\n", encoding="utf-8")

    # Seed one registered checkout so we prove checkout refresh succeeds independently.
    checkout = tmp_path / "repo-anchor"
    checkout.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "-q", str(checkout)],
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    from agent_worktrees import manager_launch_cli

    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite)
    monkeypatch.setattr(pfo, "_collect_managed_checkouts", lambda **_kw: ([checkout], []))
    monkeypatch.setattr(manager_launch_cli, "_worktree_manager_root", lambda: wm_root)
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    pfo.add_parsers(sub)
    args = parser.parse_args(["refresh-promoted-overlays", "--include-user-settings", "--no-trust"])
    assert pfo.cmd_refresh_promoted_overlays(args) == 0
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "deferred (mirror repository mismatch)" in combined
    assert "--include-user-settings" in combined
    assert (checkout / ".github" / "copilot" / "settings.local.json").is_file()
    assert json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == gh_prior




