"""Tests for worktree_manager.main_marketplace."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from worktree_manager import main_marketplace, promoted_footprint
from worktree_manager.runtime_source import ResolvedSource
from worktree_manager.runtime_source_config import RuntimeSource


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return res.stdout.strip()


def _make_promoted_repo(
    tmp_path: Path,
    *,
    role_version_1: str = "0.8.2-dev1",
    role_version_2: str = "0.8.3-dev1",
) -> tuple[Path, tuple[str, str], tuple[str, str]]:
    repo = tmp_path / "ce-main-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")

    # Seed base main commit.
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "seed main")
    main_before_1 = _git(repo, "rev-parse", "HEAD")

    def _commit_promotion(main_before: str, dev_head: str, roles_version: str, *, extra_file: str | None = None) -> tuple[str, str]:
        mp_dir = repo / ".github" / "plugin"
        mp_dir.mkdir(parents=True, exist_ok=True)
        (mp_dir / "marketplace.json").write_text(
            json.dumps({
                "name": "copilot-extensions",
                "plugins": [
                    {"name": "agent-roles", "source": "plugins/agent-roles"},
                    {"name": "efforts", "source": "plugins/efforts"},
                ],
            }),
            encoding="utf-8",
        )
        roles_dir = repo / "plugins" / "agent-roles"
        roles_dir.mkdir(parents=True, exist_ok=True)
        (roles_dir / "plugin.json").write_text(
            json.dumps({"name": "agent-roles", "version": roles_version}),
            encoding="utf-8",
        )
        efforts_dir = repo / "plugins" / "efforts"
        efforts_dir.mkdir(parents=True, exist_ok=True)
        (efforts_dir / "plugin.json").write_text(
            json.dumps({"name": "efforts", "version": "0.1.0-dev1"}),
            encoding="utf-8",
        )
        stale_path = roles_dir / "stale.txt"
        if extra_file is not None:
            stale_path.write_text(extra_file, encoding="utf-8")
        elif stale_path.exists():
            stale_path.unlink()
        (repo / promoted_footprint.PIPELINE_STATE_PATH).write_text(
            json.dumps({
                "schema": promoted_footprint.PIPELINE_STATE_SCHEMA,
                "version": 1,
                "last_promotion": {
                    "dev_head": dev_head,
                    "main_before": main_before,
                    "release_id": dev_head,
                    "tag": f"promote-dev-{dev_head}",
                },
            }),
            encoding="utf-8",
        )
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", f"promote {roles_version}")
        return _git(repo, "rev-parse", "HEAD"), _git(repo, "rev-parse", "HEAD^{tree}")

    c1 = _commit_promotion(main_before_1, "1" * 40, role_version_1, extra_file="v1-only\n")
    c2 = _commit_promotion(c1[0], "2" * 40, role_version_2, extra_file=None)
    return repo, c1, c2


def test_sync_main_marketplace_materializes_updates_and_prunes_stale_files(
    tmp_path: Path,
) -> None:
    repo, (c1, t1), (c2, t2) = _make_promoted_repo(tmp_path)
    suite_root = tmp_path / "suite"
    selection = RuntimeSource("main", repo=str(repo))

    target1 = main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c1, t1, c2, c2),
        suite_root=suite_root,
    )
    assert target1 == suite_root / "main-marketplace"
    assert not (target1 / ".git").exists()
    assert not (target1 / ".changefiles").exists()
    assert json.loads((target1 / "plugins" / "agent-roles" / "plugin.json").read_text(encoding="utf-8"))["version"] == "0.8.2-dev1"
    assert (target1 / "plugins" / "agent-roles" / "stale.txt").is_file()
    state1 = json.loads((suite_root / "main-marketplace-state.json").read_text(encoding="utf-8"))
    assert state1["commit"] == c1
    assert state1["tree"] == t1
    assert state1["dev_head"] == "1" * 40

    # Fast no-op when already at c1.
    assert main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c1, t1, c2, c2),
        suite_root=suite_root,
    ) == target1

    # Advancing to c2 updates plugins in place and removes stale files.
    target2 = main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c2, t2, c2, c2),
        suite_root=suite_root,
    )
    assert target2 == target1
    assert json.loads((target2 / "plugins" / "agent-roles" / "plugin.json").read_text(encoding="utf-8"))["version"] == "0.8.3-dev1"
    assert not (target2 / "plugins" / "agent-roles" / "stale.txt").exists()
    state2 = json.loads((suite_root / "main-marketplace-state.json").read_text(encoding="utf-8"))
    assert state2["commit"] == c2
    assert state2["dev_head"] == "2" * 40


def test_sync_main_marketplace_rejects_raw_dev_commit_with_changefiles(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "raw-dev"
    repo.mkdir()
    _git(repo, "init", "-b", "dev")
    (repo / ".changefiles").mkdir()
    (repo / ".changefiles" / "pending.json").write_text("{}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "raw dev")
    commit = _git(repo, "rev-parse", "HEAD")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    selection = RuntimeSource("main", repo=str(repo))

    with pytest.raises(promoted_footprint.PromotedFootprintError, match="raw source footprint"):
        main_marketplace.sync_main_marketplace(
            ResolvedSource(selection, repo, commit, tree, commit, commit),
            suite_root=tmp_path / "suite",
        )
    assert not (tmp_path / "suite" / "main-marketplace").exists()


def test_sync_main_marketplace_lock_excludes_promoted_override_read_lease(
    tmp_path: Path,
) -> None:
    from plugin_resolve import promoted_override

    repo, (c1, t1), (c2, t2) = _make_promoted_repo(tmp_path)
    suite_root = tmp_path / "suite"
    selection = RuntimeSource("main", repo=str(repo))

    target = main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c1, t1, c2, c2),
        suite_root=suite_root,
    )
    assert (suite_root / ".main-marketplace.rw.lock").is_file()

    # Holding the shared read lease on main-marketplace must block the exclusive writer lock.
    with promoted_override.hold_promoted_footprint_read_lease(target, timeout=5.0):
        with pytest.raises(TimeoutError, match=r"\.main-marketplace\.rw\.lock"):
            main_marketplace.sync_main_marketplace(
                ResolvedSource(selection, repo, c2, t2, c2, c2),
                suite_root=suite_root,
                lock_timeout=0.15,
            )

    # Once the read lease is released, the writer succeeds immediately.
    main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c2, t2, c2, c2),
        suite_root=suite_root,
        lock_timeout=5.0,
    )
    assert json.loads((suite_root / "main-marketplace-state.json").read_text(encoding="utf-8"))["commit"] == c2


def test_sync_main_marketplace_in_progress_marker_fails_closed_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugin_resolve import promoted_override

    repo, (c1, t1), (c2, t2) = _make_promoted_repo(tmp_path)
    suite_root = tmp_path / "suite"
    (suite_root).mkdir()
    (suite_root / "install-footprint").write_text("new\n", encoding="utf-8")
    selection = RuntimeSource("main", repo=str(repo))

    target = main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c1, t1, c2, c2),
        suite_root=suite_root,
    )
    marker = target / main_marketplace.IN_PROGRESS_MARKER_NAME
    assert not marker.exists()

    # Simulate a crash mid-sync after marker creation.
    observed_marker_during_sync: list[bool] = []
    real_sync = main_marketplace._sync_tree_in_place

    def failing_sync(src: Path, dst: Path, *, deadline: float | None = None) -> None:
        observed_marker_during_sync.append(marker.is_file())
        raise OSError("simulated mid-mirror failure")

    monkeypatch.setattr(main_marketplace, "_sync_tree_in_place", failing_sync)
    with pytest.raises(OSError, match="simulated mid-mirror failure"):
        main_marketplace.sync_main_marketplace(
            ResolvedSource(selection, repo, c2, t2, c2, c2),
            suite_root=suite_root,
        )
    assert observed_marker_during_sync == [True]
    assert marker.is_file()
    # State did not advance to c2.
    assert json.loads((suite_root / "main-marketplace-state.json").read_text(encoding="utf-8"))["commit"] == c1
    # Readers fail closed while marker remains, and _is_current treats even c1 as dirty.
    with pytest.raises(promoted_override.PromotedOverrideError, match="interrupted mid-mirror"):
        promoted_override.resolve_promoted_marketplace_override(root=suite_root, env={})
    assert not main_marketplace._is_current(target, suite_root / "main-marketplace-state.json", c1, t1)

    # Next sync heals the tree, writes state, and removes the marker.
    monkeypatch.setattr(main_marketplace, "_sync_tree_in_place", real_sync)
    main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c2, t2, c2, c2),
        suite_root=suite_root,
    )
    assert not marker.exists()
    assert json.loads((suite_root / "main-marketplace-state.json").read_text(encoding="utf-8"))["commit"] == c2
    resolved_override = promoted_override.resolve_promoted_marketplace_override(root=suite_root, env={})
    assert resolved_override is not None
    assert resolved_override.marketplace_dir == target.resolve()


def test_sync_tree_in_place_handles_file_dir_transitions_and_pruning_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()

    # File in dst becomes directory in src; directory in dst becomes file in src.
    (dst / "flip_to_dir").write_text("was file\n", encoding="utf-8")
    (dst / "flip_to_file").mkdir()
    (dst / "flip_to_file" / "nested.txt").write_text("nested\n", encoding="utf-8")
    (dst / "stale.txt").write_text("stale\n", encoding="utf-8")
    (dst / main_marketplace.IN_PROGRESS_MARKER_NAME).write_text("{}\n", encoding="utf-8")

    (src / "flip_to_dir").mkdir()
    (src / "flip_to_dir" / "child.txt").write_text("now dir\n", encoding="utf-8")
    (src / "flip_to_file").write_text("now file\n", encoding="utf-8")

    main_marketplace._sync_tree_in_place(src, dst)
    assert (dst / "flip_to_dir" / "child.txt").read_text(encoding="utf-8") == "now dir\n"
    assert (dst / "flip_to_file").read_text(encoding="utf-8") == "now file\n"
    assert not (dst / "stale.txt").exists()
    assert (dst / main_marketplace.IN_PROGRESS_MARKER_NAME).is_file()

    # Pruning OSError must propagate rather than being silently swallowed.
    (dst / "locked_stale.txt").write_text("locked\n", encoding="utf-8")

    def fail_unlink(path: Path, *, deadline: float | None = None) -> None:
        if path.name == "locked_stale.txt":
            raise PermissionError("locked stale file")
        path.unlink(missing_ok=True)

    monkeypatch.setattr(main_marketplace, "_unlink_with_retry", fail_unlink)
    with pytest.raises(PermissionError, match="locked stale file"):
        main_marketplace._sync_tree_in_place(src, dst)


def test_sync_tree_in_place_updates_executable_bit_when_bytes_unchanged(
    tmp_path: Path,
) -> None:
    if os.name == "nt":
        pytest.skip("POSIX executable mode bits are not enforced on Windows")
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (src / "run.sh").write_bytes(b"#!/bin/sh\necho hi\n")
    (src / "run.sh").chmod(0o755)
    (dst / "run.sh").write_bytes(b"#!/bin/sh\necho hi\n")
    (dst / "run.sh").chmod(0o644)

    main_marketplace._sync_tree_in_place(src, dst)
    assert bool((dst / "run.sh").stat().st_mode & 0o111)


def test_sync_main_marketplace_propagates_walk_error_without_advancing_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, (c1, t1), (c2, t2) = _make_promoted_repo(tmp_path)
    suite_root = tmp_path / "suite"
    selection = RuntimeSource("main", repo=str(repo))

    target = main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c1, t1, c2, c2),
        suite_root=suite_root,
    )
    marker = target / main_marketplace.IN_PROGRESS_MARKER_NAME
    # Force full-sync recovery path so os.walk pruning runs and propagates errors.
    marker.write_text("{}\n", encoding="utf-8")

    def failing_walk(
        top: Path | str,
        topdown: bool = True,
        onerror: object = None,
        followlinks: bool = False,
    ) -> object:
        assert callable(onerror)
        onerror(PermissionError("simulated directory enumeration failure"))
        return iter(())

    monkeypatch.setattr(os, "walk", failing_walk)
    with pytest.raises(PermissionError, match="simulated directory enumeration failure"):
        main_marketplace.sync_main_marketplace(
            ResolvedSource(selection, repo, c2, t2, c2, c2),
            suite_root=suite_root,
        )
    assert marker.is_file()
    assert json.loads((suite_root / "main-marketplace-state.json").read_text(encoding="utf-8"))["commit"] == c1


def test_sync_main_marketplace_stages_archive_before_acquiring_exclusive_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, (c1, t1), (c2, t2) = _make_promoted_repo(tmp_path)
    suite_root = tmp_path / "suite"
    selection = RuntimeSource("main", repo=str(repo))

    events: list[str] = []
    real_archive = main_marketplace._git_archive
    real_lock = main_marketplace._exclusive_lock

    def traced_archive(checkout: Path, commit: str, *, deadline: float | None = None) -> bytes:
        events.append("archive")
        return real_archive(checkout, commit, deadline=deadline)

    from contextlib import contextmanager
    from collections.abc import Iterator

    @contextmanager
    def traced_lock(
        lock_path: Path, *, timeout: float = 30.0, deadline: float | None = None,
    ) -> Iterator[None]:
        events.append("lock_enter")
        with real_lock(lock_path, timeout=timeout, deadline=deadline):
            yield
        events.append("lock_exit")

    monkeypatch.setattr(main_marketplace, "_git_archive", traced_archive)
    monkeypatch.setattr(main_marketplace, "_exclusive_lock", traced_lock)

    main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c1, t1, c2, c2),
        suite_root=suite_root,
    )
    assert events == ["archive", "lock_enter", "lock_exit"]


def test_sync_main_marketplace_in_place_avoids_staging_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, (c1, t1), (c2, t2) = _make_promoted_repo(tmp_path)
    suite_root = tmp_path / "suite"
    selection = RuntimeSource("main", repo=str(repo))

    target = main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c1, t1, c2, c2),
        suite_root=suite_root,
    )

    def fail_extract(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("in-place sync must not extract archive to a staging directory")

    monkeypatch.setattr(main_marketplace, "_safe_extract_tar", fail_extract)
    target2 = main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c2, t2, c2, c2),
        suite_root=suite_root,
    )
    assert target2 == target
    assert json.loads((target2 / "plugins" / "agent-roles" / "plugin.json").read_text(encoding="utf-8"))["version"] == "0.8.3-dev1"
    assert not list(suite_root.glob(".main-marketplace-staging-*"))


def test_sync_main_marketplace_in_place_rejects_windows_escaping_members_and_duplicate_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import tarfile

    repo, (c1, t1), (c2, t2) = _make_promoted_repo(tmp_path)
    suite_root = tmp_path / "suite"
    selection = RuntimeSource("main", repo=str(repo))
    target = main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c1, t1, c2, c2), suite_root=suite_root,
    )
    # Mark interrupted so in-place recovery runs the full _git_archive path.
    (target / main_marketplace.IN_PROGRESS_MARKER_NAME).write_text("{}\n", encoding="utf-8")

    def _tar_with(member_name: str, payload: bytes) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:") as tf:
            info = tarfile.TarInfo(member_name)
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
        return buf.getvalue()

    for bad_name in (r"..\outside.txt", r"C:\outside\escaped.txt", "plugins/bad:name.txt"):
        monkeypatch.setattr(
            main_marketplace, "_git_archive",
            lambda _co, _cm, *, deadline=None, _n=bad_name: _tar_with(_n, b"escape"),
        )
        with pytest.raises(ValueError, match="Unsafe tar member path"):
            main_marketplace.sync_main_marketplace(
                ResolvedSource(selection, repo, c2, t2, c2, c2), suite_root=suite_root,
            )
    assert not (suite_root / "outside.txt").exists()

    dup_json = b'{"plugins": [], "plugins": [{"name": "agent-roles", "source": "./plugins/agent-roles"}]}'
    monkeypatch.setattr(
        main_marketplace, "_git_archive",
        lambda _co, _cm, *, deadline=None: _tar_with(".github/plugin/marketplace.json", dup_json),
    )
    with pytest.raises(promoted_footprint.PromotedFootprintError, match="Duplicate"):
        main_marketplace.sync_main_marketplace(
            ResolvedSource(selection, repo, c2, t2, c2, c2), suite_root=suite_root,
        )


def test_sync_tree_in_place_replaces_existing_symlinked_leaf_pointing_outside(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("external\n", encoding="utf-8")
    dst = tmp_path / "marketplace"
    dst.mkdir()
    leaf = dst / "leaf.txt"
    try:
        leaf.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks require elevated privileges on this host")
    main_marketplace._sync_tree_in_place((set(), {Path("leaf.txt"): (b"replaced\n", False)}), dst)
    assert not leaf.is_symlink()
    assert leaf.read_text(encoding="utf-8") == "replaced\n"
    assert outside.read_text(encoding="utf-8") == "external\n"


def test_sync_main_marketplace_from_checkout_resolves_tree_and_validates(
    tmp_path: Path,
) -> None:
    repo, (c1, t1), (c2, _t2) = _make_promoted_repo(tmp_path)
    suite_root = tmp_path / "suite"

    target = main_marketplace.sync_main_marketplace_from_checkout(
        repo, c1, suite_root=suite_root,
    )
    assert target == suite_root / "main-marketplace"
    state = json.loads((suite_root / "main-marketplace-state.json").read_text(encoding="utf-8"))
    assert state["commit"] == c1
    assert state["tree"] == t1

    # Updating to c2 through the checkout helper works identically.
    target2 = main_marketplace.sync_main_marketplace_from_checkout(
        repo, c2, suite_root=suite_root,
    )
    assert target2 == target
    state2 = json.loads((suite_root / "main-marketplace-state.json").read_text(encoding="utf-8"))
    assert state2["commit"] == c2

    with pytest.raises(ValueError, match="40-char commit SHA"):
        main_marketplace.sync_main_marketplace_from_checkout(repo, "not-a-sha", suite_root=suite_root)


def test_footprint_migration_receiver_refreshes_promoted_overlays_post_switch(
    tmp_path: Path,
) -> None:
    from worktree_manager import (
        footprint_migration as migration,
        footprint_migration_footprints as fm_footprints,
        footprint_migration_receivers as receivers,
        footprint_migration_state as states,
    )

    home = tmp_path / "home"
    home.mkdir()
    captured: list[tuple[Path, str, Path]] = []

    def fake_refresher(h: Path, side: str, log: Path) -> dict[str, object]:
        captured.append((h, side, log))
        return {"status": "ok", "exit_code": 0, "side": side}

    steps = receivers.ReceiverSteps(
        runner=lambda *_a: 0,
        overlay_refresher=fake_refresher,
    )
    ctx_fwd = migration.Context(
        home=home,
        direction=migration.FORWARD,
        state=states.StateMap(),
        migration_id="mig-fwd",
    )
    res_fwd = steps.restore_deferred(ctx_fwd, outgoing=False)
    assert res_fwd["promotedOverlays"] == {"status": "ok", "exit_code": 0, "side": "new"}
    assert captured[-1][:2] == (home, "new")

    # Backward rollback refreshes overlays on the legacy side to retire main-marketplace overlays.
    ctx_back = migration.Context(
        home=home,
        direction=migration.BACKWARD,
        state=states.StateMap(),
        migration_id="mig-back",
    )
    res_back = steps.restore_deferred(ctx_back, outgoing=False)
    assert res_back["promotedOverlays"] == {"status": "ok", "exit_code": 0, "side": "legacy"}
    assert captured[-1][:2] == (home, "legacy")

    # Partial/failing overlay refresh records diagnostics without failing migration.
    steps_err = receivers.ReceiverSteps(
        runner=lambda *_a: 0,
        overlay_refresher=lambda *_a: (_ for _ in ()).throw(OSError("simulated overlay error")),
    )
    res_err = steps_err.restore_deferred(ctx_fwd, outgoing=False)
    assert res_err["failures"] == []
    assert res_err["promotedOverlays"]["status"] == "error"
    assert any("promoted-footprint overlay refresh skipped" in note for note in res_err["notes"])

    # Direct helper skips cleanly when no agent-worktrees launcher is installed on that side.
    skip = fm_footprints.refresh_promoted_overlays(home, "new", tmp_path / "services.log")
    assert skip == {"status": "skipped", "reason": "launcher-missing", "side": "new"}


def test_rollback_with_prechange_legacy_slot_restores_user_global_settings_from_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rolling back to a retained pre-change legacy slot restores ~/.copilot/settings.json directly from the ledger."""
    from worktree_manager import (
        _promoted_user_settings_rollback as user_rb,
        footprint_migration_footprints as fm_footprints,
        footprint_migration_services as fm_services,
    )

    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")

    copilot_home = home / ".copilot"
    copilot_home.mkdir()
    settings_path = copilot_home / "settings.json"
    stamped = {"source": {"source": "directory", "path": str(suite / "main-marketplace")}}
    prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    banner = "// operator settings header\n"
    settings_path.write_text(
        banner + json.dumps({"theme": "dark", "extraKnownMarketplaces": {"copilot-extensions": stamped}}, indent=2) + "\n",
        encoding="utf-8",
    )

    ledger = user_rb.user_ledger_path(suite)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    norm_key = user_rb._normalize_settings_key(settings_path)
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA,
            "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                norm_key: {
                    "settings_path": str(settings_path),
                    "had_prior": True,
                    "prior_value": prior,
                    "stamped_value": stamped,
                    "pending": False,
                }
            },
        }),
        encoding="utf-8",
    )

    # Simulate a retained pre-change legacy agent-worktrees launcher that exits 0 without touching the ledger.
    legacy_launcher = home / ".agent-worktrees" / "versions" / "0.1.0" / "agent-worktrees.py"
    legacy_launcher.parent.mkdir(parents=True)
    legacy_launcher.write_text("# pre-change legacy slot\n", encoding="utf-8")
    monkeypatch.setattr(
        fm_services, "side_launcher", lambda _h, _app, _side: (legacy_launcher, legacy_launcher.parent),
    )
    monkeypatch.setattr(fm_footprints, "run_logged", lambda *_a, **_kw: 0)

    log = tmp_path / "rollback.log"
    report = fm_footprints.refresh_promoted_overlays(home, "legacy", log)
    assert report["status"] == "ok", report
    assert report["user_global_rollback"]["status"] == "ok"
    assert report["user_global_rollback"]["results"][0]["action"] == "restored_prior"
    assert not ledger.exists()

    raw = settings_path.read_text(encoding="utf-8")
    assert raw.startswith(banner)
    restored = json.loads(raw[len(banner):])
    assert restored["theme"] == "dark"
    assert restored["extraKnownMarketplaces"]["copilot-extensions"] == prior

    # Missing legacy launcher keeps top-level status="skipped" while reporting user_global_rollback separately.
    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}),
        encoding="utf-8",
    )
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA,
            "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                norm_key: {
                    "settings_path": str(settings_path),
                    "had_prior": True,
                    "prior_value": prior,
                    "stamped_value": stamped,
                    "pending": False,
                }
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(fm_services, "side_launcher", lambda _h, _app, _side: (None, False))
    report_missing = fm_footprints.refresh_promoted_overlays(home, "legacy", log)
    assert report_missing["status"] == "skipped"
    assert report_missing["reason"] == "launcher-missing"
    assert report_missing["user_global_rollback"]["status"] == "ok"
    assert json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == prior

    # Idempotent CLI retry (`worktree-manager footprint migrate --restore-user-marketplace`)
    # restores pending user profiles without switching footprints again, even with a shared reader open.
    from plugin_activation.state import open_binary_shared
    from worktree_manager import footprint_migration_cli as fm_cli

    settings_path.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}),
        encoding="utf-8",
    )
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA,
            "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                norm_key: {
                    "settings_path": str(settings_path),
                    "had_prior": True,
                    "prior_value": prior,
                    "stamped_value": stamped,
                    "pending": False,
                }
            },
        }),
        encoding="utf-8",
    )
    args = fm_cli.parse_arguments(["migrate", "--restore-user-marketplace"])
    with open_binary_shared(settings_path):
        retry_res = fm_cli.inspection(home, args)
    assert retry_res is not None
    assert retry_res["outcome"] == "restored"
    assert fm_cli.exit_code(retry_res) == 0
    assert json.loads(settings_path.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == prior
    # Second invocation is idempotent (unchanged, exit 0).
    retry_again = fm_cli.inspection(home, args)
    assert retry_again is not None and retry_again["outcome"] == "restored"

    # Unavailable recorded profile is retained as pending_unavailable_profile (status="partial") for retry.
    unavailable_sp = home / "offline-profile" / "settings.json"
    unavail_key = user_rb._normalize_settings_key(unavailable_sp)
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA,
            "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                unavail_key: {
                    "settings_path": str(unavailable_sp),
                    "had_prior": True,
                    "prior_value": prior,
                    "stamped_value": stamped,
                    "pending": False,
                }
            },
        }),
        encoding="utf-8",
    )
    unavail_res = user_rb.rollback_user_global_marketplace_from_ledger(home)
    assert unavail_res["status"] == "partial"
    assert unavail_res["results"][0]["action"] == "pending_unavailable_profile"
    assert ledger.is_file()
    # Once the profile directory returns, retry restores it cleanly and removes the ledger.
    unavailable_sp.parent.mkdir(parents=True)
    unavailable_sp.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}),
        encoding="utf-8",
    )
    retry_after_return = fm_cli.inspection(home, args)
    assert retry_after_return is not None and retry_after_return["outcome"] == "restored"
    assert json.loads(unavailable_sp.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == prior
    assert not ledger.exists()

    # Partial legacy rollback note names a verified retained new-side Manager launcher (not an older legacy front door).
    from worktree_manager import (
        footprint_migration as migration,
        footprint_migration_receivers as receivers,
        footprint_migration_state as states,
    )

    retained_slot = suite / "apps" / "worktree-manager" / "versions" / "0.1.0"
    retained_wm = retained_slot / ("worktree-manager.ps1" if os.name == "nt" else "worktree-manager")
    retained_wm.parent.mkdir(parents=True, exist_ok=True)
    retained_wm.write_text("# retained ledger-capable Manager\n", encoding="utf-8")
    (suite / "apps" / "worktree-manager" / "current-version").write_text("0.1.0\n", encoding="utf-8")
    wm_desc = (
        retained_slot / ".venv" / "Lib" / "site-packages" / "worktree_manager" / "data" / "user-marketplace-rollback-v1.json"
        if os.name == "nt"
        else retained_slot / ".venv" / "lib" / "python3.12" / "site-packages" / "worktree_manager" / "data" / "user-marketplace-rollback-v1.json"
    )
    wm_desc.parent.mkdir(parents=True, exist_ok=True)
    wm_desc.write_text(
        json.dumps({
            "contract": "worktree-manager.user-marketplace-rollback",
            "version": 1,
            "capabilities": ["promoted-user-marketplace-rollback"],
        }),
        encoding="utf-8",
    )
    monkeypatch.undo()
    steps_partial = receivers.ReceiverSteps(
        runner=lambda *_a: 0,
        overlay_refresher=lambda _h, _s, _l: {
            "status": "partial",
            "side": "legacy",
            "user_global_rollback": {"status": "partial", "results": [], "errors": [{"error": "lock timeout"}]},
        },
    )
    ctx_back = migration.Context(
        home=home, direction=migration.BACKWARD, state=states.StateMap(), migration_id="mig-rb-partial",
    )
    res_partial = steps_partial.restore_deferred(ctx_back, outgoing=False)
    assert any(
        str(retained_wm) in note and "--restore-user-marketplace" in note
        for note in res_partial["notes"]
    ), res_partial["notes"]

    # When no verified retained new-side Manager exists (only older legacy front door), note instructs upgrade.
    wm_desc.unlink()
    res_old_mgr = steps_partial.restore_deferred(ctx_back, outgoing=False)
    assert any(
        "upgrade worktree-manager" in note and str(retained_wm) not in note
        for note in res_old_mgr["notes"]
    ), res_old_mgr["notes"]

    # Cross-writer test: feed Manager rollback a ledger written by the real agent_worktrees writer,
    # including a pending record whose pending_stamped_value differs from stamped_value.
    import sys

    aw_src = str(Path(__file__).resolve().parents[2] / "plugins" / "agent-worktrees" / "src")
    if aw_src not in sys.path:
        sys.path.insert(0, aw_src)
    from agent_worktrees import _promoted_user_settings as real_writer
    from plugin_resolve import PromotedMarketplaceOverride

    home2 = tmp_path / "cross-writer-home"
    suite2 = home2 / ".copilot-extensions"
    market2 = suite2 / "main-marketplace"
    market2.mkdir(parents=True)
    (suite2 / "install-footprint").write_text("new\n", encoding="utf-8")
    (suite2 / "main-marketplace-state.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.main-marketplace",
            "version": 1,
            "commit": "a" * 40,
            "tree": "b" * 40,
            "source_repo": "https://github.com/ThomasMichon/copilot-extensions.git",
            "path": str(market2),
        }),
        encoding="utf-8",
    )
    ch2 = home2 / ".copilot"
    ch2.mkdir()
    sp2 = ch2 / "settings.json"
    sp2.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior}}), encoding="utf-8")
    ov2 = PromotedMarketplaceOverride(
        footprint_root=market2, generation_root=market2, marketplace_dir=market2,
        generation_dir="main-marketplace", source_commit="a" * 40, plugins={},
    )
    assert real_writer.sync_user_global_marketplace(ov2, suite_root=suite2, copilot_home=ch2, env={})["changed"] is True
    # Simulate an interrupted update with a distinct pending_stamped_value written by real_writer.
    pending_stamp = {"source": {"source": "directory", "path": market2.as_posix() + "/"}}
    real_writer._update_user_ledger_entry(
        suite2,
        sp2,
        {
            "settings_path": str(sp2),
            "had_prior": True,
            "prior_value": prior,
            "stamped_value": ov2.marketplace_definition(),
            "pending_stamped_value": pending_stamp,
            "pending": True,
        },
    )
    sp2.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": pending_stamp}}), encoding="utf-8")
    (suite2 / "install-footprint").write_text("legacy\n", encoding="utf-8")
    monkeypatch.setattr(fm_services, "side_launcher", lambda _h, _app, _side: (legacy_launcher, True))
    monkeypatch.setattr(fm_footprints, "run_logged", lambda *_a, **_kw: 0)
    cross_report = fm_footprints.refresh_promoted_overlays(home2, "legacy", tmp_path / "cross.log")
    assert cross_report["status"] == "ok"
    assert cross_report["user_global_rollback"]["status"] == "ok"
    assert json.loads(sp2.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == prior
    assert not user_rb.user_ledger_path(suite2).exists()

    # Deeply nested JSON (RecursionError) in one recorded profile records an error for that profile
    # without aborting restoration of subsequent healthy profiles.
    home3 = tmp_path / "rec-home"
    suite3 = home3 / ".copilot-extensions"
    suite3.mkdir(parents=True)
    (suite3 / "install-footprint").write_text("legacy\n", encoding="utf-8")
    bad_p = home3 / "a-bad-profile" / "settings.json"
    good_p = home3 / "b-good-profile" / "settings.json"
    bad_p.parent.mkdir(parents=True)
    good_p.parent.mkdir(parents=True)
    bad_p.write_text('{"a":' * 10000 + "1" + "}" * 10000, encoding="utf-8")
    good_p.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}), encoding="utf-8")
    ledger3 = user_rb.user_ledger_path(suite3)
    ledger3.parent.mkdir(parents=True, exist_ok=True)
    ledger3.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA,
            "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(bad_p): {
                    "settings_path": str(bad_p), "had_prior": True,
                    "prior_value": prior, "stamped_value": stamped, "pending": False,
                },
                user_rb._normalize_settings_key(good_p): {
                    "settings_path": str(good_p), "had_prior": True,
                    "prior_value": prior, "stamped_value": stamped, "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )
    rb3 = user_rb.rollback_user_global_marketplace_from_ledger(home3)
    assert rb3["status"] == "partial"
    assert any(err["settings_path"] == str(bad_p) for err in rb3["errors"])
    assert json.loads(good_p.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == prior

    # Finding #7: --restore-user-marketplace --dry-run previews outcomes without locking or mutating files.
    home4 = tmp_path / "dryrun-home"
    suite4 = home4 / ".copilot-extensions"
    suite4.mkdir(parents=True)
    (suite4 / "install-footprint").write_text("legacy\n", encoding="utf-8")
    dr_sp = home4 / ".copilot" / "settings.json"
    dr_sp.parent.mkdir(parents=True)
    dr_sp.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}), encoding="utf-8")
    dr_before = dr_sp.read_bytes()
    ledger4 = user_rb.user_ledger_path(suite4)
    ledger4.parent.mkdir(parents=True, exist_ok=True)
    ledger4.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA,
            "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(dr_sp): {
                    "settings_path": str(dr_sp), "had_prior": True,
                    "prior_value": prior, "stamped_value": stamped, "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )
    dr_args = fm_cli.parse_arguments(["migrate", "--restore-user-marketplace", "--dry-run"])
    dr_res = fm_cli.inspection(home4, dr_args)
    assert dr_res is not None and dr_res["outcome"] == "preview" and dr_res["dryRun"] is True
    assert fm_cli.exit_code(dr_res) == 0
    assert dr_res["userGlobalRollback"]["results"][0]["action"] == "would_restore_prior"
    assert dr_sp.read_bytes() == dr_before
    assert not (dr_sp.parent / "settings.json.lock").exists()
    assert ledger4.is_file()

    # Finding #11: Manager retry refuses ledger targets whose filename is not settings.json.
    other_file = home4 / ".copilot" / "other.json"
    other_file.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}), encoding="utf-8")
    other_before = other_file.read_bytes()
    ledger4.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA,
            "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(other_file): {
                    "settings_path": str(other_file), "had_prior": True,
                    "prior_value": prior, "stamped_value": stamped, "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )
    with pytest.raises(user_rb.UserSettingsRollbackError, match="non-settings.json"):
        user_rb.rollback_user_global_marketplace_from_ledger(home4)
    assert other_file.read_bytes() == other_before

    # Finding #12: interrupted first stamp (pending=True, existed_before=False) retains ledger
    # when only the empty mount-point directory is visible, and removes the stamp once storage returns.
    mnt_dir = home4 / "mounted-profile"
    mnt_dir.mkdir(parents=True)
    mnt_sp = mnt_dir / "settings.json"
    ledger4.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA,
            "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(mnt_sp): {
                    "settings_path": str(mnt_sp), "had_prior": False,
                    "prior_value": None, "stamped_value": stamped,
                    "pending_stamped_value": stamped, "pending": True, "existed_before": False,
                },
            },
        }),
        encoding="utf-8",
    )
    unmounted_rb = user_rb.rollback_user_global_marketplace_from_ledger(home4)
    assert unmounted_rb["status"] == "partial"
    assert unmounted_rb["results"][0]["action"] == "pending_unavailable_settings"
    assert ledger4.is_file()
    # Volume returns with the first stamp on disk -> retry removes it and cleans up ledger.
    mnt_sp.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}), encoding="utf-8")
    remounted_rb = user_rb.rollback_user_global_marketplace_from_ledger(home4)
    assert remounted_rb["status"] == "ok"
    assert remounted_rb["results"][0]["action"] == "retired"
    assert "copilot-extensions" not in json.loads(mnt_sp.read_text(encoding="utf-8"))["extraKnownMarketplaces"]
    assert not ledger4.exists()


