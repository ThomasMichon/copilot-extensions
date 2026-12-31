import argparse
from dataclasses import replace
import json
import os
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest

from plugin_resolve import PromotedMarketplaceOverride, PromotedOverrideError, resolve_repo_plugins

from agent_worktrees import config, knowledge_overlay, knowledge_overlay_refresh, knowledge_plugins
from agent_worktrees import local_cache_refresh, resolve_launch_cli, state_root, tracking, worktree_trust
from agent_worktrees import local_marketplace_redirects as redirect
from agent_worktrees import promoted_footprint_overlay as overlay
from agent_worktrees import promoted_footprint_ledger as ledger


LOCAL_ID = "example-suite-local"
REPO = "example-org/example-suite"
SETTINGS = Path(".github", "copilot", "settings.json")
LOCAL = SETTINGS.with_name("settings.local.json")


def _write(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _read(path: Path) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))


def _directory(root: Path, *, native: bool = False, name: str = "suite") -> Path:
    manifest = root / (".github/plugin" if native else ".claude-plugin") / "marketplace.json"
    _write(manifest, {
        "name": name, "plugins": [{"name": "tool", "source": "./plugins/tool"}],
    })
    return root


def _drop_in(root: Path, directory: Path, **changes: object) -> Path:
    drop_in = root / redirect.REGISTRY_DIR / f"{LOCAL_ID}.json"
    _write(drop_in, {
        "schemaVersion": 1, "id": LOCAL_ID, "path": str(directory),
        "owner": {"installer": "example-installer", "suiteId": "example-suite"},
        "updatedAt": "2026-01-01T00:00:00.000Z",
        **changes,
    })
    return drop_in


def _policy(checkout: Path, **options: object) -> None:
    # JSON documents are also YAML. The tests exercise the real policy reader.
    _write(checkout / redirect.POLICY_REL, {"schema_version": 1, "redirects": [{
        "id": LOCAL_ID, "match": {"source": "github", "repo": REPO},
        "target": {"local_source_id": LOCAL_ID},
        **options,
    }]})


def _remote(repo: str = REPO, **pins: str) -> dict[str, Any]:
    return {"source": {"source": "github", "repo": repo, **pins}}


@pytest.fixture
def suite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "suite"
    monkeypatch.setattr(overlay, "default_suite_root", lambda: root)
    from agent_worktrees import agent_policy

    monkeypatch.setattr(agent_policy, "require", lambda checkout: None)
    return root


def _sync(checkout: Path) -> dict[str, Any]:
    return overlay.sync_checkout_overlay(checkout, override=None, ensure_trust=False)


def _link(path: Path, target: Path, *, directory: bool) -> None:
    try:
        path.symlink_to(target, target_is_directory=directory)
    except OSError:
        if os.name == "nt" and directory:
            subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(path), str(target)],
                check=True, capture_output=True, timeout=10,
            )
        else:
            pytest.skip("File symlinks are not available")


def test_drop_in_resolves_version_blind_path_and_preserves_additive_fields(tmp_path: Path, suite: Path) -> None:
    generation = _directory(tmp_path / "generation")
    active = tmp_path / "active"
    _link(active, generation, directory=True)
    drop_in = _drop_in(suite, active, additive={"value": True})
    before = drop_in.read_bytes()

    result = redirect.load_local_marketplace(suite, LOCAL_ID)
    assert result.directory == generation.resolve()
    assert result.metadata["additive"] == {"value": True}
    assert drop_in.read_bytes() == before


@pytest.mark.parametrize(("changes", "message"), [
    ({"id": "other-id"}, "filename stem"),
    ({"schemaVersion": 2}, "schemaVersion"),
    ({"path": "relative"}, "absolute"),
])
def test_rejects_invalid_drop_in(
    tmp_path: Path, suite: Path, changes: dict[str, object], message: str,
) -> None:
    _drop_in(suite, _directory(tmp_path / "generation"), **changes)
    with pytest.raises(redirect.MarketplaceRedirectError, match=message):
        redirect.load_local_marketplace(suite, LOCAL_ID)


def test_rejects_missing_marketplace_manifest(tmp_path: Path, suite: Path) -> None:
    target = tmp_path / "empty"
    target.mkdir()
    _drop_in(suite, target)
    with pytest.raises(redirect.MarketplaceRedirectError, match="marketplace.json"):
        redirect.load_local_marketplace(suite, LOCAL_ID)


def test_redirect_accepts_native_only_marketplace(tmp_path: Path, suite: Path) -> None:
    checkout = tmp_path / "checkout"
    directory = _directory(tmp_path / "native", native=True)
    _drop_in(suite, directory)
    _write(checkout / SETTINGS, {"extraKnownMarketplaces": {"suite": _remote()}})
    _policy(checkout, on_missing="fail")

    assert _sync(checkout)["action"] == "stamped"
    assert _read(checkout / LOCAL)["extraKnownMarketplaces"]["suite"] == {
        "source": {"source": "directory", "path": str(directory.resolve())},
    }


@pytest.mark.parametrize("linked_entry", ["registry", "drop-in"])
def test_rejects_linked_registry_entries(tmp_path: Path, suite: Path, linked_entry: str) -> None:
    other = tmp_path / "other"
    target = _directory(tmp_path / "generation")
    source = _drop_in(other, target)
    suite.mkdir()
    registry = suite / redirect.REGISTRY_DIR
    if linked_entry == "registry":
        _link(registry, source.parent, directory=True)
    else:
        registry.mkdir()
        _link(registry / source.name, source, directory=False)
    with pytest.raises(redirect.MarketplaceRedirectError, match="ordinary filesystem entry"):
        redirect.load_local_marketplace(suite, LOCAL_ID)


@pytest.mark.parametrize("location", [".copilot", "checkout"])
def test_rejects_registry_inside_copilot_state_or_git_checkout(tmp_path: Path, location: str) -> None:
    root = Path.home() / location if location == ".copilot" else tmp_path / location
    if location == "checkout":
        (root / ".git").mkdir(parents=True)
    _drop_in(root / "state", _directory(tmp_path / "generation"))
    with pytest.raises(redirect.MarketplaceRedirectError, match="outside Copilot state and Git checkouts"):
        redirect.load_local_marketplace(root / "state", LOCAL_ID)


