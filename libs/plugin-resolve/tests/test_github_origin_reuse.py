"""An installed plugin is reused when its home names the same GitHub origin as a git URL."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from plugin_resolve.inventory import inventory_item

SOURCE = "helper@fixture-market"
DEFINITION: dict[str, Any] = {"source": {"source": "github", "repo": "example-owner/fixture-market"}}


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _home(tmp_path: Path, url: str) -> tuple[Path, Path]:
    home, cache = tmp_path / "home", tmp_path / "cache"
    _write(home / "settings.json", {"extraKnownMarketplaces": {
        "fixture-market": {"source": {"source": "git", "url": url}},
    }})
    _write(home / "installed-plugins" / "fixture-market" / "helper" / "plugin.json",
           {"name": "helper", "version": "1.0.0"})
    root = cache / "marketplaces" / "example-owner-fixture-market"
    _write(root / ".claude-plugin" / "marketplace.json", {
        "name": "fixture-market", "owner": {"name": "Example"},
        "plugins": [{"name": "helper", "source": "helper"}],
    })
    _write(root / "helper" / "plugin.json", {"name": "helper", "version": "1.0.0"})
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text(
        '[core]\n\tbare = false\n[remote "origin"]\n\turl = https://github.com/example-owner/fixture-market.git\n',
        encoding="utf-8",
    )
    return home, cache


@pytest.mark.parametrize("url", [
    "https://github.com/example-owner/fixture-market",
    "https://github.com/Example-Owner/fixture-market.git",
])
def test_git_url_registration_reuses_the_installed_github_plugin(tmp_path: Path, url: str) -> None:
    home, cache = _home(tmp_path, url)
    item = inventory_item(SOURCE, home, cache, definition=DEFINITION)
    assert item is not None
    assert item["marketplace"] == DEFINITION
    assert Path(item["inventory"]["payload"]) == (
        home / "installed-plugins" / "fixture-market" / "helper"
    ).resolve()


@pytest.mark.parametrize("url", [
    "https://github.com/another-owner/fixture-market",
    "https://example.invalid/example-owner/fixture-market",
])
def test_git_url_naming_another_origin_is_not_reused(tmp_path: Path, url: str) -> None:
    home, cache = _home(tmp_path, url)
    assert inventory_item(SOURCE, home, cache, definition=DEFINITION) is None
