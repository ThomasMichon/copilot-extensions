"""payload_refresh skips an unchanged payload only on a proven refreshed catalog."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from plugin_resolve.conventions import MARKETPLACE_MANIFEST_RELS, SETTINGS_RELS

from agent_worktrees import activation_preservation, promoted_footprint_overlay, reconcile
from agent_worktrees import update_acquisition, update_runtime
from agent_worktrees import update_auth_context as _auth

REPO = "ThomasMichon/copilot-extensions"
CATALOG: dict[str, Any] = {"name": "copilot-extensions", "plugins": [{"name": "agent-mcp", "version": "2.0.0"}]}
VERSIONS = {"agent-mcp": "2.0.0"}


class World:
    def __init__(self, root: Path) -> None:
        self.home, self.cache, self.repo = root / "home", root / "cache", root / "repo"
        self.catalog = self.cache / "marketplaces" / "ThomasMichon-copilot-extensions"
        self.manifest = self.catalog.joinpath(*MARKETPLACE_MANIFEST_RELS[0])


def _origin(world: World, url: str | None) -> None:
    config = world.catalog / ".git" / "config"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(f'[remote "origin"]\n\turl = {url}\n' if url else "[core]\n", encoding="utf-8")


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    world = World(tmp_path)
    world.manifest.parent.mkdir(parents=True)
    world.manifest.write_text(json.dumps(CATALOG), encoding="utf-8")
    _origin(world, f"https://github.com/{REPO}.git")
    world.home.mkdir()
    world.repo.mkdir()

    def child_environment(cwd: Path | None) -> dict[str, Any]:
        # The child environment, never the parent's, locates the Copilot home and cache.
        return {"env": {"COPILOT_HOME": str(world.home), "COPILOT_CACHE_HOME": str(world.cache)}}

    monkeypatch.setattr(_auth, "child_environment", child_environment)
    return world


def _write(path: Path, entry: object = None, *, text: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {"extraKnownMarketplaces": {"copilot-extensions": entry}}
    path.write_text(text if text is not None else json.dumps(document), encoding="utf-8")


def _read(world: World) -> dict[str, str] | None:
    return update_acquisition.read_refreshed_catalog_versions("copilot-extensions", cwd=world.repo)


def _github(**extra: str) -> dict[str, Any]:
    return {"source": {"source": "github", "repo": REPO, **extra}}


def test_unique_registered_catalog_yields_versions(world: World) -> None:
    assert _read(world) == VERSIONS


@pytest.mark.parametrize("where", ["repository", "user", "user-local"])
def test_same_repository_entry_still_skips(world: World, where: str) -> None:
    path = {
        "repository": world.repo.joinpath(*SETTINGS_RELS[0]),
        "user": world.home / "settings.json",
        "user-local": world.home / "settings.local.json",
    }[where]
    _write(path, _github())
    assert _read(world) == VERSIONS


@pytest.mark.parametrize(
    "entry",
    [
        {"source": {"source": "directory", "path": "."}},
        {"source": {"source": "github", "repo": "someone/elsewhere"}},
        {"source": {"source": "git", "url": "https://example.invalid/other.git"}},
        None,
        _github(path="plugins"),
        _github(ref="dev"),
        _github(sha="0" * 40),
        _github(**{"git-subdir": "catalog"}),
    ],
    ids=["local", "mismatched-repo", "mismatched-url", "explicit-null", "path", "ref", "sha", "git-subdir"],
)
@pytest.mark.parametrize("where", ["repository", "user", "user-local"])
def test_unproven_declaration_refuses_skip(world: World, entry: object, where: str) -> None:
    path = {
        "repository": world.repo.joinpath(*SETTINGS_RELS[0]),
        "user": world.home / "settings.json",
        "user-local": world.home / "settings.local.json",
    }[where]
    _write(path, entry)
    assert _read(world) is None


@pytest.mark.parametrize("path", ["repository-local", "user-local"])
def test_corrupt_settings_refuse_skip(world: World, path: str) -> None:
    target = world.repo.joinpath(*SETTINGS_RELS[-1]) if path == "repository-local" else world.home / "settings.local.json"
    _write(target, text="{")
    assert _read(world) is None


@pytest.mark.parametrize("url", [None, "file:///srv/catalog.git"], ids=["no-origin", "file-origin"])
def test_cache_without_network_origin_refuses_skip(world: World, url: str | None) -> None:
    _origin(world, url)
    assert _read(world) is None


def test_duplicate_catalog_plugin_refuses_skip(world: World) -> None:
    world.manifest.write_text(json.dumps({**CATALOG, "plugins": CATALOG["plugins"] * 2}), encoding="utf-8")
    assert _read(world) is None


def _acquire(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, version: str = "2.0.0", ledger: bool = True,
    blocked: bool = False, catalog: dict[str, str] | None = None,
) -> tuple[str, list[object]]:
    payload = tmp_path / "payload"
    payload.mkdir(exist_ok=True)
    (payload / "plugin.json").write_text(json.dumps({"version": version}), encoding="utf-8")
    spawned: list[object] = []

    def identities(home: Path | None = None) -> list[str]:
        return ["agent-mcp@copilot-extensions"] if ledger else []

    def run_acquisition(*args: Any, **kwargs: Any) -> SimpleNamespace:
        spawned.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(reconcile, "core_installed_payload_dir", lambda name: payload)
    monkeypatch.setattr(activation_preservation, "installed_plugin_identities", identities)
    monkeypatch.setattr(_auth, "blocked", lambda cwd, marketplace: blocked)
    monkeypatch.setattr(_auth, "child_environment", lambda cwd: {"env": {"COPILOT_HOME": str(tmp_path)}})
    monkeypatch.setattr(_auth, "run_acquisition", run_acquisition)
    status = update_acquisition._acquire(
        "agent-mcp", "copilot-extensions", "copilot", cwd=None, engine=True,
        started=time.monotonic(), catalog_versions=catalog,
    )
    return status, spawned


def test_matching_payload_and_ledger_skip_without_spawning_copilot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    assert _acquire(monkeypatch, tmp_path, catalog=VERSIONS) == ("OK (current)", [])


@pytest.mark.parametrize(
    "options", [{"version": "1.9.0"}, {"ledger": False}, {}], ids=["version-mismatch", "missing-ledger", "no-catalog"],
)
def test_unproven_current_payload_runs_the_update(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, options: dict[str, Any],
) -> None:
    status, spawned = _acquire(monkeypatch, tmp_path, catalog=VERSIONS if options else None, **options)
    assert status == "OK" and len(spawned) == 1


def test_auth_block_is_never_bypassed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert _acquire(monkeypatch, tmp_path, blocked=True, catalog=VERSIONS) == ("auth_required", [])


def test_promoted_remap_refuses_skip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    @contextmanager
    def remap(contexts: object, *, fallback_resolver: object) -> Iterator[dict[Path | None, Path | None]]:
        yield {tmp_path: tmp_path / "promoted"}

    def acquire(*args: Any, **kwargs: Any) -> str:
        seen.update(kwargs)
        return "OK"

    monkeypatch.setattr(activation_preservation, "activation_custody", lambda: nullcontext(None))
    monkeypatch.setattr(promoted_footprint_overlay, "promoted_acquisition_contexts", remap)
    monkeypatch.setattr(update_acquisition, "_acquire", acquire)

    update_acquisition.acquire(
        "agent-worktrees", "copilot-extensions", "copilot", cwd=tmp_path, engine=True,
        catalog_versions={"agent-worktrees": "1.0.0"},
    )

    assert seen["cwd"] == tmp_path / "promoted" and seen["catalog_versions"] is None


def _peer_refresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, refreshed: bool,
    pre_refreshed: dict[Path | None, bool], allow_version_skip: bool = True,
) -> tuple[list[Path | None], list[Path | None], dict[str, object]]:
    engine, peer = tmp_path / "engine", tmp_path / "peer"
    prepared: list[Path | None] = []
    refreshes: list[Path | None] = []
    catalogs: dict[str, object] = {}

    def update_one(name: str, marketplace: str, *, cwd: Path | None = None,
                   catalog_versions: dict[str, str] | None = None) -> str:
        catalogs[name] = catalog_versions
        return "OK"

    def refresh(marketplace: str, cwd: Path | None) -> bool:
        refreshes.append(cwd)
        return refreshed

    helpers: dict[str, Any] = {
        "_refresh_marketplace": refresh,
        "_browse_marketplace_plugins": lambda marketplace, cwd: None,
        "_uninstall_one_plugin_payload": lambda *args, **kwargs: "OK",
        "_update_one_plugin_payload": update_one,
    }
    monkeypatch.setattr(update_runtime, "_core_helper", lambda name, local: helpers[name])
    monkeypatch.setattr(_auth, "prepare_marketplace", lambda context, required: prepared.append(context))
    monkeypatch.setattr(update_acquisition, "read_refreshed_catalog_versions", lambda marketplace, cwd: VERSIONS)
    active = update_runtime._PluginActivation.ACTIVE
    targets = {
        "agent-mcp": update_runtime._RegisteredPluginTarget(context=engine, activation=active),
        "agent-vault": update_runtime._RegisteredPluginTarget(context=peer, activation=active),
    }
    assert update_runtime._update_registered_plugins_with_contexts(
        targets, {}, allow_project_fallback=False,
        pre_refreshed_contexts={engine: True} if pre_refreshed else {},
        allow_version_skip=allow_version_skip,
    )
    return prepared, refreshes, catalogs


def test_failed_refresh_refuses_skip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    prepared, _, catalogs = _peer_refresh(monkeypatch, tmp_path, refreshed=False, pre_refreshed={})
    assert prepared == [tmp_path / "engine", tmp_path / "peer"]
    assert catalogs == {"agent-mcp": None, "agent-vault": None}


def test_engine_upfront_refresh_still_prepares_distinct_peer_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    prepared, refreshes, catalogs = _peer_refresh(
        monkeypatch, tmp_path, refreshed=True, pre_refreshed={tmp_path / "engine": True},
    )
    # The engine context is reused; a distinct peer context is still prepared and refreshed.
    assert prepared == [tmp_path / "peer"] and refreshes == [tmp_path / "peer"]
    assert catalogs == {"agent-mcp": VERSIONS, "agent-vault": VERSIONS}


def test_force_never_trusts_catalog_versions_for_peers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _, _, catalogs = _peer_refresh(
        monkeypatch, tmp_path, refreshed=True, pre_refreshed={tmp_path / "engine": True},
        allow_version_skip=False,
    )
    assert catalogs == {"agent-mcp": None, "agent-vault": None}


def _engine_upfront(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, force: bool, remap: bool,
) -> dict[str, Any]:
    import argparse

    from agent_worktrees import update_cli, update_runtime_application

    engine = tmp_path / "engine"
    log: dict[str, Any] = {"prepared": [], "refreshed": []}

    @contextmanager
    def contexts(raw: object, *, fallback_resolver: object) -> Iterator[dict[Path | None, Path | None]]:
        yield {engine: tmp_path / "promoted"} if remap else {}

    def refresh(marketplace: str, *, cwd: Path | None = None) -> bool:
        log["refreshed"].append(cwd)
        return True

    def update_registered(
        targets: object, *, allow_project_fallback: bool = True,
        pre_refreshed_contexts: dict[Path | None, bool] | None = None, allow_version_skip: bool = True,
    ) -> bool:
        log["pre_refreshed"], log["allow_version_skip"] = pre_refreshed_contexts, allow_version_skip
        return True

    def acquire(
        name: str, marketplace: str, copilot: str, *, cwd: Path | None = None, engine: bool = False,
        catalog_versions: dict[str, str] | None = None,
    ) -> str:
        log["catalog_versions"] = catalog_versions
        return "OK"

    active = update_runtime._PluginActivation.ACTIVE
    helpers: dict[str, Any] = {
        "_registered_plugin_targets": lambda: {
            "agent-mcp": update_runtime._RegisteredPluginTarget(context=engine, activation=active),
        },
        "_update_registered_plugins": update_registered,
        "_refresh_marketplace": refresh,
        "_project_update_context": lambda: None,
    }
    monkeypatch.setattr(update_cli, "_core_helper", lambda name, local: helpers.get(name, local))
    monkeypatch.setattr(update_cli, "_resolve_copilot", lambda: "copilot")
    monkeypatch.setattr(update_runtime_application, "uses_decoupled_applications", lambda sources: False)
    monkeypatch.setattr(_auth, "_marketplace_context", lambda: engine)
    monkeypatch.setattr(_auth, "prepare_marketplace", lambda context, required: log["prepared"].append(context))
    monkeypatch.setattr(promoted_footprint_overlay, "promoted_acquisition_contexts", contexts)
    monkeypatch.setattr(update_acquisition, "acquire", acquire)
    monkeypatch.setattr(update_acquisition, "read_refreshed_catalog_versions", lambda marketplace, cwd: VERSIONS)

    assert update_cli._update_in_plugin_steps(argparse.Namespace(phase="payloads", plugin=None, force=force)) == 0
    return log


def test_engine_upfront_refresh_skips_on_a_proven_catalog(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    log = _engine_upfront(monkeypatch, tmp_path, force=False, remap=False)
    assert log["refreshed"] == [tmp_path / "engine"] and log["catalog_versions"] == VERSIONS
    assert log["pre_refreshed"] == {tmp_path / "engine": True} and log["allow_version_skip"] is True


def test_engine_upfront_refresh_uses_the_promoted_context_and_refuses_skip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    log = _engine_upfront(monkeypatch, tmp_path, force=False, remap=True)
    promoted = tmp_path / "promoted"
    # A promoted local footprint is refreshed in place, never via the remote engine context.
    assert log["prepared"] == [promoted] and log["refreshed"] == [promoted]
    assert log["catalog_versions"] is None and log["pre_refreshed"] == {promoted: True}


def test_force_bypasses_engine_and_peer_version_skip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    log = _engine_upfront(monkeypatch, tmp_path, force=True, remap=False)
    assert log["catalog_versions"] is None and log["allow_version_skip"] is False