def test_rewrites_multiple_unpinned_aliases_and_preserves_legacy_ledger(tmp_path: Path, suite: Path) -> None:
    checkout = tmp_path / "repo"
    _write(checkout / SETTINGS, {"extraKnownMarketplaces": {
        "one": _remote(REPO.upper()), "two": _remote(),
        "pinned-ref": _remote(ref="branch"), "pinned-sha": _remote(sha="1234"),
        "other": _remote("example-org/other-suite"),
    }})
    _policy(checkout)
    directory = _directory(tmp_path / "generation")
    _drop_in(suite, directory)
    legacy_entry = {"marketplace": "copilot-extensions", "value": {"source": {"source": "directory", "path": "/other"}}}
    legacy_key = ledger._normalize_key(tmp_path / "other-repo" / LOCAL)
    _write(ledger.ledger_path(suite), {
        "schema": ledger.LEDGER_SCHEMA, "version": 1, "entries": {legacy_key: legacy_entry},
    })

    assert _sync(checkout)["action"] == "stamped"
    expected = {"source": {"source": "directory", "path": str(directory.resolve()), "manifestName": "suite"}}
    assert _read(checkout / LOCAL) == {"extraKnownMarketplaces": {"one": expected, "two": expected}}
    assert _sync(checkout)["action"] == "unchanged"
    entries = _read(ledger.ledger_path(suite))["entries"]
    assert entries[legacy_key] == legacy_entry
    assert set(ledger.redirect_records(entries, ledger.redirect_key_prefix(checkout / LOCAL))) == {"one", "two"}


@pytest.mark.parametrize("paired", [False, True])
def test_redirect_resolves_plugins_at_alias_with_a_different_catalog_name(
    tmp_path: Path, suite: Path, paired: bool,
) -> None:
    directory = _directory(tmp_path / "catalog", name="other-catalog")
    plugin = directory / "plugins" / "tool"
    _write(plugin / "plugin.json", {"name": "tool"})
    _drop_in(suite, directory)
    knowledge = tmp_path / "knowledge"
    _write(knowledge / SETTINGS, {
        "extraKnownMarketplaces": {"suite": _remote()}, "enabledPlugins": {"tool@suite": True},
    })
    _policy(knowledge)

    if paired:
        checkout = tmp_path / "harness"
        checkout.mkdir()
        knowledge_plugins.compose(checkout, knowledge)
    else:
        checkout = knowledge
        assert _sync(checkout)["action"] == "stamped"

    resolved = resolve_repo_plugins(checkout)
    assert resolved.resolved == {"tool@suite": plugin.resolve()}
    assert resolved.unresolved == []


@pytest.mark.parametrize("change", ["removed-exclude", "negation", "tracked"])
def test_unchanged_redirect_revalidates_its_git_protection(tmp_path: Path, suite: Path, change: str) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "--quiet", str(checkout)], check=True, timeout=10)
    _write(checkout / SETTINGS, {"extraKnownMarketplaces": {"suite": _remote()}})
    _policy(checkout)
    _drop_in(suite, _directory(tmp_path / "generation"))
    assert _sync(checkout)["action"] == "stamped"
    before = (checkout / LOCAL).read_bytes()
    ignore = ["git", "-C", str(checkout), "check-ignore", "--quiet", LOCAL.as_posix()]
    if change == "tracked":
        subprocess.run(["git", "-C", str(checkout), "add", "-f", "--", LOCAL.as_posix()], check=True, timeout=10)
        with pytest.raises(overlay.PromotedFootprintOverlayError, match="modify tracked"):
            _sync(checkout)
    elif change == "negation":
        (checkout / ".gitignore").write_text(f"!/{LOCAL.as_posix()}\n", encoding="utf-8")
        with pytest.raises(overlay.PromotedFootprintOverlayError, match="remains unignored"):
            _sync(checkout)
    else:
        (checkout / ".git" / "info" / "exclude").unlink()
        assert subprocess.run(ignore, check=False, timeout=10).returncode == 1
        assert _sync(checkout)["action"] == "unchanged"
        subprocess.run(ignore, check=True, timeout=10)
    assert (checkout / LOCAL).read_bytes() == before


def test_unchanged_redirect_sweep_reads_ledger_once(
    tmp_path: Path, suite: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _drop_in(suite, _directory(tmp_path / "generation"))
    checkouts = [tmp_path / f"checkout-{index}" for index in range(5)]
    for checkout in checkouts:
        _write(checkout / SETTINGS, {"extraKnownMarketplaces": {"suite": _remote()}})
        _policy(checkout)
        assert _sync(checkout)["action"] == "stamped"

    reads = 0
    load = ledger._load_ledger_unlocked

    def count_reads(path: Path) -> dict[str, dict[str, Any]]:
        nonlocal reads
        reads += 1
        return load(path)

    monkeypatch.setattr(ledger, "_load_ledger_unlocked", count_reads)
    monkeypatch.setattr(overlay, "_load_ledger_unlocked", count_reads)
    report = overlay.refresh_managed_overlays(checkouts=checkouts, ensure_trust=False, env={})

    assert report["errors"] == []
    assert [item["action"] for item in report["results"]] == ["unchanged"] * len(checkouts)
    assert reads == 1

    operator = {"extraKnownMarketplaces": {"suite": {"source": {"source": "directory", "path": "./operator"}}}}
    _write(checkouts[0] / LOCAL, operator)
    reads = 0
    report = overlay.refresh_managed_overlays(checkouts=checkouts, ensure_trust=False, env={})

    assert report["errors"] == []
    assert report["results"][0]["action"] == "retired"
    assert _read(checkouts[0] / LOCAL) == operator
    assert reads > 1


def test_direct_promoted_sync_reuses_index_and_revalidates_before_writes(
    tmp_path: Path, suite: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "--quiet", str(checkout)], check=True, timeout=10)
    directory = _directory(tmp_path / "marketplace")
    override = PromotedMarketplaceOverride(directory, directory, directory, "a" * 40, None, {})
    assert overlay.sync_checkout_overlay(checkout, override=override, ensure_trust=False)["action"] == "stamped"

    reads = 0
    load = ledger._load_ledger_unlocked

    def count_reads(path: Path) -> dict[str, dict[str, Any]]:
        nonlocal reads
        reads += 1
        return load(path)

    monkeypatch.setattr(ledger, "_load_ledger_unlocked", count_reads)
    monkeypatch.setattr(overlay, "_load_ledger_unlocked", count_reads)
    result = overlay.sync_checkout_overlay(checkout, override=override, ensure_trust=False)
    assert (result["action"], result["changed"], reads) == ("unchanged", False, 1)

    reads = 0
    override = replace(override, source_commit="b" * 40)
    overlay.sync_checkout_overlay(checkout, override=override, ensure_trust=False)
    assert reads >= 2
    recorded = _read(ledger.ledger_path(suite))["entries"][ledger._normalize_key(checkout / LOCAL)]
    assert recorded["source_commit"] == override.source_commit


