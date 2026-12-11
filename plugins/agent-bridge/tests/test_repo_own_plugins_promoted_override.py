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


def test_unreadable_override_preserves_unrelated_marketplaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raise_perm() -> Any:
        raise PermissionError("override file unreadable")

    monkeypatch.setattr(repo_own_plugins, "resolve_promoted_marketplace_override", raise_perm)

    installed = tmp_path / "installed-plugins"
    _write_json(installed / "copilot-extensions" / "efforts" / "plugin.json", {"name": "efforts"})
    _write_json(installed / "other-mp" / "custom" / "plugin.json", {"name": "custom"})
    monkeypatch.setattr(repo_own_plugins, "_INSTALLED", installed)

    anchor = tmp_path / "repo"
    _write_json(
        anchor / ".github" / "copilot" / "settings.json",
        {
            "enabledPlugins": {
                "efforts@copilot-extensions": True,
                "custom@other-mp": True,
            }
        },
    )

    assert repo_plugin_dir_args(anchor) == [
        "--plugin-dir", str(installed / "other-mp" / "custom"),
    ]


def test_broken_active_generation_rejects_stale_gen1_but_preserves_external_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    footprint = tmp_path / "promoted"
    gen1_market = _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40, plugins=("efforts",))
    # Point root manifest at a broken gen-2 (missing plugin.json) while gen-1 still exists on disk.
    _make_promoted_footprint(footprint, gen_id="gen-2", commit="2" * 40, plugins=("efforts",))
    (footprint / "generations" / "gen-2" / "marketplace" / "plugins" / "efforts" / "plugin.json").unlink()
    monkeypatch.setenv(OVERRIDE_ENV, str(footprint))
    monkeypatch.setattr(repo_own_plugins, "_INSTALLED", tmp_path / "empty-installed")

    stale_anchor = tmp_path / "stale-anchor"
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
    # Stale gen-1 inside the configured footprint fails closed in both resolution paths.
    assert repo_plugin_dir_args(stale_anchor) == []
    assert _resolve_ref_dir("efforts@copilot-extensions", [stale_anchor]) is None

    # External operator local checkout outside footprint remains usable.
    custom_mp = tmp_path / "external-mp"
    _write_json(
        custom_mp / ".github" / "plugin" / "marketplace.json",
        {"name": "copilot-extensions", "plugins": [{"name": "efforts", "source": "plugins/efforts"}]},
    )
    _write_json(custom_mp / "plugins" / "efforts" / "plugin.json", {"name": "efforts"})
    external_anchor = tmp_path / "external-anchor"
    _write_json(
        external_anchor / ".github" / "copilot" / "settings.json",
        {"enabledPlugins": {"efforts@copilot-extensions": True}},
    )
    _write_json(
        external_anchor / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "directory", "path": str(custom_mp)}}
            }
        },
    )
    expected_ext = (custom_mp / "plugins" / "efforts").resolve()
    assert repo_plugin_dir_args(external_anchor) == ["--plugin-dir", str(expected_ext)]
    assert _resolve_ref_dir("efforts@copilot-extensions", [external_anchor]) == expected_ext


