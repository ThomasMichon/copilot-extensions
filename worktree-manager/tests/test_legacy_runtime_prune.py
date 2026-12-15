"""Unit and regression tests for automatic disposable legacy runtime pruning."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from worktree_manager import (
    application_footprints,
    engine_client,
    footprint_migration_shims,
    legacy_runtime_prune,
    legacy_runtime_prune_io,
    manager_update_check,
    runtime_source_update,
    update_orchestration,
)
from worktree_manager.legacy_runtime_prune import (
    DEFAULT_MIN_AGE_SECONDS,
    FAILED_MIN_AGE_SECONDS,
    prune_disposable_legacy_runtimes,
)


def _backdate(path: Path, timestamp: float) -> None:
    if path.is_dir():
        for item in sorted(path.rglob("*"), reverse=True):
            os.utime(item, (timestamp, timestamp))
    os.utime(path, (timestamp, timestamp))


def _create_junction_or_symlink(link: Path, target: Path) -> None:
    if sys.platform == "win32":
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode == 0:
            return
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"link/junction creation unavailable: {exc}")


def _hold_exclusive_lock(lock_path: Path) -> int:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def _release_exclusive_lock(fd: int) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def test_prunes_legacy_venvs_orphaned_snapshots_and_unused_tool_while_preserving_active_and_durable(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    external_uv = tmp_path / "bin" / "uv.exe"
    external_uv.parent.mkdir()
    external_uv.write_text("uv", encoding="utf-8")

    now = time.time()
    old = now - (DEFAULT_MIN_AGE_SECONDS + 600)

    dispatch = home / ".agent-dispatch"
    (dispatch / "versions" / "0.2.0").mkdir(parents=True)
    (dispatch / "versions" / "0.1.9").mkdir(parents=True)
    (dispatch / "current-version").write_text("0.2.0\n", encoding="utf-8")
    (dispatch / "last-known-good").write_text("0.1.9\n", encoding="utf-8")
    durable_db = dispatch / "queue.sqlite3"
    durable_db.write_bytes(b"durable-db")

    # Moved-aside legacy venvs directly under application root.
    legacy_venv = dispatch / ".venv.legacy-1700000000"
    (legacy_venv / "Lib").mkdir(parents=True)
    (legacy_venv / "Lib" / "mod.py").write_text("old", encoding="utf-8")
    _backdate(legacy_venv, old)

    # Orphaned vs active/rollback/payload-dir snapshots.
    snap_old = dispatch / "snapshots" / "0.1.0"
    snap_old.mkdir(parents=True)
    (snap_old / "payload.py").write_text("retired", encoding="utf-8")
    _backdate(snap_old, old)

    snap_current = dispatch / "snapshots" / "0.2.0"
    snap_current.mkdir(parents=True)
    (snap_current / "payload.py").write_text("current", encoding="utf-8")
    _backdate(snap_current, old)

    snap_lkg = dispatch / "snapshots" / "0.1.9"
    snap_lkg.mkdir(parents=True)
    (snap_lkg / "payload.py").write_text("lkg", encoding="utf-8")
    _backdate(snap_lkg, old)

    snap_payload = dispatch / "snapshots" / "0.1.8"
    snap_payload.mkdir(parents=True)
    (snap_payload / "payload.py").write_text("payload-ref", encoding="utf-8")
    _backdate(snap_payload, old)
    (dispatch / "payload-dir").write_text(str(snap_payload) + "\n", encoding="utf-8")

    # Unused vendored uv tool dir.
    tool_dir = dispatch / "tool"
    tool_dir.mkdir()
    (tool_dir / "uv.exe").write_bytes(b"uv")
    (tool_dir / "uvx.exe").write_bytes(b"uvx")
    _backdate(tool_dir, old)

    # Protected SSH carrier must never be touched.
    ssh_root = home / ".agent-ssh"
    (ssh_root / "versions" / "1.0.0").mkdir(parents=True)
    ssh_legacy_venv = ssh_root / ".venv.legacy-1700000000"
    ssh_legacy_venv.mkdir(parents=True)
    _backdate(ssh_legacy_venv, old)

    # Project root with same-named directories must never be touched.
    project_root = home / ".sample-project"
    project_root.mkdir()
    (project_root / "config.yaml").write_text("name: sample\n", encoding="utf-8")
    proj_tool = project_root / "tool"
    proj_tool.mkdir(parents=True)
    (proj_tool / "uv.exe").write_bytes(b"project-file")
    _backdate(proj_tool, old)

    summary = prune_disposable_legacy_runtimes(
        home,
        selector="legacy",
        clock=lambda: now,
        uv_on_path=lambda: str(external_uv),
    )

    assert set(summary.removed) == {legacy_venv, snap_old, tool_dir}
    assert not legacy_venv.exists()
    assert not snap_old.exists()
    assert not tool_dir.exists()
    assert snap_current.exists()
    assert snap_lkg.exists()
    assert snap_payload.exists()
    assert (dispatch / "versions" / "0.2.0").exists()
    assert (dispatch / "versions" / "0.1.9").exists()
    assert durable_db.read_bytes() == b"durable-db"
    assert ssh_legacy_venv.exists()
    assert proj_tool.exists()


def test_preserves_tool_dir_without_external_uv_or_with_unexpected_files(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    old = now - (DEFAULT_MIN_AGE_SECONDS + 600)

    app_a = home / ".agent-logger"
    (app_a / "tool").mkdir(parents=True)
    (app_a / "tool" / "uv.exe").write_bytes(b"uv")
    _backdate(app_a / "tool", old)

    app_b = home / ".agent-worktrees"
    (app_b / "tool").mkdir(parents=True)
    (app_b / "tool" / "uv.exe").write_bytes(b"uv")
    (app_b / "tool" / "custom-note.txt").write_text("keep", encoding="utf-8")
    _backdate(app_b / "tool", old)

    # Without external uv on PATH, app_a/tool is preserved.
    summary_no_uv = prune_disposable_legacy_runtimes(
        home, selector="legacy", clock=lambda: now, uv_on_path=lambda: None
    )
    assert summary_no_uv.removed == ()
    assert (app_a / "tool").exists()

    # With external uv on PATH, app_a/tool is pruned but app_b/tool (unexpected file) is preserved.
    external_uv = tmp_path / "uv.exe"
    external_uv.write_bytes(b"uv")
    summary = prune_disposable_legacy_runtimes(
        home, selector="legacy", clock=lambda: now, uv_on_path=lambda: str(external_uv)
    )
    assert summary.removed == (app_a / "tool",)
    assert not (app_a / "tool").exists()
    assert (app_b / "tool" / "custom-note.txt").read_text(encoding="utf-8") == "keep"


def test_prunes_manager_source_and_runtime_sources_on_legacy_and_new_footprints(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    old_1 = now - (DEFAULT_MIN_AGE_SECONDS + 1200)
    old_2 = now - (DEFAULT_MIN_AGE_SECONDS + 600)

    # Active app-footprint manager root: keeps newest 1 in applications/ & prepared/, preserves checkout.
    new_mgr = home / ".copilot-extensions" / "apps" / "worktree-manager"
    app_old = new_mgr / "runtime-sources" / "applications" / ("1" * 32)
    app_newest = new_mgr / "runtime-sources" / "applications" / ("2" * 32)
    released_old = new_mgr / "manager-source" / "runtime-sources" / "released" / ("3" * 32)
    checkout = new_mgr / "runtime-sources" / ("a" * 64) / "checkout"
    abandoned_acquire = new_mgr / "runtime-sources" / ("a" * 64) / ".acquire-stale"
    for directory, ts in (
        (app_old, old_1),
        (app_newest, old_2),
        (released_old, old_1),
        (checkout, old_1),
        (abandoned_acquire, old_1),
    ):
        directory.mkdir(parents=True)
        (directory / "marker.txt").write_text("data", encoding="utf-8")
        _backdate(directory, ts)

    # Legacy ~/.worktree-manager disposable caches are fully reclaimed on selector == "new"
    # while legacy versions/<current> stays intact for rollback!
    legacy_mgr = home / ".worktree-manager"
    (legacy_mgr / "versions" / "0.9.0").mkdir(parents=True)
    (legacy_mgr / "current-version").write_text("0.9.0\n", encoding="utf-8")
    legacy_ms = legacy_mgr / "manager-source" / "runtime-sources" / ("b" * 64) / "checkout"
    legacy_rs = legacy_mgr / "runtime-sources" / "applications" / ("4" * 32)
    for directory in (legacy_ms, legacy_rs):
        directory.mkdir(parents=True)
        (directory / "file.bin").write_bytes(b"cache")
    _backdate(legacy_mgr / "manager-source", old_1)
    _backdate(legacy_mgr / "runtime-sources", old_1)

    summary = prune_disposable_legacy_runtimes(
        home, selector="new", clock=lambda: now, uv_on_path=lambda: None
    )

    assert not app_old.exists()
    assert not released_old.exists()
    assert not abandoned_acquire.exists()
    assert app_newest.exists()
    assert checkout.exists()
    assert not (legacy_mgr / "manager-source").exists()
    assert not (legacy_mgr / "runtime-sources").exists()
    assert (legacy_mgr / "versions" / "0.9.0").exists()
    assert (legacy_mgr / "current-version").read_text(encoding="utf-8").strip() == "0.9.0"
    assert summary.errors == ()


def test_prunes_legacy_managed_runtimes_only_when_unleased_and_on_new_footprint(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    old = now - (FAILED_MIN_AGE_SECONDS + 300)
    local_domain = "d" * 64

    mr = home / ".agent-dispatch" / "managed-runtimes"
    cell = mr / "c" / ("a" * 16) / ("b" * 40)
    cell.mkdir(parents=True)
    (cell / "receipt.json").write_text("{}", encoding="utf-8")
    _backdate(cell, old)

    staging = mr / ".staging" / ("c" * 32)
    staging.mkdir(parents=True)
    (staging / "tmp.bin").write_bytes(b"x")
    _backdate(staging, old)

    deleting = mr / ".deleting" / ("e" * 32)
    deleting.mkdir(parents=True)
    (deleting / "tmp.bin").write_bytes(b"y")
    _backdate(deleting, old)

    # Live lease protects legacy cells even on selector == "new".
    lease_file = mr / ".retention" / "leases" / ("1" * 64 + ".json")
    lease_file.parent.mkdir(parents=True)
    lease_file.write_text(
        json.dumps({"holder": {"pid": 4242, "domain": local_domain}}), encoding="utf-8"
    )
    summary_live = prune_disposable_legacy_runtimes(
        home,
        selector="new",
        clock=lambda: now,
        process_alive=lambda pid: pid == 4242,
        domain_source=lambda: local_domain,
    )
    assert not staging.exists()
    assert not deleting.exists()
    assert cell.exists()
    assert any(item["reason"] == "live-managed-lease" for item in summary_live.skipped)

    # Foreign domain lease also fails closed and preserves cells.
    lease_file.write_text(
        json.dumps({"holder": {"pid": 4242, "domain": "f" * 64}}), encoding="utf-8"
    )
    prune_disposable_legacy_runtimes(
        home,
        selector="new",
        clock=lambda: now,
        process_alive=lambda _pid: False,
        domain_source=lambda: local_domain,
    )
    assert cell.exists()

    # Once lease holder is dead in local domain, legacy cells are reclaimed on selector == "new"
    # (never on selector == "legacy").
    lease_file.write_text(
        json.dumps({"holder": {"pid": 4242, "domain": local_domain}}), encoding="utf-8"
    )
    prune_disposable_legacy_runtimes(
        home,
        selector="legacy",
        clock=lambda: now,
        process_alive=lambda _pid: False,
        domain_source=lambda: local_domain,
    )
    assert cell.exists()

    summary_reclaimed = prune_disposable_legacy_runtimes(
        home,
        selector="new",
        clock=lambda: now,
        process_alive=lambda _pid: False,
        domain_source=lambda: local_domain,
    )
    assert cell in summary_reclaimed.removed
    assert not cell.exists()


def test_prunes_legacy_index_engine_respecting_live_pid_durable_data_and_superseded_sibling(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    old = now - (DEFAULT_MIN_AGE_SECONDS + 600)

    index_data = home / ".agent-index" / "data" / "corpus.sqlite3"
    index_data.parent.mkdir(parents=True)
    index_data.write_bytes(b"durable-index-data")

    engine = home / ".agent-index" / "engine"
    v_old = engine / "versions" / "0.1.0"
    v_curr = engine / "versions" / "0.2.0"
    legacy_venv = engine / ".venv"
    for directory in (v_old, v_curr, legacy_venv):
        directory.mkdir(parents=True)
        (directory / "lib.py").write_text("x", encoding="utf-8")
        _backdate(directory, old)
    (engine / "current-version").write_text("0.2.0\n", encoding="utf-8")
    (engine / "engine.pid").write_text("7777\n", encoding="utf-8")

    # Live engine PID preserves everything in legacy engine.
    prune_disposable_legacy_runtimes(
        home, selector="new", clock=lambda: now, process_alive=lambda pid: pid == 7777
    )
    assert v_old.exists() and v_curr.exists() and legacy_venv.exists()

    # Dead PID, but apps/agent-index-engine not yet complete: prunes retired v_old and .venv,
    # preserves active v_curr.
    prune_disposable_legacy_runtimes(
        home, selector="new", clock=lambda: now, process_alive=lambda _pid: False
    )
    assert not v_old.exists()
    assert not legacy_venv.exists()
    assert v_curr.exists()

    # Once apps/agent-index-engine has a complete current-version slot on selector == "new",
    # legacy v_curr is reclaimed while ~/.agent-index/data stays untouched.
    sibling = home / ".copilot-extensions" / "apps" / "agent-index-engine"
    (sibling / "versions" / "0.3.0").mkdir(parents=True)
    (sibling / "versions" / "0.3.0" / ".install-complete.json").write_text("{}", encoding="utf-8")
    (sibling / "current-version").write_text("0.3.0\n", encoding="utf-8")

    summary = prune_disposable_legacy_runtimes(
        home, selector="new", clock=lambda: now, process_alive=lambda _pid: False
    )
    assert v_curr in summary.removed
    assert not v_curr.exists()
    assert index_data.read_bytes() == b"durable-index-data"


def test_refuses_symlinks_and_junctions_at_target_ancestor_and_nested_descendant(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside-target"
    outside.mkdir()
    sentinel = outside / "secret.txt"
    sentinel.write_text("untouched", encoding="utf-8")

    now = time.time()
    old = now - (DEFAULT_MIN_AGE_SECONDS + 600)

    # 1. Target itself is a symlink/junction.
    app_a = home / ".agent-dispatch"
    (app_a / "versions" / "1.0.0").mkdir(parents=True)
    _create_junction_or_symlink(app_a / ".venv.legacy-100", outside)

    # 2. Ancestor (snapshots dir) is a symlink/junction.
    app_b = home / ".agent-logger"
    (app_b / "versions" / "1.0.0").mkdir(parents=True)
    _create_junction_or_symlink(app_b / "snapshots", outside)

    # 3. Nested descendant inside an otherwise ordinary target is a symlink/junction.
    app_c = home / ".agent-worktrees"
    (app_c / "versions" / "1.0.0").mkdir(parents=True)
    nested_venv = app_c / ".venv.legacy-200"
    nested_venv.mkdir(parents=True)
    _create_junction_or_symlink(nested_venv / "escape", outside)
    _backdate(nested_venv, old)

    summary = prune_disposable_legacy_runtimes(home, selector="legacy", clock=lambda: now)

    assert sentinel.read_text(encoding="utf-8") == "untouched"
    assert summary.removed == ()
    assert len([item for item in summary.skipped if item["reason"] == "indirect-path"]) >= 3


def test_respects_active_locks_and_is_non_fatal_on_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    old = now - (DEFAULT_MIN_AGE_SECONDS + 600)

    # Active .install.lock prevents snapshot pruning for that root.
    app_locked = home / ".agent-logger"
    (app_locked / "versions" / "2.0.0").mkdir(parents=True)
    snap_locked = app_locked / "snapshots" / "1.0.0"
    snap_locked.mkdir(parents=True)
    _backdate(snap_locked, old)

    # Another root hits a simulated Windows PermissionError on one file, yet peer still prunes.
    app_err = home / ".agent-dispatch"
    (app_err / "versions" / "2.0.0").mkdir(parents=True)
    snap_err = app_err / "snapshots" / "0.1.0"
    snap_err.mkdir(parents=True)
    blocked_file = snap_err / "busy.pyd"
    blocked_file.write_bytes(b"locked")
    _backdate(snap_err, old)

    snap_ok = app_err / "snapshots" / "0.2.0"
    snap_ok.mkdir(parents=True)
    (snap_ok / "ok.txt").write_text("ok", encoding="utf-8")
    _backdate(snap_ok, old)

    real_unlink = legacy_runtime_prune_io._unlink_ordinary_file

    def failing_unlink(path: Path) -> None:
        if path == blocked_file:
            raise PermissionError("sharing violation")
        real_unlink(path)

    monkeypatch.setattr(legacy_runtime_prune_io, "_unlink_ordinary_file", failing_unlink)
    fd = _hold_exclusive_lock(app_locked / ".install.lock")
    try:
        summary = prune_disposable_legacy_runtimes(home, selector="legacy", clock=lambda: now)
    finally:
        _release_exclusive_lock(fd)

    assert snap_locked.exists()
    assert snap_err.exists()
    assert not snap_ok.exists()
    assert summary.removed == (snap_ok,)
    assert len(summary.errors) == 1
    assert any(item["reason"] == "active-install-lock" for item in summary.skipped)


def test_respects_max_entries_and_time_budget(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    old = now - (DEFAULT_MIN_AGE_SECONDS + 600)

    app = home / ".agent-logger"
    (app / "versions" / "9.0.0").mkdir(parents=True)
    for idx in range(5):
        snap = app / "snapshots" / f"0.0.{idx}"
        snap.mkdir(parents=True)
        (snap / "f.txt").write_text("x", encoding="utf-8")
        _backdate(snap, old)

    first = prune_disposable_legacy_runtimes(home, selector="legacy", clock=lambda: now, max_entries=2)
    assert len(first.removed) == 2
    assert first.budget_exhausted is True

    ticks = iter([50.0, 50.0, 999.0])
    second = prune_disposable_legacy_runtimes(
        home,
        selector="legacy",
        clock=lambda: now,
        monotonic=lambda: next(ticks, 999.0),
        budget_seconds=1.0,
    )
    assert second.removed == ()
    assert second.budget_exhausted is True


def test_update_orchestration_runs_non_fatal_post_update_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    monkeypatch.setattr(update_orchestration, "preflight_runtime_source", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        runtime_source_update,
        "prepare_suite",
        lambda *_a, **_kw: runtime_source_update.PreparedSuite(arguments=[]),
    )
    monkeypatch.setattr(manager_update_check, "invalidate", lambda: None)
    monkeypatch.setattr(engine_client, "run_engine_passthrough", lambda *_a, **_kw: 0)
    monkeypatch.setattr(application_footprints, "install_footprint", lambda: "new")
    monkeypatch.setattr(footprint_migration_shims, "install", lambda _home: None)

    calls: list[tuple[Path, str | None]] = []
    messages: list[str] = []

    def fake_prune(
        target_home: Path, *, selector: str | None = None, **_kw: object
    ) -> legacy_runtime_prune.PruneSummary:
        calls.append((target_home, selector))
        raise OSError("simulated transient pruning error")

    monkeypatch.setattr(legacy_runtime_prune, "prune_disposable_legacy_runtimes", fake_prune)

    run_obj = SimpleNamespace(
        child_environment=lambda env: dict(env or {}),
        self_update_phase=lambda: nullcontext(),
        say=lambda msg, **_kw: messages.append(msg),
        record_self_update=lambda *_a, **_kw: None,
        record_engine_error=lambda *_a, **_kw: None,
    )
    rc = update_orchestration.run_update_steps(
        [], run_obj, version="1.0.0", fresh_manager=True  # type: ignore[arg-type]
    )
    assert rc == 0
    assert calls == [(home, "new")]
    assert any("Legacy runtime pruning skipped" in msg for msg in messages)