@pytest.mark.parametrize("definition", [None, _remote("example-org/other"), _remote(ref="dev"), _remote(sha="1234")])
def test_does_not_create_settings_for_unmatched_checkouts(
    tmp_path: Path, suite: Path, definition: dict[str, Any] | None,
) -> None:
    checkout = tmp_path / "repo"
    if definition:
        _write(checkout / SETTINGS, {"extraKnownMarketplaces": {"suite": definition}})
    _policy(checkout, on_missing="fail")
    assert _sync(checkout)["action"] == "no-op"
    assert not (checkout / LOCAL).exists()
    assert not ledger.ledger_path(suite).exists()


def test_missing_source_and_policy_removal_retire_only_exact_owned_values(tmp_path: Path, suite: Path) -> None:
    checkout = tmp_path / "repo"
    _write(checkout / SETTINGS, {"extraKnownMarketplaces": {"one": _remote(), "two": _remote()}})
    _policy(checkout)
    drop_in = _drop_in(suite, _directory(tmp_path / "generation"))
    _sync(checkout)
    drop_in.unlink()

    summary = _sync(checkout)
    assert summary["action"] == "retired"
    assert {item["code"] for item in summary["redirect_diagnostics"]} == {"missing_local_source"}
    assert not (checkout / LOCAL).exists()

    _drop_in(suite, tmp_path / "generation")
    _sync(checkout)
    operator = {"source": {"source": "url", "url": "https://example.com/marketplace.json"}}
    document = _read(checkout / LOCAL)
    document["extraKnownMarketplaces"]["one"] = operator
    document["enabledPlugins"] = {"keep@one": False}
    _write(checkout / LOCAL, document)
    assert _sync(checkout)["action"] == "unchanged"
    (checkout / redirect.POLICY_REL).unlink()
    assert _sync(checkout)["action"] == "retired"
    assert _read(checkout / LOCAL) == {
        "extraKnownMarketplaces": {"one": operator}, "enabledPlugins": {"keep@one": False},
    }


def test_does_not_claim_unowned_value_even_when_it_matches_target(tmp_path: Path, suite: Path) -> None:
    checkout = tmp_path / "repo"
    directory = _directory(tmp_path / "generation")
    drop_in = _drop_in(suite, directory)
    _write(checkout / SETTINGS, {"extraKnownMarketplaces": {"suite": _remote()}})
    operator = {"extraKnownMarketplaces": {"suite": {
        "source": {"source": "directory", "path": str(directory.resolve())},
    }}}
    _write(checkout / LOCAL, operator)
    _policy(checkout)
    assert _sync(checkout)["changed"] is False
    assert not ledger.ledger_path(suite).exists()
    drop_in.unlink()
    assert _sync(checkout)["changed"] is False
    assert _read(checkout / LOCAL) == operator


def test_redirect_takes_over_exact_retiring_promoted_receipt(tmp_path: Path, suite: Path) -> None:
    checkout = tmp_path / "repo"
    alias = "copilot-extensions"
    _write(checkout / SETTINGS, {"extraKnownMarketplaces": {alias: _remote()}})
    _policy(checkout)
    directory = _directory(tmp_path / "generation", name=alias)
    _drop_in(suite, directory)
    promoted = {"source": {"source": "directory", "path": str(directory.resolve())}}
    _write(checkout / LOCAL, {"extraKnownMarketplaces": {alias: promoted}})
    key = ledger._normalize_key(checkout / LOCAL)
    _write(ledger.ledger_path(suite), {
        "schema": ledger.LEDGER_SCHEMA, "version": 1,
        "entries": {key: {"marketplace": alias, "value": promoted}},
    })
    _sync(checkout)
    assert _read(checkout / LOCAL)["extraKnownMarketplaces"][alias] == promoted
    assert key not in _read(ledger.ledger_path(suite))["entries"]
    (checkout / redirect.POLICY_REL).unlink()
    assert _sync(checkout)["action"] == "retired"
    assert not (checkout / LOCAL).exists()


def test_fail_policy_aborts_all_writes_and_reports_structured_diagnostic(tmp_path: Path, suite: Path) -> None:
    checkout = tmp_path / "repo"
    _write(checkout / SETTINGS, {"extraKnownMarketplaces": {"suite": _remote(), "peer": _remote("example-org/peer")}})
    _policy(checkout, on_missing="fail")
    drop_in = _drop_in(suite, _directory(tmp_path / "generation"))
    _sync(checkout)
    before = (checkout / LOCAL).read_bytes()
    ledger_before = ledger.ledger_path(suite).read_bytes()
    drop_in.unlink()
    policy_path = checkout / redirect.POLICY_REL
    policy = _read(policy_path)
    policy["redirects"].append({
        "id": "peer", "match": {"source": "github", "repo": "example-org/peer"},
        "target": {"local_source_id": "peer"},
    })
    _write(policy_path, policy)

    report = overlay.refresh_managed_overlays(checkouts=[checkout], ensure_trust=False, env={})
    assert len(report["errors"]) == 1
    result, = report["results"]
    assert result["action"] == "error"
    assert result["changed"] is False
    assert result["redirect_diagnostics"][1] == {
        "code": "missing_local_source", "message": f"Local source {LOCAL_ID!r} is not registered",
        "redirect_id": LOCAL_ID, "local_source_id": LOCAL_ID, "alias": "suite", "on_missing": "fail",
    }
    assert (checkout / LOCAL).read_bytes() == before
    assert ledger.ledger_path(suite).read_bytes() == ledger_before


