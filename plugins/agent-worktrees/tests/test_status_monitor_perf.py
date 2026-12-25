"""Focused regressions for resident status-monitor performance and live log rotation."""

from __future__ import annotations

import copy
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import (
    checkout_hydration_catalog as catalog,
    display_observation_memo as memo,
    git_classification_memo,
    git_ops as go,
    status_monitor_log_rotation as log_rotation,
    worktree_status_cache as status_cache,
    worktree_status_daemon as status_daemon,
)
from agent_worktrees.git_state_types import WorktreeState
from agent_worktrees.worktrees_runtime import WorktreesRuntime


def _sample_row(observed_at: float = 10.0) -> dict[str, Any]:
    return {
        "id": "one",
        "branch": "worktree/one",
        "path": "/tmp/one",
        "repo": "project",
        "machine": "host",
        "platform": "windows",
        "execution_machine": "host",
        "status": "active",
        "title": "Task",
        "fact_provenance": {
            "record": {"quality": "current", "observed_at": observed_at},
            "git": {"quality": "current", "observed_at": observed_at},
            "mux": {"quality": "current", "observed_at": observed_at},
            "session": {"quality": "current", "observed_at": observed_at},
        },
    }


def test_unchanged_observations_skip_redundant_sqlite_writes(tmp_path: Path) -> None:
    owner = WorktreesRuntime(tmp_path / "noop-obs.sqlite3")
    owner.activate()
    first = _sample_row(10.0)
    try:
        owner.publish("project", [first], observed_at=10.0)
        with sqlite3.connect(owner.store.db_path) as conn:
            conn.execute("CREATE TABLE obs_audit (op TEXT, wid TEXT)")
            conn.execute(
                "CREATE TRIGGER obs_audit_u AFTER UPDATE ON worktrees_projection_observation "
                "BEGIN INSERT INTO obs_audit VALUES ('UPDATE', new.worktree_id); END"
            )
            conn.execute(
                "CREATE TRIGGER obs_audit_i AFTER INSERT ON worktrees_projection_observation "
                "BEGIN INSERT INTO obs_audit VALUES ('INSERT', new.worktree_id); END"
            )
        owner.publish("project", [first], observed_at=20.0)
        with sqlite3.connect(owner.store.db_path) as conn:
            obs_writes = conn.execute("SELECT op, wid FROM obs_audit").fetchall()
        assert obs_writes == []
        updated = copy.deepcopy(first)
        updated["fact_provenance"]["session"]["observed_at"] = 25.0
        owner.publish("project", [updated], observed_at=30.0)
        with sqlite3.connect(owner.store.db_path) as conn:
            obs_writes = conn.execute("SELECT op, wid FROM obs_audit").fetchall()
        assert obs_writes == [("UPDATE", "one")]
    finally:
        owner.shutdown()


def test_shared_catalog_index_scans_once_per_root_inside_display_scope_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cat_dir = catalog.catalog_dir(tmp_path)
    cat_dir.mkdir(parents=True)
    scans = 0
    real_signature = catalog._signature

    def counted_signature(directory: Path) -> tuple[tuple[str, int, int, int], ...]:
        nonlocal scans
        scans += 1
        return real_signature(directory)

    monkeypatch.setattr(catalog, "_signature", counted_signature)
    with memo.display_scope({"a": memo.DORMANT}):
        for _ in range(5):
            catalog.catalog_index(tmp_path)
        assert scans == 1
        catalog.catalog_index(tmp_path, fresh=True)
        assert scans == 2
    catalog.catalog_index(tmp_path)
    assert scans == 3


