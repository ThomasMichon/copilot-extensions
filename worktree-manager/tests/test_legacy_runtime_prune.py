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
    footprint_migration_processes,
    footprint_migration_shims,
    legacy_runtime_prune,
    legacy_runtime_prune_io,
    legacy_runtime_prune_managed,
    manager_update_check,
    runtime_source_update,
    update_orchestration,
)
from worktree_manager.legacy_runtime_prune import (
    DEFAULT_MIN_AGE_SECONDS,
    FAILED_MIN_AGE_SECONDS,
    PREPARATION_MIN_AGE_SECONDS,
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

    legacy_venv = dispatch / ".venv.legacy-1700000000"
    (legacy_venv / "Lib").mkdir(parents=True)
    (legacy_venv / "Lib" / "mod.py").write_text("old", encoding="utf-8")
    _backdate(legacy_venv, old)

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

    tool_dir = dispatch / "tool"
    tool_dir.mkdir()
    (tool_dir / "uv.exe").write_bytes(b"uv")
    (tool_dir / "uvx.exe").write_bytes(b"uvx")
    _backdate(tool_dir, old)

    ssh_root = home / ".agent-ssh"
    (ssh_root / "versions" / "1.0.0").mkdir(parents=True)
    ssh_legacy_venv = ssh_root / ".venv.legacy-1700000000"
    ssh_legacy_venv.mkdir(parents=True)
    _backdate(ssh_legacy_venv, old)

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


def test_snapshot_pruning_respects_real_construction_and_retention_leases(tmp_path: Path) -> None:
    """Aged snapshot held under versioned_runtime construction or retention lease is preserved."""
    runtime = legacy_runtime_prune._load_versioned_runtime()
    assert runtime is not None

    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    old = now - (DEFAULT_MIN_AGE_SECONDS + 600)

    app = home / ".agent-logger"
    (app / "versions" / "2.0.0").mkdir(parents=True)
    (app / "current-version").write_text("2.0.0\n", encoding="utf-8")
    snap_constructing = app / "snapshots" / "0.9.0"
    snap_constructing.mkdir(parents=True)
    (snap_constructing / "p.py").write_text("x", encoding="utf-8")
    _backdate(snap_constructing, old)

    snap_retained = app / "snapshots" / "0.8.0"
    snap_retained.mkdir(parents=True)
    (snap_retained / "p.py").write_text("y", encoding="utf-8")
    _backdate(snap_retained, old)

    snap_redirected = app / "snapshots" / "0.7.0"
    snap_redirected.mkdir(parents=True)
    (snap_redirected / "p.py").write_text("z", encoding="utf-8")
    _backdate(snap_redirected, old)

    with (
        runtime.construction_lease(app / "snapshots", "0.9.0", timeout=5),
        runtime.retention_lease(app, "0.8.0", require_installed=False, timeout=5),
        runtime._kernel_lease(app, "redirects", kind="publication", shared=False, timeout=5),
    ):
        summary = prune_disposable_legacy_runtimes(home, selector="legacy", clock=lambda: now)

    assert snap_constructing.exists()
    assert snap_retained.exists()
    assert snap_redirected.exists()
    assert summary.removed == ()
    assert any(item["reason"] == "active-runtime-lease" for item in summary.skipped)

    # Once leases are released, all orphaned snapshots are pruned.
    summary_after = prune_disposable_legacy_runtimes(home, selector="legacy", clock=lambda: now)
    assert set(summary_after.removed) == {snap_constructing, snap_retained, snap_redirected}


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

    # Engine launcher referencing parent's <app>/tool/uv must also protect tool/ even when
    # the service launcher itself has switched to external uv.
    app_d = home / ".agent-index"
    (app_d / "tool").mkdir(parents=True, exist_ok=True)
    (app_d / "tool" / "uv").write_bytes(b"uv")
    (app_d / "service.sh").write_text("#!/usr/bin/env bash\nexec uv run service\n", encoding="utf-8")
    (app_d / "engine").mkdir(parents=True, exist_ok=True)
    (app_d / "engine" / "engine.sh").write_text(
        f'#!/usr/bin/env bash\nexec "{app_d / "tool" / "uv"}" run engine\n', encoding="utf-8"
    )
    _backdate(app_d / "tool", old)

    summary_no_uv = prune_disposable_legacy_runtimes(
        home, selector="legacy", clock=lambda: now, uv_on_path=lambda: None
    )
    assert summary_no_uv.removed == ()
    assert (app_a / "tool").exists()

    external_uv = tmp_path / "uv.exe"
    external_uv.write_bytes(b"uv")
    summary = prune_disposable_legacy_runtimes(
        home, selector="legacy", clock=lambda: now, uv_on_path=lambda: str(external_uv)
    )
    assert summary.removed == (app_a / "tool",)
    assert not (app_a / "tool").exists()
    assert (app_b / "tool" / "custom-note.txt").read_text(encoding="utf-8") == "keep"
    assert (app_d / "tool" / "uv").exists()
    assert any(item["reason"] == "referenced-by-launcher" for item in summary.skipped)


def test_preserves_legacy_venv_when_live_process_or_unavailable_census(tmp_path: Path) -> None:
    """Moved-aside legacy venvs with live consumers or failed process census are never pruned."""
    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    old = now - (DEFAULT_MIN_AGE_SECONDS + 600)

    app = home / ".agent-dispatch"
    (app / "versions" / "1.0.0").mkdir(parents=True)
    venv = app / ".venv.legacy-1700000000"
    (venv / "Scripts").mkdir(parents=True)
    py = venv / "Scripts" / "python.exe"
    py.write_bytes(b"py")
    _backdate(venv, old)

    # Active process executing from venv preserves it.
    live_proc = footprint_migration_processes.ProcessInfo(
        pid=5555, parent=1, exe=str(py), cmdline=f'"{py}" -m agent_dispatch'
    )
    summary_live = prune_disposable_legacy_runtimes(
        home,
        selector="legacy",
        clock=lambda: now,
        process_enumerator=lambda: [live_proc],
    )
    assert venv.exists()
    assert any(item["reason"] == "active-process-consumer" for item in summary_live.skipped)

    # Failed process census also fails closed and preserves venv.
    def broken_census() -> list[footprint_migration_processes.ProcessInfo]:
        raise OSError("process enumeration unavailable")

    prune_disposable_legacy_runtimes(
        home, selector="legacy", clock=lambda: now, process_enumerator=broken_census
    )
    assert venv.exists()

    # Partially unreadable census: a live PID with unreadable exe/cmdline fails closed,
    # whereas an already-exited PID with empty attribution does not block pruning.
    unreadable = footprint_migration_processes.ProcessInfo(
        pid=8888, parent=1, exe=None, cmdline=None
    )
    prune_disposable_legacy_runtimes(
        home,
        selector="legacy",
        clock=lambda: now,
        process_alive=lambda pid: pid == 8888,
        process_enumerator=lambda: [unreadable],
    )
    assert venv.exists()

    # Deadline expiry before/during process census stops conservatively and preserves venv.
    ticks = iter([10.0, 10.0, 10.0, 10.0, 999.0])
    expired_summary = prune_disposable_legacy_runtimes(
        home,
        selector="legacy",
        clock=lambda: now,
        monotonic=lambda: next(ticks, 999.0),
        budget_seconds=1.0,
        process_alive=lambda _pid: False,
    )
    assert venv.exists()
    assert expired_summary.budget_exhausted is True

    # Once the unreadable PID has exited and no live process references venv, it is pruned.
    summary_clean = prune_disposable_legacy_runtimes(
        home,
        selector="legacy",
        clock=lambda: now,
        process_alive=lambda _pid: False,
        process_enumerator=lambda: [unreadable],
    )
    assert venv in summary_clean.removed
    assert not venv.exists()


def test_prunes_manager_caches_while_preserving_persistent_construction_leases(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    old_1 = now - (PREPARATION_MIN_AGE_SECONDS + 1200)
    in_prep_window = now - 4500  # > 3600s default, < 5400s/7200s preparation window
    newest_ts = now - 120

    # Active app-footprint manager root: keeps newest 1 in applications/ & prepared/,
    # respects preparation window, preserves checkout, and honors held construction leases.
    new_mgr = home / ".copilot-extensions" / "apps" / "worktree-manager"
    app_old = new_mgr / "runtime-sources" / "applications" / ("1" * 32)
    app_in_window = new_mgr / "runtime-sources" / "applications" / ("9" * 32)
    app_newest = new_mgr / "runtime-sources" / "applications" / ("2" * 32)
    toolchain_cache = new_mgr / "runtime-sources" / "applications" / ".toolchain-cache"
    registry_wheel_cache = new_mgr / "runtime-sources" / "applications" / ".registry-wheel-cache"
    released_old = new_mgr / "manager-source" / "runtime-sources" / "released" / ("3" * 32)
    checkout = new_mgr / "runtime-sources" / ("a" * 64) / "checkout"
    abandoned_acquire = new_mgr / "runtime-sources" / ("a" * 64) / ".acquire-stale"
    compact_abandoned = new_mgr / "manager-source" / "s" / ".a-abandoned"
    for directory, ts in (
        (app_old, old_1),
        (app_in_window, in_prep_window),
        (app_newest, newest_ts),
        (toolchain_cache, old_1),
        (registry_wheel_cache, old_1),
        (released_old, old_1),
        (checkout, old_1),
        (abandoned_acquire, old_1),
        (compact_abandoned, old_1),
    ):
        directory.mkdir(parents=True)
        (directory / "marker.txt").write_text("data", encoding="utf-8")
        _backdate(directory, ts)

    # Holding a construction lease on active runtime-sources protects older preparation outputs!
    active_lease = new_mgr / "runtime-sources" / ".construction-leases" / ("a" * 64 + ".lock")
    fd = _hold_exclusive_lock(active_lease)
    try:
        held_summary = prune_disposable_legacy_runtimes(
            home, selector="new", clock=lambda: now, uv_on_path=lambda: None
        )
        assert app_old.exists()
        assert app_in_window.exists()
        assert abandoned_acquire.exists()
        assert any(item["reason"] == "active-construction-lease" for item in held_summary.skipped)
    finally:
        _release_exclusive_lock(fd)

    # Legacy ~/.worktree-manager caches are reclaimed on selector == "new", EXCEPT persistent
    # .construction-leases directories and their lock files must stay in place.
    legacy_mgr = home / ".worktree-manager"
    (legacy_mgr / "versions" / "0.9.0").mkdir(parents=True)
    (legacy_mgr / "current-version").write_text("0.9.0\n", encoding="utf-8")

    legacy_rs_lease = legacy_mgr / "runtime-sources" / ".construction-leases" / ("a" * 64 + ".lock")
    legacy_rs_lease.parent.mkdir(parents=True)
    legacy_rs_lease.write_text("", encoding="ascii")
    legacy_rs_app = legacy_mgr / "runtime-sources" / "applications" / ("4" * 32)
    legacy_rs_app.mkdir(parents=True)
    (legacy_rs_app / "file.bin").write_bytes(b"cache")

    legacy_ms_lease = (
        legacy_mgr / "manager-source" / "runtime-sources" / ".construction-leases" / ("b" * 64 + ".lock")
    )
    legacy_ms_lease.parent.mkdir(parents=True)
    legacy_ms_lease.write_text("", encoding="ascii")
    legacy_ms_s_lease = legacy_mgr / "manager-source" / "s" / ".construction-leases" / ("c" * 64 + ".lock")
    legacy_ms_s_lease.parent.mkdir(parents=True)
    legacy_ms_s_lease.write_text("", encoding="ascii")
    legacy_ms_checkout = legacy_mgr / "manager-source" / "runtime-sources" / ("b" * 64) / "checkout"
    legacy_ms_checkout.mkdir(parents=True)
    (legacy_ms_checkout / "file.bin").write_bytes(b"cache")
    legacy_ms_compact = legacy_mgr / "manager-source" / "s" / ("c" * 8)
    legacy_ms_compact.mkdir(parents=True)
    (legacy_ms_compact / "file.bin").write_bytes(b"cache")

    _backdate(legacy_mgr / "manager-source", old_1)
    _backdate(legacy_mgr / "runtime-sources", old_1)

    # Holding a construction lease on legacy runtime-sources protects legacy cache entries!
    fd_legacy = _hold_exclusive_lock(legacy_rs_lease)
    try:
        prune_disposable_legacy_runtimes(
            home, selector="new", clock=lambda: now, uv_on_path=lambda: None
        )
        assert legacy_rs_app.exists()
    finally:
        _release_exclusive_lock(fd_legacy)

    summary = prune_disposable_legacy_runtimes(
        home, selector="new", clock=lambda: now, uv_on_path=lambda: None
    )

    assert not app_old.exists()
    assert app_in_window.exists()  # within 7200s preparation window
    assert toolchain_cache.exists()  # shared toolchain cache preserved and excluded from keep_newest
    assert registry_wheel_cache.exists()  # 48h registry wheel cache preserved from 2h prep sweep
    assert not released_old.exists()
    assert not abandoned_acquire.exists()
    assert not compact_abandoned.exists()
    assert app_newest.exists()
    assert checkout.exists()
    assert not legacy_rs_app.exists()
    assert not legacy_ms_checkout.exists()
    assert not legacy_ms_compact.exists()
    assert legacy_rs_lease.exists()
    assert legacy_ms_lease.exists()
    assert legacy_ms_s_lease.exists()
    assert (legacy_mgr / "versions" / "0.9.0").exists()
    assert summary.errors == ()


def test_legacy_managed_runtimes_respects_selections_launches_groups_locks_and_ledger_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    t0 = 1_700_700_000.0
    ancient = t0 - (FAILED_MIN_AGE_SECONDS + 300)
    local_domain = "d" * 64

    mr = home / ".agent-dispatch" / "managed-runtimes"
    owner_id = "a" * 16

    def make_cell(name_hex: str, *, schema_version: int = 2) -> Path:
        cell_path = mr / "c" / owner_id / name_hex
        cell_path.mkdir(parents=True)
        (cell_path / ".agent-dispatch-managed-runtime.json").write_text(
            json.dumps({"schema_version": schema_version}), encoding="utf-8"
        )
        _backdate(cell_path, ancient)
        return cell_path

    cell_unreferenced = make_cell("1" * 40)
    cell_selected = make_cell("2" * 40)
    cell_rollback = make_cell("3" * 40)
    cell_pgid_live = make_cell("4" * 40)
    cell_launch_pinned = make_cell("5" * 40)
    cell_tg_pinned = make_cell("6" * 40)
    cell_v1 = make_cell("7" * 40, schema_version=1)

    receipt_dir = home / ".agent-dispatch" / "run" / "receipts"
    receipt_dir.mkdir(parents=True)
    (receipt_dir / "comp.managed-launch.json").write_text(
        json.dumps({"managed_snapshot": {"runtimes": [{"cell": str(cell_launch_pinned)}]}}),
        encoding="utf-8",
    )
    (receipt_dir / "grp.managed-transition-group.json").write_text(
        json.dumps(
            {
                "selected": {"reg1": {"runtimes": [{"cell": str(cell_tg_pinned)}]}},
                "rollback": None,
                "pending": None,
            }
        ),
        encoding="utf-8",
    )

    # Durable selection pins both selected and rollback cells even with NO live lease.
    sel_file = mr / ".retention" / "selections" / ("a" * 64 + ".json")
    sel_file.parent.mkdir(parents=True)
    sel_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "root": str(mr),
                "scope": {
                    "domain": local_domain,
                    "receipt_dir": str(receipt_dir),
                    "registration_id": "reg1",
                },
                "selected": {"cells": [{"cell": str(cell_selected)}]},
                "rollback": {"cells": [{"cell": str(cell_rollback)}]},
            }
        ),
        encoding="utf-8",
    )

    # Lease with dead leader PID 4242 whose POSIX process group still has children.
    lease_file = mr / ".retention" / "leases" / ("1" * 64 + ".json")
    lease_file.parent.mkdir(parents=True)
    lease_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "root": str(mr),
                "scope": {
                    "domain": local_domain,
                    "receipt_dir": str(receipt_dir),
                    "registration_id": "reg2",
                },
                "holder": {"pid": 4242, "domain": local_domain, "start_token": "tok"},
                "reference": {"cells": [{"cell": str(cell_pgid_live)}]},
                "role": "process",
            }
        ),
        encoding="utf-8",
    )

    # Bound ledger admission to verify oversized backlogs preserve existing timestamps.
    monkeypatch.setattr(legacy_runtime_prune_managed, "_MAX_OBSERVED_ENTRIES", 2)
    debris_dirs = []
    for idx in range(4):
        d = mr / ".deleting" / f"{idx:032x}"
        d.mkdir(parents=True)
        (d / "tmp.bin").write_bytes(b"y")
        _backdate(d, ancient)
        debris_dirs.append(d)

    scoped_lock = mr / f".materialize-{owner_id}.lock"
    scoped_lock.write_text("", encoding="ascii")
    os.utime(scoped_lock, (ancient, ancient))

    # Unknown/error group_exists outcome fails closed and preserves ALL cells.
    def failing_group(_pid: int) -> bool:
        raise OSError("unexpected process-group probe failure")

    prune_disposable_legacy_runtimes(
        home,
        selector="new",
        clock=lambda: t0,
        process_alive=lambda _pid: False,
        group_exists=failing_group,
        domain_source=lambda: local_domain,
    )
    assert cell_unreferenced.exists() and cell_pgid_live.exists()
    assert len(legacy_runtime_prune_managed._read_observed_ledger(mr)) == 2

    # Holding .materialize-<owner>.lock prevents cell detachment.
    t1 = t0 + DEFAULT_MIN_AGE_SECONDS + 60.0
    fd = _hold_exclusive_lock(scoped_lock)
    try:
        prune_disposable_legacy_runtimes(
            home,
            selector="new",
            clock=lambda: t1,
            process_alive=lambda _pid: False,
            group_exists=lambda pid: pid == 4242,
            domain_source=lambda: local_domain,
        )
        assert cell_unreferenced.exists()
        # The 2 debris entries admitted at t0 aged out and were reclaimed!
        assert sum(1 for d in debris_dirs if d.exists()) == 2
    finally:
        _release_exclusive_lock(fd)

    # With locks free and PID 4242's process group still alive:
    # - cell_unreferenced is detached under lock and deleted OUTSIDE .materialize.lock
    # - cell_selected, cell_rollback, cell_pgid_live, cell_launch_pinned, cell_tg_pinned, cell_v1
    #   are ALL preserved!
    real_unlink = legacy_runtime_prune_io._unlink_ordinary_file
    root_lock_free_during_cell_unlink: list[bool] = []

    def check_unlink(path: Path) -> None:
        if path.name == ".agent-dispatch-managed-runtime.json":
            assert not legacy_runtime_prune_io._is_file_locked(mr / ".materialize.lock")
            root_lock_free_during_cell_unlink.append(True)
        real_unlink(path)

    monkeypatch.setattr(legacy_runtime_prune_io, "_unlink_ordinary_file", check_unlink)
    summary = prune_disposable_legacy_runtimes(
        home,
        selector="new",
        clock=lambda: t1,
        process_alive=lambda _pid: False,
        group_exists=lambda pid: pid == 4242,
        domain_source=lambda: local_domain,
    )
    assert cell_unreferenced in summary.removed
    assert not cell_unreferenced.exists()
    assert cell_selected.exists()
    assert cell_rollback.exists()
    assert cell_pgid_live.exists()
    assert cell_launch_pinned.exists()
    assert cell_tg_pinned.exists()
    assert cell_v1.exists()
    assert root_lock_free_during_cell_unlink == [True]
    assert scoped_lock.exists()  # persistent lock file never unlinked

    # Malformed selection metadata fails closed and preserves even unreferenced cells.
    cell_extra = make_cell("8" * 40)
    sel_file.write_text("{corrupt", encoding="utf-8")
    prune_disposable_legacy_runtimes(
        home,
        selector="new",
        clock=lambda: t1,
        process_alive=lambda _pid: False,
        group_exists=lambda _pid: False,
        domain_source=lambda: local_domain,
    )
    assert cell_extra.exists()

    # Empty or missing scope.receipt_dir in selection or lease also fails closed!
    sel_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "root": str(mr),
                "scope": {"domain": local_domain, "receipt_dir": "", "registration_id": "reg1"},
                "selected": {"cells": [{"cell": str(cell_selected)}]},
                "rollback": None,
            }
        ),
        encoding="utf-8",
    )
    prune_disposable_legacy_runtimes(
        home,
        selector="new",
        clock=lambda: t1,
        process_alive=lambda _pid: False,
        group_exists=lambda _pid: False,
        domain_source=lambda: local_domain,
    )
    assert cell_extra.exists()


