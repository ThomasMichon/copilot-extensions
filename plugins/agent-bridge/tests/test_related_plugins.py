"""Tests for related-repo plugin sourcing (agent-bridge side)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from test_local_plugin_preparation import checkout as _checkout
from test_local_plugin_preparation import marketplace as _marketplace
from test_local_plugin_preparation import target_for as _target_for


from agent_bridge import related_plugins as rp
from agent_bridge import venue_plugins
from agent_bridge.transport import PluginRef

# The shared fixture helpers are untyped; bind them as Any for strict callers.
checkout: Any = _checkout
marketplace: Any = _marketplace
target_for: Any = _target_for


@pytest.fixture(autouse=True)
def copilot_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep plugin activation away from the real user profile."""
    home = tmp_path_factory.mktemp("home")
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("COPILOT_HOME", str(home / ".copilot"))
    return home / ".copilot"


def _write_related(anchor: Path, body: str) -> None:
    d = anchor / ".agent-worktrees"
    d.mkdir(parents=True, exist_ok=True)
    (d / "related.yaml").write_text(body, encoding="utf-8")


_RELATED = """\
primary: example-web
related:
  example-web:
    role: product
    locus:
      preferred: codespace
      codespace: { repo: example-org/example-web-codespaces, workspace_folder: /workspaces/example-web }
      container: { repo: example-org/example-web-codespaces, machines: [dev6] }
    delegate: { via: agent-codespaces }
    plugins:
      - { source: example-web-codespace@example-marketplace }
      - { source: extra@example-marketplace, enable: false }
  no-plugins:
    locus:
      codespace: { repo: org/other-codespaces }
"""


def test_explicit_missing_override_survives_related_selection(tmp_path: Path) -> None:
    _write_related(tmp_path, """related:
  sample:
    plugins:
      - {source: retired@local, enable: false, allow_missing: true}
""")
    refs = rp.related_plugins_for_repo("sample", anchors=[tmp_path])
    assert refs == [PluginRef("retired@local", enable=False, allow_missing=True)]
    assert refs[0].selection() == {
        "source": "retired@local", "enable": False, "allow_missing": True,
    }
    with pytest.raises(ValueError, match="allow_missing"):
        rp._parse_plugin_items([{"source": "retired@local", "allow_missing": "true"}])


def test_match_by_codespace_repo(tmp_path: Path) -> None:
    _write_related(tmp_path, _RELATED)
    refs = rp.related_plugins_for_repo(
        "example-org/example-web-codespaces", anchors=[tmp_path]
    )
    assert refs == [
        PluginRef("example-web-codespace@example-marketplace", enable=True),
        PluginRef("extra@example-marketplace", enable=False),
    ]


def test_match_is_case_insensitive(tmp_path: Path) -> None:
    _write_related(tmp_path, _RELATED)
    refs = rp.related_plugins_for_repo(
        "Example-Org/Example-Web-Codespaces", anchors=[tmp_path]
    )
    assert [r.source for r in refs] == [
        "example-web-codespace@example-marketplace", "extra@example-marketplace",
    ]


def test_entry_without_plugins_returns_empty(tmp_path: Path) -> None:
    _write_related(tmp_path, _RELATED)
    assert rp.related_plugins_for_repo("org/other-codespaces", anchors=[tmp_path]) == []


def test_unknown_repo_returns_empty(tmp_path: Path) -> None:
    _write_related(tmp_path, _RELATED)
    assert rp.related_plugins_for_repo("org/nope", anchors=[tmp_path]) == []


def test_none_or_missing_file_returns_empty(tmp_path: Path) -> None:
    assert rp.related_plugins_for_repo(None, anchors=[tmp_path]) == []
    # No related.yaml written under tmp_path -> empty.
    assert rp.related_plugins_for_repo("any/repo", anchors=[tmp_path]) == []