def test_fetch_timeout_backoff_requires_started_fetch_and_bypasses_forced_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    git_classification_memo.clear()
    wt = tmp_path / "wt"
    (wt / ".git").mkdir(parents=True)
    fetch_calls = 0
    mode = "prelaunch_timeout"

    def fake_git(*args: str, **options: Any) -> subprocess.CompletedProcess[str]:
        nonlocal fetch_calls
        if args and args[0] == "rev-parse":
            return subprocess.CompletedProcess(["git", *args], 0, "worktree/x\n", "")
        if args and args[0] == "fetch":
            fetch_calls += 1
            if mode == "prelaunch_timeout":
                err = subprocess.TimeoutExpired(["git", *args], 0.0)
                setattr(err, "observation_started", False)
                raise err
            if mode == "started_timeout":
                err = subprocess.TimeoutExpired(["git", *args], 5.0)
                setattr(err, "observation_started", True)
                raise err
            return subprocess.CompletedProcess(["git", *args], 0, "", "")
        if args and args[0] == "status":
            return subprocess.CompletedProcess(["git", *args], 0, "", "")
        if args and args[0] == "rev-list":
            return subprocess.CompletedProcess(["git", *args], 0, "0\t0\n", "")
        if args and args[0] == "reflog":
            return subprocess.CompletedProcess(["git", *args], 0, "", "")
        return subprocess.CompletedProcess(["git", *args], 0, "", "")

    monkeypatch.setattr(go, "git", fake_git)
    try:
        # 1. Pre-launch deadline exhaustion (observation_started=False) must NOT record backoff.
        with git_classification_memo.fetch_backoff_scope():
            pre = go.classify_worktree(
                str(wt), "worktree/x", fetch=True, remote="origin",
                default_branch="main", active_paths=set(),
            )
            assert pre.state == WorktreeState.UNKNOWN and fetch_calls == 1
            mode = "started_timeout"
            started = go.classify_worktree(
                str(wt), "worktree/x", fetch=True, remote="origin",
                default_branch="main", active_paths=set(),
            )
            assert started.state == WorktreeState.UNKNOWN and started.fetch_failed and fetch_calls == 2
            # 2. Subsequent background sweep skips the doomed fetch while keeping fetch_failed=True.
            backed_off = go.classify_worktree(
                str(wt), "worktree/x", fetch=True, remote="origin",
                default_branch="main", active_paths=set(),
            )
            assert backed_off.fetch_requested and backed_off.fetch_failed and fetch_calls == 2

        # 3. Forced refresh through build_cached_compute runs outside backoff scope and clears
        # backoff ONLY for the refreshed checkout, preserving unrelated offline checkouts.
        other_key = (str(tmp_path / "other-wt"), "origin", "main")
        git_classification_memo.note_fetch_timeout(other_key)
        mode = "ok"
        cache = status_cache.WorktreeStatusCache(tmp_path / "status.sqlite3")
        try:
            compute_fn = status_daemon.build_cached_compute(
                cache,
                lambda _proj, _wid: {
                    "ok": True,
                    "info": go.classify_worktree(
                        str(wt), "worktree/x", fetch=True, remote="origin",
                        default_branch="main", active_paths=set(),
                    ).fetch_failed,
                },
            )
            refreshed = compute_fn("worktree_status", {"project": "p", "worktree_id": "w", "force": True})
            assert refreshed["info"] is False and fetch_calls == 3
            assert not git_classification_memo.fetch_backed_off((str(wt), "origin", "main"))
            assert git_classification_memo.fetch_backed_off(other_key)
        finally:
            cache.close()
    finally:
        git_classification_memo.clear()


def test_rotate_live_log_bounds_running_append_handle_without_restart(tmp_path: Path) -> None:
    log_path = tmp_path / "status-monitor.log"
    backup = tmp_path / "status-monitor.log.1"
    # Use r+b (non-O_APPEND) to simulate Windows inherited Win32 handles that retain
    # their write position unless explicitly lseek(0)'d after ftruncate(0).
    log_path.write_bytes(b"")
    with log_path.open("r+b") as out_h, log_path.open("r+b") as err_h:
        out_h.write(b"a" * 50)
        out_h.flush()
        err_h.seek(50)
        assert log_rotation.rotate_live_log(log_path, max_bytes=100, streams=(out_h, err_h)) is False
        assert not backup.exists()

        err_h.write(b"b" * 70)
        err_h.flush()
        assert log_rotation.rotate_live_log(log_path, max_bytes=100, streams=(out_h, err_h)) is True
        # Backup retains at most max_bytes (the tail of the snapshot) so huge logs stay bounded.
        assert backup.read_bytes() == (b"a" * 30) + (b"b" * 70)
        assert log_path.stat().st_size == 0

        err_h.write(b"after-rotation\n")
        err_h.flush()
    assert log_path.read_bytes() == b"after-rotation\n"


def test_rotate_live_log_two_cycles_on_inherited_child_stdout_and_stderr(tmp_path: Path) -> None:
    import os
    import sys

    log_path = tmp_path / "daemon.log"
    backup = tmp_path / "daemon.log.1"
    src_root = Path(__file__).resolve().parents[1] / "src"
    child_code = (
        "import pathlib, sys\n"
        "from agent_worktrees.status_monitor_log_rotation import rotate_live_log\n"
        f"p = pathlib.Path({str(log_path)!r})\n"
        "sys.stdout.write('A' * 60 + '\\n'); sys.stdout.flush()\n"
        "sys.stderr.write('B' * 60 + '\\n'); sys.stderr.flush()\n"
        "assert rotate_live_log(p, max_bytes=100) is True\n"
        "sys.stdout.write('C' * 60 + '\\n'); sys.stdout.flush()\n"
        "sys.stderr.write('D' * 60 + '\\n'); sys.stderr.flush()\n"
        "assert rotate_live_log(p, max_bytes=100) is True\n"
        "sys.stdout.write('final-out\\n'); sys.stdout.flush()\n"
        "sys.stderr.write('final-err\\n'); sys.stderr.flush()\n"
    )
    env = {**os.environ, "PYTHONPATH": str(src_root)}
    with log_path.open("ab") as log_handle:
        proc = subprocess.run(
            [sys.executable, "-c", child_code],
            stdout=log_handle,
            stderr=log_handle,
            env=env,
            timeout=15,
            check=False,
        )
    assert proc.returncode == 0
    final_bytes = log_path.read_bytes()
    backup_bytes = backup.read_bytes()
    assert b"\x00" not in final_bytes and b"\x00" not in backup_bytes
    assert len(backup_bytes) == 100 and b"D" * 60 in backup_bytes
    assert final_bytes.splitlines() == [b"final-out", b"final-err"]
    assert len(final_bytes) < 100


