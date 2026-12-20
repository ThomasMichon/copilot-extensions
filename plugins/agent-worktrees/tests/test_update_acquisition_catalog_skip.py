"""payload_refresh skips a payload only when its owner proves it is the refreshed catalog source."""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import stat
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn

import pytest
from plugin_resolve.conventions import MARKETPLACE_MANIFEST_RELS, SETTINGS_RELS

from agent_worktrees import activation_preservation, promoted_footprint_overlay, reconcile
from agent_worktrees import update_acquisition, update_runtime
from agent_worktrees import update_auth_context as _auth
from agent_worktrees.update_acquisition import CatalogSnapshots, RefreshedCatalog, _CatalogPlugin

REPO = "ThomasMichon/copilot-extensions"
MARKETPLACE, PLUGIN, COMMIT = "copilot-extensions", "agent-mcp", "1" * 40
VERSIONS = {PLUGIN: "2.0.0"}
SOURCE = {"hooks/session-start.json": '{"hooks": []}\n', "bin/run.sh": "#!/bin/sh\necho ok\n"}
MISSING = object()
PROOF = RefreshedCatalog(
    marketplace=MARKETPLACE, home=Path("home"), catalog_root=Path("catalog"), origin="network:proof",
    raw_origin="https://example.invalid/proof.git", head=COMMIT, plugins={PLUGIN: _CatalogPlugin(version="2.0.0", source_dir=Path("source"))},
)


class World:
    def __init__(self, root: Path) -> None:
        self.home, self.cache, self.repo = root / "home", root / "cache", root / "repo"
        self.catalog = self.cache / "marketplaces" / "ThomasMichon-copilot-extensions"
        self.manifest = self.catalog.joinpath(*MARKETPLACE_MANIFEST_RELS[0])
        self.source = self.catalog / "plugins" / PLUGIN
        self.installed = self.home / "installed-plugins" / MARKETPLACE / PLUGIN


def _catalog(version: str = "2.0.0", **entry: object) -> dict[str, Any]:
    plugin = {"name": PLUGIN, "version": version, "source": "./plugins/agent-mcp", **entry}
    return {"name": MARKETPLACE, "plugins": [plugin]}


def _source(world: World, version: str = "2.0.0", *, name: str = PLUGIN) -> None:
    for rel, text in {"plugin.json": json.dumps({"name": name, "version": version}), **SOURCE}.items():
        path = world.source / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    if os.name != "nt":
        (world.source / "bin" / "run.sh").chmod(0o755)


