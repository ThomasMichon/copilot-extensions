"""Tests for related-repo plugin sourcing (agent-bridge side)."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from test_local_plugin_preparation import checkout as _checkout
from test_local_plugin_preparation import target_for as _target_for


from agent_bridge import related_plugins as rp
from agent_bridge import venue_plugins
from agent_bridge.transport import PluginRef

# The shared fixture helpers are untyped; bind them as Any for strict callers.
checkout: Any = _checkout
target_for: Any = _target_for


@pytest.fixture(autouse=True)
def copilot_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep plugin activation and the repo registry away from the real user profile."""
    home = tmp_path_factory.mktemp("home")
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("COPILOT_HOME", str(home / ".copilot"))
    monkeypatch.setattr(rp, "_REPOS_YAML", home / ".agent-worktrees" / "repos.yaml")
    return home / ".copilot"


def _write_related(anchor: Path, body: str) -> None:
    d = anchor / ".agent-worktrees"
    d.mkdir(parents=True, exist_ok=True)
    (d / "related.yaml").write_text(body, encoding="utf-8")


def _fake_topologies(
    monkeypatch: pytest.MonkeyPatch, topologies: dict[str, dict[str, Path]], registry: Path | None = None,
) -> None:
    """Configure bridge topologies ``{name: {profile field: path}}``; every name registers ``registry``."""
    profiles = {
        name: type("_Prof", (), {field: str(path) for field, path in fields.items()})()
        for name, fields in topologies.items()
    }
    config = type("_Cfg", (), {"topologies": profiles})()
    monkeypatch.setattr(rp, "load_config", lambda: config)
    monkeypatch.setattr(rp, "_registry_anchor", lambda name: registry)


def _declare_marketplaces(
    root: Path, marketplaces: dict[str, tuple[str, ...]], enabled: dict[str, bool] | None = None,
) -> None:
    """Declare ``./.<name>`` directory marketplaces at ``root`` holding the given plugins."""
    for name, plugins in marketplaces.items():
        folder = root / f".{name}"
        for plugin in plugins:
            (folder / plugin).mkdir(parents=True)
            (folder / plugin / "plugin.json").write_text(
                json.dumps({"name": plugin, "version": "1.0.0"}), encoding="utf-8",
            )
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "marketplace.json").write_text(json.dumps({
            "name": name, "owner": {"name": "Synthetic Publisher"},
            "plugins": [{"name": plugin, "source": plugin} for plugin in plugins],
        }), encoding="utf-8")
    document: dict[str, Any] = {"extraKnownMarketplaces": {
        name: {"source": {"source": "directory", "path": f"./.{name}"}} for name in marketplaces
    }}
    if enabled is not None:
        document["enabledPlugins"] = enabled
    settings = root / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps(document), encoding="utf-8")


def _run_cli(
    monkeypatch: pytest.MonkeyPatch, cwd: Path, target: str,
    stdout: str = "sample-project", on_probe: Callable[[], object] | None = None,
) -> tuple[list[str], list[Path]]:
    """Run ``_cmd_create_cli`` from ``cwd`` against a stub provider; return its staged plugins and plugin roots."""
    import shutil
    import subprocess
    from types import SimpleNamespace

    from agent_bridge.cli_mode_provider import _cmd_create_cli

    real_run, real_which = subprocess.run, shutil.which
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(shutil, "which", lambda name: real_which(name) if name == "git" else f"/bin/{name}")
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> Any:
        if not str(argv[0]).startswith("/bin/"):  # real Git calls, e.g. while re-adopting
            return real_run(argv, **kwargs)
        calls.append(argv)
        if on_probe is not None and "namespace-target-repo" in argv:
            on_probe()
        return SimpleNamespace(returncode=0, stdout=stdout)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(SystemExit) as result:
        _cmd_create_cli(target, None, None)
    assert result.value.code == 0
    argv = calls[-1]
    staged = [argv[index + 1] for index, arg in enumerate(argv) if arg == "--stage-plugin"]
    return staged, [Path(argv[index + 1]) for index, arg in enumerate(argv) if arg == "--plugin-root"]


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
    _fake_topologies(monkeypatch, {"dotfiles": {"machines_yaml": tmp_path / "machines.yaml"}})
    assert rp.control_plane_anchors() == [tmp_path]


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
    _fake_topologies(
        monkeypatch, {"dotfiles": {"machines_yaml": tmp_path / "stale" / "machines.yaml"}}, registry=canonical,
    )
    assert rp.control_plane_anchors() == [canonical]