def test_select_and_refresh_accept_verified_main_marketplace_stamp_for_prior_github_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After user-global reconciliation to main-marketplace, Manager repair still resolves
    a pre-refresh GitHub binding while acquiring from the local main-marketplace directory."""
    from typing import Any

    from worktree_manager import _installation_context
    from worktree_manager import engine_origin as origin_api

    primitive: Any = _installation_context

    plugin = "agent-worktrees"
    profile = tmp_path / "profile"
    copilot_home = profile / ".copilot"
    durable = profile / ".copilot-extensions"
    main_mp = durable / "main-marketplace"
    (main_mp / ".github" / "plugin").mkdir(parents=True)
    mp_plugin = main_mp / "plugins" / plugin
    (mp_plugin / "scripts").mkdir(parents=True)
    (mp_plugin / "plugin.json").write_text(
        json.dumps({"name": plugin, "version": "1.0.0"}), encoding="utf-8",
    )
    (mp_plugin / "scripts" / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (mp_plugin / "scripts" / "install.ps1").write_text("exit 0\n", encoding="utf-8")
    (main_mp / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({
            "name": "copilot-extensions",
            "plugins": [{"name": plugin, "source": f"./plugins/{plugin}"}],
        }),
        encoding="utf-8",
    )
    (main_mp / ".github" / "release-pipeline-state.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.release-pipeline-state",
            "version": 1,
            "last_promotion": {"dev_head": "a" * 40},
        }),
        encoding="utf-8",
    )
    (durable / "install-footprint").write_text("new\n", encoding="utf-8")

    copilot_home.mkdir(parents=True)
    tools = tmp_path / "tools"
    tools.mkdir()
    cli = tools / ("copilot.exe" if os.name == "nt" else "copilot")
    cli.write_text("synthetic", encoding="utf-8")
    cli.chmod(0o700)

    github_def = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    gh_ident = primitive.source_identity(
        primitive.normalize_source(github_def["source"], copilot_home), "copilot-extensions",
    )

    stamped_def = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    # Leading // banner containing a Unicode line separator (U+2028) must be accepted consistently
    # by both plugin_resolve.registration.strict_json and installation_context.read_json.
    (copilot_home / "settings.json").write_text(
        "// operator \u2028 settings header\n"
        + json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped_def}}),
        encoding="utf-8",
    )
    from worktree_manager import _promoted_user_settings_rollback as user_rb

    sp_path = copilot_home / "settings.json"
    ledger_p = user_rb.user_ledger_path(durable)
    ledger_p.parent.mkdir(parents=True, exist_ok=True)
    ledger_p.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA,
            "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(sp_path): {
                    "settings_path": str(sp_path),
                    "had_prior": True,
                    "prior_value": github_def,
                    "stamped_value": stamped_def,
                    "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )
    payload = copilot_home / "installed-plugins" / "copilot-extensions" / plugin
    wrong_home = tmp_path / "decoy-home"
    wrong_home.mkdir()
    env = {
        "HOME": str(wrong_home if os.name == "nt" else profile),
        "USERPROFILE": str(profile),
        "PATH": str(tools),
        "COPILOT_HOME": str(copilot_home),
        "COPILOT_CACHE_HOME": str(tmp_path / "cache"),
    }

    selected = origin_api.select_registered_origin(
        primitive,
        copilot_home=copilot_home,
        plugin_id=plugin,
        source_fingerprint=gh_ident["fingerprint"],
        marketplace_id=gh_ident["marketplaceId"],
        payload_hint=payload,
        environment=env,
    )
    assert selected.source == f"{plugin}@copilot-extensions"
    assert selected.definition == stamped_def
    assert selected.provenance["source"]["kind"] == "github"
    assert selected.provenance["source"]["canonical"] == "github:thomasmichon/copilot-extensions"
    assert selected.provenance["sourceFingerprint"] == gh_ident["fingerprint"]

    # Directory marketplaces load in place; repair succeeds with an empty installed-plugins cache
    # without invoking native acquisition, keeping payloadRoot as the incumbent ownership path
    # and returning the leased mirror payload separately in artifactRoot.
    def forbidden_acquire(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise AssertionError("native acquisition must not run for verified standing main-marketplace")

    monkeypatch.setattr(origin_api, "_native_acquisition", forbidden_acquire)
    assert not (copilot_home / "installed-plugins").exists()
    from contextlib import ExitStack

    from worktree_manager.engine_acquisition_budget import TIMEOUT_ENV

    lock_path = durable / main_marketplace.MAIN_MARKETPLACE_LOCK_NAME
    # Holding the exclusive mirror lock blocks refresh_registered_origin (read lease is required).
    with main_marketplace._exclusive_lock(lock_path, timeout=5.0):
        with pytest.raises(RuntimeError, match="Timed out waiting for main-marketplace read lease"):
            origin_api.refresh_registered_origin(
                primitive, selected, environment={**env, TIMEOUT_ENV: "0.05"},
            )

    # Passing a caller-owned ExitStack keeps the shared read lease held across consumption.
    with ExitStack() as lease_stack:
        actual = origin_api.refresh_registered_origin(
            primitive, selected, environment=env, lease_stack=lease_stack,
        )
        assert actual["sourceFingerprint"] == gh_ident["fingerprint"]
        assert actual["source"]["canonical"] == "github:thomasmichon/copilot-extensions"
        assert Path(actual["payloadRoot"]).resolve() == payload.resolve()
        assert Path(actual["artifactRoot"]).resolve() == mp_plugin.resolve()
        assert not (copilot_home / "installed-plugins").exists()
        with pytest.raises(TimeoutError):
            with main_marketplace._exclusive_lock(lock_path, timeout=0.05):
                pass
    # Once the lease_stack exits, the exclusive lock succeeds immediately.
    with main_marketplace._exclusive_lock(lock_path, timeout=1.0):
        pass

    # Interrupted main-marketplace promotion: rollback ledger preserves upstream binding during selection,
    # while refresh_registered_origin refuses acquisition until the interrupted marker is cleared.
    in_prog = main_mp / ".local-promotion-in-progress.json"
    in_prog.write_text("{}", encoding="utf-8")
    selected_interrupted = origin_api.select_registered_origin(
        primitive,
        copilot_home=copilot_home,
        plugin_id=plugin,
        source_fingerprint=gh_ident["fingerprint"],
        marketplace_id=gh_ident["marketplaceId"],
        payload_hint=payload,
        environment=env,
    )
    assert selected_interrupted.provenance["sourceFingerprint"] == gh_ident["fingerprint"]
    with pytest.raises(RuntimeError, match="interrupted"):
        origin_api.refresh_registered_origin(primitive, selected_interrupted, environment=env)

    # During an interrupted promotion, adding ref or stableId to the live main-marketplace declaration
    # must NOT fall back to the old GitHub binding via the rollback ledger.
    for extra_field in ({"ref": "v1"}, {"stableId": "pinned-local"}):
        (copilot_home / "settings.json").write_text(
            json.dumps({
                "extraKnownMarketplaces": {
                    "copilot-extensions": {"source": {"source": "directory", "path": main_mp.as_posix(), **extra_field}},
                }
            }),
            encoding="utf-8",
        )
        with pytest.raises(RuntimeError, match="missing, foreign, or ambiguous"):
            origin_api.select_registered_origin(
                primitive,
                copilot_home=copilot_home,
                plugin_id=plugin,
                source_fingerprint=gh_ident["fingerprint"],
                marketplace_id=gh_ident["marketplaceId"],
                payload_hint=payload,
                environment=env,
            )
    (copilot_home / "settings.json").write_text(
        "// operator \u2028 settings header\n"
        + json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped_def}}),
        encoding="utf-8",
    )
    in_prog.unlink()

    # After rollback selects legacy, even a leftover promotion marker + pending ledger restore
    # must NOT make select_registered_origin accept main-marketplace as the captured GitHub binding.
    (durable / "install-footprint").write_text("legacy\n", encoding="utf-8")
    in_prog.write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="missing, foreign, or ambiguous"):
        origin_api.select_registered_origin(
            primitive,
            copilot_home=copilot_home,
            plugin_id=plugin,
            source_fingerprint=gh_ident["fingerprint"],
            marketplace_id=gh_ident["marketplaceId"],
            payload_hint=payload,
            environment=env,
        )
    in_prog.unlink()
    (durable / "install-footprint").write_text("new\n", encoding="utf-8")

    # Older source checkout SDK lacking _valid_pipeline_root and _logical_standing_main_source:
    # 1) Refuses clearly (no AttributeError) when a ledger-backed binding cannot be preserved
    #    (both healthy and mid-promotion).
    class _LegacyPrimitiveProxy:
        def __getattr__(self, name: str) -> Any:
            if name in {"_valid_pipeline_root", "_logical_standing_main_source"}:
                raise AttributeError(name)
            return getattr(primitive, name)

    legacy_prim: Any = _LegacyPrimitiveProxy()
    for interrupted in (False, True):
        if interrupted:
            in_prog.write_text("{}", encoding="utf-8")
        with pytest.raises(RuntimeError, match="cannot preserve"):
            origin_api.select_registered_origin(
                legacy_prim,
                copilot_home=copilot_home,
                plugin_id=plugin,
                source_fingerprint=gh_ident["fingerprint"],
                marketplace_id=gh_ident["marketplaceId"],
                payload_hint=payload,
                environment=env,
            )
        if interrupted:
            in_prog.unlink()

    # 2) On an un-ledgered main-marketplace binding, refresh uses Manager's bundled mirror checks
    #    instead of calling primitive._valid_pipeline_root (no AttributeError).
    ledger_p.unlink()
    dir_ident = primitive.source_identity(
        primitive.normalize_source(stamped_def["source"], copilot_home), "copilot-extensions",
    )
    selected_unledgered = origin_api.select_registered_origin(
        legacy_prim,
        copilot_home=copilot_home,
        plugin_id=plugin,
        source_fingerprint=dir_ident["fingerprint"],
        marketplace_id=dir_ident["marketplaceId"],
        payload_hint=payload,
        environment=env,
    )
    refreshed_legacy = origin_api.refresh_registered_origin(
        legacy_prim, selected_unledgered, environment=env,
    )
    assert Path(refreshed_legacy["artifactRoot"]).resolve() == mp_plugin.resolve()


def test_repair_preserves_stale_managed_directory_binding_captured_before_reconciliation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a runtime binding was captured against a stale Manager-owned promoted-footprint directory,
    reconciling settings.json to main-marketplace preserves that binding for Manager repair."""
    import shutil
    import sys
    from typing import Any

    aw_src = str(Path(__file__).resolve().parents[2] / "plugins" / "agent-worktrees" / "src")
    if aw_src not in sys.path:
        sys.path.insert(0, aw_src)
    from agent_worktrees._promoted_user_settings import sync_user_global_marketplace
    from plugin_resolve import PromotedMarketplaceOverride
    from worktree_manager import _installation_context, engine_origin as origin_api

    primitive: Any = _installation_context
    plugin = "agent-worktrees"
    profile = tmp_path / "profile"
    copilot_home = profile / ".copilot"
    durable = profile / ".copilot-extensions"
    main_mp = durable / "main-marketplace"
    (main_mp / ".github" / "plugin").mkdir(parents=True)
    mp_plugin = main_mp / "plugins" / plugin
    (mp_plugin / "scripts").mkdir(parents=True)
    (mp_plugin / "plugin.json").write_text(json.dumps({"name": plugin, "version": "1.0.0"}), encoding="utf-8")
    (mp_plugin / "scripts" / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (mp_plugin / "scripts" / "install.ps1").write_text("exit 0\n", encoding="utf-8")
    (main_mp / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({"name": "copilot-extensions", "plugins": [{"name": plugin, "source": f"./plugins/{plugin}"}]}),
        encoding="utf-8",
    )
    (main_mp / ".github" / "release-pipeline-state.json").write_text(
        json.dumps({"schema": "copilot-extensions.release-pipeline-state", "version": 1, "last_promotion": {"dev_head": "a" * 40}}),
        encoding="utf-8",
    )
    (durable / "main-marketplace-state.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.main-marketplace",
            "version": 1,
            "commit": "a" * 40,
            "tree": "b" * 40,
            "source_repo": "https://github.com/ThomasMichon/copilot-extensions.git",
            "path": str(main_mp),
        }),
        encoding="utf-8",
    )
    (durable / "install-footprint").write_text("new\n", encoding="utf-8")

    # Seed stale Manager-owned promoted-footprint/marketplace and capture its binding BEFORE reconciliation.
    pf_root = durable / "promoted-footprint"
    stale_mp = pf_root / "marketplace"
    stale_mp.mkdir(parents=True)
    (pf_root / "promoted-footprint.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "a" * 40,
            "source_tree": "b" * 40,
            "source_repo": "https://github.com/ThomasMichon/copilot-extensions.git",
            "marketplace_dir": "marketplace",
        }),
        encoding="utf-8",
    )
    copilot_home.mkdir(parents=True)
    stale_def = {"source": {"source": "directory", "path": stale_mp.as_posix()}}
    (copilot_home / "settings.json").write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stale_def}}),
        encoding="utf-8",
    )
    payload = copilot_home / "installed-plugins" / "copilot-extensions" / plugin
    env = {
        "HOME": str(profile),
        "USERPROFILE": str(profile),
        "COPILOT_HOME": str(copilot_home),
        "COPILOT_CACHE_HOME": str(tmp_path / "cache"),
    }
    before_binding = origin_api.select_registered_origin(
        primitive,
        copilot_home=copilot_home,
        plugin_id=plugin,
        source_fingerprint=None,
        payload_hint=payload,
        environment=env,
    )
    captured_fp = before_binding.provenance["sourceFingerprint"]
    captured_mid = before_binding.provenance["marketplaceId"]

    # Reconcile settings.json to main-marketplace, then remove the old promoted-footprint tree.
    ov = PromotedMarketplaceOverride(
        footprint_root=main_mp, generation_root=main_mp, marketplace_dir=main_mp,
        generation_dir="main-marketplace", source_commit="a" * 40, plugins={},
    )
    res = sync_user_global_marketplace(ov, suite_root=durable, copilot_home=copilot_home, env=env)
    assert res["action"] == "updated" and res["changed"] is True
    shutil.rmtree(pf_root)

    # Manager repair still matches the pre-reconciliation binding and acquires from main-marketplace.
    monkeypatch.setattr(origin_api, "_native_acquisition", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no native cli")))
    after = origin_api.select_registered_origin(
        primitive,
        copilot_home=copilot_home,
        plugin_id=plugin,
        source_fingerprint=captured_fp,
        marketplace_id=captured_mid,
        payload_hint=payload,
        environment=env,
    )
    assert after.provenance["sourceFingerprint"] == captured_fp
    assert after.provenance["marketplaceId"] == captured_mid
    refreshed = origin_api.refresh_registered_origin(primitive, after, environment=env)
    assert refreshed["sourceFingerprint"] == captured_fp
    assert Path(refreshed["artifactRoot"]).resolve() == mp_plugin.resolve()


def test_slot_bin_launchers_resolve_slot_venv_for_capability_and_rollback(tmp_path: Path) -> None:
    """Launchers placed inside versions/<slot>/bin/ resolve <slot>/.venv for both
    agent-worktrees --include-user-settings and retained worktree-manager rollback checks."""
    from worktree_manager import _promoted_user_settings_rollback as user_rb

    # 1. agent-worktrees launcher under versions/<slot>/bin/
    aw_slot = tmp_path / "apps" / "agent-worktrees" / "versions" / "1.2.3"
    aw_launcher = aw_slot / "bin" / ("agent-worktrees.cmd" if os.name == "nt" else "agent-worktrees")
    aw_launcher.parent.mkdir(parents=True)
    aw_launcher.write_text("# slot bin launcher\n", encoding="utf-8")
    aw_desc = (
        aw_slot / ".venv" / "Lib" / "site-packages" / "agent_worktrees" / "refresh-promoted-overlays-v1.json"
        if os.name == "nt"
        else aw_slot / ".venv" / "lib" / "python3.12" / "site-packages" / "agent_worktrees" / "refresh-promoted-overlays-v1.json"
    )
    aw_desc.parent.mkdir(parents=True)
    aw_desc.write_text(
        json.dumps({
            "contract": "agent-worktrees.refresh-promoted-overlays",
            "version": 1,
            "capabilities": ["include-user-settings"],
        }),
        encoding="utf-8",
    )
    pinned, supported = user_rb.resolve_pinned_launcher_with_capability(aw_launcher, home=tmp_path)
    assert pinned == aw_launcher and supported is True

    # 2. retained worktree-manager launcher under versions/<slot>/bin/
    wm_slot = tmp_path / "apps" / "worktree-manager" / "versions" / "1.2.3"
    wm_launcher = wm_slot / "bin" / ("worktree-manager.ps1" if os.name == "nt" else "worktree-manager")
    wm_launcher.parent.mkdir(parents=True)
    wm_launcher.write_text("# manager bin launcher\n", encoding="utf-8")
    wm_desc = (
        wm_slot / ".venv" / "Lib" / "site-packages" / "worktree_manager" / "data" / "user-marketplace-rollback-v1.json"
        if os.name == "nt"
        else wm_slot / ".venv" / "lib" / "python3.12" / "site-packages" / "worktree_manager" / "data" / "user-marketplace-rollback-v1.json"
    )
    wm_desc.parent.mkdir(parents=True)
    wm_desc.write_text(
        json.dumps({
            "contract": "worktree-manager.user-marketplace-rollback",
            "version": 1,
            "capabilities": ["promoted-user-marketplace-rollback"],
        }),
        encoding="utf-8",
    )
    assert user_rb.manager_launcher_supports_user_rollback(wm_launcher) is True


def test_rollback_handles_multiline_banner_without_newline_and_missing_prior_directory(
    tmp_path: Path,
) -> None:
    """Manager rollback & dry-run handle multi-line comment-only settings without a trailing newline
    and keep a deleted prior directory pending with remediation instead of restoring a dead path."""
    from worktree_manager import _promoted_user_settings_rollback as user_rb

    home = tmp_path / "rb-home"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    copilot_home = home / ".copilot"
    copilot_home.mkdir()
    sp = copilot_home / "settings.json"
    stamped = {"source": {"source": "directory", "path": (suite / "main-marketplace").as_posix()}}

    # 1. Comment-only multi-line banner without trailing newline retires cleanly (operator removed stamp).
    sp.write_text("// line 1\n// line 2", encoding="utf-8")
    ledger = user_rb.user_ledger_path(suite)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA,
            "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(sp): {
                    "settings_path": str(sp), "had_prior": False, "prior_value": None,
                    "stamped_value": stamped, "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )
    rb_banner = user_rb.rollback_user_global_marketplace_from_ledger(home)
    assert rb_banner["status"] == "ok"
    assert rb_banner["results"][0]["action"] == "retired_absent"
    assert not ledger.exists()

    # 2. Deleted prior managed directory stays pending_missing_prior_directory in BOTH dry-run and real rollback.
    missing_dir = suite / "promoted-footprint" / "marketplace"
    stale_prior = {"source": {"source": "directory", "path": missing_dir.as_posix()}}
    sp.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}), encoding="utf-8")
    before = sp.read_bytes()
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA,
            "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(sp): {
                    "settings_path": str(sp), "had_prior": True, "prior_value": stale_prior,
                    "stamped_value": stamped, "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )
    preview = user_rb.preview_user_global_marketplace_rollback(home)
    assert preview["status"] == "partial"
    assert preview["results"][0]["action"] == "pending_missing_prior_directory"
    assert "remediation" in preview["results"][0]
    actual = user_rb.rollback_user_global_marketplace_from_ledger(home)
    assert actual["status"] == "partial"
    assert actual["results"][0]["action"] == "pending_missing_prior_directory"
    assert "remediation" in actual["results"][0]
    assert sp.read_bytes() == before
    assert ledger.is_file()

    # 3. Missing settings.json inside an existing mount-point dir returns pending_unavailable_settings
    #    WITHOUT creating settings.json.lock.
    unmounted_dir = home / "offline-mount"
    unmounted_dir.mkdir()
    unmounted_sp = unmounted_dir / "settings.json"
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA,
            "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(unmounted_sp): {
                    "settings_path": str(unmounted_sp), "had_prior": False, "prior_value": None,
                    "stamped_value": stamped, "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )
    rb_unm = user_rb.rollback_user_global_marketplace_from_ledger(home)
    assert rb_unm["status"] == "partial"
    assert rb_unm["results"][0]["action"] == "pending_unavailable_settings"
    assert not (unmounted_dir / "settings.json.lock").exists()

    # 4. Dry-run preview runs _render_settings and reports partial/error when compact settings (< 2 MiB)
    #    would exceed MAX_SETTINGS_BYTES once indented on restore.
    big_dir = home / "compact-big"
    big_dir.mkdir()
    big_sp = big_dir / "settings.json"
    # Compact array of small ints fits well under 2 MiB on disk, but expands > 2 MiB with indent=2.
    compact_doc = {
        "extraKnownMarketplaces": {"copilot-extensions": stamped},
        "nums": [1] * 350_000,
    }
    compact_bytes = json.dumps(compact_doc, separators=(",", ":")).encode("utf-8")
    assert len(compact_bytes) < user_rb.MAX_SETTINGS_BYTES
    big_sp.write_bytes(compact_bytes)
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA,
            "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(big_sp): {
                    "settings_path": str(big_sp), "had_prior": False, "prior_value": None,
                    "stamped_value": stamped, "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )
    big_preview = user_rb.preview_user_global_marketplace_rollback(home)
    assert big_preview["status"] == "partial"
    assert any("exceed" in err["error"] for err in big_preview["errors"])
    assert big_sp.read_bytes() == compact_bytes