def test_observation_only_update_still_enforces_v1_wire_platform_byte_bound(tmp_path: Path) -> None:
    import json
    from agent_worktrees.worktrees_projection import MAX_ROW_BYTES, WorktreesProjection
    from agent_worktrees.worktrees_projection_index import ProjectionError

    store = WorktreesProjection(tmp_path / "wire-bound.sqlite3", wire_platform="windows")
    store.activate()
    base = _sample_row(1.0)
    base.pop("platform")
    base["claims_assets"] = {f"p{i}": "a" * 3900 for i in range(16)}
    base["claims_assets"]["tail"] = ""
    overhead = len(json.dumps({"platform": "windows", **base}, ensure_ascii=False, separators=(",", ":")).encode())
    base["claims_assets"]["tail"] = "a" * (MAX_ROW_BYTES - overhead)
    store.publish("project", [base], observed_at=1.0)

    # Grow only observation timestamp (semantic_row unchanged, full v1 wire payload exceeds 64 KiB).
    grown = copy.deepcopy(base)
    grown["fact_provenance"]["session"]["observed_at"] = 1000000000.0
    with pytest.raises(ProjectionError, match="byte bound"):
        store.publish("project", [grown], observed_at=2.0)


def test_shared_common_dir_fetch_backoff_and_same_sweep_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import git_classification_memo, git_ops as go
    from agent_worktrees import worktree_status_cache as status_cache
    from agent_worktrees import worktree_status_daemon as status_daemon
    from agent_worktrees.git_state_types import WorktreeState

    common = tmp_path / "repo" / ".git"
    wt_a_git = common / "worktrees" / "wt-a"
    wt_b_git = common / "worktrees" / "wt-b"
    wt_a_git.mkdir(parents=True)
    wt_b_git.mkdir(parents=True)
    (wt_a_git / "commondir").write_text("../..\n", encoding="utf-8")
    (wt_b_git / "commondir").write_text("../..\n", encoding="utf-8")
    (common / "config").write_text("[core]\n\trepositoryformatversion = 0\n", encoding="utf-8")
    remote_ref = common / "refs" / "remotes" / "origin" / "dev"
    remote_ref.parent.mkdir(parents=True, exist_ok=True)
    commit_a = "a" * 40
    commit_b = "b" * 40
    remote_ref.write_text(f"{commit_a}\n", encoding="utf-8")
    wt_a = tmp_path / "wt-a"
    wt_b = tmp_path / "wt-b"
    wt_a.mkdir()
    wt_b.mkdir()
    (wt_a / ".git").write_text(f"gitdir: {wt_a_git}\n", encoding="utf-8")
    (wt_b / ".git").write_text(f"gitdir: {wt_b_git}\n", encoding="utf-8")

    monkeypatch.setattr(go, "_windows_observation", lambda: True)
    monkeypatch.setattr(go, "_get_current_branch_safe", lambda *_a, **_k: "worktree/x")

    fetch_args: list[tuple[str, ...]] = []
    mode = "timeout"

    def fake_git(*args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "fetch":
            fetch_args.append(args)
            if mode == "timeout":
                err = subprocess.TimeoutExpired(["git", *args], 9.8)
                setattr(err, "observation_started", True)
                raise err
            cwd = kwargs.get("cwd")
            if cwd is not None and Path(str(cwd)) == wt_b and (wt_b_git / "config.worktree").exists():
                remote_ref.write_text(f"{commit_b}\n", encoding="utf-8")
            else:
                remote_ref.write_text(f"{commit_a}\n", encoding="utf-8")
            return subprocess.CompletedProcess(["git", *args], 0, "", "")
        if args and args[0] == "rev-list":
            return subprocess.CompletedProcess(["git", *args], 0, "0\t0\n", "")
        return subprocess.CompletedProcess(["git", *args], 0, "", "")

    monkeypatch.setattr(go, "git", fake_git)
    git_classification_memo.clear()
    try:
        # 1. Timeout on sibling A immediately backs off sibling B sharing the same git common dir.
        with git_classification_memo.fetch_backoff_scope():
            first = go.classify_worktree(
                str(wt_a), "worktree/x", fetch=True, remote="origin",
                default_branch="dev", active_paths=set(),
            )
            assert first.state == WorktreeState.UNKNOWN and first.fetch_failed
            assert len(fetch_args) == 1 and "--no-tags" in fetch_args[0]

            sibling = go.classify_worktree(
                str(wt_b), "worktree/x", fetch=True, remote="origin",
                default_branch="dev", active_paths=set(),
            )
            assert sibling.fetch_requested and sibling.fetch_failed and len(fetch_args) == 1

        # 2. Non-forced cached daemon reads honor the shared backoff; force=True runs a real fetch
        # and clears the shared backoff for both siblings.
        cache = status_cache.WorktreeStatusCache(tmp_path / "shared-status.sqlite3")
        try:
            compute_fn = status_daemon.build_cached_compute(
                cache,
                lambda _proj, wid: {
                    "ok": True,
                    "fetch_failed": go.classify_worktree(
                        str(wt_b if wid == "b" else wt_a), "worktree/x",
                        fetch=True, remote="origin", default_branch="dev", active_paths=set(),
                    ).fetch_failed,
                },
            )
            cached = compute_fn("worktree_status", {"project": "p", "worktree_id": "b", "force": False})
            assert cached["fetch_failed"] is True and len(fetch_args) == 1

            mode = "ok"
            forced = compute_fn("worktree_status", {"project": "p", "worktree_id": "a", "force": True})
            assert forced["fetch_failed"] is False and len(fetch_args) == 2
            assert not git_classification_memo.fetch_backed_off(
                git_classification_memo.fetch_scope_key(wt_b, "origin", "dev"),
            )
        finally:
            cache.close()

        # 3. Within one background sweep scope, a successful fetch on sibling A satisfies sibling B
        # without spawning a redundant git fetch; a subsequent sweep fetches again.
        with git_classification_memo.fetch_backoff_scope():
            res_a = go.classify_worktree(
                str(wt_a), "worktree/x", fetch=True, remote="origin",
                default_branch="dev", active_paths=set(),
            )
            res_b = go.classify_worktree(
                str(wt_b), "worktree/x", fetch=True, remote="origin",
                default_branch="dev", active_paths=set(),
            )
            assert res_a.fetch_requested and not res_a.fetch_failed
            assert res_b.fetch_requested and not res_b.fetch_failed
            assert len(fetch_args) == 3

        with git_classification_memo.fetch_backoff_scope():
            res_next = go.classify_worktree(
                str(wt_b), "worktree/x", fetch=True, remote="origin",
                default_branch="dev", active_paths=set(),
            )
            assert not res_next.fetch_failed and len(fetch_args) == 4

        # 3b. Opt-in cross-tick reuse window satisfies sibling fetches across staggered
        # sweep scopes until expiry, while explicit force=True (outside the scope) still fetches.
        import time as _time
        git_classification_memo.clear()
        clock = [1000.0]
        monkeypatch.setattr(_time, "monotonic", lambda: clock[0])
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            res_r1 = go.classify_worktree(
                str(wt_a), "worktree/x", fetch=True, remote="origin",
                default_branch="dev", active_paths=set(),
            )
            assert not res_r1.fetch_failed and len(fetch_args) == 5
        clock[0] += 30.0
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            res_r2 = go.classify_worktree(
                str(wt_b), "worktree/x", fetch=True, remote="origin",
                default_branch="dev", active_paths=set(),
            )
            assert not res_r2.fetch_failed and len(fetch_args) == 5
        # Outside fetch_backoff_scope (force=True path), a real fetch still runs.
        res_forced = go.classify_worktree(
            str(wt_b), "worktree/x", fetch=True, remote="origin",
            default_branch="dev", active_paths=set(),
        )
        assert not res_forced.fetch_failed and len(fetch_args) == 6
        # Past reuse_seconds, a subsequent scope fetches again.
        clock[0] += 61.0
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            res_r3 = go.classify_worktree(
                str(wt_b), "worktree/x", fetch=True, remote="origin",
                default_branch="dev", active_paths=set(),
            )
            assert not res_r3.fetch_failed and len(fetch_args) == 7

        # 4. A sibling worktree with per-worktree config.worktree retains checkout-specific
        # fetch scope so custom remote.origin.url overrides are never conflated with siblings.
        (wt_b_git / "config.worktree").write_text("[remote \"origin\"]\n\turl = https://example.invalid/custom.git\n", encoding="utf-8")
        assert git_classification_memo.fetch_scope_key(wt_a, "origin", "dev") != (
            git_classification_memo.fetch_scope_key(wt_b, "origin", "dev")
        )
        with git_classification_memo.fetch_backoff_scope():
            res_a2 = go.classify_worktree(
                str(wt_a), "worktree/x", fetch=True, remote="origin",
                default_branch="dev", active_paths=set(),
            )
            res_b2 = go.classify_worktree(
                str(wt_b), "worktree/x", fetch=True, remote="origin",
                default_branch="dev", active_paths=set(),
            )
            assert not res_a2.fetch_failed and not res_b2.fetch_failed
            assert len(fetch_args) == 9

        # 5. A -> B -> A regression with different upstream commits: B's custom-remote
        # fetch overwrites shared refs/remotes/origin/dev, so A's next scope within
        # reuse_seconds must NOT reuse A's earlier fetch and must re-fetch commit_a.
        git_classification_memo.clear()
        clock[0] = 2000.0
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            res_a3 = go.classify_worktree(
                str(wt_a), "worktree/x", fetch=True, remote="origin",
                default_branch="dev", active_paths=set(),
            )
            assert not res_a3.fetch_failed and len(fetch_args) == 10
            assert remote_ref.read_text(encoding="utf-8").strip() == commit_a
        clock[0] += 10.0
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            res_b3 = go.classify_worktree(
                str(wt_b), "worktree/x", fetch=True, remote="origin",
                default_branch="dev", active_paths=set(),
            )
            assert not res_b3.fetch_failed and len(fetch_args) == 11
            assert remote_ref.read_text(encoding="utf-8").strip() == commit_b
        clock[0] += 10.0
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            res_a4 = go.classify_worktree(
                str(wt_a), "worktree/x", fetch=True, remote="origin",
                default_branch="dev", active_paths=set(),
            )
            assert not res_a4.fetch_failed and len(fetch_args) == 12
            assert remote_ref.read_text(encoding="utf-8").strip() == commit_a

        # External change to the shared remote ref also invalidates reuse.
        remote_ref.write_text(f"{commit_b}\n", encoding="utf-8")
        clock[0] += 10.0
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            res_a5 = go.classify_worktree(
                str(wt_a), "worktree/x", fetch=True, remote="origin",
                default_branch="dev", active_paths=set(),
            )
            assert not res_a5.fetch_failed and len(fetch_args) == 13
            assert remote_ref.read_text(encoding="utf-8").strip() == commit_a

        # 6. Included Git config files disable cross-tick reuse so changing only
        # an included remote file never reuses a stale successful fetch.
        included = wt_b_git / "remote.conf"
        included.write_text("[remote \"origin\"]\n\turl = https://example.invalid/one.git\n", encoding="utf-8")
        (wt_b_git / "config.worktree").write_text(f"[include]\n\tpath = {included}\n", encoding="utf-8")
        git_classification_memo.clear()
        clock[0] = 3000.0
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            res_inc1 = go.classify_worktree(
                str(wt_b), "worktree/x", fetch=True, remote="origin",
                default_branch="dev", active_paths=set(),
            )
            assert not res_inc1.fetch_failed and len(fetch_args) == 14
        # Change only the included file (config.worktree and remote_ref unchanged).
        included.write_text("[remote \"origin\"]\n\turl = https://example.invalid/two.git\n", encoding="utf-8")
        clock[0] += 10.0
        with git_classification_memo.fetch_backoff_scope(reuse_seconds=60.0):
            res_inc2 = go.classify_worktree(
                str(wt_b), "worktree/x", fetch=True, remote="origin",
                default_branch="dev", active_paths=set(),
            )
            assert not res_inc2.fetch_failed and len(fetch_args) == 15
    finally:
        git_classification_memo.clear()


def test_roster_publish_cadence_skips_unrelated_fresh_projects_on_targeted_early_wake() -> None:
    import threading

    from agent_worktrees.status_monitor_roster_demand import RosterPublishCadence

    clock = [100.0]
    cadence = RosterPublishCadence(clock=lambda: clock[0])
    external = {"proj-a", "proj-b"}

    # Startup sweep (not woke_early): publishes every demanded project.
    assert cadence.select_projects(external, set(), set(), interval=30.0) == {"proj-a", "proj-b"}
    cadence.record_published("proj-a")
    cadence.record_published("proj-b")

    # Early wake targeted at proj-a 5s later: skips fresh proj-b.
    wake = threading.Event()
    wake.set()
    clock[0] = 105.0
    assert cadence.wait(wake, external, interval=30.0) is True
    assert cadence.select_projects(external, {"proj-a"}, set(), interval=30.0) == {"proj-a"}
    cadence.record_published("proj-a")

    # Wait time schedules for proj-b's remaining backstop (25s), not a fresh 30s.
    assert cadence.wait_seconds(external, interval=30.0) == pytest.approx(25.0)

    # A newly demanded project is published immediately even on a targeted wake,
    # while proj-a (just published at t=105) is throttled until min_change_interval elapses.
    assert cadence.select_projects(
        external | {"proj-c"}, {"proj-a"}, set(), interval=30.0,
    ) == {"proj-c"}
    cadence.record_published("proj-c")
    assert cadence.wait_seconds(external | {"proj-c"}, interval=30.0) == pytest.approx(5.0)
    clock[0] = 110.0
    assert cadence.select_projects(
        external | {"proj-c"}, set(), set(), interval=30.0,
    ) == {"proj-a"}

    # Non-roster early wake (e.g. postToolUse segment invalidation or observation
    # wake) must NOT fan out full publications to fresh projects.
    assert cadence.select_projects(external, set(), set(), interval=30.0) == set()

    # Once proj-b reaches its 30s backstop, even a proj-a wake includes overdue proj-b.
    clock[0] = 130.0
    assert cadence.select_projects(external, {"proj-a"}, set(), interval=30.0) == {"proj-a", "proj-b"}

    # Reset (adopt/undrain) clears history and publishes every project immediately.
    cadence.record_published("proj-a")
    cadence.record_published("proj-b")
    cadence.reset()
    assert cadence.select_projects(external, {"proj-a"}, set(), interval=30.0) == {"proj-a", "proj-b"}


def test_roster_publish_cadence_throttles_and_coalesces_mid_sweep_updates() -> None:
    import threading

    from agent_worktrees.status_monitor_roster_demand import RosterPublishCadence

    clock = [100.0]
    cadence = RosterPublishCadence(clock=lambda: clock[0], min_change_interval=5.0)
    external = {"proj-a"}

    # Initial sweep publishes immediately.
    assert cadence.select_projects(external, set(), set(), interval=30.0) == {"proj-a"}
    cadence.record_published("proj-a")

    # A mid-sweep update wakes the monitor right after publish: throttle defers it
    # instead of spinning back-to-back, without dropping the pending change.
    wake = threading.Event()
    wake.set()
    clock[0] = 100.5
    assert cadence.wait(wake, external, interval=30.0) is True
    assert cadence.select_projects(external, {"proj-a"}, set(), interval=30.0) == set()
    assert cadence.wait_seconds(external, interval=30.0) == pytest.approx(4.5)

    # Another event arriving inside the throttle window coalesces cleanly.
    clock[0] = 102.0
    assert cadence.select_projects(external, {"proj-a"}, set(), interval=30.0) == set()
    assert cadence.wait_seconds(external, interval=30.0) == pytest.approx(3.0)

    # Once the throttle elapses, one follow-up sweep runs even with no fresh change event.
    clock[0] = 105.0
    assert cadence.select_projects(external, set(), set(), interval=30.0) == {"proj-a"}
    cadence.record_published("proj-a")
    assert cadence.wait_seconds(external, interval=30.0) == pytest.approx(30.0)


def test_roster_publish_cadence_throttles_pending_refresh_retries_after_mid_sweep_changes() -> None:
    import threading

    from agent_worktrees.status_monitor_roster_demand import RosterPublishCadence

    clock = [100.0]
    cadence = RosterPublishCadence(clock=lambda: clock[0], min_change_interval=5.0)
    external = {"proj-a"}

    assert cadence.select_projects(external, set(), set(), interval=30.0) == {"proj-a"}
    cadence.record_published("proj-a")

    # A brand-new point-refresh runs promptly even inside the change throttle window.
    wake = threading.Event()
    wake.set()
    clock[0] = 101.0
    assert cadence.wait(wake, external, interval=30.0) is True
    assert cadence.select_projects(external, set(), {"proj-a"}, interval=30.0) == {"proj-a"}
    cadence.record_published("proj-a")

    # If a mid-sweep change leaves that point-refresh pending and wakes immediately,
    # subsequent retries are throttled instead of spinning back-to-back.
    wake.set()
    clock[0] = 101.5
    assert cadence.wait(wake, external, interval=30.0) is True
    assert cadence.select_projects(external, {"proj-a"}, {"proj-a"}, interval=30.0) == set()
    assert cadence.wait_seconds(external, interval=30.0) == pytest.approx(4.5)

    clock[0] = 103.0
    assert cadence.select_projects(external, {"proj-a"}, {"proj-a"}, interval=30.0) == set()
    assert cadence.wait_seconds(external, interval=30.0) == pytest.approx(3.0)

    # Once the throttle expires, the retry sweep runs for the pending refresh.
    clock[0] = 106.0
    assert cadence.select_projects(external, set(), {"proj-a"}, interval=30.0) == {"proj-a"}
    cadence.record_published("proj-a")

    # After the pending refresh clears, a later new point-refresh runs promptly again.
    clock[0] = 107.0
    assert cadence.wait(
        threading.Event(), external, interval=30.0, wait_fn=lambda _e, _s: False,
    ) is False
    assert cadence.select_projects(external, set(), set(), interval=30.0) == set()
    wake.set()
    clock[0] = 107.5
    assert cadence.wait(wake, external, interval=30.0) is True
    assert cadence.select_projects(external, set(), {"proj-a"}, interval=30.0) == {"proj-a"}


def test_roster_publish_cadence_runs_consecutive_refresh_requests_promptly_by_id() -> None:
    import threading

    from agent_worktrees.status_monitor_roster_demand import RosterPublishCadence

    clock = [100.0]
    cadence = RosterPublishCadence(clock=lambda: clock[0], min_change_interval=5.0)
    external = {"proj-a"}

    assert cadence.select_projects(external, set(), {}, interval=30.0) == {"proj-a"}
    cadence.record_published("proj-a")

    # Request A arrives at t=101.0 and runs promptly.
    wake = threading.Event()
    wake.set()
    clock[0] = 101.0
    assert cadence.wait(wake, external, interval=30.0) is True
    assert cadence.select_projects(external, set(), {"proj-a": {"req-a"}}, interval=30.0) == {
        "proj-a",
    }
    cadence.record_published("proj-a")

    # Request A completes, and a brand-new Request B arrives at t=101.5 with NO
    # intervening empty-demand sweep: Request B must still run promptly.
    wake.set()
    clock[0] = 101.5
    assert cadence.wait(wake, external, interval=30.0) is True
    assert cadence.select_projects(external, set(), {"proj-a": {"req-b"}}, interval=30.0) == {
        "proj-a",
    }
    cadence.record_published("proj-a")

    # If Request B remains pending after a mid-sweep change, retrying Request B
    # is throttled until the cooldown elapses.
    wake.set()
    clock[0] = 102.0
    assert cadence.wait(wake, external, interval=30.0) is True
    assert cadence.select_projects(external, {"proj-a"}, {"proj-a": {"req-b"}}, interval=30.0) == set()
    assert cadence.wait_seconds(external, interval=30.0) == pytest.approx(4.5)

    clock[0] = 106.5
    assert cadence.select_projects(external, set(), {"proj-a": {"req-b"}}, interval=30.0) == {
        "proj-a",
    }


def test_roster_publish_cadence_paces_failing_project_without_dragging_healthy_projects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from agent_worktrees import config as cfg
    from agent_worktrees.status_monitor_roster_demand import RosterPublishCadence

    clock = [100.0]
    cadence = RosterPublishCadence(clock=lambda: clock[0])
    external = {"healthy", "broken"}

    assert cadence.select_projects(external, set(), set(), interval=30.0) == {"healthy", "broken"}
    with cfg.project_scope("healthy"):
        assert cadence.publish_active(lambda: 1) == 1
    with cfg.project_scope("broken"):
        with pytest.raises(RuntimeError, match="transient failure"):
            cadence.publish_active(lambda: (_ for _ in ()).throw(RuntimeError("transient failure")))

    # Failed project is not marked published, yet wait does not collapse to 0.1s.
    assert "broken" not in cadence._published_at
    assert cadence.wait_seconds(external, interval=30.0) == pytest.approx(30.0)

    # Targeted early wake for healthy at t=105 refreshes only healthy.
    wake = threading.Event()
    wake.set()
    clock[0] = 105.0
    assert cadence.wait(wake, external, interval=30.0) is True
    assert cadence.select_projects(external, {"healthy"}, set(), interval=30.0) == {"healthy"}
    with cfg.project_scope("healthy"):
        assert cadence.publish_active(lambda: 1) == 1
    assert cadence.wait_seconds(external, interval=30.0) == pytest.approx(25.0)

    # Periodic timeout at t=130 retries broken and runs healthy's periodic full
    # backstop (since the t=105 targeted refresh was incremental).
    clock[0] = 130.0
    assert cadence.wait(threading.Event(), external, interval=30.0, wait_fn=lambda _e, _s: False) is False
    assert cadence.select_projects(external, set(), set(), interval=30.0) == {"broken", "healthy"}
    # Conversely, when healthy has a fresh full publication (t=105), a periodic
    # retry for broken at t=130 does not drag healthy along.
    cadence.record_published("healthy", now=105.0, full=True)
    assert cadence.select_projects(external, set(), set(), interval=30.0) == {"broken"}

    # A previously observed project that loses all mux sessions and external demand
    # must not pin wait_seconds() to 0.1s once its old timestamp becomes overdue.
    clock[0] = 200.0
    assert cadence.select_projects({"healthy"}, set(), set(), interval=30.0) == {"healthy"}
    with cfg.project_scope("healthy"):
        assert cadence.publish_active(lambda: 1) == 1
    with cfg.project_scope("tmux-only"):
        assert cadence.publish_active(lambda: 1) == 1
    # Next sweep: tmux-only has lost its last session and is neither in external
    # nor visited by publish_active(). Advance past its old 200+30 due time.
    clock[0] = 240.0
    assert cadence.select_projects({"healthy"}, set(), set(), interval=30.0) == {"healthy"}
    with cfg.project_scope("healthy"):
        assert cadence.publish_active(lambda: 1) == 1
    assert cadence.wait_seconds({"healthy"}, interval=30.0) == pytest.approx(30.0)
    # Next sweep prunes tmux-only's stale timestamps completely.
    cadence.select_projects({"healthy"}, set(), set(), interval=30.0)
    assert "tmux-only" not in cadence._published_at
    assert "tmux-only" not in cadence._attempted_at


def test_monitor_sweep_with_two_live_tmux_projects_skips_fresh_sibling_publisher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import threading

    from agent_worktrees import __main__ as core, config as cfg, tracking
    from agent_worktrees.status_monitor_roster_demand import RosterPublishCadence

    wt_a = tmp_path / "wt-a"
    wt_b = tmp_path / "wt-b"
    wt_a.mkdir()
    wt_b.mkdir()
    reg_dir = tmp_path / "registry"
    reg_dir.mkdir()

    clock = [100.0]
    cadence = RosterPublishCadence(clock=lambda: clock[0])
    published_calls: list[str] = []

    monkeypatch.setattr(core, "_monitor_registry_dir", lambda: reg_dir)
    monkeypatch.setattr(core, "_read_monitor_registry", lambda _d: {"wt-a": str(wt_a), "wt-b": str(wt_b)})
    monkeypatch.setattr(
        core, "_monitor_list_sessions",
        lambda _mux: {"wt-a": (1, "inc-a"), "wt-b": (1, "inc-b")},
    )
    monkeypatch.setattr(core, "_monitor_mux_set", lambda *_a, **_k: True)
    monkeypatch.setattr(core, "_render_status_context", lambda *_a, **_k: "ctx")
    monkeypatch.setattr(core, "_render_status_segment", lambda *_a, **_k: "seg")
    monkeypatch.setattr(core, "_monitor_maybe_trigger_handoff_cutover", lambda *_a, **_k: None)
    monkeypatch.setattr(tracking, "list_records", lambda *_a, **_k: [])
    monkeypatch.setattr(tracking, "find_worktree_id_by_cwd", lambda _p: None)
    monkeypatch.setattr(
        "agent_worktrees.status_monitor_discovery.discover_connected_worktrees",
        lambda *_a, **_k: {},
    )
    session_projects = {
        os.path.normcase(os.path.realpath(str(wt_a))): "proj-a",
        os.path.normcase(os.path.realpath(str(wt_b))): "proj-b",
    }

    def publisher() -> int:
        published_calls.append(cfg.project_name())
        return 1

    # Sweep 1 (startup): both live tmux projects publish.
    selected_1 = cadence.select_projects({"proj-a", "proj-b"}, set(), set(), interval=30.0)
    core._monitor_sweep(
        "tmux", "tok", "pfx", set(), interval=30.0, picker_projects=selected_1,
        session_projects=session_projects,
        roster_publisher=lambda: cadence.publish_active(publisher),
    )
    assert published_calls == ["proj-a", "proj-b"]

    # Sweep 2 (targeted early wake for proj-a at t=105): both sessions are still live
    # in tmux, but fresh proj-b's publisher must not be invoked.
    published_calls.clear()
    wake = threading.Event()
    wake.set()
    clock[0] = 105.0
    assert cadence.wait(wake, {"proj-a", "proj-b"}, interval=30.0) is True
    selected_2 = cadence.select_projects({"proj-a", "proj-b"}, {"proj-a"}, set(), interval=30.0)
    core._monitor_sweep(
        "tmux", "tok", "pfx", set(), interval=30.0, picker_projects=selected_2,
        session_projects=session_projects,
        roster_publisher=lambda: cadence.publish_active(publisher),
    )
    assert published_calls == ["proj-a"]


def test_oversized_record_cache_omission_logs_concise_warning_without_traceback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    from agent_worktrees import record_cache, tracking
    from agent_worktrees import tracking_save_capture as capture

    record_cache.clear()
    try:
        record = tracking.create_new_record(
            "capture-perf",
            "worktree/capture-perf",
            str(tmp_path / "checkout"),
            "test-chamber",
            "capture-machine",
            "windows",
            tmp_path,
        )
        path = tmp_path / "capture-perf.yaml"
        tracking.save_record(record, path)
        assert str(path) in record_cache._cache
        caplog.clear()
        record.summary = "x" * (capture.MAX_CONTENT_BYTES + 1)
        tracking.save_record(record, path)
        assert str(path) not in record_cache._cache
        cache_logs = [rec for rec in caplog.records if rec.name == record_cache.__name__]
        assert cache_logs
        assert all(rec.exc_info is None for rec in cache_logs)
        assert any("omitted" in rec.getMessage() for rec in cache_logs)
        assert not any("Record cache warming failed" in rec.getMessage() for rec in cache_logs)
    finally:
        record_cache.clear()


def test_legacy_wsl_locality_warning_throttle_suppresses_identical_repeats(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from agent_worktrees import legacy_wsl_record_locality as locality

    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    locality.clear_warning_throttle()
    try:
        caplog.clear()
        err = ValueError("record tuple conflicts with its registered execution identity")
        locality._warn_throttled("record-locality", "proj/wt-1/host", "Cannot establish legacy WSL record locality: %s", err)
        locality._warn_throttled("record-locality", "proj/wt-1/host", "Cannot establish legacy WSL record locality: %s", err)
        locality._warn_throttled("record-locality", "proj/wt-2/host", "Cannot establish legacy WSL record locality: %s", err)
        recs = [r for r in caplog.records if r.name == locality.__name__]
        assert len(recs) == 2

        # After cooldown elapses, the warning logs again.
        now[0] += locality._WARNING_COOLDOWN_SECONDS + 1.0
        locality._warn_throttled("record-locality", "proj/wt-1/host", "Cannot establish legacy WSL record locality: %s", err)
        recs = [r for r in caplog.records if r.name == locality.__name__]
        assert len(recs) == 3

        # >256 recurring targets in stable order must NOT thrash the cooldown across sweeps.
        locality.clear_warning_throttle()
        caplog.clear()
        for idx in range(300):
            locality._warn_throttled(
                "record-locality", f"proj/wt-{idx}/host",
                "Cannot establish legacy WSL record locality: %s", err,
            )
        first_sweep = len([r for r in caplog.records if r.name == locality.__name__])
        assert first_sweep <= locality._WARNING_MAX_ENTRIES + 1
        # Second sweep within cooldown logs zero additional warnings.
        for idx in range(300):
            locality._warn_throttled(
                "record-locality", f"proj/wt-{idx}/host",
                "Cannot establish legacy WSL record locality: %s", err,
            )
        second_sweep = len([r for r in caplog.records if r.name == locality.__name__])
        assert second_sweep == first_sweep
    finally:
        locality.clear_warning_throttle()