def test_container_repo_also_matches(tmp_path: Path) -> None:
    _write_related(
        tmp_path,
        "related:\n"
        "  x:\n"
        "    locus:\n"
        "      container: { repo: org/x-codespaces }\n"
        "    plugins:\n"
        "      - only@mkt\n",
    )
    refs = rp.related_plugins_for_repo("org/x-codespaces", anchors=[tmp_path])
    assert [r.source for r in refs] == ["only@mkt"]


def test_entry_key_matches_for_local_ssh_targets(tmp_path: Path) -> None:
    # A static-registry local/SSH target has no codespace/container repo
    # coordinate of its own -- only the related.yaml entry's own registry
    # key, which is what a local-loopback/SSH dispatch's ``project`` is.
    _write_related(
        tmp_path,
        "related:\n"
        "  copilot-extensions:\n"
        "    locus:\n"
        "      preferred: local\n"
        "      machines: [dev6]\n"
        "    plugins:\n"
        "      - only@mkt\n",
    )
    refs = rp.related_plugins_for_repo("copilot-extensions", anchors=[tmp_path])
    assert [r.source for r in refs] == ["only@mkt"]


def test_entry_key_match_is_case_insensitive(tmp_path: Path) -> None:
    _write_related(
        tmp_path,
        "related:\n"
        "  Copilot-Extensions:\n"
        "    locus: { preferred: local }\n"
        "    plugins:\n"
        "      - only@mkt\n",
    )
    refs = rp.related_plugins_for_repo("copilot-extensions", anchors=[tmp_path])
    assert [r.source for r in refs] == ["only@mkt"]


def test_non_string_yaml_key_does_not_crash_other_entries(tmp_path: Path) -> None:
    # YAML deserializes an unquoted `42:`/`true:` key as int/bool, not str --
    # a bare .lower() on that key must not raise and drop every later entry.
    _write_related(
        tmp_path,
        "related:\n"
        "  42:\n"
        "    locus: { preferred: local }\n"
        "  copilot-extensions:\n"
        "    locus: { preferred: local }\n"
        "    plugins:\n"
        "      - only@mkt\n",
    )
    refs = rp.related_plugins_for_repo("copilot-extensions", anchors=[tmp_path])
    assert [r.source for r in refs] == ["only@mkt"]


def test_non_string_yaml_key_never_matches_its_string_form(tmp_path: Path) -> None:
    # Regression: a non-string key must be SKIPPED, not coerced via str() --
    # a repo literally named "42" must not match a YAML int key 42.
    _write_related(
        tmp_path,
        "related:\n"
        "  42:\n"
        "    locus: { preferred: local }\n"
        "    plugins:\n"
        "      - should-not-match@mkt\n",
    )
    assert rp.related_plugins_for_repo("42", anchors=[tmp_path]) == []