def test_cross_domain_transition_group_receipt_protects_cells_after_reboot(
    tmp_path: Path,
) -> None:
    """Foreign-domain selection/lease receipt dirs still protect transition-group snapshots."""
    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    ancient = now - (FAILED_MIN_AGE_SECONDS + 300)
    local_domain = "a" * 64
    prior_boot_domain = "f" * 64

    mr = home / ".agent-dispatch" / "managed-runtimes"
    owner_id = "c" * 16
    cell_pending = mr / "c" / owner_id / ("1" * 40)
    cell_selected = mr / "c" / owner_id / ("2" * 40)
    cell_orphan = mr / "c" / owner_id / ("3" * 40)
    for cell_path in (cell_pending, cell_selected, cell_orphan):
        cell_path.mkdir(parents=True)
        (cell_path / ".agent-dispatch-managed-runtime.json").write_text(
            json.dumps({"schema_version": 2}), encoding="utf-8"
        )
        _backdate(cell_path, ancient)

    foreign_receipt_dir = home / ".agent-dispatch" / "run" / "prior-boot"
    foreign_receipt_dir.mkdir(parents=True)
    (foreign_receipt_dir / "grp.managed-transition-group.json").write_text(
        json.dumps(
            {
                "selected": {"reg": {"runtimes": [{"cell": str(cell_selected)}]}},
                "rollback": None,
                "pending": {"reg": {"runtimes": [{"cell": str(cell_pending)}]}},
            }
        ),
        encoding="utf-8",
    )
    sel_file = mr / ".retention" / "selections" / ("b" * 64 + ".json")
    sel_file.parent.mkdir(parents=True)
    sel_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "root": str(mr),
                "scope": {
                    "domain": prior_boot_domain,
                    "receipt_dir": str(foreign_receipt_dir),
                    "registration_id": "reg",
                },
                "selected": {"cells": [{"cell": str(cell_selected)}]},
                "rollback": None,
            }
        ),
        encoding="utf-8",
    )

    summary = prune_disposable_legacy_runtimes(
        home,
        selector="new",
        clock=lambda: now,
        process_alive=lambda _pid: False,
        group_exists=lambda _pid: False,
        domain_source=lambda: local_domain,
    )
    assert cell_pending.exists()
    assert cell_selected.exists()
    assert not cell_orphan.exists()
    assert cell_orphan in summary.removed


