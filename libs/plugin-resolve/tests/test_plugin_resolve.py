"""Tests for plugin_resolve -- Copilot CLI + Claude plugin resolution."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest
from plugin_resolve.marketplace import Marketplace

from plugin_resolve import (
    MarketplaceSourceKind,
    load_marketplace,
    marketplace_manifest_path,
    marketplace_source_kind,
    plugin_dir,
    read_repo_settings,
    resolve_repo_plugins,
    split_source,
)


def _w(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


# ---------------------------------------------------------------------------
# read_repo_settings -- native-first, Claude fallback.
# ---------------------------------------------------------------------------

def test_settings_native_only(tmp_path: Path) -> None:
    _w(tmp_path / ".github" / "copilot" / "settings.json", {
        "extraKnownMarketplaces": {"mp": {"source": {"source": "directory", "path": "./.ai"}}},
        "enabledPlugins": {"a@mp": True, "off@mp": False},
    })
    s = read_repo_settings(tmp_path)
    assert s.enabled == {"a@mp": True, "off@mp": False}
    assert "mp" in s.marketplaces
    assert s.enabled_sources() == ["a@mp"]


def test_settings_claude_fallback(tmp_path: Path) -> None:
    _w(tmp_path / ".claude" / "settings.json", {
        "extraKnownMarketplaces": {"spo": {"source": {"source": "directory", "path": "./.ai"}}},
        "enabledPlugins": {"cps@spo": True},
    })
    s = read_repo_settings(tmp_path)
    assert s.enabled["cps@spo"] is True
    assert "spo" in s.marketplaces


def test_settings_native_wins_over_claude(tmp_path: Path) -> None:
    _w(tmp_path / ".claude" / "settings.json", {"enabledPlugins": {"cap@mp": False}})
    _w(tmp_path / ".github" / "copilot" / "settings.json", {"enabledPlugins": {"cap@mp": True}})
    s = read_repo_settings(tmp_path)
    assert s.enabled["cap@mp"] is True  # native wins


def test_settings_local_overrides_base(tmp_path: Path) -> None:
    _w(tmp_path / ".claude" / "settings.json", {"enabledPlugins": {"cap@mp": False}})
    _w(tmp_path / ".claude" / "settings.local.json", {"enabledPlugins": {"cap@mp": True}})
    s = read_repo_settings(tmp_path)
    assert s.enabled["cap@mp"] is True


def test_settings_missing_is_empty(tmp_path: Path) -> None:
    s = read_repo_settings(tmp_path / "nope")
    assert s.enabled == {} and s.marketplaces == {}


def test_settings_non_boolean_enablement_is_not_truthy(tmp_path: Path) -> None:
    _w(
        tmp_path / ".github" / "copilot" / "settings.json",
        {"enabledPlugins": {"quoted@mp": "false", "numeric@mp": 1}},
    )
    assert read_repo_settings(tmp_path).enabled == {}


def test_marketplace_source_classification_is_typed() -> None:
    settings = read_repo_settings(Path("missing"))
    settings.marketplaces.update(
        {
            "local": {"source": {"source": "directory", "path": "./.ai"}},
            "remote": {"source": {"source": "github", "repo": "owner/repo"}},
            "bad": {"source": {"source": "unsupported"}},
        }
    )
    assert (
        marketplace_source_kind("local", settings)
        is MarketplaceSourceKind.LOCAL
    )
    assert (
        marketplace_source_kind("remote", settings)
        is MarketplaceSourceKind.REMOTE
    )
    assert (
        marketplace_source_kind("bad", settings)
        is MarketplaceSourceKind.INVALID
    )


def test_split_source() -> None:
    assert split_source("name@market") == ("name", "market")
    assert split_source("bare") == ("bare", "")
    assert split_source("") == ("", "")


# ---------------------------------------------------------------------------
# Marketplace manifest location + plugin-dir resolution.
# ---------------------------------------------------------------------------

def _make_ai_marketplace(root: Path, name: str, plugin: str) -> None:
    """The `.ai` / SPO.Core layout: manifest at .claude-plugin, plugin under root."""
    _w(root / ".claude-plugin" / "marketplace.json", {
        "name": name,
        "plugins": [{"name": plugin, "source": f"./{plugin}"}],
    })
    _w(root / plugin / ".claude-plugin" / "plugin.json", {"name": plugin})


def _make_native_marketplace(root: Path, name: str, plugin: str) -> None:
    """The Copilot-native layout: manifest at .github/plugin, plugin.json at root."""
    _w(root / ".github" / "plugin" / "marketplace.json", {
        "name": name,
        "plugins": [{"name": plugin, "source": f"plugins/{plugin}"}],
    })
    _w(root / "plugins" / plugin / "plugin.json", {"name": plugin})


def test_manifest_path_prefers_native(tmp_path: Path) -> None:
    _w(tmp_path / ".github" / "plugin" / "marketplace.json", {"name": "n", "plugins": []})
    _w(tmp_path / ".claude-plugin" / "marketplace.json", {"name": "c", "plugins": []})
    assert marketplace_manifest_path(tmp_path) == (
        tmp_path / ".github" / "plugin" / "marketplace.json"
    )


def test_load_ai_marketplace_and_plugin_dir(tmp_path: Path) -> None:
    _make_ai_marketplace(tmp_path, "dotfiles-plugins", "generating-connect")
    mp = load_marketplace(tmp_path)
    assert mp is not None and mp.name == "dotfiles-plugins"
    d = plugin_dir(mp, "generating-connect")
    assert d == (tmp_path / "generating-connect").resolve()


def test_load_native_marketplace_and_plugin_dir(tmp_path: Path) -> None:
    _make_native_marketplace(tmp_path, "mp", "hello")
    mp = load_marketplace(tmp_path)
    assert mp is not None
    assert plugin_dir(mp, "hello") == (tmp_path / "plugins" / "hello").resolve()


def test_plugin_root_prefix(tmp_path: Path) -> None:
    _w(tmp_path / ".claude-plugin" / "marketplace.json", {
        "name": "mp",
        "metadata": {"pluginRoot": "./plugins"},
        "plugins": [{"name": "p", "source": "p"}],  # -> ./plugins/p
    })
    _w(tmp_path / "plugins" / "p" / ".claude-plugin" / "plugin.json", {"name": "p"})
    mp = cast(Marketplace, load_marketplace(tmp_path))
    assert plugin_dir(mp, "p") == (tmp_path / "plugins" / "p").resolve()


def test_object_source_is_not_local(tmp_path: Path) -> None:
    _w(tmp_path / ".claude-plugin" / "marketplace.json", {
        "name": "mp",
        "plugins": [{"name": "remote", "source": {"source": "github", "repo": "o/r"}}],
    })
    mp = cast(Marketplace, load_marketplace(tmp_path))
    assert plugin_dir(mp, "remote") is None


def test_plugin_dir_none_without_manifest(tmp_path: Path) -> None:
    _w(tmp_path / ".claude-plugin" / "marketplace.json", {
        "name": "mp",
        "plugins": [{"name": "p", "source": "./p"}],
    })
    # no ./p/plugin.json created
    mp = cast(Marketplace, load_marketplace(tmp_path))
    assert plugin_dir(mp, "p") is None


def test_load_marketplace_missing(tmp_path: Path) -> None:
    assert load_marketplace(tmp_path / "nope") is None


def test_marketplace_name_must_be_a_string(tmp_path: Path) -> None:
    _w(
        tmp_path / ".claude-plugin" / "marketplace.json",
        {"name": 123, "plugins": []},
    )
    assert load_marketplace(tmp_path) is None


def test_plugin_entry_name_must_be_a_string(tmp_path: Path) -> None:
    _w(
        tmp_path / ".claude-plugin" / "marketplace.json",
        {"name": "mp", "plugins": [{"name": 123, "source": "p"}]},
    )
    _w(tmp_path / "p" / "plugin.json", {"name": "123"})
    mp = load_marketplace(tmp_path)
    assert mp is not None
    assert mp.plugins == {}
    assert plugin_dir(mp, "123") is None


def test_plugin_source_cannot_escape_marketplace(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    market = tmp_path / "market"
    _w(outside / "plugin.json", {"name": "p"})
    _w(
        market / ".claude-plugin" / "marketplace.json",
        {
            "name": "mp",
            "plugins": [{"name": "p", "source": "../../outside"}],
        },
    )
    mp = cast(Marketplace, load_marketplace(market))
    assert plugin_dir(mp, "p") is None


def test_plugin_root_cannot_escape_marketplace(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    market = tmp_path / "market"
    _w(outside / "p" / "plugin.json", {"name": "p"})
    _w(
        market / ".claude-plugin" / "marketplace.json",
        {
            "name": "mp",
            "metadata": {"pluginRoot": "../../outside"},
            "plugins": [{"name": "p", "source": "p"}],
        },
    )
    mp = cast(Marketplace, load_marketplace(market))
    assert plugin_dir(mp, "p") is None


def test_plugin_symlink_cannot_escape_marketplace(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    market = tmp_path / "market"
    _w(outside / "plugin.json", {"name": "p"})
    _w(
        market / ".claude-plugin" / "marketplace.json",
        {"name": "mp", "plugins": [{"name": "p", "source": "p"}]},
    )
    try:
        (market / "p").symlink_to(outside, target_is_directory=True)
    except OSError:
        return
    mp = cast(Marketplace, load_marketplace(market))
    assert plugin_dir(mp, "p") is None


def test_plugin_manifest_name_must_match_marketplace_entry(tmp_path: Path) -> None:
    _w(
        tmp_path / ".claude-plugin" / "marketplace.json",
        {"name": "mp", "plugins": [{"name": "p", "source": "p"}]},
    )
    _w(tmp_path / "p" / "plugin.json", {"name": "other"})
    mp = cast(Marketplace, load_marketplace(tmp_path))
    assert plugin_dir(mp, "p") is None


def test_duplicate_plugin_name_is_ambiguous(tmp_path: Path) -> None:
    _w(
        tmp_path / ".claude-plugin" / "marketplace.json",
        {
            "name": "mp",
            "plugins": [
                {"name": "p", "source": "first"},
                {"name": "p", "source": "second"},
            ],
        },
    )
    _w(tmp_path / "first" / "plugin.json", {"name": "p"})
    _w(tmp_path / "second" / "plugin.json", {"name": "p"})
    mp = load_marketplace(tmp_path)
    assert mp is not None and mp.duplicates == frozenset({"p"})
    assert plugin_dir(mp, "p") is None


# ---------------------------------------------------------------------------
# resolve_repo_plugins -- the high-level answer.
# ---------------------------------------------------------------------------

def test_resolve_repo_plugins_ai_directory(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _make_ai_marketplace(repo / ".ai", "dotfiles-plugins", "generating-connect")
    _w(repo / ".github" / "copilot" / "settings.json", {
        "extraKnownMarketplaces": {
            "dotfiles-plugins": {"source": {"source": "directory", "path": "./.ai"}},
        },
        "enabledPlugins": {"generating-connect@dotfiles-plugins": True},
    })
    res = resolve_repo_plugins(repo)
    assert "generating-connect@dotfiles-plugins" in res.resolved
    assert res.resolved["generating-connect@dotfiles-plugins"] == (
        (repo / ".ai" / "generating-connect").resolve()
    )
    assert res.unresolved == []


def test_resolve_repo_plugins_claude_settings(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _make_ai_marketplace(repo / ".ai", "spo", "cps")
    _w(repo / ".claude" / "settings.json", {
        "extraKnownMarketplaces": {"spo": {"source": {"source": "directory", "path": "./.ai"}}},
        "enabledPlugins": {"cps@spo": True},
    })
    res = resolve_repo_plugins(repo)
    assert res.resolved["cps@spo"] == (repo / ".ai" / "cps").resolve()


def test_resolve_repo_plugins_requires_marketplace_identity(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _make_ai_marketplace(repo / ".ai", "other", "p")
    _w(
        repo / ".github" / "copilot" / "settings.json",
        {
            "extraKnownMarketplaces": {
                "expected": {
                    "source": {"source": "directory", "path": "./.ai"}
                }
            },
            "enabledPlugins": {"p@expected": True},
        },
    )
    result = resolve_repo_plugins(repo)
    assert result.resolved == {}
    assert result.unresolved == ["p@expected"]


@pytest.mark.parametrize("manifest_name", ["canonical", "wrong", "", None, 17])
def test_local_registration_manifest_mapping_is_exact(tmp_path: Path, manifest_name: object) -> None:
    repo = tmp_path / "repo"
    _make_ai_marketplace(repo / ".ai", "canonical", "p")
    settings = {
        "extraKnownMarketplaces": {
            "local-id": {
                "source": {
                    "source": "directory",
                    "path": "./.ai",
                    "stableId": "local-id",
                    "manifestName": manifest_name,
                }
            }
        },
        "enabledPlugins": {"p@local-id": True, "disabled@local-id": False},
    }
    _w(repo / ".github" / "copilot" / "settings.json", settings)
    before = (repo / ".github" / "copilot" / "settings.json").read_bytes()

    result = resolve_repo_plugins(repo)

    if manifest_name == "canonical":
        assert result.resolved == {"p@local-id": (repo / ".ai" / "p").resolve()}
        assert result.unresolved == []
    else:
        assert result.resolved == {}
        assert result.unresolved == ["p@local-id"]
    assert (repo / ".github" / "copilot" / "settings.json").read_bytes() == before


def test_stable_id_alone_does_not_bypass_manifest_identity(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _make_ai_marketplace(repo / ".ai", "canonical", "p")
    _w(repo / ".github" / "copilot" / "settings.json", {
        "extraKnownMarketplaces": {
            "local-id": {
                "source": {
                    "source": "directory", "path": "./.ai", "stableId": "local-id",
                }
            }
        },
        "enabledPlugins": {"p@local-id": True},
    })
    result = resolve_repo_plugins(repo)
    assert result.resolved == {}
    assert result.unresolved == ["p@local-id"]


def test_resolve_repo_plugins_remote_is_unresolved(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _w(repo / ".github" / "copilot" / "settings.json", {
        "extraKnownMarketplaces": {"gh": {"source": {"source": "github", "repo": "o/r"}}},
        "enabledPlugins": {"x@gh": True},
    })
    res = resolve_repo_plugins(repo)
    assert res.resolved == {}
    assert res.unresolved == ["x@gh"]


def test_resolve_repo_plugins_disabled_skipped(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _make_ai_marketplace(repo / ".ai", "mp", "p")
    _w(repo / ".github" / "copilot" / "settings.json", {
        "extraKnownMarketplaces": {"mp": {"source": {"source": "directory", "path": "./.ai"}}},
        "enabledPlugins": {"p@mp": False},
    })
    res = resolve_repo_plugins(repo)
    assert res.resolved == {} and res.unresolved == []


# ---------------------------------------------------------------------------
# Regression / characterization: transient namespace-package shadowing
# (copilot-extensions#3999, recurrence of #2174).
#
# install.ps1's `Invoke-VenvPackageInstall` reinstalls this vendored library
# in place into the CURRENTLY-ACTIVE versioned runtime slot (`uv pip install
# --reinstall-package agent-plugin-resolve ...`), and does so via a SEPARATE
# uv invocation from the dependent `agent-worktrees`/`plugin_activation`
# reinstall. uv's own reinstall of a single package is an uninstall-then-
# install, non-atomic. If a concurrently-running interpreter (e.g. another
# CLI session's binstub) imports `plugin_resolve` in the window after the old
# package's files (including `__init__.py`) are removed but before the new
# ones are written, Python resolves the still-present, now `__init__.py`-less
# directory as an implicit PEP 420 namespace package: it has no `__file__`
# and no top-level names, so any `from plugin_resolve import <name>` fails
# with `ImportError: cannot import name '<name>' from 'plugin_resolve'
# (unknown location)` -- regardless of which name is imported first, and
# regardless of whether the package's *content* actually changed. This test
# pins that failure mode so a fix (e.g. building into a fresh candidate slot
# and atomically swapping, rather than mutating a live active slot) can be
# verified against it.
# ---------------------------------------------------------------------------

def test_import_fails_with_unknown_location_when_init_missing(tmp_path: Path) -> None:
    """Simulate the mid-reinstall instant: the package dir exists on
    `sys.path` but its `__init__.py` has already been removed (as uv's
    uninstall step does) and the replacement has not yet been written. Must
    run in a genuinely isolated subprocess -- in-process, the test runner's
    own regularly-installed `plugin_resolve` (found later on `sys.path`)
    would win over the torn directory (a regular package with `__init__.py`
    always wins over an earlier namespace-package portion), masking the
    bug. This reproduces the exact ImportError shape from
    copilot-extensions#3999, not a ModuleNotFoundError or AttributeError."""
    import subprocess
    import sys

    torn_root = tmp_path / "torn-site-packages"
    pkg_dir = torn_root / "plugin_resolve"
    pkg_dir.mkdir(parents=True)
    # No __init__.py written yet -- this is the transient state between uv's
    # `rm -rf plugin_resolve/` and its re-extraction of the new wheel.
    (pkg_dir / "conventions.py").write_text(
        "MARKETPLACE_MANIFEST_RELS = ()\n", encoding="utf-8"
    )

    probe = (
        "import sys\n"
        f"sys.path = [{str(torn_root)!r}]\n"
        "try:\n"
        "    from plugin_resolve import MARKETPLACE_MANIFEST_RELS\n"
        "    print('NO-ERROR')\n"
        "except ImportError as e:\n"
        "    print(str(e))\n"
    )
    # -S: skip site initialization, so the real installed `plugin_resolve`
    # (from this interpreter's own site-packages) never enters `sys.path`
    # and can't mask the torn directory under test.
    result = subprocess.run(
        [sys.executable, "-S", "-c", probe],
        capture_output=True, text=True, check=True,
    )
    out = result.stdout.strip()
    assert out != "NO-ERROR", "torn package unexpectedly imported cleanly"
    # Assert the complete message, not a substring -- a substring match would
    # also pass for an unrelated message that merely mentions these two
    # phrases, silently accepting a shape change in the failure this test
    # exists to pin.
    assert out == (
        "cannot import name 'MARKETPLACE_MANIFEST_RELS' "
        "from 'plugin_resolve' (unknown location)"
    )