def test_paired_composition_filters_redirect_and_retires_previous_personal_receipts(
    tmp_path: Path, suite: Path,
) -> None:
    harness, knowledge = tmp_path / "harness", tmp_path / "knowledge"
    harness.mkdir()
    _write(knowledge / SETTINGS, {
        "extraKnownMarketplaces": {"suite": _remote(), "other": _remote("example-org/other")},
        "enabledPlugins": {"tool@suite": True, "disabled@suite": False, "keep@other": True},
    })
    assert knowledge_plugins.compose(harness, knowledge, pair_id="pair")["enabled_plugins"] == ["keep@other", "tool@suite"]

    _policy(knowledge, compose_to_paired_harness=False)
    directory = _directory(tmp_path / "generation")
    _drop_in(suite, directory)
    _sync(knowledge)
    summary = knowledge_plugins.compose(harness, knowledge, pair_id="pair")
    assert summary["excluded_marketplaces"] == ["suite"]
    assert summary["excluded_enabled_plugins"] == ["disabled@suite", "tool@suite"]
    actual = _read(harness / LOCAL)
    assert actual["extraKnownMarketplaces"] == {"other": _remote("example-org/other")}
    assert actual["enabledPlugins"] == {"keep@other": True}
    assert actual["_agentWorktreesKnowledgePluginOverlay"]["marketplaces"] == actual["extraKnownMarketplaces"]
    assert actual["_agentWorktreesKnowledgePluginOverlay"]["enabledPlugins"] == actual["enabledPlugins"]

    _policy(knowledge)
    summary = knowledge_plugins.compose(harness, knowledge, pair_id="pair")
    assert summary["excluded_marketplaces"] == []
    assert _read(harness / LOCAL)["extraKnownMarketplaces"]["suite"] == {
        "source": {"source": "directory", "path": str(directory.resolve())},
    }
    assert "tool@suite" in summary["enabled_plugins"]


def test_paired_default_uses_local_checkout_only_and_falls_back_to_remote(tmp_path: Path, suite: Path) -> None:
    harness, knowledge = tmp_path / "harness", tmp_path / "knowledge"
    harness.mkdir()
    subprocess.run(["git", "init", "--quiet", str(harness)], check=True, timeout=10)
    _write(harness / SETTINGS, {"extraKnownMarketplaces": {"suite": _remote()}})
    _write(knowledge / SETTINGS, {
        "extraKnownMarketplaces": {"suite": _remote()},
        "enabledPlugins": {"tool@suite": True},
    })
    _policy(knowledge)
    directory = _directory(tmp_path / "generation")
    drop_in = _drop_in(suite, directory)
    original = (harness / SETTINGS).read_bytes()

    knowledge_plugins.compose(harness, knowledge)
    assert not (knowledge / LOCAL).exists()
    assert (harness / SETTINGS).read_bytes() == original
    subprocess.run(["git", "-C", str(harness), "check-ignore", "--quiet", LOCAL.as_posix()], check=True, timeout=10)
    value = {"source": {"source": "directory", "path": str(directory.resolve())}}
    assert _read(harness / LOCAL)["extraKnownMarketplaces"] == {"suite": value}
    assert _read(harness / LOCAL)["enabledPlugins"] == {"tool@suite": True}

    drop_in.unlink()
    summary = knowledge_plugins.compose(harness, knowledge)
    assert summary["redirect_diagnostics"][0]["code"] == "missing_local_source"
    # The committed harness already supplies the remote. No local override is needed.
    assert _read(harness / LOCAL)["extraKnownMarketplaces"] == {}
    assert _read(harness / LOCAL)["enabledPlugins"] == {"tool@suite": True}


def test_paired_missing_required_source_does_not_mutate_settings(tmp_path: Path, suite: Path) -> None:
    harness, knowledge = tmp_path / "harness", tmp_path / "knowledge"
    harness.mkdir()
    _write(knowledge / SETTINGS, {
        "extraKnownMarketplaces": {"suite": _remote()}, "enabledPlugins": {"tool@suite": True},
    })
    directory = _directory(tmp_path / "generation")
    drop_in = _drop_in(suite, directory)
    _policy(knowledge, on_missing="fail")
    knowledge_plugins.compose(harness, knowledge)
    before = (harness / LOCAL).read_bytes()
    drop_in.unlink()
    with pytest.raises(knowledge_plugins.KnowledgeRedirectError) as failure:
        knowledge_plugins.compose(harness, knowledge)
    assert failure.value.redirect_diagnostics[0]["code"] == "missing_local_source"
    assert (harness / LOCAL).read_bytes() == before

    _policy(knowledge)
    knowledge_plugins.compose(harness, knowledge)
    assert _read(harness / LOCAL)["extraKnownMarketplaces"] == {"suite": _remote()}