def test_control_plane_anchors_from_topology(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A topology whose machines_yaml lives at an anchor with related.yaml.
    _write_related(tmp_path, _RELATED)
    (tmp_path / "machines.yaml").write_text("machines: {}\n", encoding="utf-8")

    class _Prof:
        machines_yaml = str(tmp_path / "machines.yaml")

    class _Cfg:
        topologies = {"dotfiles": _Prof()}

    monkeypatch.setattr(rp, "load_config", lambda: _Cfg())
    anchors = rp.control_plane_anchors()
    assert tmp_path in anchors


def test_harness_plugins_are_never_propagated(tmp_path: Path) -> None:
    # A mis-declared harness plugin in related.plugins must be filtered out.
    _write_related(
        tmp_path,
        "related:\n"
        "  example-web:\n"
        "    locus:\n"
        "      codespace: { repo: org/example-web-codespaces }\n"
        "    plugins:\n"
        "      - example-web-harness@example-marketplace\n"        # harness -> dropped
        "      - { source: example-web-harness-extra@m }\n"  # harness-* -> dropped
        "      - example-web-agent@example-marketplace\n",          # in-context -> kept
    )
    refs = rp.related_plugins_for_repo("org/example-web-codespaces", anchors=[tmp_path])
    assert [r.source for r in refs] == ["example-web-agent@example-marketplace"]


def test_is_harness_plugin() -> None:
    assert rp.is_harness_plugin("example-web-harness@example-marketplace") is True
    assert rp.is_harness_plugin("example-web-harness-status@m") is True
    assert rp.is_harness_plugin("example-web-agent@m") is False
    assert rp.is_harness_plugin("example-web-agent-development@m") is False
    assert rp.is_harness_plugin("agent-bridge@copilot-extensions") is False


def test_control_plane_anchors_registry_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # machines_yaml points at a stale/missing worktree; the repos-registry
    # canonical anchor (by topology name) is used instead.
    canonical = tmp_path / "canonical"
    _write_related(canonical, _RELATED)
    stale = tmp_path / "stale" / "machines.yaml"

    class _Prof:
        machines_yaml = str(stale)

    class _Cfg:
        topologies = {"dotfiles": _Prof()}

    monkeypatch.setattr(rp, "load_config", lambda: _Cfg())
    monkeypatch.setattr(
        rp, "_registry_anchor",
        lambda name: canonical if name == "dotfiles" else None,
    )
    anchors = rp.control_plane_anchors()
    assert canonical in anchors


_OPTIONAL = """related:
  sample:
    plugins:
      - {source: optional@local, allow_missing: true}
"""


def _contributor(anchor: Path, copilot_home: Path, install: str) -> None:
    """Make ``anchor`` enable a ``contrib`` plugin whose payload ships ``_OPTIONAL``."""
    settings: dict[str, Any]
    if install == "installed":
        payload = copilot_home / "installed-plugins" / "catalog" / "contrib"
        settings = {"enabledPlugins": {"contrib@catalog": True}}
    else:
        payload = anchor / ".ai" / "contrib"
        settings = {
            "enabledPlugins": {"contrib@local": True},
            "extraKnownMarketplaces": {"local": {"source": {"source": "directory", "path": "./.ai"}}},
        }
    payload.mkdir(parents=True)
    (payload / "plugin.json").write_text(json.dumps({"name": "contrib", "version": "1.0.0"}), encoding="utf-8")
    if install != "installed":
        (payload.parent / "marketplace.json").write_text(json.dumps({
            "name": "local", "owner": {"name": "Synthetic Publisher"},
            "plugins": [{"name": "contrib", "source": "contrib"}],
        }), encoding="utf-8")
    (anchor / ".github" / "copilot").mkdir(parents=True)
    (anchor / ".github" / "copilot" / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    _write_related(payload, _OPTIONAL)


@pytest.mark.parametrize("install", ["marketplace", "installed"])
def test_plugin_contributed_related_yaml_fills_repos_the_anchor_omits(
    tmp_path: Path, copilot_home: Path, install: str,
) -> None:
    _contributor(tmp_path, copilot_home, install)
    _write_related(tmp_path, "related: {}\n")
    assert rp.related_plugins_for_repo("sample", anchors=[tmp_path]) == [
        PluginRef("optional@local", allow_missing=True),
    ]


@pytest.mark.parametrize(("entry", "expected"), [
    ("{plugins: [own@local]}", [PluginRef("own@local")]),
    ("{}", []),
    ("", []),  # bare ``sample:`` is null
])
def test_anchor_related_entry_beats_plugin_contributed_entry(
    tmp_path: Path, copilot_home: Path, entry: str, expected: list[PluginRef],
) -> None:
    _contributor(tmp_path, copilot_home, "marketplace")
    _write_related(tmp_path, f"related:\n  sample: {entry}\n")
    assert rp.related_plugins_for_repo("sample", anchors=[tmp_path]) == expected


def _topology(
    monkeypatch: pytest.MonkeyPatch, anchor: Path, registry: Path | None, layout: str = "root",
) -> None:
    folder = {"root": "", "config-git": "config", "config-registered": "config"}
    machines = anchor / folder.get(layout, ".agent-worktrees") / "machines.yaml"
    if layout == "external-registered":  # a config directory outside the repo
        machines = anchor.parent / f"{anchor.name}-external" / "machines.yaml"
    machines.parent.mkdir(parents=True, exist_ok=True)
    machines.write_text("machines: {}\n", encoding="utf-8")
    if layout.endswith("-git"):
        (anchor / ".git").mkdir()
    fields = {"machines_yaml": str(machines)}
    if layout == "source-repo":
        fields["source_repo"] = str(anchor)
    profile = type("_Prof", (), fields)()
    config = type("_Cfg", (), {"topologies": {"dotfiles": profile}})()
    monkeypatch.setattr(rp, "load_config", lambda: config)
    monkeypatch.setattr(rp, "_registry_anchor", lambda name: registry)


def _count_scans(monkeypatch: pytest.MonkeyPatch) -> list[Path | None]:
    scan = rp._plugin_roots
    scopes: list[Path | None] = []

    def plugin_roots(scope: Path | None) -> list[Path]:
        scopes.append(scope)
        return scan(scope)

    monkeypatch.setattr(rp, "_plugin_roots", plugin_roots)
    return scopes


def test_topology_anchor_may_delegate_all_related_entries_to_a_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, copilot_home: Path,
) -> None:
    _contributor(tmp_path, copilot_home, "marketplace")
    _topology(monkeypatch, tmp_path, registry=tmp_path)  # both topology sources name one anchor
    scopes = _count_scans(monkeypatch)
    assert rp.control_plane_anchors() == [tmp_path]
    assert scopes == []
    assert rp.related_plugins_for_repo("sample") == [PluginRef("optional@local", allow_missing=True)]
    assert scopes == [tmp_path]


def test_user_scope_plugins_contribute_without_any_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_related(tmp_path, _OPTIONAL)
    scopes: list[Path | None] = []

    def plugin_roots(scope: Path | None) -> list[Path]:
        scopes.append(scope)
        return [tmp_path]

    monkeypatch.setattr(rp, "control_plane_anchors", lambda: [])
    monkeypatch.setattr(rp, "_plugin_roots", plugin_roots)
    assert rp.related_plugins_for_repo("sample") == [PluginRef("optional@local", allow_missing=True)]
    assert scopes == [None]


def _user_contributor(copilot_home: Path) -> None:
    """Install and enable at user scope a ``contrib`` plugin whose payload ships ``_OPTIONAL``."""
    payload = copilot_home / "installed-plugins" / "catalog" / "contrib"
    payload.mkdir(parents=True)
    (payload / "plugin.json").write_text(json.dumps({"name": "contrib"}), encoding="utf-8")
    (copilot_home / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"contrib@catalog": True}}), encoding="utf-8",
    )
    _write_related(payload, _OPTIONAL)