def test_legacy_index_engine_honors_runtime_references_and_newest_complete_fallback(
    tmp_path: Path,
) -> None:
    """Preserve runtime-references.json pins, pending transactions, usable fallback, link-only .venv, and foreground engines."""
    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    old = now - (DEFAULT_MIN_AGE_SECONDS + 600)

    engine = home / ".agent-index" / "engine"
    v_old = engine / "versions" / "0.1.0"
    v_ref = engine / "versions" / "0.2.0"
    v_fallback = engine / "versions" / "0.3.0"
    v_broken_newest = engine / "versions" / "0.4.0"
    py_rel = Path("Scripts/python.exe") if sys.platform == "win32" else Path("bin/python")
    for version, directory, has_python in (
        ("0.1.0", v_old, True),
        ("0.2.0", v_ref, True),
        ("0.3.0", v_fallback, True),
        ("0.4.0", v_broken_newest, False),  # marker present, interpreter missing -> broken
    ):
        directory.mkdir(parents=True)
        (directory / ".install-complete.json").write_text(
            json.dumps({"version": version, "completed_at": "2026-01-01T00:00:00Z", "pid": 1}),
            encoding="utf-8",
        )
        if has_python:
            py_path = directory / py_rel
            py_path.parent.mkdir(parents=True, exist_ok=True)
            py_path.write_bytes(b"py")
        _backdate(directory, old)

    # Point current-version and last-known-good at missing slots so resolver skips broken 0.4.0
    # and falls back to usable 0.3.0!
    (engine / "current-version").write_text("0.9.9\n", encoding="utf-8")
    (engine / "last-known-good").write_text("0.9.8\n", encoding="utf-8")

    # Durable external-owner reference pins 0.2.0.
    refs_file = engine / "runtime-references.json"
    refs_file.write_text(
        json.dumps(
            {
                "schema": "copilot-extensions.runtime-references",
                "version": 1,
                "owners": {"external-owner": ["0.2.0"]},
            }
        ),
        encoding="utf-8",
    )

    summary = prune_disposable_legacy_runtimes(
        home,
        selector="new",
        clock=lambda: now,
        process_alive=lambda _pid: False,
        group_exists=lambda _pid: False,
        process_enumerator=lambda: [],
    )
    assert not v_old.exists()
    assert v_old in summary.removed
    assert v_ref.exists()  # pinned by runtime-references.json
    assert v_fallback.exists()  # usable newest-complete fallback preserved even though 0.4.0 has marker!

    # Pending reference transaction fails closed and preserves even an older unreferenced slot.
    v_tx = engine / "versions" / "0.1.5"
    v_tx.mkdir(parents=True)
    _backdate(v_tx, old)
    refs_file.write_text(
        json.dumps(
            {
                "schema": "copilot-extensions.runtime-references",
                "version": 2,
                "owners": {"external-owner": ["0.2.0"]},
                "transaction": {"owner": "external-owner", "token": "abc"},
            }
        ),
        encoding="utf-8",
    )
    prune_disposable_legacy_runtimes(
        home,
        selector="new",
        clock=lambda: now,
        process_alive=lambda _pid: False,
        group_exists=lambda _pid: False,
        process_enumerator=lambda: [],
    )
    assert v_tx.exists()


def test_legacy_index_engine_protects_dot_venv_link_selection_and_foreground_engine(
    tmp_path: Path,
) -> None:
    """Link-only `.venv -> versions/0.1.0` selection and foreground `.venv` engines are preserved."""
    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    old = now - (DEFAULT_MIN_AGE_SECONDS + 600)
    py_rel = Path("Scripts/python.exe") if sys.platform == "win32" else Path("bin/python")

    # 1. Link-only selection: no current-version file, `.venv` points at versions/0.1.0 while
    # a newer complete versions/0.2.0 also exists.
    engine = home / ".agent-index" / "engine"
    v_linked = engine / "versions" / "0.1.0"
    v_newer = engine / "versions" / "0.2.0"
    for version, directory in (("0.1.0", v_linked), ("0.2.0", v_newer)):
        directory.mkdir(parents=True)
        (directory / ".install-complete.json").write_text(
            json.dumps({"version": version, "completed_at": "2026-01-01T00:00:00Z", "pid": 1}),
            encoding="utf-8",
        )
        py_path = directory / py_rel
        py_path.parent.mkdir(parents=True, exist_ok=True)
        py_path.write_bytes(b"py")
        _backdate(directory, old)
    _create_junction_or_symlink(engine / ".venv", v_linked)

    prune_disposable_legacy_runtimes(
        home,
        selector="legacy",
        clock=lambda: now,
        process_alive=lambda _pid: False,
        group_exists=lambda _pid: False,
        process_enumerator=lambda: [],
    )
    assert v_linked.exists()  # protected via `.venv` link selection!
    assert v_newer.exists()

    # 2. Foreground engine running from pre-versioned `.venv` with NO engine.pid or running-version.json.
    home2 = tmp_path / "home2"
    home2.mkdir()
    engine2 = home2 / ".agent-index" / "engine"
    (engine2 / "versions" / "0.2.0").mkdir(parents=True)
    (engine2 / "current-version").write_text("0.2.0\n", encoding="utf-8")
    fg_venv = engine2 / ".venv"
    fg_py = fg_venv / py_rel
    fg_py.parent.mkdir(parents=True)
    fg_py.write_bytes(b"py")
    _backdate(fg_venv, old)

    fg_proc = footprint_migration_processes.ProcessInfo(
        pid=6060, parent=1, exe=str(fg_py), cmdline=f'"{fg_py}" -m agent_index_engine'
    )
    summary_fg = prune_disposable_legacy_runtimes(
        home2,
        selector="legacy",
        clock=lambda: now,
        process_alive=lambda pid: pid == 6060,
        group_exists=lambda _pid: False,
        process_enumerator=lambda: [fg_proc],
    )
    assert fg_venv.exists()
    assert any(item["reason"] == "active-process-consumer" for item in summary_fg.skipped)

    # 3. Version-slot candidates referenced by engine.sh or a foreground process (no PID marker)
    # are preserved, AND versions/ never contains .pruning so runtime.gc()/toss_incomplete() work.
    home3 = tmp_path / "home3"
    home3.mkdir()
    engine3 = home3 / ".agent-index" / "engine"
    v_launcher = engine3 / "versions" / "0.1.0"
    v_fg_slot = engine3 / "versions" / "0.1.5"
    v_reclaim = engine3 / "versions" / "0.1.2"
    v_newest = engine3 / "versions" / "0.2.0"
    for version, directory in (
        ("0.1.0", v_launcher),
        ("0.1.5", v_fg_slot),
        ("0.1.2", v_reclaim),
        ("0.2.0", v_newest),
    ):
        directory.mkdir(parents=True)
        (directory / ".install-complete.json").write_text(
            json.dumps({"version": version, "completed_at": "2026-01-01T00:00:00Z", "pid": 1}),
            encoding="utf-8",
        )
        py_path = directory / py_rel
        py_path.parent.mkdir(parents=True, exist_ok=True)
        py_path.write_bytes(b"py")
        _backdate(directory, old)
    (engine3 / "engine.sh").write_text(
        f'#!/usr/bin/env bash\nexec "{v_launcher / py_rel}" -m agent_index_engine\n',
        encoding="utf-8",
    )
    fg_slot_proc = footprint_migration_processes.ProcessInfo(
        pid=6161,
        parent=1,
        exe=str(v_fg_slot / py_rel),
        cmdline=f'"{v_fg_slot / py_rel}" "{v_fg_slot / "engine.py"}"',
    )
    summary3 = prune_disposable_legacy_runtimes(
        home3,
        selector="legacy",
        clock=lambda: now,
        process_alive=lambda pid: pid == 6161,
        group_exists=lambda _pid: False,
        process_enumerator=lambda: [fg_slot_proc],
    )
    assert v_launcher.exists()  # referenced by engine.sh
    assert v_fg_slot.exists()  # used by live foreground process without PID markers
    assert v_newest.exists()  # newest usable fallback
    assert not v_reclaim.exists() and v_reclaim in summary3.removed
    assert not (engine3 / "versions" / ".pruning").exists()
    runtime = legacy_runtime_prune._load_versioned_runtime()
    assert runtime is not None
    # Verify versioned_runtime.gc() and toss_incomplete() never trip on a .pruning dir in versions/.
    assert runtime.toss_incomplete(engine3) == []
    assert isinstance(runtime.gc(engine3, keep=["0.1.0", "0.1.5", "0.2.0"]), list)


def test_legacy_index_engine_preserves_rollback_generations_even_when_sibling_is_complete(
    tmp_path: Path,
) -> None:
    """Update-then-rollback regression: current, LKG, and dev survive on selector == 'new'."""
    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    old = now - (DEFAULT_MIN_AGE_SECONDS + 600)

    index_data = home / ".agent-index" / "data" / "corpus.sqlite3"
    index_data.parent.mkdir(parents=True)
    index_data.write_bytes(b"durable-index-data")

    engine = home / ".agent-index" / "engine"
    v_retired = engine / "versions" / "0.1.0"
    v_lkg = engine / "versions" / "0.1.9"
    v_curr = engine / "versions" / "0.2.0"
    v_dev = engine / "versions" / "dev"
    legacy_venv = engine / ".venv"
    for directory in (v_retired, v_lkg, v_curr, v_dev, legacy_venv):
        directory.mkdir(parents=True)
        (directory / "lib.py").write_text("x", encoding="utf-8")
        _backdate(directory, old)
    (engine / "current-version").write_text("0.2.0\n", encoding="utf-8")
    (engine / "last-known-good").write_text("0.1.9\n", encoding="utf-8")
    (engine / "engine.pid").write_text("7777\n", encoding="utf-8")

    # Complete sibling engine on new footprint.
    sibling = home / ".copilot-extensions" / "apps" / "agent-index-engine"
    (sibling / "versions" / "0.3.0").mkdir(parents=True)
    (sibling / "versions" / "0.3.0" / ".install-complete.json").write_text("{}", encoding="utf-8")
    (sibling / "current-version").write_text("0.3.0\n", encoding="utf-8")

    # Live engine PID preserves everything.
    prune_disposable_legacy_runtimes(
        home,
        selector="new",
        clock=lambda: now,
        process_alive=lambda pid: pid == 7777,
        group_exists=lambda _pid: False,
    )
    assert v_retired.exists() and legacy_venv.exists()

    # Dead PID on selector == "new" with complete sibling STILL preserves current, LKG, and dev
    # so footprint migrate --rollback always has a working legacy engine!
    summary = prune_disposable_legacy_runtimes(
        home,
        selector="new",
        clock=lambda: now,
        process_alive=lambda _pid: False,
        group_exists=lambda _pid: False,
    )
    assert set(summary.removed) == {v_retired, legacy_venv}
    assert not v_retired.exists()
    assert not legacy_venv.exists()
    assert v_curr.exists()
    assert v_lkg.exists()
    assert v_dev.exists()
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

    app_a = home / ".agent-dispatch"
    (app_a / "versions" / "1.0.0").mkdir(parents=True)
    _create_junction_or_symlink(app_a / ".venv.legacy-100", outside)

    app_b = home / ".agent-logger"
    (app_b / "versions" / "1.0.0").mkdir(parents=True)
    _create_junction_or_symlink(app_b / "snapshots", outside)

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

    app_locked = home / ".agent-logger"
    (app_locked / "versions" / "2.0.0").mkdir(parents=True)
    snap_locked = app_locked / "snapshots" / "1.0.0"
    snap_locked.mkdir(parents=True)
    _backdate(snap_locked, old)

    app_err = home / ".agent-dispatch"
    (app_err / "versions" / "2.0.0").mkdir(parents=True)
    snap_err = app_err / "snapshots" / "0.1.0"
    snap_err.mkdir(parents=True)
    (snap_err / "busy.pyd").write_bytes(b"locked")
    _backdate(snap_err, old)

    snap_ok = app_err / "snapshots" / "0.2.0"
    snap_ok.mkdir(parents=True)
    (snap_ok / "ok.txt").write_text("ok", encoding="utf-8")
    _backdate(snap_ok, old)

    real_unlink = legacy_runtime_prune_io._unlink_ordinary_file

    def failing_unlink(path: Path) -> None:
        if path.name == "busy.pyd":
            raise PermissionError("sharing violation")
        real_unlink(path)

    monkeypatch.setattr(legacy_runtime_prune_io, "_unlink_ordinary_file", failing_unlink)
    fd = _hold_exclusive_lock(app_locked / ".install.lock")
    try:
        summary = prune_disposable_legacy_runtimes(home, selector="legacy", clock=lambda: now)
    finally:
        _release_exclusive_lock(fd)

    assert snap_locked.exists()
    assert not snap_ok.exists()
    assert summary.removed == (snap_ok,)
    assert len(summary.errors) == 1
    assert any(item["reason"] == "active-install-lock" for item in summary.skipped)