@pytest.mark.parametrize("hand_edited", [False, True])
def test_paired_composition_keeps_operator_directory_with_missing_required_source(
    tmp_path: Path, suite: Path, hand_edited: bool,
) -> None:
    harness, knowledge = tmp_path / "harness", tmp_path / "knowledge"
    harness.mkdir()
    _write(knowledge / SETTINGS, {
        "extraKnownMarketplaces": {"suite": _remote()}, "enabledPlugins": {"tool@suite": True},
    })
    _policy(knowledge, on_missing="fail")
    if hand_edited:
        drop_in = _drop_in(suite, _directory(tmp_path / "generation"))
        assert _sync(knowledge)["action"] == "stamped"
        drop_in.unlink()
    operator = _directory(knowledge / "operator")
    _write(knowledge / LOCAL, {"extraKnownMarketplaces": {
        "suite": {"source": {"source": "directory", "path": "./operator"}},
    }})

    summary = knowledge_plugins.compose(harness, knowledge)
    assert summary["redirect_diagnostics"] == []
    assert _read(harness / LOCAL)["extraKnownMarketplaces"]["suite"] == {
        "source": {"source": "directory", "path": operator.resolve().as_posix()},
    }
    assert _read(harness / LOCAL)["enabledPlugins"] == {"tool@suite": True}


def test_paired_composition_preserves_harness_when_knowledge_local_settings_is_directory(
    tmp_path: Path,
) -> None:
    harness, knowledge = tmp_path / "harness", tmp_path / "knowledge"
    harness.mkdir()
    _write(knowledge / LOCAL, {"extraKnownMarketplaces": {"suite": _remote()}})
    knowledge_plugins.compose(harness, knowledge)
    before = (harness / LOCAL).read_bytes()
    (knowledge / LOCAL).unlink()
    (knowledge / LOCAL).mkdir()

    with pytest.raises(knowledge_plugins.KnowledgePluginError, match="cannot read knowledge source settings"):
        knowledge_plugins.compose(harness, knowledge)
    assert (harness / LOCAL).read_bytes() == before


@pytest.mark.parametrize("retirement", ["remove-policy", "pin-declaration", "disable-composition"])
def test_paired_retirement_refuses_tracked_settings(
    tmp_path: Path, suite: Path, retirement: str,
) -> None:
    harness, knowledge = tmp_path / "harness", tmp_path / "knowledge"
    harness.mkdir()
    subprocess.run(["git", "init", "--quiet", str(harness)], check=True, timeout=10)
    _write(knowledge / SETTINGS, {"extraKnownMarketplaces": {"suite": _remote()}})
    _policy(knowledge)
    _drop_in(suite, _directory(tmp_path / "generation"))
    knowledge_plugins.compose(harness, knowledge)
    before = (harness / LOCAL).read_bytes()
    subprocess.run(
        ["git", "-C", str(harness), "add", "-f", "--", LOCAL.as_posix()],
        check=True, timeout=10,
    )
    if retirement == "remove-policy":
        (knowledge / redirect.POLICY_REL).unlink()
    if retirement == "pin-declaration":
        _write(knowledge / SETTINGS, {"extraKnownMarketplaces": {"suite": _remote(ref="stable")}})

    with pytest.raises(knowledge_plugins.KnowledgePluginError, match="must be untracked"):
        if retirement == "disable-composition":
            knowledge_overlay.retire_composed_locked(harness / LOCAL)
        else:
            knowledge_plugins.compose(harness, knowledge)
    assert (harness / LOCAL).read_bytes() == before


def test_paired_opt_out_excludes_operator_directory_at_portable_alias(tmp_path: Path) -> None:
    harness, knowledge = tmp_path / "harness", tmp_path / "knowledge"
    harness.mkdir()
    _write(knowledge / SETTINGS, {
        "extraKnownMarketplaces": {"suite": _remote()}, "enabledPlugins": {"tool@suite": True},
    })
    operator = _directory(knowledge / "operator")
    _write(knowledge / LOCAL, {"extraKnownMarketplaces": {
        "suite": {"source": {"source": "directory", "path": str(operator)}},
    }})
    _policy(knowledge, compose_to_paired_harness=False, on_missing="fail")

    summary = knowledge_plugins.compose(harness, knowledge)
    assert summary["excluded_marketplaces"] == ["suite"]
    assert summary["excluded_enabled_plugins"] == ["tool@suite"]
    settings = _read(harness / LOCAL)
    assert "suite" not in settings.get("extraKnownMarketplaces", {})
    assert "tool@suite" not in settings.get("enabledPlugins", {})


@pytest.mark.parametrize("tracked", [False, True])
def test_paired_operator_directory_requires_untracked_ignored_settings(tmp_path: Path, tracked: bool) -> None:
    harness, knowledge = tmp_path / "harness", tmp_path / "knowledge"
    harness.mkdir()
    subprocess.run(["git", "init", "--quiet", str(harness)], check=True, timeout=10)
    _write(knowledge / SETTINGS, {"extraKnownMarketplaces": {"suite": _remote()}})
    _policy(knowledge)
    directory = _directory(knowledge / "operator")
    _write(knowledge / LOCAL, {"extraKnownMarketplaces": {
        "suite": {"source": {"source": "directory", "path": "./operator"}},
    }})
    _write(harness / LOCAL, {"enabledPlugins": {"keep@other": True}})
    before = (harness / LOCAL).read_bytes()
    if tracked:
        subprocess.run(["git", "-C", str(harness), "add", "-f", "--", LOCAL.as_posix()], check=True, timeout=10)
        with pytest.raises(knowledge_plugins.KnowledgePluginError, match="must be untracked"):
            knowledge_plugins.compose(harness, knowledge)
        assert (harness / LOCAL).read_bytes() == before
    else:
        ignore = ["git", "-C", str(harness), "check-ignore", "--quiet", LOCAL.as_posix()]
        assert subprocess.run(ignore, check=False, timeout=10).returncode == 1
        knowledge_plugins.compose(harness, knowledge)
        subprocess.run(ignore, check=True, timeout=10)
        settings = _read(harness / LOCAL)
        assert settings["extraKnownMarketplaces"]["suite"]["source"]["path"] == directory.resolve().as_posix()
        assert settings["enabledPlugins"] == {"keep@other": True}