_OPTIONAL = """related:
  sample:
    plugins:
      - {source: optional@local, allow_missing: true}
"""


def _contributor(anchor: Path, copilot_home: Path, install: str) -> None:
    """Make ``anchor`` enable a ``contrib`` plugin whose payload ships ``_OPTIONAL``."""
    if install == "installed":
        payload = copilot_home / "installed-plugins" / "catalog" / "contrib"
        payload.mkdir(parents=True)
        (payload / "plugin.json").write_text(json.dumps({"name": "contrib", "version": "1.0.0"}), encoding="utf-8")
        _declare_marketplaces(anchor, {}, enabled={"contrib@catalog": True})
    else:
        payload = anchor / ".local" / "contrib"
        _declare_marketplaces(anchor, {"local": ("contrib",)}, enabled={"contrib@local": True})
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
    folder = {"root": "", "config-registered": "config"}.get(layout, ".agent-worktrees")
    machines = anchor / folder / "machines.yaml"
    if layout == "external-registered":  # a config directory outside the repo
        machines = anchor.parent / f"{anchor.name}-external" / "machines.yaml"
    machines.parent.mkdir(parents=True, exist_ok=True)
    if layout == "standard-git":
        (anchor / ".git").mkdir()
    fields = {"machines_yaml": machines}
    if layout == "source-repo":
        fields["source_repo"] = anchor
    _fake_topologies(monkeypatch, {"dotfiles": fields}, registry)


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


def _user_contributor(copilot_home: Path) -> None:
    """Install and enable at user scope a ``contrib`` plugin whose payload ships ``_OPTIONAL``."""
    payload = copilot_home / "installed-plugins" / "catalog" / "contrib"
    payload.mkdir(parents=True)
    (payload / "plugin.json").write_text(json.dumps({"name": "contrib"}), encoding="utf-8")
    (copilot_home / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"contrib@catalog": True}}), encoding="utf-8",
    )
    _write_related(payload, _OPTIONAL)


@pytest.mark.parametrize("anchors", [None, []])
def test_user_scope_plugins_contribute_without_any_anchor(
    monkeypatch: pytest.MonkeyPatch, copilot_home: Path, anchors: list[Path] | None,
) -> None:
    _user_contributor(copilot_home)
    _fake_topologies(monkeypatch, {})
    scopes = _count_scans(monkeypatch)
    assert rp.related_plugins_for_repo("sample", anchors=anchors) == [PluginRef("optional@local", allow_missing=True)]
    assert scopes == [None]


@pytest.mark.parametrize(("layout", "registered"), [
    ("root", False), ("standard-git", False),
    ("config-registered", True), ("external-registered", True), ("source-repo", True),
])
def test_contributor_disabled_by_the_project_stays_excluded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, copilot_home: Path, layout: str, registered: bool,
) -> None:
    _user_contributor(copilot_home)
    _declare_marketplaces(tmp_path, {}, enabled={"contrib@catalog": False})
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
    harness, knowledge = tmp_path / "harness", tmp_path / "knowledge"
    (harness / ".git").mkdir(parents=True)
    _declare_marketplaces(harness, {}, enabled={"contrib@catalog": False})
    # The adopted topology's machines.yaml lives in a bound external repo with its own entries.
    _write_related(knowledge, (
        "related:\n  sample-project:\n    plugins:\n"
        "      - sample@local\n"
        "      - {source: absent@target-local, allow_missing: true}\n"
    ))
    _fake_topologies(
        monkeypatch, {"harness": {"source_repo": harness, "machines_yaml": knowledge / "machines.yaml"}},
    )
    scopes = _count_scans(monkeypatch)

    assert rp.control_plane_anchors() == [harness]
    expected = [PluginRef("sample@local"), PluginRef("absent@target-local", allow_missing=True)]
    assert rp.related_plugins_for_repo("sample-project") == expected
    assert rp.related_plugins_for_repo("sample-project", anchors=[harness]) == expected
    assert scopes == []  # matched in the external document, no activation scan
    assert rp.related_plugins_for_repo("other-project") == []
    assert scopes == [harness]  # only the project root is a scope, never the external repo