def test_empty_anchor_list_consults_user_scope_installed_plugins(copilot_home: Path) -> None:
    _user_contributor(copilot_home)
    assert rp.related_plugins_for_repo("sample", anchors=[]) == [PluginRef("optional@local", allow_missing=True)]


@pytest.mark.parametrize(("layout", "registered"), [
    ("root", False), ("standard-git", False), ("config-git", False),
    ("config-registered", True), ("external-registered", True), ("source-repo", True),
])
def test_contributor_disabled_by_the_project_stays_excluded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, copilot_home: Path, layout: str, registered: bool,
) -> None:
    _user_contributor(copilot_home)
    settings = tmp_path / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"enabledPlugins": {"contrib@catalog": False}}), encoding="utf-8")
    _topology(monkeypatch, tmp_path, registry=tmp_path if registered else None, layout=layout)
    scopes = _count_scans(monkeypatch)
    assert rp.control_plane_anchors() == [tmp_path]  # never the machines.yaml subdirectory
    assert rp.related_plugins_for_repo("sample", anchors=[tmp_path]) == []
    assert rp.related_plugins_for_repo("sample") == []
    assert scopes == [tmp_path, tmp_path]  # one scan per lookup
    monkeypatch.setattr(rp, "control_plane_anchors", lambda: [])
    assert rp.related_plugins_for_repo("sample") == [PluginRef("optional@local", allow_missing=True)]

