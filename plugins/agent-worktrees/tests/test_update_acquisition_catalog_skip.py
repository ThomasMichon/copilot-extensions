"""payload_refresh skips an unchanged payload only on a proven refreshed catalog."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from plugin_resolve.conventions import MARKETPLACE_MANIFEST_RELS, SETTINGS_RELS

from agent_worktrees import activation_preservation, reconcile, update_acquisition

REPO = "ThomasMichon/copilot-extensions"
CATALOG = {"name": "copilot-extensions", "plugins": [{"name": "agent-mcp", "version": "2.0.0"}]}


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    home, cache, repo = tmp_path / "home", tmp_path / "cache", tmp_path / "repo"
    catalog = cache / "marketplaces" / "ThomasMichon-copilot-extensions"
    manifest = catalog.joinpath(*MARKETPLACE_MANIFEST_RELS[0])
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps(CATALOG), encoding="utf-8")
    (catalog / ".git").mkdir()
    (catalog / ".git" / "config").write_text(
        f'[remote "origin"]\n\turl = https://github.com/{REPO}.git\n', encoding="utf-8",
    )
    home.mkdir()
    repo.mkdir()
    # The child environment, never the parent's, locates the Copilot home and cache.
    monkeypatch.setattr(
        update_acquisition._auth, "child_environment",
        lambda cwd: {"env": {"COPILOT_HOME": str(home), "COPILOT_CACHE_HOME": str(cache)}},
    )
    return SimpleNamespace(repo=repo, manifest=manifest, home=home)


def _settings(world: SimpleNamespace, entry: object = None, *, rel=SETTINGS_RELS[0], text=None) -> None:
    path = world.repo.joinpath(*rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        text if text is not None
        else json.dumps({"extraKnownMarketplaces": {"copilot-extensions": entry}}),
        encoding="utf-8",
    )


def _read(world: SimpleNamespace) -> dict[str, str] | None:
    return update_acquisition.read_refreshed_catalog_versions("copilot-extensions", cwd=world.repo)


def test_unique_registered_catalog_yields_versions(world) -> None:
    assert _read(world) == {"agent-mcp": "2.0.0"}


def test_same_repository_settings_entry_still_skips(world) -> None:
    _settings(world, {"source": {"source": "github", "repo": REPO}})
    assert _read(world) == {"agent-mcp": "2.0.0"}


@pytest.mark.parametrize("case", ["local", "mismatched-remote", "corrupt-settings", "duplicate-plugin"])
def test_unproven_catalog_refuses_skip(world, case: str) -> None:
    if case == "local":
        _settings(world, {"source": {"source": "directory", "path": "."}})
    elif case == "mismatched-remote":
        _settings(world, {"source": {"source": "github", "repo": "someone/elsewhere"}})
    elif case == "corrupt-settings":
        _settings(world, rel=SETTINGS_RELS[-1], text="{")
    else:
        world.manifest.write_text(json.dumps({**CATALOG, "plugins": CATALOG["plugins"] * 2}), encoding="utf-8")
    assert _read(world) is None


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ({"source": "github", "repo": REPO}, {"agent-mcp": "2.0.0"}),
        ({"source": "directory", "path": "."}, None),
        ({"source": "github", "repo": "someone/elsewhere"}, None),
        ({"source": "git", "url": "https://example.invalid/other.git"}, None),
    ],
    ids=["same-remote", "local", "mismatched-repo", "mismatched-url"],
)
def test_user_registration_must_name_the_single_cached_catalog(world, source, expected) -> None:
    (world.home / "settings.json").write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": source}}}),
        encoding="utf-8",
    )
    assert _read(world) == expected


def _acquire(monkeypatch, tmp_path: Path, *, version="2.0.0", ledger=True, blocked=False,
             catalog: dict[str, str] | None = None) -> tuple[str, list]:
    payload = tmp_path / "payload"
    payload.mkdir(exist_ok=True)
    (payload / "plugin.json").write_text(json.dumps({"version": version}), encoding="utf-8")
    monkeypatch.setattr(reconcile, "core_installed_payload_dir", lambda name: payload)
    monkeypatch.setattr(
        activation_preservation, "installed_plugin_identities",
        lambda home=None: ["agent-mcp@copilot-extensions"] if ledger else [],
    )
    monkeypatch.setattr(update_acquisition._auth, "blocked", lambda cwd, marketplace: blocked)
    monkeypatch.setattr(
        update_acquisition._auth, "child_environment", lambda cwd: {"env": {"COPILOT_HOME": str(tmp_path)}},
    )
    spawned: list = []
    monkeypatch.setattr(
        update_acquisition._auth, "run_acquisition",
        lambda *args, **kwargs: spawned.append(args) or SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    status = update_acquisition._acquire(
        "agent-mcp", "copilot-extensions", "copilot", cwd=None, engine=True,
        started=time.monotonic(), catalog_versions=catalog,
    )
    return status, spawned


def test_matching_payload_and_ledger_skip_without_spawning_copilot(monkeypatch, tmp_path) -> None:
    assert _acquire(monkeypatch, tmp_path, catalog={"agent-mcp": "2.0.0"}) == ("OK (current)", [])


@pytest.mark.parametrize(
    "options", [{"version": "1.9.0"}, {"ledger": False}, {}], ids=["version-mismatch", "missing-ledger", "no-catalog"],
)
def test_unproven_current_payload_runs_the_update(monkeypatch, tmp_path, options) -> None:
    catalog = None if not options else {"agent-mcp": "2.0.0"}
    status, spawned = _acquire(monkeypatch, tmp_path, catalog=catalog, **options)
    assert status == "OK" and len(spawned) == 1


def test_auth_block_is_never_bypassed(monkeypatch, tmp_path) -> None:
    status, spawned = _acquire(monkeypatch, tmp_path, blocked=True, catalog={"agent-mcp": "2.0.0"})
    assert status == "auth_required" and spawned == []


def test_promoted_remap_refuses_skip(monkeypatch, tmp_path) -> None:
    from contextlib import contextmanager, nullcontext

    from agent_worktrees import promoted_footprint_overlay

    @contextmanager
    def remap(contexts, *, fallback_resolver):
        yield {tmp_path: tmp_path / "promoted"}

    seen: dict = {}
    monkeypatch.setattr(activation_preservation, "activation_custody", lambda: nullcontext(None))
    monkeypatch.setattr(promoted_footprint_overlay, "promoted_acquisition_contexts", remap)
    monkeypatch.setattr(update_acquisition, "_acquire", lambda *args, **kwargs: seen.update(kwargs) or "OK")

    update_acquisition.acquire(
        "agent-worktrees", "copilot-extensions", "copilot", cwd=tmp_path, engine=True,
        catalog_versions={"agent-worktrees": "1.0.0"},
    )

    assert seen["cwd"] == tmp_path / "promoted" and seen["catalog_versions"] is None


def _peer_refresh(monkeypatch, tmp_path: Path, *, refreshed: bool, pre_refreshed: dict) -> SimpleNamespace:
    from agent_worktrees import update_runtime

    engine, peer = tmp_path / "engine", tmp_path / "peer"
    log = SimpleNamespace(prepared=[], refreshed=[], catalogs={})

    def update_one(name, marketplace, *, cwd=None, catalog_versions=None):
        log.catalogs[name] = catalog_versions
        return "OK"

    helpers = {
        "_refresh_marketplace": lambda marketplace, cwd: log.refreshed.append(cwd) or refreshed,
        "_browse_marketplace_plugins": lambda marketplace, cwd: None,
        "_uninstall_one_plugin_payload": lambda *args, **kwargs: "OK",
        "_update_one_plugin_payload": update_one,
    }
    monkeypatch.setattr(update_runtime, "_core_helper", lambda name, local: helpers[name])
    monkeypatch.setattr(
        update_runtime._auth, "prepare_marketplace", lambda context, required: log.prepared.append(context),
    )
    monkeypatch.setattr(
        update_acquisition, "read_refreshed_catalog_versions", lambda marketplace, cwd: {"agent-mcp": "2.0.0"},
    )
    targets = {
        "agent-mcp": SimpleNamespace(context=engine, required=True, activation=None),
        "agent-vault": SimpleNamespace(context=peer, required=True, activation=None),
    }
    assert update_runtime._update_registered_plugins_with_contexts(
        targets, {}, allow_project_fallback=False,
        pre_refreshed_contexts={engine: True} if pre_refreshed else {},
    )
    log.engine, log.peer = engine, peer
    return log


def test_failed_refresh_refuses_skip(monkeypatch, tmp_path) -> None:
    log = _peer_refresh(monkeypatch, tmp_path, refreshed=False, pre_refreshed=False)
    assert log.prepared == [log.engine, log.peer]
    assert log.catalogs == {"agent-mcp": None, "agent-vault": None}


def test_engine_upfront_refresh_still_prepares_distinct_peer_context(monkeypatch, tmp_path) -> None:
    log = _peer_refresh(monkeypatch, tmp_path, refreshed=True, pre_refreshed=True)
    # The engine context is reused; a distinct peer context is still prepared and refreshed.
    assert log.prepared == [log.peer] and log.refreshed == [log.peer]
    assert log.catalogs == {"agent-mcp": {"agent-mcp": "2.0.0"}, "agent-vault": {"agent-mcp": "2.0.0"}}
