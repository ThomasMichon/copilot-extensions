"""``related list --json`` publishes each grafted entry's plugin selection."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from agent_worktrees import config, related, related_cli as cli, repos
from agent_worktrees.related import Locus, RelatedConfig, RelatedEntry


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


def test_related_list_and_show_json_preserve_contributed_plugins_across_locus_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    """A knowledge/machine overlay changing locus without ``plugins`` keeps contributed plugins."""
    contributed = tmp_path / "contributed"
    overlay = tmp_path / "overlay"
    contributed.mkdir()
    overlay.mkdir()
    selected = {"source": "dev-locally@synthetic", "enable": True}
    related.write_related(contributed, RelatedConfig(related={
        "product": RelatedEntry(name="product", plugins=[selected]),
        "cleared": RelatedEntry(name="cleared", plugins=[selected]),
    }))
    overlay_path = related.related_path(overlay)
    overlay_path.parent.mkdir(parents=True)
    overlay_path.write_text(
        "related:\n"
        "  product:\n"
        "    role: product\n"
        "    locus:\n"
        "      preferred: container\n"
        "      container: { repo: product, machines: [host1] }\n"
        "    delegate: { via: agent-containers }\n"
        "  cleared:\n"
        "    role: product\n"
        "    plugins: []\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(config, "active_project", lambda: "consumer")
    monkeypatch.setattr(
        cli, "_related_config_source_anchors", lambda _anchor: [str(contributed), str(overlay)],
    )
    monkeypatch.setattr(repos, "read_registry", lambda: repos.ReposRegistry(repos={}))
    assert cli.cmd_related_dispatch(["list", "--json", "--repo", str(overlay)]) == 0
    rows = {row["name"]: row for row in json.loads(capfd.readouterr().out)["related"]}
    assert rows["product"]["plugins"] == [selected]
    assert rows["cleared"]["plugins"] == []

    assert cli.cmd_related_dispatch(["show", "product", "--json", "--repo", str(overlay)]) == 0
    shown = json.loads(capfd.readouterr().out)
    assert shown["plugins"] == [selected]


def _make_plugin_anchor(root: Path, marketplace: str, name: str, cfg: RelatedConfig) -> Path:
    plugin = root / marketplace / name
    plugin.mkdir(parents=True, exist_ok=True)
    (plugin / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    related.write_related(plugin, cfg)
    return plugin


def test_grafted_metadata_overlay_preserves_contributed_plugins_defaults(tmp_path: Path) -> None:
    contributed: list[dict[str, Any]] = [
        {"source": "dev-locally@synthetic", "enable": True},
        {"source": "optional@synthetic", "enable": False, "allow_missing": True},
    ]
    plugin = _make_plugin_anchor(
        tmp_path / "installed", "example", "example-harness",
        RelatedConfig(related={"target": RelatedEntry(
            name="target", role="product", delegate="agent-codespaces", plugins=contributed,
        )}),
    )
    knowledge = tmp_path / "knowledge"
    related.write_related(knowledge, RelatedConfig(related={
        "target": RelatedEntry(
            name="target", role="product", summary="container override",
            locus=Locus(preferred="container", container={"repo": "target", "machines": ["host1"]}),
            delegate="agent-containers",
        ),
    }))

    entry = related.read_related_grafted([plugin, knowledge]).related["target"]
    assert entry.plugins == contributed
    assert entry.plugins_declared
    assert entry.locus.preferred == "container"
    assert entry.delegate == "agent-containers"
    assert entry.origin_anchor == str(knowledge)


@pytest.mark.parametrize("override", [
    [],
    [{"source": "override@synthetic"}],
    None,
    "invalid",
])
def test_explicit_related_plugins_override_never_inherits_lower_selection(
    tmp_path: Path, override: Any,
) -> None:
    base, overlay = tmp_path / "base", tmp_path / "overlay"
    related.write_related(base, RelatedConfig(related={"target": RelatedEntry(
        name="target", plugins=[{"source": "base@synthetic", "enable": True}],
    )}))
    path = related.related_path(overlay)
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump({"related": {"target": {"plugins": override}}}), encoding="utf-8")

    entry = related.read_related_grafted([base, overlay]).related["target"]
    expected = [{"source": "override@synthetic", "enable": True}] if isinstance(override, list) and override else []
    assert entry.plugins == expected
    assert entry.plugins_declared


def test_explicit_empty_plugins_survives_write_and_reread(tmp_path: Path) -> None:
    base, overlay = tmp_path / "base", tmp_path / "overlay"
    related.write_related(base, RelatedConfig(related={
        "target": RelatedEntry(name="target", plugins=[{"source": "base@synthetic", "enable": True}]),
    }))
    path = related.related_path(overlay)
    path.parent.mkdir(parents=True)
    path.write_text("related:\n  target:\n    plugins: []\n", encoding="utf-8")
    related.write_related(overlay, related.read_related(overlay))

    assert yaml.safe_load(path.read_text(encoding="utf-8"))["related"]["target"]["plugins"] == []
    assert related.read_related_grafted([base, overlay]).related["target"].plugins == []


@pytest.mark.parametrize("explicit", [False, True])
def test_marketplace_related_overlay_retains_plugins_only_when_omitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool,
) -> None:
    base = tmp_path / "repo"
    contributed: list[dict[str, Any]] = [{"source": "dev-locally@synthetic", "enable": True}]
    related.write_related(base, RelatedConfig(related={
        "target": RelatedEntry(name="target", role="tooling", plugins=contributed),
    }))
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", json.dumps({"marketplaceId": "example-cell"}))
    path = base / related.MARKETPLACE_OVERLAYS_DIR / "example-cell" / related.RELATED_FILENAME
    path.parent.mkdir(parents=True)
    entry: dict[str, Any] = {"role": "product", **({"plugins": []} if explicit else {})}
    path.write_text(yaml.safe_dump({"related": {"target": entry}}), encoding="utf-8")

    selected = related.read_related(base).related["target"]
    assert selected.role == "product"
    assert selected.plugins == ([] if explicit else contributed)


@pytest.mark.parametrize("clear", [[], None, "invalid"])
def test_repository_plugins_clear_survives_metadata_overlay_before_plugin_grafting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clear: Any,
) -> None:
    plugin = _make_plugin_anchor(
        tmp_path / "installed", "example", "example-harness",
        RelatedConfig(related={"target": RelatedEntry(
            name="target", plugins=[{"source": "base@synthetic", "enable": True}],
        )}),
    )
    repo = tmp_path / "repo"
    path = related.related_path(repo)
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump({"related": {"target": {"plugins": clear}}}), encoding="utf-8")
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", json.dumps({"marketplaceId": "example-cell"}))
    overlay = repo / related.MARKETPLACE_OVERLAYS_DIR / "example-cell" / related.RELATED_FILENAME
    overlay.parent.mkdir(parents=True)
    overlay.write_text("related:\n  target:\n    summary: metadata only\n", encoding="utf-8")

    composed = related.read_related(repo).related["target"]
    assert composed.plugins_declared
    assert composed.plugins == []
    grafted = related.read_related_grafted([plugin, repo]).related["target"]
    assert grafted.plugins == []
    assert grafted.plugins_declared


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