def test_update_rebuilds_interrupted_main_marketplace_before_missing_engine_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When main-marketplace is interrupted and the agent-worktrees engine is missing,
    worktree-manager update rebuilds the mirror from its verified source before raising EngineError."""
    from worktree_manager import engine_client as ec, runtime_source_update as rsu

    repo, (c1, t1), _c2 = _make_promoted_repo(tmp_path)
    profile = tmp_path / "profile"
    suite = profile / ".copilot-extensions"
    main_mp = suite / "main-marketplace"
    main_mp.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    marker = main_mp / main_marketplace.IN_PROGRESS_MARKER_NAME
    marker.write_text("{}", encoding="utf-8")

    selection = RuntimeSource("main", repo="https://example.invalid/repo.git")
    resolved = ResolvedSource(selection, repo, c1, t1, c1, c1)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: profile))
    monkeypatch.setattr(rsu, "_on_profile_new_footprint", lambda: True)
    monkeypatch.setattr(ec, "engine_base_command", lambda: None)
    monkeypatch.setattr(ec, "installed_engine_command", lambda _env: None)
    monkeypatch.setattr(rsu, "configured_source", lambda: selection)
    monkeypatch.setattr(rsu, "_effective_selection", lambda _sel: selection)

    with pytest.raises(ec.EngineError, match="agent-worktrees engine is not installed"):
        rsu.prepare_suite(
            None, [], runtime_source=resolved,
            environment={"HOME": str(profile), "USERPROFILE": str(profile)},
        )
    assert not marker.exists()
    assert (main_mp / ".github" / "release-pipeline-state.json").is_file()


def test_missing_ledger_stamped_main_marketplace_recovers_in_manager_repair_without_relaxing_unstamped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a ledger-stamped profile loses its entire main-marketplace directory, Manager repair
    recovers the upstream identity from the ledger and triggers mirror rebuild, while unstamped
    or non-matching missing directories remain rejected."""
    from typing import Any
    from worktree_manager import (
        _installation_context,
        _promoted_user_settings_rollback as user_rb,
        engine_origin as origin_api,
    )

    primitive: Any = _installation_context
    plugin = "agent-worktrees"
    profile = tmp_path / "profile"
    suite = profile / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    main_mp = suite / "main-marketplace"
    assert not main_mp.exists()

    copilot_home = profile / ".copilot"
    copilot_home.mkdir(parents=True)
    github_def = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    gh_ident = primitive.source_identity(
        primitive.normalize_source(github_def["source"], copilot_home), "copilot-extensions",
    )
    stamped_def = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    sp = copilot_home / "settings.json"
    # UTF-8 BOM + // banner on user settings must still be recognized by recovery and repair.
    sp.write_bytes(
        b"\xef\xbb\xbf// editor banner\n"
        + json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped_def}}).encode("utf-8"),
    )
    ledger_p = user_rb.user_ledger_path(suite)
    ledger_p.parent.mkdir(parents=True, exist_ok=True)
    ledger_p.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA,
            "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(sp): {
                    "settings_path": str(sp),
                    "had_prior": True,
                    "prior_value": github_def,
                    "stamped_value": stamped_def,
                    "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )
    env = {
        "HOME": str(profile),
        "USERPROFILE": str(profile),
        "COPILOT_HOME": str(copilot_home),
    }
    payload = copilot_home / "installed-plugins" / "copilot-extensions" / plugin

    assert main_marketplace.needs_mirror_recovery(suite, env=env) is True
    # Relative or unexpandable (~unknown-user) COPILOT_HOME falls back to the default profile cleanly.
    assert main_marketplace.needs_mirror_recovery(suite, env={**env, "COPILOT_HOME": "relative/copilot"}) is True
    assert main_marketplace.needs_mirror_recovery(suite, env={**env, "COPILOT_HOME": "~nonexistent-user-xyz"}) is True
    # Adding a ref or extra field to the stamped directory entry no longer matches the managed stamp.
    saved_sp_bytes = sp.read_bytes()
    sp.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "directory", "path": main_mp.as_posix(), "ref": "v1"}}}}),
        encoding="utf-8",
    )
    assert main_marketplace.needs_mirror_recovery(suite, env=env) is False
    # Oversized (> 2 MiB) settings.json returns False cleanly via the bounded settings reader.
    sp.write_bytes(b"{" + b" " * (2 * 1024 * 1024 + 16) + b"}")
    assert main_marketplace.needs_mirror_recovery(suite, env=env) is False
    sp.write_bytes(saved_sp_bytes)
    # PermissionError from Path.is_file() on an inaccessible COPILOT_HOME returns False cleanly.
    real_is_file = Path.is_file

    def denied_is_file(self: Path) -> bool:
        if self == sp:
            raise PermissionError("access denied")
        return real_is_file(self)

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "is_file", denied_is_file)
        assert main_marketplace.needs_mirror_recovery(suite, env=env) is False
    selected = origin_api.select_registered_origin(
        primitive,
        copilot_home=copilot_home,
        plugin_id=plugin,
        source_fingerprint=gh_ident["fingerprint"],
        marketplace_id=gh_ident["marketplaceId"],
        payload_hint=payload,
        environment=env,
    )
    assert selected.provenance["sourceFingerprint"] == gh_ident["fingerprint"]
    assert selected.provenance["source"]["canonical"] == "github:thomasmichon/copilot-extensions"
    with pytest.raises(RuntimeError, match="missing"):
        origin_api.refresh_registered_origin(primitive, selected, environment=env)

    # Without a matching ledger record, missing main-marketplace must NOT recover or trigger rebuild.
    ledger_p.unlink()
    assert main_marketplace.needs_mirror_recovery(suite, env=env) is False
    with pytest.raises(RuntimeError, match="missing, foreign, or ambiguous"):
        origin_api.select_registered_origin(
            primitive,
            copilot_home=copilot_home,
            plugin_id=plugin,
            source_fingerprint=gh_ident["fingerprint"],
            marketplace_id=gh_ident["marketplaceId"],
            payload_hint=payload,
            environment=env,
        )


def test_update_rebuilds_missing_or_interrupted_mirror_and_retries_once_with_normal_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After rebuilding a missing or interrupted main-marketplace on an engine/inventory error,
    prepare_suite retries once with the normal environment and only fails if the retry fails."""
    from typing import Any
    from worktree_manager import (
        _promoted_user_settings_rollback as user_rb,
        engine_client as ec,
        promoted_footprint as pf,
        runtime_source_update as rsu,
    )

    repo, (c1, t1), _c2 = _make_promoted_repo(tmp_path)
    profile = tmp_path / "profile"
    suite = profile / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    main_mp = suite / "main-marketplace"
    copilot_home = profile / ".copilot"
    copilot_home.mkdir(parents=True)
    sp = copilot_home / "settings.json"
    stamped_def = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    github_def = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    sp.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped_def}}),
        encoding="utf-8",
    )
    ledger_p = user_rb.user_ledger_path(suite)
    ledger_p.parent.mkdir(parents=True, exist_ok=True)
    ledger_p.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA,
            "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(sp): {
                    "settings_path": str(sp), "had_prior": True,
                    "prior_value": github_def, "stamped_value": stamped_def, "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )

    selection = RuntimeSource("main", repo="https://github.com/ThomasMichon/copilot-extensions.git")
    resolved = ResolvedSource(selection, repo, c1, t1, c1, c1)
    env = {"HOME": str(profile), "USERPROFILE": str(profile), "COPILOT_HOME": str(copilot_home)}

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: profile))
    monkeypatch.setattr(rsu, "_on_profile_new_footprint", lambda: True)
    monkeypatch.setattr(rsu, "configured_source", lambda: selection)
    monkeypatch.setattr(rsu, "_effective_selection", lambda _sel: selection)
    monkeypatch.setattr(ec, "installed_engine_command", lambda _env: ["agent-worktrees"])

    class _SentinelAfterRetry(RuntimeError):
        pass

    seen_envs: list[dict[str, str] | None] = []

    def flaky_inventory(
        _project: Any, _argv: Any, *, engine_command: Any = None, environment: Any = None,
    ) -> dict[str, Any]:
        seen_envs.append(dict(environment) if environment is not None else None)
        if len(seen_envs) == 1:
            assert not main_mp.exists()
            raise ec.EngineError("pre-rebuild inventory failure")
        # Retry sees rebuilt mirror and normal environment (no OVERRIDE_DISABLE_ENV injected).
        assert (main_mp / ".github" / "release-pipeline-state.json").is_file()
        assert environment is not None and pf.OVERRIDE_DISABLE_ENV not in environment
        return {"services": []}

    monkeypatch.setattr(ec, "run_json", flaky_inventory)
    monkeypatch.setattr(rsu, "_targets", lambda _inv, _args: (_ for _ in ()).throw(_SentinelAfterRetry()))

    with pytest.raises(_SentinelAfterRetry):
        rsu.prepare_suite(None, [], runtime_source=resolved, environment=env)
    assert len(seen_envs) == 2
    assert seen_envs[0] is not None and seen_envs[0].get(pf.OVERRIDE_DISABLE_ENV) == "1"
    assert seen_envs[1] is not None and pf.OVERRIDE_DISABLE_ENV not in seen_envs[1]

    # When the retry also fails, prepare_suite reports the retry error (exactly 2 attempts).
    (main_mp / main_marketplace.IN_PROGRESS_MARKER_NAME).write_text("{}", encoding="utf-8")
    attempts = 0

    def always_fail(
        _project: Any, _argv: Any, *, engine_command: Any = None, environment: Any = None,
    ) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        raise ec.EngineError(f"inventory failure attempt {attempts}")

    monkeypatch.setattr(ec, "run_json", always_fail)
    with pytest.raises(ec.EngineError, match="inventory failure attempt 2"):
        rsu.prepare_suite(None, [], runtime_source=resolved, environment=env)
    assert attempts == 2
    assert not (main_mp / main_marketplace.IN_PROGRESS_MARKER_NAME).exists()


def test_mirror_repo_guard_and_recovery_source_lease_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1) sync_main_marketplace records source_repo, allows Manager-only updates from any repo,
    and refuses refreshing a Copilot-bound mirror from a mismatched repo.
    2) When mirror recovery runs with runtime_source=None, prepare_suite keeps the recovered
    acquisition lease through preparation and skips a second fetch and sync."""
    from contextlib import contextmanager
    from typing import Any
    from worktree_manager import (
        _promoted_user_settings_rollback as user_rb,
        engine_client as ec,
        runtime_source_update as rsu,
    )

    repo, (c1, t1), (c2, t2) = _make_promoted_repo(tmp_path)
    profile = tmp_path / "profile"
    suite = profile / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    main_mp = suite / "main-marketplace"

    # 1a. Manager-only update (no Copilot ledger entry) allows any configured source_repo and records it.
    sel_fork = RuntimeSource("main", repo="https://github.com/OtherOrg/copilot-extensions.git")
    main_marketplace.sync_main_marketplace(
        ResolvedSource(sel_fork, repo, c1, t1, c1, c1), suite_root=suite,
    )
    st = json.loads((suite / main_marketplace.MAIN_MARKETPLACE_STATE_NAME).read_text(encoding="utf-8"))
    assert st["source_repo"] == "https://github.com/OtherOrg/copilot-extensions.git"

    # 1b. Once a Copilot profile is ledger-stamped to main-marketplace with ThomasMichon/copilot-extensions,
    #     refreshing from OtherOrg is refused while ThomasMichon succeeds.
    copilot_home = profile / ".copilot"
    copilot_home.mkdir(parents=True)
    sp = copilot_home / "settings.json"
    stamped_def = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    github_def = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    sp.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped_def}}), encoding="utf-8")
    ledger_p = user_rb.user_ledger_path(suite)
    ledger_p.parent.mkdir(parents=True, exist_ok=True)
    ledger_p.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(sp): {
                    "settings_path": str(sp), "had_prior": True,
                    "prior_value": github_def, "stamped_value": stamped_def, "pending": False,
                }
            },
        }),
        encoding="utf-8",
    )
    with pytest.raises(promoted_footprint.PromotedFootprintError, match="mismatched repository"):
        main_marketplace.sync_main_marketplace(
            ResolvedSource(sel_fork, repo, c2, t2, c2, c2), suite_root=suite,
        )
    sel_ok = RuntimeSource("main", repo="https://github.com/ThomasMichon/copilot-extensions.git")
    main_marketplace.sync_main_marketplace(
        ResolvedSource(sel_ok, repo, c2, t2, c2, c2), suite_root=suite,
    )
    st2 = json.loads((suite / main_marketplace.MAIN_MARKETPLACE_STATE_NAME).read_text(encoding="utf-8"))
    assert st2["source_repo"] == "https://github.com/ThomasMichon/copilot-extensions.git"

    # 1c. Offline profile (settings.json missing on disk) STILL preserves the repo constraint,
    #     and sync_main_marketplace_from_checkout(..., source_repo=...) enforces and records it,
    #     and a stamp arriving between pre-check and _exclusive_lock is caught under the lock.
    saved_sp = sp.read_bytes()
    sp.unlink()
    with pytest.raises(promoted_footprint.PromotedFootprintError, match="mismatched repository"):
        main_marketplace.sync_main_marketplace_from_checkout(
            repo, c1, suite_root=suite, source_repo="https://github.com/OtherOrg/copilot-extensions.git",
        )
    sp.write_bytes(saved_sp)
    saved_ledger = ledger_p.read_bytes()
    ledger_p.unlink()
    real_archive = main_marketplace._git_archive
    real_inc = main_marketplace._try_incremental_diff

    def stamp_during_inc(co: Path, tgt: Path, stp: Path, cm: str, *, deadline: float | None = None) -> Any:
        ledger_p.write_bytes(saved_ledger)
        return real_inc(co, tgt, stp, cm, deadline=deadline)

    def stamp_during_archive(co: Path, cm: str, *, deadline: float | None = None) -> bytes:
        ledger_p.write_bytes(saved_ledger)
        return real_archive(co, cm, deadline=deadline)

    with monkeypatch.context() as scoped:
        scoped.setattr(main_marketplace, "_try_incremental_diff", stamp_during_inc)
        scoped.setattr(main_marketplace, "_git_archive", stamp_during_archive)
        with pytest.raises(promoted_footprint.PromotedFootprintError, match="mismatched repository"):
            main_marketplace.sync_main_marketplace(
                ResolvedSource(sel_fork, repo, c1, t1, c1, c1), suite_root=suite,
            )
    main_marketplace.sync_main_marketplace_from_checkout(
        repo, c2, suite_root=suite, source_repo="https://github.com/ThomasMichon/copilot-extensions.git",
    )

    # 2. Mirror recovery with runtime_source=None keeps the acquisition lease through preparation
    #    and skips both a second _acquire_with_heartbeat and a second sync_main_marketplace.
    (main_mp / main_marketplace.IN_PROGRESS_MARKER_NAME).write_text("{}", encoding="utf-8")
    env = {"HOME": str(profile), "USERPROFILE": str(profile), "COPILOT_HOME": str(copilot_home)}
    resolved_ok = ResolvedSource(sel_ok, repo, c2, t2, c2, c2)
    lease_active = False
    lease_active_in_prep = False
    acquire_calls = 0
    sync_calls = 0
    real_sync = main_marketplace.sync_main_marketplace

    @contextmanager
    def fake_acquire(_sel: Any, **_kw: Any):  # type: ignore[no-untyped-def]
        nonlocal lease_active, acquire_calls
        acquire_calls += 1
        lease_active = True
        try:
            yield resolved_ok
        finally:
            lease_active = False

    def traced_sync(res: ResolvedSource, **kw: Any) -> Path:
        nonlocal sync_calls
        sync_calls += 1
        return real_sync(res, suite_root=suite, **kw)

    inv_calls = 0

    def flaky_inv(_project: Any, _argv: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal inv_calls
        inv_calls += 1
        if inv_calls == 1:
            raise ec.EngineError("pre-rebuild inventory error")
        return {
            "contract": 1,
            "entries": [{
                "id": "agent-worktrees", "title": "agent-worktrees", "kind": "universal",
                "enabled": "enabled", "installed": True, "payload": "1.0.0",
                "selected": "1.0.0", "running": "1.0.0", "source": "main",
                "updatable": True, "limitation": "",
            }],
            "runtime_sources": {"schema": rsu.SCHEMA, "version": rsu.CONTRACT, "application_footprint_targeting": 1, "application_profiles": {}},
        }

    def fake_prep(_tool: Path, _res: ResolvedSource, names: tuple[str, ...], output: Path, **_kw: Any) -> dict[str, Path]:
        nonlocal lease_active_in_prep
        lease_active_in_prep = lease_active
        return {n: output / n / "snapshot" for n in names}

    wm_root = suite / "apps" / "worktree-manager"
    wm_root.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: profile))
    monkeypatch.setattr(rsu, "_on_profile_new_footprint", lambda: True)
    monkeypatch.setattr(rsu, "default_root", lambda: wm_root)
    monkeypatch.setattr(rsu, "_preparer", lambda: tmp_path / "prep.py")
    monkeypatch.setattr(rsu, "configured_source", lambda: sel_ok)
    monkeypatch.setattr(rsu, "_effective_selection", lambda _s: sel_ok)
    monkeypatch.setattr(rsu, "_acquire_with_heartbeat", fake_acquire)
    monkeypatch.setattr(rsu, "prepare_applications", fake_prep)
    monkeypatch.setattr(rsu, "_active_source_targets", lambda names, *_a, **_kw: list(names))
    monkeypatch.setattr(main_marketplace, "sync_main_marketplace", traced_sync)
    monkeypatch.setattr(ec, "installed_engine_command", lambda _env: ["agent-worktrees"])
    monkeypatch.setattr(ec, "run_json", flaky_inv)

    prepared = rsu.prepare_suite(None, ["--auto"], runtime_source=None, environment=env)
    assert acquire_calls == 1
    assert sync_calls == 1
    assert lease_active_in_prep is True
    assert lease_active is False
    assert prepared.payload_marketplace == main_mp



def test_sync_main_marketplace_skips_unchanged_and_durably_writes_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, (c1, t1), (c2, t2) = _make_promoted_repo(tmp_path)
    suite_root = tmp_path / "suite"
    selection = RuntimeSource("main", repo="https://example.invalid/repo.git")
    main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c1, t1, c1, c1), suite_root=suite_root,
    )

    written: list[str] = []
    real_write = main_marketplace._write_atomic

    def traced_write(
        path: Path, data: bytes, *, executable: bool = False,
        deadline: float | None = None,
    ) -> None:
        written.append(path.name)
        real_write(path, data, executable=executable, deadline=deadline)

    monkeypatch.setattr(main_marketplace, "_write_atomic", traced_write)
    main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c2, t2, c2, c2), suite_root=suite_root,
    )
    assert main_marketplace.IN_PROGRESS_MARKER_NAME in written
    assert main_marketplace.MAIN_MARKETPLACE_STATE_NAME in written
    # Unchanged files (like marketplace.json) are skipped without rewriting.
    assert "marketplace.json" not in written
    assert "release-pipeline-state.json" in written


def test_sync_tree_in_place_cancels_remaining_files_on_worker_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import time

    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    total = 80
    for i in range(total):
        (src / f"file_{i:03d}.txt").write_bytes(f"payload-{i}".encode("ascii"))

    seen_lock = threading.Lock()
    seen: list[str] = []

    def failing_write(
        path: Path, data: bytes, *, executable: bool = False,
        deadline: float | None = None,
    ) -> None:
        with seen_lock:
            seen.append(path.name)
            first = len(seen) == 1
        if first:
            raise OSError("simulated disk write failure")
        time.sleep(0.02)

    monkeypatch.setattr(main_marketplace, "_write_atomic", failing_write)
    with pytest.raises(OSError, match="simulated disk write failure"):
        main_marketplace._sync_tree_in_place(src, dst)
    assert len(seen) < total // 2

    # Expired deadline fails before writing any file.
    with pytest.raises(TimeoutError, match="Timed out syncing main-marketplace"):
        main_marketplace._sync_tree_in_place(src, dst, deadline=time.monotonic() - 1.0)


def test_sync_main_marketplace_uses_incremental_git_diff_and_falls_back_on_lock_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, (c1, t1), (c2, t2) = _make_promoted_repo(tmp_path)
    suite_root = tmp_path / "suite"
    selection = RuntimeSource("main", repo=str(repo))

    target = main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c1, t1, c1, c1), suite_root=suite_root,
    )
    assert (target / "plugins" / "agent-roles" / "stale.txt").is_file()

    # Clean c1 -> c2 update must use incremental git diff without full _git_archive.
    def fail_full_archive(*_a: object, **_k: object) -> bytes:
        raise AssertionError("incremental update must not call full _git_archive")

    monkeypatch.setattr(main_marketplace, "_git_archive", fail_full_archive)
    main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c2, t2, c2, c2), suite_root=suite_root,
    )
    assert not (target / "plugins" / "agent-roles" / "stale.txt").exists()
    assert json.loads((target / "plugins" / "agent-roles" / "plugin.json").read_text(encoding="utf-8"))["version"] == "0.8.3-dev1"

    # If state mutates before _exclusive_lock is acquired, sync releases the lock,
    # prepares full _git_archive outside the lock, and reacquires the lock to apply.
    monkeypatch.undo()
    events: list[str] = []
    real_archive = main_marketplace._git_archive
    real_lock = main_marketplace._exclusive_lock
    state_path = suite_root / main_marketplace.MAIN_MARKETPLACE_STATE_NAME
    # Rewind state to c1 cleanly so incremental plan prepares for c1 -> c2, then race under lock.
    main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c1, t1, c1, c1), suite_root=suite_root,
    )
    from contextlib import contextmanager
    from collections.abc import Iterator

    first_lock = {"fired": False}

    @contextmanager
    def racing_lock(lock_path: Path, *, timeout: float = 30.0, deadline: float | None = None) -> Iterator[None]:
        if not first_lock["fired"]:
            first_lock["fired"] = True
            (target / main_marketplace.IN_PROGRESS_MARKER_NAME).write_text("{}\n", encoding="utf-8")
        events.append("lock_enter")
        with real_lock(lock_path, timeout=timeout, deadline=deadline):
            yield
        events.append("lock_exit")

    def traced_archive(co: Path, cm: str, *, deadline: float | None = None) -> bytes:
        events.append("archive")
        return real_archive(co, cm, deadline=deadline)

    monkeypatch.setattr(main_marketplace, "_exclusive_lock", racing_lock)
    monkeypatch.setattr(main_marketplace, "_git_archive", traced_archive)
    main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c2, t2, c2, c2), suite_root=suite_root,
    )
    assert events == ["lock_enter", "lock_exit", "archive", "lock_enter", "lock_exit"]
    assert json.loads(state_path.read_text(encoding="utf-8"))["commit"] == c2


def test_incremental_sync_rejects_case_collisions_symlink_deletions_and_handles_e2big(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import errno

    repo, (c1, t1), (c2, t2) = _make_promoted_repo(tmp_path)
    suite_root = tmp_path / "suite"
    selection = RuntimeSource("main", repo=str(repo))
    main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c1, t1, c1, c1), suite_root=suite_root,
    )

    # 1. Case-insensitive collision in full ls-tree listing fails closed.
    real_run_git = main_marketplace._run_git

    def colliding_git(checkout: Path, args: list[str], **kw: object) -> subprocess.CompletedProcess[object]:
        res = real_run_git(checkout, args, **kw)  # type: ignore[arg-type]
        if args[:2] == ["ls-tree", "-r"]:
            extra = b"plugins/agent-roles/README.md\0plugins/agent-roles/readme.md\0"
            return subprocess.CompletedProcess(res.args, 0, bytes(res.stdout) + extra, b"")
        return res

    monkeypatch.setattr(main_marketplace, "_run_git", colliding_git)
    with pytest.raises(ValueError, match="Conflicting path in main-marketplace tree"):
        main_marketplace.sync_main_marketplace(
            ResolvedSource(selection, repo, c2, t2, c2, c2), suite_root=suite_root,
        )

    # 2. E2BIG on incremental git archive cleanly falls back to full _git_archive.
    e2big_injected: list[str] = []
    full_archive_calls: list[str] = []
    real_archive = main_marketplace._git_archive

    def e2big_git(checkout: Path, args: list[str], **kw: object) -> subprocess.CompletedProcess[object]:
        if args[:2] == ["archive", "--format=tar"] and len(args) > 4 and args[3] == "--" and "plugins" not in args[4:]:
            e2big_injected.append(args[2])
            raise OSError(errno.E2BIG, "Argument list too long")
        return real_run_git(checkout, args, **kw)  # type: ignore[arg-type]

    def traced_archive(co: Path, cm: str, *, deadline: float | None = None) -> bytes:
        full_archive_calls.append(cm)
        return real_archive(co, cm, deadline=deadline)

    monkeypatch.setattr(main_marketplace, "_run_git", e2big_git)
    monkeypatch.setattr(main_marketplace, "_git_archive", traced_archive)
    main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c2, t2, c2, c2), suite_root=suite_root,
    )
    assert e2big_injected == [c2]
    assert full_archive_calls == [c2]
    assert json.loads((suite_root / main_marketplace.MAIN_MARKETPLACE_STATE_NAME).read_text(encoding="utf-8"))["commit"] == c2

    # 2b. Partial archive omitting an updated path (e.g. export-ignore) falls back to full _git_archive.
    monkeypatch.undo()
    main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c1, t1, c1, c1), suite_root=suite_root,
    )
    omitted_fallback: list[str] = []
    import io
    import tarfile

    empty_buf = io.BytesIO()
    with tarfile.open(fileobj=empty_buf, mode="w:"):
        pass
    empty_tar = empty_buf.getvalue()

    def omitting_git(checkout: Path, args: list[str], **kw: object) -> subprocess.CompletedProcess[object]:
        if args[:2] == ["archive", "--format=tar"] and len(args) > 4 and args[3] == "--" and "plugins" not in args[4:]:
            return subprocess.CompletedProcess(args, 0, empty_tar, b"")
        return real_run_git(checkout, args, **kw)  # type: ignore[arg-type]

    def traced_archive_2(co: Path, cm: str, *, deadline: float | None = None) -> bytes:
        omitted_fallback.append(cm)
        return real_archive(co, cm, deadline=deadline)

    monkeypatch.setattr(main_marketplace, "_run_git", omitting_git)
    monkeypatch.setattr(main_marketplace, "_git_archive", traced_archive_2)
    main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c2, t2, c2, c2), suite_root=suite_root,
    )
    assert omitted_fallback == [c2]
    assert json.loads((suite_root / main_marketplace.MAIN_MARKETPLACE_STATE_NAME).read_text(encoding="utf-8"))["commit"] == c2

    # 3. Incremental deletion refuses to traverse a symlinked/reparse ancestor.
    monkeypatch.undo()
    dst = tmp_path / "del-target"
    (dst / "sub").mkdir(parents=True)
    real_lstat = Path.lstat

    import stat as stat_mod

    def reparse_lstat(self: Path) -> os.stat_result:
        info = real_lstat(self)
        if self == dst / "sub":
            return os.stat_result((stat_mod.S_IFLNK | stat_mod.S_IMODE(info.st_mode), *info[1:]))
        return info

    monkeypatch.setattr(Path, "lstat", reparse_lstat)
    with pytest.raises(ValueError, match="traverses linked path"):
        main_marketplace._sync_tree_in_place((set(), {}, [Path("sub/stale.txt")]), dst)

    # 4. Delete-before-write preserves case-only renames on case-insensitive filesystems.
    monkeypatch.undo()
    ci_dst = tmp_path / "case-rename"
    ci_dst.mkdir()
    (ci_dst / "readme.md").write_bytes(b"old\n")
    main_marketplace._sync_tree_in_place((set(), {Path("README.md"): (b"new\n", False)}, [Path("readme.md")]), ci_dst)
    assert (ci_dst / "README.md").read_bytes() == b"new\n"

    # 5. Missing unchanged plugin.json in target triggers full-sync fallback to restore it.
    (suite_root / main_marketplace.MAIN_MARKETPLACE_DIR_NAME / "plugins" / "efforts" / "plugin.json").unlink()
    missing_fallback: list[str] = []

    def traced_archive_3(co: Path, cm: str, *, deadline: float | None = None) -> bytes:
        missing_fallback.append(cm)
        return real_archive(co, cm, deadline=deadline)

    monkeypatch.setattr(main_marketplace, "_git_archive", traced_archive_3)
    main_marketplace.sync_main_marketplace(
        ResolvedSource(selection, repo, c1, t1, c1, c1), suite_root=suite_root,
    )
    assert missing_fallback == [c1]
    assert (suite_root / main_marketplace.MAIN_MARKETPLACE_DIR_NAME / "plugins" / "efforts" / "plugin.json").is_file()


