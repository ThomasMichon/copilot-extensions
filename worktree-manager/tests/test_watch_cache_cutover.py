"""Unit tests for resident ``terminal watch-cache`` upgrade-restart cutover."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

from worktree_manager import bootstrap_activation, mux_daemon_cutover, terminal_bridge_cache, watch_cache_cutover


def test_parse_watch_cache_cmdline_preserves_flags_and_skips_once() -> None:
    win_cmd = (
        '"\\\\?\\C:\\Users\\demo\\uv\\python.exe" -I -S -B -X utf8 '
        "C:\\Users\\demo\\.worktree-manager\\versions\\0.16.22-dev1\\runtime_launcher.py "
        "-m worktree_manager terminal watch-cache "
        "--project demo-project --auto-open --include-remote --close-cooldown 180 --interval 3"
    )
    parsed = watch_cache_cutover.parse_watch_cache_cmdline(win_cmd)
    assert parsed is not None
    project, out_path, args = parsed
    assert project == "demo-project"
    assert out_path is None
    assert args == [
        "--project", "demo-project",
        "--interval", "3",
        "--auto-open",
        "--include-remote",
        "--close-cooldown", "180",
    ]

    # One-shot invocations must never be respawned as resident daemons.
    once_cmd = win_cmd + " --once"
    assert watch_cache_cutover.parse_watch_cache_cmdline(once_cmd) is None
    assert watch_cache_cutover.parse_watch_cache_cmdline("python -m worktree_manager mux-daemon run") is None


def test_extract_slot_version_from_cmdline_native_and_win_extended_paths(tmp_path: Path) -> None:
    root = tmp_path / ".worktree-manager"
    old_slot = root / "versions" / "0.16.22-dev1+repair.abc123"
    launcher = old_slot / ".runtime-bootstrap" / "runtime_launcher.py"
    prefix = "\\\\?\\" if os.name == "nt" else ""
    cmdline = f'"{prefix}{launcher}" -m worktree_manager terminal watch-cache --project demo'
    assert watch_cache_cutover.extract_slot_version_from_cmdline(cmdline, root=root) == "0.16.22-dev1+repair.abc123"

    other_root = tmp_path / ".other-root"
    assert watch_cache_cutover.extract_slot_version_from_cmdline(cmdline, root=other_root) is None


def test_maybe_cutover_self_waits_for_ready_ack_and_validates_owner_identity(tmp_path: Path) -> None:
    root = tmp_path / ".worktree-manager"
    spawned: list[tuple[Path, Path, list[str]]] = []
    alive: set[int] = {9001}
    births: dict[int, str] = {9001: "birth-9001"}
    watch_args = ["--project", "demo-project", "--auto-open", "--include-remote"]
    key = watch_cache_cutover.watch_cache_key("demo-project", None)

    def _spawner(r: Path, slot: Path, args: Any) -> int:
        spawned.append((r, slot, list(args)))
        alive.add(9002)
        births[9002] = "birth-9002"
        # Child publishes ready marker with its own birth identity.
        watch_cache_cutover.record_watch_cache_marker(
            r, key, pid=9002, version=slot.name, watch_args=list(args),
            start_time="birth-9002", ready=True,
        )
        return 9002

    # Same version -> no-op.
    assert (
        watch_cache_cutover.maybe_cutover_self(
            root=root,
            running_version="0.18.1-dev1",
            project="demo-project",
            out_path=None,
            watch_args=watch_args,
            version_reader=lambda _r: "0.18.1-dev1",
            spawner=_spawner,
            is_alive_fn=lambda pid: pid in alive,
            start_time_fn=lambda pid: births.get(pid),
            my_pid=9001,
        )
        is None
    )
    assert spawned == []

    # Upgraded version -> spawns ONE replacement, confirms child ready marker, and returns cutover.
    res = watch_cache_cutover.maybe_cutover_self(
        root=root,
        running_version="0.18.1-dev1",
        project="demo-project",
        out_path=None,
        watch_args=watch_args,
        version_reader=lambda _r: "0.18.2-dev1",
        spawner=_spawner,
        is_alive_fn=lambda pid: pid in alive,
        start_time_fn=lambda pid: births.get(pid),
        ready_timeout_s=0.5,
        my_pid=9001,
    )
    assert res == {
        "action": "cutover",
        "from_version": "0.18.1-dev1",
        "to_version": "0.18.2-dev1",
        "replacement_pid": 9002,
    }
    assert len(spawned) == 1
    assert spawned[0][1] == root / "versions" / "0.18.2-dev1"

    # Second stale process seeing the verified live marker yields without spawning a duplicate.
    res2 = watch_cache_cutover.maybe_cutover_self(
        root=root,
        running_version="0.18.1-dev1",
        project="demo-project",
        out_path=None,
        watch_args=watch_args,
        version_reader=lambda _r: "0.18.2-dev1",
        spawner=_spawner,
        is_alive_fn=lambda pid: pid in alive,
        start_time_fn=lambda pid: births.get(pid),
        my_pid=9003,
    )
    assert res2 == {
        "action": "superseded",
        "from_version": "0.18.1-dev1",
        "to_version": "0.18.2-dev1",
        "replacement_pid": 9002,
    }
    assert len(spawned) == 1

    # Reused PID (different birth identity) must NOT count as a valid live replacement.
    births[9002] = "reused-birth-other-process"
    with pytest.raises(watch_cache_cutover.WatchCacheCutoverError):
        watch_cache_cutover.maybe_cutover_self(
            root=root,
            running_version="0.18.1-dev1",
            project="demo-project",
            out_path=None,
            watch_args=watch_args,
            version_reader=lambda _r: "0.18.2-dev1",
            spawner=lambda _r, _s, _a: None,
            is_alive_fn=lambda pid: pid in alive,
            start_time_fn=lambda pid: births.get(pid),
            my_pid=9004,
        )


def test_maybe_cutover_self_raises_on_delayed_startup_failure_for_backoff(tmp_path: Path) -> None:
    root = tmp_path / ".worktree-manager"
    alive: set[int] = {1001, 1002}
    births: dict[int, str] = {1001: "b-1001", 1002: "b-1002"}
    # Child spawns and stays alive briefly but never writes ready=True marker.
    with pytest.raises(watch_cache_cutover.WatchCacheCutoverError, match="ready acknowledgement"):
        watch_cache_cutover.maybe_cutover_self(
            root=root,
            running_version="0.18.1-dev1",
            project="demo-project",
            out_path=None,
            watch_args=["--project", "demo-project"],
            version_reader=lambda _r: "0.18.2-dev1",
            spawner=lambda _r, _s, _a: 1002,
            is_alive_fn=lambda pid: pid in alive,
            start_time_fn=lambda pid: births.get(pid),
            ready_timeout_s=0.05,
            my_pid=1001,
        )


def test_cutover_watch_caches_after_update_collapses_parent_child_and_validates_identity(tmp_path: Path) -> None:
    root = tmp_path / ".worktree-manager"
    old_launcher = root / "versions" / "0.16.22-dev1" / ".runtime-bootstrap" / "runtime_launcher.py"
    new_slot = root / "versions" / "0.18.2-dev1"
    cmd = (
        f'python.exe -I -S -B -X utf8 "{old_launcher}" '
        "-m worktree_manager terminal watch-cache --project demo-project --auto-open --include-remote"
    )
    key = watch_cache_cutover.watch_cache_key(
        "demo-project", terminal_bridge_cache.default_title_cache_path("demo-project").resolve(),
    )
    spawned: list[tuple[Path, Path, list[str]]] = []
    terminated: list[tuple[int, str | None]] = []
    alive: set[int] = {60916, 74360}
    births: dict[int, str] = {60916: "birth-60916", 74360: "birth-74360"}

    def _spawner(r: Path, slot: Path, args: Any, aw_home: str = "") -> int:
        spawned.append((r, slot, list(args)))
        alive.add(88001)
        births[88001] = "birth-88001"
        watch_cache_cutover.record_watch_cache_marker(
            r, key, pid=88001, version=slot.name, watch_args=list(args),
            agent_worktrees_home=aw_home, start_time="birth-88001", ready=True,
        )
        return 88001

    def _terminator(pid: int, expected_birth: str | None) -> bool:
        if expected_birth is None or births.get(pid) != expected_birth:
            return False
        terminated.append((pid, expected_birth))
        alive.discard(pid)
        return True

    outcome = watch_cache_cutover.cutover_watch_caches_after_update(
        root=root,
        slot=new_slot,
        process_lister=lambda: [(60916, cmd, "birth-60916", None, None), (74360, cmd, "birth-74360", None, None)],
        spawner=_spawner,
        terminator=_terminator,
        is_alive_fn=lambda pid: pid in alive,
        start_time_fn=lambda pid: births.get(pid),
        ready_timeout_s=0.5,
    )
    assert outcome["outcome"] == "cutover"
    assert len(spawned) == 1
    assert spawned[0][1] == new_slot
    expected_default_out = str(terminal_bridge_cache.default_title_cache_path("demo-project").resolve())
    assert spawned[0][2] == [
        "--project", "demo-project", "--auto-open", "--include-remote", "--out", expected_default_out,
    ]
    assert sorted(terminated) == [(60916, "birth-60916"), (74360, "birth-74360")]


def test_cutover_watch_caches_clears_dead_census_candidate_and_refuses_reused_pid(tmp_path: Path) -> None:
    root = tmp_path / ".worktree-manager"
    old_launcher = root / "versions" / "0.16.22-dev1" / ".runtime-bootstrap" / "runtime_launcher.py"
    new_launcher = root / "versions" / "0.18.2-dev1" / ".runtime-bootstrap" / "runtime_launcher.py"
    new_slot = root / "versions" / "0.18.2-dev1"
    old_cmd = f'python "{old_launcher}" -m worktree_manager terminal watch-cache --project demo-project'
    new_cmd = f'python "{new_launcher}" -m worktree_manager terminal watch-cache --project demo-project'
    key = watch_cache_cutover.watch_cache_key(
        "demo-project", terminal_bridge_cache.default_title_cache_path("demo-project").resolve(),
    )

    # Dead census candidate (55555) exited after enumeration; must spawn a fresh replacement instead of
    # skipping spawn and killing the incumbent. Also simulate PID reuse on old PID 74360.
    alive: set[int] = {74360}
    births: dict[int, str] = {74360: "reused-birth-unrelated"}
    spawned: list[int] = []
    terminated: list[int] = []

    def _spawner(r: Path, slot: Path, args: Any, aw_home: str = "") -> int:
        alive.add(88002)
        births[88002] = "birth-88002"
        spawned.append(88002)
        watch_cache_cutover.record_watch_cache_marker(
            r, key, pid=88002, version=slot.name, watch_args=list(args),
            agent_worktrees_home=aw_home, start_time="birth-88002", ready=True,
        )
        return 88002

    def _terminator(pid: int, expected_birth: str | None) -> bool:
        if expected_birth is None or births.get(pid) != expected_birth:
            return False
        terminated.append(pid)
        return True

    outcome = watch_cache_cutover.cutover_watch_caches_after_update(
        root=root,
        slot=new_slot,
        process_lister=lambda: [
            (55555, new_cmd, "dead-birth-55555", None, None),
            (74360, old_cmd, "original-birth-74360", None, None),
        ],
        spawner=_spawner,
        terminator=_terminator,
        is_alive_fn=lambda pid: pid in alive,
        start_time_fn=lambda pid: births.get(pid),
        ready_timeout_s=0.5,
    )
    assert spawned == [88002]
    assert terminated == []  # PID 74360 had a reused birth identity and was NOT killed.
    assert outcome["cutovers"][0]["retired_pids"] == []


def test_cutover_watch_caches_resolves_relative_out_or_skips_when_cwd_unknown(tmp_path: Path) -> None:
    root = tmp_path / ".worktree-manager"
    incumbent_cwd = tmp_path / "work"
    incumbent_cwd.mkdir()
    old_launcher = root / "versions" / "0.16.22-dev1" / ".runtime-bootstrap" / "runtime_launcher.py"
    new_slot = root / "versions" / "0.18.2-dev1"
    cmd = f'python "{old_launcher}" -m worktree_manager terminal watch-cache --project demo-project --out cache/titles.json'
    expected_abs = (incumbent_cwd / "cache" / "titles.json").resolve()
    key = watch_cache_cutover.watch_cache_key("demo-project", expected_abs)

    # Unknown cwd -> skipped, incumbent untouched.
    terminated: list[int] = []

    def _record_skip_term(pid: int, _b: str | None) -> bool:
        terminated.append(pid)
        return True

    skipped = watch_cache_cutover.cutover_watch_caches_after_update(
        root=root,
        slot=new_slot,
        process_lister=lambda: [(7001, cmd, "b-7001", None)],
        spawner=lambda _r, _s, _a: 9999,
        terminator=_record_skip_term,
        is_alive_fn=lambda _p: True,
        start_time_fn=lambda _p: "b-7001",
    )
    assert skipped["outcome"] == "noop"
    assert skipped["skipped"][0]["reason"] == "unresolvable-relative-out"
    assert terminated == []

    # Known cwd -> resolved absolute --out forwarded to replacement.
    forwarded_args: list[list[str]] = []
    alive: set[int] = {7001}
    births: dict[int, str] = {7001: "b-7001"}

    def _spawner(r: Path, slot: Path, args: Any, aw_home: str = "") -> int:
        forwarded_args.append(list(args))
        alive.add(7002)
        births[7002] = "b-7002"
        watch_cache_cutover.record_watch_cache_marker(
            r, key, pid=7002, version=slot.name, watch_args=list(args),
            agent_worktrees_home=aw_home, start_time="b-7002", ready=True,
        )
        return 7002

    migrated = watch_cache_cutover.cutover_watch_caches_after_update(
        root=root,
        slot=new_slot,
        process_lister=lambda: [(7001, cmd, "b-7001", incumbent_cwd)],
        env_reader=lambda _pid: {"home_kind": "home", "home_path": tmp_path, "agent_worktrees_home": ""},
        spawner=_spawner,
        terminator=lambda pid, b: births.get(pid) == b,
        is_alive_fn=lambda pid: pid in alive,
        start_time_fn=lambda pid: births.get(pid),
        ready_timeout_s=0.5,
    )
    assert migrated["outcome"] == "cutover"
    assert forwarded_args == [["--project", "demo-project", "--out", str(expected_abs)]]


def test_bootstrap_activation_skips_watch_cache_migration_when_cutover_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "manager"
    slot = root / "versions" / "1.2.3"
    (slot / ".runtime-bootstrap").mkdir(parents=True)
    called: list[tuple[Path, Path]] = []

    monkeypatch.setattr(sys, "prefix", str(slot))
    monkeypatch.setattr(
        mux_daemon_cutover,
        "activate_after_update",
        lambda **_kw: {"action": "cutover", "result": {"ok": False, "error": "health-timeout"}},
    )
    def _fake_cutover(r: Path, s: Path) -> dict[str, Any]:
        called.append((r, s))
        return {"outcome": "cutover"}

    monkeypatch.setattr(bootstrap_activation, "_cutover_watch_caches", _fake_cutover)
    code = bootstrap_activation.main(["--root", str(root)])
    assert code == 1
    assert called == []


def test_watch_title_cache_backs_off_on_cutover_error_and_exits_on_cutover(tmp_path: Path) -> None:
    out_file = tmp_path / "title-cache.json"
    calls = 0

    def _checker() -> dict[str, Any] | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise watch_cache_cutover.WatchCacheCutoverError("spawn failed")
        return {"action": "cutover", "from_version": "0.18.1-dev1", "to_version": "0.18.2-dev1", "replacement_pid": 9999}

    res = terminal_bridge_cache.watch_title_cache(
        "demo-project",
        out_path=out_file,
        interval_s=0.05,
        snapshot_reader=lambda _p, **_kw: {"ok": True, "entries": []},
        sleep_fn=lambda _s, _e: None,
        upgrade_check_interval_s=0.05,
        upgrade_checker=_checker,
    )
    assert calls == 2
    assert res["ok"] is True
    assert res["cutover"]["action"] == "cutover"
    assert res["cutover"]["replacement_pid"] == 9999


def test_maybe_cutover_self_ignores_older_marker_when_current_and_holds_during_pending_activation(
    tmp_path: Path,
) -> None:
    root = tmp_path / ".worktree-manager"
    out_file = tmp_path / "title-cache.json"
    key = watch_cache_cutover.watch_cache_key("demo-project", out_file)
    # A live older-version marker must NOT cause the currently selected watcher to exit.
    watch_cache_cutover.record_watch_cache_marker(
        root, key, pid=4001, version="0.18.1-dev1", watch_args=["--project", "demo-project"],
        out_path=out_file, start_time="birth-4001", ready=True,
    )
    assert (
        watch_cache_cutover.maybe_cutover_self(
            root=root,
            running_version="0.18.2-dev1",
            project="demo-project",
            out_path=out_file,
            watch_args=["--project", "demo-project", "--out", str(out_file)],
            version_reader=lambda _r: "0.18.2-dev1",
            is_alive_fn=lambda pid: pid == 4001,
            start_time_fn=lambda pid: "birth-4001" if pid == 4001 else None,
            my_pid=4002,
        )
        is None
    )
    # Pre-publication activation: replacement 0.18.2 must NOT bounce back to 0.18.1 while within the
    # bounded activation grace window, but MUST migrate back once that grace window expires (e.g. if
    # activation rolled back to 0.18.1 before the first periodic check).
    assert (
        watch_cache_cutover.maybe_cutover_self(
            root=root,
            running_version="0.18.2-dev1",
            project="demo-project",
            out_path=out_file,
            watch_args=["--project", "demo-project", "--out", str(out_file)],
            pending_activation_prev="0.18.1-dev1",
            pending_activation_deadline=100.0,
            monotonic_fn=lambda: 50.0,
            version_reader=lambda _r: "0.18.1-dev1",
            is_alive_fn=lambda pid: pid == 4001,
            start_time_fn=lambda pid: "birth-4001" if pid == 4001 else None,
            my_pid=4002,
        )
        is None
    )
    after_grace = watch_cache_cutover.maybe_cutover_self(
        root=root,
        running_version="0.18.2-dev1",
        project="demo-project",
        out_path=out_file,
        watch_args=["--project", "demo-project", "--out", str(out_file)],
        pending_activation_prev="0.18.1-dev1",
        pending_activation_deadline=100.0,
        monotonic_fn=lambda: 100.0,
        version_reader=lambda _r: "0.18.1-dev1",
        is_alive_fn=lambda pid: pid == 4001,
        start_time_fn=lambda pid: "birth-4001" if pid == 4001 else None,
        my_pid=4002,
    )
    assert after_grace == {
        "action": "superseded",
        "from_version": "0.18.2-dev1",
        "to_version": "0.18.1-dev1",
        "replacement_pid": 4001,
    }


def test_cutover_watch_caches_preserves_incumbent_for_live_unready_census_and_custom_home(tmp_path: Path) -> None:
    root = tmp_path / ".worktree-manager"
    custom_home = tmp_path / "custom-home"
    custom_home.mkdir()
    old_launcher = root / "versions" / "0.16.22-dev1" / ".runtime-bootstrap" / "runtime_launcher.py"
    new_launcher = root / "versions" / "0.18.2-dev1" / ".runtime-bootstrap" / "runtime_launcher.py"
    new_slot = root / "versions" / "0.18.2-dev1"
    old_cmd = f'python "{old_launcher}" -m worktree_manager terminal watch-cache --project demo-project'
    new_cmd = f'python "{new_launcher}" -m worktree_manager terminal watch-cache --project demo-project'

    # 1. Live but unready census replacement -> incumbent preserved, no duplicate spawn.
    terminated: list[int] = []
    spawned: list[list[str]] = []
    alive: set[int] = {5001, 5002}
    births: dict[int, str] = {5001: "b-5001", 5002: "b-5002"}

    def _rec_term(pid: int, _b: str | None) -> bool:
        terminated.append(pid)
        return True

    def _rec_spawn(_r: Path, _s: Path, args: Any) -> int:
        spawned.append(list(args))
        return 5003

    unready = watch_cache_cutover.cutover_watch_caches_after_update(
        root=root,
        slot=new_slot,
        process_lister=lambda: [
            (5002, new_cmd, "b-5002", None, custom_home),
            (5001, old_cmd, "b-5001", None, custom_home),
        ],
        spawner=_rec_spawn,
        terminator=_rec_term,
        is_alive_fn=lambda pid: pid in alive,
        start_time_fn=lambda pid: births.get(pid),
        ready_timeout_s=0.05,
    )
    assert unready["outcome"] == "partial"
    assert unready["cutovers"][0]["reason"] == "census-replacement-unready"
    assert terminated == []
    assert spawned == []

    # 2. Custom WORKTREE_MANAGER_HOME destination is forwarded explicitly via --out.
    expected_out = terminal_bridge_cache.default_title_cache_path("demo-project", home_dir=custom_home).resolve()
    key = watch_cache_cutover.watch_cache_key("demo-project", expected_out)

    def _spawn_custom(r: Path, slot: Path, args: Any, aw_home: str = "") -> int:
        spawned.append(list(args))
        alive.add(5003)
        births[5003] = "b-5003"
        watch_cache_cutover.record_watch_cache_marker(
            r, key, pid=5003, version=slot.name, watch_args=list(args),
            out_path=expected_out, agent_worktrees_home=aw_home, start_time="b-5003", ready=True,
        )
        return 5003

    migrated = watch_cache_cutover.cutover_watch_caches_after_update(
        root=root,
        slot=new_slot,
        process_lister=lambda: [(5001, old_cmd, "b-5001", None, custom_home)],
        spawner=_spawn_custom,
        terminator=_rec_term,
        is_alive_fn=lambda pid: pid in alive,
        start_time_fn=lambda pid: births.get(pid),
        ready_timeout_s=0.5,
    )
    assert migrated["outcome"] == "cutover"
    assert spawned == [["--project", "demo-project", "--out", str(expected_out)]]
    assert terminated == [5001]


def test_watch_title_cache_does_not_publish_ready_marker_when_initial_read_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / ".worktree-manager"
    slot = root / "versions" / "0.18.2-dev1"
    slot.mkdir(parents=True)
    out_file = tmp_path / "title-cache.json"
    monkeypatch.setattr("worktree_manager.runtime_identity.running_slot", lambda: slot)
    monkeypatch.setattr("worktree_manager.self_install.current_version", lambda _r: "0.18.2-dev1")
    stop = watch_cache_cutover.watch_cache_key("demo-project", out_file.resolve())
    calls = 0

    def _failing_reader(_p: str, **_kw: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"ok": False, "entries": []}

    import threading
    ev = threading.Event()

    def _sleep(_s: float, _e: Any) -> None:
        ev.set()

    res = terminal_bridge_cache.watch_title_cache(
        "demo-project",
        out_path=out_file,
        interval_s=0.05,
        stop_event=ev,
        snapshot_reader=_failing_reader,
        sleep_fn=_sleep,
    )
    assert calls >= 1
    assert res["ok"] is False
    assert watch_cache_cutover.read_watch_cache_marker(root, stop) is None


def test_maybe_cutover_self_supports_rollback_to_pre_marker_slot_and_old_slot_after_advance(tmp_path: Path) -> None:
    root = tmp_path / ".worktree-manager"
    old_slot = root / "versions" / "0.17.0-dev1"
    old_slot.mkdir(parents=True)  # No watch_cache_cutover.py inside -> pre-marker rollback slot.
    out_file = tmp_path / "title-cache.json"
    alive: set[int] = {8001}
    births: dict[int, str] = {8001: "b-8001"}

    def _spawn_legacy(_r: Path, _s: Path, _a: Any) -> int:
        alive.add(8002)
        births[8002] = "b-8002"
        return 8002

    # Rollback from 0.18.2 -> 0.17.0 (pre-marker slot) succeeds without waiting for a marker that 0.17.0 cannot write.
    res = watch_cache_cutover.maybe_cutover_self(
        root=root,
        running_version="0.18.2-dev1",
        project="demo-project",
        out_path=out_file,
        watch_args=["--project", "demo-project", "--out", str(out_file)],
        version_reader=lambda _r: "0.17.0-dev1",
        spawner=_spawn_legacy,
        is_alive_fn=lambda pid: pid in alive,
        start_time_fn=lambda pid: births.get(pid),
        ready_timeout_s=0.05,
        sleep_fn=lambda _s: None,
        my_pid=8001,
    )
    assert res == {
        "action": "cutover",
        "from_version": "0.18.2-dev1",
        "to_version": "0.17.0-dev1",
        "replacement_pid": 8002,
    }


def test_cutover_watch_caches_preserves_wm_home_vs_home_and_skips_uninspectable_env(tmp_path: Path) -> None:
    root = tmp_path / ".worktree-manager"
    wm_override = tmp_path / "custom-wm-cache"
    wm_override.mkdir()
    old_launcher = root / "versions" / "0.16.22-dev1" / ".runtime-bootstrap" / "runtime_launcher.py"
    new_slot = root / "versions" / "0.18.2-dev1"
    old_cmd = f'python "{old_launcher}" -m worktree_manager terminal watch-cache --project demo-project'

    # 1. Unavailable environment inspection -> incumbent preserved (skipped, never retargeted).
    uninsp = watch_cache_cutover.cutover_watch_caches_after_update(
        root=root,
        slot=new_slot,
        process_lister=lambda: [(9101, old_cmd, "b-9101", None)],
        env_reader=lambda _pid: None,
        is_alive_fn=lambda _p: True,
        start_time_fn=lambda _p: "b-9101",
    )
    assert uninsp["outcome"] == "noop"
    assert uninsp["skipped"][0]["reason"] == "unresolvable-cache-destination"

    # 2. WORKTREE_MANAGER_HOME=/custom-wm-cache -> /custom-wm-cache/terminal-bridge-cache/demo-project.json (NO extra .worktree-manager).
    expected_wm_out = (wm_override / "terminal-bridge-cache" / "demo-project.json").resolve()
    key = watch_cache_cutover.watch_cache_key("demo-project", expected_wm_out)
    forwarded: list[list[str]] = []
    alive: set[int] = {9101}
    births: dict[int, str] = {9101: "b-9101"}

    def _spawn(r: Path, slot: Path, args: Any, aw_home: str = "") -> int:
        forwarded.append(list(args))
        alive.add(9102)
        births[9102] = "b-9102"
        watch_cache_cutover.record_watch_cache_marker(
            r, key, pid=9102, version=slot.name, watch_args=list(args),
            out_path=expected_wm_out, agent_worktrees_home=aw_home, start_time="b-9102", ready=True,
        )
        return 9102

    migrated = watch_cache_cutover.cutover_watch_caches_after_update(
        root=root,
        slot=new_slot,
        process_lister=lambda: [(9101, old_cmd, "b-9101", None)],
        env_reader=lambda _pid: {"home_kind": "wm_home", "home_path": wm_override, "agent_worktrees_home": ""},
        spawner=_spawn,
        terminator=lambda pid, b: births.get(pid) == b,
        is_alive_fn=lambda pid: pid in alive,
        start_time_fn=lambda pid: births.get(pid),
        ready_timeout_s=0.5,
    )
    assert migrated["outcome"] == "cutover"
    assert forwarded == [["--project", "demo-project", "--out", str(expected_wm_out)]]


def test_slot_supports_ready_marker_detects_nested_venv_and_enforces_ready_ack(tmp_path: Path) -> None:
    root = tmp_path / ".worktree-manager"

    # Nested Windows .venv application slot -> modern ready-marker contract.
    win_nested = root / "versions" / "0.19.0-win"
    win_mod = win_nested / ".venv" / "Lib" / "site-packages" / "worktree_manager" / "watch_cache_cutover.py"
    win_mod.parent.mkdir(parents=True)
    win_mod.write_text("# ready\n", encoding="utf-8")
    assert watch_cache_cutover.slot_supports_ready_marker(win_nested) is True

    # Nested POSIX .venv application slot -> modern ready-marker contract.
    posix_nested = root / "versions" / "0.19.0-posix"
    posix_mod = posix_nested / ".venv" / "lib" / "python3.12" / "site-packages" / "worktree_manager" / "watch_cache_cutover.py"
    posix_mod.parent.mkdir(parents=True)
    posix_mod.write_text("# ready\n", encoding="utf-8")
    assert watch_cache_cutover.slot_supports_ready_marker(posix_nested) is True

    # Legacy nested .venv slot without watch_cache_cutover.py -> legacy compatibility path.
    legacy_nested = root / "versions" / "0.16.0-legacy"
    (legacy_nested / ".venv" / "Lib" / "site-packages" / "worktree_manager").mkdir(parents=True)
    assert watch_cache_cutover.slot_supports_ready_marker(legacy_nested) is False

    # End-to-end: maybe_cutover_self against a nested .venv modern slot MUST require ready ack
    # (must NOT take the legacy path when the child fails to publish a ready marker).
    alive: set[int] = {9201, 9202}
    births: dict[int, str] = {9201: "b-9201", 9202: "b-9202"}
    with pytest.raises(watch_cache_cutover.WatchCacheCutoverError, match="ready acknowledgement"):
        watch_cache_cutover.maybe_cutover_self(
            root=root,
            running_version="0.18.1-dev1",
            project="demo-project",
            out_path=None,
            watch_args=["--project", "demo-project"],
            version_reader=lambda _r: "0.19.0-win",
            spawner=lambda _r, _s, _a: 9202,
            is_alive_fn=lambda pid: pid in alive,
            start_time_fn=lambda pid: births.get(pid),
            ready_timeout_s=0.05,
            my_pid=9201,
        )


def test_watch_title_cache_clears_pending_activation_on_rollback_before_first_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / ".worktree-manager"
    slot_b = root / "versions" / "0.18.2-dev1"
    slot_b.mkdir(parents=True)
    slot_a = root / "versions" / "0.18.1-dev1"
    slot_a.mkdir(parents=True)
    out_file = tmp_path / "title-cache.json"

    # Activation spawned B from A, then rolled back to A before B's first periodic upgrade poll.
    monkeypatch.setenv(watch_cache_cutover.ACTIVATING_FROM_ENV_VAR, "0.18.1-dev1")
    monkeypatch.setattr(watch_cache_cutover, "DEFAULT_ACTIVATION_GRACE_S", 0.0)
    monkeypatch.setattr("worktree_manager.runtime_identity.running_slot", lambda: slot_b)
    monkeypatch.setattr("worktree_manager.self_install.current_version", lambda _r: "0.18.1-dev1")

    seen_calls: list[dict[str, Any]] = []

    def _fake_cutover(**kwargs: Any) -> dict[str, Any] | None:
        seen_calls.append(kwargs)
        assert kwargs["pending_activation_prev"] is None
        return {
            "action": "cutover",
            "from_version": "0.18.2-dev1",
            "to_version": "0.18.1-dev1",
            "replacement_pid": 9301,
        }

    monkeypatch.setattr(watch_cache_cutover, "maybe_cutover_self", _fake_cutover)

    import time as _time

    res = terminal_bridge_cache.watch_title_cache(
        "demo-project",
        out_path=out_file,
        interval_s=0.05,
        snapshot_reader=lambda _p, **_kw: {"ok": True, "entries": []},
        sleep_fn=lambda _s, _e: _time.sleep(0.06),
        upgrade_check_interval_s=0.05,
    )
    assert len(seen_calls) == 1
    assert res["cutover"]["to_version"] == "0.18.1-dev1"
    assert res["cutover"]["replacement_pid"] == 9301


def test_cutover_preserves_incumbent_agent_worktrees_home_and_skips_unrecoverable_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / ".worktree-manager"
    incumbent_aw = (tmp_path / "incumbent-aw").resolve()
    installer_aw = (tmp_path / "installer-aw").resolve()
    out_file = (tmp_path / "titles.json").resolve()
    old_launcher = root / "versions" / "0.16.22-dev1" / ".runtime-bootstrap" / "runtime_launcher.py"
    new_slot = root / "versions" / "0.18.2-dev1"
    old_cmd = f'python "{old_launcher}" -m worktree_manager terminal watch-cache --project demo-project --out "{out_file}"'
    key = watch_cache_cutover.watch_cache_key("demo-project", out_file)

    # 1. Unrecoverable source binding (no marker, env inspection unavailable) -> incumbent preserved.
    unrec = watch_cache_cutover.cutover_watch_caches_after_update(
        root=root,
        slot=new_slot,
        process_lister=lambda: [(9401, old_cmd, "b-9401", None)],
        env_reader=lambda _pid: None,
        is_alive_fn=lambda _p: True,
        start_time_fn=lambda _p: "b-9401",
    )
    assert unrec["outcome"] == "noop"
    assert unrec["skipped"][0]["reason"] == "unresolvable-source-binding"

    # 2. Differing AGENT_WORKTREES_HOME: incumbent has incumbent_aw while installer has installer_aw.
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(installer_aw))
    seen_sources: list[str] = []
    alive: set[int] = {9401}
    births: dict[int, str] = {9401: "b-9401"}

    def _spawn(r: Path, slot: Path, args: Any, aw_home: str) -> int:
        seen_sources.append(aw_home)
        alive.add(9402)
        births[9402] = "b-9402"
        watch_cache_cutover.record_watch_cache_marker(
            r, key, pid=9402, version=slot.name, watch_args=list(args),
            out_path=out_file, agent_worktrees_home=aw_home, start_time="b-9402", ready=True,
        )
        return 9402

    migrated = watch_cache_cutover.cutover_watch_caches_after_update(
        root=root,
        slot=new_slot,
        process_lister=lambda: [(9401, old_cmd, "b-9401", None)],
        env_reader=lambda _pid: {
            "home_kind": "home",
            "home_path": tmp_path,
            "agent_worktrees_home": str(incumbent_aw),
        },
        spawner=_spawn,
        terminator=lambda pid, b: births.get(pid) == b,
        is_alive_fn=lambda pid: pid in alive,
        start_time_fn=lambda pid: births.get(pid),
        ready_timeout_s=0.5,
    )
    assert migrated["outcome"] == "cutover"
    assert seen_sources == [str(incumbent_aw)]

    # 3. Verify spawn_watch_cache_slot explicitly sets incumbent override or clears installer override.
    captured_envs: list[dict[str, str]] = []
    (new_slot / ".runtime-bootstrap").mkdir(parents=True, exist_ok=True)
    (new_slot / ".runtime-bootstrap" / "runtime_launcher.py").write_text("# stub\n", encoding="utf-8")

    class _FakeRuntime:
        def slot_python(self, _r: Path, _v: str) -> Path:
            return Path(sys.executable)

        def is_complete(self, _r: Path, _v: str) -> bool:
            return True

    class _FakeInstaller:
        runtime = _FakeRuntime()

    class _FakeHandle:
        pid = 9499

        def poll(self) -> None:
            return None

    def _fake_spawn_daemon(_argv: Any, **kw: Any) -> _FakeHandle:
        captured_envs.append(dict(kw["env"]))
        return _FakeHandle()

    monkeypatch.setattr("worktree_manager.self_install._runtime_installer", lambda: _FakeInstaller())
    monkeypatch.setattr(watch_cache_cutover, "spawn_daemon", _fake_spawn_daemon)
    watch_cache_cutover.spawn_watch_cache_slot(
        root=root, slot=new_slot, watch_args=["--project", "demo-project"], agent_worktrees_home=str(incumbent_aw),
    )
    watch_cache_cutover.spawn_watch_cache_slot(
        root=root, slot=new_slot, watch_args=["--project", "demo-project"], agent_worktrees_home="",
    )
    assert captured_envs[0].get("AGENT_WORKTREES_HOME") == str(incumbent_aw)
    assert "AGENT_WORKTREES_HOME" not in captured_envs[1]


def test_cutover_resolves_relative_wm_home_against_incumbent_cwd_or_skips(tmp_path: Path) -> None:
    root = tmp_path / ".worktree-manager"
    incumbent_cwd = tmp_path / "incumbent-workdir"
    incumbent_cwd.mkdir()
    old_launcher = root / "versions" / "0.16.22-dev1" / ".runtime-bootstrap" / "runtime_launcher.py"
    new_slot = root / "versions" / "0.18.2-dev1"
    old_cmd = f'python "{old_launcher}" -m worktree_manager terminal watch-cache --project demo-project'
    rel_env = {"home_kind": "wm_home", "home_path": Path("cache"), "agent_worktrees_home": ""}

    # 1. Missing incumbent CWD -> skipped, never resolved against helper's CWD.
    skipped = watch_cache_cutover.cutover_watch_caches_after_update(
        root=root,
        slot=new_slot,
        process_lister=lambda: [(9501, old_cmd, "b-9501", None)],
        env_reader=lambda _pid: rel_env,
        is_alive_fn=lambda _p: True,
        start_time_fn=lambda _p: "b-9501",
    )
    assert skipped["outcome"] == "noop"
    assert skipped["skipped"][0]["reason"] == "unresolvable-cache-destination"

    # 2. Known incumbent CWD -> resolves relative WORKTREE_MANAGER_HOME against incumbent CWD.
    expected_out = (incumbent_cwd / "cache" / "terminal-bridge-cache" / "demo-project.json").resolve()
    key = watch_cache_cutover.watch_cache_key("demo-project", expected_out)
    forwarded: list[list[str]] = []
    alive: set[int] = {9501}
    births: dict[int, str] = {9501: "b-9501"}

    def _spawn(r: Path, slot: Path, args: Any, aw_home: str) -> int:
        forwarded.append(list(args))
        alive.add(9502)
        births[9502] = "b-9502"
        watch_cache_cutover.record_watch_cache_marker(
            r, key, pid=9502, version=slot.name, watch_args=list(args),
            out_path=expected_out, agent_worktrees_home=aw_home, start_time="b-9502", ready=True,
        )
        return 9502

    migrated = watch_cache_cutover.cutover_watch_caches_after_update(
        root=root,
        slot=new_slot,
        process_lister=lambda: [(9501, old_cmd, "b-9501", incumbent_cwd)],
        env_reader=lambda _pid: rel_env,
        spawner=_spawn,
        terminator=lambda pid, b: births.get(pid) == b,
        is_alive_fn=lambda pid: pid in alive,
        start_time_fn=lambda pid: births.get(pid),
        ready_timeout_s=0.5,
    )
    assert migrated["outcome"] == "cutover"
    assert forwarded == [["--project", "demo-project", "--out", str(expected_out)]]


def test_terminate_pid_if_identity_uses_darwin_kqueue_terminator_on_macos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zdd import diagnostics

    from worktree_manager import mux_footprint_handoff, watch_cache_process

    darwin_calls: list[tuple[int, str | None, float]] = []

    def _fake_darwin_term(pid: int, birth: str | None, *, exit_timeout: float) -> dict[str, Any]:
        darwin_calls.append((pid, birth, exit_timeout))
        return {"killed": True, "identity_verified": True, "exit_confirmed": True, "method": "darwin-kqueue"}

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(mux_footprint_handoff, "_terminate_darwin", _fake_darwin_term)
    monkeypatch.setattr(
        diagnostics,
        "terminate_pid_if_identity",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not call pidfd path on darwin")),
    )
    ok = watch_cache_process.terminate_pid_if_identity(
        9601,
        expected_start_time="darwin-birth-9601",
        start_time_fn=lambda _p: "darwin-birth-9601",
    )
    assert ok is True
    assert darwin_calls == [(9601, "darwin-birth-9601", 5.0)]


def test_self_handoff_passes_captured_absolute_agent_worktrees_home_across_cwd_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / ".worktree-manager"
    slot_a = root / "versions" / "0.18.1-dev1"
    slot_b = root / "versions" / "0.18.2-dev1"
    slot_a.mkdir(parents=True)
    (slot_b / ".runtime-bootstrap").mkdir(parents=True)
    (slot_b / ".runtime-bootstrap" / "runtime_launcher.py").write_text("# stub\n", encoding="utf-8")
    incumbent_cwd = tmp_path / "incumbent-dir"
    incumbent_cwd.mkdir()
    out_file = (tmp_path / "titles.json").resolve()
    expected_aw = (incumbent_cwd / "rel-aw").resolve()

    monkeypatch.chdir(incumbent_cwd)
    monkeypatch.setenv("AGENT_WORKTREES_HOME", "rel-aw")
    monkeypatch.setattr("worktree_manager.runtime_identity.running_slot", lambda: slot_a)
    monkeypatch.setattr("worktree_manager.self_install.current_version", lambda _r: "0.18.2-dev1")

    captured_aw: list[str | None] = []
    alive: set[int] = {9701}
    births: dict[int, str] = {9701: "b-9701"}
    key = watch_cache_cutover.watch_cache_key("demo-project", out_file)

    def _fake_spawn_slot(
        *,
        root: Path,
        slot: Path,
        watch_args: Any,
        activating_from: str | None = None,
        agent_worktrees_home: str | None = None,
    ) -> int:
        captured_aw.append(agent_worktrees_home)
        alive.add(9702)
        births[9702] = "b-9702"
        watch_cache_cutover.record_watch_cache_marker(
            root, key, pid=9702, version=slot.name, watch_args=list(watch_args),
            out_path=out_file, agent_worktrees_home=agent_worktrees_home, start_time="b-9702", ready=True,
        )
        return 9702

    orig_maybe = watch_cache_cutover.maybe_cutover_self

    def _wrapped_maybe(**kwargs: Any) -> dict[str, Any] | None:
        return orig_maybe(
            **kwargs,
            is_alive_fn=lambda pid: pid in alive,
            start_time_fn=lambda pid: births.get(pid),
            slot_supports_ready_fn=lambda _s: True,
            my_pid=9701,
        )

    monkeypatch.setattr(watch_cache_cutover, "spawn_watch_cache_slot", _fake_spawn_slot)
    monkeypatch.setattr(watch_cache_cutover, "maybe_cutover_self", _wrapped_maybe)

    import time as _time

    res = terminal_bridge_cache.watch_title_cache(
        "demo-project",
        out_path=out_file,
        interval_s=0.05,
        snapshot_reader=lambda _p, **_kw: {"ok": True, "entries": []},
        sleep_fn=lambda _s, _e: _time.sleep(0.06),
        upgrade_check_interval_s=0.05,
    )
    assert captured_aw == [str(expected_aw)]
    assert res["cutover"]["action"] == "cutover"
    assert res["cutover"]["replacement_pid"] == 9702


def test_auto_open_close_cooldown_persists_across_upgrade_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    root = tmp_path / ".worktree-manager"
    slot_a = root / "versions" / "0.18.1-dev1"
    slot_b = root / "versions" / "0.18.2-dev1"
    slot_a.mkdir(parents=True)
    slot_b.mkdir(parents=True)
    out_file = (tmp_path / "titles.json").resolve()
    snap = {
        "ok": True,
        "local_available": True,
        "mirror_available": True,
        "entries": [
            {
                "worktree_id": "wt-cool-1",
                "origin_env_id": "local:win",
                "is_local": True,
                "status": "active",
                "state": "active",
                "mux_live": True,
                "interface": "copilot-cli",
                "attach_ready": True,
                "command": ["echo", "hi"],
            }
        ],
    }

    # Process A (old slot) observes the tab open on tick 1, then closed manually on tick 2 -> enters cooldown.
    isolated_home = tmp_path / "no-monitor"
    monkeypatch.setattr("worktree_manager.runtime_identity.running_slot", lambda: slot_a)
    monkeypatch.setattr("worktree_manager.self_install.current_version", lambda _r: "0.18.1-dev1")
    open_calls_a: list[dict[str, Any]] = []
    list_phase = 0
    ev_a = threading.Event()

    def _term_a(payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal list_phase
        if payload.get("op") == "list":
            list_phase += 1
            if list_phase == 1:
                return {"ok": True, "panes": [{"pane_id": 1, "tab_id": 1, "worktree_id": "wt-cool-1", "origin_env_id": "local:win", "user_vars": {"WT_ID": "wt-cool-1"}}]}
            ev_a.set()
            return {"ok": True, "panes": []}
        open_calls_a.append(payload)
        return {"ok": True, "pane_id": 2}

    import time as _time

    terminal_bridge_cache.watch_title_cache(
        "demo-project",
        out_path=out_file,
        runtime_home=isolated_home,
        interval_s=0.05,
        pane_probe_interval_s=0.05,
        close_cooldown_s=300.0,
        auto_open=True,
        stop_event=ev_a,
        snapshot_reader=lambda _p, **_kw: snap,
        terminal_caller=_term_a,
        sleep_fn=lambda _s, _e: _time.sleep(0.06),
        upgrade_checker=lambda: None,
    )
    assert list_phase == 2
    assert open_calls_a == []

    # Process B (upgraded replacement) starts fresh during the active 300s close cooldown -> MUST NOT reopen wt-cool-1.
    monkeypatch.setattr("worktree_manager.runtime_identity.running_slot", lambda: slot_b)
    monkeypatch.setattr("worktree_manager.self_install.current_version", lambda _r: "0.18.2-dev1")
    open_calls_b: list[dict[str, Any]] = []
    list_b = 0
    ev_b = threading.Event()

    def _term_b(payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal list_b
        if payload.get("op") == "list":
            list_b += 1
            ev_b.set()
            return {"ok": True, "panes": []}
        open_calls_b.append(payload)
        return {"ok": True, "pane_id": 3}

    terminal_bridge_cache.watch_title_cache(
        "demo-project",
        out_path=out_file,
        runtime_home=isolated_home,
        interval_s=0.05,
        close_cooldown_s=300.0,
        auto_open=True,
        stop_event=ev_b,
        snapshot_reader=lambda _p, **_kw: snap,
        terminal_caller=_term_b,
        sleep_fn=lambda _s, _e: ev_b.set(),
        upgrade_checker=lambda: None,
    )
    assert list_b == 1
    assert open_calls_b == []