@pytest.mark.parametrize(("topologies", "documents", "caller", "expected"), [
    # An adopted external knowledge repo: its document leads unless a caller is explicit.
    ({"harness": ("harness", "knowledge")}, ["knowledge"], None, ["knowledge", "harness"]),
    ({"harness": ("harness", "knowledge")}, ["knowledge"], "harness", ["harness", "knowledge"]),
    # A document-less preceding topology never shadows a later external document.
    ({"a": ("repo-a", "repo-a"), "b": ("repo-b", "knowledge")}, ["knowledge"], None,
     ["knowledge", "repo-a", "repo-b"]),
    ({"a": ("repo-a", "repo-a"), "b": ("repo-b", "knowledge")}, ["knowledge"], "repo-a",
     ["repo-a", "knowledge", "repo-b"]),
    # An unrelated explicit caller leads, then documents, then document-less roots.
    ({"harness": ("harness", "knowledge")}, ["knowledge", "harness"], "caller",
     ["caller", "knowledge", "harness"]),
    # A topology sharing another's knowledge repo.
    ({"a": ("repo-a", "repo-b"), "b": ("repo-b", "repo-b")}, ["repo-b"], None, ["repo-b", "repo-a"]),
])
def test_related_planning_roots_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, topologies: dict[str, tuple[str, str]],
    documents: list[str], caller: str | None, expected: list[str],
) -> None:
    # Each topology maps to (source_repo, machines_yaml directory).
    for name in {*documents, *(repo for pair in topologies.values() for repo in pair), *([caller] if caller else [])}:
        (tmp_path / name).mkdir(exist_ok=True)
    for name in documents:
        _write_related(tmp_path / name, "related: {}\n")
    _fake_topologies(monkeypatch, {
        name: {"source_repo": tmp_path / source, "machines_yaml": tmp_path / folder / "machines.yaml"}
        for name, (source, folder) in topologies.items()
    })
    anchors = None if caller is None else [tmp_path / caller, *rp.control_plane_anchors()]
    assert rp.related_planning_roots(anchors) == [tmp_path / name for name in expected]


def _adopt_external_topology(tmp_path: Path) -> tuple[Path, Path]:
    """Adopt ``harness`` with an external ``knowledge`` machines.yaml; both declare shared-local.

    Only ``knowledge`` holds ext-plug, and only it declares know-local (know-plug).
    """
    from agent_bridge.config import adopt_topology

    harness = checkout(tmp_path / "harness")
    _declare_marketplaces(harness, {"shared-local": ()})
    knowledge = checkout(tmp_path / "knowledge")
    _declare_marketplaces(knowledge, {"shared-local": ("ext-plug",), "know-local": ("know-plug",)})
    _write_related(knowledge, (
        "related:\n  sample-project:\n    plugins: [ext-plug@shared-local, know-plug@know-local]\n"
    ))
    (knowledge / "machines.yaml").write_text("machines: {}\n", encoding="utf-8")
    adopt_topology("harness", str(harness), machines_yaml=str(knowledge / "machines.yaml"))
    return harness, knowledge