@pytest.mark.parametrize("change", ["removed-exclude", "negation", "tracked"])
def test_unchanged_paired_projection_rechecks_git_protection(
    tmp_path: Path, suite: Path, change: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, knowledge = tmp_path / "harness", tmp_path / "knowledge"
    harness.mkdir()
    subprocess.run(["git", "init", "--quiet", str(harness)], check=True, timeout=10)
    _write(knowledge / SETTINGS, {"extraKnownMarketplaces": {"suite": _remote()}})
    _policy(knowledge)
    _drop_in(suite, _directory(tmp_path / "catalog"))
    calls: list[str] = []
    run = subprocess.run

    def count_git(args: Any, *pos: Any, **kw: Any) -> Any:
        if isinstance(args, (list, tuple)) and args and Path(args[0]).stem.lower() == "git":
            calls.append(args[3] if args[1:3] == ["-C", str(harness)] else str(args))
        return run(args, *pos, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", count_git)
        assert knowledge_plugins.compose(harness, knowledge)["changed"] is True
        assert calls == ["rev-parse", "ls-files", "check-ignore", "check-ignore"]
        calls.clear()
        assert knowledge_plugins.compose(harness, knowledge)["changed"] is False
        assert calls == []

    before = (harness / LOCAL).read_bytes()
    ignore = ["git", "-C", str(harness), "check-ignore", "--quiet", LOCAL.as_posix()]
    if change == "tracked":
        subprocess.run(["git", "-C", str(harness), "add", "-f", "--", LOCAL.as_posix()], check=True, timeout=10)
        with pytest.raises(knowledge_plugins.KnowledgePluginError, match="must be untracked"):
            knowledge_plugins.compose(harness, knowledge)
    elif change == "negation":
        (harness / ".gitignore").write_text(f"!/{LOCAL.as_posix()}\n", encoding="utf-8")
        with pytest.raises(knowledge_plugins.KnowledgePluginError, match="must be ignored"):
            knowledge_plugins.compose(harness, knowledge)
    else:
        (harness / ".git" / "info" / "exclude").unlink()
        assert subprocess.run(ignore, check=False, timeout=10).returncode == 1
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "run", count_git)
            assert knowledge_plugins.compose(harness, knowledge)["changed"] is False
            assert calls == ["rev-parse", "ls-files", "check-ignore", "check-ignore"]
            calls.clear()
            assert knowledge_plugins.compose(harness, knowledge)["changed"] is False
            assert calls == []
        subprocess.run(ignore, check=True, timeout=10)
    assert (harness / LOCAL).read_bytes() == before


def _write_malformed_ledger(suite: Path) -> None:
    path = ledger.ledger_path(suite)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{", encoding="utf-8")


@pytest.mark.parametrize(("paired", "required", "fault"), [
    (False, True, "source"), (True, True, "source"), (False, False, "source"),
    (False, True, "ledger"), (True, True, "ledger"), (False, False, "ledger"),
    (True, True, "promoted"),
])
def test_required_redirect_controls_existing_worktree_launch(
    tmp_path: Path, suite: Path, monkeypatch: pytest.MonkeyPatch, paired: bool, required: bool, fault: str,
) -> None:
    checkout = tmp_path / "worktree"
    checkout.mkdir()
    knowledge = tmp_path / "knowledge" if paired else checkout
    _write(knowledge / SETTINGS, {"extraKnownMarketplaces": {"suite": _remote()}})
    _policy(knowledge, on_missing="fail" if required else "preserve-remote")
    record = tracking.WorktreeRecord(
        worktree_id="wt", branch="worktree/wt", worktree_path=str(checkout), repo="demo",
        machine="local", platform="windows", status="active", started_at="2026-01-01T00:00:00Z",
        last_resumed_at="", resume_count=0, title="", completed_at=None,
    )
    cfg = config.Config(machine="local", platform="windows", srcroot=str(tmp_path), repo_name="demo")
    monkeypatch.setattr(worktree_trust, "ensure_record_trusted", lambda *_a: True)
    monkeypatch.setattr(local_cache_refresh, "prepare_tool_roster", lambda *_a, **_kw: None)
    monkeypatch.setattr(overlay, "_resolve_local_pair_worktree", lambda *_a: knowledge if paired else None)
    composed: list[str] = []
    def compose(*_args: object) -> dict[str, Any]:
        composed.append(record.worktree_id)
        return {"action": "composed"}

    monkeypatch.setattr(knowledge_overlay_refresh, "compose_for_record_best_effort", compose)
    expected_error = "is not registered"
    if fault == "ledger":
        _write_malformed_ledger(suite)
        expected_error = "Cannot read promoted-footprint overlay ledger"
    elif fault == "promoted":
        def fail_promoted(*_a: object, **_kw: object) -> None:
            raise PromotedOverrideError("cannot resolve promoted override")

        monkeypatch.setattr(overlay, "resolve_promoted_marketplace_override", fail_promoted)
        expected_error = "cannot resolve promoted override"

    if required:
        with pytest.raises(local_cache_refresh.RequiredMarketplaceRedirectError, match=expected_error):
            worktree_trust.prepare_for_launch(record, cfg, defer_projections=True)
        assert not composed
    else:
        worktree_trust.prepare_for_launch(record, cfg, defer_projections=True)
        assert composed == [record.worktree_id]
    assert not (knowledge / LOCAL).exists()


@pytest.mark.parametrize("failure", ["anchor-sync", "required-composition", "optional-composition"])
def test_anchor_pair_admission_blocks_only_required_failures(
    tmp_path: Path, suite: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    checkout, knowledge = tmp_path / "worktree", tmp_path / "knowledge"
    checkout.mkdir()
    _write(knowledge / SETTINGS, {"extraKnownMarketplaces": {"suite": _remote()}})
    _policy(knowledge, on_missing="fail" if failure == "anchor-sync" else "preserve-remote")
    record = tracking.WorktreeRecord(
        worktree_id="wt", branch="worktree/wt", worktree_path=str(checkout), repo="demo",
        machine="local", platform="windows", status="active", started_at="2026-01-01T00:00:00Z",
        last_resumed_at="", resume_count=0, title="", completed_at=None, pair_id="pair",
        pair_kind="anchor", pair_role="harness", pair_ref="local/records/knowledge",
    )
    cfg = config.Config(
        machine="local", platform="windows", srcroot=str(tmp_path), repo_name="demo", knowledge_repo="records",
    )
    monkeypatch.setattr(state_root, "resolve_state_root", lambda *_a, **_kw: state_root.StateRoot(
        path=str(knowledge), source="knowledge_repo", repo="records", stateless=True,
        requires_external=True, bound=True, error=None,
    ))
    monkeypatch.setattr(worktree_trust, "ensure_record_trusted", lambda *_a: True)
    monkeypatch.setattr(local_cache_refresh, "prepare_tool_roster", lambda *_a, **_kw: None)
    monkeypatch.setattr(knowledge_overlay_refresh, "is_local_admitted_record", lambda *_a: True)
    composed: list[bool] = []

    def compose(**_kwargs: object) -> dict[str, Any]:
        composed.append(True)
        if failure == "required-composition":
            raise knowledge_plugins.KnowledgeRedirectError([{"on_missing": "fail", "message": "required composition failed"}])
        raise knowledge_plugins.KnowledgePluginError("optional composition failed")

    monkeypatch.setattr(knowledge_plugins, "compose_from_pair", compose)
    if failure == "optional-composition":
        worktree_trust.prepare_for_launch(record, cfg, defer_projections=True)
    else:
        expected = "is not registered" if failure == "anchor-sync" else "required composition failed"
        with pytest.raises(local_cache_refresh.RequiredMarketplaceRedirectError, match=expected):
            worktree_trust.prepare_for_launch(record, cfg, defer_projections=True)
    assert bool(composed) is (failure != "anchor-sync")


@pytest.mark.parametrize(("required", "phase"), [
    (True, "tracked"), (True, "negation"), (False, "negation"),
])
def test_anchor_pair_admission_classifies_harness_failures_after_source_resolution(
    tmp_path: Path, suite: Path, monkeypatch: pytest.MonkeyPatch, required: bool, phase: str,
) -> None:
    checkout, knowledge = tmp_path / "worktree", tmp_path / "knowledge"
    checkout.mkdir()
    subprocess.run(["git", "init", "--quiet", str(checkout)], check=True, timeout=10)
    _write(knowledge / SETTINGS, {"extraKnownMarketplaces": {"suite": _remote()}})
    _policy(knowledge, on_missing="fail" if required else "preserve-remote")
    _drop_in(suite, _directory(tmp_path / "catalog"))
    _write(checkout / LOCAL, {"enabledPlugins": {"keep@other": True}})
    before = (checkout / LOCAL).read_bytes()
    if phase == "tracked":
        subprocess.run(["git", "-C", str(checkout), "add", "-f", "--", LOCAL.as_posix()], check=True, timeout=10)
    else:
        (checkout / ".gitignore").write_text(f"!/{LOCAL.as_posix()}\n", encoding="utf-8")
    record = tracking.WorktreeRecord(
        worktree_id="wt", branch="worktree/wt", worktree_path=str(checkout), repo="demo",
        machine="local", platform="windows", status="active", started_at="2026-01-01T00:00:00Z",
        last_resumed_at="", resume_count=0, title="", completed_at=None, pair_id="pair",
        pair_kind="anchor", pair_role="harness", pair_ref="local/records/knowledge",
    )
    cfg = config.Config(
        machine="local", platform="windows", srcroot=str(tmp_path), repo_name="demo", knowledge_repo="records",
    )
    monkeypatch.setattr(state_root, "resolve_state_root", lambda *_a, **_kw: state_root.StateRoot(
        path=str(knowledge), source="knowledge_repo", repo="records", stateless=True,
        requires_external=True, bound=True, error=None,
    ))
    monkeypatch.setattr(worktree_trust, "ensure_record_trusted", lambda *_a: True)
    monkeypatch.setattr(local_cache_refresh, "prepare_tool_roster", lambda *_a, **_kw: None)
    monkeypatch.setattr(knowledge_overlay_refresh, "is_local_admitted_record", lambda *_a: True)

    if required:
        expected = "Refusing to modify tracked" if phase == "tracked" else "must be ignored"
        with pytest.raises(local_cache_refresh.RequiredMarketplaceRedirectError, match=expected):
            worktree_trust.prepare_for_launch(record, cfg, defer_projections=True)
    else:
        worktree_trust.prepare_for_launch(record, cfg, defer_projections=True)
    assert (knowledge / LOCAL).is_file()
    assert (checkout / LOCAL).read_bytes() == before


@pytest.mark.parametrize(("deferred", "fault"), [
    (False, "source"), (True, "source"), (False, "ledger"), (True, "ledger"),
    (False, "optional-ledger"), (True, "unmatched-ledger"),
    (False, "policy"), (True, "policy-ledger"),
])
def test_required_redirect_admission_at_base_launch(
    tmp_path: Path, suite: Path, monkeypatch: pytest.MonkeyPatch, deferred: bool, fault: str,
) -> None:
    import agent_killswitch

    checkout = tmp_path / "anchor"
    repository = "example-org/other" if fault == "unmatched-ledger" else REPO
    _write(checkout / SETTINGS, {"extraKnownMarketplaces": {"suite": _remote(repository)}})
    _policy(checkout, on_missing="preserve-remote" if fault == "optional-ledger" else "fail")
    if "ledger" in fault:
        _write_malformed_ledger(suite)
    if fault.startswith("policy"):
        (checkout / redirect.POLICY_REL).write_text("redirects: [", encoding="utf-8")
    monkeypatch.setattr(agent_killswitch, "breakglass_active", lambda: False)
    monkeypatch.setattr(local_cache_refresh, "prepare_tool_roster", lambda *_a, **_kw: None)
    refreshed: list[Path] = []

    def refresh(path: Path, **_kw: object) -> local_cache_refresh.RefreshResult:
        refreshed.append(path)
        return local_cache_refresh.RefreshResult("ready")

    monkeypatch.setattr(local_cache_refresh, "refresh_local_cache", refresh)
    cfg = config.Config(machine="local", platform="windows", srcroot=str(tmp_path), repo_name="demo")
    args = argparse.Namespace(dry_run=False, defer_projections=deferred)

    error = resolve_launch_cli.prepare_base_admitted_launch(str(checkout), args, cfg)
    if fault in {"optional-ledger", "unmatched-ledger"}:
        assert error is None
        assert bool(refreshed) is not deferred
    else:
        expected = (
            "Cannot read promoted-footprint overlay ledger" if "ledger" in fault
            else "Invalid redirect policy" if fault == "policy"
            else f"Local source {LOCAL_ID!r} is not registered"
        )
        assert error is not None and expected in error
        assert not refreshed
    assert not (checkout / LOCAL).exists()


@pytest.mark.parametrize("pin", [{"ref": "stable"}, {"sha": "a" * 40}])
def test_paired_opt_out_preserves_pinned_local_github_override(
    tmp_path: Path, pin: dict[str, str],
) -> None:
    harness, knowledge = tmp_path / "harness", tmp_path / "knowledge"
    harness.mkdir()
    _write(knowledge / SETTINGS, {
        "extraKnownMarketplaces": {"suite": _remote()}, "enabledPlugins": {"tool@suite": True},
    })
    pinned = _remote(**pin)
    _write(knowledge / LOCAL, {"extraKnownMarketplaces": {"suite": pinned}})
    _policy(knowledge, compose_to_paired_harness=False, on_missing="fail")

    summary = knowledge_plugins.compose(harness, knowledge)
    assert summary["excluded_marketplaces"] == []
    assert summary["excluded_enabled_plugins"] == []
    settings = _read(harness / LOCAL)
    assert settings["extraKnownMarketplaces"]["suite"] == pinned
    assert settings["enabledPlugins"]["tool@suite"] is True


@pytest.mark.parametrize("also_committed", [False, True])
def test_paired_redirect_conflicts_with_harness_local_marketplace(
    tmp_path: Path, suite: Path, also_committed: bool,
) -> None:
    harness, knowledge = tmp_path / "harness", tmp_path / "knowledge"
    choices = {"extraKnownMarketplaces": {"suite": _remote()}}
    local = harness / ".claude" / "settings.local.json"
    _write(local, choices)
    if also_committed:
        _write(harness / SETTINGS, choices)
    _write(knowledge / SETTINGS, {**choices, "enabledPlugins": {"tool@suite": True}})
    _policy(knowledge)
    _drop_in(suite, _directory(tmp_path / "generation"))

    summary = knowledge_plugins.compose(harness, knowledge)
    assert summary["conflicts"]["marketplaces"] == ["suite"]
    assert summary["conflicts"]["enabled_plugins"] == ["tool@suite"]
    composed = _read(harness / LOCAL)
    assert "suite" not in composed.get("extraKnownMarketplaces", {})
    assert "tool@suite" not in composed.get("enabledPlugins", {})
    assert _read(local) == choices


@pytest.mark.parametrize("operator_edit", [False, True])
def test_redirect_stamp_requests_trust_when_promoted_override_retires(
    tmp_path: Path, suite: Path, monkeypatch: pytest.MonkeyPatch, operator_edit: bool,
) -> None:
    from agent_worktrees import permissions

    checkout = tmp_path / "repo"
    promoted = {"source": {"source": "directory", "path": str(tmp_path / "promoted")}}
    legacy = {"marketplace": "copilot-extensions", "value": promoted}
    key = ledger._normalize_key(checkout / LOCAL)
    _write(ledger.ledger_path(suite), {
        "schema": ledger.LEDGER_SCHEMA, "version": 1, "entries": {key: legacy},
    })
    current = {"source": {"source": "directory", "path": str(tmp_path / "operator")}} if operator_edit else promoted
    _write(checkout / LOCAL, {"extraKnownMarketplaces": {"copilot-extensions": current}})
    _write(checkout / SETTINGS, {"extraKnownMarketplaces": {"suite": _remote()}})
    _policy(checkout)
    generation = _directory(tmp_path / "generation")
    _drop_in(suite, generation)
    trusted: list[str] = []

    def request_trust(path: str) -> bool:
        trusted.append(path)
        return True

    monkeypatch.setattr(permissions, "ensure_trusted_folder", request_trust)
    result = overlay.sync_checkout_overlay(checkout, override=None, ensure_trust=True)

    assert (result["action"], result["changed"], result["trusted"]) == ("stamped", True, True)
    assert trusted == [str(checkout.resolve())]
    marketplaces = _read(checkout / LOCAL)["extraKnownMarketplaces"]
    assert marketplaces.get("copilot-extensions") == (current if operator_edit else None)
    assert marketplaces["suite"] == {"source": {"source": "directory", "path": str(generation.resolve())}}


@pytest.mark.parametrize("catalog", ["{", '{"name":"example","plugins":{}}'])
def test_redirect_rejects_malformed_selected_catalog(
    tmp_path: Path, suite: Path, catalog: str,
) -> None:
    harness, knowledge = tmp_path / "harness", tmp_path / "knowledge"
    harness.mkdir()
    generation = _directory(tmp_path / "generation")
    native = generation / ".github" / "plugin" / "marketplace.json"
    native.parent.mkdir(parents=True)
    native.write_text(catalog, encoding="utf-8")
    _drop_in(suite, generation)
    _write(knowledge / SETTINGS, {"extraKnownMarketplaces": {"suite": _remote()}})
    _policy(knowledge, on_missing="fail")

    result = _sync(knowledge)
    assert result["action"] == "error"
    assert result["redirect_diagnostics"][0]["code"] == "invalid_local_source"
    assert not (knowledge / LOCAL).exists()
    with pytest.raises(knowledge_plugins.KnowledgeRedirectError) as failure:
        knowledge_plugins.compose(harness, knowledge)
    assert failure.value.redirect_diagnostics[0]["code"] == "invalid_local_source"
    assert not (harness / LOCAL).exists()