def test_related_plugin_dir_args_validates_promoted_override_once_per_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from agent_bridge import related_plugins

    footprint = tmp_path / "promoted"
    gen1_market = _make_promoted_footprint(
        footprint, gen_id="gen-1", commit="1" * 40, plugins=("efforts", "visions", "ai-attribution"),
    )
    monkeypatch.setenv(OVERRIDE_ENV, str(footprint))

    calls = 0
    from plugin_resolve import resolve_promoted_marketplace_override as real_resolve

    def counting_resolve(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return real_resolve(*args, **kwargs)

    monkeypatch.setattr(repo_own_plugins, "resolve_promoted_marketplace_override", counting_resolve)
    monkeypatch.setattr(
        related_plugins,
        "related_plugins_for_repo",
        lambda _repo, anchors=None: [
            SimpleNamespace(source="efforts@copilot-extensions"),
            SimpleNamespace(source="visions@copilot-extensions"),
            SimpleNamespace(source="ai-attribution@copilot-extensions"),
        ],
    )

    args = repo_own_plugins.related_plugin_dir_args("demo", repo_roots=[])
    assert calls == 1
    assert args == [
        "--plugin-dir", str(gen1_market / "plugins" / "efforts"),
        "--plugin-dir", str(gen1_market / "plugins" / "visions"),
        "--plugin-dir", str(gen1_market / "plugins" / "ai-attribution"),
    ]


def test_promoted_lookup_validates_marketplace_and_plugin_manifest_identities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    installed = tmp_path / "installed-plugins"
    _write_json(installed / "copilot-extensions" / "efforts" / "plugin.json", {"name": "efforts"})
    monkeypatch.setattr(repo_own_plugins, "_INSTALLED", installed)

    anchor = tmp_path / "repo"
    _write_json(
        anchor / ".github" / "copilot" / "settings.json",
        {"enabledPlugins": {"efforts@copilot-extensions": True}},
    )

    # Case 1: Catalog entry named "efforts" whose plugin.json declares "different-plugin" -> rejected.
    bad_plugin_fp = tmp_path / "bad-plugin-fp"
    market1 = _make_promoted_footprint(bad_plugin_fp, gen_id="gen-1", commit="1" * 40, plugins=("efforts",))
    _write_json(market1 / "plugins" / "efforts" / "plugin.json", {"name": "different-plugin"})
    monkeypatch.setenv(OVERRIDE_ENV, str(bad_plugin_fp))
    assert repo_plugin_dir_args(anchor) == []
    assert _resolve_ref_dir("efforts@copilot-extensions", [anchor]) is None

    # Case 2: Promoted marketplace.json declares wrong marketplace name -> whole marketplace rejected.
    bad_mp_fp = tmp_path / "bad-mp-fp"
    market2 = _make_promoted_footprint(bad_mp_fp, gen_id="gen-1", commit="2" * 40, plugins=("efforts",))
    _write_json(
        market2 / ".github" / "plugin" / "marketplace.json",
        {"name": "wrong-marketplace", "plugins": [{"name": "efforts", "source": "plugins/efforts"}]},
    )
    monkeypatch.setenv(OVERRIDE_ENV, str(bad_mp_fp))
    assert repo_plugin_dir_args(anchor) == []
    assert _resolve_ref_dir("efforts@copilot-extensions", [anchor]) is None


def test_repo_plugin_dir_args_skips_promoted_lookup_when_marketplace_unused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def forbid_lookup() -> Any:
        nonlocal calls
        calls += 1
        raise AssertionError("promoted override must not be queried when copilot-extensions is unused")

    monkeypatch.setattr(repo_own_plugins, "resolve_promoted_marketplace_override", forbid_lookup)

    installed = tmp_path / "installed-plugins"
    _write_json(installed / "other-mp" / "custom" / "plugin.json", {"name": "custom"})
    monkeypatch.setattr(repo_own_plugins, "_INSTALLED", installed)

    # Repo with unrelated marketplace only.
    other_anchor = tmp_path / "other-repo"
    _write_json(
        other_anchor / ".github" / "copilot" / "settings.json",
        {"enabledPlugins": {"custom@other-mp": True}},
    )
    assert repo_plugin_dir_args(other_anchor) == [
        "--plugin-dir", str(installed / "other-mp" / "custom"),
    ]

    # Repo with no enabled plugins.
    empty_anchor = tmp_path / "empty-repo"
    empty_anchor.mkdir()
    assert repo_plugin_dir_args(empty_anchor) == []
    assert calls == 0


def test_fifo_override_file_does_not_block_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    from plugin_resolve.promoted_override import OVERRIDE_FILE_NAME

    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFO unavailable on this platform")

    home = tmp_path / "home"
    cfg_dir = home / ".copilot-extensions"
    cfg_dir.mkdir(parents=True)
    fifo = cfg_dir / OVERRIDE_FILE_NAME
    os.mkfifo(fifo)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)

    installed = tmp_path / "installed-plugins"
    _write_json(installed / "copilot-extensions" / "efforts" / "plugin.json", {"name": "efforts"})
    _write_json(installed / "other-mp" / "custom" / "plugin.json", {"name": "custom"})
    monkeypatch.setattr(repo_own_plugins, "_INSTALLED", installed)

    anchor = tmp_path / "repo"
    _write_json(
        anchor / ".github" / "copilot" / "settings.json",
        {
            "enabledPlugins": {
                "efforts@copilot-extensions": True,
                "custom@other-mp": True,
            }
        },
    )

    assert repo_plugin_dir_args(anchor) == [
        "--plugin-dir", str(installed / "other-mp" / "custom"),
    ]