@pytest.mark.parametrize("explicit", [False, True])
def test_entry_points_follow_the_planning_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool,
) -> None:
    from agent_bridge import repo_own_plugins
    from plugin_resolve.reflection import build_plan

    harness, knowledge = _adopt_external_topology(tmp_path)
    monkeypatch.setattr(repo_own_plugins, "_INSTALLED", tmp_path / "installed")
    controller = str(harness) if explicit else None
    monkeypatch.setattr(venue_plugins, "resolve_controller_cwd", AsyncMock(return_value=controller))
    scopes = _count_scans(monkeypatch)
    plan = venue_plugins.venue_plugin_plan({"name": "synthetic", "repo": "sample-project"}, controller_cwd=controller)
    allocated = checkout(tmp_path / "allocated")
    context: dict[str, Any] = {}
    prepare = venue_plugins.prepare_local_plugins(
        target_for(allocated, harness if explicit else None), str(allocated), dict(os.environ),
        prepared_context=context,
    )
    args = repo_own_plugins.related_plugin_dir_args("sample-project", repo_roots=[harness] if explicit else None)
    expected = [knowledge / ".know-local" / "know-plug"]
    if explicit:  # the explicit caller claims shared-local first, where ext-plug is absent
        with pytest.raises(ValueError):
            asyncio.run(plan)
        with pytest.raises(ValueError):
            asyncio.run(prepare)
    else:  # the external document owns the shared marketplace it declares
        [item] = [item for item in asyncio.run(plan)["plugins"] if item["source"] == "ext-plug@shared-local"]
        assert item.get("archive") and "resolve_on_target" not in item
        asyncio.run(prepare)
        assert "ext-plug@shared-local" in context["logical_payloads"]
        expected.insert(0, knowledge / ".shared-local" / "ext-plug")
    assert args[0::2] == ["--plugin-dir"] * len(expected)
    assert [Path(arg).resolve() for arg in args[1::2]] == [path.resolve() for path in expected]
    assert rp.related_plugins_for_repo("other-project") == []
    # The external knowledge repo is never an activation scope.
    assert {None if scope is None else scope.resolve() for scope in scopes} == {harness.resolve()}

    staged, roots = _run_cli(monkeypatch, harness if explicit else tmp_path, "codespace:example")
    assert staged[0] == "ext-plug@shared-local"
    order = [harness, knowledge] if explicit else [knowledge, harness]
    assert [path.resolve() for path in roots] == [path.resolve() for path in order]
    [know] = build_plan([{"source": "know-plug@know-local", "enable": True}], roots)["plugins"]
    assert know.get("archive") and "resolve_on_target" not in know


@pytest.mark.parametrize("source", ["direct", "contributor"])
def test_nested_machines_yaml_document_never_shadows_project_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    from agent_bridge import repo_own_plugins

    # The standard nested K/.agent-worktrees/machines.yaml beside K's own empty related.yaml,
    # with a colliding shared-local lacking own; the project supplies sample-project itself.
    harness, knowledge = checkout(tmp_path / "harness"), checkout(tmp_path / "knowledge")
    _declare_marketplaces(knowledge, {"shared-local": ()})
    _write_related(knowledge, "related: {}\n")
    entry = "related:\n  sample-project:\n    plugins: [own@shared-local]\n"
    if source == "direct":
        _declare_marketplaces(harness, {"shared-local": ("own",)})
        _write_related(harness, entry)
    else:
        _declare_marketplaces(harness, {"shared-local": ("own", "contrib")}, enabled={"contrib@shared-local": True})
        _write_related(harness / ".shared-local" / "contrib", entry)
    _fake_topologies(monkeypatch, {"harness": {
        "source_repo": harness, "machines_yaml": knowledge / ".agent-worktrees" / "machines.yaml",
    }})
    monkeypatch.setattr(venue_plugins, "resolve_controller_cwd", AsyncMock(return_value=None))
    monkeypatch.setattr(repo_own_plugins, "_INSTALLED", tmp_path / "installed")

    assert rp.related_planning_roots() == [harness]  # knowledge is never read
    plan = asyncio.run(venue_plugins.venue_plugin_plan({"name": "synthetic", "repo": "sample-project"}))
    [item] = [item for item in plan["plugins"] if item["source"] == "own@shared-local"]
    assert item.get("archive") and "resolve_on_target" not in item
    args = repo_own_plugins.related_plugin_dir_args("sample-project")
    assert args[0] == "--plugin-dir"
    assert [Path(arg).resolve() for arg in args[1:]] == [(harness / ".shared-local" / "own").resolve()]


