"""payload_refresh skips an unchanged payload only on a proven refreshed catalog."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn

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
    assert update_acquisition.read_refreshed_catalog_versions("copilot-extensions", cwd=None) == VERSIONS
    _write(world.repo.joinpath(*SETTINGS_RELS[0]), entry)
    assert update_acquisition.read_refreshed_catalog_versions("copilot-extensions", cwd=None) is None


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


def _payload(home: Path, version: str, *, name: str = "agent-mcp", ledger: str | None = None) -> Path:
    """Install a payload manifest and a real config.json inventory (``ledger`` is its version)."""
    payload = home / "installed-plugins" / "copilot-extensions" / "agent-mcp"
    payload.mkdir(parents=True, exist_ok=True)
    (payload / "plugin.json").write_text(json.dumps({"name": name, "version": version}), encoding="utf-8")
    records = [] if ledger is None else [{"name": "agent-mcp", "marketplace": "copilot-extensions", "version": ledger}]
    (home / "config.json").write_text(json.dumps({"installedPlugins": records}), encoding="utf-8")
    return payload


def _acquire(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, version: str = "2.0.0", name: str = "agent-mcp",
    ledger: str | None = "2.0.0", blocked: bool = False, catalog: dict[str, str] | None = None,
) -> tuple[str, list[object]]:
    payload = _payload(tmp_path, version, name=name, ledger=ledger)
    spawned: list[object] = []

    def run_acquisition(*args: Any, **kwargs: Any) -> SimpleNamespace:
        spawned.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(reconcile, "core_installed_payload_dir", lambda name: payload)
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
    "options",
    [{"version": "1.9.0"}, {"ledger": None}, {"ledger": "1.9.0"}, {"name": "agent-other"}, {}],
    ids=["version-mismatch", "missing-ledger", "stale-inventory-version", "foreign-manifest", "no-catalog"],
)
def test_unproven_current_payload_runs_the_update(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, options: dict[str, Any],
) -> None:
    status, spawned = _acquire(monkeypatch, tmp_path, catalog=VERSIONS if options else None, **options)
    assert status == "OK" and len(spawned) == 1


def test_auth_block_is_never_bypassed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert _acquire(monkeypatch, tmp_path, blocked=True, catalog=VERSIONS) == ("auth_required", [])


def test_relative_copilot_home_resolves_one_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cwd, parent = tmp_path / "repo", tmp_path / "parent-home"
    relative = (cwd / ".copilot-rel").resolve()
    _payload(parent, "2.0.0", ledger="2.0.0")
    _payload(relative, "1.9.0")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COPILOT_HOME", str(parent))
    monkeypatch.setattr(_auth, "child_environment", lambda cwd: {"env": {"COPILOT_HOME": ".copilot-rel"}})

    def current() -> bool:
        return update_acquisition._current_in_catalog("agent-mcp", "copilot-extensions", cwd, VERSIONS)

    assert not current()  # the cwd-relative payload is stale; the parent home never licenses it
    _payload(relative, "2.0.0")
    assert not current()  # the current payload's ledger lives only in the parent home
    _payload(relative, "2.0.0", ledger="2.0.0")
    assert current()


@pytest.mark.parametrize("linked", ["manifest", "origin-config"])
def test_linked_catalog_evidence_refuses_skip(world: World, tmp_path: Path, linked: str) -> None:
    target = world.manifest if linked == "manifest" else world.catalog / ".git" / "config"
    real = tmp_path / f"real-{linked}"
    real.write_bytes(target.read_bytes())
    target.unlink()
    try:
        target.symlink_to(real)
    except OSError:
        pytest.skip("symbolic links are unavailable")
    assert _read(world) is None


def test_unlinked_path_refusal_refuses_skip(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from plugin_resolve import inventory

    def refuse(root: Path, path: Path, *, allow_missing: bool = False) -> None:
        raise ValueError("Linked native cache evidence path")

    monkeypatch.setattr(inventory, "_require_unlinked_path", refuse)
    assert _read(world) is None
    _payload(world.home, "2.0.0", ledger="2.0.0")
    assert not update_acquisition._current_in_catalog("agent-mcp", "copilot-extensions", world.repo, VERSIONS)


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
        "agent-worktrees", "copilot-extensions", "copilot", cwd=tmp_path, engine=True,
        catalog_versions={"agent-worktrees": "1.0.0"},
    )

    assert seen["cwd"] == promoted and seen["catalog_versions"] is None


def _peer_refresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, refreshed: bool,
    pre_refreshed: dict[Path | None, bool], allow_version_skip: bool = True,
    effective: dict[Path | None, Path | None] | None = None,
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
        targets, effective or {}, allow_project_fallback=False,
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


def test_in_place_promoted_peer_context_refuses_skip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    engine = tmp_path / "engine"
    prepared, refreshes, catalogs = _peer_refresh(
        monkeypatch, tmp_path, refreshed=True, pre_refreshed={engine: True}, effective={engine: engine},
    )
    assert prepared == [engine, tmp_path / "peer"] and refreshes == [engine, tmp_path / "peer"]
    assert catalogs == {"agent-mcp": None, "agent-vault": VERSIONS}


def _engine_upfront(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, force: bool, promoted: Path | None = None,
    peer_context: Path | None = None, phase: str | None = "payloads", refreshed: bool = True, retire: bool = False,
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
        if retire and retired is not None:
            retired.add(engine)
        yield {engine: promoted} if promoted is not None else {}

    def refresh(marketplace: str, *, cwd: Path | None = None) -> bool:
        log["refreshed"].append(cwd)
        return refreshed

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
    monkeypatch.setattr(update_acquisition, "acquire", acquire)
    monkeypatch.setattr(update_acquisition, "read_refreshed_catalog_versions", lambda marketplace, cwd: VERSIONS)

    expected_rc = 0 if phase == "payloads" else 1
    assert update_cli._update_in_plugin_steps(argparse.Namespace(phase=phase, plugin=None, force=force)) == expected_rc
    return log


def test_engine_upfront_refresh_skips_on_a_proven_catalog(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    log = _engine_upfront(monkeypatch, tmp_path, force=False)
    assert log["refreshed"] == [tmp_path / "engine"] and log["catalog_versions"] == VERSIONS
    assert log["pre_refreshed"] == {tmp_path / "engine": True} and log["allow_version_skip"] is True


def test_engine_upfront_refresh_skipped_when_no_peer_shares_engine_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    log = _engine_upfront(monkeypatch, tmp_path, force=False, peer_context=tmp_path / "other")
    assert log["prepared"] == [] and log["refreshed"] == []
    assert log["catalog_versions"] is None and log["pre_refreshed"] is None


def test_engine_upfront_refresh_uses_the_promoted_context_and_refuses_skip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    promoted = tmp_path / "promoted"
    log = _engine_upfront(monkeypatch, tmp_path, force=False, promoted=promoted)
    # A promoted local footprint is refreshed in place, never via the remote engine context,
    # and its refresh never leaks past its lease into the peer step.
    assert log["prepared"] == [promoted] and log["refreshed"] == [promoted]
    assert log["catalog_versions"] is None and log["pre_refreshed"] is None


def test_in_place_promoted_engine_refuses_skip_and_peer_reuse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    engine = tmp_path / "engine"
    log = _engine_upfront(monkeypatch, tmp_path, force=False, promoted=engine)
    assert log["refreshed"] == [engine]
    assert log["catalog_versions"] is None and log["pre_refreshed"] is None


def test_force_bypasses_engine_and_peer_version_skip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    log = _engine_upfront(monkeypatch, tmp_path, force=True, phase=None)
    assert log["catalog_versions"] is None and log["allow_version_skip"] is False


def test_failed_upfront_refresh_is_retried_by_peers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    log = _engine_upfront(monkeypatch, tmp_path, force=False, refreshed=False)
    assert log["refreshed"] == [tmp_path / "engine"]
    assert log["catalog_versions"] is None and log["pre_refreshed"] is None


def test_retiring_a_promoted_overlay_forces_native_acquisition(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    log = _engine_upfront(monkeypatch, tmp_path, force=False, retire=True)
    assert log["catalog_versions"] is None and log["allow_version_skip"] is False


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
        targets: object, *, pre_refreshed_contexts: object = None, allow_version_skip: bool = True,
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
    assert status == "OK" and seen["catalog_versions"] is None
    assert peer_options == {"allow_version_skip": False} and helpers == []


def test_retired_peer_overlay_disables_version_skip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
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
    assert seen["allow_version_skip"] is False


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
    monkeypatch.setattr(promoted_footprint_overlay, "promoted_acquisition_contexts", contexts)
    status = update_acquisition.refresh_and_acquire_engine(
        tmp_path, update_registered, {}, upfront=True, force=False,
    )
    assert status.startswith("plugin state error:")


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