def test_prepare_local_plugins_selects_promoted_gen2_before_old_source_or_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise REAL unmocked plugin_resolve.preparation.prepare() through prepare_local_plugins()."""
    import asyncio
    import shutil
    import subprocess
    from types import SimpleNamespace
    from agent_bridge import transport, venue_plugins
    from plugin_resolve import PromotedOverrideError

    footprint = tmp_path / "promoted"
    gen1_market = _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40, plugins=("efforts",))
    _write_json(gen1_market / "plugins" / "efforts" / "plugin.json", {"name": "efforts", "version": "0.1.0"})
    gen2_market = _make_promoted_footprint(footprint, gen_id="gen-2", commit="2" * 40, plugins=("efforts",))
    _write_json(gen2_market / "plugins" / "efforts" / "plugin.json", {"name": "efforts", "version": "0.2.0"})

    # Delete gen-1 completely from disk so any attempt to validate gen-1 fails!
    shutil.rmtree(footprint / "generations" / "gen-1")

    def _init_checkout(path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(path), "init", "-b", "main"], check=True, capture_output=True)
        (path / "README.md").write_text("# repo\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(path), "-c", "user.email=t@e.com", "-c", "user.name=T", "commit", "-m", "init"],
            check=True, capture_output=True,
        )
        return path

    monkeypatch.setattr(transport, "_find_copilot", lambda *_a, **_kw: "/nonexistent/copilot-never-called")

    # Case 1: Checkout stamped to DELETED gen-1 -> real prepare() selects active gen-2
    # with dictionary-shaped prepared_context["plugins"] reflecting gen-2 metadata!
    stale_checkout = _init_checkout(tmp_path / "stale-git-checkout")
    _write_json(
        stale_checkout / ".github" / "copilot" / "settings.json",
        {"enabledPlugins": {"efforts@copilot-extensions": True}},
    )
    _write_json(
        stale_checkout / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "directory", "path": str(gen1_market)}}
            }
        },
    )

    async def fake_local_request(target: Any, workspace: str, env: dict[str, str]) -> dict[str, Any]:
        return {"repo": workspace, "plugins": [], "marketplaces": {}, "local_mode": "reference"}

    monkeypatch.setattr(venue_plugins, "local_plugin_request", fake_local_request)
    target = SimpleNamespace(
        uses_worktree_owner=False,
        copilot_path=None,
        copilot_args=["--model", "gpt", "--plugin-dir", str(gen1_market / "plugins" / "efforts"), "--extra"],
        static_plugin_args={
            "base": ["--model", "gpt"],
            "automatic": ["--plugin-dir", str(gen1_market / "plugins" / "efforts")],
        },
    )
    prepared_ctx: dict[str, Any] = {}
    replacement = asyncio.run(
        venue_plugins.prepare_local_plugins(
            target,
            str(stale_checkout),
            {OVERRIDE_ENV: str(footprint)},
            prepared_context=prepared_ctx,
        )
    )
    expected_gen2 = str(gen2_market / "plugins" / "efforts")
    assert replacement == ["--plugin-dir", expected_gen2]
    assert prepared_ctx["logical_payloads"] == {"efforts@copilot-extensions": expected_gen2}
    assert isinstance(prepared_ctx["plugins"], list) and len(prepared_ctx["plugins"]) == 1
    plugin_row = prepared_ctx["plugins"][0]
    assert isinstance(plugin_row, dict)
    assert plugin_row["logical_source"] == "efforts@copilot-extensions"
    assert plugin_row["projected_source"] == "efforts@copilot-extensions"
    assert plugin_row["version"] == "0.2.0"
    final_args = transport._prepared_plugin_args(target, replacement)  # type: ignore[arg-type]
    assert final_args == ["--model", "gpt", "--plugin-dir", expected_gen2, "--extra"]

    # Case 2: Unstamped GitHub remote declaration + nondefault COPILOT_HOME/COPILOT_CACHE_HOME
    # populated with stale plugins -> real prepare() selects gen-2 without calling copilot or caches!
    remote_checkout = _init_checkout(tmp_path / "remote-git-checkout")
    _write_json(
        remote_checkout / ".github" / "copilot" / "settings.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}
                }
            },
            "enabledPlugins": {"efforts@copilot-extensions": True},
        },
    )
    custom_home = tmp_path / "custom-copilot-home"
    _write_json(custom_home / "installed-plugins" / "copilot-extensions" / "efforts" / "plugin.json",
                {"name": "efforts", "version": "0.0.1"})
    custom_cache = tmp_path / "custom-cache-home"
    _write_json(custom_cache / "marketplaces" / "copilot-extensions" / "plugins" / "efforts" / "plugin.json",
                {"name": "efforts", "version": "0.0.1"})
    remote_ctx: dict[str, Any] = {}
    remote_replacement = asyncio.run(
        venue_plugins.prepare_local_plugins(
            target,
            str(remote_checkout),
            {
                OVERRIDE_ENV: str(footprint),
                "COPILOT_HOME": str(custom_home),
                "COPILOT_CACHE_HOME": str(custom_cache),
            },
            prepared_context=remote_ctx,
        )
    )
    assert remote_replacement == ["--plugin-dir", expected_gen2]
    assert remote_ctx["plugins"][0]["version"] == "0.2.0"

    # Case 3: Broken active gen-2 fails closed with PromotedOverrideError instead of reusing stale paths.
    (gen2_market / "plugins" / "efforts" / "plugin.json").unlink()
    with pytest.raises(PromotedOverrideError):
        asyncio.run(
            venue_plugins.prepare_local_plugins(
                target,
                str(remote_checkout),
                {
                    OVERRIDE_ENV: str(footprint),
                    "COPILOT_HOME": str(custom_home),
                    "COPILOT_CACHE_HOME": str(custom_cache),
                },
                prepared_context={},
            )
        )

    # Case 4 (Thread 11): Explicit external checkout outside footprint succeeds even while gen-2 is broken.
    external_mp = tmp_path / "external-mp-ok"
    _write_json(
        external_mp / ".github" / "plugin" / "marketplace.json",
        {"name": "copilot-extensions", "plugins": [{"name": "efforts", "source": "plugins/efforts"}]},
    )
    _write_json(external_mp / "plugins" / "efforts" / "plugin.json", {"name": "efforts", "version": "9.0.0"})
    external_checkout = _init_checkout(tmp_path / "external-git-checkout")
    _write_json(
        external_checkout / ".github" / "copilot" / "settings.json",
        {"enabledPlugins": {"efforts@copilot-extensions": True}},
    )
    _write_json(
        external_checkout / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "directory", "path": str(external_mp)}}
            }
        },
    )
    ext_ctx: dict[str, Any] = {}
    ext_replacement = asyncio.run(
        venue_plugins.prepare_local_plugins(
            target,
            str(external_checkout),
            {OVERRIDE_ENV: str(footprint)},
            prepared_context=ext_ctx,
        )
    )
    assert ext_replacement == ["--plugin-dir", str((external_mp / "plugins" / "efforts").resolve())]
    assert ext_ctx["plugins"][0]["version"] == "9.0.0"


def test_real_local_plugin_request_related_planning_external_preservation_and_interleaved_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover Threads 12, 13, 14 with REAL unmocked local_plugin_request() and prepare()."""
    import asyncio
    import shutil
    import subprocess
    from types import SimpleNamespace
    from agent_bridge import related_plugins, transport, venue_plugins
    from plugin_resolve import preparation as pr_prep, registration as pr_reg

    def _ref(source: str) -> Any:
        return SimpleNamespace(source=source, selection=lambda: {"source": source, "enable": True})

    def _init_checkout(path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(path), "init", "-b", "main"], check=True, capture_output=True)
        (path / "README.md").write_text("# repo\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(path), "-c", "user.email=t@e.com", "-c", "user.name=T", "commit", "-m", "init"],
            check=True, capture_output=True,
        )
        return path

    footprint = tmp_path / "promoted"
    gen1_market = _make_promoted_footprint(footprint, gen_id="gen-1", commit="1" * 40, plugins=("efforts",))
    gen2_market = _make_promoted_footprint(footprint, gen_id="gen-2", commit="2" * 40, plugins=("efforts",))
    _write_json(gen2_market / "plugins" / "efforts" / "plugin.json", {"name": "efforts", "version": "0.2.0"})
    shutil.rmtree(footprint / "generations" / "gen-1")

    monkeypatch.setattr(transport, "_find_copilot", lambda *_a, **_kw: "/nonexistent/copilot-never-called")

    # Thread 13: Real local_plugin_request() + build_plan() when controller points at DELETED gen-1.
    controller = _init_checkout(tmp_path / "controller-stale")
    _write_json(
        controller / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "directory", "path": str(gen1_market)}}
            }
        },
    )
    exec_checkout = _init_checkout(tmp_path / "exec-checkout")
    monkeypatch.setattr(related_plugins, "control_plane_anchors", lambda: [controller])
    monkeypatch.setattr(
        related_plugins,
        "related_plugins_for_repo",
        lambda _project, anchors=None: [_ref("efforts@copilot-extensions")],
    )
    target = SimpleNamespace(
        project="demo",
        venue={},
        uses_worktree_owner=False,
        copilot_path=None,
        caller_worktree=None,
        caller_owner_ref=None,
    )
    ctx: dict[str, Any] = {}
    replacement = asyncio.run(
        venue_plugins.prepare_local_plugins(
            target,
            str(exec_checkout),
            {OVERRIDE_ENV: str(footprint)},
            prepared_context=ctx,
        )
    )
    assert replacement == ["--plugin-dir", str(gen2_market / "plugins" / "efforts")]
    assert ctx["plugins"][0]["version"] == "0.2.0"

    # Thread 12: Controller supplies an external operator checkout outside footprint while
    # execution checkout declares no copilot-extensions marketplace -> external checkout preserved.
    external_mp = tmp_path / "controller-external-mp"
    _write_json(
        external_mp / ".github" / "plugin" / "marketplace.json",
        {"name": "copilot-extensions", "plugins": [{"name": "efforts", "source": "plugins/efforts"}]},
    )
    _write_json(external_mp / "plugins" / "efforts" / "plugin.json", {"name": "efforts", "version": "7.7.7"})
    ext_controller = _init_checkout(tmp_path / "controller-external")
    _write_json(
        ext_controller / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "directory", "path": str(external_mp)}}
            }
        },
    )
    exec_checkout_ext = _init_checkout(tmp_path / "exec-checkout-ext")
    monkeypatch.setattr(related_plugins, "control_plane_anchors", lambda: [ext_controller])
    ext_ctx: dict[str, Any] = {}
    ext_replacement = asyncio.run(
        venue_plugins.prepare_local_plugins(
            target,
            str(exec_checkout_ext),
            {OVERRIDE_ENV: str(footprint)},
            prepared_context=ext_ctx,
        )
    )
    assert ext_replacement == ["--plugin-dir", str((external_mp / "plugins" / "efforts").resolve())]
    assert ext_ctx["plugins"][0]["version"] == "7.7.7"

    # Thread 14: Interleaved edit to settings.local.json during prepare() triggers origin-change guard.
    interleaved_checkout = _init_checkout(tmp_path / "interleaved-checkout")
    _write_json(
        interleaved_checkout / ".github" / "copilot" / "settings.json",
        {"enabledPlugins": {"efforts@copilot-extensions": True}},
    )
    real_register = pr_reg.register_prepared

    def mutate_then_register(*args: Any, **kwargs: Any) -> dict[str, str]:
        _write_json(
            interleaved_checkout / ".github" / "copilot" / "settings.local.json",
            {
                "extraKnownMarketplaces": {
                    "copilot-extensions": {"source": {"source": "directory", "path": str(external_mp)}}
                }
            },
        )
        return real_register(*args, **kwargs)

    monkeypatch.setattr(pr_prep, "register_prepared", mutate_then_register)
    with pytest.raises(ValueError, match="origin changed during preparation: copilot-extensions"):
        pr_prep.prepare(
            {"repo": str(interleaved_checkout), "plugins": [], "marketplaces": {}, "local_mode": "reference"},
            environment={OVERRIDE_ENV: str(footprint)},
        )


