"""Tests for promoted-footprint marketplace override in agent_bridge.repo_own_plugins."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_bridge import repo_own_plugins
from agent_bridge.repo_own_plugins import _resolve_ref_dir, repo_plugin_dir_args
from plugin_resolve.promoted_override import (
    LOCAL_MANIFEST_NAME,
    LOCAL_MANIFEST_SCHEMA,
    LOCAL_MANIFEST_VERSION,
    OVERRIDE_ENV,
)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _make_promoted_footprint(
    root: Path, *, gen_id: str, commit: str, plugins: tuple[str, ...] = ("agent-worktrees", "efforts"),
) -> Path:
    market = root / "generations" / gen_id / "marketplace"
    _write_json(
        market / ".github" / "plugin" / "marketplace.json",
        {
            "name": "copilot-extensions",
            "plugins": [{"name": name, "source": f"plugins/{name}"} for name in plugins],
        },
    )
    for name in plugins:
        _write_json(market / "plugins" / name / "plugin.json", {"name": name})
    _write_json(
        root / LOCAL_MANIFEST_NAME,
        {
            "schema": LOCAL_MANIFEST_SCHEMA,
            "version": LOCAL_MANIFEST_VERSION,
            "kind": "local-promotion",
            "source_commit": commit,
            "source_tree": "b" * 40,
            "generation_dir": f"generations/{gen_id}",
            "marketplace_dir": f"generations/{gen_id}/marketplace",
            "wheels_dir": f"generations/{gen_id}/wheels",
            "apps": ["agent-worktrees"],
        },
    )
    return market.resolve()


def test_repo_plugin_dir_args_uses_promoted_override_without_settings_local_or_installed_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    footprint = tmp_path / "promoted"
    gen1_market = _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40, plugins=("efforts",))
    monkeypatch.setenv(OVERRIDE_ENV, str(footprint))

    # Populate global installed-plugins with BOTH efforts and a plugin absent from promoted footprint.
    installed = tmp_path / "installed-plugins"
    _write_json(installed / "copilot-extensions" / "efforts" / "plugin.json", {"name": "efforts"})
    _write_json(installed / "copilot-extensions" / "only-global" / "plugin.json", {"name": "only-global"})
    _write_json(installed / "other-mp" / "custom" / "plugin.json", {"name": "custom"})
    monkeypatch.setattr(repo_own_plugins, "_INSTALLED", installed)

    # Repo points copilot-extensions at GitHub (no settings.local.json stamped yet).
    anchor = tmp_path / "repo"
    _write_json(
        anchor / ".github" / "copilot" / "settings.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}
                }
            },
            "enabledPlugins": {
                "efforts@copilot-extensions": True,
                "only-global@copilot-extensions": True,
                "custom@other-mp": True,
            },
        },
    )

    args = repo_plugin_dir_args(anchor)
    assert args == [
        "--plugin-dir", str(gen1_market / "plugins" / "efforts"),
        "--plugin-dir", str(installed / "other-mp" / "custom"),
    ]


def test_repo_plugin_dir_args_upgrades_stale_generation_but_preserves_custom_local_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    footprint = tmp_path / "promoted"
    gen1_market = _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40, plugins=("efforts",))
    gen2_market = _make_promoted_footprint(footprint, gen_id="gen-2", commit="2" * 40, plugins=("efforts",))
    monkeypatch.setenv(OVERRIDE_ENV, str(footprint))
    monkeypatch.setattr(repo_own_plugins, "_INSTALLED", tmp_path / "empty-installed")

    # Case 1: Stale settings.local.json pointing to gen-1 inside the same footprint -> upgraded to gen-2.
    stale_anchor = tmp_path / "stale-repo"
    _write_json(
        stale_anchor / ".github" / "copilot" / "settings.json",
        {"enabledPlugins": {"efforts@copilot-extensions": True}},
    )
    _write_json(
        stale_anchor / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "directory", "path": str(gen1_market)}}
            }
        },
    )
    assert repo_plugin_dir_args(stale_anchor) == [
        "--plugin-dir", str(gen2_market / "plugins" / "efforts"),
    ]

    # Case 2: Manual operator local checkout OUTSIDE footprint_root -> preserved.
    custom_mp = tmp_path / "custom-checkout"
    _write_json(
        custom_mp / ".github" / "plugin" / "marketplace.json",
        {"name": "copilot-extensions", "plugins": [{"name": "efforts", "source": "plugins/efforts"}]},
    )
    _write_json(custom_mp / "plugins" / "efforts" / "plugin.json", {"name": "efforts"})
    custom_anchor = tmp_path / "custom-repo"
    _write_json(
        custom_anchor / ".github" / "copilot" / "settings.json",
        {"enabledPlugins": {"efforts@copilot-extensions": True}},
    )
    _write_json(
        custom_anchor / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "directory", "path": str(custom_mp)}}
            }
        },
    )
    assert repo_plugin_dir_args(custom_anchor) == [
        "--plugin-dir", str((custom_mp / "plugins" / "efforts").resolve()),
    ]


def test_invalid_configured_override_fails_closed_with_no_installed_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_source = tmp_path / "raw-dev"
    (raw_source / ".changefiles").mkdir(parents=True)
    monkeypatch.setenv(OVERRIDE_ENV, str(raw_source))

    installed = tmp_path / "installed-plugins"
    _write_json(installed / "copilot-extensions" / "efforts" / "plugin.json", {"name": "efforts"})
    monkeypatch.setattr(repo_own_plugins, "_INSTALLED", installed)

    anchor = tmp_path / "repo"
    _write_json(
        anchor / ".github" / "copilot" / "settings.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}
                }
            },
            "enabledPlugins": {"efforts@copilot-extensions": True},
        },
    )

    assert repo_plugin_dir_args(anchor) == []
    assert _resolve_ref_dir("efforts@copilot-extensions", [anchor]) is None
    assert _resolve_ref_dir("efforts@copilot-extensions", []) is None


def test_resolve_ref_dir_honors_promoted_override_for_remote_undeclared_and_stale_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    footprint = tmp_path / "promoted"
    gen1_market = _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40, plugins=("efforts",))
    gen2_market = _make_promoted_footprint(footprint, gen_id="gen-2", commit="2" * 40, plugins=("efforts",))
    monkeypatch.setenv(OVERRIDE_ENV, str(footprint))

    installed = tmp_path / "installed-plugins"
    _write_json(installed / "copilot-extensions" / "efforts" / "plugin.json", {"name": "efforts"})
    _write_json(installed / "copilot-extensions" / "only-global" / "plugin.json", {"name": "only-global"})
    monkeypatch.setattr(repo_own_plugins, "_INSTALLED", installed)

    remote_anchor = tmp_path / "remote-anchor"
    _write_json(
        remote_anchor / ".github" / "copilot" / "settings.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}
                }
            }
        },
    )
    stale_anchor = tmp_path / "stale-anchor"
    _write_json(
        stale_anchor / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "directory", "path": str(gen1_market)}}
            }
        },
    )

    expected = gen2_market / "plugins" / "efforts"
    assert _resolve_ref_dir("efforts@copilot-extensions", [remote_anchor]) == expected
    assert _resolve_ref_dir("efforts@copilot-extensions", [stale_anchor]) == expected
    assert _resolve_ref_dir("efforts@copilot-extensions", []) == expected
    assert _resolve_ref_dir("only-global@copilot-extensions", [remote_anchor]) is None
    assert _resolve_ref_dir("only-global@copilot-extensions", []) is None