def _head(world: World, commit: str = COMMIT) -> None:
    git = world.catalog / ".git"
    (git / "refs" / "heads").mkdir(parents=True, exist_ok=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (git / "refs" / "heads" / "main").write_text(f"{commit}\n", encoding="utf-8")


def _origin(world: World, url: str | None) -> None:
    config = world.catalog / ".git" / "config"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(f'[remote "origin"]\n\turl = {url}\n' if url else "[core]\n", encoding="utf-8")


def _write(path: Path, entry: object = None, *, text: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {"extraKnownMarketplaces": {MARKETPLACE: entry}}
    path.write_text(text if text is not None else json.dumps(document), encoding="utf-8")


def _github(**extra: str) -> dict[str, Any]:
    return {"source": {"source": "github", "repo": REPO, **extra}}


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    world = World(tmp_path)
    world.manifest.parent.mkdir(parents=True)
    world.manifest.write_text(json.dumps(_catalog()), encoding="utf-8")
    _source(world)
    _origin(world, f"https://github.com/{REPO}.git")
    _head(world)
    world.repo.mkdir()
    _write(world.home / "settings.json", _github())  # the marketplace is explicitly registered

    def child_environment(cwd: Path | None) -> dict[str, Any]:
        # The child environment, never the parent's, locates the Copilot home and cache.
        return {"env": {"COPILOT_HOME": str(world.home), "COPILOT_CACHE_HOME": str(world.cache)}}

    monkeypatch.setattr(_auth, "child_environment", child_environment)
    return world


def _read(world: World) -> RefreshedCatalog | None:
    return update_acquisition.read_refreshed_catalog(MARKETPLACE, cwd=world.repo)


def _versions(catalog: RefreshedCatalog | None) -> dict[str, str] | None:
    return None if catalog is None else {name: plugin.version for name, plugin in catalog.plugins.items()}


def _record(world: World, **overrides: object) -> dict[str, Any]:
    record = {
        "name": PLUGIN, "marketplace": MARKETPLACE, "version": "2.0.0", "enabled": True,
        "installed_at": "2026-12-20T00:00:00.000Z", "cache_path": str(world.installed),
        "installed_source": {"source": "github", "repo": REPO}, "source_sha": "a" * 64, **overrides,
    }
    return {key: value for key, value in record.items() if value is not MISSING}


def _install(world: World, *records: dict[str, Any]) -> None:
    shutil.copytree(world.source, world.installed, dirs_exist_ok=True)
    config = {"installedPlugins": list(records) if records else [_record(world)]}
    (world.home / "config.json").write_text(json.dumps(config), encoding="utf-8")


def _current(world: World, catalog: RefreshedCatalog | None = None) -> bool:
    proof = catalog or _read(world)
    assert proof is not None
    return update_acquisition._current_in_catalog(PLUGIN, MARKETPLACE, world.repo, proof)


def _link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        pytest.skip("symbolic links are unavailable")


def _rewrite(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


def test_registered_catalog_yields_each_proven_plugin_source(world: World) -> None:
    catalog = _read(world)
    assert catalog is not None and _versions(catalog) == VERSIONS and catalog.head == COMMIT
    assert catalog.plugins[PLUGIN].source_dir == world.source.resolve()


def test_unregistered_cached_clone_refuses_skip(world: World) -> None:
    (world.home / "settings.json").unlink()
    assert _read(world) is None


@pytest.mark.parametrize("where", ["repository", "user", "user-local"])
def test_same_repository_entry_still_skips(world: World, where: str) -> None:
    path = {
        "repository": world.repo.joinpath(*SETTINGS_RELS[0]),
        "user": world.home / "settings.json",
        "user-local": world.home / "settings.local.json",
    }[where]
    _write(path, _github())
    assert _versions(_read(world)) == VERSIONS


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


@pytest.mark.parametrize(
    "entry",
    [
        {"source": {"source": "directory", "path": "."}},
        {"source": {"source": "github", "repo": "someone/elsewhere"}},
    ],
    ids=["local-cwd", "mismatched-cwd"],
)
def test_none_cwd_inherits_process_cwd_repository_override(
    world: World, monkeypatch: pytest.MonkeyPatch, entry: object,
) -> None:
    monkeypatch.chdir(world.repo)
    assert _versions(update_acquisition.read_refreshed_catalog(MARKETPLACE, cwd=None)) == VERSIONS
    _write(world.repo.joinpath(*SETTINGS_RELS[0]), entry)
    assert update_acquisition.read_refreshed_catalog(MARKETPLACE, cwd=None) is None


@pytest.mark.parametrize("path", ["repository-local", "user-local"])
def test_corrupt_settings_refuse_skip(world: World, path: str) -> None:
    target = world.repo.joinpath(*SETTINGS_RELS[-1]) if path == "repository-local" else world.home / "settings.local.json"
    _write(target, text="{")
    assert _read(world) is None


@pytest.mark.parametrize("layer", ["repository-settings", "user-settings", "catalog", "plugin-manifest"])
def test_duplicate_json_keys_refuse_skip(world: World, layer: str) -> None:
    entry = json.dumps(_github())
    settings = f'{{"extraKnownMarketplaces": {{"{MARKETPLACE}": {entry}, "{MARKETPLACE}": {entry}}}}}'
    if layer == "repository-settings":
        _write(world.repo.joinpath(*SETTINGS_RELS[0]), text=settings)
    elif layer == "user-settings":
        _write(world.home / "settings.json", text=settings)
    elif layer == "catalog":
        _rewrite(world.manifest, json.dumps(_catalog())[:-1] + f', "name": "{MARKETPLACE}"}}')
    else:
        _rewrite(world.source / "plugin.json", f'{{"name": "{PLUGIN}", "version": "1.0.0", "version": "2.0.0"}}')
    catalog = _read(world)
    # A duplicate plugin manifest key withdraws only that plugin; any other layer withdraws the catalog.
    assert (catalog is not None and catalog.plugins == {}) if layer == "plugin-manifest" else catalog is None


@pytest.mark.parametrize("url", [None, "file:///srv/catalog.git"], ids=["no-origin", "file-origin"])
def test_cache_without_network_origin_refuses_skip(world: World, url: str | None) -> None:
    _origin(world, url)
    assert _read(world) is None


def test_duplicate_catalog_plugin_refuses_skip(world: World) -> None:
    document = _catalog()
    _rewrite(world.manifest, json.dumps({**document, "plugins": document["plugins"] * 2}))
    assert _read(world) is None


def test_plugin_root_traversal_refuses_skip(world: World) -> None:
    _rewrite(world.manifest, json.dumps({**_catalog(), "metadata": {"pluginRoot": "../elsewhere"}}))
    assert _read(world) is None


@pytest.mark.parametrize("head", ["packed", "detached", "unreadable"])
def test_catalog_commit_is_read_without_git(world: World, head: str) -> None:
    git = world.catalog / ".git"
    if head == "packed":
        (git / "refs" / "heads" / "main").unlink()
        other = "3" * 40
        _rewrite(git / "packed-refs", f"# {other} refs/heads/main\n{other} refs/remotes/origin/refs/heads/main\n"
                 f"{COMMIT} refs/heads/main\n")
    else:
        _rewrite(git / "HEAD", COMMIT if head == "detached" else "not a commit")
    catalog = _read(world)
    assert (catalog is None) if head == "unreadable" else (catalog is not None and catalog.head == COMMIT)


@pytest.mark.parametrize(
    "change",
    ["remote-source", "absolute-source", "traversal-source", "version-mismatch", "name-mismatch", "missing-source"],
)
def test_unproven_catalog_source_falls_back_to_acquisition(world: World, change: str) -> None:
    if change == "version-mismatch":
        _source(world, "1.9.0")
    elif change == "name-mismatch":
        _source(world, name="agent-other")
    elif change == "missing-source":
        shutil.rmtree(world.source)
    else:
        source = {
            "remote-source": {"source": "github", "repo": REPO},
            "absolute-source": str(world.source.resolve()),
            "traversal-source": "../elsewhere",
        }[change]
        _rewrite(world.manifest, json.dumps(_catalog(source=source)))
    catalog = _read(world)
    assert catalog is not None and catalog.plugins == {}


@pytest.mark.parametrize("linked", ["manifest", "origin-config", "plugin-source"])
def test_linked_catalog_evidence_refuses_skip(world: World, tmp_path: Path, linked: str) -> None:
    target = {
        "manifest": world.manifest, "origin-config": world.catalog / ".git" / "config", "plugin-source": world.source,
    }[linked]
    real = tmp_path / f"real-{linked}"
    shutil.move(str(target), str(real))
    _link(target, real)
    catalog = _read(world)
    assert (catalog is not None and catalog.plugins == {}) if linked == "plugin-source" else catalog is None


def test_unlinked_path_refusal_refuses_skip(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from plugin_resolve import inventory

    _install(world)
    catalog = _read(world)

    def refuse(root: Path, path: Path, *, allow_missing: bool = False) -> None:
        raise ValueError("Linked native cache evidence path")

    monkeypatch.setattr(inventory, "_require_unlinked_path", refuse)
    assert _read(world) is None and not _current(world, catalog)


def _acquire(
    monkeypatch: pytest.MonkeyPatch, world: World, catalog: RefreshedCatalog | None, *, blocked: bool = False,
) -> tuple[str, list[object]]:
    spawned: list[object] = []

    def run_acquisition(*args: Any, **kwargs: Any) -> SimpleNamespace:
        spawned.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(reconcile, "core_installed_payload_dir", lambda name: world.installed)
    monkeypatch.setattr(_auth, "blocked", lambda cwd, marketplace: blocked)
    monkeypatch.setattr(_auth, "run_acquisition", run_acquisition)
    status = update_acquisition._acquire(
        PLUGIN, MARKETPLACE, "copilot", cwd=world.repo, engine=True,
        started=time.monotonic(), refreshed_catalog=catalog,
    )
    return status, spawned


def test_complete_payload_skips_without_spawning_copilot(monkeypatch: pytest.MonkeyPatch, world: World) -> None:
    _install(world)
    assert _acquire(monkeypatch, world, _read(world)) == ("OK (current)", [])


def test_auth_block_is_never_bypassed(monkeypatch: pytest.MonkeyPatch, world: World) -> None:
    _install(world)
    assert _acquire(monkeypatch, world, _read(world), blocked=True) == ("auth_required", [])


def test_unregistered_catalog_runs_the_update(monkeypatch: pytest.MonkeyPatch, world: World) -> None:
    _install(world)
    (world.home / "settings.json").unlink()
    status, spawned = _acquire(monkeypatch, world, _read(world))
    assert status == "OK" and len(spawned) == 1


PAYLOAD_GAPS: dict[str, Callable[[World], object]] = {
    # An interrupted install can lose a hook or command file while its manifest and ledger survive.
    "deleted-hook": lambda world: (world.installed / "hooks" / "session-start.json").unlink(),
    "deleted-command": lambda world: (world.installed / "bin" / "run.sh").unlink(),
    # An older payload can carry the selected version with different bytes.
    "same-version-drift": lambda world: _rewrite(world.installed / "bin" / "run.sh", "#!/bin/sh\necho ko\n"),
    "catalog-drift": lambda world: _rewrite(world.source / "hooks" / "session-start.json", '{"hooks": [1]}\n'),
    "stray-file": lambda world: _rewrite(world.installed / "stray.txt", "stray\n"),
    "stray-directory": lambda world: (world.installed / "extra").mkdir(),
    "stale-manifest": lambda world: _rewrite(
        world.installed / "plugin.json", json.dumps({"name": PLUGIN, "version": "1.9.0"}),
    ),
    "missing-payload": lambda world: shutil.rmtree(world.installed),
}


@pytest.mark.parametrize("gap", list(PAYLOAD_GAPS))
def test_incomplete_or_drifted_payload_runs_the_update(monkeypatch: pytest.MonkeyPatch, world: World, gap: str) -> None:
    _install(world)
    catalog = _read(world)
    PAYLOAD_GAPS[gap](world)
    status, spawned = _acquire(monkeypatch, world, catalog)
    assert status == "OK" and len(spawned) == 1


@pytest.mark.parametrize("side", ["installed", "source"])
def test_linked_payload_entry_refuses_skip(world: World, side: str) -> None:
    _install(world)
    catalog = _read(world)
    linked, plain = (world.installed, world.source) if side == "installed" else (world.source, world.installed)
    _rewrite(plain / "linked.json", "{}")
    _rewrite(world.home / "target.json", "{}")
    _link(linked / "linked.json", world.home / "target.json")
    assert not _current(world, catalog)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable bits")
@pytest.mark.parametrize("mode", [0o644, 0o700], ids=["not-executable", "owner-only-executable"])
def test_executable_bit_mismatch_refuses_skip(world: World, mode: int) -> None:
    _install(world)
    assert _current(world)
    (world.installed / "bin" / "run.sh").chmod(mode)  # the catalog source is 0o755
    assert not _current(world)


def test_nested_git_entry_refuses_skip(world: World) -> None:
    _install(world)
    catalog = _read(world)
    for root in (world.source, world.installed):
        _rewrite(root / "hooks" / ".git", "gitdir: elsewhere\n")
    assert not _current(world, catalog)


def test_non_regular_payload_entry_refuses_skip(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _install(world)
    catalog = _read(world)
    assert catalog is not None and _current(world, catalog)
    if hasattr(os, "mkfifo"):
        for root in (world.source, world.installed):
            os.mkfifo(root / "pipe")
    else:  # simulate a FIFO or device entry where mkfifo is unavailable
        monkeypatch.setattr(update_acquisition, "stat", SimpleNamespace(**{**vars(stat), "S_ISREG": lambda mode: False}))
    assert not _current(world, catalog)


LEDGER_GAPS: dict[str, Callable[[World], list[dict[str, Any]]]] = {
    "missing-record": lambda world: [{"name": "agent-other", "marketplace": MARKETPLACE}],
    "duplicate-record": lambda world: [_record(world), _record(world)],
    "stale-version": lambda world: [_record(world, version="1.9.0")],
    "missing-source-sha": lambda world: [_record(world, source_sha=MISSING)],
    "malformed-source-sha": lambda world: [_record(world, source_sha="A" * 64)],
    "missing-installed-source": lambda world: [_record(world, installed_source=MISSING)],
    "foreign-installed-source": lambda world: [_record(world, installed_source={"source": "github", "repo": "a/b"})],
    "local-installed-source": lambda world: [_record(world, installed_source={"source": "directory", "path": "."})],
    "selected-installed-source": lambda world: [
        _record(world, installed_source={"source": "github", "repo": REPO, "ref": "dev"}),
    ],
    "missing-cache-path": lambda world: [_record(world, cache_path=MISSING)],
    "relative-cache-path": lambda world: [_record(world, cache_path="installed-plugins/copilot-extensions/agent-mcp")],
    "foreign-cache-path": lambda world: [_record(world, cache_path=str(world.source))],
    "traversal-cache-path": lambda world: [
        _record(world, cache_path=str(world.installed.parent / ".." / MARKETPLACE / PLUGIN)),
    ],
}


@pytest.mark.parametrize("gap", list(LEDGER_GAPS))
def test_payload_owner_ledger_gap_refuses_skip(world: World, gap: str) -> None:
    _install(world, *LEDGER_GAPS[gap](world))
    assert not _current(world)


def test_retired_overlay_payload_is_never_skipped_later(monkeypatch: pytest.MonkeyPatch, world: World) -> None:
    # A plugin installed from a promoted local footprint on an earlier run keeps its local
    # ledger source after the overlay retires, even with the same version and bytes.
    _install(world, _record(world, installed_source={"source": "directory", "path": str(world.source)}))
    status, spawned = _acquire(monkeypatch, world, _read(world))
    assert status == "OK" and len(spawned) == 1


@pytest.mark.parametrize("linked", ["cache-path", "config"])
def test_linked_ledger_evidence_refuses_skip(world: World, linked: str) -> None:
    alias = world.installed.parent / "alias"
    _install(world, _record(world, cache_path=str(alias)) if linked == "cache-path" else _record(world))
    if linked == "cache-path":
        _link(alias, world.installed)
    else:
        shutil.move(str(world.home / "config.json"), str(world.home / "real-config.json"))
        _link(world.home / "config.json", world.home / "real-config.json")
    assert not _current(world)


def test_foreign_home_or_moved_catalog_refuses_skip(world: World) -> None:
    _install(world)
    catalog = _read(world)
    assert catalog is not None and _current(world, catalog)
    assert not _current(world, dataclasses.replace(catalog, home=world.home / "elsewhere"))
    _head(world, "2" * 40)
    assert not _current(world, catalog)


def test_shared_cache_refreshed_by_another_context_retires_the_earlier_proof(world: World, tmp_path: Path) -> None:
    other = tmp_path / "other-checkout"
    other.mkdir()
    _install(world)
    snapshots = CatalogSnapshots()
    snapshots.record(world.repo, True)
    first = snapshots.catalog(world.repo)
    assert first is not None and _current(world, first)
    # Another checkout's refresh rewrites the shared cache to a new commit and payload.
    _source(world, "2.0.1")
    _rewrite(world.manifest, json.dumps(_catalog("2.0.1")))
    _head(world, "2" * 40)
    snapshots.record(other, True)
    assert snapshots.catalog(world.repo) is None
    assert _versions(snapshots.catalog(other)) == {PLUGIN: "2.0.1"}
    assert not _current(world, first)


def test_unproven_refresh_by_another_context_retires_the_earlier_proof(world: World, tmp_path: Path) -> None:
    other = tmp_path / "pinned-checkout"
    _write(other.joinpath(*SETTINGS_RELS[0]), _github(ref="dev"))
    snapshots = CatalogSnapshots()
    snapshots.record(world.repo, True)
    assert snapshots.catalog(world.repo) is not None
    # A pinned checkout's refresh can rewrite the shared cache without yielding any proof.
    snapshots.record(other, True)
    assert snapshots.catalog(other) is None and snapshots.catalog(world.repo) is None
    # So can a refresh that failed part way; it is recorded as failed and never retried.
    snapshots.record(world.repo, True)
    assert snapshots.catalog(world.repo) is not None
    snapshots.record(other, False)
    assert snapshots.catalog(world.repo) is None and snapshots.refreshed[other] is False


def test_identical_reproof_of_a_shared_cache_keeps_the_earlier_proof(world: World, tmp_path: Path) -> None:
    other = tmp_path / "other-checkout"
    other.mkdir()
    snapshots = CatalogSnapshots()
    snapshots.record(world.repo, True)
    snapshots.record(other, True)
    assert snapshots.catalog(world.repo) is not None and snapshots.catalog(world.repo) == snapshots.catalog(other)


@pytest.mark.parametrize("in_place", [False, True], ids=["remapped", "in-place"])
def test_promoted_remap_refuses_skip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, in_place: bool) -> None:
    seen: dict[str, Any] = {}
    promoted = tmp_path if in_place else tmp_path / "promoted"

    @contextmanager
    def remap(contexts: object, *, fallback_resolver: object) -> Iterator[dict[Path | None, Path | None]]:
        yield {tmp_path: promoted}

    def acquire(*args: Any, **kwargs: Any) -> str:
        seen.update(kwargs)
        return "OK"

    monkeypatch.setattr(activation_preservation, "activation_custody", lambda: nullcontext(None))
    monkeypatch.setattr(promoted_footprint_overlay, "promoted_acquisition_contexts", remap)
    monkeypatch.setattr(update_acquisition, "_acquire", acquire)

    update_acquisition.acquire(
        "agent-worktrees", MARKETPLACE, "copilot", cwd=tmp_path, engine=True, refreshed_catalog=PROOF,
    )

    assert seen["cwd"] == promoted and seen["refreshed_catalog"] is None


def _peer_refresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, refreshed: bool,
    pre_refreshed: dict[Path | None, bool], allow_payload_skip: bool = True,
    effective: dict[Path | None, Path | None] | None = None,
) -> tuple[list[Path | None], list[Path | None], dict[str, object]]:
    engine, peer = tmp_path / "engine", tmp_path / "peer"
    prepared: list[Path | None] = []
    refreshes: list[Path | None] = []
    catalogs: dict[str, object] = {}

    def update_one(name: str, marketplace: str, *, cwd: Path | None = None,
                   refreshed_catalog: RefreshedCatalog | None = None) -> str:
        catalogs[name] = refreshed_catalog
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
    monkeypatch.setattr(update_acquisition, "read_refreshed_catalog", lambda marketplace, cwd: PROOF)
    snapshots = CatalogSnapshots()
    for context, outcome in pre_refreshed.items():
        snapshots.record(context, outcome)
    active = update_runtime._PluginActivation.ACTIVE
    targets = {
        "agent-mcp": update_runtime._RegisteredPluginTarget(context=engine, activation=active),
        "agent-vault": update_runtime._RegisteredPluginTarget(context=peer, activation=active),
    }
    assert update_runtime._update_registered_plugins_with_contexts(
        targets, effective or {}, allow_project_fallback=False,
        pre_refreshed_contexts=snapshots, allow_payload_skip=allow_payload_skip,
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
    assert catalogs == {"agent-mcp": PROOF, "agent-vault": PROOF}


def test_failed_upfront_refresh_is_not_retried_and_never_skips(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    prepared, refreshes, catalogs = _peer_refresh(
        monkeypatch, tmp_path, refreshed=True, pre_refreshed={tmp_path / "engine": False},
    )
    # Exactly one refresh attempt per context; the failed one still acquires normally.
    assert prepared == [tmp_path / "peer"] and refreshes == [tmp_path / "peer"]
    assert catalogs == {"agent-mcp": None, "agent-vault": PROOF}


def test_force_never_trusts_catalog_proof_for_peers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _, _, catalogs = _peer_refresh(
        monkeypatch, tmp_path, refreshed=True, pre_refreshed={tmp_path / "engine": True},
        allow_payload_skip=False,
    )
    assert catalogs == {"agent-mcp": None, "agent-vault": None}


def test_in_place_promoted_peer_context_refuses_skip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    engine = tmp_path / "engine"
    prepared, refreshes, catalogs = _peer_refresh(
        monkeypatch, tmp_path, refreshed=True, pre_refreshed={engine: True}, effective={engine: engine},
    )
    assert prepared == [engine, tmp_path / "peer"] and refreshes == [engine, tmp_path / "peer"]
    assert catalogs == {"agent-mcp": None, "agent-vault": PROOF}


def _engine_upfront(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, force: bool, promoted: Path | None = None,
    peer_context: Path | None = None, phase: str | None = "payloads", refreshed: bool = True, retire: bool = False,
    plugin: list[str] | None = None,
) -> dict[str, Any]:
    import argparse

    from agent_worktrees import update_cli, update_runtime_application

    engine = tmp_path / "engine"
    target_context = engine if peer_context is None else peer_context
    log: dict[str, Any] = {"prepared": [], "refreshed": []}

    @contextmanager
    def contexts(
        raw: object, *, fallback_resolver: object, retired: set[Path | None] | None = None,
    ) -> Iterator[dict[Path | None, Path | None]]:
        log["leases"] = log.get("leases", 0) + 1
        if retire and retired is not None:
            retired.add(engine)
        yield {engine: promoted} if promoted is not None else {}

    def refresh(marketplace: str, *, cwd: Path | None = None) -> bool:
        log["refreshed"].append(cwd)
        return refreshed

    def update_registered(
        targets: object, *, allow_project_fallback: bool = True,
        pre_refreshed_contexts: CatalogSnapshots | None = None, allow_payload_skip: bool = True,
    ) -> bool:
        log["pre_refreshed"] = None if pre_refreshed_contexts is None else pre_refreshed_contexts.refreshed
        log["allow_payload_skip"] = allow_payload_skip
        return True

    def acquire_one(*args: Any, **kwargs: Any) -> str:
        log["catalog"] = kwargs["refreshed_catalog"]
        return "OK"

    active = update_runtime._PluginActivation.ACTIVE
    helpers: dict[str, Any] = {
        "_registered_plugin_targets": lambda: {
            "agent-mcp": update_runtime._RegisteredPluginTarget(context=target_context, activation=active),
        },
        "_update_registered_plugins": update_registered,
        "_refresh_marketplace": refresh,
        "_project_update_context": lambda: None,
        "_find_installed_plugin_dir": lambda: None,
    }
    monkeypatch.setattr(update_cli, "_core_helper", lambda name, local: helpers.get(name, local))
    monkeypatch.setattr(update_cli, "_resolve_copilot", lambda: "copilot")
    monkeypatch.setattr(update_runtime_application, "uses_decoupled_applications", lambda sources: False)
    monkeypatch.setattr(_auth, "_marketplace_context", lambda: engine)
    monkeypatch.setattr(_auth, "prepare_marketplace", lambda context, required: log["prepared"].append(context))
    monkeypatch.setattr(promoted_footprint_overlay, "promoted_acquisition_contexts", contexts)
    monkeypatch.setattr(activation_preservation, "activation_custody", lambda: nullcontext(None))
    monkeypatch.setattr(update_acquisition, "_acquire", acquire_one)
    monkeypatch.setattr(update_acquisition, "read_refreshed_catalog", lambda marketplace, cwd: PROOF)

    expected_rc = 0 if phase == "payloads" else 1
    namespace = argparse.Namespace(phase=phase, plugin=plugin, force=force)
    assert update_cli._update_in_plugin_steps(namespace) == expected_rc
    return log


def test_engine_upfront_refresh_skips_on_a_proven_catalog(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    log = _engine_upfront(monkeypatch, tmp_path, force=False)
    assert log["refreshed"] == [tmp_path / "engine"] and log["catalog"] == PROOF
    assert log["pre_refreshed"] == {tmp_path / "engine": True} and log["allow_payload_skip"] is True
    assert log["leases"] == 1  # the upfront refresh shares acquisition's one promoted lease


def test_engine_upfront_refresh_skipped_when_no_peer_shares_engine_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    log = _engine_upfront(monkeypatch, tmp_path, force=False, peer_context=tmp_path / "other")
    assert log["prepared"] == [] and log["refreshed"] == []
    assert log["catalog"] is None and log["pre_refreshed"] is None


@pytest.mark.parametrize("in_place", [False, True], ids=["remapped", "in-place"])
def test_promoted_engine_context_is_left_to_the_peer_refresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, in_place: bool,
) -> None:
    promoted = tmp_path / "engine" if in_place else tmp_path / "promoted"
    log = _engine_upfront(monkeypatch, tmp_path, force=False, promoted=promoted)
    # No upfront refresh under the engine lease; the peer step refreshes under its own.
    assert log["prepared"] == [] and log["refreshed"] == [] and log["leases"] == 1
    assert log["catalog"] is None and log["pre_refreshed"] is None


def test_force_bypasses_engine_and_peer_payload_skip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    log = _engine_upfront(monkeypatch, tmp_path, force=True, phase=None)
    assert log["catalog"] is None and log["allow_payload_skip"] is False


def test_targeted_payload_repair_bypasses_the_skip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    log = _engine_upfront(monkeypatch, tmp_path, force=True, plugin=[PLUGIN])
    # `update --phase payloads --plugin agent-mcp --force` repairs only that payload, never skipping it.
    assert "catalog" not in log and log["refreshed"] == []
    assert log["pre_refreshed"] is None and log["allow_payload_skip"] is False


def test_failed_upfront_refresh_is_shared_without_a_skip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    log = _engine_upfront(monkeypatch, tmp_path, force=False, refreshed=False)
    assert log["refreshed"] == [tmp_path / "engine"]
    assert log["catalog"] is None and log["pre_refreshed"] == {tmp_path / "engine": False}


def test_retiring_a_promoted_overlay_forces_native_acquisition(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    log = _engine_upfront(monkeypatch, tmp_path, force=False, retire=True)
    assert log["catalog"] is None and log["allow_payload_skip"] is False


def test_engine_acquisition_retirement_disables_peer_skip_without_upfront_refresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_worktrees import update_cli

    helpers: list[str] = []
    seen: dict[str, Any] = {}

    @contextmanager
    def contexts(
        raw: list[Path | None], *, fallback_resolver: object, retired: set[Path | None] | None = None,
    ) -> Iterator[dict[Path | None, Path | None]]:
        assert retired is not None
        retired.update(raw)
        yield {}

    def core_helper(name: str, local: object) -> object:
        helpers.append(name)
        return local

    def acquire_one(*args: Any, **kwargs: Any) -> str:
        seen.update(kwargs)
        return "OK"

    def update_registered(
        targets: object, *, pre_refreshed_contexts: object = None, allow_payload_skip: bool = True,
    ) -> bool:
        return True

    monkeypatch.setattr(update_cli, "_core_helper", core_helper)
    monkeypatch.setattr(update_cli, "_resolve_copilot", lambda: "copilot")
    monkeypatch.setattr(activation_preservation, "activation_custody", lambda: nullcontext(None))
    monkeypatch.setattr(promoted_footprint_overlay, "promoted_acquisition_contexts", contexts)
    monkeypatch.setattr(update_acquisition, "_acquire", acquire_one)
    peer_options: dict[str, Any] = {}
    # No peer shares the engine context, so there is no upfront refresh; the engine
    # acquisition itself retires the overlay and must still disable the peer skip.
    status = update_acquisition.refresh_and_acquire_engine(
        tmp_path, update_registered, peer_options, upfront=False, force=False,
    )
    assert status == "OK" and seen["refreshed_catalog"] is None
    assert peer_options == {"allow_payload_skip": False} and helpers == []


def test_retired_peer_overlay_disables_payload_skip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    @contextmanager
    def contexts(
        raw: object, *, fallback_resolver: object, retired: set[Path | None] | None = None,
    ) -> Iterator[dict[Path | None, Path | None]]:
        assert retired is not None
        retired.add(tmp_path)
        yield {}

    def with_contexts(targets: object, effective: object, **kwargs: Any) -> bool:
        seen.update(kwargs)
        return True

    monkeypatch.setattr(promoted_footprint_overlay, "promoted_acquisition_contexts", contexts)
    monkeypatch.setattr(update_runtime, "_update_registered_plugins_with_contexts", with_contexts)
    monkeypatch.setattr(update_runtime, "_core_helper", lambda name, local: local)
    active = update_runtime._PluginActivation.ACTIVE
    target = update_runtime._RegisteredPluginTarget(context=tmp_path, activation=active)
    assert update_runtime._update_registered_plugins({"agent-mcp": target})
    assert seen["allow_payload_skip"] is False


def test_promoted_contexts_record_retired_overlays(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from agent_worktrees import _promoted_payload

    kept, retiring = tmp_path / "kept", tmp_path / "retiring"
    kept.mkdir()
    retiring.mkdir()

    @contextmanager
    def no_override() -> Iterator[tuple[bool, None]]:
        yield False, None

    def sync(checkout: Path, **kwargs: Any) -> dict[str, Any]:
        return {"action": "retired" if checkout == retiring else "no-op"}

    monkeypatch.setattr(_promoted_payload, "acquire_promoted_override", no_override)
    monkeypatch.setattr(promoted_footprint_overlay, "sync_checkout_overlay", sync)
    retired: set[Path | None] = set()
    with update_acquisition.promoted_contexts(
        [kept, retiring, None], fallback_resolver=lambda: retiring, retired=retired,
    ) as mapping:
        assert mapping == {}
    # The unset context resolves to the retiring fallback, so both raw contexts are recorded.
    assert retired == {retiring, None}


@pytest.mark.parametrize("error", [PermissionError("access denied"), "overlay"], ids=["os-error", "overlay-error"])
def test_upfront_overlay_failure_is_a_plugin_state_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error: object,
) -> None:
    from agent_worktrees import update_cli

    failure = error if isinstance(error, Exception) else promoted_footprint_overlay.PromotedFootprintOverlayError(
        "overlay refused",
    )

    def contexts(raw: object, *, fallback_resolver: object) -> NoReturn:
        raise failure

    def update_registered(targets: object, *, pre_refreshed_contexts: object = None) -> bool:
        return True

    monkeypatch.setattr(update_cli, "_core_helper", lambda name, local: local)
    monkeypatch.setattr(update_cli, "_resolve_copilot", lambda: "copilot")
    monkeypatch.setattr(activation_preservation, "activation_custody", lambda: nullcontext(None))
    monkeypatch.setattr(promoted_footprint_overlay, "promoted_acquisition_contexts", contexts)
    status = update_acquisition.refresh_and_acquire_engine(
        tmp_path, update_registered, {}, upfront=True, force=False,
    )
    assert status.startswith("plugin state error:")


def test_unsettled_activation_refreshes_no_marketplace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from agent_worktrees import update_cli

    touched: list[object] = []

    def unsettled() -> NoReturn:
        raise activation_preservation.PluginStateError("activation transaction is unsettled")

    def refresh(*args: Any, **kwargs: Any) -> bool:
        touched.append(args)
        return True

    def update_registered(targets: object, *, pre_refreshed_contexts: object = None) -> bool:
        return True

    monkeypatch.setattr(activation_preservation, "activation_custody", unsettled)
    monkeypatch.setattr(update_cli, "_core_helper", lambda name, local: local)
    monkeypatch.setattr(update_cli, "_resolve_copilot", lambda: "copilot")
    monkeypatch.setattr(update_cli, "_refresh_marketplace", refresh)
    monkeypatch.setattr(_auth, "prepare_marketplace", lambda context, required: touched.append(context))
    peer_options: dict[str, Any] = {}
    status = update_acquisition.refresh_and_acquire_engine(
        tmp_path, update_registered, peer_options, upfront=True, force=False,
    )
    # The shared marketplace cache is never touched before activation recovery settles.
    assert status.startswith("plugin state error:") and touched == [] and peer_options == {}


@pytest.mark.parametrize(("argv", "valid"), [
    (["--phase", "payloads", "--force"], True),
    (["--phase", "payloads", "--plugin", "agent-mcp", "--force"], True),
    (["--phase", "payloads", "--force-runtime", "agent-mcp"], False),
    (["--phase", "anchors", "--force"], False),
])
def test_force_is_accepted_for_payload_updates(argv: list[str], valid: bool) -> None:
    import argparse

    from agent_worktrees import update_cli, update_options

    parser = argparse.ArgumentParser()
    update_cli.add_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["update", *argv])
    if valid:
        update_options.validate_auth_flags(args)
    else:
        with pytest.raises(SystemExit):
            update_options.validate_auth_flags(args)


def _not_regular(monkeypatch: pytest.MonkeyPatch, module: object, path: Path) -> None:
    """Make ``path`` a FIFO where possible, else make ``module`` see no regular files."""
    if hasattr(os, "mkfifo"):
        path.unlink(missing_ok=True)
        os.mkfifo(path)
    else:
        monkeypatch.setattr(module, "stat", SimpleNamespace(**{**vars(stat), "S_ISREG": lambda mode: False}))


def test_non_regular_settings_fail_closed_without_blocking(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from plugin_activation import state

    _not_regular(monkeypatch, state, world.home / "settings.local.json")
    assert _read(world) is None


def test_non_regular_git_metadata_fails_closed_without_blocking(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _not_regular(monkeypatch, update_acquisition, world.catalog / ".git" / "HEAD")
    assert _read(world) is None


@pytest.mark.parametrize(("declared", "proven"), [
    (f"https://github.com/{REPO}.git", True),
    (f"https://github.com/{REPO}", False),
    (f"https://someone@github.com/{REPO}.git", False),
], ids=["exact", "missing-suffix", "other-user"])
def test_generic_git_source_requires_the_exact_clone_url(world: World, declared: str, proven: bool) -> None:
    _write(world.home / "settings.json", {"source": {"source": "git", "url": declared}})
    assert (_read(world) is not None) is proven


def test_switching_marketplace_clone_retires_the_earlier_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    marketplaces = Path("cache") / "marketplaces"
    legacy = dataclasses.replace(PROOF, catalog_root=marketplaces / "copilot-extensions")
    preferred = dataclasses.replace(PROOF, catalog_root=marketplaces / "ThomasMichon-copilot-extensions")
    proofs = iter([legacy, preferred])
    monkeypatch.setattr(update_acquisition, "read_refreshed_catalog", lambda marketplace, cwd: next(proofs))
    snapshots = CatalogSnapshots()
    snapshots.record(Path("a"), True)
    snapshots.record(Path("b"), True)
    assert snapshots.catalog(Path("a")) is None and snapshots.catalog(Path("b")) == preferred


def test_head_moving_during_the_tree_walk_refuses_skip(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _install(world)
    catalog = _read(world)
    walk = update_acquisition._payload_trees_match

    def racing(source: Path, installed: Path) -> bool:
        matched = walk(source, installed)
        _head(world, "2" * 40)  # a concurrent refresh moves the shared cache mid-compare
        return matched

    monkeypatch.setattr(update_acquisition, "_payload_trees_match", racing)
    assert not _current(world, catalog)


def test_oversized_stale_clone_config_fails_closed(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    stale = world.cache / "marketplaces" / "copilot-extensions"
    manifest = stale.joinpath(*MARKETPLACE_MANIFEST_RELS[0])
    manifest.parent.mkdir(parents=True)
    _rewrite(manifest, json.dumps(_catalog()))
    config = stale / ".git" / "config"
    config.parent.mkdir()
    _rewrite(config, '[remote "origin"]\n\turl = https://github.com/someone/stale.git\n')
    # The registered origin narrows the stale same-named clone away.
    catalog = _read(world)
    assert catalog is not None and catalog.catalog_root == world.catalog.resolve()
    monkeypatch.setattr(update_acquisition, "_MAX_JSON_BYTES", 256)
    _rewrite(config, '[remote "origin"]\n\turl = https://github.com/someone/stale.git\n' + "# pad\n" * 80)
    assert _read(world) is None  # every candidate's config is read bounded, once