def test_shared_knowledge_topology_preserves_project_activation_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Topology A adopts B's machines.yaml; B is also a standalone topology.
    repo_a, repo_b = tmp_path / "repo-a", tmp_path / "repo-b"
    repo_a.mkdir()
    _write_related(repo_b, "related:\n  other-project:\n    plugins: [other@local]\n")
    _fake_topologies(monkeypatch, {
        name: {"source_repo": repo, "machines_yaml": repo_b / "machines.yaml"}
        for name, repo in (("a", repo_a), ("b", repo_b))
    })
    # Each project activates its own contributor declaring target-proj.
    contributors: dict[Path | None, list[Path]] = {}
    for repo, plugin in ((repo_a, "a-plug"), (repo_b, "b-plug")):
        contributor = tmp_path / f"contrib-{plugin}"
        _write_related(contributor, f"related:\n  target-proj:\n    plugins: [{plugin}@local]\n")
        contributors[repo] = [contributor]
    visited: list[Path | None] = []

    def plugin_roots(scope: Path | None) -> list[Path]:
        visited.append(scope)
        return contributors.get(scope, [])

    monkeypatch.setattr(rp, "_plugin_roots", plugin_roots)

    assert rp.related_plugins_for_repo("target-proj") == [PluginRef("a-plug@local")]
    assert visited == [repo_a]  # project activation order, not document order


def test_unrelated_explicit_caller_keeps_selection_and_marketplace_order_aligned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.config import adopt_topology
    from plugin_resolve.reflection import build_plan

    # The caller declares nothing; harness and its external knowledge repo each declare
    # sample-project and a shared-local marketplace holding only their own plugin.
    caller = checkout(tmp_path / "caller")
    harness, knowledge = checkout(tmp_path / "harness"), checkout(tmp_path / "knowledge")
    for repo, plugin in ((harness, "harness-plug"), (knowledge, "ext-plug")):
        _declare_marketplaces(repo, {"shared-local": (plugin,)})
        _write_related(repo, f"related:\n  sample-project:\n    plugins: [{plugin}@shared-local]\n")
    (knowledge / "machines.yaml").write_text("machines: {}\n", encoding="utf-8")
    adopt_topology("harness", str(harness), machines_yaml=str(knowledge / "machines.yaml"))

    expected = [PluginRef("ext-plug@shared-local")]
    assert rp.related_plugins_for_repo("sample-project", anchors=[caller, harness]) == expected
    plan = asyncio.run(venue_plugins.venue_plugin_plan(
        {"name": "synthetic", "repo": "sample-project"}, controller_cwd=str(caller),
    ))
    [item] = plan["plugins"]
    assert item["source"] == "ext-plug@shared-local" and item.get("archive")

    staged, roots = _run_cli(monkeypatch, caller, "codespace:example")
    assert staged[0] == "ext-plug@shared-local"
    assert [root.resolve() for root in roots] == [path.resolve() for path in (caller, knowledge, harness)]
    [archived] = build_plan([{"source": "ext-plug@shared-local", "enable": True}], roots)["plugins"]
    assert archived.get("archive") and "resolve_on_target" not in archived


def test_cli_reloads_planning_roots_after_target_repo_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.config import adopt_topology
    from plugin_resolve.reflection import build_plan

    harness = checkout(tmp_path / "harness")
    knowledge: dict[str, Path] = {}
    for version in ("v1", "v2"):
        repo = knowledge[version] = tmp_path / f"knowledge-{version}"
        _declare_marketplaces(repo, {f"{version}-local": (f"{version}-plug",)})
        _write_related(repo, f"related:\n  sample-project:\n    plugins: [{version}-plug@{version}-local]\n")
        (repo / "machines.yaml").write_text("machines: {}\n", encoding="utf-8")
    adopt_topology("harness", str(harness), machines_yaml=str(knowledge["v1"] / "machines.yaml"))

    # The topology is re-adopted during the target-repo probe.
    staged, roots = _run_cli(monkeypatch, tmp_path, "ssh:example", on_probe=lambda: adopt_topology(
        "harness", str(harness), machines_yaml=str(knowledge["v2"] / "machines.yaml"),
    ))
    assert staged[0] == "v2-plug@v2-local"
    assert [root.resolve() for root in roots] == [knowledge["v2"].resolve(), harness.resolve()]
    [item] = build_plan([{"source": "v2-plug@v2-local", "enable": True}], roots)["plugins"]
    assert item.get("archive") and "resolve_on_target" not in item
