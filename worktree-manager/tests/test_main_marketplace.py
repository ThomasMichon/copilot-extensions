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