def test_marketplace_and_plugin_manifest_stat_caches_hit_invalidate_and_reject_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json as _json
    import os as _os
    import time as _time
    from plugin_resolve import marketplace as mp_mod

    mp_mod.clear_caches()
    mp_root = tmp_path / "mp"
    (mp_root / ".github" / "plugin").mkdir(parents=True)
    plugin_root = mp_root / "plugins" / "demo"
    (plugin_root / ".claude-plugin").mkdir(parents=True)

    mp_manifest = mp_root / ".github" / "plugin" / "marketplace.json"
    mp_manifest.write_text(
        _json.dumps({"name": "test-mp", "plugins": [{"name": "demo", "source": "./plugins/demo"}]}),
        encoding="utf-8",
    )
    plugin_manifest = plugin_root / ".claude-plugin" / "plugin.json"
    plugin_manifest.write_text(_json.dumps({"name": "demo"}), encoding="utf-8")

    real_time_ns = _time.time_ns
    future_ns = real_time_ns() + 10_000_000_000
    monkeypatch.setattr(_time, "time_ns", lambda: future_ns)

    loads = 0
    orig_loads = _json.loads

    def _spy_loads(text: str, *args: object, **kwargs: object) -> object:
        nonlocal loads
        loads += 1
        return orig_loads(text, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(_json, "loads", _spy_loads)

    mp1 = mp_mod.load_marketplace(mp_root)
    assert mp1 is not None and mp1.name == "test-mp"
    assert mp_mod.plugin_dir(mp1, "demo") == plugin_root.resolve()
    assert loads == 2

    if _os.name != "nt":
        # Settled POSIX cache hit must not re-parse marketplace.json or plugin.json.
        mp2 = mp_mod.load_marketplace(mp_root)
        assert mp2 is not None and mp2.name == "test-mp"
        assert mp_mod.plugin_dir(mp2, "demo") == plugin_root.resolve()
        assert loads == 2

    # Editing plugin.json invalidates cache cleanly.
    plugin_manifest.write_text(_json.dumps({"name": "renamed-demo"}), encoding="utf-8")
    future_ns = real_time_ns() + 20_000_000_000
    assert mp_mod.plugin_dir(mp1, "demo") is None

    # Symlinked plugin.json must be rejected and evict any prior cache entry.
    if _os.name != "nt":
        plugin_manifest.write_text(_json.dumps({"name": "demo"}), encoding="utf-8")
        future_ns = real_time_ns() + 30_000_000_000
        assert mp_mod.plugin_dir(mp1, "demo") == plugin_root.resolve()
        outside = tmp_path / "outside.json"
        outside.write_text(_json.dumps({"name": "demo"}), encoding="utf-8")
        plugin_manifest.unlink()
        _os.symlink(outside, plugin_manifest)
        assert mp_mod.plugin_dir(mp1, "demo") is None

    # Windows bypass (_cache_enabled False) always re-parses.
    monkeypatch.setattr(mp_mod, "_cache_enabled", lambda: False)
    before = loads
    assert mp_mod.load_marketplace(mp_root) is not None
    assert mp_mod.load_marketplace(mp_root) is not None
    assert loads == before + 2


def test_marketplace_cache_bypasses_deeply_nested_json_without_recursion_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time as _time
    from plugin_resolve import marketplace as mp_mod

    mp_mod.clear_caches()
    mp_root = tmp_path / "deep-mp"
    (mp_root / ".github" / "plugin").mkdir(parents=True)
    deep_arrays = ("[" * 600) + ("]" * 600)
    (mp_root / ".github" / "plugin" / "marketplace.json").write_text(
        f'{{"name": "deep-mp", "plugins": [], "extra": {deep_arrays}}}\n',
        encoding="utf-8",
    )
    future_ns = _time.time_ns() + 10_000_000_000
    monkeypatch.setattr(_time, "time_ns", lambda: future_ns)

    mp1 = mp_mod.load_marketplace(mp_root)
    mp2 = mp_mod.load_marketplace(mp_root)
    assert mp1 is not None and mp1.name == "deep-mp"
    assert mp2 is not None and mp2.name == "deep-mp"


