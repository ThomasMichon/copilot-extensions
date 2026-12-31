"""Verify checkout-local replacement of a knowledge marketplace."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_procutil import no_window_flags
from agent_worktrees import knowledge_plugin_committed, knowledge_plugins
from agent_worktrees.knowledge_overlay import _compose_locked

REMOTE = "my-harness"
LOCAL = "my-harness-local"
REMOTE_PLUGIN = f"opt-in@{REMOTE}"
LOCAL_PLUGIN = f"opt-in@{LOCAL}"
ORIGIN = "https://github.com/example-org/my-harness.git"
KNOWLEDGE_RECEIPT = "_agentWorktreesKnowledgePluginOverlay"
TOOL_RECEIPT = "_agentWorktreesToolPluginOverlay"


def _git(repo: Path, *args: str, stdin: str | None = None) -> str:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    return subprocess.run(
        [
            "git", "-C", str(repo), "-c", f"core.hooksPath={os.devnull}",
            "-c", "user.name=Test", "-c", "user.email=test@example.com",
            *args,
        ],
        env=env, input=stdin, check=True, capture_output=True, text=True, timeout=20,
        creationflags=no_window_flags(),
    ).stdout.strip()


def _write(path: Path, data: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _settings(repo: Path, *, local: bool = False) -> Path:
    return repo / ".github" / "copilot" / ("settings.local.json" if local else "settings.json")


def _read_overlay(repo: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(_settings(repo, local=True).read_text(encoding="utf-8"))
    return data


def _local_marketplace(path: str = "./.ai") -> dict[str, object]:
    return {"source": {"source": "directory", "path": path, "manifestName": REMOTE, "stableId": LOCAL}}


def _remote_marketplace(**changes: object) -> dict[str, object]:
    return {"source": {"source": "github", "repo": "example-org/my-harness", **changes}}


def _write_catalog(
    harness: Path, *,
    directory: str = ".ai",
    name: str = REMOTE,
    plugins: object = ({"name": "opt-in", "source": "./plugins/opt-in"},),
) -> Path:
    path = harness / directory / "marketplace.json"
    _write(path, {"name": name, "plugins": plugins})
    return path


def _write_harness(harness: Path, key: str = LOCAL, on: bool = False) -> None:
    _write(_settings(harness), {
        "extraKnownMarketplaces": {key: _local_marketplace()},
        "enabledPlugins": {f"opt-in@{key}": on},
    })


def _write_knowledge(
    knowledge: Path,
    remote: dict[str, object] | None = None,
    *,
    enabled: dict[str, object] | None = None,
) -> None:
    _write(_settings(knowledge), {
        "extraKnownMarketplaces": {REMOTE: _remote_marketplace(**(remote or {}))},
        "enabledPlugins": {REMOTE_PLUGIN: True} if enabled is None else enabled,
    })


def _pair(
    root: Path, *, origin: str | None = ORIGIN, checkout: bool = True,
) -> tuple[Path, Path]:
    harness, knowledge = root / "harness", root / "knowledge"
    harness.mkdir(parents=True)
    if checkout:
        _git(harness, "init", "--quiet")
        if origin is not None:
            _git(harness, "remote", "add", "origin", origin)
    _write_harness(harness)
    _write_catalog(harness)
    _write_knowledge(knowledge)
    return harness, knowledge


def _assert_rewritten(harness: Path, summary: dict[str, Any]) -> None:
    overlay = _read_overlay(harness)
    assert overlay.get("extraKnownMarketplaces", {}) == {}
    assert overlay["enabledPlugins"] == {LOCAL_PLUGIN: True}
    assert overlay[KNOWLEDGE_RECEIPT] == {
        "version": 1, "marketplaces": {}, "enabledPlugins": {LOCAL_PLUGIN: True},
    }
    assert summary["harness_owned_marketplaces"] == [REMOTE]
    assert summary["conflicts"] == {"marketplaces": [], "enabled_plugins": []}


def _assert_projected_remote(harness: Path, definition: dict[str, object]) -> None:
    overlay = _read_overlay(harness)
    assert overlay["extraKnownMarketplaces"] == {REMOTE: definition}
    assert overlay["enabledPlugins"] == {REMOTE_PLUGIN: True}


def test_rewrites_and_is_idempotent(tmp_path: Path) -> None:
    harness, knowledge = _pair(tmp_path)
    summary = knowledge_plugins.compose(harness, knowledge)
    _assert_rewritten(harness, summary)
    assert summary["changed"] is True
    assert knowledge_plugins.compose(harness, knowledge)["changed"] is False


def test_linked_worktree_uses_common_origin_and_ignores_git_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, knowledge = _pair(tmp_path)
    _git(harness, "add", ".")
    tree = _git(harness, "write-tree")
    revision = _git(harness, "commit-tree", tree, stdin="Test checkout\n")
    linked = tmp_path / "linked"
    _git(harness, "worktree", "add", "--detach", str(linked), revision)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "not-git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(knowledge))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "remote.origin.url")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/other-org/other-repo")
    _assert_rewritten(linked, knowledge_plugins.compose(linked, knowledge))


def test_retires_old_remote_overlay(tmp_path: Path) -> None:
    harness, knowledge = _pair(tmp_path)
    marketplaces = {REMOTE: _remote_marketplace()}
    enabled = {REMOTE_PLUGIN: True}
    _write(_settings(harness, local=True), {
        "extraKnownMarketplaces": marketplaces,
        "enabledPlugins": enabled,
        KNOWLEDGE_RECEIPT: {"version": 1, "marketplaces": marketplaces, "enabledPlugins": enabled},
    })
    _assert_rewritten(harness, knowledge_plugins.compose(harness, knowledge))


@pytest.mark.parametrize("source", [
    {"repo": "other-org/other-repo"},
    {"repo": "./my-harness"},
    {"repo": "example-org/my-harness/extra"},
    {"ref": "main"}, {"sha": "abc"}, {"ref": None}, {"sha": ""},
    {"path": "./other"}, {"path": "../harness/.ai"}, {"path": r"..\.ai"},
    {"path": "/.ai"}, {"path": r"\.ai"}, {"path": "C:.ai"}, {"path": ""},
    {"path": None}, {"source": "git-subdir", "url": ORIGIN},
])
def test_unrelated_or_unusable_remote_stays_remote(tmp_path: Path, source: dict[str, object]) -> None:
    harness, knowledge = _pair(tmp_path)
    _write_catalog(harness, directory="other")
    _write_knowledge(knowledge, source)
    knowledge_plugins.compose(harness, knowledge)
    _assert_projected_remote(harness, _remote_marketplace(**source))


@pytest.mark.parametrize("source", [{"ref": "main"}, {"sha": "abc"}, {"path": "./other"}])
def test_rejected_same_key_self_remote_conflicts(tmp_path: Path, source: dict[str, object]) -> None:
    harness, knowledge = _pair(tmp_path)
    _write_harness(harness, key=REMOTE)
    _write_knowledge(knowledge, source)
    summary = knowledge_plugins.compose(harness, knowledge)
    assert summary["conflicts"] == {"marketplaces": [REMOTE], "enabled_plugins": [REMOTE_PLUGIN]}
    assert _read_overlay(harness).get("enabledPlugins", {}) == {}


def test_unrelated_same_key_collision_keeps_committed_marketplace(tmp_path: Path) -> None:
    harness, knowledge = _pair(tmp_path)
    _write_harness(harness, key=REMOTE)
    _write_knowledge(knowledge, {"repo": "other-org/other-repo", "ref": "main"})
    summary = knowledge_plugins.compose(harness, knowledge)
    assert summary["harness_owned_marketplaces"] == [REMOTE]
    assert summary["enabled_plugins"] == [REMOTE_PLUGIN]
    assert summary["conflicts"] == {"marketplaces": [], "enabled_plugins": []}


def test_remote_path_disambiguates_two_matching_catalogs(tmp_path: Path) -> None:
    harness, knowledge = _pair(tmp_path)
    _write(_settings(harness), {
        "extraKnownMarketplaces": {LOCAL: _local_marketplace(), "other-local": _local_marketplace("./other")},
        "enabledPlugins": {LOCAL_PLUGIN: False},
    })
    _write_catalog(harness, directory="other")
    knowledge_plugins.compose(harness, knowledge)
    _assert_projected_remote(harness, _remote_marketplace())
    _write_knowledge(knowledge, {"path": "./.ai"})
    _assert_rewritten(harness, knowledge_plugins.compose(harness, knowledge))


@pytest.mark.parametrize("defect", ["missing", "malformed", "bad-plugins", "wrong-name", "bad-manifest-name", "shadow"])
def test_unverified_destination_stays_remote(tmp_path: Path, defect: str) -> None:
    harness, knowledge = _pair(tmp_path)
    manifest = harness / ".ai" / "marketplace.json"
    if defect == "missing":
        manifest.unlink()
    elif defect == "malformed":
        manifest.write_text("{", encoding="utf-8")
    elif defect == "bad-plugins":
        _write_catalog(harness, plugins=[{"name": ""}])
    elif defect == "wrong-name":
        _write_catalog(harness, name="different-marketplace")
    elif defect == "bad-manifest-name":
        _write(_settings(harness), {
            "extraKnownMarketplaces": {
                LOCAL: {"source": {"source": "directory", "path": "./.ai", "manifestName": None}},
            },
        })
    else:
        _write(_settings(harness, local=True), {
            "extraKnownMarketplaces": {LOCAL: _local_marketplace("./other")},
        })
    knowledge_plugins.compose(harness, knowledge)
    overlay = _read_overlay(harness)
    assert overlay["extraKnownMarketplaces"][REMOTE] == _remote_marketplace()
    assert overlay["enabledPlugins"] == {REMOTE_PLUGIN: True}


@pytest.mark.parametrize("link_manifest", [False, True])
def test_symlink_escaping_checkout_stays_remote(tmp_path: Path, link_manifest: bool) -> None:
    harness, knowledge = _pair(tmp_path)
    manifest = harness / ".ai" / "marketplace.json"
    outside = _write_catalog(tmp_path, directory="outside")
    manifest.unlink()
    try:
        if link_manifest:
            manifest.symlink_to(outside)
        else:
            manifest.parent.rmdir()
            manifest.parent.symlink_to(outside.parent, target_is_directory=True)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("symlink creation is not permitted")
        raise
    knowledge_plugins.compose(harness, knowledge)
    _assert_projected_remote(harness, _remote_marketplace())


@pytest.mark.parametrize(("setting", "key", "value"), [
    ("enabledPlugins", REMOTE_PLUGIN, False),
    ("enabledPlugins", REMOTE_PLUGIN, 1),
    ("enabledPlugins", LOCAL_PLUGIN, False),
    ("extraKnownMarketplaces", REMOTE, _remote_marketplace()),
])
def test_does_not_bypass_operator_settings(
    tmp_path: Path, setting: str, key: str, value: object,
) -> None:
    harness, knowledge = _pair(tmp_path)
    _write(_settings(harness, local=True), {setting: {key: value}})
    summary = knowledge_plugins.compose(harness, knowledge)
    overlay = _read_overlay(harness)
    assert overlay[setting] == {key: value}
    assert isinstance(overlay[setting][key], type(value))
    assert overlay.get("enabledPlugins", {}).get(LOCAL_PLUGIN) is not True
    assert overlay[KNOWLEDGE_RECEIPT]["enabledPlugins"] == {}
    assert summary["conflicts"]["enabled_plugins"] == [REMOTE_PLUGIN]


@pytest.mark.parametrize(("setting", "key", "value"), [
    ("enabledPlugins", REMOTE_PLUGIN, False),
    ("enabledPlugins", LOCAL_PLUGIN, True),
    ("extraKnownMarketplaces", REMOTE, _remote_marketplace()),
    ("extraKnownMarketplaces", LOCAL, _local_marketplace()),
])
def test_does_not_take_over_tool_receipt(
    tmp_path: Path, setting: str, key: str, value: object,
) -> None:
    harness, knowledge = _pair(tmp_path)
    tool: dict[str, object] = {"extraKnownMarketplaces": {}, "enabledPlugins": {}, setting: {key: value}}
    _write(_settings(harness, local=True), {TOOL_RECEIPT: tool})

    def validated_receipt(data: dict[str, Any], path: Path) -> None:
        assert data[TOOL_RECEIPT] == tool
        assert path == _settings(harness.resolve(), local=True)

    # Missing live values do not release an authenticated tool receipt.
    summary = _compose_locked(harness, knowledge, validate_tool=validated_receipt)
    overlay = _read_overlay(harness)
    assert overlay[TOOL_RECEIPT] == tool
    assert overlay[KNOWLEDGE_RECEIPT] == {"version": 2, "marketplaces": {}, "enabledPlugins": {}}
    assert overlay.get("enabledPlugins", {}) == {}
    assert summary["conflicts"]["enabled_plugins"] == [REMOTE_PLUGIN]


@pytest.mark.parametrize("harness_enabled", [False, True])
def test_knowledge_literal_false_veto_does_not_disable_harness(
    tmp_path: Path, harness_enabled: bool,
) -> None:
    harness, knowledge = _pair(tmp_path)
    _write_harness(harness, on=harness_enabled)
    _write_knowledge(knowledge, enabled={REMOTE_PLUGIN: True, LOCAL_PLUGIN: False})
    summary = knowledge_plugins.compose(harness, knowledge)
    overlay = _read_overlay(harness)
    assert overlay.get("enabledPlugins", {}) == {}
    assert overlay[KNOWLEDGE_RECEIPT]["enabledPlugins"] == {}
    assert summary["harness_owned_marketplaces"] == [REMOTE]


@pytest.mark.parametrize("local_request", [True, 0])
def test_duplicate_enable_or_nonliteral_false_has_one_result(
    tmp_path: Path, local_request: object,
) -> None:
    harness, knowledge = _pair(tmp_path)
    _write_knowledge(knowledge, enabled={REMOTE_PLUGIN: True, LOCAL_PLUGIN: local_request})
    _assert_rewritten(harness, knowledge_plugins.compose(harness, knowledge))


@pytest.mark.parametrize("plugins", [[], [{"name": "opt-in"}, {"name": "opt-in"}]])
def test_excludes_missing_or_duplicate_catalog_plugin(tmp_path: Path, plugins: object) -> None:
    harness, knowledge = _pair(tmp_path)
    _write_catalog(harness, plugins=plugins)
    summary = knowledge_plugins.compose(harness, knowledge)
    assert summary["excluded_enabled_plugins"] == [REMOTE_PLUGIN]
    assert summary["harness_owned_marketplaces"] == [REMOTE]
    assert _read_overlay(harness)[KNOWLEDGE_RECEIPT]["enabledPlugins"] == {}


@pytest.mark.parametrize(("kind", "url"), [
    ("git", ORIGIN),
    ("git", "git@github.com:EXAMPLE-ORG/My-Harness.git"),
    ("url", "https://github.com/EXAMPLE-ORG/My-Harness.git"),
])
def test_matches_equivalent_github_urls(tmp_path: Path, kind: str, url: str) -> None:
    harness, knowledge = _pair(tmp_path, origin="git@github.com:Example-Org/My-Harness")
    _write_knowledge(knowledge, {"source": kind, "url": url})
    _assert_rewritten(harness, knowledge_plugins.compose(harness, knowledge))


@pytest.mark.parametrize("git_state", ["missing", "nested", "no-origin", "ambiguous-origin"])
def test_unproven_checkout_identity_stays_remote(tmp_path: Path, git_state: str) -> None:
    if git_state == "nested":
        _git(tmp_path, "init", "--quiet")
        _git(tmp_path, "remote", "add", "origin", ORIGIN)
    harness, knowledge = _pair(
        tmp_path, checkout=git_state not in {"missing", "nested"},
        origin=None if git_state == "no-origin" else ORIGIN,
    )
    if git_state == "ambiguous-origin":
        _git(harness, "config", "--add", "remote.origin.url", "git@github.com:other-org/other-repo")
    knowledge_plugins.compose(harness, knowledge)
    _assert_projected_remote(harness, _remote_marketplace())


def test_probes_origin_once_for_two_remotes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness, knowledge = _pair(tmp_path)
    _write(_settings(knowledge), {
        "extraKnownMarketplaces": {REMOTE: _remote_marketplace(), "other": _remote_marketplace()},
        "enabledPlugins": {REMOTE_PLUGIN: True},
    })
    probe = knowledge_plugin_committed._checkout_origin_slug
    calls: list[Path] = []

    def count_probe(path: Path) -> str | None:
        calls.append(path)
        return probe(path)

    monkeypatch.setattr(knowledge_plugin_committed, "_checkout_origin_slug", count_probe)
    knowledge_plugins.compose(harness, knowledge)
    assert calls == [harness.resolve()]


def test_git_origin_probe_runs_before_overlay_lock_is_acquired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager

    harness, knowledge = _pair(tmp_path)
    events: list[str] = []
    real_probe = knowledge_plugin_committed._checkout_origin_slug
    real_tx = knowledge_plugins._overlay_transaction

    def trace_probe(path: Path) -> str | None:
        events.append("probe")
        return real_probe(path)

    @contextmanager
    def trace_tx(path: Path, *, timeout: float = 30.0) -> Iterator[None]:
        events.append("lock-enter")
        with real_tx(path, timeout=timeout):
            yield
        events.append("lock-exit")

    monkeypatch.setattr(knowledge_plugin_committed, "_checkout_origin_slug", trace_probe)
    monkeypatch.setattr(knowledge_plugins, "_overlay_transaction", trace_tx)
    summary = knowledge_plugins.compose(harness, knowledge)
    _assert_rewritten(harness, summary)
    assert events == ["probe", "lock-enter", "lock-exit"]


def test_claude_local_source_marketplace_override_conflicts(tmp_path: Path) -> None:
    harness, knowledge = _pair(tmp_path)
    _write(harness / ".claude" / "settings.local.json", {
        "extraKnownMarketplaces": {
            REMOTE: {"source": {"source": "github", "repo": "operator/other"}},
        },
    })
    summary = knowledge_plugins.compose(harness, knowledge)
    overlay = _read_overlay(harness)
    assert overlay.get("extraKnownMarketplaces", {}) == {}
    assert overlay.get("enabledPlugins", {}) == {}
    assert summary["conflicts"] == {"marketplaces": [REMOTE], "enabled_plugins": [REMOTE_PLUGIN]}


@pytest.mark.parametrize("committed_source_false", [False, True])
def test_claude_local_source_key_opt_out_conflicts_and_blocks_rewrite(
    tmp_path: Path, committed_source_false: bool,
) -> None:
    harness, knowledge = _pair(tmp_path)
    if committed_source_false:
        _write(_settings(harness), {
            "extraKnownMarketplaces": {LOCAL: _local_marketplace()},
            "enabledPlugins": {LOCAL_PLUGIN: False, REMOTE_PLUGIN: False},
        })
    _write(harness / ".claude" / "settings.local.json", {
        "enabledPlugins": {REMOTE_PLUGIN: False},
    })
    summary = knowledge_plugins.compose(harness, knowledge)
    overlay = _read_overlay(harness)
    assert overlay.get("enabledPlugins", {}) == {}
    assert overlay[KNOWLEDGE_RECEIPT]["enabledPlugins"] == {}
    assert summary["conflicts"]["enabled_plugins"] == [REMOTE_PLUGIN]


def test_committed_only_source_key_opt_in_default_remains_overridable(tmp_path: Path) -> None:
    harness, knowledge = _pair(tmp_path)
    _write(_settings(harness), {
        "extraKnownMarketplaces": {LOCAL: _local_marketplace()},
        "enabledPlugins": {LOCAL_PLUGIN: False, REMOTE_PLUGIN: False},
    })
    summary = knowledge_plugins.compose(harness, knowledge)
    _assert_rewritten(harness, summary)
