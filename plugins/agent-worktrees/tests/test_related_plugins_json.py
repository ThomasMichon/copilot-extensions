"""``related list --json`` publishes each grafted entry's plugin selection."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_worktrees import config, related, related_cli as cli, repos
from agent_worktrees.related import RelatedConfig, RelatedEntry


def test_related_list_json_carries_layered_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    """A plugin-contributed layer's plugins survive an empty base ``related: {}``."""
    contributed = tmp_path / "contributed"
    base = tmp_path / "base"
    contributed.mkdir()
    base.mkdir()
    selected = {"source": "dev-locally@synthetic", "enable": True}
    related.write_related(contributed, RelatedConfig(related={
        "product": RelatedEntry(name="product", plugins=[selected]),
        "bare": RelatedEntry(name="bare"),
    }))
    (base / ".agent-worktrees").mkdir()
    (base / ".agent-worktrees" / "related.yaml").write_text("related: {}\n", encoding="utf-8")

    monkeypatch.setattr(config, "active_project", lambda: "consumer")
    monkeypatch.setattr(
        cli, "_related_config_source_anchors", lambda _anchor: [str(contributed), str(base)],
    )
    monkeypatch.setattr(repos, "read_registry", lambda: repos.ReposRegistry(repos={}))
    assert cli.cmd_related_dispatch(["list", "--json", "--repo", str(base)]) == 0
    rows = {row["name"]: row for row in json.loads(capfd.readouterr().out)["related"]}
    assert rows["product"]["plugins"] == [selected]
    assert rows["bare"]["plugins"] == []


def _contributor(home: Path, name: str, repo: str, *, enabled: bool = True) -> Path:
    """A directory-marketplace plugin in ``home`` that ships a ``related.yaml``."""
    market = home / ".copilot" / ".ai"
    (market / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (market / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": "local", "plugins": [{"name": name, "source": f"./{name}"}]}), encoding="utf-8",
    )
    plugin = market / name
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    related.write_related(plugin, RelatedConfig(related={repo: RelatedEntry(name=repo, plugins=[
        {"source": "dev-locally@synthetic", "enable": True},
    ])}))
    (home / ".copilot" / "settings.json").write_text(json.dumps({
        "extraKnownMarketplaces": {"local": {"source": {"source": "directory", "path": "./.ai"}}},
        "enabledPlugins": {f"{name}@local": True} if enabled else {},
    }), encoding="utf-8")
    return plugin.resolve()


def test_related_list_repo_excludes_contributor_disabled_by_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    """A globally enabled contributor that ``--repo``'s checkout disables is not read."""
    monkeypatch.delenv(related.INSTALLED_PLUGINS_ENV, raising=False)
    monkeypatch.delenv("COPILOT_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    contributor = _contributor(tmp_path, "contributor-harness", "product")
    anchor = tmp_path / "anchor"
    (anchor / ".github" / "copilot").mkdir(parents=True)
    (anchor / ".github" / "copilot" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"contributor-harness@local": False}}), encoding="utf-8",
    )
    sources = [related._PluginContributionAnchor(str(contributor), "contributor-harness"), str(anchor)]
    monkeypatch.setattr(cli, "_related_config_source_anchors", lambda _anchor: sources)
    monkeypatch.setattr(config, "active_project", lambda: "consumer")
    monkeypatch.setattr(repos, "read_registry", lambda: repos.ReposRegistry(repos={}))

    assert related.installed_plugin_related_anchors() == [str(contributor)]
    assert cli.cmd_related_dispatch(["list", "--json", "--repo", str(anchor)]) == 0
    assert json.loads(capfd.readouterr().out)["related"] == []
    assert cli.cmd_related_dispatch(["list", "--json"]) == 0
    assert [row["name"] for row in json.loads(capfd.readouterr().out)["related"]] == ["product"]


def test_related_list_repo_includes_contributor_enabled_only_by_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    """A contributor only ``--repo``'s checkout enables joins an unrelated base entry."""
    monkeypatch.delenv(related.INSTALLED_PLUGINS_ENV, raising=False)
    monkeypatch.delenv("COPILOT_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    contributor = _contributor(tmp_path, "contributor-harness", "product", enabled=False)
    anchor = tmp_path / "anchor"
    (anchor / ".github" / "copilot").mkdir(parents=True)
    (anchor / ".github" / "copilot" / "settings.json").write_text(
        json.dumps({
            "extraKnownMarketplaces": {
                "local": {"source": {"source": "directory", "path": str(contributor.parent)}},
            },
            "enabledPlugins": {"contributor-harness@local": True},
        }), encoding="utf-8",
    )
    related.write_related(anchor, RelatedConfig(related={"unrelated": RelatedEntry(name="unrelated")}))
    monkeypatch.setattr(cli, "_related_config_source_anchors", lambda _anchor: [str(anchor)])
    monkeypatch.setattr(config, "active_project", lambda: "consumer")
    monkeypatch.setattr(repos, "read_registry", lambda: repos.ReposRegistry(repos={}))

    assert related.installed_plugin_related_anchors() == []
    assert related.installed_plugin_related_anchors(project_root=anchor) == [str(contributor)]
    assert cli.cmd_related_dispatch(["list", "--json", "--repo", str(anchor)]) == 0
    rows = {row["name"]: row for row in json.loads(capfd.readouterr().out)["related"]}
    assert set(rows) == {"product", "unrelated"}
    assert rows["product"]["plugins"] == [{"source": "dev-locally@synthetic", "enable": True}]
