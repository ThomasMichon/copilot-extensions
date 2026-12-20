"""Bounded, unlinked and Git-proven evidence behind the payload_refresh skip."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import shutil
import stat
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn

import pytest
from plugin_resolve.conventions import MARKETPLACE_MANIFEST_RELS
from test_update_acquisition_catalog_skip import (
    MARKETPLACE, PLUGIN, PROOF, REPO, World, _acquire, _catalog, _current, _head, _install, _link,
    _make_world, _read, _rewrite, _write,
)

from agent_worktrees import activation_preservation, reconcile, update_acquisition, update_payload_proof
from agent_worktrees import update_auth_context as _auth
from agent_worktrees.update_acquisition import CatalogSnapshots


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return _make_world(tmp_path, monkeypatch)


def _git(root: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), *arguments], check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.fixture
def git_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    """A catalog that is a real Git checkout, proven by the real (unstubbed) Git check."""
    if shutil.which("git") is None:
        pytest.skip("git is unavailable")
    world = _make_world(tmp_path, monkeypatch, stub_git=False)
    shutil.rmtree(world.catalog / ".git")
    _git(world.catalog, "init", "-q")
    _git(world.catalog, "remote", "add", "origin", f"https://github.com/{REPO}.git")
    _git(world.catalog, "add", "-A")
    _git(
        world.catalog, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
        "commit", "-q", "-m", "catalog",
    )
    return world


def test_real_clean_checkout_licenses_the_skip(git_world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _install(git_world)
    assert _acquire(monkeypatch, git_world, _read(git_world)) == ("OK (current)", [])


def test_tracked_file_deleted_from_checkout_and_payload_refuses_skip(git_world: World) -> None:
    _install(git_world)
    catalog = _read(git_world)
    assert catalog is not None and _current(git_world, catalog)
    # Both trees still match each other and HEAD has not moved; only Git sees the deletion.
    for root in (git_world.source, git_world.installed):
        (root / "hooks" / "session-start.json").unlink()
    assert _read(git_world) is None and not _current(git_world, catalog)


@pytest.mark.parametrize("config", [
    f'[remote "origin"]\n\turl = https://github.com/{REPO}.git\n\turl = https://github.com/someone/else.git\n',
    f'[remote "origin"]\n\turl = https://github.com/{REPO}.git\n[remote "origin"]\n\turl = https://example.invalid/x.git\n',
], ids=["duplicate-url", "duplicate-section"])
def test_ambiguous_origin_config_fails_closed(world: World, config: str) -> None:
    other = world.cache / "marketplaces" / "copilot-extensions"  # another cached clone of the same origin
    _rewrite_tree(other / Path(*MARKETPLACE_MANIFEST_RELS[0]), json.dumps(_catalog()))
    _rewrite_tree(other / ".git" / "config", f'[remote "origin"]\n\turl = https://github.com/{REPO}.git\n')
    assert _read(world) is not None
    _rewrite(world.catalog / ".git" / "config", config)
    assert _read(world) is None


def _rewrite_tree(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _rewrite(path, text)


def test_linked_copilot_cache_root_fails_closed(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    link = tmp_path / "cache-link"
    _link(link, world.cache)
    env = {"COPILOT_HOME": str(world.home), "COPILOT_CACHE_HOME": str(link)}
    monkeypatch.setattr(_auth, "child_environment", lambda cwd: {"env": env})
    assert _read(world) is None


def test_redirected_cache_root_refuses_an_earlier_snapshot(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(world)
    catalog = _read(world)
    assert catalog is not None and _current(world, catalog)
    other = tmp_path / "other-cache"
    shutil.copytree(world.cache, other)
    env = {"COPILOT_HOME": str(world.home), "COPILOT_CACHE_HOME": str(other)}
    monkeypatch.setattr(_auth, "child_environment", lambda cwd: {"env": env})
    assert not _current(world, catalog)


def test_tree_walk_stops_enumerating_once_the_deadline_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source, installed = tmp_path / "source", tmp_path / "installed"
    for root in (source, installed):
        root.mkdir()
        for index in range(10):
            _rewrite(root / f"file-{index}.txt", "x")
    yielded: list[str] = []
    real = os.scandir

    @contextmanager
    def counting(path: Path) -> Iterator[Iterator[os.DirEntry[str]]]:
        with real(path) as entries:
            def each() -> Iterator[os.DirEntry[str]]:
                for entry in entries:
                    yielded.append(entry.name)
                    yield entry

            yield each()

    monkeypatch.setattr(update_payload_proof, "os", SimpleNamespace(**{**vars(os), "scandir": counting}))
    ticks = iter([0.0, 0.0] + [100.0] * 100)
    assert not update_payload_proof._payload_trees_match(source, installed, 50.0, clock=lambda: next(ticks))
    assert len(yielded) == 3  # expired on the third entry; the rest were never enumerated


def test_redirected_home_custody_blocks_the_upfront_refresh(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import update_cli

    homes: list[object] = []
    touched: list[object] = []

    def unsettled(home: Path | None = None) -> NoReturn:
        homes.append(home)
        raise activation_preservation.PluginStateError("pending activation transaction")

    def refresh(*args: Any, **kwargs: Any) -> bool:
        touched.append(args)
        return True

    def update_registered(targets: object, *, pre_refreshed_contexts: object = None) -> bool:
        return True

    monkeypatch.setenv("COPILOT_HOME", str(world.home))
    monkeypatch.setattr(activation_preservation, "activation_custody", unsettled)
    monkeypatch.setattr(update_cli, "_core_helper", lambda name, local: local)
    monkeypatch.setattr(update_cli, "_resolve_copilot", lambda: "copilot")
    monkeypatch.setattr(update_cli, "_refresh_marketplace", refresh)
    status = update_acquisition.refresh_and_acquire_engine(world.repo, update_registered, {}, upfront=True, force=False)
    # The child's redirected home is the one whose pending transaction blocks refresh and skip.
    assert status.startswith("plugin state error:") and touched == [] and homes == [world.home.resolve()]


def _native(monkeypatch: pytest.MonkeyPatch, installed: Path) -> list[object]:
    """Stub custody and the native ``copilot plugin update`` runner; return the recorded runs."""
    runs: list[object] = []

    def run_acquisition(*args: Any, **kwargs: Any) -> SimpleNamespace:
        runs.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(activation_preservation, "activation_custody", lambda **kwargs: contextlib.nullcontext(None))
    monkeypatch.setattr(reconcile, "core_installed_payload_dir", lambda name: installed)
    monkeypatch.setattr(_auth, "run_acquisition", run_acquisition)
    return runs


def test_linked_cache_root_allows_native_and_forced_acquisition(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(world)
    catalog = _read(world)
    assert catalog is not None
    link = tmp_path / "cache-link"
    _link(link, world.cache)
    env = {"COPILOT_HOME": str(world.home), "COPILOT_CACHE_HOME": str(link)}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(_auth, "child_environment", lambda cwd: {"env": env})
    runs = _native(monkeypatch, world.installed)
    # The linked cache root only withdraws the optional skip; acquisition itself never raises.
    for proof in (catalog, None):
        assert update_acquisition.acquire(PLUGIN, MARKETPLACE, "copilot", cwd=world.repo, refreshed_catalog=proof) == "OK"
    assert len(runs) == 2


def test_acquire_defers_auth_preparation_until_promoted_overlay_is_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import promoted_footprint_overlay, update_auth_sources

    repo = tmp_path / "repo"
    repo.mkdir()
    overlay = {"active": False}
    prepared: list[tuple[object, bool]] = []

    @contextmanager
    def in_place(contexts: object, *, fallback_resolver: object) -> Iterator[dict[Path | None, Path | None]]:
        overlay["active"] = True
        try:
            yield {repo: repo}
        finally:
            overlay["active"] = False

    def marketplaces(context: Path | None) -> list[object]:
        prepared.append((context, overlay["active"]))
        return []

    monkeypatch.setenv("CE_UPDATE_AUTH", "on")
    monkeypatch.delenv("COPILOT_HOME", raising=False)
    monkeypatch.setattr(promoted_footprint_overlay, "promoted_acquisition_contexts", in_place)
    monkeypatch.setattr(update_auth_sources, "marketplaces", marketplaces)
    runs = _native(monkeypatch, tmp_path / "installed")
    with _auth.session():
        status = update_acquisition.acquire("agent-worktrees", MARKETPLACE, "copilot", cwd=repo, engine=True)
    # Auth is prepared once, against the active overlay, never cached for the pre-overlay marketplace.
    assert status == "OK" and len(runs) == 1 and prepared == [(repo, True)]


def test_catalog_read_stops_scanning_the_cache_once_the_deadline_passes(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for index in range(10):
        (world.cache / "marketplaces" / f"stale-{index}").mkdir()
    yielded: list[str] = []
    real = os.scandir

    @contextmanager
    def counting(path: Path) -> Iterator[Iterator[os.DirEntry[str]]]:
        with real(path) as entries:
            def each() -> Iterator[os.DirEntry[str]]:
                for entry in entries:
                    yielded.append(entry.name)
                    yield entry

            yield each()

    ticks = iter([0.0, 0.0] + [100.0] * 100)  # the budget starts at 0 and expires on the second entry
    monkeypatch.setattr(update_acquisition, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(update_acquisition, "os", SimpleNamespace(**{**vars(os), "scandir": counting}))
    assert _read(world) is None and len(yielded) == 2


def test_over_budget_proof_keeps_a_full_native_attempt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    now = [1000.0]
    seen: dict[str, Any] = {}

    def proof(*args: Any, deadline: float, **kwargs: Any) -> bool:
        now[0] = deadline  # the proof runs until its deadline
        return False

    def run_acquisition(*args: Any, **kwargs: Any) -> SimpleNamespace:
        seen["timeout"] = kwargs["timeout"]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(update_acquisition, "monotonic", lambda: now[0])
    monkeypatch.setattr(update_acquisition, "_current_in_catalog", proof)
    monkeypatch.setattr(reconcile, "core_installed_payload_dir", lambda name: tmp_path)
    monkeypatch.setattr(_auth, "blocked", lambda cwd, marketplace: False)
    monkeypatch.setattr(_auth, "child_environment", lambda cwd: {"env": {}})
    monkeypatch.setattr(_auth, "run_acquisition", run_acquisition)
    status = update_acquisition._acquire(
        PLUGIN, MARKETPLACE, "copilot", cwd=tmp_path, engine=True, started=1000.0 - 550.0, refreshed_catalog=PROOF,
    )
    assert status == "OK" and seen["timeout"] == pytest.approx(update_acquisition._ATTEMPT_TIMEOUT_S)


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
    _not_regular(monkeypatch, update_payload_proof, world.catalog / ".git" / "HEAD")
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

    def racing(source: Path, installed: Path, deadline: float, **kwargs: Any) -> bool:
        matched = walk(source, installed, deadline, **kwargs)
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


def test_over_budget_proof_disables_the_skip_and_keeps_the_acquisition_reserve(
    monkeypatch: pytest.MonkeyPatch, world: World,
) -> None:
    _install(world)
    catalog = _read(world)
    assert catalog is not None
    reserve = update_acquisition._TOTAL_BUDGET_S - update_acquisition._ATTEMPT_TIMEOUT_S
    # With no time left for the proof, acquisition still gets its full attempt.
    status, spawned = _acquire(monkeypatch, world, catalog, started=time.monotonic() - reserve)
    assert status == "OK" and len(spawned) == 1
    current = update_acquisition._current_in_catalog
    assert current(PLUGIN, MARKETPLACE, world.repo, catalog, deadline=time.monotonic() + 60)
    ticks = iter(range(0, 100_000, 30))
    monkeypatch.setattr(update_acquisition, "monotonic", lambda: float(next(ticks)))
    assert not current(PLUGIN, MARKETPLACE, world.repo, catalog, deadline=60.0)  # expires mid-walk
