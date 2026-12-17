"""Unit tests for resident ``terminal watch-cache`` upgrade-restart cutover."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from worktree_manager import terminal_bridge_cache, watch_cache_cutover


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


def test_extract_slot_version_from_cmdline_handles_win_extended_paths(tmp_path: Path) -> None:
    root = tmp_path / ".worktree-manager"
    old_slot = root / "versions" / "0.16.22-dev1+repair.abc123"
    launcher = old_slot / ".runtime-bootstrap" / "runtime_launcher.py"
    cmdline = (
        f'"\\\\?\\{launcher}" -m worktree_manager terminal watch-cache --project demo'
    )
    assert watch_cache_cutover.extract_slot_version_from_cmdline(cmdline, root=root) == "0.16.22-dev1+repair.abc123"

    other_root = tmp_path / ".other-root"
    assert watch_cache_cutover.extract_slot_version_from_cmdline(cmdline, root=other_root) is None


def test_maybe_cutover_self_spawns_replacement_and_exits_once(tmp_path: Path) -> None:
    root = tmp_path / ".worktree-manager"
    spawned: list[tuple[Path, Path, list[str]]] = []
    alive: set[int] = {9001}

    def _spawner(r: Path, slot: Path, args: Any) -> int:
        spawned.append((r, slot, list(args)))
        alive.add(9002)
        return 9002

    watch_args = ["--project", "demo-project", "--auto-open", "--include-remote"]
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
            my_pid=9001,
        )
        is None
    )
    assert spawned == []

    # Upgraded version -> spawns ONE replacement and records marker.
    res = watch_cache_cutover.maybe_cutover_self(
        root=root,
        running_version="0.18.1-dev1",
        project="demo-project",
        out_path=None,
        watch_args=watch_args,
        version_reader=lambda _r: "0.18.2-dev1",
        spawner=_spawner,
        is_alive_fn=lambda pid: pid in alive,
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

    # A second stale process seeing the live replacement marker yields without spawning a duplicate.
    res2 = watch_cache_cutover.maybe_cutover_self(
        root=root,
        running_version="0.18.1-dev1",
        project="demo-project",
        out_path=None,
        watch_args=watch_args,
        version_reader=lambda _r: "0.18.2-dev1",
        spawner=_spawner,
        is_alive_fn=lambda pid: pid in alive,
        my_pid=9003,
    )
    assert res2 == {
        "action": "superseded",
        "from_version": "0.18.1-dev1",
        "to_version": "0.18.2-dev1",
        "replacement_pid": 9002,
    }
    assert len(spawned) == 1


def test_maybe_cutover_self_does_not_exit_when_spawn_fails(tmp_path: Path) -> None:
    root = tmp_path / ".worktree-manager"
    res = watch_cache_cutover.maybe_cutover_self(
        root=root,
        running_version="0.18.1-dev1",
        project="demo-project",
        out_path=None,
        watch_args=["--project", "demo-project"],
        version_reader=lambda _r: "0.18.2-dev1",
        spawner=lambda _r, _s, _a: None,
        is_alive_fn=lambda _pid: True,
        my_pid=1001,
    )
    assert res is None


def test_cutover_watch_caches_after_update_collapses_parent_child_and_retires_stale(tmp_path: Path) -> None:
    root = tmp_path / ".worktree-manager"
    old_launcher = root / "versions" / "0.16.22-dev1" / ".runtime-bootstrap" / "runtime_launcher.py"
    new_slot = root / "versions" / "0.18.2-dev1"
    cmd = (
        f'python.exe -I -S -B -X utf8 "{old_launcher}" '
        "-m worktree_manager terminal watch-cache --project demo-project --auto-open --include-remote"
    )
    # Simulate Windows venv redirector parent (60916) + child (74360) sharing the same command line.
    spawned: list[tuple[Path, Path, list[str]]] = []
    terminated: list[int] = []
    alive: set[int] = {60916, 74360}

    def _spawner(r: Path, slot: Path, args: Any) -> int:
        spawned.append((r, slot, list(args)))
        alive.add(88001)
        return 88001

    def _terminator(pid: int) -> bool:
        terminated.append(pid)
        alive.discard(pid)
        return True

    outcome = watch_cache_cutover.cutover_watch_caches_after_update(
        root=root,
        slot=new_slot,
        process_lister=lambda: [(60916, cmd), (74360, cmd)],
        spawner=_spawner,
        terminator=_terminator,
        is_alive_fn=lambda pid: pid in alive,
    )
    assert outcome["outcome"] == "cutover"
    assert len(spawned) == 1
    assert spawned[0][1] == new_slot
    assert spawned[0][2] == ["--project", "demo-project", "--auto-open", "--include-remote"]
    assert sorted(terminated) == [60916, 74360]


def test_cutover_watch_caches_after_update_preserves_old_pids_if_spawn_fails(tmp_path: Path) -> None:
    root = tmp_path / ".worktree-manager"
    old_launcher = root / "versions" / "0.16.22-dev1" / ".runtime-bootstrap" / "runtime_launcher.py"
    new_slot = root / "versions" / "0.18.2-dev1"
    cmd = f'python "{old_launcher}" -m worktree_manager terminal watch-cache --project demo-project'
    terminated: list[int] = []

    def _record_term(pid: int) -> bool:
        terminated.append(pid)
        return True

    outcome = watch_cache_cutover.cutover_watch_caches_after_update(
        root=root,
        slot=new_slot,
        process_lister=lambda: [(74360, cmd)],
        spawner=lambda _r, _s, _a: None,
        terminator=_record_term,
        is_alive_fn=lambda _pid: True,
    )
    assert outcome["outcome"] == "partial"
    assert terminated == []


def test_watch_title_cache_exits_cleanly_when_upgrade_checker_cuts_over(tmp_path: Path) -> None:
    out_file = tmp_path / "title-cache.json"
    calls = 0

    def _checker() -> dict[str, Any] | None:
        nonlocal calls
        calls += 1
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
    assert calls == 1
    assert res["ok"] is True
    assert res["cutover"]["action"] == "cutover"
    assert res["cutover"]["replacement_pid"] == 9999