def test_adopted_external_machines_yaml_contributes_related_doc_without_second_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, copilot_home: Path,
) -> None:
    # A user-installed contributor declares other-project; the adopting repo disables it.
    _user_contributor(copilot_home)
    _write_related(
        copilot_home / "installed-plugins" / "catalog" / "contrib",
        "related:\n  other-project:\n    plugins: [contrib-dep@catalog]\n",
    )
    harness = tmp_path / "harness"
    (harness / ".git").mkdir(parents=True)
    settings = harness / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"enabledPlugins": {"contrib@catalog": False}}), encoding="utf-8")
    # The adopted topology's machines.yaml lives in a bound external repo whose entries
    # select a plugin from its own marketplace and skip the target's absent local plugin.
    knowledge = tmp_path / "knowledge"
    marketplace(knowledge)
    _write_related(knowledge, (
        "related:\n  sample-project:\n    plugins:\n"
        "      - sample@local\n"
        "      - {source: absent@target-local, allow_missing: true}\n"
    ))
    (knowledge / "machines.yaml").write_text("machines: {}\n", encoding="utf-8")
    profile = type("_Prof", (), {
        "source_repo": str(harness), "machines_yaml": str(knowledge / "machines.yaml"),
    })()
    config = type("_Cfg", (), {"topologies": {"harness": profile}})()
    monkeypatch.setattr(rp, "load_config", lambda: config)
    monkeypatch.setattr(rp, "_registry_anchor", lambda name: None)
    scopes = _count_scans(monkeypatch)

    assert rp.control_plane_anchors() == [harness]
    expected = [PluginRef("sample@local"), PluginRef("absent@target-local", allow_missing=True)]
    assert rp.related_plugins_for_repo("sample-project") == expected
    assert rp.related_plugins_for_repo("sample-project", anchors=[harness]) == expected
    assert scopes == []  # matched in the external document, no activation scan
    assert rp.related_plugins_for_repo("other-project") == []
    assert scopes == [harness]  # only the project root is a scope, never the external repo

    # The target enables a present and an absent plugin from its own local marketplace.
    root = checkout(tmp_path / "allocated")
    payload = root / ".target" / "ok"
    payload.mkdir(parents=True)
    (payload / "plugin.json").write_text(json.dumps({"name": "ok", "version": "1.0.0"}), encoding="utf-8")
    (payload.parent / "marketplace.json").write_text(json.dumps({
        "name": "target-local", "owner": {"name": "Synthetic Publisher"},
        "plugins": [{"name": "ok", "source": "ok"}],
    }), encoding="utf-8")
    target_settings = root / ".github" / "copilot" / "settings.json"
    target_settings.parent.mkdir(parents=True)
    target_settings.write_text(json.dumps({
        "extraKnownMarketplaces": {"target-local": {"source": {"source": "directory", "path": "./.target"}}},
        "enabledPlugins": {"ok@target-local": True, "absent@target-local": True},
    }), encoding="utf-8")
    monkeypatch.setattr(venue_plugins, "resolve_controller_cwd", AsyncMock(return_value=str(harness)))
    context: dict[str, Any] = {}
    asyncio.run(venue_plugins.prepare_local_plugins(
        target_for(root, harness), str(root), dict(os.environ), prepared_context=context,
    ))
    payloads = context["logical_payloads"]
    assert "sample@local" in payloads  # the external repo's marketplace reached preparation
    assert "ok@target-local" in payloads
    assert "absent@target-local" not in payloads  # skipped by the external allow_missing entry
