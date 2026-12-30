from __future__ import annotations

import json
from pathlib import Path

import pytest

from dropin_registry import ScanAuthority

from plugin_activation import current_declarations


def write(path: Path, value: object, *, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding=encoding)


@pytest.mark.parametrize("user_encoding", ["utf-8", "utf-8-sig"])
def test_current_native_local_overrides_user_and_claude(tmp_path: Path, user_encoding: str) -> None:
    home, repo = tmp_path / "home", tmp_path / "repo"
    write(home / ".copilot" / "settings.json", {
        "enabledPlugins": {"sample@remote": True, "other@remote": True},
        "extraKnownMarketplaces": {"remote": {"source": {"source": "github", "repo": "a/b"}}},
    }, encoding=user_encoding)
    write(repo / ".claude" / "settings.local.json", {
        "enabledPlugins": {"sample@remote": True},
        "extraKnownMarketplaces": {"local": {"source": {"source": "directory", "path": "./old"}}},
    })
    write(repo / ".github" / "copilot" / "settings.local.json", {
        "enabledPlugins": {"sample@remote": False},
        "extraKnownMarketplaces": {"local": {"source": {"source": "directory", "path": "./new"}}},
    })
    result = current_declarations(home=home, project_root=repo)
    assert result.authority is ScanAuthority.COMPLETE
    assert result.settings.enabled == {"sample@remote": False, "other@remote": True}
    assert result.settings.marketplaces["local"]["source"]["path"] == "./new"
    assert result.marketplace_bases == {"remote": home / ".copilot", "local": repo}


def test_bom_does_not_make_duplicate_declarations_authoritative(tmp_path: Path) -> None:
    user = tmp_path / "home" / ".copilot"
    user.mkdir(parents=True)
    (user / "settings.local.json").write_text(
        '{"enabledPlugins": {"sample@remote": true, "sample@remote": false}}',
        encoding="utf-8-sig",
    )
    result = current_declarations(home=user.parent, project_root=tmp_path / "repo")
    assert result.authority is ScanAuthority.INDETERMINATE
    assert "duplicate JSON key" in (result.findings[0].detail or "")


def test_invalid_current_settings_cannot_become_user_fallback(tmp_path: Path) -> None:
    home, repo = tmp_path / "home", tmp_path / "repo"
    write(home / ".copilot" / "settings.json", {"enabledPlugins": {"sample@remote": True}})
    write(repo / ".github" / "copilot" / "settings.json", {"enabledPlugins": []})
    result = current_declarations(home=home, project_root=repo)
    assert result.authority is ScanAuthority.INDETERMINATE
    assert result.findings


def test_missing_declarations_are_read_only_absence(tmp_path: Path) -> None:
    result = current_declarations(home=tmp_path / "home", project_root=tmp_path / "repo")
    assert result.authority is ScanAuthority.ABSENT
    assert result.settings.enabled == {}
    assert list(tmp_path.iterdir()) == []


def test_selected_cli_home_and_plugin_names_narrow_declarations(tmp_path: Path) -> None:
    home, state, repo = tmp_path / "home", tmp_path / "cli-state", tmp_path / "repo"
    write(home / ".copilot" / "settings.json", {"enabledPlugins": {"ignored@remote": True}})
    write(state / "settings.json", {
        "enabledPlugins": {"sample@remote": True, "other@remote": True},
        "extraKnownMarketplaces": {"remote": {"source": {"source": "github", "repo": "a/b"}}},
    })
    result = current_declarations(
        home=home, project_root=repo, copilot_home=state, plugin_names=("sample",),
    )
    assert result.authority is ScanAuthority.COMPLETE
    assert result.settings.enabled == {"sample@remote": True}
    assert result.marketplace_bases == {"remote": state}