def test_forward_migration_surfaces_incompatible_plugins_deferral_and_remediation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forward migration parses refresh-promoted-overlays --json output and reports deferral + remediation."""
    from worktree_manager import (
        _promoted_user_settings_rollback as user_rb,
        footprint_migration as migration,
        footprint_migration_footprints as fm_footprints,
        footprint_migration_receivers as receivers,
        footprint_migration_services as fm_services,
        footprint_migration_state as states,
    )

    home = tmp_path / "home"
    home.mkdir()
    new_launcher = home / ".copilot-extensions" / "apps" / "agent-worktrees" / "versions" / "0.2.0" / "agent-worktrees.py"
    new_launcher.parent.mkdir(parents=True)
    new_launcher.write_text("# launcher\n", encoding="utf-8")
    monkeypatch.setattr(fm_services, "side_launcher", lambda _h, _a, _s: (new_launcher, new_launcher.parent))
    monkeypatch.setattr(
        user_rb, "resolve_pinned_launcher_with_capability",
        lambda launcher, **_kw: (launcher, True),
    )

    deferral = {
        "action": "skipped_incompatible_installed_plugins",
        "changed": False,
        "settings_path": str(home / ".copilot" / "settings.json"),
        "marketplace_dir": str(home / ".copilot-extensions" / "main-marketplace"),
        "incompatible_plugins": ["agent-logger", "agent-mcp"],
        "remediation": (
            "Refresh cached plugin payload(s) (agent-logger, agent-mcp) via "
            "'copilot plugin update <plugin>@copilot-extensions', then re-run "
            "'agent-worktrees refresh-promoted-overlays --include-user-settings --json'."
        ),
    }

    seen_argvs: list[list[str]] = []

    def fake_run_logged(argv: list[str], _env: object, _timeout: float, log: Path) -> int:
        seen_argvs.append(list(argv))
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab") as stream:
            if "--include-user-settings" in argv:
                stream.write(
                    (
                        json.dumps({
                            "ok": True,
                            "override_active": True,
                            "processed": 0,
                            "changed": 0,
                            "errors": [],
                            "user_global_marketplace": deferral,
                        })
                        + "\n-> exit 0\n"
                    ).encode("utf-8")
                )
            else:
                # Simulate a >1 MiB checkout sweep output that would truncate a combined JSON line.
                stream.write(b'{"ok":true,"override_active":true,"pad":"' + (b"x" * 1_100_000) + b'"}\n-> exit 0\n')
        return 0

    monkeypatch.setattr(fm_footprints, "run_logged", fake_run_logged)
    log = tmp_path / "services.log"
    report = fm_footprints.refresh_promoted_overlays(home, "new", log)
    assert len(seen_argvs) == 2
    assert "--include-user-settings" not in seen_argvs[0]
    assert "--include-user-settings" in seen_argvs[1] and "--no-anchors" in seen_argvs[1] and "--no-worktrees" in seen_argvs[1]
    assert report["status"] == "deferred"
    assert report["exit_code"] == 0
    assert report["user_global_marketplace"] == deferral

    # ReceiverSteps.restore_deferred records the deferral & remediation in notes without failing migration.
    steps = receivers.ReceiverSteps(
        runner=lambda *_a: 0,
        overlay_refresher=lambda _h, _s, _l: report,
    )
    ctx_fwd = migration.Context(
        home=home, direction=migration.FORWARD, state=states.StateMap(), migration_id="mig-defer",
    )
    res = steps.restore_deferred(ctx_fwd, outgoing=False)
    assert res["failures"] == []
    assert res["promotedOverlays"]["status"] == "deferred"
    assert any(
        "agent-logger, agent-mcp" in note and "copilot plugin update" in note
        for note in res["notes"]
    ), res["notes"]

    # Truncated / unreadable JSON output when --include-user-settings was opted in reports status="partial"
    # so the operator receives a retry hint instead of a false "ok".
    def fake_truncated_run_logged(_argv: object, _env: object, _timeout: float, log_file: Path) -> int:
        with log_file.open("ab") as stream:
            stream.write(b'{"ok": true, "results": [{"action": "unchanged"\n-> lifecycle output truncated\n-> exit 0\n')
        return 0

    monkeypatch.setattr(fm_footprints, "run_logged", fake_truncated_run_logged)
    trunc_report = fm_footprints.refresh_promoted_overlays(home, "new", tmp_path / "trunc.log")
    assert trunc_report["status"] == "partial"
    assert trunc_report["reason"] == "unreadable-user-settings-report"
    steps_trunc = receivers.ReceiverSteps(
        runner=lambda *_a: 0,
        overlay_refresher=lambda _h, _s, _l: trunc_report,
    )
    res_trunc = steps_trunc.restore_deferred(ctx_fwd, outgoing=False)
    assert res_trunc["failures"] == []
    assert any("--include-user-settings" in note for note in res_trunc["notes"]), res_trunc["notes"]

    # When COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE=1 is set and the child JSON report is readable
    # without user_global_marketplace, migration records skipped_disabled with status="ok" (not "partial").
    def fake_disabled_run_logged(_argv: object, _env: object, _timeout: float, log_file: Path) -> int:
        with log_file.open("ab") as stream:
            stream.write(
                (json.dumps({"ok": True, "override_active": False, "processed": 0, "changed": 0, "errors": []}) + "\n-> exit 0\n").encode("utf-8")
            )
        return 0

    monkeypatch.setenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", "1")
    monkeypatch.setattr(fm_footprints, "run_logged", fake_disabled_run_logged)
    dis_report = fm_footprints.refresh_promoted_overlays(home, "new", tmp_path / "disabled.log")
    assert dis_report["status"] == "ok"
    assert dis_report["user_global_marketplace"] == {"action": "skipped_disabled", "changed": False}
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)

    # Whitespace-only stderr on a failed onboarding user-profile refresh must not raise IndexError.
    from worktree_manager import harness_onboarding

    ws_res = subprocess.CompletedProcess(
        ["agent-worktrees"], 1,
        stdout=json.dumps({"ok": False, "error": "structured failure"}),
        stderr="   \n\t \r\n",
    )
    harness_onboarding._warn_user_profile_refresh_issue(ws_res)


def test_repair_installation_reaches_installer_with_preexisting_github_bindings_under_read_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repair validates pre-existing legacy and scoped GitHub bindings via their original
    ownership path while invoking the verified main-marketplace installer under its read lease."""
    from typing import Any

    from worktree_manager import (
        _promoted_user_settings_rollback as user_rb,
        application_footprints,
        runtime_source_config,
        update_bootstrap,
    )

    repo_root = Path(__file__).resolve().parents[2]
    profile = tmp_path / "profile"
    copilot_home = profile / ".copilot"
    durable = profile / ".copilot-extensions"
    main_mp = durable / "main-marketplace"
    mp_plugin = main_mp / "plugins" / "agent-worktrees"
    (mp_plugin / "scripts").mkdir(parents=True)
    (mp_plugin / "plugin.json").write_text(
        json.dumps({"name": "agent-worktrees", "version": "1.0.0"}), encoding="utf-8",
    )
    (mp_plugin / "scripts" / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (mp_plugin / "scripts" / "install.ps1").write_text("exit 0\n", encoding="utf-8")
    (main_mp / ".github" / "plugin").mkdir(parents=True)
    (main_mp / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({
            "name": "copilot-extensions",
            "plugins": [{"name": "agent-worktrees", "source": "./plugins/agent-worktrees"}],
        }),
        encoding="utf-8",
    )
    (main_mp / ".github" / "release-pipeline-state.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.release-pipeline-state",
            "version": 1,
            "last_promotion": {"dev_head": "a" * 40},
        }),
        encoding="utf-8",
    )
    (durable / "install-footprint").write_text("new\n", encoding="utf-8")

    # Pre-existing installed-plugins cache directory (ownership path before stamp to main-marketplace).
    cached_payload = copilot_home / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
    cached_payload.mkdir(parents=True)
    (cached_payload / "plugin.json").write_text(
        json.dumps({"name": "agent-worktrees", "version": "0.9.0"}), encoding="utf-8",
    )

    github_def = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    stamped_def = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    sp_path = copilot_home / "settings.json"
    sp_path.write_text(
        "// operator \u2028 banner\n"
        + json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped_def}}),
        encoding="utf-8",
    )
    ledger_p = user_rb.user_ledger_path(durable)
    ledger_p.parent.mkdir(parents=True, exist_ok=True)
    ledger_p.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA,
            "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(sp_path): {
                    "settings_path": str(sp_path),
                    "had_prior": True,
                    "prior_value": github_def,
                    "stamped_value": stamped_def,
                    "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )

    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", raising=False)
    monkeypatch.delenv("COPILOT_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(application_footprints, "install_footprint", lambda: "legacy")
    monkeypatch.setattr(runtime_source_config, "require_marketplace", lambda: None)

    # 1. Pre-existing legacy GitHub binding in ~/.agent-worktrees/deploy-manifest.json
    legacy_root = profile / ".agent-worktrees"
    (legacy_root / "bin").mkdir(parents=True)
    _script, _sdk, _helper, api, policy_prim = update_bootstrap._policy_sdk(repo_root)
    prov = policy_prim.resolve_payload_source(
        payload_root=cached_payload, plugin_id="agent-worktrees",
        copilot_home=copilot_home, environment=dict(os.environ),
    )
    assert prov["source"]["kind"] == "github"
    cur_env, _ = policy_prim._current_environment(
        environment=dict(os.environ), os_profile=None, platform=None, wsl_distro=None,
    )
    binding = api["_legacy_receipt"](prov, {"runtimeRoot": str(legacy_root), "environment": cur_env})
    (legacy_root / "deploy-manifest.json").write_text(
        json.dumps({
            "schema_version": 3,
            "service": "agent-worktrees",
            "commandBinding": binding,
        }),
        encoding="utf-8",
    )

    invoked: list[tuple[Path, Path | None, bool]] = []
    lock_path = durable / main_marketplace.MAIN_MARKETPLACE_LOCK_NAME

    def fake_invoke(installation: Any, _action: str, _env: dict[str, str]) -> int:
        lease_held = False
        try:
            with main_marketplace._exclusive_lock(lock_path, timeout=0.05):
                pass
        except TimeoutError:
            lease_held = True
        invoked.append((installation.payload, installation.artifact, lease_held))
        return 0

    monkeypatch.setattr(update_bootstrap, "_invoke", fake_invoke)
    res_legacy = update_bootstrap._repair_installation(repo_root)
    assert res_legacy.exit_code == 0
    assert len(invoked) == 1
    assert invoked[0][0].resolve() == cached_payload.resolve()
    assert invoked[0][1] is not None and invoked[0][1].resolve() == mp_plugin.resolve()
    assert invoked[0][2] is True
    # Read lease is released once repair completes.
    with main_marketplace._exclusive_lock(lock_path, timeout=1.0):
        pass

    # 2. Pre-existing scoped GitHub installation receipt naming the installed-plugins cache.
    stamped_ctx = policy_prim.stamp_context(
        payload_version="0.9.0",
        payload_origin="installed",
        expected_namespace_generation=0,
        expected_install_generation=0,
        payload_root=cached_payload,
        plugin_id="agent-worktrees",
        environment=dict(os.environ),
        durable_home=durable,
    )
    policy_prim.compare_and_swap_activation(
        context=stamped_ctx["installReceipt"],
        expected_marketplace_id=stamped_ctx["marketplaceId"],
        expected_plugin_id="agent-worktrees",
        expected_namespace_generation=stamped_ctx["namespaceGeneration"],
        expected_install_generation=stamped_ctx["generation"],
        expected_activation_generation=0,
        activation_mode="namespaced",
        activation_state="active",
        legacy_disposition="retained-inert",
        legacy_probe={"declared": True, "result": "present", "checkedAt": "2026-01-01T00:00:00Z"},
        legacy_root=legacy_root,
        environment=dict(os.environ),
        durable_home=durable,
    )
    (durable / "installation-mode.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.installation-mode",
            "version": 1,
            "installationMode": {"enabled": True, "marketplaces": {}},
        }),
        encoding="utf-8",
    )
    ctx_receipt = Path(stamped_ctx["installReceipt"])
    scoped_root = Path(stamped_ctx["pluginRoot"])
    (scoped_root / "bin").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(ctx_receipt))
    invoked.clear()
    res_scoped = update_bootstrap._repair_installation(repo_root)
    assert res_scoped.exit_code == 0
    assert len(invoked) == 1
    assert invoked[0][0].resolve() == cached_payload.resolve()
    assert invoked[0][1] is not None and invoked[0][1].resolve() == mp_plugin.resolve()
    assert invoked[0][2] is True
    with main_marketplace._exclusive_lock(lock_path, timeout=1.0):
        pass

    # 2b. Scoped installation receipt pointing to an ABSENT installed-plugins cache still repairs
    #     from the verified main-marketplace mirror while preserving the receipt's ownership path,
    #     acquiring the real runtime_publication_lease, and passing the verified mirror to the real
    #     child probe-management-publication subprocess (which fails without --source-payload-root).
    import shutil
    import sys

    shutil.rmtree(cached_payload)
    assert not cached_payload.exists()
    waited_scoped_empty: list[tuple[list[str], Path]] = []
    probe_results: list[dict[str, Any]] = []
    ic_cli = repo_root / "libs" / "installation-context" / "installation_context.py"

    def fake_wait_scoped_empty(cmd: list[str], child_env: dict[str, str], cwd: Path) -> int:
        waited_scoped_empty.append((list(cmd), Path(cwd)))
        pub_src = child_env.get("COPILOT_EXTENSIONS_RUNTIME_PUBLICATION_SOURCE", "")
        assert pub_src and Path(pub_src).resolve() == mp_plugin.resolve()
        assert Path(child_env["COPILOT_PLUGIN_ROOT"]).resolve() == cached_payload.resolve()
        base_probe = [
            sys.executable, "-I", "-S", "-B", "-X", "utf8", str(ic_cli),
            "probe-management-publication",
            "--context", str(ctx_receipt),
            "--durable-home", str(durable),
            "--payload-root", str(cached_payload),
            "--plugin-id", "agent-worktrees",
            "--legacy-root", str(legacy_root),
        ]
        # Without --source-payload-root, the missing installed-plugins cache must fail.
        no_src = subprocess.run(
            base_probe, env=child_env, capture_output=True, text=True, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert no_src.returncode != 0
        # With --source-payload-root pointing to the verified mirror, real child custody succeeds.
        with_src = subprocess.run(
            [*base_probe, "--source-payload-root", pub_src],
            env=child_env, capture_output=True, text=True, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert with_src.returncode == 0, with_src.stderr
        probe_results.append(json.loads(with_src.stdout))
        return 0

    monkeypatch.setattr(update_bootstrap, "_invoke", update_bootstrap._invoke)
    monkeypatch.undo()
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(ctx_receipt))
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", raising=False)
    monkeypatch.delenv("COPILOT_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(application_footprints, "install_footprint", lambda: "legacy")
    monkeypatch.setattr(runtime_source_config, "require_marketplace", lambda: None)
    monkeypatch.setattr(update_bootstrap, "_wait", fake_wait_scoped_empty)
    res_scoped_empty = update_bootstrap._repair_installation(repo_root)
    assert res_scoped_empty.exit_code == 0
    assert len(waited_scoped_empty) == 1
    assert waited_scoped_empty[0][1].resolve() == mp_plugin.resolve()
    assert any(str(mp_plugin) in arg for arg in waited_scoped_empty[0][0])
    assert len(probe_results) == 1
    assert probe_results[0]["managementPublication"] is True
    assert Path(probe_results[0]["runtimeRoot"]).resolve() == scoped_root.resolve()
    assert not cached_payload.exists()
    # Verify both PowerShell and Bash native installers wire COPILOT_EXTENSIONS_RUNTIME_PUBLICATION_SOURCE
    # into probe-management-publication --source-payload-root.
    for installer_name in ("install.ps1", "install.sh"):
        inst_text = (repo_root / "plugins" / "agent-worktrees" / "scripts" / installer_name).read_text(encoding="utf-8")
        assert "COPILOT_EXTENSIONS_RUNTIME_PUBLICATION_SOURCE" in inst_text, installer_name
        assert "--source-payload-root" in inst_text, installer_name
    with main_marketplace._exclusive_lock(lock_path, timeout=1.0):
        pass
    # Restore fake_invoke and cached_payload for steps 3 & 4.
    cached_payload.mkdir(parents=True)
    (cached_payload / "plugin.json").write_text(
        json.dumps({"name": "agent-worktrees", "version": "0.9.0"}), encoding="utf-8",
    )
    monkeypatch.setattr(update_bootstrap, "_invoke", fake_invoke)

    # 3. Scoped installation receipt naming an in-place payload loaded directly from main-marketplace.
    shutil.rmtree(durable / "marketplaces")
    inplace_stamped = policy_prim.stamp_context(
        payload_version="1.0.0",
        payload_origin="directory",
        expected_namespace_generation=0,
        expected_install_generation=0,
        payload_root=mp_plugin,
        plugin_id="agent-worktrees",
        environment=dict(os.environ),
        durable_home=durable,
    )
    policy_prim.compare_and_swap_activation(
        context=inplace_stamped["installReceipt"],
        expected_marketplace_id=inplace_stamped["marketplaceId"],
        expected_plugin_id="agent-worktrees",
        expected_namespace_generation=inplace_stamped["namespaceGeneration"],
        expected_install_generation=inplace_stamped["generation"],
        expected_activation_generation=0,
        activation_mode="namespaced",
        activation_state="active",
        legacy_disposition="retained-inert",
        legacy_probe={"declared": True, "result": "present", "checkedAt": "2026-01-01T00:00:00Z"},
        legacy_root=legacy_root,
        environment=dict(os.environ),
        durable_home=durable,
    )
    (Path(inplace_stamped["pluginRoot"]) / "bin").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(inplace_stamped["installReceipt"]))
    invoked.clear()
    res_inplace_scoped = update_bootstrap._repair_installation(repo_root)
    assert res_inplace_scoped.exit_code == 0
    assert len(invoked) == 1
    assert invoked[0][0].resolve() == mp_plugin.resolve()
    assert invoked[0][1] is not None and invoked[0][1].resolve() == mp_plugin.resolve()
    assert invoked[0][2] is True
    with main_marketplace._exclusive_lock(lock_path, timeout=1.0):
        pass

    # 4. _invoke prepares only the artifact that will run, so a damaged cache's bootstrap-python-launcher.txt
    #    never aborts repair when executing the verified main-marketplace mirror artifact.
    shutil.rmtree(durable / "marketplaces")
    (durable / "installation-mode.json").unlink()
    (cached_payload / "scripts").mkdir(parents=True, exist_ok=True)
    (cached_payload / "scripts" / "bootstrap-python-launcher.txt").write_text("damaged\n", encoding="utf-8")
    waited_cmds: list[tuple[list[str], Path]] = []

    def fake_wait(cmd: list[str], _env: dict[str, str], cwd: Path) -> int:
        waited_cmds.append((list(cmd), Path(cwd)))
        return 0

    monkeypatch.undo()
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", raising=False)
    monkeypatch.delenv("COPILOT_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(application_footprints, "install_footprint", lambda: "legacy")
    monkeypatch.setattr(runtime_source_config, "require_marketplace", lambda: None)
    monkeypatch.setattr(update_bootstrap, "_wait", fake_wait)
    res_damaged_cache = update_bootstrap._repair_installation(repo_root)
    assert res_damaged_cache.exit_code == 0
    assert len(waited_cmds) == 1
    assert waited_cmds[0][1].resolve() == mp_plugin.resolve()
    assert any(str(mp_plugin) in arg for arg in waited_cmds[0][0])


def test_mirror_binding_guards_unreadable_ledger_older_payloads_fast_path_and_deferral(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """1) Unreadable rollback ledger defers mirror sync instead of treating it as absent.
    2) Older incoming payloads lacking logical main-marketplace reader support defer sync for stamped profiles.
    3) Already-current mirror returns early without reading ledger/profiles; publication reads profiles
       strictly outside _exclusive_lock and only re-checks the bounded ledger token inside the lock.
    4) prepare_suite warns and continues preparing verified apps when mirror sync defers."""
    from contextlib import contextmanager
    from typing import Any
    from worktree_manager import (
        _main_marketplace_guards as mm_guards,
        _promoted_user_settings_rollback as user_rb,
        engine_client as ec,
        runtime_source_update as rsu,
    )

    repo, (c1, t1), (c2, t2) = _make_promoted_repo(tmp_path)
    profile = tmp_path / "profile"
    suite = profile / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    main_mp = suite / "main-marketplace"
    sel_ok = RuntimeSource("main", repo="https://github.com/ThomasMichon/copilot-extensions.git")
    main_marketplace.sync_main_marketplace(
        ResolvedSource(sel_ok, repo, c1, t1, c1, c1), suite_root=suite,
    )

    copilot_home = profile / ".copilot"
    copilot_home.mkdir(parents=True)
    sp = copilot_home / "settings.json"
    stamped_def = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    github_def = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    sp.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped_def}}), encoding="utf-8")
    ledger_p = user_rb.user_ledger_path(suite)
    ledger_p.parent.mkdir(parents=True, exist_ok=True)
    valid_ledger = json.dumps({
        "schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION,
        "entries": {
            user_rb._normalize_settings_key(sp): {
                "settings_path": str(sp), "had_prior": True,
                "prior_value": github_def, "stamped_value": stamped_def, "pending": False,
            },
        },
    })

    # 1. Existing but corrupt/unreadable rollback ledger defers mirror sync instead of acting as absent.
    ledger_p.write_text("{corrupt-json", encoding="utf-8")
    with pytest.raises(main_marketplace.MirrorSyncDeferredError, match="Cannot read Copilot-bound"):
        main_marketplace.sync_main_marketplace(
            ResolvedSource(sel_ok, repo, c2, t2, c2, c2), suite_root=suite,
        )
    assert json.loads((suite / main_marketplace.MAIN_MARKETPLACE_STATE_NAME).read_text(encoding="utf-8"))["commit"] == c1

    # 2. Incoming older payloads from the SAME repository lacking logical main-marketplace reader support
    #    refuse to overwrite a mirror still referenced by stamped profiles.
    ledger_p.write_text(valid_ledger, encoding="utf-8")
    ic_dir = repo / "plugins" / "agent-worktrees" / "scripts" / "installation-context"
    ic_dir.mkdir(parents=True, exist_ok=True)
    (ic_dir / "_installation_context_deployment.py").write_text("# legacy reader without logical support\n", encoding="utf-8")
    dev_old = "3" * 40
    (repo / promoted_footprint.PIPELINE_STATE_PATH).write_text(
        json.dumps({
            "schema": promoted_footprint.PIPELINE_STATE_SCHEMA,
            "version": 1,
            "last_promotion": {
                "dev_head": dev_old,
                "main_before": c2,
                "release_id": dev_old,
                "tag": f"promote-dev-{dev_old}",
            },
        }),
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "older-incompatible-reader")
    c_old = _git(repo, "rev-parse", "HEAD")
    t_old = _git(repo, "rev-parse", "HEAD^{tree}")
    with pytest.raises(main_marketplace.MirrorSyncDeferredError, match="older payloads"):
        main_marketplace.sync_main_marketplace(
            ResolvedSource(sel_ok, repo, c_old, t_old, c_old, c_old), suite_root=suite,
        )
    assert json.loads((suite / main_marketplace.MAIN_MARKETPLACE_STATE_NAME).read_text(encoding="utf-8"))["commit"] == c1

    # 3a. Already-current mirror returns early with ZERO ledger or profile reads.
    inspect_calls = 0
    real_inspect = mm_guards.inspect_bound_profiles

    def counting_inspect(*args: Any, **kwargs: Any) -> Any:
        nonlocal inspect_calls
        inspect_calls += 1
        return real_inspect(*args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(main_marketplace, "_inspect_bound_profiles", counting_inspect)
        scoped.setattr(mm_guards, "inspect_bound_profiles", counting_inspect)
        main_marketplace.sync_main_marketplace(
            ResolvedSource(sel_ok, repo, c1, t1, c1, c1), suite_root=suite,
        )
    assert inspect_calls == 0

    # 3b. On publication, profile reads run strictly outside _exclusive_lock (zero profile reads under lock).
    lock_held = {"active": False}
    profile_reads_under_lock: list[bool] = []
    real_lock = main_marketplace._exclusive_lock
    real_read_settings = user_rb._read_settings_bounded

    @contextmanager
    def tracked_lock(*args: Any, **kwargs: Any):  # type: ignore[no-untyped-def]
        with real_lock(*args, **kwargs):
            lock_held["active"] = True
            try:
                yield
            finally:
                lock_held["active"] = False

    def tracked_read_settings(path: Path) -> Any:
        profile_reads_under_lock.append(lock_held["active"])
        return real_read_settings(path)

    with monkeypatch.context() as scoped:
        scoped.setattr(main_marketplace, "_exclusive_lock", tracked_lock)
        scoped.setattr(user_rb, "_read_settings_bounded", tracked_read_settings)
        main_marketplace.sync_main_marketplace(
            ResolvedSource(sel_ok, repo, c2, t2, c2, c2), suite_root=suite,
        )
    assert profile_reads_under_lock and not any(profile_reads_under_lock)

    # 4. prepare_suite warns and continues preparing verified apps when mirror sync defers (mismatched repo),
    #    leaving payload_marketplace=None instead of aborting or using the unchanged mirror as source.
    sel_local = RuntimeSource("main", repo="https://github.com/OtherOrg/copilot-extensions.git")
    resolved_local = ResolvedSource(sel_local, repo, c1, t1, c1, c1)
    wm_root = suite / "apps" / "worktree-manager"
    wm_root.mkdir(parents=True, exist_ok=True)
    prepared_called: list[tuple[str, ...]] = []

    def fake_prep(_tool: Path, _res: ResolvedSource, names: tuple[str, ...], output: Path, **_kw: Any) -> dict[str, Path]:
        prepared_called.append(tuple(names))
        return {n: output / n / "snapshot" for n in names}

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: profile))
    monkeypatch.setattr(rsu, "_on_profile_new_footprint", lambda: True)
    monkeypatch.setattr(rsu, "default_root", lambda: wm_root)
    monkeypatch.setattr(rsu, "_preparer", lambda: tmp_path / "prep.py")
    monkeypatch.setattr(rsu, "configured_source", lambda: sel_local)
    monkeypatch.setattr(rsu, "_effective_selection", lambda _s: sel_local)
    monkeypatch.setattr(rsu, "prepare_applications", fake_prep)
    monkeypatch.setattr(rsu, "_active_source_targets", lambda names, *_a, **_kw: list(names))
    monkeypatch.setattr(ec, "installed_engine_command", lambda _env: ["agent-worktrees"])
    monkeypatch.setattr(
        ec, "run_json",
        lambda *_a, **_kw: {
            "contract": 1,
            "entries": [{
                "id": "agent-worktrees", "title": "agent-worktrees", "kind": "universal",
                "enabled": "enabled", "installed": True, "payload": "1.0.0",
                "selected": "1.0.0", "running": "1.0.0", "source": "main",
                "updatable": True, "limitation": "",
            }],
            "runtime_sources": {"schema": rsu.SCHEMA, "version": rsu.CONTRACT, "application_footprint_targeting": 1, "application_profiles": {}},
        },
    )
    capsys.readouterr()
    prepared = rsu.prepare_suite(
        None, [], runtime_source=resolved_local,
        environment={"HOME": str(profile), "USERPROFILE": str(profile), "COPILOT_HOME": str(copilot_home)},
    )
    assert prepared.payload_marketplace is None
    assert prepared_called == [("agent-worktrees",)]
    assert "mirror update deferred" in capsys.readouterr().err


