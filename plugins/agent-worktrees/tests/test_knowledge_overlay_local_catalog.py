"""Tests for harness-local marketplace catalog checks in knowledge_overlay."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import knowledge_overlay as overlay_mod
from agent_worktrees import knowledge_plugins as kp
from plugin_resolve import marketplace as marketplace_mod


def _write_settings(repo: Path, data: dict[str, Any], *, local: bool = False) -> None:
    directory = repo / ".github" / "copilot"
    directory.mkdir(parents=True, exist_ok=True)
    name = "settings.local.json" if local else "settings.json"
    (directory / name).write_text(json.dumps(data), encoding="utf-8")


def _write_marketplace(
    repo: Path, name: str, plugins: list[str], *, rel_dir: str = ".ai",
) -> Path:
    manifest = repo / rel_dir / ".claude-plugin" / "marketplace.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        json.dumps({
            "name": name,
            "plugins": [{"name": plugin, "source": f"./plugins/{plugin}"} for plugin in plugins],
        }),
        encoding="utf-8",
    )
    return manifest


def _read_overlay(harness: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        (harness / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8")
    )
    return data


def test_compose_skips_absent_harness_local_plugins_and_caches_catalog_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = tmp_path / "older-harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    (knowledge / ".ai").mkdir(parents=True)
    _write_marketplace(harness, "harness-local", ["core"])
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "harness-local": {"source": {"source": "directory", "path": "./.ai"}},
                "remote-mp": {"source": {"source": "github", "repo": "org/remote-mp"}},
            },
            "enabledPlugins": {"core@harness-local": True},
        },
    )
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal-local": {"source": {"source": "directory", "path": "./.ai"}},
                "remote-mp": {"source": {"source": "github", "repo": "org/remote-mp"}},
            },
            "enabledPlugins": {
                "opt-in-a@harness-local": True,
                "opt-in-b@harness-local": True,
                "remote-tool@remote-mp": True,
                "notes@personal-local": True,
            },
        },
    )

    loads: list[Path] = []
    real_load = marketplace_mod.load_marketplace

    def spy_load(directory: str | Path) -> marketplace_mod.Marketplace | None:
        loads.append(Path(directory))
        return real_load(directory)

    monkeypatch.setattr(overlay_mod, "load_marketplace", spy_load)

    summary = kp.compose(harness, knowledge, pair_id="pair-1")
    overlay = _read_overlay(harness)
    marker = overlay["_agentWorktreesKnowledgePluginOverlay"]

    assert loads == [harness / ".ai"]
    assert summary["excluded_enabled_plugins"] == [
        "opt-in-a@harness-local",
        "opt-in-b@harness-local",
    ]
    assert "opt-in-a@harness-local" not in overlay.get("enabledPlugins", {})
    assert "opt-in-b@harness-local" not in overlay.get("enabledPlugins", {})
    assert "opt-in-a@harness-local" not in marker["enabledPlugins"]
    assert "opt-in-b@harness-local" not in marker["enabledPlugins"]
    # Remote and knowledge-local marketplaces remain projected unchanged.
    assert overlay["enabledPlugins"]["remote-tool@remote-mp"] is True
    assert overlay["enabledPlugins"]["notes@personal-local"] is True


def test_compose_retires_previously_projected_stale_harness_local_plugin(
    tmp_path: Path,
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    _write_marketplace(harness, "harness-local", ["core", "opt-in"])
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "harness-local": {"source": {"source": "directory", "path": "./.ai"}},
            },
            "enabledPlugins": {
                "core@harness-local": True,
                "opt-in@harness-local": False,
            },
        },
    )
    _write_settings(
        knowledge,
        {"enabledPlugins": {"opt-in@harness-local": True}},
    )

    first = kp.compose(harness, knowledge, pair_id="pair-1")
    assert first["enabled_plugins"] == ["opt-in@harness-local"]
    assert _read_overlay(harness)["enabledPlugins"]["opt-in@harness-local"] is True

    # Simulate switching to an older checkout that predates opt-in.
    _write_marketplace(harness, "harness-local", ["core"])
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "harness-local": {"source": {"source": "directory", "path": "./.ai"}},
            },
            "enabledPlugins": {"core@harness-local": True},
        },
    )

    second = kp.compose(harness, knowledge, pair_id="pair-1")
    overlay = _read_overlay(harness)
    marker = overlay["_agentWorktreesKnowledgePluginOverlay"]
    assert second["changed"] is True
    assert second["enabled_plugins"] == []
    assert second["excluded_enabled_plugins"] == ["opt-in@harness-local"]
    assert "opt-in@harness-local" not in overlay.get("enabledPlugins", {})
    assert marker["enabledPlugins"] == {}


def test_compose_preserves_unmanaged_operator_entry_when_skipping_absent_plugin(
    tmp_path: Path,
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    _write_marketplace(harness, "harness-local", ["core"])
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
        harness,
        {"enabledPlugins": {"opt-in@harness-local": True}},
        local=True,
    )
    _write_settings(knowledge, {"enabledPlugins": {"opt-in@harness-local": True}})

    summary = kp.compose(harness, knowledge, pair_id="pair-1")
    overlay = _read_overlay(harness)
    assert summary["excluded_enabled_plugins"] == ["opt-in@harness-local"]
    assert overlay["enabledPlugins"]["opt-in@harness-local"] is True
    assert overlay["_agentWorktreesKnowledgePluginOverlay"]["enabledPlugins"] == {}


@pytest.mark.parametrize("committed_opt_in", [False, None])
def test_compose_projects_present_harness_local_plugin(
    tmp_path: Path, committed_opt_in: bool | None,
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    _write_marketplace(harness, "harness-local", ["core", "opt-in"])
    harness_enabled: dict[str, bool] = {"core@harness-local": True}
    if committed_opt_in is not None:
        harness_enabled["opt-in@harness-local"] = committed_opt_in
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "harness-local": {"source": {"source": "directory", "path": "./.ai"}},
            },
            "enabledPlugins": harness_enabled,
        },
    )
    _write_settings(knowledge, {"enabledPlugins": {"opt-in@harness-local": True}})

    summary = kp.compose(harness, knowledge, pair_id="pair-1")
    assert summary["excluded_enabled_plugins"] == []
    assert summary["enabled_plugins"] == ["opt-in@harness-local"]
    assert _read_overlay(harness)["enabledPlugins"]["opt-in@harness-local"] is True


@pytest.mark.parametrize(
    "manifest_state",
    [
        "missing",
        "malformed_json",
        "missing_name",
        "missing_plugins",
        "non_list_plugins",
        "null_plugin_entry",
        "null_plugin_name",
        "empty_plugin_name",
    ],
)
def test_compose_fails_closed_when_harness_local_catalog_is_unreadable_or_malformed(
    tmp_path: Path, manifest_state: str,
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    # Start from a valid catalog so re-compose also proves previously managed
    # opt-ins are preserved (not retired) if the manifest becomes invalid.
    _write_marketplace(harness, "harness-local", ["core", "opt-in"])
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "harness-local": {"source": {"source": "directory", "path": "./.ai"}},
            },
            "enabledPlugins": {"core@harness-local": True},
        },
    )
    _write_settings(knowledge, {"enabledPlugins": {"opt-in@harness-local": True}})
    initial = kp.compose(harness, knowledge, pair_id="pair-1")
    assert initial["enabled_plugins"] == ["opt-in@harness-local"]

    manifest = harness / ".ai" / ".claude-plugin" / "marketplace.json"
    if manifest_state == "missing":
        manifest.unlink()
    else:
        payloads = {
            "malformed_json": "{ malformed",
            "missing_name": json.dumps({"plugins": []}),
            "missing_plugins": json.dumps({"name": "harness-local"}),
            "non_list_plugins": json.dumps({"name": "harness-local", "plugins": {}}),
            "null_plugin_entry": json.dumps({"name": "harness-local", "plugins": [None]}),
            "null_plugin_name": json.dumps({"name": "harness-local", "plugins": [{"name": None}]}),
            "empty_plugin_name": json.dumps({"name": "harness-local", "plugins": [{"name": "   "}]}),
        }
        manifest.write_text(payloads[manifest_state], encoding="utf-8")

    summary = kp.compose(harness, knowledge, pair_id="pair-1")
    assert summary["excluded_enabled_plugins"] == []
    assert summary["enabled_plugins"] == ["opt-in@harness-local"]
    assert _read_overlay(harness)["enabledPlugins"]["opt-in@harness-local"] is True


def test_compose_excludes_plugin_from_valid_empty_harness_local_catalog(
    tmp_path: Path,
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    _write_marketplace(harness, "harness-local", [])
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "harness-local": {"source": {"source": "directory", "path": "./.ai"}},
            },
        },
    )
    _write_settings(knowledge, {"enabledPlugins": {"opt-in@harness-local": True}})

    summary = kp.compose(harness, knowledge, pair_id="pair-1")
    assert summary["excluded_enabled_plugins"] == ["opt-in@harness-local"]
    assert summary["enabled_plugins"] == []
    assert "opt-in@harness-local" not in _read_overlay(harness).get("enabledPlugins", {})


def test_compose_skips_absent_knowledge_local_plugin_and_caches_manifest_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    _write_marketplace(knowledge, "personal-local", ["active-tool"], rel_dir="custom-ai")
    _write_settings(harness, {})
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal-local": {"source": {"source": "directory", "path": "./custom-ai"}},
            },
            "enabledPlugins": {
                "active-tool@personal-local": True,
                "retired-a@personal-local": True,
                "retired-b@personal-local": True,
            },
        },
    )

    loads: list[Path] = []
    real_load = marketplace_mod.load_marketplace

    def spy_load(directory: str | Path) -> marketplace_mod.Marketplace | None:
        loads.append(Path(directory))
        return real_load(directory)

    monkeypatch.setattr(overlay_mod, "load_marketplace", spy_load)

    summary = kp.compose(harness, knowledge, pair_id="pair-1")
    overlay = _read_overlay(harness)
    marker = overlay["_agentWorktreesKnowledgePluginOverlay"]

    assert loads == [(knowledge / "custom-ai").resolve()]
    assert summary["enabled_plugins"] == ["active-tool@personal-local"]
    assert summary["excluded_enabled_plugins"] == [
        "retired-a@personal-local",
        "retired-b@personal-local",
    ]
    assert overlay["enabledPlugins"] == {"active-tool@personal-local": True}
    assert marker["enabledPlugins"] == {"active-tool@personal-local": True}


def test_compose_retires_stale_knowledge_local_and_proven_legacy_absent_plugins(
    tmp_path: Path,
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    _write_marketplace(knowledge, "personal-local", ["active-tool"])
    _write_settings(harness, {})
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal-local": {"source": {"source": "directory", "path": "./.ai"}},
            },
            "enabledPlugins": {
                "active-tool@personal-local": True,
                "retired-tool@personal-local": True,
            },
        },
    )
    # Seed a markerless legacy overlay containing the now-retired plugin plus an
    # unmanaged operator plugin from another marketplace.
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "personal-local": {
                    "source": {
                        "source": "directory",
                        "path": (knowledge / ".ai").resolve().as_posix(),
                    },
                },
            },
            "enabledPlugins": {
                "active-tool@personal-local": True,
                "retired-tool@personal-local": True,
                "manual-plugin@other-mp": True,
            },
        },
        local=True,
    )

    summary = kp.compose(harness, knowledge, pair_id="pair-1")
    overlay = _read_overlay(harness)
    assert summary["changed"] is True
    assert summary["excluded_enabled_plugins"] == ["retired-tool@personal-local"]
    assert "retired-tool@personal-local" not in overlay["enabledPlugins"]
    assert overlay["enabledPlugins"]["active-tool@personal-local"] is True
    assert overlay["enabledPlugins"]["manual-plugin@other-mp"] is True


def test_compose_fails_closed_when_knowledge_local_manifest_is_malformed(
    tmp_path: Path,
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    manifest = _write_marketplace(knowledge, "personal-local", ["active-tool"])
    _write_settings(harness, {})
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal-local": {"source": {"source": "directory", "path": "./.ai"}},
            },
            "enabledPlugins": {"active-tool@personal-local": True},
        },
    )
    first = kp.compose(harness, knowledge, pair_id="pair-1")
    assert first["enabled_plugins"] == ["active-tool@personal-local"]

    manifest.write_text("{ malformed", encoding="utf-8")
    second = kp.compose(harness, knowledge, pair_id="pair-1")
    assert second["excluded_enabled_plugins"] == []
    assert second["enabled_plugins"] == ["active-tool@personal-local"]
    assert _read_overlay(harness)["enabledPlugins"]["active-tool@personal-local"] is True


def test_compose_preserves_tool_owned_enables_and_tool_marketplace_dependents_on_catalog_exclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import copilot_plugin_profile as cpp

    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    _write_marketplace(knowledge, "personal-local", ["active-tool"])
    _write_settings(harness, {})
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal-local": {"source": {"source": "directory", "path": "./.ai"}},
                "tool-mp": {"source": {"source": "directory", "path": "./.ai"}},
            },
            "enabledPlugins": {
                "active-tool@personal-local": True,
                "legacy-removed@personal-local": True,
                "tool-removed@personal-local": True,
                "dep-removed@tool-mp": True,
            },
        },
    )
    k_ai = (knowledge / ".ai").resolve().as_posix()
    tool_receipt: dict[str, Any] = {
        "version": 1,
        "project": "harness",
        "root": str(harness.resolve()),
        "profile": str((harness / "profile.json").resolve()),
        "extraKnownMarketplaces": {
            "tool-mp": {"source": {"source": "directory", "path": k_ai}},
        },
        "enabledPlugins": {
            "tool-removed@personal-local": True,
        },
    }
    # Mixed-contributor settings with an empty version-2 personal guard (which
    # activates markerless_legacy) plus tool-owned enable and marketplace receipts.
    _write_settings(
        harness,
        {
            overlay_mod._OVERLAY_KEY: {
                "version": 2,
                "marketplaces": {},
                "enabledPlugins": {},
            },
            overlay_mod.KEY: tool_receipt,
            "extraKnownMarketplaces": {
                "personal-local": {"source": {"source": "directory", "path": k_ai}},
                "tool-mp": {"source": {"source": "directory", "path": k_ai}},
            },
            "enabledPlugins": {
                "active-tool@personal-local": True,
                "legacy-removed@personal-local": True,
                "tool-removed@personal-local": True,
                "dep-removed@tool-mp": True,
            },
        },
        local=True,
    )
    monkeypatch.setattr(cpp, "validate_marker", lambda existing, *_a, **_k: existing.get(overlay_mod.KEY))

    summary = kp.compose(harness, knowledge, pair_id="pair-1")
    overlay = _read_overlay(harness)

    # Non-tool legacy absent plugin is retired; active personal plugin is composed.
    assert "legacy-removed@personal-local" not in overlay["enabledPlugins"]
    assert overlay["enabledPlugins"]["active-tool@personal-local"] is True
    # Tool-owned enablement and dependent of tool-owned marketplace remain intact.
    assert overlay["enabledPlugins"]["tool-removed@personal-local"] is True
    assert overlay["enabledPlugins"]["dep-removed@tool-mp"] is True
    assert overlay["extraKnownMarketplaces"]["tool-mp"] == tool_receipt["extraKnownMarketplaces"]["tool-mp"]
    assert overlay[overlay_mod.KEY] == tool_receipt
    assert "tool-mp" in summary["conflicts"]["marketplaces"]