def test_enforces_max_entries_and_deadline_during_scanning(tmp_path: Path) -> None:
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

    # Expire deadline while scanning snapshots/versions so nothing is removed.
    calls = {"count": 0}

    def expiring_clock() -> float:
        calls["count"] += 1
        return 50.0 if calls["count"] <= 3 else 999.0

    second = prune_disposable_legacy_runtimes(
        home,
        selector="legacy",
        clock=lambda: now,
        monotonic=expiring_clock,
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

    # Returned PruneSummary.errors must also be surfaced without failing the update.
    messages.clear()

    def prune_with_errors(
        target_home: Path, *, selector: str | None = None, **_kw: object
    ) -> legacy_runtime_prune.PruneSummary:
        return legacy_runtime_prune.PruneSummary(
            removed=(),
            skipped=(),
            errors=({"path": str(target_home / "locked-slot"), "error": "PermissionError: busy"},),
            budget_exhausted=False,
        )

    monkeypatch.setattr(
        legacy_runtime_prune, "prune_disposable_legacy_runtimes", prune_with_errors
    )
    rc2 = update_orchestration.run_update_steps(
        [], run_obj, version="1.0.0", fresh_manager=True  # type: ignore[arg-type]
    )
    assert rc2 == 0
    assert any("deferred 1 path(s)" in msg and "PermissionError: busy" in msg for msg in messages)


def test_snapshot_protected_by_live_process_and_launcher_reference(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    now = 1_800_000_000.0
    old = now - 3600.0
    app_root = home / ".agent-worktrees"
    (app_root / "versions" / "1.0.0").mkdir(parents=True)
    (app_root / "current-version").write_text("1.0.0\n", encoding="utf-8")
    snap_proc = app_root / "snapshots" / "0.1.0"
    snap_launcher = app_root / "snapshots" / "0.2.0"
    snap_free = app_root / "snapshots" / "0.3.0"
    for snap in (snap_proc, snap_launcher, snap_free):
        snap.mkdir(parents=True)
        payload = snap / "payload.py"
        payload.write_text("# payload\n", encoding="utf-8")
        _backdate(snap, old)
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (local_bin / "custom-wrapper").write_text(
        f"#!/bin/sh\nexec python '{snap_launcher}/payload.py'\n", encoding="utf-8"
    )
    summary = prune_disposable_legacy_runtimes(
        home,
        selector="legacy",
        clock=lambda: now,
        uv_on_path=lambda: None,
        process_enumerator=lambda: [
            footprint_migration_processes.ProcessInfo(
                pid=4242,
                parent=1,
                exe="/usr/bin/python3",
                cmdline=f"/usr/bin/python3 {snap_proc}/payload.py",
                argv=("/usr/bin/python3", f"{snap_proc}/payload.py"),
            )
        ],
        process_alive=lambda pid: pid == 4242,
    )
    assert snap_proc.exists()
    assert snap_launcher.exists()
    assert not snap_free.exists()
    assert any(
        entry["path"] == str(snap_proc) and entry["reason"] == "active-process-consumer"
        for entry in summary.skipped
    )
    assert any(
        entry["path"] == str(snap_launcher) and entry["reason"] == "referenced-by-launcher"
        for entry in summary.skipped
    )


def test_linux_proc_status_uid_retains_non_dumpable_and_unreadable_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from worktree_manager import legacy_runtime_prune_refs

    proc_root = tmp_path / "proc"
    # 1. Own non-dumpable process: status Uid matches 1000, exe/cmdline/cwd/environ unreadable.
    p_nondump = proc_root / "101"
    p_nondump.mkdir(parents=True)
    (p_nondump / "status").write_text(
        "Name:\tpython3\nUid:\t1000\t1000\t1000\t1000\n", encoding="utf-8"
    )
    (p_nondump / "stat").write_text("101 (python3) S 1 " + "0 " * 20, encoding="utf-8")

    # 2. Other-user process: Uid is 0 -> must be skipped.
    p_other = proc_root / "102"
    p_other.mkdir(parents=True)
    (p_other / "status").write_text("Name:\tsshd\nUid:\t0\t0\t0\t0\n", encoding="utf-8")
    (p_other / "stat").write_text("102 (sshd) S 1 " + "0 " * 20, encoding="utf-8")

    # 3. Unreadable status -> must fail closed as unknown attribution.
    p_unreadable = proc_root / "103"
    p_unreadable.mkdir(parents=True)
    unreadable_status = p_unreadable / "status"
    unreadable_status.write_text("Uid:\t1000\t1000\t1000\t1000\n", encoding="utf-8")

    real_read_text = Path.read_text

    def patched_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self == unreadable_status:
            raise PermissionError("EACCES")
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", patched_read_text)
    state = legacy_runtime_prune_io._RunState(
        home=tmp_path,
        now=1_800_000_000.0,
        monotonic=lambda: 0.0,
        deadline=60.0,
        max_entries=100,
        min_age_seconds=1800.0,
        uv_on_path=lambda: None,
        process_alive=lambda _pid: True,
        group_exists=lambda _pid: False,
        domain_source=lambda: "test",
        process_enumerator=None,
        removed=[],
        skipped=[],
        errors=[],
    )
    procs = legacy_runtime_prune_refs._enumerate_linux_proc(proc_root, 1000, state)
    assert procs is not None
    by_pid = {p.pid: p for p in procs}
    assert 101 in by_pid and by_pid[101].exe is None and by_pid[101].cmdline is None
    assert 102 not in by_pid
    assert 103 in by_pid and by_pid[103].exe is None and by_pid[103].cmdline is None


def test_posix_relative_and_path_launched_python_consumers_protected(
    tmp_path: Path,
) -> None:
    from worktree_manager import legacy_runtime_prune_refs

    proc_info = footprint_migration_processes.ProcessInfo
    home = tmp_path / "home"
    venv = home / ".agent-index" / ".venv.legacy-100"
    (venv / "bin").mkdir(parents=True)
    venv_py = venv / "bin" / "python"
    venv_py.write_text("#!/bin/sh\n", encoding="utf-8")
    sys_bin = tmp_path / "sysbin"
    sys_bin.mkdir(parents=True)
    sys_py = sys_bin / "python"
    sys_py.write_text("#!/bin/sh\n", encoding="utf-8")
    if sys.platform != "win32":
        venv_py.chmod(0o755)
        sys_py.chmod(0o755)

    def make_state(
        procs: list[footprint_migration_processes.ProcessInfo],
        meta: dict[int, tuple[str | None, dict[str, str] | None]] | None = None,
    ) -> legacy_runtime_prune_io._RunState:
        st = legacy_runtime_prune_io._RunState(
            home=home,
            now=1_800_000_000.0,
            monotonic=lambda: 0.0,
            deadline=60.0,
            max_entries=100,
            min_age_seconds=1800.0,
            uv_on_path=lambda: None,
            process_alive=lambda _pid: True,
            group_exists=lambda _pid: False,
            domain_source=lambda: "test",
            process_enumerator=lambda: procs,
            removed=[],
            skipped=[],
            errors=[],
        )
        if meta:
            st._linux_proc_meta.update(meta)
        return st

    # 1. Relative ./bin/python resolved against CWD matching venv -> protected.
    st_rel = make_state(
        [proc_info(201, 1, "/usr/bin/python3.11", "./bin/python -m agent_index", 0, ("./bin/python", "-m", "agent_index"))],
        meta={201: (str(venv), None)},
    )
    assert legacy_runtime_prune_refs._has_live_process_referencing_path(venv, st_rel)

    # 2. Relative ./bin/python WITHOUT CWD -> live Python unattributable -> fail closed.
    st_rel_nocwd = make_state(
        [proc_info(202, 1, "/usr/bin/python3.11", "./bin/python -m agent_index", 0, ("./bin/python", "-m", "agent_index"))]
    )
    assert legacy_runtime_prune_refs._has_live_process_referencing_path(venv, st_rel_nocwd)

    # 3. Bare PATH launch with activated venv in environ PATH -> protected.
    venv_path_env = (
        f"{venv / 'bin'}:{sys_bin}" if sys.platform != "win32" else "home/.agent-index/.venv.legacy-100/bin:sysbin"
    )
    st_path_venv = make_state(
        [proc_info(203, 1, "/usr/bin/python3.11", "python -m agent_index", 0, ("python", "-m", "agent_index"))],
        meta={203: (str(tmp_path), {"PATH": venv_path_env})},
    )
    assert legacy_runtime_prune_refs._has_live_process_referencing_path(venv, st_path_venv)

    # 4. Bare PATH launch WITHOUT readable environ -> live Python unattributable -> fail closed.
    st_path_noenv = make_state(
        [proc_info(204, 1, "/usr/bin/python3.11", "python -m agent_index", 0, ("python", "-m", "agent_index"))]
    )
    assert legacy_runtime_prune_refs._has_live_process_referencing_path(venv, st_path_noenv)

    # 5. Bare PATH launch positively attributed to unrelated system python -> NOT blocking.
    sys_path_env = str(sys_bin) if sys.platform != "win32" else "sysbin"
    st_path_sys = make_state(
        [proc_info(205, 1, "/usr/bin/python3.11", "python -m other_tool", 0, ("python", "-m", "other_tool"))],
        meta={205: (str(tmp_path), {"PATH": sys_path_env})},
    )
    assert not legacy_runtime_prune_refs._has_live_process_referencing_path(venv, st_path_sys)


def test_symlinked_launcher_protects_target_and_fails_closed_on_unreadable_reparse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from worktree_manager import footprint_migration_copy, legacy_runtime_prune_launchers

    home = tmp_path / "home"
    now = 1_800_000_000.0
    old = now - 3600.0
    app_root = home / ".agent-index"
    (app_root / "versions" / "1.0.0").mkdir(parents=True)
    legacy_venv = app_root / ".venv.legacy-100"
    (legacy_venv / "bin").mkdir(parents=True)
    target_bin = legacy_venv / "bin" / "agent-index"
    target_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    _backdate(legacy_venv, old)

    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    launcher = local_bin / "agent-index"
    launcher.write_text("placeholder", encoding="utf-8")

    # Simulate symlink launcher pointing into .venv.legacy-100 (works even without Windows
    # symlink privileges) and assert its target contents are never read.
    real_indirect = footprint_migration_copy.indirect
    real_readlink = os.readlink

    monkeypatch.setattr(
        legacy_runtime_prune_launchers,
        "indirect",
        lambda p: True if p == launcher else real_indirect(p),
    )

    def fake_readlink(p: str | os.PathLike[str]) -> str:
        if Path(p) == launcher:
            return str(target_bin)
        return real_readlink(p)

    monkeypatch.setattr(os, "readlink", fake_readlink)
    summary = prune_disposable_legacy_runtimes(
        home,
        selector="legacy",
        clock=lambda: now,
        uv_on_path=lambda: None,
        process_enumerator=lambda: [],
    )
    assert legacy_venv.exists()
    assert any(
        entry["path"] == str(legacy_venv) and entry["reason"] == "referenced-by-launcher"
        for entry in summary.skipped
    )

    # Unreadable reparse destination must also fail closed and protect the candidate.
    def failing_readlink(p: str | os.PathLike[str]) -> str:
        if Path(p) == launcher:
            raise PermissionError("cannot read reparse point")
        return real_readlink(p)

    monkeypatch.setattr(os, "readlink", failing_readlink)
    summary2 = prune_disposable_legacy_runtimes(
        home,
        selector="legacy",
        clock=lambda: now,
        uv_on_path=lambda: None,
        process_enumerator=lambda: [],
    )
    assert legacy_venv.exists()
    assert any(
        entry["path"] == str(legacy_venv) and entry["reason"] == "referenced-by-launcher"
        for entry in summary2.skipped
    )


def test_prepared_plugin_caches_keep_newest_per_plugin_and_preserve_leases(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    now = 1_800_000_000.0
    older = now - PREPARATION_MIN_AGE_SECONDS - 600.0
    newer = now - PREPARATION_MIN_AGE_SECONDS - 100.0

    # Active runtime-sources/prepared/<plugin>/<runtime-version> must keep newest per plugin.
    wm_new = home / ".copilot-extensions" / "apps" / "worktree-manager"
    plugin_prep = wm_new / "runtime-sources" / "prepared" / "worktree-manager"
    gen_old = plugin_prep / "1.0.0"
    gen_new = plugin_prep / "1.1.0"
    for gen, ts in ((gen_old, older), (gen_new, newer)):
        gen.mkdir(parents=True)
        (gen / "wheel.whl").write_text("whl", encoding="utf-8")
        _backdate(gen, ts)
    plugin_leases = plugin_prep / ".construction-leases"
    plugin_leases.mkdir(parents=True)
    lease_file = plugin_leases / "1.0.0.lock"
    lease_file.write_text("", encoding="utf-8")

    # Held plugin lease blocks active pruning of that plugin's prepared cache.
    with legacy_runtime_prune_io._try_hold_file_lock(lease_file, create=False) as locked:
        assert locked
        s_locked = prune_disposable_legacy_runtimes(
            home, selector="new", clock=lambda: now, uv_on_path=lambda: None, process_enumerator=lambda: []
        )
        assert gen_old.exists()
        assert gen_new.exists()
        assert any(
            entry["path"] == str(plugin_prep) and entry["reason"] == "active-construction-lease"
            for entry in s_locked.skipped
        )

    # Once released, older generation is pruned while newest generation and lease dir remain.
    prune_disposable_legacy_runtimes(
        home, selector="new", clock=lambda: now, uv_on_path=lambda: None, process_enumerator=lambda: []
    )
    assert not gen_old.exists()
    assert gen_new.exists()
    assert plugin_leases.exists()

    # Legacy cache reclamation under selector="new" must also respect prepared/<plugin>/.construction-leases.
    legacy_prep = home / ".worktree-manager" / "runtime-sources" / "prepared" / "agent-worktrees"
    legacy_payload = legacy_prep / "0.9.0"
    legacy_payload.mkdir(parents=True)
    (legacy_payload / "wheel.whl").write_text("whl", encoding="utf-8")
    _backdate(legacy_payload, older)
    legacy_leases = legacy_prep / ".construction-leases"
    legacy_leases.mkdir(parents=True)
    legacy_lock = legacy_leases / "0.9.0.lock"
    legacy_lock.write_text("", encoding="utf-8")
    with legacy_runtime_prune_io._try_hold_file_lock(legacy_lock, create=False) as locked2:
        assert locked2
        prune_disposable_legacy_runtimes(
            home, selector="new", clock=lambda: now, uv_on_path=lambda: None, process_enumerator=lambda: []
        )
        assert legacy_payload.exists()
        assert legacy_lock.exists()


def test_posix_path_lookup_skips_non_executable_and_resolves_relative_scripts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from worktree_manager import legacy_runtime_prune_refs

    proc_info = footprint_migration_processes.ProcessInfo
    home = tmp_path / "home"
    app_root = home / ".agent-worktrees"
    snap = app_root / "snapshots" / "0.1.0"
    snap.mkdir(parents=True)
    (snap / "payload.py").write_text("# payload\n", encoding="utf-8")

    # 1. PATH lookup must skip directories and non-executable files before venv's bin/python.
    bad_dir = tmp_path / "badbin"
    (bad_dir / "python").mkdir(parents=True)  # directory named python!
    nonexec_dir = tmp_path / "nonexec"
    nonexec_dir.mkdir(parents=True)
    nonexec_py = nonexec_dir / "python"
    nonexec_py.write_text("#!/bin/sh\n", encoding="utf-8")
    venv_dir = home / ".agent-index" / ".venv.legacy-200"
    (venv_dir / "bin").mkdir(parents=True)
    venv_py = venv_dir / "bin" / "python"
    venv_py.write_text("#!/bin/sh\n", encoding="utf-8")
    if sys.platform != "win32":
        nonexec_py.chmod(0o644)
        venv_py.chmod(0o755)
    else:
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(
            os,
            "access",
            lambda p, _mode: Path(str(p)).resolve() == venv_py.resolve(),
        )
    path_env = (
        f"{bad_dir}:{nonexec_dir}:{venv_dir / 'bin'}"
        if os.sep == "/"
        else "badbin:nonexec:home/.agent-index/.venv.legacy-200/bin"
    )
    resolved, ok = legacy_runtime_prune_refs._resolve_posix_path_lookup(
        "python", path_env, str(tmp_path)
    )
    assert ok and resolved is not None and Path(resolved).resolve() == venv_py.resolve()

    # 2. Relative script argument resolved against CWD protects snapshot; missing CWD fails closed.
    def make_state(
        procs: list[footprint_migration_processes.ProcessInfo],
        meta: dict[int, tuple[str | None, dict[str, str] | None]] | None = None,
    ) -> legacy_runtime_prune_io._RunState:
        st = legacy_runtime_prune_io._RunState(
            home=home,
            now=1_800_000_000.0,
            monotonic=lambda: 0.0,
            deadline=60.0,
            max_entries=100,
            min_age_seconds=1800.0,
            uv_on_path=lambda: None,
            process_alive=lambda _pid: True,
            group_exists=lambda _pid: False,
            domain_source=lambda: "test",
            process_enumerator=lambda: procs,
            removed=[],
            skipped=[],
            errors=[],
        )
        if meta:
            st._linux_proc_meta.update(meta)
        return st

    proc = proc_info(
        301, 1, "/usr/bin/python3", "/usr/bin/python3 snapshots/0.1.0/payload.py",
        0, ("/usr/bin/python3", "snapshots/0.1.0/payload.py"),
    )
    assert legacy_runtime_prune_refs._has_live_process_referencing_path(
        snap, make_state([proc], meta={301: (str(app_root), None)})
    )
    assert legacy_runtime_prune_refs._has_live_process_referencing_path(
        snap, make_state([proc])  # macOS ps-style census with no CWD -> fails closed
    )
    assert not legacy_runtime_prune_refs._has_live_process_referencing_path(
        snap, make_state([proc], meta={301: (str(tmp_path / "elsewhere"), None)})
    )


def test_engine_preversioned_venv_not_blocked_by_generic_dotvenv_in_resolver(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    now = 1_800_000_000.0
    old = now - 3600.0
    app_root = home / ".agent-index"
    engine_root = app_root / "engine"
    active_slot = engine_root / "versions" / "1.0.0"
    (active_slot / ".venv" / "bin").mkdir(parents=True)
    (active_slot / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
    (active_slot / ".install-complete.json").write_text(
        json.dumps({"version": "1.0.0", "completed_at": "2026-01-01T00:00:00Z", "pid": 1}),
        encoding="utf-8",
    )
    (engine_root / "current-version").write_text("1.0.0\n", encoding="utf-8")
    pre_venv = engine_root / ".venv"
    (pre_venv / "bin").mkdir(parents=True)
    (pre_venv / "bin" / "python").write_text("", encoding="utf-8")
    _backdate(pre_venv, old)

    # Standard resolve-runtime.sh mentions `.venv` in comments and `versions/$1/.venv`
    # but does NOT reference `engine/.venv` -> must NOT block pruning pre-versioned `.venv`.
    (app_root / "scripts").mkdir(parents=True)
    (app_root / "scripts" / "resolve-runtime.sh").write_text(
        '# Never resolves through a `venv`/`.venv` link\n'
        'for e in "$_rt_root/versions/$1/.venv"; do :; done\n',
        encoding="utf-8",
    )
    prune_disposable_legacy_runtimes(
        home, selector="legacy", clock=lambda: now, uv_on_path=lambda: None, process_enumerator=lambda: []
    )
    assert not pre_venv.exists()


def test_snapshot_defers_when_state_changes_before_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    now = 1_800_000_000.0
    old = now - 3600.0
    app_root = home / ".agent-worktrees"
    (app_root / "versions" / "1.0.0").mkdir(parents=True)
    (app_root / "current-version").write_text("1.0.0\n", encoding="utf-8")
    snap = app_root / "snapshots" / "0.1.0"
    snap.mkdir(parents=True)
    (snap / "payload.py").write_text("# payload\n", encoding="utf-8")
    _backdate(snap, old)

    calls = {"count": 0}
    real_fp = legacy_runtime_prune_io._stat_fingerprint

    def mutating_fp(paths: tuple[Path, ...]) -> tuple[tuple[int, int, int, int] | None, ...] | None:
        calls["count"] += 1
        if calls["count"] == 2:
            # Simulate a concurrent redirect publication right before lock acquisition.
            (app_root / "payload-dir").write_text(str(snap) + "\n", encoding="utf-8")
        return real_fp(paths)

    monkeypatch.setattr(legacy_runtime_prune, "_stat_fingerprint", mutating_fp)
    summary = prune_disposable_legacy_runtimes(
        home, selector="legacy", clock=lambda: now, uv_on_path=lambda: None, process_enumerator=lambda: []
    )
    assert snap.exists()
    assert any(
        entry["path"] == str(snap) and entry["reason"] == "state-changed-before-lock"
        for entry in summary.skipped
    )


def test_windows_python_or_shell_without_cmdline_fails_closed(tmp_path: Path) -> None:
    from worktree_manager import legacy_runtime_prune_refs

    proc_info = footprint_migration_processes.ProcessInfo
    home = tmp_path / "home"
    target = home / ".agent-worktrees" / "snapshots" / "0.1.0"
    target.mkdir(parents=True)

    def make_state(procs: list[footprint_migration_processes.ProcessInfo]) -> legacy_runtime_prune_io._RunState:
        return legacy_runtime_prune_io._RunState(
            home=home,
            now=1_800_000_000.0,
            monotonic=lambda: 0.0,
            deadline=60.0,
            max_entries=100,
            min_age_seconds=1800.0,
            uv_on_path=lambda: None,
            process_alive=lambda _pid: True,
            group_exists=lambda _pid: False,
            domain_source=lambda: "test",
            process_enumerator=lambda: procs,
            removed=[],
            skipped=[],
            errors=[],
        )

    # Live Windows python.exe or pwsh.exe with unreadable cmdline must fail closed.
    assert legacy_runtime_prune_refs._has_live_process_referencing_path(
        target, make_state([proc_info(501, 1, r"C:\Python311\python.exe", None)])
    )
    assert legacy_runtime_prune_refs._has_live_process_referencing_path(
        target, make_state([proc_info(502, 1, r"C:\Program Files\PowerShell\7\pwsh.exe", None)])
    )
    # Unrelated OS service binary without cmdline does not block pruning.
    assert not legacy_runtime_prune_refs._has_live_process_referencing_path(
        target, make_state([proc_info(503, 1, r"C:\Windows\System32\svchost.exe", None)])
    )


def test_linux_proc_skips_zombie_processes(tmp_path: Path) -> None:
    from worktree_manager import legacy_runtime_prune_refs

    proc_root = tmp_path / "proc"
    zombie = proc_root / "601"
    zombie.mkdir(parents=True)
    (zombie / "status").write_text("Name:\tdefunct\nUid:\t1000\t1000\t1000\t1000\n", encoding="utf-8")
    (zombie / "stat").write_text("601 (defunct) Z 1 " + "0 " * 20, encoding="utf-8")

    state = legacy_runtime_prune_io._RunState(
        home=tmp_path,
        now=1_800_000_000.0,
        monotonic=lambda: 0.0,
        deadline=60.0,
        max_entries=100,
        min_age_seconds=1800.0,
        uv_on_path=lambda: None,
        process_alive=lambda _pid: True,
        group_exists=lambda _pid: False,
        domain_source=lambda: "test",
        process_enumerator=None,
        removed=[],
        skipped=[],
        errors=[],
    )
    procs = legacy_runtime_prune_refs._enumerate_linux_proc(proc_root, 1000, state)
    assert procs == []


def test_nested_dot_venv_posix_symlinks_allowed_during_slot_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slot = tmp_path / "slot"
    nested_bin = slot / ".venv" / "bin"
    nested_bin.mkdir(parents=True)
    nested_lib = slot / ".venv" / "lib"
    nested_lib.mkdir(parents=True)
    py_link = nested_bin / "python3"
    lib64_link = slot / ".venv" / "lib64"
    escape_link = slot / ".venv" / "escape"

    if sys.platform != "win32":
        py_link.symlink_to("/usr/bin/python3")
        lib64_link.symlink_to("lib")
        escape_link.symlink_to("/etc")
    else:
        monkeypatch.setattr(sys, "platform", "linux")
        real_readlink = os.readlink

        def fake_readlink(p: str | os.PathLike[str]) -> str:
            if Path(p) == lib64_link:
                return "lib"
            if Path(p) == escape_link:
                return "/etc"
            return real_readlink(p)

        monkeypatch.setattr(os, "readlink", fake_readlink)

    assert legacy_runtime_prune_io._is_allowed_posix_venv_link(slot, py_link)
    assert legacy_runtime_prune_io._is_allowed_posix_venv_link(slot, lib64_link)
    assert not legacy_runtime_prune_io._is_allowed_posix_venv_link(slot, escape_link)


def _write_complete_slot(app_root: Path, version: str, timestamp: float) -> Path:
    slot = app_root / "versions" / version
    py_dir = slot / ".venv" / ("Scripts" if sys.platform == "win32" else "bin")
    py_dir.mkdir(parents=True, exist_ok=True)
    (py_dir / ("python.exe" if sys.platform == "win32" else "python")).write_bytes(b"py")
    (slot / ".install-complete.json").write_text(
        json.dumps({"version": version, "completed_at": "2026-01-01T00:00:00Z", "pid": 1}),
        encoding="utf-8",
    )
    _backdate(slot, timestamp)
    return slot


def test_two_slot_auto_retention_prunes_retired_app_slots_and_preserves_protected_slots(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    old = now - (DEFAULT_MIN_AGE_SECONDS + 600)
    recent = now - 60

    app = home / ".copilot-extensions" / "apps" / "worktree-manager"
    slot_curr = _write_complete_slot(app, "0.21.2", old)
    slot_lkg = _write_complete_slot(app, "0.21.1", old)
    slot_dev = _write_complete_slot(app, "dev", old)
    slot_ref = _write_complete_slot(app, "0.20.9", old)
    slot_live = _write_complete_slot(app, "0.20.8", old)
    slot_young = _write_complete_slot(app, "0.20.7", recent)
    slot_ret1 = _write_complete_slot(app, "0.20.1", old - 300)
    slot_ret2 = _write_complete_slot(app, "0.20.2", old - 100)

    (app / "current-version").write_text("0.21.2\n", encoding="utf-8")
    (app / "last-known-good").write_text("0.21.1\n", encoding="utf-8")
    (app / "runtime-references.json").write_text(
        json.dumps({"schema": "copilot-extensions.runtime-references", "version": 1, "owners": {"holder": ["0.20.9"]}}),
        encoding="utf-8",
    )
    (app / "running-version.json").write_text(
        json.dumps({"version": "0.20.8", "pid": 424242}),
        encoding="utf-8",
    )
    snap_ret1 = app / "snapshots" / "0.20.1"
    snap_ret1.mkdir(parents=True)
    (snap_ret1 / "payload.py").write_text("retired", encoding="utf-8")
    _backdate(snap_ret1, old)

    summary = prune_disposable_legacy_runtimes(
        home,
        selector="new",
        clock=lambda: now,
        uv_on_path=lambda: None,
        process_alive=lambda pid: pid == 424242,
        group_exists=lambda _pid: False,
        process_enumerator=lambda: [],
    )

    assert set(summary.removed) == {slot_ret1, slot_ret2, snap_ret1}
    assert not slot_ret1.exists()
    assert not slot_ret2.exists()
    assert not snap_ret1.exists()
    for preserved in (slot_curr, slot_lkg, slot_dev, slot_ref, slot_live, slot_young):
        assert preserved.exists(), f"expected {preserved.name} to be preserved"


def test_two_slot_auto_retention_respects_leases_incomplete_current_and_ssh_carriers(
    tmp_path: Path,
) -> None:
    runtime = legacy_runtime_prune._load_versioned_runtime()
    assert runtime is not None

    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    old = now - (DEFAULT_MIN_AGE_SECONDS + 600)

    # 1. Active retention and construction leases protect retired slots until released.
    app = home / ".copilot-extensions" / "apps" / "agent-worktrees"
    _write_complete_slot(app, "1.53.11", old)
    _write_complete_slot(app, "1.53.8", old)
    slot_retained = _write_complete_slot(app, "1.50.13", old)
    slot_constructing = _write_complete_slot(app, "1.47.0", old)
    (app / "current-version").write_text("1.53.11\n", encoding="utf-8")
    (app / "last-known-good").write_text("1.53.8\n", encoding="utf-8")

    with (
        runtime.retention_lease(app, "1.50.13", require_installed=False, timeout=5),
        runtime.construction_lease(app, "1.47.0", timeout=5),
    ):
        held_summary = prune_disposable_legacy_runtimes(
            home, selector="new", clock=lambda: now, uv_on_path=lambda: None, process_enumerator=lambda: []
        )
    assert slot_retained.exists()
    assert slot_constructing.exists()
    assert any(item["reason"] == "active-runtime-lease" for item in held_summary.skipped)

    released_summary = prune_disposable_legacy_runtimes(
        home, selector="new", clock=lambda: now, uv_on_path=lambda: None, process_enumerator=lambda: []
    )
    assert {slot_retained, slot_constructing} <= set(released_summary.removed)
    assert not (app / "versions" / ".construction-leases").exists()
    assert runtime.list_versions(app) == ["1.53.8", "1.53.11"]

    # 2. Incomplete current-version fails closed and preserves retired slots.
    broken = home / ".copilot-extensions" / "apps" / "agent-bridge"
    (broken / "versions" / "0.25.8").mkdir(parents=True)  # missing .install-complete.json
    slot_old_bridge = _write_complete_slot(broken, "0.22.5", old)
    (broken / "current-version").write_text("0.25.8\n", encoding="utf-8")

    # 3. SSH carriers are never pruned.
    ssh = home / ".copilot-extensions" / "apps" / "agent-ssh"
    _write_complete_slot(ssh, "1.2.0", old)
    _write_complete_slot(ssh, "1.1.0", old)
    slot_old_ssh = _write_complete_slot(ssh, "1.0.0", old)
    (ssh / "current-version").write_text("1.2.0\n", encoding="utf-8")
    (ssh / "last-known-good").write_text("1.1.0\n", encoding="utf-8")

    summary_guard = prune_disposable_legacy_runtimes(
        home, selector="new", clock=lambda: now, uv_on_path=lambda: None, process_enumerator=lambda: []
    )
    assert slot_old_bridge.exists()
    assert slot_old_ssh.exists()
    assert summary_guard.removed == ()


def test_two_slot_auto_retention_prefix_launcher_single_census_and_refreshed_age(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import legacy_runtime_prune_slots

    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    old = now - (DEFAULT_MIN_AGE_SECONDS + 600)

    app = home / ".copilot-extensions" / "apps" / "agent-logger"
    _write_complete_slot(app, "1.2.30", old)
    _write_complete_slot(app, "1.2.29", old)
    slot_prefix = _write_complete_slot(app, "1.2.3", old - 300)
    slot_extra1 = _write_complete_slot(app, "1.1.0", old - 200)
    slot_extra2 = _write_complete_slot(app, "1.0.0", old - 100)
    (app / "current-version").write_text("1.2.30\n", encoding="utf-8")
    (app / "last-known-good").write_text("1.2.29\n", encoding="utf-8")

    # Launcher referencing 1.2.30 must NOT block pruning retired prefix-sibling 1.2.3.
    (app / "bin").mkdir(parents=True, exist_ok=True)
    (app / "bin" / "agent-logger.sh").write_text(
        f'#!/bin/sh\nexec "{app / "versions" / "1.2.30" / ".venv" / "bin" / "python"}" "$@"\n',
        encoding="utf-8",
    )

    census_calls = {"count": 0}

    def _counting_enum() -> list[footprint_migration_processes.ProcessInfo]:
        census_calls["count"] += 1
        return []

    summary = prune_disposable_legacy_runtimes(
        home,
        selector="new",
        clock=lambda: now,
        uv_on_path=lambda: None,
        process_enumerator=_counting_enum,
    )
    assert set(summary.removed) == {slot_prefix, slot_extra1, slot_extra2}
    assert not slot_prefix.exists()
    assert census_calls["count"] == 1

    # Slot refreshed right before before_fp must be skipped when age is rechecked after before_fp.
    slot_refreshed = _write_complete_slot(app, "0.9.0", old)
    real_fp = legacy_runtime_prune_io._stat_fingerprint

    def _refresh_before_fp(paths: tuple[Path, ...]) -> tuple[tuple[int, int, int, int] | None, ...] | None:
        if slot_refreshed in paths:
            _backdate(slot_refreshed, now - 10)
        return real_fp(paths)

    monkeypatch.setattr(legacy_runtime_prune_slots, "_stat_fingerprint", _refresh_before_fp)
    summary2 = prune_disposable_legacy_runtimes(
        home,
        selector="new",
        clock=lambda: now,
        uv_on_path=lambda: None,
        process_enumerator=lambda: [],
    )
    assert slot_refreshed.exists()
    assert summary2.removed == ()


def test_two_slot_auto_retention_supports_short_slots(tmp_path: Path) -> None:
    runtime = legacy_runtime_prune._load_versioned_runtime()
    assert runtime is not None
    short_mod = runtime._runtime_component("_short_runtime_slot")

    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    old = now - (DEFAULT_MIN_AGE_SECONDS + 600)

    app = home / ".copilot-extensions" / "apps" / "agent-bridge"

    def _write_short_slot(logical: str, ts: float) -> Path:
        phys = str(short_mod.short_runtime_name(logical))
        slot: Path = app / "versions" / phys
        py_dir = slot / ".venv" / ("Scripts" if sys.platform == "win32" else "bin")
        py_dir.mkdir(parents=True, exist_ok=True)
        (py_dir / ("python.exe" if sys.platform == "win32" else "python")).write_bytes(b"py")
        (slot / short_mod.SHORT_RUNTIME_OWNERSHIP_FILE).write_text(
            json.dumps({
                "schema": short_mod._SHORT_RUNTIME_SCHEMA,
                "version": 1,
                "runtime": {
                    "version": logical,
                    "root": str(slot.resolve()),
                },
            }),
            encoding="utf-8",
        )
        (slot / ".install-complete.json").write_text(
            json.dumps({"version": logical, "completed_at": "2026-01-01T00:00:00Z", "pid": 1}),
            encoding="utf-8",
        )
        _backdate(slot, ts)
        return slot

    v_newest_unselected = "0.26.0-dev1+source.dddddddddddddddddddddddddddddddddddddddd.4444444444444444"
    v_curr = "0.25.8-dev1+source.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.1111111111111111"
    v_lkg = "0.23.29-dev1+source.bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.2222222222222222"
    v_ret = "0.22.5-dev1+source.cccccccccccccccccccccccccccccccccccccccc.3333333333333333"

    slot_newest = _write_short_slot(v_newest_unselected, old)
    slot_curr = _write_short_slot(v_curr, old)
    slot_lkg = _write_short_slot(v_lkg, old)
    slot_ret = _write_short_slot(v_ret, old - 200)
    (app / "current-version").write_text(v_curr + "\n", encoding="utf-8")
    (app / "last-known-good").write_text(v_lkg + "\n", encoding="utf-8")

    summary = prune_disposable_legacy_runtimes(
        home, selector="new", clock=lambda: now, uv_on_path=lambda: None, process_enumerator=lambda: []
    )
    assert set(summary.removed) == {slot_ret}
    assert slot_newest.exists()
    assert slot_curr.exists()
    assert slot_lkg.exists()
    assert not slot_ret.exists()


def test_two_slot_auto_retention_normalizes_live_marker_and_rejects_nonregular_selector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    now = time.time()
    old = now - (DEFAULT_MIN_AGE_SECONDS + 600)

    # 1. Live marker '1.2.3.dev1' protects slot '1.2.3-dev1' even with empty OS process census.
    app = home / ".copilot-extensions" / "apps" / "agent-vault"
    _write_complete_slot(app, "1.3.0", old)
    _write_complete_slot(app, "1.2.9", old)
    slot_norm = _write_complete_slot(app, "1.2.3-dev1", old - 200)
    slot_ret = _write_complete_slot(app, "1.0.0", old - 300)
    (app / "current-version").write_text("1.3.0\n", encoding="utf-8")
    (app / "last-known-good").write_text("1.2.9\n", encoding="utf-8")
    (app / "running-version.json").write_text(
        json.dumps({"version": "1.2.3.dev1", "pid": 515151}),
        encoding="utf-8",
    )
    summary = prune_disposable_legacy_runtimes(
        home,
        selector="new",
        clock=lambda: now,
        uv_on_path=lambda: None,
        process_alive=lambda pid: pid == 515151,
        group_exists=lambda _pid: False,
        process_enumerator=lambda: [],
    )
    assert set(summary.removed) == {slot_ret}
    assert slot_norm.exists()

    # 2. Non-regular selector fails closed BEFORE invoking runtime._gc_protected_versions.
    app_bad = home / ".copilot-extensions" / "apps" / "agent-mcp"
    _write_complete_slot(app_bad, "2.0.0", old)
    slot_keep = _write_complete_slot(app_bad, "1.0.0", old - 200)
    (app_bad / "current-version").write_text("2.0.0\n", encoding="utf-8")
    (app_bad / "last-known-good").mkdir()  # non-regular file at selector path

    real_runtime = legacy_runtime_prune._load_versioned_runtime()
    assert real_runtime is not None
    gc_calls = {"count": 0}
    orig_gc_protected = real_runtime._gc_protected_versions

    def _spy_gc_protected(root: Path, *args: object, **kwargs: object) -> object:
        if root == app_bad:
            gc_calls["count"] += 1
        return orig_gc_protected(root, *args, **kwargs)

    monkeypatch.setattr(real_runtime, "_gc_protected_versions", _spy_gc_protected)
    monkeypatch.setattr(legacy_runtime_prune, "_load_versioned_runtime", lambda: real_runtime)

    summary_bad = prune_disposable_legacy_runtimes(
        home,
        selector="new",
        clock=lambda: now,
        uv_on_path=lambda: None,
        process_alive=lambda pid: pid == 515151,
        group_exists=lambda _pid: False,
        process_enumerator=lambda: [],
    )
    assert gc_calls["count"] == 0
    assert slot_keep.exists()
    assert summary_bad.removed == ()



def test_engine_slot_defers_when_running_version_marker_appears_before_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    now = 1_800_000_000.0
    old = now - 3600.0
    engine_root = home / ".agent-index" / "engine"
    for ver in ("0.1.0", "1.0.0"):
        slot = engine_root / "versions" / ver
        (slot / ".venv" / "bin").mkdir(parents=True)
        (slot / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
        (slot / ".install-complete.json").write_text(
            json.dumps({"version": ver, "completed_at": "2026-01-01T00:00:00Z", "pid": 1}),
            encoding="utf-8",
        )
        _backdate(slot, old)
    (engine_root / "current-version").write_text("1.0.0\n", encoding="utf-8")

    calls = {"count": 0}
    real_fp = legacy_runtime_prune_io._stat_fingerprint

    def mutating_fp(paths: tuple[Path, ...]) -> tuple[tuple[int, int, int, int] | None, ...] | None:
        calls["count"] += 1
        if calls["count"] == 2:
            (engine_root / "running-version.json").write_text(
                json.dumps({"pid": 99999, "version": "0.1.0"}), encoding="utf-8"
            )
        return real_fp(paths)

    monkeypatch.setattr(legacy_runtime_prune, "_stat_fingerprint", mutating_fp)
    summary = prune_disposable_legacy_runtimes(
        home,
        selector="legacy",
        clock=lambda: now,
        uv_on_path=lambda: None,
        process_enumerator=lambda: [],
        process_alive=lambda pid: pid == 99999,
    )
    assert (engine_root / "versions" / "0.1.0").exists()
    assert any(
        entry["path"] == str(engine_root / "versions" / "0.1.0")
        and entry["reason"] == "state-changed-before-lock"
        for entry in summary.skipped
    )


def test_unattributed_module_python_and_oversized_text_launcher_fail_closed(
    tmp_path: Path,
) -> None:
    from worktree_manager import legacy_runtime_prune_refs

    proc_info = footprint_migration_processes.ProcessInfo
    home = tmp_path / "home"
    now = 1_800_000_000.0
    old = now - 3600.0
    app_root = home / ".agent-worktrees"
    (app_root / "versions" / "1.0.0").mkdir(parents=True)
    (app_root / "current-version").write_text("1.0.0\n", encoding="utf-8")
    snap = app_root / "snapshots" / "0.1.0"
    snap.mkdir(parents=True)
    (snap / "worker.py").write_text("# worker\n", encoding="utf-8")
    _backdate(snap, old)

    # 1. Live /usr/bin/python3 -m worker without CWD/env evidence (e.g. macOS ps) fails closed.
    summary_mod = prune_disposable_legacy_runtimes(
        home,
        selector="legacy",
        clock=lambda: now,
        uv_on_path=lambda: None,
        process_enumerator=lambda: [
            proc_info(701, 1, "/usr/bin/python3", "/usr/bin/python3 -m worker", 0, ("/usr/bin/python3", "-m", "worker"))
        ],
        process_alive=lambda pid: pid == 701,
    )
    assert snap.exists()
    assert any(
        entry["path"] == str(snap) and entry["reason"] == "active-process-consumer"
        for entry in summary_mod.skipped
    )

    # 2. Large compiled binary (>256 KiB ELF/PE) in ~/.local/bin does NOT block pruning,
    #    whereas an oversized text script (>256 KiB) DOES fail closed and protect the snapshot.
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    big_binary = local_bin / "external-cli"
    big_binary.write_bytes(b"\x7fELF" + b"\x00" * (legacy_runtime_prune_refs._MAX_LAUNCHER_BYTES + 64))
    big_script = local_bin / "huge-wrapper.sh"
    big_script.write_text(
        "#!/bin/sh\n" + ("#" * (legacy_runtime_prune_refs._MAX_LAUNCHER_BYTES + 64)),
        encoding="utf-8",
    )

    summary_big_script = prune_disposable_legacy_runtimes(
        home,
        selector="legacy",
        clock=lambda: now,
        uv_on_path=lambda: None,
        process_enumerator=lambda: [],
    )
    assert snap.exists()
    assert any(
        entry["path"] == str(snap) and entry["reason"] == "referenced-by-launcher"
        for entry in summary_big_script.skipped
    )

    # Remove only the oversized text script; the large ELF binary alone must NOT block pruning.
    big_script.unlink()
    prune_disposable_legacy_runtimes(
        home,
        selector="legacy",
        clock=lambda: now,
        uv_on_path=lambda: None,
        process_enumerator=lambda: [],
    )
    assert not snap.exists()


def test_windows_python_relative_script_without_cwd_fails_closed(tmp_path: Path) -> None:
    from worktree_manager import legacy_runtime_prune_refs

    proc_info = footprint_migration_processes.ProcessInfo
    home = tmp_path / "home"
    snap = home / ".agent-worktrees" / "snapshots" / "0.1.0"
    snap.mkdir(parents=True)
    (snap / "worker.py").write_text("# worker\n", encoding="utf-8")

    def make_state(
        procs: list[footprint_migration_processes.ProcessInfo],
        meta: dict[int, tuple[str | None, dict[str, str] | None]] | None = None,
    ) -> legacy_runtime_prune_io._RunState:
        st = legacy_runtime_prune_io._RunState(
            home=home,
            now=1_800_000_000.0,
            monotonic=lambda: 0.0,
            deadline=60.0,
            max_entries=100,
            min_age_seconds=1800.0,
            uv_on_path=lambda: None,
            process_alive=lambda _pid: True,
            group_exists=lambda _pid: False,
            domain_source=lambda: "test",
            process_enumerator=lambda: procs,
            removed=[],
            skipped=[],
            errors=[],
        )
        if meta:
            st._linux_proc_meta.update(meta)
        return st

    win_rel = proc_info(801, 1, r"C:\Python311\python.exe", r"C:\Python311\python.exe worker.py")
    assert legacy_runtime_prune_refs._has_live_process_referencing_path(
        snap, make_state([win_rel])  # no CWD attribution -> fails closed on Windows too
    )
    assert legacy_runtime_prune_refs._has_live_process_referencing_path(
        snap, make_state([win_rel], meta={801: (str(snap), {})})
    )
    assert not legacy_runtime_prune_refs._has_live_process_referencing_path(
        snap, make_state([win_rel], meta={801: (str(tmp_path / "other"), {})})
    )


def test_in_place_launcher_rewrite_before_lock_defers_snapshot_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from worktree_manager import legacy_runtime_prune_launchers

    home = tmp_path / "home"
    now = 1_800_000_000.0
    old = now - 3600.0
    app_root = home / ".agent-worktrees"
    (app_root / "versions" / "1.0.0").mkdir(parents=True)
    (app_root / "current-version").write_text("1.0.0\n", encoding="utf-8")
    snap = app_root / "snapshots" / "0.1.0"
    snap.mkdir(parents=True)
    (snap / "payload.py").write_text("# payload\n", encoding="utf-8")
    _backdate(snap, old)

    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    wrapper = local_bin / "tool.sh"
    wrapper.write_text("#!/bin/sh\necho unrelated\n", encoding="utf-8")

    real_reval = legacy_runtime_prune_launchers._revalidate_launcher_fingerprint

    def mutating_reval(
        before: legacy_runtime_prune_launchers._LauncherFingerprint,
        st: legacy_runtime_prune_io._RunState,
    ) -> bool:
        # In-place rewrite right before locked revalidation (parent dir mtime unchanged).
        wrapper.write_text(f"#!/bin/sh\nexec python '{snap}/payload.py'\n", encoding="utf-8")
        return real_reval(before, st)

    monkeypatch.setattr(legacy_runtime_prune, "_revalidate_launcher_fingerprint", mutating_reval)
    summary = prune_disposable_legacy_runtimes(
        home, selector="legacy", clock=lambda: now, uv_on_path=lambda: None, process_enumerator=lambda: []
    )
    assert snap.exists()
    assert any(
        entry["path"] == str(snap) and entry["reason"] == "state-changed-before-lock"
        for entry in summary.skipped
    )


def test_legacy_cell_detach_holds_owner_and_root_locks_during_os_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    now = 1_800_000_000.0
    old = now - 7200.0
    mr = home / ".agent-dispatch" / "managed-runtimes"
    owner = "a" * 16
    cell = mr / "c" / owner / ("1" * 40)
    cell.mkdir(parents=True)
    (cell / ".agent-dispatch-managed-runtime.json").write_text(
        json.dumps({"schema_version": 2, "runtime_id": "1" * 40}), encoding="utf-8"
    )
    _backdate(cell, old)

    observed_locks: list[tuple[bool, bool]] = []
    real_replace = os.replace

    def check_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(src) == cell:
            observed_locks.append(
                (
                    legacy_runtime_prune_io._is_file_locked(mr / f".materialize-{owner}.lock"),
                    legacy_runtime_prune_io._is_file_locked(mr / ".materialize.lock"),
                )
            )
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", check_replace)
    prune_disposable_legacy_runtimes(
        home, selector="new", clock=lambda: now, uv_on_path=lambda: None, process_enumerator=lambda: []
    )
    assert not cell.exists()
    assert observed_locks == [(True, True)]


def test_engine_preversioned_venv_protected_by_var_relative_and_join_path_launchers(
    tmp_path: Path,
) -> None:
    now = 1_800_000_000.0
    old = now - 3600.0

    for idx, (script_name, content) in enumerate(
        (
            ("engine.sh", '#!/usr/bin/env bash\nexec "$ENGINE_HOME/.venv/bin/python" -m srv\n'),
            ("engine.ps1", '$py = Join-Path (Join-Path $PSScriptRoot ".venv") "Scripts\\python.exe"\n'),
        )
    ):
        home = tmp_path / f"h{idx}"
        engine_root = home / ".agent-index" / "engine"
        active_slot = engine_root / "versions" / "1.0.0"
        (active_slot / ".venv" / "bin").mkdir(parents=True)
        (active_slot / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
        (active_slot / ".install-complete.json").write_text(
            json.dumps({"version": "1.0.0", "completed_at": "2026-01-01T00:00:00Z", "pid": 1}),
            encoding="utf-8",
        )
        (engine_root / "current-version").write_text("1.0.0\n", encoding="utf-8")
        pre_venv = engine_root / ".venv"
        (pre_venv / "bin").mkdir(parents=True)
        (pre_venv / "bin" / "python").write_text("", encoding="utf-8")
        _backdate(pre_venv, old)
        (engine_root / script_name).write_text(content, encoding="utf-8")

        summary = prune_disposable_legacy_runtimes(
            home,
            selector="legacy",
            clock=lambda: now,
            uv_on_path=lambda: None,
            process_enumerator=lambda: [],
        )
        assert pre_venv.exists()
        assert any(
            entry["path"] == str(pre_venv) and entry["reason"] == "referenced-by-launcher"
            for entry in summary.skipped
        )


def test_attached_python_flags_and_relative_shell_scripts_protect_snapshots(
    tmp_path: Path,
) -> None:
    from worktree_manager import legacy_runtime_prune_refs

    proc_info = footprint_migration_processes.ProcessInfo
    home = tmp_path / "home"
    app_root = home / ".agent-worktrees"
    snap = app_root / "snapshots" / "0.1.0"
    snap.mkdir(parents=True)
    (snap / "worker.sh").write_text("#!/bin/sh\n", encoding="utf-8")

    def make_state(
        procs: list[footprint_migration_processes.ProcessInfo],
        meta: dict[int, tuple[str | None, dict[str, str] | None]] | None = None,
    ) -> legacy_runtime_prune_io._RunState:
        st = legacy_runtime_prune_io._RunState(
            home=home,
            now=1_800_000_000.0,
            monotonic=lambda: 0.0,
            deadline=60.0,
            max_entries=100,
            min_age_seconds=1800.0,
            uv_on_path=lambda: None,
            process_alive=lambda _pid: True,
            group_exists=lambda _pid: False,
            domain_source=lambda: "test",
            process_enumerator=lambda: procs,
            removed=[],
            skipped=[],
            errors=[],
        )
        if meta:
            st._linux_proc_meta.update(meta)
        return st

    # Attached -mworker and -c'import worker' without CWD/env fail closed.
    for pid, flag in ((901, "-mworker"), (902, "-cimport worker")):
        p = proc_info(pid, 1, "/usr/bin/python3", f"/usr/bin/python3 {flag}", 0, ("/usr/bin/python3", flag))
        assert legacy_runtime_prune_refs._has_live_process_referencing_path(snap, make_state([p]))

    # Relative shell script resolved against CWD protects snapshot; missing CWD fails closed;
    # unrelated CWD or bare interactive shell does NOT block pruning.
    sh_proc = proc_info(
        903, 1, "/bin/bash", "/bin/bash snapshots/0.1.0/worker.sh",
        0, ("/bin/bash", "snapshots/0.1.0/worker.sh"),
    )
    assert legacy_runtime_prune_refs._has_live_process_referencing_path(
        snap, make_state([sh_proc], meta={903: (str(app_root), {})})
    )
    assert legacy_runtime_prune_refs._has_live_process_referencing_path(
        snap, make_state([sh_proc])
    )
    assert not legacy_runtime_prune_refs._has_live_process_referencing_path(
        snap, make_state([sh_proc], meta={903: (str(tmp_path / "other"), {})})
    )
    interactive_sh = proc_info(904, 1, "/bin/bash", "/bin/bash", 0, ("/bin/bash",))
    assert not legacy_runtime_prune_refs._has_live_process_referencing_path(
        snap, make_state([interactive_sh])
    )

    # Windows cmdlines preserve backslashes for unquoted & quoted Python and PowerShell -File.
    win_py = proc_info(
        905, 1, r"C:\Python311\python.exe", r'C:\Python311\python.exe snapshots\0.1.0\worker.py'
    )
    win_ps = proc_info(
        906, 1, r"C:\Program Files\PowerShell\7\pwsh.exe",
        r'"C:\Program Files\PowerShell\7\pwsh.exe" -File "snapshots\0.1.0\worker.sh"',
    )
    assert legacy_runtime_prune_refs._has_live_process_referencing_path(
        snap, make_state([win_py], meta={905: (str(app_root), {})})
    )
    assert legacy_runtime_prune_refs._has_live_process_referencing_path(
        snap, make_state([win_ps], meta={906: (str(app_root), {})})
    )

    # Self-process censused executable and cmdline protect moved venvs and explicit snapshot paths.
    self_moved = proc_info(os.getpid(), 1, str(snap / "bin" / "python"), None)
    assert legacy_runtime_prune_refs._has_live_process_referencing_path(
        snap, make_state([self_moved])
    )
    self_cmdline = proc_info(os.getpid(), 1, "/usr/bin/python3", f"/usr/bin/python3 {snap}/worker.py")
    assert legacy_runtime_prune_refs._has_live_process_referencing_path(
        snap, make_state([self_cmdline])
    )

    # Inline shell commands (-c, /c, -Command) resolve relative path operands against CWD
    # and fail closed when CWD is unavailable.
    bash_inline = proc_info(
        907, 1, "/bin/bash", "/bin/bash -c 'source snapshots/0.1.0/worker.sh; wait'",
        0, ("/bin/bash", "-c", "source snapshots/0.1.0/worker.sh; wait"),
    )
    cmd_inline = proc_info(
        908, 1, r"C:\Windows\System32\cmd.exe", r'cmd.exe /c snapshots\0.1.0\worker.sh',
    )
    pwsh_inline = proc_info(
        909, 1, r"C:\Program Files\PowerShell\7\pwsh.exe",
        r'"C:\Program Files\PowerShell\7\pwsh.exe" -Command "& .\snapshots\0.1.0\worker.sh"',
    )
    for p in (bash_inline, cmd_inline, pwsh_inline):
        assert legacy_runtime_prune_refs._has_live_process_referencing_path(
            snap, make_state([p], meta={p.pid: (str(app_root), {})})
        )
        assert legacy_runtime_prune_refs._has_live_process_referencing_path(
            snap, make_state([p])
        )
        assert not legacy_runtime_prune_refs._has_live_process_referencing_path(
            snap, make_state([p], meta={p.pid: (str(tmp_path / "other"), {})})
        )


def test_engine_prune_respects_parent_install_lock_and_dot_env_fingerprint(
    tmp_path: Path,
) -> None:
    from worktree_manager import legacy_runtime_prune_launchers

    home = tmp_path / "home"
    now = 1_800_000_000.0
    old = now - 3600.0
    app_root = home / ".agent-index"
    engine_root = app_root / "engine"
    for ver in ("0.1.0", "1.0.0"):
        slot = engine_root / "versions" / ver
        (slot / ".venv" / "bin").mkdir(parents=True)
        (slot / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
        (slot / ".install-complete.json").write_text(
            json.dumps({"version": ver, "completed_at": "2026-01-01T00:00:00Z", "pid": 1}),
            encoding="utf-8",
        )
        _backdate(slot, old)
    (engine_root / "current-version").write_text("1.0.0\n", encoding="utf-8")

    # Dot-prefixed .env in app_root must be captured by _launcher_fingerprint.
    dot_env = app_root / ".env"
    dot_env.write_text("FOO=1\n", encoding="utf-8")
    st = legacy_runtime_prune_io._RunState(
        home=home,
        now=now,
        monotonic=lambda: 0.0,
        deadline=60.0,
        max_entries=100,
        min_age_seconds=1800.0,
        uv_on_path=lambda: None,
        process_alive=lambda _pid: False,
        group_exists=lambda _pid: False,
        domain_source=lambda: "test",
        process_enumerator=lambda: [],
        removed=[],
        skipped=[],
        errors=[],
    )
    fp = legacy_runtime_prune_launchers._launcher_fingerprint(app_root, home, st)
    assert fp is not None
    assert any(p == dot_env for p, _sig in fp.files)
    dot_env.write_text("FOO=12345678\n", encoding="utf-8")
    assert not legacy_runtime_prune_launchers._revalidate_launcher_fingerprint(fp, st)

    # Holding parent ~/.agent-index/.install.lock must skip engine slot pruning.
    parent_lock = app_root / ".install.lock"
    parent_lock.write_text("", encoding="utf-8")
    with legacy_runtime_prune_io._try_hold_file_lock(parent_lock, create=False) as held:
        assert held
        summary = prune_disposable_legacy_runtimes(
            home, selector="legacy", clock=lambda: now, uv_on_path=lambda: None, process_enumerator=lambda: []
        )
        assert (engine_root / "versions" / "0.1.0").exists()
        assert any(
            entry["path"] == str(engine_root / "versions" / "0.1.0")
            and entry["reason"] == "active-install-lock"
            for entry in summary.skipped
        )


def test_extended_windows_path_in_dispatch_receipt_protects_cell(tmp_path: Path) -> None:
    home = tmp_path / "home"
    now = 1_800_000_000.0
    old = now - 7200.0
    mr = home / ".agent-dispatch" / "managed-runtimes"
    owner = "b" * 16
    cell = mr / "c" / owner / ("2" * 40)
    cell.mkdir(parents=True)
    (cell / ".agent-dispatch-managed-runtime.json").write_text(
        json.dumps({"schema_version": 2, "runtime_id": "2" * 40}), encoding="utf-8"
    )
    _backdate(cell, old)

    # Record a selection receipt using a Windows extended-length path prefix, plus an
    # unreferenced sibling cell to confirm only the prefixed cell is protected.
    other_cell = mr / "c" / owner / ("3" * 40)
    other_cell.mkdir(parents=True)
    (other_cell / ".agent-dispatch-managed-runtime.json").write_text(
        json.dumps({"schema_version": 2, "runtime_id": "3" * 40}), encoding="utf-8"
    )
    _backdate(other_cell, old)

    prefixed = "\\\\?\\" + os.path.abspath(str(cell))
    assert legacy_runtime_prune_managed._cell_key(prefixed) == legacy_runtime_prune_managed._cell_key(cell)
    sel_dir = mr / ".retention" / "selections"
    sel_dir.mkdir(parents=True)
    receipt_dir = tmp_path / "receipts"
    receipt_dir.mkdir()
    (sel_dir / f"{owner}.json").write_text(
        json.dumps(
            {
                "scope": {"receipt_dir": str(receipt_dir), "domain": "other-domain"},
                "selected": {"cells": [{"cell": prefixed}]},
                "rollback": None,
            }
        ),
        encoding="utf-8",
    )
    summary = prune_disposable_legacy_runtimes(
        home, selector="new", clock=lambda: now, uv_on_path=lambda: None, process_enumerator=lambda: []
    )
    assert cell.exists()
    assert not other_cell.exists()
    assert any(
        entry["path"] == str(cell) and entry["reason"] == "protected-managed-cell"
        for entry in summary.skipped
    )