def test_restore_user_marketplace_dry_run_preserves_partial_and_refused_outcomes(
    tmp_path: Path,
) -> None:
    """--restore-user-marketplace --dry-run exits 0 only on clean preview/unchanged,
    returns outcome='partial' (exit 1) when a profile cannot restore, and outcome='refused'
    (exit 2) on standing new footprint, retaining the JSON report in all cases."""
    import argparse
    from worktree_manager import (
        _promoted_user_settings_rollback as user_rb,
        footprint_migration_cli as fm_cli,
    )

    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    args = argparse.Namespace(restore_user_marketplace=True, dry_run=True, repair_fence=False, status=False, settle_launch=False)

    # 1. No ledger -> clean preview, exit 0.
    res_empty = fm_cli.inspection(home, args)
    assert res_empty is not None and res_empty["outcome"] == "preview"
    assert fm_cli.exit_code(res_empty) == 0

    # 2. Recorded profile on standing new footprint -> refused (exit 2) with diagnostic report.
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    offline_sp = home / "offline-copilot" / "settings.json"
    stamped = {"source": {"source": "directory", "path": (suite / "main-marketplace").as_posix()}}
    ledger = user_rb.user_ledger_path(suite)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(offline_sp): {
                    "settings_path": str(offline_sp), "had_prior": False, "prior_value": None,
                    "stamped_value": stamped, "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )
    res_refused = fm_cli.inspection(home, args)
    assert res_refused is not None and res_refused["outcome"] == "refused"
    assert res_refused["userGlobalRollback"]["status"] == "skipped_standing_new_footprint"
    assert fm_cli.exit_code(res_refused) == 2

    # 3. Legacy footprint with offline profile -> partial (exit 1) with diagnostic report.
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    res_partial = fm_cli.inspection(home, args)
    assert res_partial is not None and res_partial["outcome"] == "partial"
    assert res_partial["userGlobalRollback"]["status"] == "partial"
    assert res_partial["userGlobalRollback"]["results"][0]["action"] == "pending_unavailable_profile"
    assert fm_cli.exit_code(res_partial) == 1


def test_scoped_repair_rejects_cross_profile_receipt_before_invoking_acquisition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a scoped activation belongs to profile A while COPILOT_HOME selects profile B
    (sharing the same upstream sourceFingerprint), _refresh_source rejects the payload
    mismatch BEFORE invoking refresh_registered_origin()."""
    from typing import Any
    from worktree_manager import engine_origin, update_bootstrap

    repo_root = Path(__file__).resolve().parents[2]
    profile = tmp_path / "profile"
    durable = profile / ".copilot-extensions"
    legacy_root = profile / ".agent-worktrees"
    (legacy_root / "bin").mkdir(parents=True)

    github_def = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    copilot_a = profile / "copilot-a"
    copilot_b = profile / "copilot-b"
    for ch in (copilot_a, copilot_b):
        ch.mkdir(parents=True)
        (ch / "settings.json").write_text(
            json.dumps({"extraKnownMarketplaces": {"copilot-extensions": github_def}}),
            encoding="utf-8",
        )
    payload_a = copilot_a / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
    payload_a.mkdir(parents=True)
    (payload_a / "plugin.json").write_text(json.dumps({"name": "agent-worktrees", "version": "1.0.0"}), encoding="utf-8")

    # Stamp and activate scoped installation for profile A.
    env_a = {"HOME": str(profile), "USERPROFILE": str(profile), "COPILOT_HOME": str(copilot_a)}
    _script, _sdk, _helper, _api, policy_prim = update_bootstrap._policy_sdk(repo_root)
    stamped = policy_prim.stamp_context(
        payload_version="1.0.0",
        payload_origin="installed",
        expected_namespace_generation=0,
        expected_install_generation=0,
        payload_root=payload_a,
        plugin_id="agent-worktrees",
        environment=env_a,
        durable_home=durable,
    )
    policy_prim.compare_and_swap_activation(
        context=stamped["installReceipt"],
        expected_marketplace_id=stamped["marketplaceId"],
        expected_plugin_id="agent-worktrees",
        expected_namespace_generation=stamped["namespaceGeneration"],
        expected_install_generation=stamped["generation"],
        expected_activation_generation=0,
        activation_mode="namespaced",
        activation_state="active",
        legacy_disposition="retained-inert",
        legacy_probe={"declared": True, "result": "present", "checkedAt": "2026-01-01T00:00:00Z"},
        legacy_root=legacy_root,
        environment=env_a,
        durable_home=durable,
    )
    (Path(stamped["pluginRoot"]) / "bin").mkdir(parents=True, exist_ok=True)
    (durable / "installation-mode.json").write_text(
        json.dumps({"schema": "copilot-extensions.installation-mode", "version": 1, "installationMode": {"enabled": True, "marketplaces": {}}}),
        encoding="utf-8",
    )

    refresh_calls: list[Any] = []

    def fail_if_called(*args: Any, **kwargs: Any) -> Any:
        refresh_calls.append((args, kwargs))
        raise AssertionError("refresh_registered_origin must not be called on cross-profile mismatch")

    monkeypatch.setattr(engine_origin, "refresh_registered_origin", fail_if_called)

    payload_b = copilot_b / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
    payload_b.mkdir(parents=True)
    (payload_b / "plugin.json").write_text(json.dumps({"name": "agent-worktrees", "version": "1.0.0"}), encoding="utf-8")

    # Now invoke _refresh_source with COPILOT_HOME=profile B (both automatic and explicit context).
    env_b = {
        "HOME": str(profile),
        "USERPROFILE": str(profile),
        "COPILOT_HOME": str(copilot_b),
        "AGENT_WORKTREES_PAYLOAD_ROOT": str(payload_b),
    }
    with pytest.raises(RuntimeError, match="does not match the registered cache or verified mirror payload"):
        update_bootstrap._refresh_source(repo_root, env_b)
    assert refresh_calls == []

    env_b_ctx = {
        "HOME": str(profile),
        "USERPROFILE": str(profile),
        "COPILOT_HOME": str(copilot_b),
        "COPILOT_EXTENSIONS_CONTEXT": str(stamped["installReceipt"]),
    }
    with pytest.raises(RuntimeError, match="does not match the registered cache or verified mirror payload"):
        update_bootstrap._refresh_source(repo_root, env_b_ctx)
    assert refresh_calls == []


def test_manager_summaries_surface_mismatched_mirror_repo_deferral(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Migration footprints, receiver notes, and onboarding warnings all surface
    skipped_mismatched_mirror_repo as an actionable deferral instead of success."""
    from worktree_manager import (
        _promoted_user_settings_rollback as user_rb,
        footprint_migration as migration,
        footprint_migration_footprints as fm_footprints,
        footprint_migration_receivers as receivers,
        footprint_migration_services as fm_services,
        footprint_migration_state as states,
        harness_onboarding,
    )

    home = tmp_path / "home"
    home.mkdir()
    new_launcher = home / ".copilot-extensions" / "apps" / "agent-worktrees" / "versions" / "0.2.0" / "agent-worktrees.py"
    new_launcher.parent.mkdir(parents=True)
    new_launcher.write_text("# launcher\n", encoding="utf-8")
    monkeypatch.setattr(fm_services, "side_launcher", lambda _h, _a, _s: (new_launcher, new_launcher.parent))
    monkeypatch.setattr(
        user_rb, "resolve_pinned_launcher_with_capability",
        lambda launcher, **_kw: (launcher, True),
    )
    deferral = {
        "action": "skipped_mismatched_mirror_repo",
        "changed": False,
        "settings_path": str(home / ".copilot" / "settings.json"),
        "marketplace_dir": str(home / ".copilot-extensions" / "main-marketplace"),
        "remediation": "Sync main-marketplace from this profile's upstream and retry with --include-user-settings.",
    }

    def fake_run_logged(argv: list[str], _env: object, _timeout: float, log: Path) -> int:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab") as stream:
            payload = (
                {"ok": True, "override_active": True, "processed": 0, "changed": 0, "errors": [], "user_global_marketplace": deferral}
                if "--include-user-settings" in argv
                else {"ok": True, "override_active": True, "processed": 1, "changed": 1, "errors": []}
            )
            stream.write((json.dumps(payload) + "\n-> exit 0\n").encode("utf-8"))
        return 0

    monkeypatch.setattr(fm_footprints, "run_logged", fake_run_logged)
    report = fm_footprints.refresh_promoted_overlays(home, "new", tmp_path / "mig.log")
    assert report["status"] == "deferred"
    assert report["user_global_marketplace"] == deferral

    steps = receivers.ReceiverSteps(runner=lambda *_a: 0, overlay_refresher=lambda _h, _s, _l: report)
    ctx_fwd = migration.Context(home=home, direction=migration.FORWARD, state=states.StateMap(), migration_id="mig-repo-defer")
    res = steps.restore_deferred(ctx_fwd, outgoing=False)
    assert res["failures"] == []
    assert any("mirror repository mismatch" in note and "--include-user-settings" in note for note in res["notes"]), res["notes"]

    capsys.readouterr()
    harness_onboarding._warn_user_profile_refresh_issue(
        subprocess.CompletedProcess(
            ["agent-worktrees"], 0,
            stdout=json.dumps({"ok": True, "user_global_marketplace": deferral}),
            stderr="",
        )
    )
    err = capsys.readouterr().err
    assert "mirror repository mismatch" in err and "--include-user-settings" in err


def test_directory_migrated_profile_enforces_default_repo_and_is_current_canonicalizes_github_https(
    tmp_path: Path,
) -> None:
    """1) A profile migrated from a stale managed directory (upstream_source.source='directory')
    enforces the default GitHub repository constraint on subsequent mirror syncs.
    2) _is_current treats equivalent GitHub HTTPS (with or without .git) and SSH URLs for
    the same repository as current, while rejecting a different repository and rejecting
    missing stored source_repo when a source_repo is supplied."""
    from worktree_manager import _promoted_user_settings_rollback as user_rb

    repo, (c1, t1), (c2, t2) = _make_promoted_repo(tmp_path)
    profile = tmp_path / "profile"
    suite = profile / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    main_mp = suite / "main-marketplace"
    state_p = suite / main_marketplace.MAIN_MARKETPLACE_STATE_NAME

    # Onboarding URL (no .git) vs Manager default URL (with .git) are treated as current.
    main_marketplace.sync_main_marketplace_from_checkout(
        repo, c1, suite_root=suite, source_repo="https://github.com/ThomasMichon/copilot-extensions",
    )
    assert main_marketplace._is_current(
        main_mp, state_p, c1, t1, source_repo="https://github.com/ThomasMichon/copilot-extensions.git",
    ) is True
    assert main_marketplace._is_current(
        main_mp, state_p, c1, t1, source_repo="https://github.com/OtherOrg/copilot-extensions.git",
    ) is False
    # GitHub SSH and HTTPS URLs for the same repository are equivalent; different repos and
    # missing stored source_repo are rejected.
    raw_st = json.loads(state_p.read_text(encoding="utf-8"))
    raw_st["source_repo"] = "git@github.com:ThomasMichon/copilot-extensions.git"
    state_p.write_text(json.dumps(raw_st), encoding="utf-8")
    assert main_marketplace._is_current(
        main_mp, state_p, c1, t1, source_repo="https://github.com/ThomasMichon/copilot-extensions.git",
    ) is True
    assert main_marketplace._is_current(
        main_mp, state_p, c1, t1, source_repo="git@github.com:ThomasMichon/copilot-extensions.git",
    ) is True
    assert main_marketplace._is_current(
        main_mp, state_p, c1, t1, source_repo="git@github.com:OtherOrg/copilot-extensions.git",
    ) is False
    raw_st.pop("source_repo")
    state_p.write_text(json.dumps(raw_st), encoding="utf-8")
    assert main_marketplace._is_current(
        main_mp, state_p, c1, t1, source_repo="https://github.com/ThomasMichon/copilot-extensions.git",
    ) is False

    # Profile migrated from stale managed directory records upstream_source.source='directory'.
    copilot_home = profile / ".copilot"
    copilot_home.mkdir(parents=True)
    sp = copilot_home / "settings.json"
    stamped_def = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    stale_dir_prior = {"source": {"source": "directory", "path": (suite / "promoted-footprint" / "marketplace").as_posix()}}
    sp.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped_def}}), encoding="utf-8")
    ledger_p = user_rb.user_ledger_path(suite)
    ledger_p.parent.mkdir(parents=True, exist_ok=True)
    ledger_p.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(sp): {
                    "settings_path": str(sp), "had_prior": True,
                    "prior_value": stale_dir_prior, "stamped_value": stamped_def, "pending": False,
                    "upstream_source": stale_dir_prior["source"],
                    "upstream_repo": "github:thomasmichon/copilot-extensions",
                },
            },
        }),
        encoding="utf-8",
    )
    sel_fork = RuntimeSource("main", repo="https://github.com/OtherOrg/copilot-extensions.git")
    with pytest.raises(main_marketplace.MirrorSyncDeferredError, match="mismatched repository"):
        main_marketplace.sync_main_marketplace(
            ResolvedSource(sel_fork, repo, c2, t2, c2, c2), suite_root=suite,
        )
    sel_ok = RuntimeSource("main", repo="https://github.com/ThomasMichon/copilot-extensions.git")
    main_marketplace.sync_main_marketplace(
        ResolvedSource(sel_ok, repo, c2, t2, c2, c2), suite_root=suite,
    )
    assert json.loads(state_p.read_text(encoding="utf-8"))["commit"] == c2