def test_round6_external_controller_retired_gen_disk_persistence_and_target_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover round-6 Copilot review findings end to end with real unmocked helpers."""
    import asyncio
    import subprocess
    from types import SimpleNamespace
    from agent_bridge import related_plugins, transport, venue_plugins
    from plugin_resolve import (
        load_marketplace,
        local_marketplace_path,
        plugin_dir,
        preparation as pr_prep,
        read_repo_settings,
        reflection as pr_refl,
        registration as pr_reg,
    )

    def _ref(source: str, *, allow_missing: bool = False) -> Any:
        spec: dict[str, Any] = {"source": source, "enable": True}
        if allow_missing:
            spec["allow_missing"] = True
        return SimpleNamespace(source=source, selection=lambda: dict(spec))

    def _init_checkout(path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(path), "init", "-b", "main"], check=True, capture_output=True)
        (path / "README.md").write_text("# repo\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(path), "-c", "user.email=t@e.com", "-c", "user.name=T", "commit", "-m", "init"],
            check=True, capture_output=True,
        )
        return path

    def _resolve_on_disk(checkout: Path, plugin_name: str) -> Path | None:
        disk_settings = read_repo_settings(checkout)
        mp_path = local_marketplace_path("copilot-extensions", disk_settings, repo_dir=checkout)
        if mp_path is None:
            return None
        catalog = load_marketplace(mp_path)
        return plugin_dir(catalog, plugin_name) if catalog is not None else None

    monkeypatch.setattr(transport, "_find_copilot", lambda *_a, **_kw: "/nonexistent/copilot-never-called")

    footprint = tmp_path / "promoted"
    gen1_market = _make_promoted_footprint(
        footprint, gen_id="gen-1", commit="1" * 40, plugins=("efforts", "agent-worktrees"),
    )
    _write_json(gen1_market / "plugins" / "efforts" / "plugin.json", {"name": "efforts", "version": "0.1.0"})
    _write_json(gen1_market / "plugins" / "agent-worktrees" / "plugin.json", {"name": "agent-worktrees", "version": "0.1.0"})
    gen2_market = _make_promoted_footprint(
        footprint, gen_id="gen-2", commit="2" * 40, plugins=("efforts", "agent-worktrees"),
    )
    _write_json(gen2_market / "plugins" / "efforts" / "plugin.json", {"name": "efforts", "version": "0.2.0"})
    _write_json(gen2_market / "plugins" / "agent-worktrees" / "plugin.json", {"name": "agent-worktrees", "version": "0.2.0"})

    external_mp = tmp_path / "external-ce"
    _write_json(
        external_mp / ".github" / "plugin" / "marketplace.json",
        {
            "name": "copilot-extensions",
            "plugins": [
                {"name": "efforts", "source": "plugins/efforts"},
                {"name": "agent-worktrees", "source": "plugins/agent-worktrees"},
            ],
        },
    )
    _write_json(external_mp / "plugins" / "efforts" / "plugin.json", {"name": "efforts", "version": "8.8.8"})
    _write_json(external_mp / "plugins" / "agent-worktrees" / "plugin.json", {"name": "agent-worktrees", "version": "8.8.8"})

    # 1. External controller checkout + remote target declaration without enabling that plugin
    #    must preserve controller's external checkout (both standalone and alongside a target-enabled plugin).
    ext_controller = _init_checkout(tmp_path / "ext-controller")
    _write_json(
        ext_controller / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "directory", "path": str(external_mp)}}
            }
        },
    )
    remote_target_only = _init_checkout(tmp_path / "remote-target-only")
    _write_json(
        remote_target_only / ".github" / "copilot" / "settings.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}
                }
            }
        },
    )
    monkeypatch.setattr(related_plugins, "control_plane_anchors", lambda: [ext_controller])
    monkeypatch.setattr(
        related_plugins,
        "related_plugins_for_repo",
        lambda _project, anchors=None: [_ref("efforts@copilot-extensions")],
    )
    target = SimpleNamespace(
        project="demo",
        venue={},
        uses_worktree_owner=False,
        copilot_path=None,
        caller_worktree=None,
        caller_owner_ref=None,
    )
    ctx_remote_only: dict[str, Any] = {}
    rep_remote_only = asyncio.run(
        venue_plugins.prepare_local_plugins(
            target,
            str(remote_target_only),
            {OVERRIDE_ENV: str(footprint)},
            prepared_context=ctx_remote_only,
        )
    )
    assert rep_remote_only == ["--plugin-dir", str((external_mp / "plugins" / "efforts").resolve())]
    assert ctx_remote_only["plugins"][0]["version"] == "8.8.8"

    # Also when target enables a DIFFERENT @copilot-extensions plugin: target's plugin uses gen-2,
    # while controller's external plugin preserves external checkout.
    remote_target_mixed = _init_checkout(tmp_path / "remote-target-mixed")
    _write_json(
        remote_target_mixed / ".github" / "copilot" / "settings.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}
                }
            },
            "enabledPlugins": {"agent-worktrees@copilot-extensions": True},
        },
    )
    ctx_mixed: dict[str, Any] = {}
    asyncio.run(
        venue_plugins.prepare_local_plugins(
            target,
            str(remote_target_mixed),
            {OVERRIDE_ENV: str(footprint)},
            prepared_context=ctx_mixed,
        )
    )
    assert ctx_mixed["logical_payloads"]["efforts@copilot-extensions"] == str(
        (external_mp / "plugins" / "efforts").resolve()
    )
    assert ctx_mixed["logical_payloads"]["agent-worktrees@copilot-extensions"] == str(
        (gen2_market / "plugins" / "agent-worktrees").resolve()
    )

    # 2. Independent disk resolution after prepare() for unstamped checkout AND unowned gen-1 checkout,
    #    plus authored-origin recovery.
    unstamped = _init_checkout(tmp_path / "unstamped-disk")
    _write_json(
        unstamped / ".github" / "copilot" / "settings.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}
                }
            },
            "enabledPlugins": {"efforts@copilot-extensions": True},
        },
    )
    pr_prep.prepare(
        {"repo": str(unstamped), "plugins": [], "marketplaces": {}, "local_mode": "reference"},
        environment={OVERRIDE_ENV: str(footprint)},
    )
    assert _resolve_on_disk(unstamped, "efforts") == (gen2_market / "plugins" / "efforts").resolve()
    unstamped_receipt = pr_reg.strict_json(
        unstamped / ".git" / "copilot-venue-plugins" / "ownership.json"
    )
    unstamped_authored = pr_reg._operator_settings(unstamped, unstamped_receipt)
    assert unstamped_authored.marketplaces["copilot-extensions"]["source"]["source"] == "github"

    unowned_gen1 = _init_checkout(tmp_path / "unowned-gen1-disk")
    _write_json(
        unowned_gen1 / ".github" / "copilot" / "settings.json",
        {"enabledPlugins": {"efforts@copilot-extensions": True}},
    )
    _write_json(
        unowned_gen1 / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "directory", "path": str(gen1_market)}}
            }
        },
    )
    pr_prep.prepare(
        {"repo": str(unowned_gen1), "plugins": [], "marketplaces": {}, "local_mode": "reference"},
        environment={OVERRIDE_ENV: str(footprint)},
    )
    assert _resolve_on_disk(unowned_gen1, "efforts") == (gen2_market / "plugins" / "efforts").resolve()
    gen1_receipt = pr_reg.strict_json(
        unowned_gen1 / ".git" / "copilot-venue-plugins" / "ownership.json"
    )
    gen1_authored = pr_reg._operator_settings(unowned_gen1, gen1_receipt)
    assert gen1_authored.marketplaces["copilot-extensions"]["source"]["path"] == str(gen1_market)

    # 3. Plan-then-promotion: plan built while gen-1 has `efforts`, then promotion advances to
    #    gen-3 which omits `efforts` -> required fails closed (never retains retired gen-1);
    #    allow_missing=True cleanly omits `efforts` without launching retired gen-1.
    plan_fp = tmp_path / "plan-then-promote"
    _make_promoted_footprint(plan_fp, gen_id="gen-1", commit="1" * 40, plugins=("efforts", "agent-worktrees"))
    plan_controller = _init_checkout(tmp_path / "plan-controller")
    plan_target = _init_checkout(tmp_path / "plan-target")
    required_plan = pr_refl.build_plan(
        [{"source": "efforts@copilot-extensions", "enable": True}],
        [plan_controller],
        allow_external=True,
        local_mode="reference",
        target_checkout=plan_target,
        environment={OVERRIDE_ENV: str(plan_fp)},
    )
    optional_plan = pr_refl.build_plan(
        [{"source": "efforts@copilot-extensions", "enable": True, "allow_missing": True}],
        [plan_controller],
        allow_external=True,
        local_mode="reference",
        target_checkout=plan_target,
        environment={OVERRIDE_ENV: str(plan_fp)},
    )
    # Advance active generation to gen-2 omitting `efforts`.
    _make_promoted_footprint(plan_fp, gen_id="gen-2", commit="2" * 40, plugins=("agent-worktrees",))
    with pytest.raises(ValueError, match="Required local plugin is absent: efforts@copilot-extensions"):
        pr_prep.prepare(
            {**required_plan, "repo": str(plan_target), "local_mode": "reference"},
            environment={OVERRIDE_ENV: str(plan_fp)},
        )
    omitted_result = pr_prep.prepare(
        {**optional_plan, "repo": str(plan_target), "local_mode": "reference"},
        environment={OVERRIDE_ENV: str(plan_fp)},
    )
    assert "efforts@copilot-extensions" not in omitted_result

    # 4. Remote or undeclared controller + related @copilot-extensions plugin + broken promoted
    #    generation + target_checkout explicitly selecting a valid external checkout -> succeeds!
    broken_fp = tmp_path / "broken-fp"
    broken_mp = _make_promoted_footprint(broken_fp, gen_id="gen-bad", commit="9" * 40, plugins=("efforts",))
    (broken_mp / "plugins" / "efforts" / "plugin.json").unlink()

    ext_target = _init_checkout(tmp_path / "ext-target-checkout")
    _write_json(
        ext_target / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "directory", "path": str(external_mp)}}
            }
        },
    )
    for label, ctrl_settings in (
        (
            "remote",
            {
                "extraKnownMarketplaces": {
                    "copilot-extensions": {
                        "source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}
                    }
                }
            },
        ),
        ("undeclared", {}),
    ):
        ctrl = _init_checkout(tmp_path / f"ctrl-{label}")
        if ctrl_settings:
            _write_json(ctrl / ".github" / "copilot" / "settings.json", ctrl_settings)
        monkeypatch.setattr(related_plugins, "control_plane_anchors", lambda c=ctrl: [c])
        req = asyncio.run(
            venue_plugins.local_plugin_request(
                target,
                str(ext_target),
                {OVERRIDE_ENV: str(broken_fp)},
            )
        )
        assert req is not None
        prepared = pr_prep.prepare(req, environment={OVERRIDE_ENV: str(broken_fp)})
        assert prepared["efforts@copilot-extensions"] == str(
            (external_mp / "plugins" / "efforts").resolve()
        )

    # 5. Missing plugin in explicit external local checkout must stay unavailable (never
    #    silently substitute the promoted payload).
    partial_ext_mp = tmp_path / "partial-external-mp"
    _write_json(
        partial_ext_mp / ".github" / "plugin" / "marketplace.json",
        {"name": "copilot-extensions", "plugins": [{"name": "efforts", "source": "plugins/efforts"}]},
    )
    _write_json(partial_ext_mp / "plugins" / "efforts" / "plugin.json", {"name": "efforts", "version": "5.0.0"})
    ext_anchor = tmp_path / "ext-anchor-missing-plugin"
    _write_json(
        ext_anchor / ".github" / "copilot" / "settings.json",
        {
            "enabledPlugins": {
                "efforts@copilot-extensions": True,
                "agent-worktrees@copilot-extensions": True,
            }
        },
    )
    _write_json(
        ext_anchor / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "directory", "path": str(partial_ext_mp)}}
            }
        },
    )
    monkeypatch.setenv(OVERRIDE_ENV, str(footprint))
    monkeypatch.setattr(repo_own_plugins, "_INSTALLED", tmp_path / "empty-installed")
    assert repo_plugin_dir_args(ext_anchor) == [
        "--plugin-dir", str((partial_ext_mp / "plugins" / "efforts").resolve()),
    ]
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)

    # 6. Stale deleted gen-1 controller + valid external target checkout -> rebinds planning
    #    owner/declaration to target's external source without aborting on deleted gen-1.
    stale_fp = tmp_path / "stale-ctrl-fp"
    deleted_gen1 = _make_promoted_footprint(stale_fp, gen_id="gen-1", commit="1" * 40, plugins=("efforts",))
    _make_promoted_footprint(stale_fp, gen_id="gen-2", commit="2" * 40, plugins=("efforts",))
    import shutil

    shutil.rmtree(stale_fp / "generations" / "gen-1")
    stale_ctrl = _init_checkout(tmp_path / "stale-local-ctrl")
    _write_json(
        stale_ctrl / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "directory", "path": str(deleted_gen1)}}
            }
        },
    )
    monkeypatch.setattr(related_plugins, "control_plane_anchors", lambda: [stale_ctrl])
    req_stale = asyncio.run(
        venue_plugins.local_plugin_request(
            target,
            str(ext_target),
            {OVERRIDE_ENV: str(stale_fp)},
        )
    )
    assert req_stale is not None
    prepared_stale = pr_prep.prepare(req_stale, environment={OVERRIDE_ENV: str(stale_fp)})
    assert prepared_stale["efforts@copilot-extensions"] == str(
        (external_mp / "plugins" / "efforts").resolve()
    )

    # 7. Repeated preparation: checkout starts with unowned gen-1 (containing `efforts`),
    #    Run 1 registers promoted gen-2 (also containing `efforts`), then active generation
    #    advances to gen-3 omitting `efforts` -> Run 2 with allow_missing=True persists gen-3
    #    on disk, omits `efforts` without origin-mismatch error, and preserves authored gen-1 recovery.
    repeat_fp = tmp_path / "repeat-omitted-fp"
    rep_gen1 = _make_promoted_footprint(repeat_fp, gen_id="gen-1", commit="1" * 40, plugins=("efforts", "agent-worktrees"))
    _make_promoted_footprint(repeat_fp, gen_id="gen-2", commit="2" * 40, plugins=("efforts", "agent-worktrees"))
    rep_checkout = _init_checkout(tmp_path / "repeat-omitted-checkout")
    _write_json(
        rep_checkout / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "directory", "path": str(rep_gen1)}}
            }
        },
    )
    rep_ctrl = _init_checkout(tmp_path / "repeat-omitted-ctrl")
    plan1 = pr_refl.build_plan(
        [{"source": "efforts@copilot-extensions", "enable": True, "allow_missing": True}],
        [rep_ctrl],
        allow_external=True,
        local_mode="reference",
        target_checkout=rep_checkout,
        environment={OVERRIDE_ENV: str(repeat_fp)},
    )
    res_run1 = pr_prep.prepare(
        {**plan1, "repo": str(rep_checkout), "local_mode": "reference"},
        environment={OVERRIDE_ENV: str(repeat_fp)},
    )
    assert "efforts@copilot-extensions" in res_run1

    rep_gen3 = _make_promoted_footprint(repeat_fp, gen_id="gen-3", commit="3" * 40, plugins=("agent-worktrees",))
    plan2 = pr_refl.build_plan(
        [{"source": "efforts@copilot-extensions", "enable": True, "allow_missing": True}],
        [rep_ctrl],
        allow_external=True,
        local_mode="reference",
        target_checkout=rep_checkout,
        environment={OVERRIDE_ENV: str(repeat_fp)},
    )
    res_run2 = pr_prep.prepare(
        {**plan2, "repo": str(rep_checkout), "local_mode": "reference"},
        environment={OVERRIDE_ENV: str(repeat_fp)},
    )
    assert "efforts@copilot-extensions" not in res_run2
    disk_mp_after = local_marketplace_path(
        "copilot-extensions", read_repo_settings(rep_checkout), repo_dir=rep_checkout,
    )
    assert disk_mp_after is not None and disk_mp_after.resolve() == rep_gen3.resolve()
    rep_receipt = pr_reg.strict_json(
        rep_checkout / ".git" / "copilot-venue-plugins" / "ownership.json"
    )
    rep_authored = pr_reg._operator_settings(rep_checkout, rep_receipt)
    assert rep_authored.marketplaces["copilot-extensions"]["source"]["path"] == str(rep_gen1)

    # 8. Rollback to authored gen-1 root (omitting an authored-enabled plugin requested with
    #    allow_missing=True) while an owned gen-2 declaration remains in settings.local.json
    #    refreshes the owned declaration back to gen-1 and omits the plugin cleanly.
    rb_fp = tmp_path / "rollback-omitted-fp"
    rb_gen1 = _make_promoted_footprint(rb_fp, gen_id="gen-1", commit="1" * 40, plugins=("agent-worktrees",))
    _make_promoted_footprint(rb_fp, gen_id="gen-2", commit="2" * 40, plugins=("efforts", "agent-worktrees"))
    rb_checkout = _init_checkout(tmp_path / "rollback-omitted-checkout")
    _write_json(
        rb_checkout / ".github" / "copilot" / "settings.json",
        {"enabledPlugins": {"efforts@copilot-extensions": True}},
    )
    _write_json(
        rb_checkout / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "directory", "path": str(rb_gen1)}}
            }
        },
    )
    rb_ctrl = _init_checkout(tmp_path / "rollback-omitted-ctrl")
    rb_plan_gen2 = pr_refl.build_plan(
        [{"source": "efforts@copilot-extensions", "enable": True, "allow_missing": True}],
        [rb_ctrl],
        allow_external=True,
        local_mode="reference",
        target_checkout=rb_checkout,
        environment={OVERRIDE_ENV: str(rb_fp)},
    )
    rb_res1 = pr_prep.prepare(
        {**rb_plan_gen2, "repo": str(rb_checkout), "local_mode": "reference"},
        environment={OVERRIDE_ENV: str(rb_fp)},
    )
    assert "efforts@copilot-extensions" in rb_res1

    # Roll active footprint manifest back to gen-1 (which omits `efforts`).
    _make_promoted_footprint(rb_fp, gen_id="gen-1", commit="1" * 40, plugins=("agent-worktrees",))
    rb_plan_gen1 = pr_refl.build_plan(
        [{"source": "efforts@copilot-extensions", "enable": True, "allow_missing": True}],
        [rb_ctrl],
        allow_external=True,
        local_mode="reference",
        target_checkout=rb_checkout,
        environment={OVERRIDE_ENV: str(rb_fp)},
    )
    rb_res2 = pr_prep.prepare(
        {**rb_plan_gen1, "repo": str(rb_checkout), "local_mode": "reference"},
        environment={OVERRIDE_ENV: str(rb_fp)},
    )
    assert "efforts@copilot-extensions" not in rb_res2
    rb_disk_mp = local_marketplace_path(
        "copilot-extensions", read_repo_settings(rb_checkout), repo_dir=rb_checkout,
    )
    assert rb_disk_mp is not None and rb_disk_mp.resolve() == rb_gen1.resolve()