def test_native_wrappers_admit_scoped_missing_cache_repair_and_stage_mirror_in_bash_and_powershell(
    tmp_path: Path,
) -> None:
    """Fixture-owned native admission test running the real install.sh (Bash) and install.ps1
    (PowerShell) context-admission & staging wrappers with a real scoped receipt naming an ABSENT
    installed-plugins cache and a verified main-marketplace mirror, asserting the staged child
    executes from a staged copy of the mirror while preserving the ownership path and publication source."""
    import shutil
    import sys
    from worktree_manager import _promoted_user_settings_rollback as user_rb, update_bootstrap

    repo_root = Path(__file__).resolve().parents[2]
    src_scripts = repo_root / "plugins" / "agent-worktrees" / "scripts"
    profile = tmp_path / "profile"
    copilot_home = profile / ".copilot"
    durable = profile / ".copilot-extensions"
    legacy_root = profile / ".agent-worktrees"
    (legacy_root / "bin").mkdir(parents=True)
    main_mp = durable / "main-marketplace"
    mp_plugin = main_mp / "plugins" / "agent-worktrees"
    mp_scripts = mp_plugin / "scripts"
    shutil.copytree(src_scripts / "installation-context", mp_scripts / "installation-context")
    for helper_name in (
        "read_installation_context.py",
        "versioned_runtime_native.ps1",
        "source-runtime.ps1",
        "installer-diagnostics.ps1",
        "installer-diagnostics.sh",
    ):
        src_helper = src_scripts / helper_name
        if src_helper.is_file():
            shutil.copy2(src_helper, mp_scripts / helper_name)
    (mp_plugin / "mirror-sentinel.txt").write_text("from-mirror\n", encoding="utf-8")
    (mp_plugin / "plugin.json").write_text(json.dumps({"name": "agent-worktrees", "version": "1.0.0"}), encoding="utf-8")
    (main_mp / ".github" / "plugin").mkdir(parents=True)
    (main_mp / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({"name": "copilot-extensions", "plugins": [{"name": "agent-worktrees", "source": "./plugins/agent-worktrees"}]}),
        encoding="utf-8",
    )
    (main_mp / ".github" / "release-pipeline-state.json").write_text(
        json.dumps({"schema": "copilot-extensions.release-pipeline-state", "version": 1, "last_promotion": {"dev_head": "a" * 40}}),
        encoding="utf-8",
    )
    (durable / "install-footprint").write_text("new\n", encoding="utf-8")

    # Build fixture wrappers keeping 100% of the real context-admission, probe, and staging blocks
    # verbatim and stopping immediately after the staged child finishes wrapper admission.
    sh_full = (src_scripts / "install.sh").read_text(encoding="utf-8")
    sh_cut = sh_full.index('\nif [[ "$__aw_action" == uninstall ]]; then')
    sh_probe = (
        '\n"$__aw_context_python" -c '
        '\'import json,os,pathlib,sys; p=pathlib.Path(sys.argv[1]); '
        'p.write_text(json.dumps({"staged":os.environ.get("COPILOT_PLUGIN_INSTALL_STAGED"),'
        '"staged_from":os.environ.get("COPILOT_PLUGIN_STAGED_FROM"),'
        '"pub_source":os.environ.get("COPILOT_EXTENSIONS_RUNTIME_PUBLICATION_SOURCE"),'
        '"runtime_inputs":os.environ.get("AGENT_WORKTREES_RUNTIME_INPUTS"),'
        '"plugin_dir":sys.argv[2],'
        '"sentinel":(pathlib.Path(sys.argv[2])/"mirror-sentinel.txt").is_file()}),encoding="utf-8")\' '
        '"$PROBE_OUT" "$PLUGIN_DIR"\nexit 0\n'
    )
    (mp_scripts / "install.sh").write_text(sh_full[:sh_cut] + sh_probe, encoding="utf-8", newline="\n")

    ps_full = (src_scripts / "install.ps1").read_text(encoding="utf-8")
    ps_cut = ps_full.index("\nfunction Invoke-NativeRuntimeRemoval {")
    ps_probe = (
        "\n$probe = [ordered]@{"
        "staged=$env:COPILOT_PLUGIN_INSTALL_STAGED;"
        "staged_from=$env:COPILOT_PLUGIN_STAGED_FROM;"
        "pub_source=$env:COPILOT_EXTENSIONS_RUNTIME_PUBLICATION_SOURCE;"
        "runtime_inputs=$env:AGENT_WORKTREES_RUNTIME_INPUTS;"
        "plugin_dir=(Resolve-Path (Join-Path $PSScriptRoot '..')).Path;"
        "sentinel=(Test-Path -LiteralPath (Join-Path (Join-Path $PSScriptRoot '..') 'mirror-sentinel.txt') -PathType Leaf)"
        "}\n"
        "$probe | ConvertTo-Json | Set-Content -LiteralPath $env:PROBE_OUT -Encoding UTF8\n"
        "exit 0\n"
    )
    (mp_scripts / "install.ps1").write_text(ps_full[:ps_cut] + ps_probe, encoding="utf-8", newline="\n")

    # Stamp a real scoped receipt whose payloadRoot is an installed-plugins cache, then DELETE the cache.
    cached_payload = copilot_home / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
    cached_payload.mkdir(parents=True)
    (cached_payload / "plugin.json").write_text(json.dumps({"name": "agent-worktrees", "version": "0.9.0"}), encoding="utf-8")
    github_def = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    stamped_def = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    sp = copilot_home / "settings.json"
    sp.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped_def}}), encoding="utf-8")
    ledger_p = user_rb.user_ledger_path(durable)
    ledger_p.parent.mkdir(parents=True, exist_ok=True)
    ledger_p.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(sp): {
                    "settings_path": str(sp), "had_prior": True,
                    "prior_value": github_def, "stamped_value": stamped_def, "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )
    base_env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("COPILOT_EXTENSIONS_") and k not in {"COPILOT_PLUGIN_ROOT", "COPILOT_PLUGIN_STAGED_FROM", "COPILOT_PLUGIN_INSTALL_STAGED"}
    }
    base_env.update({"HOME": str(profile), "USERPROFILE": str(profile), "COPILOT_HOME": str(copilot_home)})
    _script, _sdk, _helper, _api, policy_prim = update_bootstrap._policy_sdk(repo_root)
    stamped_ctx = policy_prim.stamp_context(
        payload_version="0.9.0", payload_origin="installed",
        expected_namespace_generation=0, expected_install_generation=0,
        payload_root=cached_payload, plugin_id="agent-worktrees",
        environment=base_env, durable_home=durable,
    )
    policy_prim.compare_and_swap_activation(
        context=stamped_ctx["installReceipt"],
        expected_marketplace_id=stamped_ctx["marketplaceId"],
        expected_plugin_id="agent-worktrees",
        expected_namespace_generation=stamped_ctx["namespaceGeneration"],
        expected_install_generation=stamped_ctx["generation"],
        expected_activation_generation=0,
        activation_mode="namespaced", activation_state="active",
        legacy_disposition="retained-inert",
        legacy_probe={"declared": True, "result": "present", "checkedAt": "2026-01-01T00:00:00Z"},
        legacy_root=legacy_root, environment=base_env, durable_home=durable,
    )
    (durable / "installation-mode.json").write_text(
        json.dumps({"schema": "copilot-extensions.installation-mode", "version": 1, "installationMode": {"enabled": True, "marketplaces": {}}}),
        encoding="utf-8",
    )
    scoped_root = Path(stamped_ctx["pluginRoot"])
    (scoped_root / "bin").mkdir(parents=True, exist_ok=True)
    shutil.rmtree(cached_payload)
    assert not cached_payload.exists()

    ctx_args = {
        "payload_root": cached_payload, "plugin_id": "agent-worktrees",
        "legacy_root": legacy_root, "context": Path(stamped_ctx["installReceipt"]),
        "durable_home": durable, "environment": base_env,
        "source_payload_root": mp_plugin,
    }
    py_exe = str(Path(getattr(sys, "_base_executable", sys.executable)).resolve())
    ran_any = False

    with policy_prim.runtime_publication_lease(**ctx_args) as patch:
        run_env = {
            **base_env,
            **patch,
            "COPILOT_EXTENSIONS_TEST_CONTAINED": "1",
            "COPILOT_EXTENSIONS_CONTEXT": str(stamped_ctx["installReceipt"]),
            "COPILOT_PLUGIN_ROOT": str(cached_payload),
            "COPILOT_PLUGIN_STAGED_FROM": str(cached_payload),
            "COPILOT_EXTENSIONS_RUNTIME_PUBLICATION_SOURCE": str(mp_plugin),
        }

        # 1. PowerShell wrapper (install.ps1) on Windows / when pwsh is installed.
        pwsh = shutil.which("pwsh") or (shutil.which("powershell.exe") if os.name == "nt" else None)
        if pwsh is not None:
            ps_out = tmp_path / "ps-probe.json"
            ps_res = subprocess.run(
                [
                    pwsh, "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", str(mp_scripts / "install.ps1"),
                    "update", "-InstallDir", str(scoped_root), "-BootstrapPython", py_exe,
                ],
                env={**run_env, "PROBE_OUT": str(ps_out)},
                capture_output=True, text=True, encoding="utf-8", check=False, timeout=120,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            assert ps_res.returncode == 0, f"install.ps1 failed: {ps_res.stdout}\n{ps_res.stderr}"
            ps_doc = json.loads(ps_out.read_text(encoding="utf-8-sig"))
            assert ps_doc["staged"] == "context-install"
            assert ps_doc["sentinel"] is True
            assert Path(ps_doc["plugin_dir"]).resolve() != mp_plugin.resolve()
            assert Path(ps_doc["staged_from"]).resolve() == cached_payload.resolve()
            assert Path(ps_doc["pub_source"]).resolve() == mp_plugin.resolve()
            ran_any = True

        # 2. Bash wrapper (install.sh) on POSIX and Git Bash on Windows.
        bash = shutil.which("bash")
        if os.name == "nt":
            for cand in (
                Path(r"C:\Program Files\Git\bin\bash.exe"),
                Path(r"C:\Program Files\Git\usr\bin\bash.exe"),
            ):
                if cand.is_file():
                    bash = str(cand)
                    break
            else:
                bash = None
        if bash is not None:
            sh_out = tmp_path / "sh-probe.json"
            sh_env = {**run_env, "PROBE_OUT": str(sh_out)}
            sh_script = str(mp_scripts / "install.sh")
            sh_inst = str(scoped_root)
            sh_py = py_exe
            if os.name == "nt":
                def _u(p: str) -> str:
                    return subprocess.run(
                        [bash, "--noprofile", "--norc", "-c", 'cygpath -u -- "$1"', "_", p],
                        capture_output=True, text=True, encoding="utf-8", check=True, timeout=10,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    ).stdout.strip()
                sh_script = _u(sh_script)
                sh_inst = _u(sh_inst)
                sh_py = _u(sh_py)
                sh_env["HOME"] = _u(str(profile))
            sh_res = subprocess.run(
                [bash, sh_script, "update", "--install-dir", sh_inst, "--runtime-publication-python", sh_py],
                env=sh_env,
                capture_output=True, text=True, encoding="utf-8", check=False, timeout=120,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            assert sh_res.returncode == 0, f"install.sh failed: {sh_res.stdout}\n{sh_res.stderr}"
            sh_doc = json.loads(sh_out.read_text(encoding="utf-8"))
            assert sh_doc["staged"] == "context-install"
            assert sh_doc["sentinel"] is True
            assert Path(sh_doc["pub_source"]).resolve() == mp_plugin.resolve()
            assert not cached_payload.exists()
            ran_any = True

    assert ran_any, "Expected at least one native shell (PowerShell or Bash) to run"


def test_rollback_restores_user_settings_before_legacy_services_cli_rejects_migration_opts_and_onboarding_shares_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """1) Rollback switch restores user-global settings.json after selector=legacy and BEFORE
    starting legacy services or handing off legacy Manager.
    2) --restore-user-marketplace rejects migration-only options (--footprint, --source, --ref, etc.).
    3) Incompatible mirror plugins report mirror refresh guidance (not cache update) in migration & onboarding.
    4) Onboarding overlay refreshes share the onboarding ceiling and defer profile refresh if expired."""
    import time
    from typing import Any
    from worktree_manager import (
        _promoted_user_settings_rollback as user_rb,
        footprint_migration as migration,
        footprint_migration_cli as fm_cli,
        footprint_migration_receivers as receivers,
        footprint_migration_services as fm_services,
        footprint_migration_state as states,
        harness_onboarding,
    )

    # 1. --restore-user-marketplace rejects migration-only modifiers.
    for bad_argv in (
        ["migrate", "--restore-user-marketplace", "--footprint", str(tmp_path)],
        ["migrate", "--restore-user-marketplace", "--source", "https://example.invalid/repo.git"],
        ["migrate", "--restore-user-marketplace", "--ref", "main"],
        ["migrate", "--restore-user-marketplace", "--no-legacy-shims"],
        ["migrate", "--restore-user-marketplace", "--drain-timeout", "30"],
    ):
        with pytest.raises(SystemExit):
            fm_cli.parse_arguments(bad_argv)
    # Valid restore-only forms still parse cleanly with default drain_timeout=120.0.
    ok_args = fm_cli.parse_arguments(["migrate", "--restore-user-marketplace", "--dry-run"])
    assert ok_args.restore_user_marketplace is True and ok_args.dry_run is True and ok_args.drain_timeout == 120.0

    # 2. Rollback ReceiverSteps.switch restores user settings.json BEFORE _hand_off and _attempt_start.
    home = tmp_path / "rb-home"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    copilot_home = home / ".copilot"
    copilot_home.mkdir()
    sp = copilot_home / "settings.json"
    prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    stamped = {"source": {"source": "directory", "path": (suite / "main-marketplace").as_posix()}}
    sp.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}), encoding="utf-8")
    ledger = user_rb.user_ledger_path(suite)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(sp): {
                    "settings_path": str(sp), "had_prior": True,
                    "prior_value": prior, "stamped_value": stamped, "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )
    events: list[tuple[str, Any]] = []
    steps = receivers.ReceiverSteps(runner=lambda *_a: 0)
    monkeypatch.setattr(states, "latest_applied", lambda _h: {"migrationId": "mig-prev"})
    monkeypatch.setattr(states, "owed_starts", lambda *_a, **_kw: [])
    monkeypatch.setattr(states, "owed_start_options", lambda *_a, **_kw: {})
    monkeypatch.setattr(fm_services, "read_snapshot", lambda _d: {"commands": []})
    monkeypatch.setattr(fm_services, "snapshot", lambda *_a, **_kw: None)
    monkeypatch.setattr(fm_services, "restore", lambda *_a, **_kw: {"restored": []})
    def _fake_hand_off(*_a: Any, **_kw: Any) -> dict[str, str]:
        events.append(("hand_off", json.loads(sp.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"]))
        return {"status": "ok"}

    def _fake_attempt_start(*_a: Any, **_kw: Any) -> tuple[list[str], list[str], list[str]]:
        events.append(("start", json.loads(sp.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"]))
        return ([], [], [])

    monkeypatch.setattr(steps, "_hand_off", _fake_hand_off)
    monkeypatch.setattr(steps, "_registrations", lambda _h: type("_R", (), {"align": lambda self, *_a: ({}, [])})())
    monkeypatch.setattr(steps, "_reconcile_windows_logon", lambda *_a: None)
    monkeypatch.setattr(steps, "_reconcile_named_supervisors", lambda *_a: [])
    monkeypatch.setattr(steps, "_attempt_start", _fake_attempt_start)
    ctx_rb = migration.Context(home=home, direction=migration.BACKWARD, state=states.StateMap(), migration_id="mig-rb")
    sw = steps.switch(ctx_rb)
    assert sw["userGlobalRollback"]["status"] == "ok"
    assert events == [("hand_off", prior), ("start", prior)]
    assert not ledger.exists()

    # 3. Incompatible mirror plugins surface mirror refresh guidance (not cache update) in migration & onboarding.
    mirror_defer = {
        "action": "skipped_incompatible_installed_plugins",
        "incompatible_source": "mirror",
        "incompatible_plugins": ["agent-bridge"],
        "changed": False,
        "remediation": "Refresh Manager's main-marketplace mirror from a compatible promoted release (for example via 'worktree-manager update').",
    }
    steps_defer = receivers.ReceiverSteps(
        runner=lambda *_a: 0,
        overlay_refresher=lambda _h, _s, _l: {"status": "deferred", "user_global_marketplace": mirror_defer},
    )
    ctx_fwd = migration.Context(home=home, direction=migration.FORWARD, state=states.StateMap(), migration_id="mig-mir")
    defer_res = steps_defer.restore_deferred(ctx_fwd, outgoing=False)
    assert any("incompatible mirror plugins" in n and "worktree-manager update" in n and "copilot plugin update" not in n for n in defer_res["notes"]), defer_res["notes"]
    capsys.readouterr()
    harness_onboarding._warn_user_profile_refresh_issue(
        subprocess.CompletedProcess(["agent-worktrees"], 0, stdout=json.dumps({"ok": True, "user_global_marketplace": mirror_defer}), stderr="")
    )
    ob_err = capsys.readouterr().err
    assert "incompatible mirror plugins" in ob_err and "worktree-manager update" in ob_err and "copilot plugin update" not in ob_err

    # 4. Onboarding overlay refreshes share the onboarding ceiling and defer profile refresh when expired.
    suite_ob = Path.home() / ".copilot-extensions"
    fake_launcher = tmp_path / "aw-launcher.py"
    fake_launcher.write_text("# launcher\n", encoding="utf-8")
    seen_timeouts: list[tuple[list[str], float]] = []
    monkeypatch.setattr(fm_services, "side_launcher", lambda _h, _a, _s: (fake_launcher, fake_launcher.parent))
    monkeypatch.setattr(user_rb, "resolve_pinned_launcher_with_capability", lambda launcher, **_kw: (launcher, True))
    def _fake_owned_refresh(
        argv: list[str], _env: dict[str, str], *, timeout: float = 120.0,
    ) -> subprocess.CompletedProcess[str]:
        seen_timeouts.append((list(argv), timeout))
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(harness_onboarding, "_run_owned_refresh", _fake_owned_refresh)
    capsys.readouterr()
    harness_onboarding._refresh_onboarded_overlays(
        suite_ob, local_promoted_folder=None, anchors={"demo": tmp_path},
        deadline=time.monotonic() - 1.0,
    )
    assert seen_timeouts == []
    assert "onboarding deadline reached" in capsys.readouterr().err

    harness_onboarding._refresh_onboarded_overlays(
        suite_ob, local_promoted_folder=None, anchors={"demo": tmp_path},
        deadline=time.monotonic() + 15.0,
    )
    assert len(seen_timeouts) == 2
    assert all(0.0 < t <= 15.0 for _argv, t in seen_timeouts)


def test_failed_rollback_reverts_user_settings_shared_deadline_and_awk_companion_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1) Archive compatibility guard requires companion json-query.awk ledger mode alongside installation-context.sh.
    2) Rollback sweep honors one shared deadline across multiple contended profiles and leaves unprocessed entries in ledger.
    3) When rollback fails before legacy writes state and reverts selector back to 'new', ReceiverSteps.restored()
       re-stamps profiles still matching what rollback wrote (restoring their ledger entries) while preserving operator edits."""
    import time
    from typing import Any
    from worktree_manager import (
        _main_marketplace_guards as mm_guards,
        _promoted_user_settings_rollback as user_rb,
        footprint_migration as migration,
        footprint_migration_receivers as receivers,
        footprint_migration_services as fm_services,
        footprint_migration_state as states,
    )

    # 1. Archive compatibility requires json-query.awk ledger mode alongside installation-context.sh.
    ic_base = Path("plugins/agent-worktrees/scripts/installation-context")
    sh_ok = (b"resolve_standing_main_logical_source\n", False)
    awk_old = (b"# old awk\n", False)
    awk_ok = (b'mode=="ledger" INSTALLATION_CONTEXT_LEDGER_TARGET\n', False)
    assert mm_guards.incompatible_archive_plugins({ic_base}, {ic_base / "installation-context.sh": sh_ok}) == ["agent-worktrees"]
    assert mm_guards.incompatible_archive_plugins({ic_base}, {ic_base / "installation-context.sh": sh_ok, ic_base / "json-query.awk": awk_old}) == ["agent-worktrees"]
    assert mm_guards.incompatible_archive_plugins({ic_base}, {ic_base / "installation-context.sh": sh_ok, ic_base / "json-query.awk": awk_ok}) == []

    # 2. Failed rollback reverts selector to 'new' and restamps untouched profile while preserving operator edit.
    home = tmp_path / "fail-rb-home"
    suite = home / ".copilot-extensions"
    (suite / "main-marketplace" / ".github" / "plugin").mkdir(parents=True)
    (suite / "main-marketplace" / "plugins" / "agent-worktrees").mkdir(parents=True)
    (suite / "main-marketplace" / "plugins" / "agent-worktrees" / "plugin.json").write_text(
        json.dumps({"name": "agent-worktrees", "version": "1.0.0"}), encoding="utf-8",
    )
    (suite / "main-marketplace" / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({"name": "copilot-extensions", "plugins": [{"name": "agent-worktrees", "source": "./plugins/agent-worktrees"}]}),
        encoding="utf-8",
    )
    (suite / "main-marketplace" / ".github" / "release-pipeline-state.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.release-pipeline-state", "version": 1,
            "last_promotion": {"dev_head": "a" * 40, "main_before": "b" * 40, "release_id": "a" * 40, "tag": "promote-dev-" + "a" * 40},
        }),
        encoding="utf-8",
    )
    (suite / "main-marketplace-state.json").write_text(
        json.dumps({"source_repo": "ThomasMichon/copilot-extensions"}), encoding="utf-8",
    )
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    ch_a, ch_b = home / "copilot-a", home / "copilot-b"
    ch_a.mkdir()
    ch_b.mkdir()
    sp_a, sp_b = ch_a / "settings.json", ch_b / "settings.json"
    prior_a = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    prior_b = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    stamped = {"source": {"source": "directory", "path": (suite / "main-marketplace").as_posix()}}
    sp_a.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}), encoding="utf-8")
    sp_b.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}), encoding="utf-8")
    ledger = user_rb.user_ledger_path(suite)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(sp_a): {
                    "settings_path": str(sp_a), "had_prior": True,
                    "prior_value": prior_a, "stamped_value": stamped, "pending": False,
                },
                user_rb._normalize_settings_key(sp_b): {
                    "settings_path": str(sp_b), "had_prior": True,
                    "prior_value": prior_b, "stamped_value": stamped, "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )
    steps = receivers.ReceiverSteps(runner=lambda *_a: 0)
    monkeypatch.setattr(states, "latest_applied", lambda _h: {"migrationId": "mig-prev"})
    monkeypatch.setattr(states, "owed_starts", lambda *_a, **_kw: [])
    monkeypatch.setattr(states, "owed_start_options", lambda *_a, **_kw: {})
    monkeypatch.setattr(fm_services, "read_snapshot", lambda _d: {"commands": []})
    monkeypatch.setattr(fm_services, "snapshot", lambda *_a, **_kw: None)
    monkeypatch.setattr(fm_services, "restore", lambda *_a, **_kw: {"restored": []})
    monkeypatch.setattr(steps, "_registrations", lambda _h: type("_R", (), {"align": lambda self, *_a: ({}, [])})())
    monkeypatch.setattr(steps, "_reconcile_windows_logon", lambda *_a: None)
    monkeypatch.setattr(steps, "_reconcile_named_supervisors", lambda *_a: [])

    def _fail_legacy_handoff(*_a: Any, **_kw: Any) -> dict[str, str]:
        raise RuntimeError("legacy manager failed to start")

    monkeypatch.setattr(steps, "_hand_off", _fail_legacy_handoff)
    ctx_rb = migration.Context(home=home, direction=migration.BACKWARD, state=states.StateMap(), migration_id="mig-rb-fail")
    with pytest.raises(RuntimeError, match="legacy manager failed to start"):
        steps.switch(ctx_rb)
    # Rollback switch had restored both profiles and cleared the ledger.
    assert json.loads(sp_a.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == prior_a
    assert json.loads(sp_b.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == prior_b
    assert not ledger.exists()

    # Operator edits profile B concurrently before migration switches selector back to 'new'.
    op_edit = {"source": {"source": "github", "repo": "CustomOrg/copilot-extensions"}}
    sp_b.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": op_edit}}), encoding="utf-8")

    # Migration switches selector back to 'new' and calls steps.restored().
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    monkeypatch.setattr(steps, "_hand_off", lambda *_a, **_kw: {"status": "ok"})
    restored_res = steps.restored(ctx_rb)
    assert migration.read_selector(home) == "new"
    assert restored_res["userGlobalRestamped"]["status"] == "ok"
    # Profile A is re-stamped and restored to ledger; profile B keeps the operator's edit!
    assert json.loads(sp_a.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == stamped
    assert json.loads(sp_b.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == op_edit
    restored_entries = user_rb._read_ledger_entries_unlocked(suite)
    assert user_rb._normalize_settings_key(sp_a) in restored_entries
    assert user_rb._normalize_settings_key(sp_b) not in restored_entries

    # 3. Shared deadline bounds total sweep time across multiple contended profiles and leaves entries in ledger.
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    sp_b.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}), encoding="utf-8")
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(sp_a): {
                    "settings_path": str(sp_a), "had_prior": True,
                    "prior_value": prior_a, "stamped_value": stamped, "pending": False,
                },
                user_rb._normalize_settings_key(sp_b): {
                    "settings_path": str(sp_b), "had_prior": True,
                    "prior_value": prior_b, "stamped_value": stamped, "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )
    t0 = time.monotonic()
    res_expired = user_rb.rollback_user_global_marketplace_from_ledger(
        home, lock_timeout=5.0, deadline=time.monotonic() - 0.1,
    )
    assert time.monotonic() - t0 < 1.0
    assert res_expired["status"] == "partial"
    assert ledger.is_file()

    # 4. Compensation edge cases:
    #    - undo is recorded before fallible ledger removal
    #    - pending ledger record is written before settings write
    #    - case-variant Copilot-Extensions and explicit null are treated as operator edits
    #    - expired restamp deadline returns status="partial"
    #    - settings.local.json redeclaration blocks stale interrupted-mirror ledger fallback
    undo_partial: list[dict[str, Any]] = []
    real_remove = user_rb._remove_ledger_entry

    def _fail_remove(*_a: Any, **_kw: Any) -> None:
        raise user_rb.UserSettingsRollbackError("Timed out waiting for lock")

    with monkeypatch.context() as scoped:
        scoped.setattr(user_rb, "_remove_ledger_entry", _fail_remove)
        user_rb.rollback_user_global_marketplace_from_ledger(
            home, lock_timeout=5.0, deadline=time.monotonic() + 5.0, undo_records=undo_partial,
        )
    assert len(undo_partial) == 2

    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    ledger.unlink(missing_ok=True)
    # Case-variant key and explicit null for no-prior entry must NOT be overwritten on restamp.
    sp_a.write_text(json.dumps({"extraKnownMarketplaces": {"Copilot-Extensions": prior_a}}), encoding="utf-8")
    sp_b.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": None}}), encoding="utf-8")
    no_prior_undo = [
        {**undo_partial[0], "written_had_prior": False, "written_value": None},
        {**undo_partial[1], "written_had_prior": False, "written_value": None},
    ]
    res_skip_edits = user_rb.reapply_user_marketplace_after_failed_rollback(home, no_prior_undo, timeout=5.0)
    assert all(r["action"] == "preserved_operator_edit" for r in res_skip_edits["results"])
    assert not ledger.exists()

    # Pending ledger record exists BEFORE _write_settings_atomic runs during restamp.
    sp_a.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior_a}}), encoding="utf-8")
    saw_pending_before_write: list[bool] = []
    real_write_settings = user_rb._write_settings_atomic

    def _check_pending_then_write(path: Path, prefix: str, data: dict[str, Any]) -> None:
        if path == sp_a and ledger.is_file():
            ent = user_rb._read_ledger_entries_unlocked(suite).get(user_rb._normalize_settings_key(sp_a))
            saw_pending_before_write.append(bool(ent and ent.get("pending")))
        real_write_settings(path, prefix, data)

    with monkeypatch.context() as scoped:
        scoped.setattr(user_rb, "_write_settings_atomic", _check_pending_then_write)
        res_rs = user_rb.reapply_user_marketplace_after_failed_rollback(home, [undo_partial[0]], timeout=5.0)
    assert res_rs["status"] == "ok" and saw_pending_before_write == [True]

    # Expired restamp deadline returns status="partial" AND retains durable undo file for retry.
    undo_file = user_rb.rollback_undo_path(suite)
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    sp_a.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}), encoding="utf-8")
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                user_rb._normalize_settings_key(sp_a): {
                    "settings_path": str(sp_a), "had_prior": True,
                    "prior_value": prior_a, "stamped_value": stamped, "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )
    user_rb.restore_user_marketplace_for_migration_rollback(home)
    assert undo_file.is_file()
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    res_rs_exp = user_rb.reapply_user_marketplace_after_failed_rollback(home, timeout=0.0)
    assert res_rs_exp["status"] == "partial"
    assert res_rs_exp["results"][0]["action"] == "pending_lock_budget_exhausted"
    assert undo_file.is_file()
    # Retrying once budget/lock is available restamps sp_a, restores ledger, and removes undo file!
    res_rs_retry = user_rb.reapply_user_marketplace_after_failed_rollback(home, timeout=5.0)
    assert res_rs_retry["status"] == "ok"
    assert json.loads(sp_a.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == stamped
    assert user_rb._normalize_settings_key(sp_a) in user_rb._read_ledger_entries_unlocked(suite)
    assert not undo_file.exists()

    # settings.local.json pointing at main-marketplace does NOT reuse a stale settings.json ledger entry.
    from worktree_manager import _installation_context as ic_mod, engine_origin as eo

    (ch_a / "settings.json").write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": op_edit}}), encoding="utf-8")
    (ch_a / "settings.local.json").write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}), encoding="utf-8")
    assert eo._interrupted_main_marketplace_logical_source(
        ic_mod, ch_a, "copilot-extensions", stamped["source"],
        environment={"HOME": str(home), "USERPROFILE": str(home), "COPILOT_HOME": str(ch_a)},
    ) is None
    _ = real_remove


def test_undo_journal_hardening_reapply_cli_migration_scoping_lock_free_rollback_and_shared_refresh_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers review hardening:
    - bare owner/repo.git canonicalization in Manager mirror guard
    - lock-free no-op legacy rollback in Manager
    - malformed extraKnownMarketplaces kept pending on restamp
    - invalid undo record validation without aborting sibling profiles
    - strict read_install_footprint guard on restamp (corrupt selector retained, not treated as 'new')
    - unreadable undo journal returns structured partial without raising in restored()/restore_deferred()
    - migration-scoped undo clearing inside verify(BACKWARD) while maintenance is held
    - Manager CLI --reapply-user-marketplace (--dry-run + live + option rejection)
    - shared monotonic deadline across checkout & profile-only refresh_promoted_overlays."""
    from typing import Any
    from worktree_manager import (
        _main_marketplace_guards as mm_guards,
        _promoted_user_settings_rollback as user_rb,
        _promoted_user_settings_rollback_undo as undo_mod,
        footprint_migration as migration,
        footprint_migration_cli as fm_cli,
        footprint_migration_footprints as fm_fp,
        footprint_migration_receivers as receivers,
        footprint_migration_services as fm_services,
        footprint_migration_state as states,
    )

    # 1. Bare GitHub slug with .git canonicalizes identically to HTTPS/plain slug.
    assert mm_guards.canonical_repo("ThomasMichon/copilot-extensions.git") == "github:thomasmichon/copilot-extensions"
    assert mm_guards.canonical_repo("owner/.git") is None

    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    main_mp = suite / "main-marketplace"
    (main_mp / ".github" / "plugin").mkdir(parents=True)
    (main_mp / "plugins" / "agent-worktrees").mkdir(parents=True)
    (main_mp / "plugins" / "agent-worktrees" / "plugin.json").write_text(
        json.dumps({"name": "agent-worktrees", "version": "1.0.0"}), encoding="utf-8",
    )
    (main_mp / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({"name": "copilot-extensions", "plugins": [{"name": "agent-worktrees", "source": "./plugins/agent-worktrees"}]}),
        encoding="utf-8",
    )
    (main_mp / ".github" / "release-pipeline-state.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.release-pipeline-state", "version": 1,
            "last_promotion": {"dev_head": "a" * 40, "main_before": "b" * 40, "release_id": "a" * 40, "tag": "promote-dev-" + "a" * 40},
        }),
        encoding="utf-8",
    )
    (suite / "main-marketplace-state.json").write_text(
        json.dumps({"source_repo": "ThomasMichon/copilot-extensions"}), encoding="utf-8",
    )
    stamped = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    prior = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    ch_a, ch_b = home / "prof-a", home / "prof-b"
    ch_a.mkdir()
    ch_b.mkdir()
    sp_a, sp_b = ch_a / "settings.json", ch_b / "settings.json"
    key_a = user_rb._normalize_settings_key(sp_a)
    key_b = user_rb._normalize_settings_key(sp_b)
    ledger = user_rb.user_ledger_path(suite)
    undo_file = undo_mod.rollback_undo_path(suite)

    # 2. Manager rollback retires ledger-only entries WITHOUT creating settings.json.lock.
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    sp_a.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "github", "repo": "Example/fork"}}}}), encoding="utf-8")
    sp_b.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                key_a: {"settings_path": str(sp_a), "had_prior": True, "prior_value": prior, "stamped_value": stamped, "pending": False},
                key_b: {"settings_path": str(sp_b), "had_prior": False, "prior_value": None, "stamped_value": stamped, "pending": False},
            },
        }),
        encoding="utf-8",
    )
    rb_noop = user_rb.rollback_user_global_marketplace_from_ledger(home)
    assert rb_noop["status"] == "ok"
    assert {r["action"] for r in rb_noop["results"]} == {"preserved_operator_edit", "retired_absent"}
    assert not (ch_a / "settings.json.lock").exists()
    assert not (ch_b / "settings.json.lock").exists()
    assert not ledger.exists()

    # 3. Malformed extraKnownMarketplaces kept persisted on restamp + invalid undo record reported without stopping sibling.
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    sp_a.write_text(json.dumps({"extraKnownMarketplaces": ["malformed-not-dict"]}), encoding="utf-8")
    sp_b.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior}}), encoding="utf-8")
    valid_rec_a = {
        "key": key_a, "settings_path": str(sp_a), "migration_id": "mig-1",
        "entry": {"settings_path": str(sp_a), "had_prior": True, "prior_value": prior, "stamped_value": stamped, "pending": False},
        "stamped_value": stamped, "written_had_prior": True, "written_value": prior,
    }
    valid_rec_b = {
        "key": key_b, "settings_path": str(sp_b), "migration_id": "mig-1",
        "entry": {"settings_path": str(sp_b), "had_prior": True, "prior_value": prior, "stamped_value": stamped, "pending": False},
        "stamped_value": stamped, "written_had_prior": True, "written_value": prior,
    }
    bad_target = home / "not-settings.txt"
    undo_file.write_text(
        json.dumps({
            "schema": undo_mod.UNDO_LEDGER_SCHEMA, "version": undo_mod.UNDO_LEDGER_VERSION,
            "entries": {
                "bad-key": {"settings_path": str(bad_target)},
                key_a: valid_rec_a,
                key_b: valid_rec_b,
            },
        }),
        encoding="utf-8",
    )
    rs_mixed = undo_mod.reapply_user_marketplace_after_failed_rollback(home)
    assert rs_mixed["status"] == "partial"
    # Sibling B succeeded despite bad-key and malformed A; A and bad-key remain persisted; bad_target never locked!
    assert json.loads(sp_b.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == stamped
    assert not (home / "not-settings.txt.lock").exists()
    assert len(rs_mixed["errors"]) == 2
    remaining_undo = undo_mod._read_undo_entries_unlocked(suite)
    assert key_a in remaining_undo and "bad-key" in remaining_undo and key_b not in remaining_undo

    # 4. Corrupt selector is NOT treated as 'new'; retains undo records without writing settings.json.
    sp_a.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior}}), encoding="utf-8")
    undo_file.write_text(
        json.dumps({
            "schema": undo_mod.UNDO_LEDGER_SCHEMA, "version": undo_mod.UNDO_LEDGER_VERSION,
            "entries": {key_a: valid_rec_a},
        }),
        encoding="utf-8",
    )
    (suite / "install-footprint").write_text("corrupt-selector\n", encoding="utf-8")
    rs_corrupt = undo_mod.reapply_user_marketplace_after_failed_rollback(home)
    assert rs_corrupt["status"] == "partial" and rs_corrupt["errors"]
    assert json.loads(sp_a.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == prior
    assert undo_file.is_file()

    # 5. Manager CLI --reapply-user-marketplace: option rejection, dry-run, legacy refusal, live reapply.
    with pytest.raises(SystemExit) as exc_bad:
        fm_cli.parse_arguments(["migrate", "--reapply-user-marketplace", "--source", "foo"])
    assert exc_bad.value.code == 2
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    refused = fm_cli.inspection(home, fm_cli.parse_arguments(["migrate", "--reapply-user-marketplace"]))
    assert refused is not None and refused["outcome"] == "refused" and fm_cli.exit_code(refused) == 2

    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    preview = fm_cli.inspection(home, fm_cli.parse_arguments(["migrate", "--reapply-user-marketplace", "--dry-run"]))
    assert preview is not None and preview["outcome"] == "preview" and fm_cli.exit_code(preview) == 0
    assert preview["userGlobalRestamped"]["results"][0]["action"] == "would_restamp"
    assert json.loads(sp_a.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == prior

    applied = fm_cli.inspection(home, fm_cli.parse_arguments(["migrate", "--reapply-user-marketplace"]))
    assert applied is not None and applied["outcome"] == "reapplied" and fm_cli.exit_code(applied) == 0
    assert json.loads(sp_a.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == stamped
    assert not undo_file.exists()

    # 6. Unreadable undo journal returns structured partial without raising in restored() / settle_rollback_undo().
    undo_file.write_text("{corrupt-undo-json", encoding="utf-8")
    rs_bad_file, bad_note = undo_mod.settle_rollback_undo(home, side="new", outgoing=True, migration_id="mig-1")
    assert rs_bad_file is not None and rs_bad_file["status"] == "partial" and rs_bad_file["errors"]
    assert bad_note is not None and "--reapply-user-marketplace" in bad_note
    assert undo_file.is_file()

    # 7. verify(BACKWARD) is strictly read-only; deferred cleanup deletes mig-7's undo records
    #    ONLY after mig-7's migration journal is durably 'rolled-back', preserving mig-2's records.
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    undo_file.write_text(
        json.dumps({
            "schema": undo_mod.UNDO_LEDGER_SCHEMA, "version": undo_mod.UNDO_LEDGER_VERSION,
            "entries": {
                key_a: {**valid_rec_a, "migration_id": "mig-7"},
                key_b: {**valid_rec_b, "migration_id": "mig-2"},
            },
        }),
        encoding="utf-8",
    )
    steps = receivers.ReceiverSteps(runner=lambda *_a: 0)
    monkeypatch.setattr(states, "latest_applied", lambda _h: {"migrationId": "mig-prev"})
    monkeypatch.setattr(fm_services, "read_snapshot", lambda _d: {"commands": []})
    monkeypatch.setattr(fm_services, "differences", lambda _h, _r: [])
    ctx_v = migration.Context(home=home, direction=migration.BACKWARD, state=states.StateMap(), migration_id="mig-7")
    assert steps.verify(ctx_v) == []
    after_v = undo_mod._read_undo_entries_unlocked(suite)
    assert key_a in after_v and key_b in after_v
    # Before journal is committed as 'rolled-back' ('switched'), deferred cleanup must NOT clear mig-7.
    states.write_journal(
        home,
        {
            "schema": states.JOURNAL_SCHEMA, "version": 1, "sequence": 1,
            "migrationId": "mig-7", "direction": "new-to-legacy", "state": "switched",
        },
    )
    undo_mod.settle_rollback_undo(home, side="legacy", outgoing=False, migration_id="mig-7")
    after_switched = undo_mod._read_undo_entries_unlocked(suite)
    assert key_a in after_switched and key_b in after_switched
    # Once mig-7's journal is durably 'rolled-back', deferred cleanup removes ONLY mig-7.
    states.write_journal(
        home,
        {
            "schema": states.JOURNAL_SCHEMA, "version": 1, "sequence": 1,
            "migrationId": "mig-7", "direction": "new-to-legacy", "state": "rolled-back",
        },
    )
    undo_mod.settle_rollback_undo(home, side="legacy", outgoing=False, migration_id="mig-7")
    after_rb_commit = undo_mod._read_undo_entries_unlocked(suite)
    assert key_a not in after_rb_commit and key_b in after_rb_commit

    # 8. Shared monotonic deadline across checkout & profile-only refresh_promoted_overlays.
    import time

    fake_launcher = tmp_path / "agent-worktrees.sh"
    fake_launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    calls: list[tuple[list[str], float]] = []
    now = [100.0]

    def _fake_monotonic() -> float:
        return now[0]

    def _fake_run_logged(argv: Any, _env: Any, tout: float, _log: Path) -> int:
        calls.append((list(argv), tout))
        now[0] += 15.0  # first call exhausts the 10s shared budget
        return 0

    monkeypatch.setattr(fm_services, "side_launcher", lambda _h, _a, _s: (fake_launcher, None))
    monkeypatch.setattr(fm_services, "side_environment", lambda env, *_a, **_kw: dict(env))
    monkeypatch.setattr(user_rb, "resolve_pinned_launcher_with_capability", lambda l, **_kw: (l, True))
    monkeypatch.setattr(time, "monotonic", _fake_monotonic)
    monkeypatch.setattr(fm_fp, "run_logged", _fake_run_logged)
    rep = fm_fp.refresh_promoted_overlays(home, "new", tmp_path / "refresh.log", timeout=10.0)
    assert len(calls) == 1
    assert rep["status"] == "deferred"
    assert rep["user_global_marketplace"]["action"] == "deferred_timeout_budget_exhausted"
    note = fm_fp.format_user_marketplace_deferral_note(rep["user_global_marketplace"])
    assert note is not None and "timeout budget exhausted" in note

    # 9. Empty ref recognized in mirror profile guards + profile-check timeout raises MirrorSyncDeferredError.
    sp_a.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "directory", "path": main_mp.as_posix(), "ref": ""}}}}),
        encoding="utf-8",
    )
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                key_a: {"settings_path": str(sp_a), "had_prior": True, "prior_value": prior, "stamped_value": stamped, "pending": False},
            },
        }),
        encoding="utf-8",
    )
    _tok, has_stamped, bound_repos = mm_guards.inspect_bound_profiles(suite, main_mp)
    assert has_stamped is True and bound_repos == {"github:thomasmichon/copilot-extensions"}
    with pytest.raises(mm_guards.MirrorSyncDeferredError, match="Timed out verifying Copilot-bound profiles"):
        mm_guards.inspect_bound_profiles(suite, main_mp, deadline=0.0)

    # 10. Restamp verifies mirror provenance/compatibility and preserves newer settled ledger records.
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    sp_a.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior}}), encoding="utf-8")
    (suite / "main-marketplace-state.json").write_text(json.dumps({"source_repo": "OtherOrg/other-repo"}), encoding="utf-8")
    undo_file.write_text(
        json.dumps({"schema": undo_mod.UNDO_LEDGER_SCHEMA, "version": undo_mod.UNDO_LEDGER_VERSION, "entries": {key_a: valid_rec_a}}),
        encoding="utf-8",
    )
    rs_mismatch = undo_mod.reapply_user_marketplace_after_failed_rollback(home)
    assert rs_mismatch["status"] == "partial" and rs_mismatch["errors"]
    assert json.loads(sp_a.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == prior
    assert undo_file.is_file()

    # Preserve newer settled HTTPS ledger entry when settings.json already carries the directory stamp.
    (suite / "main-marketplace-state.json").write_text(json.dumps({"source_repo": "ThomasMichon/copilot-extensions"}), encoding="utf-8")
    https_prior = {"source": {"source": "git", "url": "https://github.com/ThomasMichon/copilot-extensions.git"}}
    newer_ledger_entry = {"settings_path": str(sp_a), "had_prior": True, "prior_value": https_prior, "stamped_value": stamped, "pending": False, "existed_before": True}
    ledger.write_text(
        json.dumps({"schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION, "entries": {key_a: newer_ledger_entry}}),
        encoding="utf-8",
    )
    sp_a.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}), encoding="utf-8")
    rs_newer = undo_mod.reapply_user_marketplace_after_failed_rollback(home)
    assert rs_newer["status"] == "ok" and rs_newer["results"][0]["action"] == "unchanged"
    assert user_rb._read_ledger_entries_unlocked(suite)[key_a]["prior_value"] == https_prior
    assert not undo_file.exists()

    # 11. Recovery hint launcher command formatting handles spaces on Windows and POSIX.
    spaced_mgr = Path("/tmp/path with spaces/worktree-manager") if os.name != "nt" else Path(r"C:\Program Files\Path With Spaces\worktree-manager.ps1")
    formatted = user_rb.format_launcher_command(spaced_mgr, "footprint migrate --restore-user-marketplace")
    if os.name == "nt":
        assert formatted == f"& '{spaced_mgr}' footprint migrate --restore-user-marketplace"
    else:
        assert formatted == f"'{spaced_mgr}' footprint migrate --restore-user-marketplace"

    # 12. Case-variant marketplace key alongside managed key preserves edit on rollback.
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    sp_a.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped, "Copilot-Extensions": prior}}),
        encoding="utf-8",
    )
    before_cv = sp_a.read_bytes()
    ledger.write_text(
        json.dumps({"schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION, "entries": {key_a: valid_rec_a["entry"]}}),
        encoding="utf-8",
    )
    rb_cv = user_rb.rollback_user_global_marketplace_from_ledger(home)
    assert rb_cv["status"] == "ok" and rb_cv["results"][0]["action"] == "preserved_operator_edit"
    assert sp_a.read_bytes() == before_cv and not ledger.exists()

    # 13. Reapply + dry-run reject explicit extraKnownMarketplaces: null and keep undo record.
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    sp_a.write_text(json.dumps({"extraKnownMarketplaces": None}), encoding="utf-8")
    no_prior_rec = {
        "key": key_a, "settings_path": str(sp_a), "migration_id": "mig-null",
        "entry": {"settings_path": str(sp_a), "had_prior": False, "prior_value": None, "stamped_value": stamped, "pending": False},
        "stamped_value": stamped, "written_had_prior": False, "written_value": None,
    }
    undo_file.write_text(
        json.dumps({"schema": undo_mod.UNDO_LEDGER_SCHEMA, "version": undo_mod.UNDO_LEDGER_VERSION, "entries": {key_a: no_prior_rec}}),
        encoding="utf-8",
    )
    prev_null = undo_mod.preview_user_marketplace_reapply(home)
    assert prev_null["status"] == "partial" and prev_null["errors"]
    rs_null = undo_mod.reapply_user_marketplace_after_failed_rollback(home)
    assert rs_null["status"] == "partial" and rs_null["errors"]
    assert json.loads(sp_a.read_text(encoding="utf-8")) == {"extraKnownMarketplaces": None}
    assert undo_file.is_file()

    # 14. Reapply + dry-run respect conflicting user settings.local.json declaration.
    sp_a.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    (ch_a / "settings.local.json").write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "github", "repo": "Example/fork"}}}}),
        encoding="utf-8",
    )
    prev_local = undo_mod.preview_user_marketplace_reapply(home)
    assert prev_local["status"] == "preview" and prev_local["results"][0]["action"] == "would_preserve_operator_edit"
    rs_local = undo_mod.reapply_user_marketplace_after_failed_rollback(home)
    assert rs_local["status"] == "ok" and rs_local["results"][0]["action"] == "preserved_operator_edit"
    assert json.loads(sp_a.read_text(encoding="utf-8")) == {"theme": "dark"}
    assert not undo_file.exists()
    (ch_a / "settings.local.json").unlink()

    # 15. Compatibility scans run outside settings.json.lock (never holding the lock during scan).
    undo_file.write_text(
        json.dumps({"schema": undo_mod.UNDO_LEDGER_SCHEMA, "version": undo_mod.UNDO_LEDGER_VERSION, "entries": {key_a: no_prior_rec}}),
        encoding="utf-8",
    )
    lock_held_during_scan: list[bool] = []
    in_lock = [False]
    real_lock = user_rb._settings_mutation_lock
    real_verify_mirror = mm_guards.verify_mirror_for_restamp

    from contextlib import contextmanager

    @contextmanager
    def _track_lock(p: Path, *, timeout: float = 5.0) -> Any:
        with real_lock(p, timeout=timeout):
            in_lock[0] = True
            try:
                yield
            finally:
                in_lock[0] = False

    def _track_verify(*a: Any, **kw: Any) -> str | None:
        lock_held_during_scan.append(in_lock[0])
        return real_verify_mirror(*a, **kw)

    with monkeypatch.context() as scoped:
        scoped.setattr(user_rb, "_settings_mutation_lock", _track_lock)
        scoped.setattr(mm_guards, "verify_mirror_for_restamp", _track_verify)
        rs_out = undo_mod.reapply_user_marketplace_after_failed_rollback(home)
    assert rs_out["status"] == "ok" and lock_held_during_scan == [False]

    # 16. Broken mirror (missing plugin dir declared by marketplace.json) refuses restamp and keeps undo record.
    import shutil

    sp_a.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    undo_file.write_text(
        json.dumps({"schema": undo_mod.UNDO_LEDGER_SCHEMA, "version": undo_mod.UNDO_LEDGER_VERSION, "entries": {key_a: no_prior_rec}}),
        encoding="utf-8",
    )
    shutil.rmtree(main_mp / "plugins")
    rs_broken = undo_mod.reapply_user_marketplace_after_failed_rollback(home)
    assert rs_broken["status"] == "partial" and rs_broken["errors"]
    assert json.loads(sp_a.read_text(encoding="utf-8")) == {"theme": "dark"}
    assert undo_file.is_file()
    (main_mp / "plugins" / "agent-worktrees").mkdir(parents=True)
    (main_mp / "plugins" / "agent-worktrees" / "plugin.json").write_text(
        json.dumps({"name": "agent-worktrees", "version": "1.0.0"}), encoding="utf-8",
    )

    # 17. Automatic replay scopes strictly to current migration_id, and --reapply-user-marketplace
    #     + preview ignore undo records owned by completed rollbacks.
    states.write_journal(
        home,
        {
            "schema": states.JOURNAL_SCHEMA, "version": 1, "sequence": 1,
            "migrationId": "mig-completed-rb", "direction": "new-to-legacy", "state": "rolled-back",
        },
    )
    completed_rec = {**no_prior_rec, "migration_id": "mig-completed-rb"}
    undo_file.write_text(
        json.dumps({"schema": undo_mod.UNDO_LEDGER_SCHEMA, "version": undo_mod.UNDO_LEDGER_VERSION, "entries": {key_a: completed_rec}}),
        encoding="utf-8",
    )
    # Automatic replay for a different failed migration ignores mig-completed-rb.
    rs_other_mig = undo_mod.reapply_user_marketplace_after_failed_rollback(home, migration_id="mig-later-fail")
    assert rs_other_mig["status"] == "unchanged" and rs_other_mig["results"] == []
    # Explicit CLI --reapply-user-marketplace and its dry-run preview ignore completed rollbacks.
    prev_done = undo_mod.preview_user_marketplace_reapply(home)
    assert prev_done["status"] == "unchanged" and prev_done["results"] == []
    rs_done = undo_mod.reapply_user_marketplace_after_failed_rollback(home)
    assert rs_done["status"] == "unchanged" and rs_done["results"] == []
    assert json.loads(sp_a.read_text(encoding="utf-8")) == {"theme": "dark"}

    # 18. Interrupted compensation ('switched' journal, selector already reverted to 'new') is NOT filtered out.
    states.write_journal(
        home,
        {
            "schema": states.JOURNAL_SCHEMA, "version": 1, "sequence": 2,
            "migrationId": "mig-interrupted-comp", "direction": "new-to-legacy", "state": "switched",
        },
    )
    interrupted_rec = {**no_prior_rec, "migration_id": "mig-interrupted-comp"}
    undo_file.write_text(
        json.dumps({"schema": undo_mod.UNDO_LEDGER_SCHEMA, "version": undo_mod.UNDO_LEDGER_VERSION, "entries": {key_a: interrupted_rec}}),
        encoding="utf-8",
    )
    prev_int = undo_mod.preview_user_marketplace_reapply(home)
    assert prev_int["status"] == "preview" and prev_int["results"][0]["action"] == "would_restamp"

    # 19. Non-GitHub locator preserves case-sensitive paths; bound profile with unverifiable repo defers mirror sync;
    #     persisted upstream_repo survives pruning of the old managed directory.
    assert mm_guards.canonical_repo("https://git.example.com/Team/RepoA.git") == "https://git.example.com/Team/RepoA"
    assert mm_guards.canonical_repo("https://git.example.com/Team/RepoA") != mm_guards.canonical_repo("https://git.example.com/team/repoa")
    pruned_dir = suite / "promoted-footprint" / "pruned-marketplace"
    sp_a.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}), encoding="utf-8")
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                key_a: {
                    "settings_path": str(sp_a), "had_prior": True,
                    "prior_value": {"source": {"source": "directory", "path": pruned_dir.as_posix()}},
                    "upstream_source": {"source": "directory", "path": pruned_dir.as_posix()},
                    "stamped_value": stamped, "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )
    with pytest.raises(mm_guards.MirrorSyncDeferredError, match="Cannot verify expected repository provenance"):
        mm_guards.inspect_bound_profiles(suite, main_mp)
    # Adding persisted upstream_repo allows mirror guard verification even after old directory is pruned.
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                key_a: {
                    "settings_path": str(sp_a), "had_prior": True,
                    "prior_value": {"source": {"source": "directory", "path": pruned_dir.as_posix()}},
                    "upstream_source": {"source": "directory", "path": pruned_dir.as_posix()},
                    "upstream_repo": "github:thomasmichon/copilot-extensions",
                    "stamped_value": stamped, "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )
    assert mm_guards.inspect_bound_profiles(suite, main_mp)[2] == {"github:thomasmichon/copilot-extensions"}

    # 20. Pending ledger record on legacy rollback always re-reads under settings.json.lock before retiring.
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    sp_a.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                key_a: {
                    "settings_path": str(sp_a), "had_prior": False, "prior_value": None,
                    "stamped_value": stamped, "pending": True, "pending_stamped_value": stamped,
                },
            },
        }),
        encoding="utf-8",
    )
    locked_calls = [0]

    @contextmanager
    def _count_lock(p: Path, *, timeout: float = 5.0) -> Any:
        locked_calls[0] += 1
        with real_lock(p, timeout=timeout):
            yield

    with monkeypatch.context() as scoped:
        scoped.setattr(user_rb, "_settings_mutation_lock", _count_lock)
        rb_pend = user_rb.rollback_user_global_marketplace_from_ledger(home)
    assert rb_pend["status"] == "ok" and locked_calls[0] == 1 and not ledger.exists()

    # 21. In-place reader replacement during restamp reverts stamp and retains undo record.
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    sp_a.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    ic_dir = ch_a / "installed-plugins" / "copilot-extensions" / "agent-bridge" / "scripts" / "installation-context"
    ic_dir.mkdir(parents=True, exist_ok=True)
    sh_p, awk_p = ic_dir / "installation-context.sh", ic_dir / "json-query.awk"
    sh_p.write_text("#!/bin/sh\nresolve_standing_main_logical_source() { :; }\n", encoding="utf-8")
    awk_p.write_text('# mode=="ledger" INSTALLATION_CONTEXT_LEDGER_TARGET\n', encoding="utf-8")
    undo_file.write_text(
        json.dumps({"schema": undo_mod.UNDO_LEDGER_SCHEMA, "version": undo_mod.UNDO_LEDGER_VERSION, "entries": {key_a: interrupted_rec}}),
        encoding="utf-8",
    )
    real_write_at = user_rb._write_settings_atomic
    corrupted_once = [False]

    def _corrupt_awk_during_write(p: Path, pfx: str, data: dict[str, Any]) -> None:
        real_write_at(p, pfx, data)
        if p == sp_a and not corrupted_once[0]:
            corrupted_once[0] = True
            awk_p.write_text("# downgraded awk without ledger mode\n", encoding="utf-8")

    with monkeypatch.context() as scoped:
        scoped.setattr(user_rb, "_write_settings_atomic", _corrupt_awk_during_write)
        rs_race = undo_mod.reapply_user_marketplace_after_failed_rollback(home)
    assert rs_race["status"] == "partial" and rs_race["errors"]
    assert json.loads(sp_a.read_text(encoding="utf-8")) == {"theme": "dark"}
    assert undo_file.is_file()
    awk_p.write_text('# mode=="ledger" INSTALLATION_CONTEXT_LEDGER_TARGET\n', encoding="utf-8")

    # 22. Rollback removes migration-created settings.json (recording removed_file=True) and reapply recreates it.
    fresh_ch = home / "prof-fresh"
    fresh_ch.mkdir()
    fresh_sp = fresh_ch / "settings.json"
    fresh_key = user_rb._normalize_settings_key(fresh_sp)
    fresh_sp.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}), encoding="utf-8")
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                fresh_key: {
                    "settings_path": str(fresh_sp), "had_prior": False, "prior_value": None,
                    "stamped_value": stamped, "pending": False, "existed_before": False, "had_mps_key_before": False,
                },
            },
        }),
        encoding="utf-8",
    )
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    rb_fresh = user_rb.restore_user_marketplace_for_migration_rollback(home, migration_id="mig-fresh")
    assert rb_fresh is not None and rb_fresh["status"] == "ok" and not fresh_sp.exists()
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    prev_fresh = undo_mod.preview_user_marketplace_reapply(home)
    assert any(r["action"] == "would_restamp" and r["settings_path"] == str(fresh_sp) for r in prev_fresh["results"])
    rs_fresh = undo_mod.reapply_user_marketplace_after_failed_rollback(home, migration_id="mig-fresh")
    assert rs_fresh["status"] == "ok" and fresh_sp.is_file()
    assert json.loads(fresh_sp.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == stamped

    # 23. Ledger-only settlement on a valid already-stamped profile never creates settings.json.lock;
    #     validation failure on a still-owned already-stamped profile REVERTS the stamp and retains undo;
    #     post-write scan timeout after cache change reverts the unverified stamp and retains undo.
    (fresh_ch / "settings.json.lock").unlink(missing_ok=True)
    noop_undo = {
        "key": fresh_key, "settings_path": str(fresh_sp), "migration_id": "mig-noop",
        "entry": {"settings_path": str(fresh_sp), "had_prior": False, "prior_value": None, "stamped_value": stamped, "pending": False, "existed_before": False, "had_mps_key_before": False},
        "stamped_value": stamped, "written_had_prior": False, "written_value": None, "removed_file": True,
    }
    undo_file.write_text(
        json.dumps({"schema": undo_mod.UNDO_LEDGER_SCHEMA, "version": undo_mod.UNDO_LEDGER_VERSION, "entries": {fresh_key: noop_undo}}),
        encoding="utf-8",
    )
    # Valid provenance -> ledger-only settlement succeeds WITHOUT creating settings.json.lock!
    (suite / "main-marketplace-state.json").write_text(json.dumps({"source_repo": "ThomasMichon/copilot-extensions"}), encoding="utf-8")
    rs_owned_ok = undo_mod.reapply_user_marketplace_after_failed_rollback(home, migration_id="mig-noop")
    assert rs_owned_ok["status"] == "ok" and not (fresh_ch / "settings.json.lock").exists()
    assert not undo_file.exists()

    # Invalid mirror provenance on a still-owned already-stamped profile -> REVERTS stamp & owned ledger, retains undo!
    undo_file.write_text(
        json.dumps({"schema": undo_mod.UNDO_LEDGER_SCHEMA, "version": undo_mod.UNDO_LEDGER_VERSION, "entries": {fresh_key: noop_undo}}),
        encoding="utf-8",
    )
    (suite / "main-marketplace-state.json").write_text(json.dumps({"source_repo": "OtherOrg/wrong"}), encoding="utf-8")
    rs_owned_bad = undo_mod.reapply_user_marketplace_after_failed_rollback(home, migration_id="mig-noop")
    assert rs_owned_bad["status"] == "partial" and rs_owned_bad["errors"] and undo_file.is_file()
    assert not fresh_sp.exists()
    assert fresh_key not in (user_rb._read_ledger_entries_unlocked(suite) if ledger.exists() else {})
    # Restore valid provenance -> retry cleanly restamps and clears undo!
    (suite / "main-marketplace-state.json").write_text(json.dumps({"source_repo": "ThomasMichon/copilot-extensions"}), encoding="utf-8")
    rs_owned_retry = undo_mod.reapply_user_marketplace_after_failed_rollback(home, migration_id="mig-noop")
    assert rs_owned_retry["status"] == "ok" and fresh_sp.is_file() and not undo_file.exists()

    # Post-write scan timeout after cache change during restamp MUST revert the unverified stamp and retain undo.
    sp_a.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    undo_file.write_text(
        json.dumps({"schema": undo_mod.UNDO_LEDGER_SCHEMA, "version": undo_mod.UNDO_LEDGER_VERSION, "entries": {key_a: interrupted_rec}}),
        encoding="utf-8",
    )
    scan_calls = [0]
    real_verify_cache = mm_guards.verify_profile_cache_for_restamp

    def _timeout_post_scan(ch: Path, *, deadline: float | None = None) -> str | None:
        scan_calls[0] += 1
        if scan_calls[0] == 1:
            return real_verify_cache(ch, deadline=deadline)
        raise user_rb.UserSettingsRollbackError(f"Timed out waiting for plugin compatibility scan: {ch}")

    mutated_once = [False]

    def _bump_cache_during_write(p: Path, pfx: str, data: dict[str, Any]) -> None:
        real_write_at(p, pfx, data)
        if p == sp_a and not mutated_once[0]:
            mutated_once[0] = True
            awk_p.write_text('# mode=="ledger" INSTALLATION_CONTEXT_LEDGER_TARGET # changed\n', encoding="utf-8")

    with monkeypatch.context() as scoped:
        scoped.setattr(user_rb, "_write_settings_atomic", _bump_cache_during_write)
        scoped.setattr(mm_guards, "verify_profile_cache_for_restamp", _timeout_post_scan)
        rs_post_to = undo_mod.reapply_user_marketplace_after_failed_rollback(home, migration_id="mig-interrupted-comp")
    assert rs_post_to["status"] == "partial" and rs_post_to["errors"]
    assert "Timed out waiting for" in rs_post_to["errors"][0]["error"]
    assert json.loads(sp_a.read_text(encoding="utf-8")) == {"theme": "dark"}
    assert key_a not in (user_rb._read_ledger_entries_unlocked(suite) if ledger.exists() else {})
    assert undo_file.is_file()

    # 24. settle_rollback_undo uses migration maintenance serialization (defers when maintenance is active).
    undo_file.write_text(
        json.dumps({"schema": undo_mod.UNDO_LEDGER_SCHEMA, "version": undo_mod.UNDO_LEDGER_VERSION, "entries": {key_a: interrupted_rec}}),
        encoding="utf-8",
    )
    maint = migration.Maintenance(home, "other-session", "concurrent rollback")
    maint.enter(60)
    try:
        rs_maint, maint_note = undo_mod.settle_rollback_undo(home, side="new", outgoing=True, migration_id="mig-interrupted-comp")
        assert rs_maint is not None and rs_maint["status"] == "maintenance_active"
        assert maint_note is not None and "--reapply-user-marketplace" in maint_note
    finally:
        maint.release()

    # 25. Interrupted rollback after setting pending_delete=True and unlinking settings.json settles on retry.
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    fresh_sp.unlink(missing_ok=True)
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                fresh_key: {
                    "settings_path": str(fresh_sp), "had_prior": False, "prior_value": None,
                    "stamped_value": stamped, "pending": False, "existed_before": False,
                    "had_mps_key_before": False, "pending_delete": True,
                },
            },
        }),
        encoding="utf-8",
    )
    prev_pdel = user_rb.preview_user_global_marketplace_rollback(home)
    assert prev_pdel["status"] == "preview" and prev_pdel["results"][0]["action"] == "would_retire"
    rb_pdel = user_rb.rollback_user_global_marketplace_from_ledger(home)
    assert rb_pdel["status"] == "ok" and rb_pdel["results"][0]["action"] == "retired" and not ledger.exists()

    # 26. Mirror freshness canonicalizes SSH and HTTPS URLs for the same GitHub repository.
    from worktree_manager import engine_origin as eo, main_marketplace as mm_mod

    assert mm_mod._same_mirror_source_repo(
        "https://github.com/ThomasMichon/copilot-extensions.git",
        "git@github.com:ThomasMichon/copilot-extensions.git",
    ) is True
    assert mm_mod._same_mirror_source_repo(
        "ssh://git@github.com/ThomasMichon/copilot-extensions",
        "ThomasMichon/copilot-extensions",
    ) is True

    # 27. Mirror recovery rejects symlinks/junctions in declared settings.json path even when mirror is missing.
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    alias_root = tmp_path / "suite-alias"
    alias_linked = False
    try:
        alias_root.symlink_to(suite, target_is_directory=True)
        alias_linked = True
    except OSError:
        if os.name == "nt":
            alias_linked = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(alias_root), str(suite)],
                capture_output=True, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).returncode == 0
    if alias_linked:
        aliased_mp = alias_root / "main-marketplace"
        assert eo._standing_main_target(
            ch_a, "copilot-extensions", {"source": "directory", "path": aliased_mp.as_posix()},
            environment={"HOME": str(home), "USERPROFILE": str(home)}, allow_missing=True,
        ) is None

    # 28. Pending first-stamp with missing settings.json acquires settings.json.lock before returning pending.
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    fresh_sp.unlink(missing_ok=True)
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION,
            "entries": {
                fresh_key: {
                    "settings_path": str(fresh_sp), "had_prior": False, "prior_value": None,
                    "stamped_value": stamped, "pending": True, "pending_stamped_value": stamped,
                    "existed_before": False, "had_mps_key_before": False,
                },
            },
        }),
        encoding="utf-8",
    )
    locked_missing = [0]

    @contextmanager
    def _count_missing_lock(p: Path, *, timeout: float = 5.0) -> Any:
        locked_missing[0] += 1
        with real_lock(p, timeout=timeout):
            yield

    with monkeypatch.context() as scoped:
        scoped.setattr(user_rb, "_settings_mutation_lock", _count_missing_lock)
        rb_pmiss = user_rb.rollback_user_global_marketplace_from_ledger(home)
    assert rb_pmiss["status"] == "partial" and locked_missing[0] == 1 and ledger.is_file()

    # 29. Unchanged profile (operator already restored prior source before rollback) gets NO undo record.
    undo_file.unlink(missing_ok=True)
    sp_a.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": prior}}), encoding="utf-8")
    ledger.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION,
            "entries": {key_a: valid_rec_a["entry"]},
        }),
        encoding="utf-8",
    )
    rb_already_op = user_rb.restore_user_marketplace_for_migration_rollback(home, migration_id="mig-op-unchanged")
    assert rb_already_op is not None and rb_already_op["status"] == "ok"
    assert not undo_file.exists()

    # 30. Corrupt migration journal fails closed in --reapply-user-marketplace and dry-run preview without touching settings.
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    undo_file.write_text(
        json.dumps({"schema": undo_mod.UNDO_LEDGER_SCHEMA, "version": undo_mod.UNDO_LEDGER_VERSION, "entries": {key_a: interrupted_rec}}),
        encoding="utf-8",
    )
    corrupt_jdir = states.migration_dir(home, "mig-corrupt-journal")
    corrupt_jdir.mkdir(parents=True, exist_ok=True)
    (corrupt_jdir / "journal.json").write_text("{corrupt-journal-json", encoding="utf-8")
    sp_a.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    prev_cj = undo_mod.preview_user_marketplace_reapply(home)
    assert prev_cj["status"] == "partial" and prev_cj["errors"]
    rs_cj = undo_mod.reapply_user_marketplace_after_failed_rollback(home)
    assert rs_cj["status"] == "partial" and rs_cj["errors"]
    assert json.loads(sp_a.read_text(encoding="utf-8")) == {"theme": "dark"}
    assert undo_file.is_file()
    shutil.rmtree(corrupt_jdir)

    # 31. Interrupted pending first-stamp before settings.json creation settles via profile_dir_id
    #     across Manager rollback, Manager preview, and agent-worktrees rollback when the mounted
    #     directory is unchanged, and keeps pending_unavailable_settings when remounted/replaced.
    from agent_worktrees import _promoted_user_settings as aw_user

    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    int_ch = home / "prof-interrupted-first"
    int_ch.mkdir()
    int_sp = int_ch / "settings.json"
    int_key = user_rb._normalize_settings_key(int_sp)
    int_st = int_ch.lstat()
    if int_st.st_ino != 0:
        same_dir_entry = {
            "settings_path": str(int_sp), "had_prior": False, "prior_value": None,
            "stamped_value": stamped, "pending": True, "pending_stamped_value": stamped,
            "existed_before": False, "had_mps_key_before": False,
            "profile_dir_id": [int(int_st.st_dev), int(int_st.st_ino)],
        }
        ledger.write_text(
            json.dumps({"schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION, "entries": {int_key: same_dir_entry}}),
            encoding="utf-8",
        )
        # Manager preview agrees: unchanged (status 'preview', does NOT create settings.json).
        prev_same = user_rb.preview_user_global_marketplace_rollback(home)
        assert prev_same["status"] == "preview" and prev_same["results"][0]["action"] == "unchanged"
        assert not int_sp.exists()
        # Manager rollback settles as unchanged without creating settings.json and clears ledger.
        rb_same = user_rb.rollback_user_global_marketplace_from_ledger(home)
        assert rb_same["status"] == "ok" and rb_same["results"][0]["action"] == "unchanged"
        assert not int_sp.exists() and not ledger.exists()
        # agent-worktrees rollback agrees: unchanged without creating settings.json and clears ledger.
        ledger.write_text(
            json.dumps({"schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION, "entries": {int_key: same_dir_entry}}),
            encoding="utf-8",
        )
        aw_same = aw_user.sync_user_global_marketplace(None, suite_root=suite, copilot_home=int_ch, env={})
        assert aw_same["action"] == "unchanged" and not int_sp.exists() and not ledger.exists()

        # Simulate remounted/replaced profile directory (different st_dev/st_ino): ALL THREE retain pending_unavailable_settings!
        mismatched_entry = {**same_dir_entry, "profile_dir_id": [int(int_st.st_dev), int(int_st.st_ino) + 999999]}
        ledger.write_text(
            json.dumps({"schema": user_rb.USER_LEDGER_SCHEMA, "version": user_rb.USER_LEDGER_VERSION, "entries": {int_key: mismatched_entry}}),
            encoding="utf-8",
        )
        prev_diff = user_rb.preview_user_global_marketplace_rollback(home)
        assert prev_diff["status"] == "partial" and prev_diff["results"][0]["action"] == "pending_unavailable_settings"
        rb_diff = user_rb.rollback_user_global_marketplace_from_ledger(home)
        assert rb_diff["status"] == "partial" and rb_diff["results"][0]["action"] == "pending_unavailable_settings" and ledger.is_file()
        aw_diff = aw_user.sync_user_global_marketplace(None, suite_root=suite, copilot_home=int_ch, env={})
        assert aw_diff["action"] == "pending_unavailable_settings" and ledger.is_file()


def test_deferred_mirror_publication_disables_promoted_footprint_on_engine_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When main-marketplace sync is deferred while an interruption marker remains,
    prepare_suite() sets mirror_publication_deferred=True and update_orchestration passes
    COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE=1 to the engine invocation."""
    from contextlib import nullcontext
    from typing import Any
    from worktree_manager import (
        engine_client,
        manager_update_check,
        promoted_footprint as pf_mod,
        runtime_source_update as rsu,
        self_install,
        update_orchestration as uo,
    )

    repo, (c1, t1), _ = _make_promoted_repo(tmp_path)
    resolved = ResolvedSource(RuntimeSource("main", repo="https://github.com/OtherOrg/copilot-extensions.git"), repo, c1, t1, c1, c1)
    suite = tmp_path / "suite"
    (suite / "main-marketplace").mkdir(parents=True)
    (suite / "main-marketplace" / main_marketplace.IN_PROGRESS_MARKER_NAME).write_text("{}", encoding="utf-8")

    # 1. prepare_suite sets mirror_publication_deferred=True when sync_main_marketplace raises MirrorSyncDeferredError.
    monkeypatch.setattr(rsu, "effective_selection", lambda _s: resolved.selection)
    monkeypatch.setattr(rsu, "configured_source", lambda: resolved.selection)
    monkeypatch.setattr(rsu, "_on_profile_new_footprint", lambda: True)
    monkeypatch.setattr(rsu, "_preparer", lambda: tmp_path / "preparer")
    monkeypatch.setattr(rsu, "default_root", lambda: suite / "apps" / "worktree-manager")
    monkeypatch.setattr(rsu, "resolve_leased_promoted_override", lambda *_a, **_kw: nullcontext(None))
    monkeypatch.setattr(rsu, "_acquire_with_heartbeat", lambda *_a, **_kw: nullcontext(resolved))
    monkeypatch.setattr(rsu, "_targets", lambda *_a, **_kw: ["agent-worktrees"])
    monkeypatch.setattr(rsu, "_active_source_targets", lambda *_a, **_kw: ["agent-worktrees"])
    monkeypatch.setattr(rsu, "_profiles_and_extras", lambda *_a, **_kw: ({"agent-worktrees": {}}, {}))
    monkeypatch.setattr(rsu, "prepare_applications", lambda *_a, **_kw: {"agent-worktrees": tmp_path / "snap"})
    monkeypatch.setattr(engine_client, "engine_base_command", lambda: ["agent-worktrees"])
    monkeypatch.setattr(engine_client, "installed_engine_command", lambda _env: ["agent-worktrees"])
    monkeypatch.setattr(engine_client, "run_json", lambda *_a, **_kw: {"plugins": [{"name": "agent-worktrees"}]})
    monkeypatch.setattr(
        main_marketplace,
        "sync_main_marketplace",
        lambda *_a, **_kw: (_ for _ in ()).throw(main_marketplace.MirrorSyncDeferredError("mismatched repository")),
    )
    prepared = rsu.prepare_suite(None, [], environment={"HOME": str(tmp_path)})
    assert prepared.payload_marketplace is None
    assert prepared.mirror_publication_deferred is True

    # 2. update_orchestration.run_update_steps passes COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE=1 to the engine handoff.
    captured_envs: list[dict[str, str] | None] = []

    class _FakeRun:
        def child_environment(self, env: dict[str, str] | None) -> dict[str, str]:
            return dict(env or {})
        def self_update_phase(self) -> Any:
            return nullcontext(None)
        def say(self, *_a: Any, **_kw: Any) -> None:
            pass
        def record_self_update(self, *_a: Any, **_kw: Any) -> None:
            pass
        def record_engine_error(self, *_a: Any, **_kw: Any) -> None:
            pass
        def record_engine_exit(self, *_a: Any, **_kw: Any) -> None:
            pass

    monkeypatch.setattr(uo, "preflight_runtime_source", lambda *_a, **_kw: True)
    monkeypatch.setattr(uo, "_run_pinned_self_update", lambda *_a, **_kw: self_install.SelfUpdateResult(action="already-current", version="1.0.0"))
    monkeypatch.setattr(rsu, "prepare_suite", lambda *_a, **_kw: prepared)
    monkeypatch.setattr(manager_update_check, "invalidate", lambda: None)

    def _fake_run_passthrough(_project: Any, _argv: Any, **options: Any) -> int:
        captured_envs.append(options.get("environment"))
        return 0

    monkeypatch.setattr(engine_client, "run_engine_passthrough", _fake_run_passthrough)
    monkeypatch.setattr(uo, "reconcile_post_update", lambda *_a, **_kw: None)
    rc = uo.run_update_steps(
        [],
        _FakeRun(),  # type: ignore[arg-type]
        version="1.0.0",
        environment={"HOME": str(tmp_path)},
    )
    assert rc == 0
    assert len(captured_envs) == 1 and captured_envs[0] is not None
    assert captured_envs[0].get(pf_mod.OVERRIDE_DISABLE_ENV) == "1"
    assert "COPILOT_EXTENSIONS_STANDING_MAIN_HANDOFF" not in captured_envs[0]


def test_rollback_reloads_cached_map_together_and_cas_removes_only_settled_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reloading the ledger during profile A must refresh cached_entries alongside ledger_tok
    so profile B uses its updated entry, and final removal must preserve newer records via CAS."""
    import contextlib
    from typing import Any
    from worktree_manager import _promoted_user_settings_rollback as rb

    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")

    prof_a = home / "prof-a" / ".copilot"
    prof_b = home / "prof-b" / ".copilot"
    prof_a.mkdir(parents=True)
    prof_b.mkdir(parents=True)
    sp_a, sp_b = prof_a / "settings.json", prof_b / "settings.json"
    stamp_old = {"source": {"source": "directory", "path": (suite / "main-marketplace").as_posix()}}
    stamp_new = {"source": {"source": "directory", "path": (suite / "main-marketplace-v2").as_posix()}}
    prior_a = {"source": {"source": "github", "repo": "OrgA/copilot-extensions"}}
    prior_b_old = {"source": {"source": "github", "repo": "OrgBOld/copilot-extensions"}}
    prior_b_new = {"source": {"source": "github", "repo": "OrgBNew/copilot-extensions"}}
    sp_a.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamp_old}}) + "\n", encoding="utf-8")
    sp_b.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamp_new}}) + "\n", encoding="utf-8")

    key_a = rb._normalize_settings_key(sp_a)
    key_b = rb._normalize_settings_key(sp_b)
    ledger = rb.user_ledger_path(suite)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    entry_a = {"settings_path": str(sp_a), "had_prior": True, "prior_value": prior_a, "stamped_value": stamp_old, "pending": False}
    entry_b_old = {"settings_path": str(sp_b), "had_prior": True, "prior_value": prior_b_old, "stamped_value": stamp_old, "pending": False}
    entry_b_new = {"settings_path": str(sp_b), "had_prior": True, "prior_value": prior_b_new, "stamped_value": stamp_new, "pending": False}
    entry_a_newer = {**entry_a, "stamped_value": stamp_new}
    ledger.write_text(
        json.dumps({"schema": rb.USER_LEDGER_SCHEMA, "version": 1, "entries": {key_a: entry_a, key_b: entry_b_old}}, indent=2) + "\n",
        encoding="utf-8",
    )

    real_lock = rb._settings_mutation_lock
    mutated = {"b": False, "a_after": False}

    @contextlib.contextmanager
    def _racing_lock(path: Path, *, timeout: float = 5.0) -> Any:
        if path == sp_a and not mutated["b"]:
            # Update ledger before profile A checks cur_tok -> forces reload on profile A.
            mutated["b"] = True
            ledger.write_text(
                json.dumps({"schema": rb.USER_LEDGER_SCHEMA, "version": 1, "entries": {key_a: entry_a, key_b: entry_b_new}}, indent=2) + "\n",
                encoding="utf-8",
            )
        with real_lock(path, timeout=timeout):
            yield
        if path == sp_a and not mutated["a_after"]:
            # After profile A releases its settings lock, a newer stamp writes a newer record for A.
            mutated["a_after"] = True
            cur = json.loads(ledger.read_text(encoding="utf-8"))
            cur["entries"][key_a] = entry_a_newer
            ledger.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")

    monkeypatch.setattr(rb, "_settings_mutation_lock", _racing_lock)
    out = rb.rollback_user_global_marketplace_from_ledger(home)
    assert out["status"] == "ok", out
    # Profile B MUST restore prior_b_new (from the reloaded map), NOT stale prior_b_old.
    assert json.loads(sp_b.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == prior_b_new
    # CAS removal MUST preserve entry_a_newer while removing settled key_b.
    remaining = json.loads(ledger.read_text(encoding="utf-8"))["entries"]
    assert key_b not in remaining
    assert remaining[key_a]["stamped_value"] == stamp_new


def test_engine_origin_rejects_duplicate_keys_in_user_settings(tmp_path: Path) -> None:
    """engine_origin must reject duplicate keys in settings.json/settings.local.json before
    using ledger provenance."""
    from worktree_manager import engine_origin as eo

    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    copilot = home / ".copilot"
    copilot.mkdir(parents=True)
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    mp = suite / "main-marketplace"
    mp.mkdir(parents=True)
    (mp / ".local-promotion-in-progress.json").write_text("{}", encoding="utf-8")
    desc = {"source": "directory", "path": mp.as_posix()}

    dup_json = (
        '{"extraKnownMarketplaces": {"copilot-extensions": '
        f'{json.dumps({"source": desc})}, "copilot-extensions": {json.dumps({"source": desc})}}}}}\n'
    ).replace("}}}}", "}}}")
    (copilot / "settings.json").write_text(dup_json, encoding="utf-8")

    with pytest.raises(ValueError, match="(?i)duplicate"):
        eo._registrations(copilot)

    assert (
        eo._interrupted_main_marketplace_logical_source(
            object(), copilot, "copilot-extensions", desc, environment={"HOME": str(home), "USERPROFILE": str(home)},
        )
        is None
    )


def test_incompatible_cache_cleanup_persists_pending_delete_before_unlink_and_settles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both _revert_incompatible_stamp and _revert_restamp_for_incompatible_cache must persist
    pending_delete before unlinking a newly created settings.json, and retries/rollback must
    settle that marker without losing any prior record."""
    from typing import Any
    from agent_worktrees import _promoted_user_settings as pus
    from agent_worktrees import checkout_durability
    from worktree_manager import _promoted_user_settings_rollback as rb
    from worktree_manager import _promoted_user_settings_rollback_undo as rbu

    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    copilot = home / ".copilot"
    copilot.mkdir(parents=True)
    suite.mkdir(parents=True)
    sp = copilot / "settings.json"
    mp = suite / "main-marketplace"
    desired = {"source": {"source": "directory", "path": mp.as_posix()}}

    # Part A: _revert_incompatible_stamp crashes after unlink, with a prior_entry present.
    sp.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": desired}}) + "\n", encoding="utf-8")
    prior_rec = pus._ledger_rec(
        sp, True, {"source": {"source": "github", "repo": "ExampleOrg/copilot-extensions"}}, desired,
        existed_before=True, had_mps_key_before=True,
    )
    stamped_rec = pus._ledger_rec(sp, False, None, desired, existed_before=False, had_mps_key_before=False)
    pus._update_user_ledger_entry(suite, sp, stamped_rec, lock_timeout=5.0)

    def _boom_dir(_p: Path) -> None:
        raise RuntimeError("crash after unlink")

    monkeypatch.setattr(checkout_durability, "directory", _boom_dir)
    with pytest.raises(RuntimeError, match="crash after unlink"):
        pus._revert_incompatible_stamp(
            suite, sp, desired=desired, had_prior=False, prior_value=None,
            had_mps_key_before=False, existed_before=False, prior_entry=prior_rec, lock_timeout=5.0,
        )
    assert not sp.exists()
    mid_entry = pus._read_user_ledger_entry(suite, sp, lock_timeout=5.0)
    assert mid_entry is not None
    assert mid_entry.get("pending_delete") is True
    assert mid_entry.get("restore_entry") == prior_rec

    # Legacy rollback settles pending_delete by restoring prior_rec (never losing it).
    monkeypatch.undo()
    (suite / "install-footprint").write_text("legacy\n", encoding="utf-8")
    rb_res = rb.rollback_user_global_marketplace_from_ledger(home)
    assert rb_res["results"][0]["action"] == "pending_unavailable_settings"
    after_entry = rb._read_ledger_entries_unlocked(suite)[rb._normalize_settings_key(sp)]
    assert after_entry == prior_rec

    # Without prior_entry, legacy rollback retires pending_delete cleanly as "retired".
    pus._update_user_ledger_entry(suite, sp, {**stamped_rec, "pending_delete": True}, lock_timeout=5.0)
    rb_clean = rb.rollback_user_global_marketplace_from_ledger(home)
    assert rb_clean["status"] == "ok"
    assert rb_clean["results"][0]["action"] == "retired"
    assert not rb.user_ledger_path(suite).exists()

    # Part B: _revert_restamp_for_incompatible_cache persists pending_delete before unlink,
    # and restamp retry recognizes pending_delete both when sp exists and when sp is absent.
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    norm_key = rb._normalize_settings_key(sp)
    rec: dict[str, Any] = {
        "key": norm_key, "settings_path": str(sp), "entry": stamped_rec,
        "written_had_prior": False, "written_value": None, "stamped_value": desired, "removed_file": True,
    }
    sp.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": desired}}) + "\n", encoding="utf-8")
    pus._update_user_ledger_entry(suite, sp, stamped_rec, lock_timeout=5.0)
    monkeypatch.setattr(rb, "_fsync_directory", _boom_dir)
    with pytest.raises(RuntimeError, match="crash after unlink"):
        rbu._revert_restamp_for_incompatible_cache(
            suite, sp, norm_key, rec, had_mps_key_before=False, lock_timeout=5.0,
        )
    assert not sp.exists()
    live_after_crash = rb._read_ledger_entries_unlocked(suite).get(norm_key)
    assert live_after_crash is not None and live_after_crash.get("pending_delete") is True
    monkeypatch.undo()

    # Restamp retry recognizes pending_delete as still owned (NOT a newer stamp) and clears it when sp is absent.
    rbu._settle_absent_restamp_pending_delete(suite, sp, norm_key, rec, lock_timeout=5.0)
    assert not rb.user_ledger_path(suite).exists()
    pending_ent = {**stamped_rec, "pending": True, "pending_stamped_value": desired}
    assert rbu._is_owned_restamp_ledger({**stamped_rec, "pending_delete": True}, rec, pending_ent)
    assert rbu._is_owned_restamp_ledger({**pending_ent, "pending_delete": True}, rec, pending_ent)


def test_read_settings_bounded_uses_nonblocking_shared_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both _promoted_user_settings and _promoted_user_settings_rollback must pass
    nonblocking=True to open_binary_shared when reading settings.json."""
    from typing import Any
    from agent_worktrees import _promoted_user_settings as pus
    from plugin_activation.state import open_binary_shared as real_open
    from worktree_manager import _promoted_user_settings_rollback as rb

    sp = tmp_path / "settings.json"
    sp.write_text('{"theme": "dark"}\n', encoding="utf-8")
    seen: list[tuple[str, bool]] = []

    def _spy(tag: str) -> Any:
        def _wrapped(path: Path, *, nonblocking: bool = False) -> Any:
            seen.append((tag, nonblocking))
            return real_open(path, nonblocking=nonblocking)
        return _wrapped

    monkeypatch.setattr(rb, "open_binary_shared", _spy("rb"))
    monkeypatch.setattr(pus, "open_binary_shared", _spy("pus"))
    assert rb._read_settings_bounded(sp)[1] == {"theme": "dark"}
    assert pus._read_settings_bounded(sp)[1] == {"theme": "dark"}
    assert seen == [("rb", True), ("pus", True)]


def test_reapply_preserves_operator_selected_main_marketplace_without_live_ledger(
    tmp_path: Path,
) -> None:
    """If an operator manually selects main-marketplace after rollback removed the ledger entry,
    both dry-run preview and live reapply treat it as a preserved operator edit (never claiming
    or reverting it even if validation fails)."""
    from typing import Any
    from worktree_manager import _promoted_user_settings_rollback as rb
    from worktree_manager import _promoted_user_settings_rollback_undo as rbu

    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    copilot = home / ".copilot"
    copilot.mkdir(parents=True)
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    mp = suite / "main-marketplace"
    # Intentionally omit valid mirror contents so validation would fail if reapply claimed ownership.
    stamped = {"source": {"source": "directory", "path": mp.as_posix()}}
    sp = copilot / "settings.json"
    sp.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}) + "\n", encoding="utf-8")

    norm_key = rb._normalize_settings_key(sp)
    rec: dict[str, Any] = {
        "key": norm_key,
        "settings_path": str(sp),
        "entry": {
            "settings_path": str(sp), "had_prior": True,
            "prior_value": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}},
            "stamped_value": stamped, "pending": False, "existed_before": True, "had_mps_key_before": True,
        },
        "written_had_prior": True,
        "written_value": {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}},
        "stamped_value": stamped,
        "removed_file": False,
        "migration_id": "mig-op-choice",
    }
    rbu.persist_rollback_undo_record(suite, norm_key, rec)
    assert not rb.user_ledger_path(suite).exists()

    prev = rbu.preview_user_marketplace_reapply(home)
    assert prev["errors"] == []
    assert prev["results"] == [{"action": "would_preserve_operator_edit", "settings_path": str(sp), "changed": False}]

    res = rbu.reapply_user_marketplace_after_failed_rollback(home, migration_id="mig-op-choice")
    assert res["status"] == "ok", res
    assert res["errors"] == []
    assert res["results"] == [{"action": "preserved_operator_edit", "settings_path": str(sp), "changed": False}]
    assert json.loads(sp.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == stamped
    assert not rb.user_ledger_path(suite).exists()


def test_incremental_mirror_sync_rejects_deletion_of_json_query_awk_for_stamped_profile(
    tmp_path: Path,
) -> None:
    """A deletion-only incremental update that removes json-query.awk while keeping
    installation-context.sh must trigger full-archive validation and defer for stamped profiles."""
    from worktree_manager import _promoted_user_settings_rollback as user_rb

    repo, _, (c2, _) = _make_promoted_repo(tmp_path)

    def _bump_pipeline_state(main_before: str, dev_head: str) -> None:
        st_path = repo / promoted_footprint.PIPELINE_STATE_PATH
        doc = json.loads(st_path.read_text(encoding="utf-8"))
        doc["last_promotion"]["main_before"] = main_before
        doc["last_promotion"]["dev_head"] = dev_head
        doc["last_promotion"]["release_id"] = dev_head
        doc["last_promotion"]["tag"] = f"promote-dev-{dev_head}"
        st_path.write_text(json.dumps(doc), encoding="utf-8")

    ic_dir = repo / "plugins" / "agent-worktrees" / "scripts" / "installation-context"
    ic_dir.mkdir(parents=True, exist_ok=True)
    (ic_dir / "_installation_context_deployment.py").write_text("# _logical_standing_main_source\n", encoding="utf-8")
    (ic_dir / "installation-context.sh").write_text("# resolve_standing_main_logical_source\n", encoding="utf-8")
    awk_rel = Path("plugins/agent-worktrees/scripts/installation-context/json-query.awk")
    (repo / awk_rel).write_text('# mode=="ledger" INSTALLATION_CONTEXT_LEDGER_TARGET\n', encoding="utf-8")
    _bump_pipeline_state(c2, "3" * 40)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "seed compatible installation-context")
    c_ok = _git(repo, "rev-parse", "HEAD")
    t_ok = _git(repo, "rev-parse", "HEAD^{tree}")

    profile = tmp_path / "profile"
    suite = profile / ".copilot-extensions"
    copilot = profile / ".copilot"
    suite.mkdir(parents=True)
    copilot.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    main_mp = suite / "main-marketplace"

    sel = RuntimeSource("main", repo="https://github.com/ThomasMichon/copilot-extensions.git")
    main_marketplace.sync_main_marketplace(ResolvedSource(sel, repo, c_ok, t_ok, c_ok, c_ok), suite_root=suite)

    # Stamp a profile so the mirror is Copilot-bound.
    sp = copilot / "settings.json"
    stamped = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    sp.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}) + "\n", encoding="utf-8")
    ledger_p = user_rb.user_ledger_path(suite)
    ledger_p.parent.mkdir(parents=True, exist_ok=True)
    ledger_p.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": 1,
            "entries": {
                user_rb._normalize_settings_key(sp): {
                    "settings_path": str(sp), "had_prior": False, "prior_value": None,
                    "stamped_value": stamped, "pending": False,
                },
            },
        }),
        encoding="utf-8",
    )

    # Commit a deletion-only change removing json-query.awk while leaving installation-context.sh.
    (repo / awk_rel).unlink()
    _bump_pipeline_state(c_ok, "4" * 40)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "promote deletion of json-query.awk")
    c_del = _git(repo, "rev-parse", "HEAD")
    t_del = _git(repo, "rev-parse", "HEAD^{tree}")

    with pytest.raises(main_marketplace.MirrorSyncDeferredError, match="agent-worktrees"):
        main_marketplace.sync_main_marketplace(
            ResolvedSource(sel, repo, c_del, t_del, c_del, c_del), suite_root=suite,
        )
    # Existing mirror must remain intact with json-query.awk still present.
    assert (main_mp / awk_rel).is_file()


def test_revert_incompatible_stamp_skips_when_newer_refresh_wrote_same_desired_value(
    tmp_path: Path,
) -> None:
    """An older refresh whose cache became incompatible after releasing settings.json.lock
    must not undo a newer refresh that wrote the same directory value with a new write_id."""
    from agent_worktrees import _promoted_user_settings as pus

    suite = tmp_path / ".copilot-extensions"
    copilot = tmp_path / ".copilot"
    copilot.mkdir(parents=True)
    suite.mkdir(parents=True)
    sp = copilot / "settings.json"
    desired = {"source": {"source": "directory", "path": (suite / "main-marketplace").as_posix()}}
    prior_old = {"source": {"source": "github", "repo": "OldOrg/copilot-extensions"}}
    prior_new = {"source": {"source": "github", "repo": "NewOrg/copilot-extensions"}}

    sp.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": desired}}) + "\n", encoding="utf-8")
    entry_old = pus._ledger_rec(sp, True, prior_old, desired, write_id="write-old")
    entry_new = pus._ledger_rec(sp, True, prior_new, desired, write_id="write-new")
    pus._update_user_ledger_entry(suite, sp, entry_new, lock_timeout=5.0)

    pus._revert_incompatible_stamp(
        suite, sp, desired=desired, had_prior=True, prior_value=prior_old,
        had_mps_key_before=True, existed_before=True, prior_entry=None,
        written_entry=entry_old, lock_timeout=5.0,
    )
    # Both settings.json and the newer ledger record must remain untouched.
    assert json.loads(sp.read_text(encoding="utf-8"))["extraKnownMarketplaces"]["copilot-extensions"] == desired
    assert pus._read_user_ledger_entry(suite, sp, lock_timeout=5.0) == entry_new


def test_update_orchestration_omits_standing_main_handoff_when_context_env_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An update scoped via COPILOT_EXTENSIONS_CONTEXT in the environment must not receive
    COPILOT_EXTENSIONS_STANDING_MAIN_HANDOFF=1."""
    from contextlib import nullcontext
    from typing import Any
    from worktree_manager import (
        engine_client,
        manager_update_check,
        runtime_source_update as rsu,
        self_install,
        update_orchestration as uo,
    )

    mp = tmp_path / ".copilot-extensions" / "main-marketplace"
    mp.mkdir(parents=True)
    prepared = rsu.PreparedSuite(
        arguments=[],
        promoted_footprint=None,
        payload_marketplace=mp,
        engine_command=None,
        reused_bridge_slot=None,
        all_runtimes_current=False,
    )
    captured_envs: list[dict[str, str] | None] = []

    class _FakeRun:
        def child_environment(self, env: dict[str, str] | None) -> dict[str, str]:
            return dict(env or {})
        def self_update_phase(self) -> Any:
            return nullcontext(None)
        def say(self, *_a: Any, **_kw: Any) -> None:
            pass
        def record_self_update(self, *_a: Any, **_kw: Any) -> None:
            pass
        def record_engine_error(self, *_a: Any, **_kw: Any) -> None:
            pass
        def record_engine_exit(self, *_a: Any, **_kw: Any) -> None:
            pass

    monkeypatch.setattr(uo, "preflight_runtime_source", lambda *_a, **_kw: True)
    monkeypatch.setattr(uo, "_run_pinned_self_update", lambda *_a, **_kw: self_install.SelfUpdateResult(action="already-current", version="1.0.0"))
    monkeypatch.setattr(rsu, "prepare_suite", lambda *_a, **_kw: prepared)
    monkeypatch.setattr(manager_update_check, "invalidate", lambda: None)
    monkeypatch.setattr(uo, "reconcile_post_update", lambda *_a, **_kw: None)

    def _capture(_project: Any, _argv: Any, **options: Any) -> int:
        captured_envs.append(options.get("environment"))
        return 0

    monkeypatch.setattr(engine_client, "run_engine_passthrough", _capture)
    rc = uo.run_update_steps(
        [], _FakeRun(), version="1.0.0",  # type: ignore[arg-type]
        environment={"HOME": str(tmp_path), "COPILOT_EXTENSIONS_CONTEXT": "scoped-cell"},
    )
    assert rc == 0
    assert len(captured_envs) == 1 and captured_envs[0] is not None
    assert "COPILOT_EXTENSIONS_STANDING_MAIN_HANDOFF" not in captured_envs[0]


def test_mirror_sync_rechecks_pending_profile_that_stamps_before_exclusive_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a pending ledger entry's profile writes main-marketplace into settings.json (without
    changing the ledger) before sync acquires the exclusive lock, sync must recheck under the
    lock and defer publishing incompatible payloads."""
    from typing import Any
    from worktree_manager import _promoted_user_settings_rollback as user_rb

    repo, _, (c2, _) = _make_promoted_repo(tmp_path)

    def _bump(main_before: str, dev_head: str) -> None:
        st_path = repo / promoted_footprint.PIPELINE_STATE_PATH
        doc = json.loads(st_path.read_text(encoding="utf-8"))
        doc["last_promotion"]["main_before"] = main_before
        doc["last_promotion"]["dev_head"] = dev_head
        doc["last_promotion"]["release_id"] = dev_head
        doc["last_promotion"]["tag"] = f"promote-dev-{dev_head}"
        st_path.write_text(json.dumps(doc), encoding="utf-8")

    ic_dir = repo / "plugins" / "agent-worktrees" / "scripts" / "installation-context"
    ic_dir.mkdir(parents=True, exist_ok=True)
    (ic_dir / "_installation_context_deployment.py").write_text("# _logical_standing_main_source\n", encoding="utf-8")
    (ic_dir / "installation-context.sh").write_text("# resolve_standing_main_logical_source\n", encoding="utf-8")
    awk_rel = Path("plugins/agent-worktrees/scripts/installation-context/json-query.awk")
    (repo / awk_rel).write_text('# mode=="ledger" INSTALLATION_CONTEXT_LEDGER_TARGET\n', encoding="utf-8")
    _bump(c2, "5" * 40)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "seed compatible")
    c_ok, t_ok = _git(repo, "rev-parse", "HEAD"), _git(repo, "rev-parse", "HEAD^{tree}")

    profile = tmp_path / "profile"
    suite = profile / ".copilot-extensions"
    copilot = profile / ".copilot"
    suite.mkdir(parents=True)
    copilot.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    main_mp = suite / "main-marketplace"
    sel = RuntimeSource("main", repo="https://github.com/ThomasMichon/copilot-extensions.git")
    main_marketplace.sync_main_marketplace(ResolvedSource(sel, repo, c_ok, t_ok, c_ok, c_ok), suite_root=suite)

    # Profile has a pending ledger record targeting main_mp, while settings.json still has old GitHub entry.
    sp = copilot / "settings.json"
    old_gh = {"source": {"source": "github", "repo": "ThomasMichon/copilot-extensions"}}
    stamped = {"source": {"source": "directory", "path": main_mp.as_posix()}}
    sp.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": old_gh}}) + "\n", encoding="utf-8")
    ledger_p = user_rb.user_ledger_path(suite)
    ledger_p.parent.mkdir(parents=True, exist_ok=True)
    ledger_p.write_text(
        json.dumps({
            "schema": user_rb.USER_LEDGER_SCHEMA, "version": 1,
            "entries": {
                user_rb._normalize_settings_key(sp): {
                    "settings_path": str(sp), "had_prior": True, "prior_value": old_gh,
                    "stamped_value": old_gh, "pending": True, "pending_stamped_value": stamped,
                },
            },
        }),
        encoding="utf-8",
    )

    # Create an incompatible commit (removes json-query.awk).
    (repo / awk_rel).unlink()
    _bump(c_ok, "6" * 40)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "remove json-query.awk")
    c_bad, t_bad = _git(repo, "rev-parse", "HEAD"), _git(repo, "rev-parse", "HEAD^{tree}")

    real_inc = main_marketplace._try_incremental_diff
    stamped_now = {"done": False}

    def _race_write_settings(co: Path, tgt: Path, stp: Path, cm: str, *, deadline: float | None = None) -> Any:
        if not stamped_now["done"]:
            stamped_now["done"] = True
            # Writer replaces settings.json and crashes BEFORE finalizing ledger (ledger stat token unchanged!).
            sp.write_text(json.dumps({"extraKnownMarketplaces": {"copilot-extensions": stamped}}) + "\n", encoding="utf-8")
        return real_inc(co, tgt, stp, cm, deadline=deadline)

    monkeypatch.setattr(main_marketplace, "_try_incremental_diff", _race_write_settings)
    with pytest.raises(main_marketplace.MirrorSyncDeferredError, match="agent-worktrees"):
        main_marketplace.sync_main_marketplace(ResolvedSource(sel, repo, c_bad, t_bad, c_bad, c_bad), suite_root=suite)
    assert (main_mp / awk_rel).is_file()







