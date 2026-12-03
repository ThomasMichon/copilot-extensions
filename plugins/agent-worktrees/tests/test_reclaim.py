"""Tests for the precise session->process reclaimer (:mod:`reclaim`).

Cover the pure resolution/classification logic and the ``reclaim`` command's
control flow (dry-run-by-default, self-guard, filters) with the process table,
lock files, and termination boundary mocked -- no real process is killed.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import pytest

from agent_worktrees import __main__ as m
from agent_worktrees import locks, procs, process_table_cache, reclaim, worktree_identity


@pytest.mark.parametrize(("observation", "expected"), [
    ("access-denied", None), ("gone", False), ("exit-unavailable", None),
    ("exited", False), ("image-unavailable", None), ("foreign", False), ("live", True),
])
def test_strict_refresh_preserves_unknown_native_process_observations(
    tmp_path, monkeypatch, observation, expected,
):
    import ctypes
    from types import SimpleNamespace
    from agent_worktrees import config, list_cli, session_liveness, sessions, tracking
    from agent_worktrees.push_timeout import ObservationUnavailable

    entry = tmp_path / "registered"
    entry.mkdir()
    (entry / "inuse.7.lock").touch()
    monkeypatch.setattr(config, "project_name", lambda: "project")
    tracking_dir = config.tracking_dir()
    tracking_dir.mkdir(parents=True, exist_ok=True)
    record = tracking.WorktreeRecord(
        worktree_id="one", branch="worktree/one", worktree_path=str(tmp_path / "checkout"),
        repo="project", machine="host", platform="windows", title="Task",
        started_at="", last_resumed_at="", resume_count=0, status="active",
        completed_at=None, sessions=[tracking.SessionEntry("registered", "")],
        creation_nonce="fixture-incarnation", bound_live=True,
    )
    path = tracking_dir / "one.yaml"
    tracking.save_record(record, path)
    before = path.read_bytes()
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path)
    monkeypatch.setattr(session_liveness.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        ctypes, "get_last_error",
        lambda: 87 if observation == "gone" else 5, raising=False,
    )
    closed = []

    def exit_code(handle, result):
        result._obj.value = 0 if observation == "exited" else 259
        return observation != "exit-unavailable"

    def image(handle, flags, buffer, size):
        buffer.value = "python.exe" if observation == "foreign" else "copilot.exe"
        return observation != "image-unavailable"

    monkeypatch.setattr(sessions, "_get_kernel32", lambda: SimpleNamespace(
        OpenProcess=lambda *_: 0 if observation in {"gone", "access-denied"} else 1,
        GetExitCodeProcess=exit_code,
        QueryFullProcessImageNameW=image,
        CloseHandle=lambda handle: closed.append(handle),
    ))
    monkeypatch.setattr(process_table_cache, "cached", lambda *_: {})
    monkeypatch.setattr(locks, "process_start_time", lambda *_: "birth")
    monkeypatch.setattr(reclaim, "live_bridge_worktrees", lambda **_: set())
    monkeypatch.setattr(
        sessions, "mux_status_many", lambda _: {"one": sessions.MuxInfo(exists=False)},
    )
    stamps = []
    monkeypatch.setattr(
        list_cli.tracking, "stamp_bound_live", lambda *a, **kw: stamps.append(("bound", a)),
    )
    monkeypatch.setattr(
        list_cli.tracking, "stamp_mux_live", lambda *a, **kw: stamps.append(("mux", a)),
    )
    if expected is None:
        with pytest.raises(ObservationUnavailable):
            list_cli._refresh_list_record(record, strict=True)
        assert path.read_bytes() == before and not stamps
    else:
        persisted = list_cli._refresh_list_record(record, strict=True)
        assert persisted.bound_live is expected
        assert tracking.load_record(path).bound_live is expected
        assert not stamps
    assert closed == ([] if observation in {"gone", "access-denied"} else [1])


@pytest.mark.parametrize("observation", ["missing", "malformed", "unreadable", "live", "dead"])
def test_strict_bridge_observation_never_treats_an_unreadable_lock_as_absence(
    tmp_path, monkeypatch, observation,
):
    from agent_worktrees.push_timeout import ObservationUnavailable

    entry = tmp_path / "session"
    entry.mkdir()
    bridge = entry / "bridge.lock"
    if observation != "missing":
        bridge.write_text("{" if observation == "malformed" else json.dumps({
            "pid": 7, "worktree_id": "one",
        }), encoding="utf-8")
    if observation == "unreadable":
        original = Path.read_text

        def denied(path, *args, **kwargs):
            if path == bridge:
                raise PermissionError("bridge lock access denied")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", denied)
    monkeypatch.setattr(reclaim.sessions, "_session_state_dir", lambda: tmp_path)
    monkeypatch.setattr(locks, "lock_is_running", lambda _: observation == "live")
    if observation in {"malformed", "unreadable"}:
        with pytest.raises(ObservationUnavailable):
            reclaim.live_bridge_worktrees(strict=True)
    else:
        assert reclaim.live_bridge_worktrees(strict=True) == ({"one"} if observation == "live" else set())


# ── homing_of / descendants_of (pure) ──────────────────────────────────────
class TestHoming:
    def test_mux_ancestor(self):
        table = {
            100: {"ppid": 50, "name": "copilot.exe"},
            50: {"ppid": 10, "name": "pwsh.exe"},
            10: {"ppid": 1, "name": "psmux.exe"},
            1: {"ppid": 0, "name": "init"},
        }
        assert reclaim.homing_of(100, table) == "mux"

    def test_bare_no_mux_ancestor(self):
        table = {
            100: {"ppid": 50, "name": "copilot.exe"},
            50: {"ppid": 10, "name": "pwsh.exe"},
            10: {"ppid": 1, "name": "windowsterminal.exe"},
            1: {"ppid": 0, "name": "explorer.exe"},
        }
        assert reclaim.homing_of(100, table) == "bare"

    def test_unknown_when_absent(self):
        assert reclaim.homing_of(999, {}) == "unknown"

    def test_tmux_counts_as_mux(self):
        table = {5: {"ppid": 4, "name": "copilot"}, 4: {"ppid": 1, "name": "tmux: server"}}
        assert reclaim.homing_of(5, table) == "mux"

    def test_cycle_is_survived(self):
        # pathological ppid cycle must not loop forever
        table = {2: {"ppid": 3, "name": "a"}, 3: {"ppid": 2, "name": "b"}}
        assert reclaim.homing_of(2, table) == "bare"

    def test_descendants(self):
        table = {
            1: {"ppid": 0, "name": "root"},
            2: {"ppid": 1, "name": "child"},
            3: {"ppid": 2, "name": "grandchild"},
            4: {"ppid": 1, "name": "sibling"},
        }
        assert reclaim.descendants_of(1, table) == {2, 3, 4}
        assert reclaim.descendants_of(2, table) == {3}
        assert reclaim.descendants_of(3, table) == set()


# ── mux_ancestors_of / filter_stop_unreachable / teardown (dotfiles #1447) ──
class TestDetachedMuxReclaim:
    def test_mux_ancestors_of_finds_server(self):
        # copilot -> pwsh -> pwsh -> psmux server (detached) -> root
        table = {
            800: {"ppid": 240, "name": "copilot.exe"},
            240: {"ppid": 150, "name": "pwsh.exe"},
            150: {"ppid": 295, "name": "pwsh.exe"},
            295: {"ppid": 106, "name": "psmux.exe"},
        }
        assert reclaim.mux_ancestors_of(800, table) == [295]
        assert reclaim.mux_ancestors_of(999, table) == []   # absent pid
        # a bare chain has no mux ancestor
        bare = {5: {"ppid": 4, "name": "copilot"}, 4: {"ppid": 1, "name": "pwsh"}}
        assert reclaim.mux_ancestors_of(5, bare) == []

    def test_filter_keeps_unreachable_mux_drops_reachable(self, monkeypatch):
        found = [
            {"pid": 1, "worktree_id": "wtA", "homing": "bare"},
            {"pid": 2, "worktree_id": "wtA", "homing": "mux"},     # detached
            {"pid": 3, "worktree_id": "wtB", "homing": "mux"},     # live/reachable
            {"pid": 4, "worktree_id": "wtC", "homing": "unknown"},
            {"pid": 5, "worktree_id": None, "homing": "mux"},      # no wt -> dropped
        ]
        status = {
            "wtA": reclaim.sessions.MuxInfo(exists=False, clients=0),  # detached
            "wtB": reclaim.sessions.MuxInfo(exists=True, clients=1),   # reachable
        }
        monkeypatch.setattr(reclaim.sessions, "mux_status_many",
                            lambda ids: {i: status.get(i) for i in ids})
        kept = [f["pid"] for f in reclaim.filter_stop_unreachable(found)]
        # bare(1), detached-mux(2), unknown(4) kept; reachable-mux(3) and
        # wt-less mux(5) dropped.
        assert kept == [1, 2, 4]

    def test_filter_preserves_mux_when_reachability_is_unknown(self, monkeypatch):
        found = [{"pid": 2, "worktree_id": "wtA", "homing": "mux"}]
        def _boom(ids):
            raise RuntimeError("psmux not available")
        monkeypatch.setattr(reclaim.sessions, "mux_status_many", _boom)
        assert reclaim.filter_stop_unreachable(found) == []
        monkeypatch.setattr(reclaim, "mux_ancestors_of",
                            lambda *a: pytest.fail("unknown mux must not be torn down"))
        assert reclaim.teardown_detached_mux(found, table={}) == []

    def test_teardown_kills_detached_server_not_warm_pool(self, monkeypatch):
        # server 295 hosts the reaped copilot's pane; it also pre-spawned a
        # nested __warm__ psmux server (249) with its OWN pane child (250) --
        # both must be SPARED (the pool's, not this session's).
        table = {
            800: {"ppid": 240, "name": "copilot.exe"},
            240: {"ppid": 150, "name": "pwsh.exe"},
            150: {"ppid": 295, "name": "pwsh.exe"},
            295: {"ppid": 106, "name": "psmux.exe"},   # detached server
            249: {"ppid": 295, "name": "psmux.exe"},   # __warm__ pool child
            250: {"ppid": 249, "name": "pwsh.exe"},    # warm server's pane
        }
        killed = []
        monkeypatch.setattr(reclaim, "build_process_table", lambda: table)
        from agent_worktrees import procs
        monkeypatch.setattr(procs, "terminate_pid",
                            lambda pid: (killed.append(pid), True)[1])
        # wtA is unreachable (detached)
        monkeypatch.setattr(
            reclaim.sessions, "mux_status_many",
            lambda ids: {i: reclaim.sessions.MuxInfo(exists=False, clients=0)
                         for i in ids})
        targets = [{"pid": 800, "worktree_id": "wtA", "homing": "mux"}]
        out = reclaim.teardown_detached_mux(targets, table=table)
        assert out == [295]                 # the detached server was reaped
        assert 295 in killed                # server killed
        assert 240 in killed and 150 in killed  # pane shell subtree killed
        assert 249 not in killed            # __warm__ pool server spared
        assert 250 not in killed            # ...and its pane subtree spared

    def test_teardown_skips_reachable_mux(self, monkeypatch):
        table = {
            800: {"ppid": 295, "name": "copilot.exe"},
            295: {"ppid": 106, "name": "psmux.exe"},
        }
        killed = []
        from agent_worktrees import procs
        monkeypatch.setattr(procs, "terminate_pid",
                            lambda pid: (killed.append(pid), True)[1])
        monkeypatch.setattr(
            reclaim.sessions, "mux_status_many",
            lambda ids: {i: reclaim.sessions.MuxInfo(exists=True, clients=1)
                         for i in ids})
        targets = [{"pid": 800, "worktree_id": "wtA", "homing": "mux"}]
        assert reclaim.teardown_detached_mux(targets, table=table) == []
        assert killed == []                 # a live, Stop-able mux is untouched


# ── _worktree_id_from_path (pure) ──────────────────────────────────────────
class TestWorktreeIdFromPath:
    def test_dotworktrees_container(self):
        p = r"C:\Data\Src\.worktrees\test-chamber\anomalous-potato-win-20260101-x"
        assert reclaim._worktree_id_from_path(p) == "anomalous-potato-win-20260101-x"

    def test_suffix_worktrees_container(self):
        p = r"C:\Data\Src\copilot-extensions.worktrees\anomalous-potato-win-abc"
        assert reclaim._worktree_id_from_path(p) == "anomalous-potato-win-abc"

    def test_non_worktree_path_is_none(self):
        assert reclaim._worktree_id_from_path(r"C:\Users\me\project") is None


# ── resolve_bound_copilots (session dirs + lock files mocked) ───────────────
def _mk_session(tmp_path, sid, cwd, pids):
    d = tmp_path / sid
    d.mkdir()
    (d / "workspace.yaml").write_text(f"cwd: {cwd}\n", encoding="utf-8")
    for pid in pids:
        (d / f"inuse.{pid}.lock").write_text("x", encoding="utf-8")
    return d


class TestResolveBoundCopilots:
    def test_exact_registry_never_discovers_sibling_sessions(self, monkeypatch, tmp_path):
        _mk_session(tmp_path, "registered", "/home/user", [7])
        _mk_session(tmp_path, "unrelated", "/w/other", [8])
        self._patch(
            monkeypatch, tmp_path, alive={7, 8}, copilots={7, 8},
            wt_map={}, table={7: {"ppid": 0, "name": "copilot"}},
        )

        def forbidden(*args, **kwargs):
            raise AssertionError("exact registered session lookup entered fleet discovery")

        monkeypatch.setattr(type(tmp_path), "iterdir", forbidden)
        monkeypatch.setattr(reclaim, "_resolve_worktree_id_for_cwd", forbidden)
        monkeypatch.setattr(reclaim.tracking, "find_worktree_id_by_session", forbidden)
        rows = reclaim.resolve_bound_copilots(
            worktree_id="wtA", session_ids=["registered"],
        )
        assert [(row["session_id"], row["worktree_id"], row["homing"]) for row in rows] == [
            ("registered", "wtA", "bare"),
        ]

    def test_empty_registry_skips_session_and_process_discovery(self, monkeypatch, tmp_path):
        self._patch(monkeypatch, tmp_path, alive=set(), copilots=set(), wt_map={}, table={})

        def forbidden(*args, **kwargs):
            raise AssertionError("empty registry attempted discovery")

        monkeypatch.setattr(type(tmp_path), "iterdir", forbidden)
        monkeypatch.setattr(reclaim.process_table_cache, "cached", forbidden)
        assert reclaim.resolve_bound_copilots(worktree_id="wtA", session_ids=[]) == []

    def test_exact_registry_rejects_path_escape(self, monkeypatch, tmp_path):
        self._patch(monkeypatch, tmp_path, alive=set(), copilots=set(), wt_map={}, table={})
        with pytest.raises(ValueError, match="Invalid registered session"):
            reclaim.resolve_bound_copilots(worktree_id="wtA", session_ids=["../other"])

    def _patch(self, monkeypatch, tmp_path, *, alive, copilots, wt_map, table):
        monkeypatch.setattr(reclaim.sessions, "_session_state_dir", lambda: tmp_path)
        monkeypatch.setattr(reclaim.sessions, "_is_process_alive", lambda p: p in alive)
        monkeypatch.setattr(reclaim.sessions, "_is_copilot_process", lambda p: p in copilots)
        monkeypatch.setattr(reclaim.sessions, "_is_detached_session", lambda e: False)
        monkeypatch.setattr(reclaim, "_resolve_worktree_id_for_cwd",
                            lambda cwd: wt_map.get(cwd))
        monkeypatch.setattr(reclaim, "build_process_table", lambda: table)
        # resolve_bound_copilots()'s default table now goes through a short-TTL
        # read cache (copilot-extensions#4716: see process_table_cache.py),
        # not build_process_table() directly -- a test that re-patches the
        # table mid-test (this class calls _patch more than once in some
        # tests) must drop any cached snapshot from a prior _patch, or a fast
        # back-to-back call sees the stale one instead of the just-patched
        # table.
        process_table_cache.clear()
        # Neutralize the POSIX tty-upgrade by default (no tmux panes) so these
        # tests stay deterministic on Linux runners; a specific test overrides it.
        from agent_worktrees import remux
        monkeypatch.setattr(remux, "tmux_pane_ttys", lambda mux_bin=None: set())

    def test_bare_by_ppid_upgraded_to_mux_when_tty_is_a_pane(
            self, monkeypatch, tmp_path):
        # A reptyr-adopted Copilot keeps a bare ppid ancestry but its controlling
        # tty is now a tmux pane -> homing must upgrade bare -> mux.
        _mk_session(tmp_path, "sess", "/w/wtA", [777])
        table = {777: {"ppid": 10, "name": "copilot"},
                 10: {"ppid": 1, "name": "bash"}}
        self._patch(monkeypatch, tmp_path, alive={777}, copilots={777},
                    wt_map={"/w/wtA": "wtA"}, table=table)
        monkeypatch.setattr(reclaim.platform, "system", lambda: "Linux")
        from agent_worktrees import remux
        monkeypatch.setattr(remux, "tmux_pane_ttys",
                            lambda mux_bin=None: {"/dev/pts/9"})
        monkeypatch.setattr(remux, "process_tty", lambda pid: "/dev/pts/9")
        rows = reclaim.resolve_bound_copilots()
        assert [r["homing"] for r in rows] == ["mux"]
        _mk_session(tmp_path, "sessA", "/w/wtA", [5668, 35156])
        table = {
            5668: {"ppid": 10, "name": "copilot.exe"},
            10: {"ppid": 1, "name": "windowsterminal.exe"},
            35156: {"ppid": 20, "name": "copilot.exe"},
            20: {"ppid": 2, "name": "psmux.exe"},
        }
        self._patch(monkeypatch, tmp_path, alive={5668, 35156},
                    copilots={5668, 35156}, wt_map={"/w/wtA": "wtA"}, table=table)
        rows = reclaim.resolve_bound_copilots()
        by_pid = {r["pid"]: r for r in rows}
        assert by_pid[5668]["homing"] == "bare"
        assert by_pid[35156]["homing"] == "mux"
        # bare-only filter would keep just the orphan
        bare = [r for r in rows if r["homing"] == "bare"]
        assert [r["pid"] for r in bare] == [5668]

    def test_dead_and_non_copilot_locks_skipped(self, monkeypatch, tmp_path):
        _mk_session(tmp_path, "sessB", "/w/wtB", [111, 222, 333])
        table = {111: {"ppid": 1, "name": "copilot"}}
        # 111 alive+copilot; 222 dead; 333 alive but not copilot (pid reuse)
        self._patch(monkeypatch, tmp_path, alive={111, 333},
                    copilots={111}, wt_map={"/w/wtB": "wtB"}, table=table)
        rows = reclaim.resolve_bound_copilots()
        assert [r["pid"] for r in rows] == [111]

    def test_fleet_scan_reads_only_lock_names_in_sorted_session_order(self, monkeypatch, tmp_path):
        _mk_session(tmp_path, "s2", "/w/b", [2])
        sess = _mk_session(tmp_path, "s1", "/w/a", [1])
        (sess / "inuse.notapid.lock").write_text("x", encoding="utf-8")
        (sess / "inuse.3.lock.tmp").write_text("x", encoding="utf-8")
        (sess / "other.4.lock").write_text("x", encoding="utf-8")
        (tmp_path / "loose-file").write_text("x", encoding="utf-8")
        table = {n: {"ppid": 0, "name": "copilot"} for n in (1, 2, 3, 4)}
        self._patch(monkeypatch, tmp_path, alive={1, 2, 3, 4}, copilots={1, 2, 3, 4},
                    wt_map={"/w/a": "a", "/w/b": "b"}, table=table)
        assert reclaim._lock_pids(sess) == [1]
        rows = reclaim.resolve_bound_copilots()
        assert [(r["session_id"], r["pid"]) for r in rows] == [("s1", 1), ("s2", 2)]

    def test_session_id_prefix_filter(self, monkeypatch, tmp_path):
        _mk_session(tmp_path, "aaaa1111", "/w/a", [1])
        _mk_session(tmp_path, "bbbb2222", "/w/b", [2])
        table = {1: {"ppid": 0, "name": "copilot"}, 2: {"ppid": 0, "name": "copilot"}}
        self._patch(monkeypatch, tmp_path, alive={1, 2}, copilots={1, 2},
                    wt_map={"/w/a": "a", "/w/b": "b"}, table=table)
        rows = reclaim.resolve_bound_copilots(session_id="aaaa")
        assert [r["pid"] for r in rows] == [1]

    def test_worktree_id_filter(self, monkeypatch, tmp_path):
        _mk_session(tmp_path, "s1", "/w/a", [1])
        _mk_session(tmp_path, "s2", "/w/b", [2])
        table = {1: {"ppid": 0, "name": "copilot"}, 2: {"ppid": 0, "name": "copilot"}}
        self._patch(monkeypatch, tmp_path, alive={1, 2}, copilots={1, 2},
                    wt_map={"/w/a": "wtA", "/w/b": "wtB"}, table=table)
        rows = reclaim.resolve_bound_copilots(worktree_id="wtB")
        assert [r["pid"] for r in rows] == [2]

    def test_session_registry_binds_bare_resume_with_home_cwd(
            self, monkeypatch, tmp_path):
        _mk_session(tmp_path, "resumed-session", "/home/user", [7])
        table = {7: {"ppid": 1, "name": "copilot"}}
        self._patch(
            monkeypatch, tmp_path, alive={7}, copilots={7},
            wt_map={"/home/user": None}, table=table,
        )
        monkeypatch.setattr(
            reclaim.tracking, "find_worktree_id_by_session",
            lambda sid: "wtA" if sid == "resumed-session" else None,
        )

        rows = reclaim.resolve_bound_copilots(worktree_id="wtA")

        assert [(r["session_id"], r["worktree_id"]) for r in rows] == [
            ("resumed-session", "wtA")
        ]

    def test_detached_sessions_excluded(self, monkeypatch, tmp_path):
        _mk_session(tmp_path, "sdet", "/w/a", [1])
        table = {1: {"ppid": 0, "name": "copilot"}}
        monkeypatch.setattr(reclaim.sessions, "_session_state_dir", lambda: tmp_path)
        monkeypatch.setattr(reclaim.sessions, "_is_process_alive", lambda p: True)
        monkeypatch.setattr(reclaim.sessions, "_is_copilot_process", lambda p: True)
        monkeypatch.setattr(reclaim.sessions, "_is_detached_session", lambda e: True)
        monkeypatch.setattr(reclaim, "_resolve_worktree_id_for_cwd", lambda cwd: "wtA")
        monkeypatch.setattr(reclaim, "build_process_table", lambda: table)
        assert reclaim.resolve_bound_copilots() == []

    def test_no_lock_dir_skips_yaml_read(self, monkeypatch, tmp_path):
        # Hot-path guard: a historical session dir with no live lock must be
        # skipped WITHOUT the expensive workspace.yaml read + worktree lookup.
        d = tmp_path / "old-session"
        d.mkdir()
        (d / "workspace.yaml").write_text("cwd: /w/x\n", encoding="utf-8")
        # no inuse.*.lock files at all
        monkeypatch.setattr(reclaim.sessions, "_session_state_dir",
                            lambda: tmp_path)
        monkeypatch.setattr(reclaim.sessions, "_is_detached_session",
                            lambda e: False)
        monkeypatch.setattr(reclaim, "build_process_table", lambda: {})
        calls = {"cwd": 0}
        real = reclaim._session_cwd
        monkeypatch.setattr(
            reclaim, "_session_cwd",
            lambda e: (calls.__setitem__("cwd", calls["cwd"] + 1), real(e))[1])
        assert reclaim.resolve_bound_copilots() == []
        assert calls["cwd"] == 0

    def test_stale_dead_lock_skips_yaml_read(self, monkeypatch, tmp_path):
        # A crashed session leaves a lock whose pid is dead -> still skipped
        # before the yaml read (only *live* bound Copilots pay the full path).
        d = tmp_path / "crashed"
        d.mkdir()
        (d / "workspace.yaml").write_text("cwd: /w/x\n", encoding="utf-8")
        (d / "inuse.99999.lock").write_text("x", encoding="utf-8")
        monkeypatch.setattr(reclaim.sessions, "_session_state_dir",
                            lambda: tmp_path)
        monkeypatch.setattr(reclaim.sessions, "_is_process_alive",
                            lambda p: False)
        monkeypatch.setattr(reclaim.sessions, "_is_copilot_process",
                            lambda p: True)
        monkeypatch.setattr(reclaim.sessions, "_is_detached_session",
                            lambda e: False)
        monkeypatch.setattr(reclaim, "build_process_table", lambda: {})
        calls = {"cwd": 0}
        real = reclaim._session_cwd
        monkeypatch.setattr(
            reclaim, "_session_cwd",
            lambda e: (calls.__setitem__("cwd", calls["cwd"] + 1), real(e))[1])
        assert reclaim.resolve_bound_copilots() == []
        assert calls["cwd"] == 0


# ── resolve_bound_copilots's use of the shared read cache (#4716) ──────────
# Pure cache-mechanism tests (coalescing, TTL expiry, clear) live in
# test_process_table_cache.py, mirroring record_cache/test_record_cache.py.
class TestResolveBoundCopilotsReadCache:
    def setup_method(self):
        process_table_cache.clear()

    def teardown_method(self):
        process_table_cache.clear()

    def test_resolve_bound_copilots_default_uses_the_read_cache(self, monkeypatch):
        calls = {"n": 0}

        def _build():
            calls["n"] += 1
            return {}

        monkeypatch.setattr(reclaim, "build_process_table", _build)
        monkeypatch.setattr(reclaim.sessions, "_session_state_dir",
                            lambda: Path("/nonexistent-for-this-test"))
        reclaim.resolve_bound_copilots()
        reclaim.resolve_bound_copilots()
        assert calls["n"] == 1

    def test_explicit_table_bypasses_the_cache(self, monkeypatch):
        """An explicit ``table=`` (the kill-adjacent-caller contract) must
        never consult the cache -- passing one should not even touch
        ``build_process_table``."""
        calls = {"n": 0}

        def _build():
            calls["n"] += 1
            return {}

        monkeypatch.setattr(reclaim, "build_process_table", _build)
        monkeypatch.setattr(reclaim.sessions, "_session_state_dir",
                            lambda: Path("/nonexistent-for-this-test"))
        reclaim.resolve_bound_copilots(table={})
        assert calls["n"] == 0


# ── reap_bound_copilots (termination boundary mocked) ──────────────────────
class TestReapBoundCopilots:
    @pytest.mark.parametrize("confirmed", [True, False])
    def test_native_exit_confirmation_not_termination_request_controls_reclaim(
        self, monkeypatch, confirmed,
    ):
        calls = []
        monkeypatch.setattr(procs, "terminate_pid_if_identity", lambda pid, birth, **kw: (
            calls.append((pid, birth, kw)) or {
                "killed": True, "identity_verified": True,
                "exit_confirmed": confirmed, "method": "test",
            }
        ))
        result = reclaim.reap_bound_copilots(
            [{"pid": 77777, "start_time": "original", "session_id": "s"}],
            table={}, exit_timeout=3,
        )
        assert calls == [(77777, "original", {"exit_timeout": 3})]
        assert result[0]["killed"] is confirmed
        assert result[0]["exit_confirmed"] is confirmed

    @pytest.mark.skipif(os.name != "nt", reason="Native Windows retained-handle exit")
    def test_reclaim_waits_for_actual_owned_process_exit(self):
        import subprocess
        import sys
        from agent_procutil import no_window_kwargs

        process = subprocess.Popen(
            [sys.executable, "-I", "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            **no_window_kwargs(),
        )
        try:
            birth = reclaim.locks.process_start_time(process.pid)
            assert birth is not None
            result = reclaim.reap_bound_copilots(
                [{"pid": process.pid, "start_time": birth, "session_id": "owned-fixture"}],
                table={}, exit_timeout=3,
            )
            assert result[0]["killed"] and result[0]["exit_confirmed"]
            assert process.poll() is not None
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)

    def test_kills_target_and_copilot_children(self, monkeypatch):
        table = {
            100: {
                "ppid": 1, "name": "copilot.exe", "start_time": "start-100",
            },
            101: {
                "ppid": 100, "name": "copilot.exe", "start_time": "start-101",
            },   # preload child
            102: {
                "ppid": 100, "name": "conhost.exe", "start_time": "start-102",
            },    # non-copilot child
        }
        killed: list[int] = []
        monkeypatch.setattr(
            procs,
            "terminate_pid_if_identity",
            lambda p, start: (
                killed.append(p),
                {
                    "killed": True,
                    "identity_verified": True,
                    "method": "test",
                },
            )[1],
        )
        monkeypatch.setattr(reclaim.sessions, "_is_copilot_process",
                            lambda p: p in (100, 101))
        monkeypatch.setattr(
            reclaim.locks,
            "process_start_time",
            lambda p: {100: "start-100", 101: "start-101"}.get(p),
        )
        out = reclaim.reap_bound_copilots(
            [{
                "session_id": "s", "pid": 100, "start_time": "start-100",
                "worktree_id": "wt", "homing": "bare",
            }],
            table=table,
        )
        assert out[0]["killed"] is True
        assert out[0]["children_killed"] == 1        # only the copilot child
        assert 101 in killed and 100 in killed and 102 not in killed
        # child reaped before parent
        assert killed.index(101) < killed.index(100)

    def test_child_identity_comes_from_original_process_snapshot(
            self, monkeypatch):
        table = {
            100: {
                "ppid": 1, "name": "copilot.exe", "start_time": "parent-start",
            },
            101: {
                "ppid": 100, "name": "copilot.exe", "start_time": "old-child",
            },
        }
        attempts: list[tuple[int, str | None]] = []

        def terminate(pid, expected):
            attempts.append((pid, expected))
            return {
                "killed": expected != "old-child",
                "identity_verified": expected != "old-child",
                "method": (
                    "test-killed" if expected != "old-child"
                    else "identity-mismatch"
                ),
            }

        monkeypatch.setattr(procs, "terminate_pid_if_identity", terminate)
        monkeypatch.setattr(
            reclaim.sessions, "_is_copilot_process", lambda p: p in (100, 101)
        )
        monkeypatch.setattr(
            reclaim.locks,
            "process_start_time",
            lambda p: "reused-child" if p == 101 else "parent-start",
        )

        out = reclaim.reap_bound_copilots(
            [{
                "session_id": "s",
                "pid": 100,
                "start_time": "parent-start",
                "worktree_id": "wt",
                "homing": "bare",
            }],
            table=table,
        )

        assert attempts[0] == (101, "old-child")
        assert out[0]["children_killed"] == 0
        assert out[0]["killed"] is True


@pytest.mark.parametrize("outcome", [
    "clear", "timeout", "new-owner", "probe-error", "reused-pid", "protected-owner", "lost-lock",
    "unregistered-orphan",
])
def test_reclaim_one_requires_fresh_clear_binding_before_success(monkeypatch, tmp_path, outcome):
    from agent_worktrees import reclaim_cli
    from types import SimpleNamespace

    monkeypatch.setattr(reclaim_cli.cfg, "tracking_dir", lambda: tmp_path)
    (tmp_path / "wtA.yaml").write_text("fixture")
    monkeypatch.setattr(reclaim_cli.tracking, "load_record", lambda *a: SimpleNamespace(
        sessions=[SimpleNamespace(session_id="registered")] if outcome == "unregistered-orphan" else [],
    ))
    monkeypatch.setattr(reclaim_cli, "_confirm_clear_publication", lambda *a, **k: {"confirmed": True})
    original = {"session_id": "original", "pid": 77777, "start_time": "100", "homing": "bare"}
    if outcome == "reused-pid":
        original["start_time"] = "200"
    replacement = {"session_id": "replacement", "pid": 77778, "start_time": "200", "homing": "bare"}
    protected = {"session_id": "protected", "pid": 77779, "start_time": "300", "homing": "mux"}
    live = [original, protected] if outcome == "protected-owner" else [original]
    if outcome == "lost-lock":
        live = []
    monkeypatch.setattr(reclaim, "build_process_table", lambda: {})
    monkeypatch.setattr(reclaim, "descendants_of", lambda *a: set())
    monkeypatch.setattr(reclaim, "resolve_bridge_bound", lambda *a, **k: [])
    monkeypatch.setattr(
        reclaim, "filter_stop_unreachable",
        lambda found, **k: [item for item in found if item["homing"] != "mux"],
    )

    def resolve(**kwargs):
        if outcome == "unregistered-orphan" and kwargs.get("session_ids") is not None:
            assert kwargs["session_ids"] == ["registered"]
            return []
        assert kwargs.get("session_ids") is None, "empty registry must not skip orphan discovery"
        if outcome == "probe-error" and not live:
            raise OSError("fixture observation failed")
        return list(live)

    def reap(targets, **kwargs):
        assert targets == [original]
        assert kwargs["exit_timeout"] == 3.0
        live[:] = (
            [original] if outcome == "timeout" else [replacement] if outcome == "new-owner"
            else [protected] if outcome == "protected-owner" else []
        )
        return [{"pid": original["pid"], "killed": outcome != "timeout"}]

    monkeypatch.setattr(reclaim, "resolve_bound_copilots", resolve)
    monkeypatch.setattr(reclaim, "reap_bound_copilots", reap)
    cleanup_calls = []
    monkeypatch.setattr(reclaim, "clear_lock_residue", lambda **kw: cleanup_calls.append(kw) or [])
    monkeypatch.setattr(reclaim, "clear_bridge_locks", lambda *a, **kw: cleanup_calls.append(kw) or [])
    monkeypatch.setattr(reclaim, "teardown_detached_mux", lambda *a, **k: [])
    monkeypatch.setattr(reclaim_cli.sessions, "has_mux_session", lambda *a: outcome == "protected-owner")
    monkeypatch.setattr(reclaim_cli.tracking, "stamp_bound_live", lambda *a, **k: None)
    monkeypatch.setattr(reclaim_cli.tracking, "stamp_mux_live", lambda *a, **k: None)
    result = reclaim_cli.reclaim_one("wtA", target_start_times={77777: "100"})
    assert result["ok"] is (outcome in {"clear", "protected-owner", "unregistered-orphan"})
    assert result["state_clear"] is (outcome in {"clear", "unregistered-orphan"})
    assert all(call["force_pids"] == set() for call in cleanup_calls)
    if outcome == "new-owner":
        assert result["remaining_pids"] == [replacement["pid"]]
    elif outcome == "probe-error":
        assert "observation failed" in result["reason"]
    elif outcome == "reused-pid":
        assert result["targets"] == 0
        assert result["remaining_pids"] == [original["pid"]]
    elif outcome == "protected-owner":
        assert result["remaining_pids"] == [protected["pid"]]
        assert result["reason"] == "protected mux owner preserved"
    elif outcome == "lost-lock":
        assert result["targets"] == 0
        assert result["reason"] == "process retirement unconfirmed"
    elif outcome == "unregistered-orphan":
        assert cleanup_calls[0]["session_ids"] == ["original", "registered"]


@pytest.mark.parametrize("live", [False, True])
def test_registered_residue_cleanup_uses_binding_not_foreign_cwd(monkeypatch, tmp_path, live):
    sid = "a18ec4d3-7288-4567-8444-123456789012"
    entry = tmp_path / sid
    entry.mkdir()
    lock = entry / "inuse.77777.lock"
    lock.write_text("fixture")
    monkeypatch.setattr(reclaim.sessions, "_session_state_dir", lambda: tmp_path)
    monkeypatch.setattr(reclaim, "_session_cwd", lambda *a: r"C:\worktrees\other")
    monkeypatch.setattr(reclaim, "_resolve_worktree_id_for_cwd", lambda *a: "other")
    monkeypatch.setattr(reclaim.sessions, "_is_process_alive", lambda *a: live)
    monkeypatch.setattr(reclaim.sessions, "_is_copilot_process", lambda *a: True)
    result = reclaim.clear_lock_residue(worktree_id="wtA", session_ids=[sid])
    assert lock.exists() is live
    assert len(result) == (0 if live else 1)


def test_reclaim_completion_waits_for_current_clear_publication(monkeypatch):
    from agent_worktrees import reclaim_cli, worktrees_client

    monkeypatch.setattr(reclaim_cli.cfg, "project_name", lambda: "fixture")
    clock = [0.0]
    monkeypatch.setattr(reclaim_cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(reclaim_cli.time, "sleep", lambda delay: clock.__setitem__(0, clock[0] + delay))
    responses = iter([
        (99, False, False, None), (101, True, False, None),
        (101, False, False, {"status": "stale"}), (102, False, True, None),
        (103, False, False, None),
    ])
    calls = []

    def read(request, *, recover):
        assert not recover
        assert request["worktree_id"] == "wtA" and request["project"] == "fixture"
        observed, live, mux, availability = next(responses)
        calls.append(observed)
        return {
            "worktrees": [{
                "id": "wtA", "session_lock_live": live, "mux_session": mux,
                "fact_provenance": {
                    "session": {"quality": "current"}, "mux": {"quality": "current"},
                },
            }],
            "projection": {"quality": "current", "observed_at": observed, "revision": len(calls)},
            "availability": availability,
        }

    monkeypatch.setattr(worktrees_client, "read_current", read)
    result = reclaim_cli._confirm_clear_publication("wtA", after=100, timeout=1)
    assert result["confirmed"]
    assert result["projection"]["revision"] == 5
    assert len(calls) == 5


def test_reclaim_publication_timeout_retains_pending_outcome(monkeypatch):
    from agent_worktrees import reclaim_cli, worktrees_client

    monkeypatch.setattr(reclaim_cli.cfg, "project_name", lambda: "fixture")
    monkeypatch.setattr(worktrees_client, "read_current", lambda *a, **k: {
        "worktrees": [], "projection": {"quality": "current", "observed_at": 200},
    })
    result = reclaim_cli._confirm_clear_publication("wtA", after=100, timeout=0)
    assert not result["confirmed"]
    assert "reclaimed; roster confirmation pending" in result["reason"]


# ── cmd_reclaim control flow ───────────────────────────────────────────────
def _ns(**kw):
    base = dict(session_id=None, worktree_id=None, all=False, bare_only=False,
                yes=False, json=True)
    base.update(kw)
    return argparse.Namespace(**base)


class TestCmdReclaim:
    def _stub_resolution(self, monkeypatch, rows, table=None):
        table = table or {r["pid"]: {"ppid": 1, "name": "copilot"} for r in rows}
        monkeypatch.setattr(m.reclaim, "build_process_table", lambda: table)
        monkeypatch.setattr(m.reclaim, "resolve_bound_copilots",
                            lambda **k: list(rows))
        monkeypatch.setattr(m.reclaim, "descendants_of", lambda pid, t: set())

    def test_dry_run_is_default_no_kill(self, monkeypatch, capfd):
        rows = [{"session_id": "s1", "pid": 200, "cwd": "/w", "worktree_id": "wt",
                 "homing": "bare"}]
        self._stub_resolution(monkeypatch, rows)
        reaped = {"called": False}
        monkeypatch.setattr(m.reclaim, "reap_bound_copilots",
                            lambda *a, **k: reaped.update(called=True) or [])
        rc = m.cmd_reclaim(_ns(session_id="s1"))
        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert out["action"] == "dry-run"
        assert reaped["called"] is False
        assert [t["pid"] for t in out["targets"]] == [200]
        assert out["reaped"] == []

    def test_yes_triggers_reap(self, monkeypatch, capfd):
        rows = [{"session_id": "s1", "pid": 200, "cwd": "/w", "worktree_id": "wt",
                 "homing": "bare"}]
        self._stub_resolution(monkeypatch, rows)
        captured = {}
        monkeypatch.setattr(
            m.reclaim, "reap_bound_copilots",
            lambda targets, **k: captured.update(t=targets) or
            [{"session_id": "s1", "pid": 200, "worktree_id": "wt",
              "homing": "bare", "killed": True, "children_killed": 2}])
        rc = m.cmd_reclaim(_ns(session_id="s1", yes=True))
        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert out["action"] == "reclaim"
        assert out["reaped"][0]["killed"] is True
        assert [t["pid"] for t in captured["t"]] == [200]

    def test_worktree_target_includes_bridge_bound_process(
            self, monkeypatch, capfd):
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda value: value)
        seen = {}
        monkeypatch.setattr(
            m, "reclaim_one",
            lambda worktree_id, *, bare_only: seen.update(
                worktree_id=worktree_id, bare_only=bare_only
            ) or {
                "ok": True,
                "worktree_id": worktree_id,
                "targets": 1,
                "reaped": [{"pid": 210, "killed": True}],
                "bridge_locks_cleared": [{"pid": 210}],
            },
        )
        rc = m.cmd_reclaim(_ns(
            worktree_id="wt-bridge", bare_only=True, yes=True
        ))
        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert seen == {"worktree_id": "wt-bridge", "bare_only": True}
        assert out["bridge_locks_cleared"] == [{"pid": 210}]
        assert out["ok"] is True

    def test_failed_reap_returns_nonzero_json(self, monkeypatch, capfd):
        rows = [{
            "session_id": "s1", "pid": 200, "cwd": "/w",
            "worktree_id": "wt", "homing": "bare",
        }]
        self._stub_resolution(monkeypatch, rows)
        monkeypatch.setattr(
            m.reclaim, "reap_bound_copilots",
            lambda targets, **kwargs: [{
                **targets[0], "killed": False, "children_killed": 0,
            }],
        )
        rc = m.cmd_reclaim(_ns(session_id="s1", yes=True))
        assert rc == 1
        assert json.loads(capfd.readouterr().out)["ok"] is False

    def test_combined_session_and_worktree_filters_do_not_widen_scope(
            self, monkeypatch, capfd):
        rows = [{
            "session_id": "only-this",
            "pid": 200,
            "cwd": "/w",
            "worktree_id": "wt",
            "homing": "bare",
        }]
        self._stub_resolution(monkeypatch, rows)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda value: value)
        monkeypatch.setattr(m.cfg, "tracking_dir", lambda: Path("/missing"))
        monkeypatch.setattr(
            m, "reclaim_one",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("combined filters must use the general path")
            ),
        )
        monkeypatch.setattr(
            m.reclaim,
            "resolve_bridge_bound",
            lambda worktree_id, **kwargs: (_ for _ in ()).throw(
                AssertionError("session-filtered reclaim must not add bridge peers")
            ),
        )
        monkeypatch.setattr(
            m.reclaim,
            "reap_bound_copilots",
            lambda targets, **kwargs: [{
                **targets[0], "killed": True, "children_killed": 0,
            }],
        )
        rc = m.cmd_reclaim(_ns(
            session_id="only-this",
            worktree_id="wt",
            yes=True,
        ))
        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert [row["session_id"] for row in out["targets"]] == ["only-this"]

    def test_self_is_never_targeted(self, monkeypatch, capfd):
        import os
        me = os.getpid()
        rows = [{"session_id": "self", "pid": me, "cwd": "/w", "worktree_id": "wt",
                 "homing": "mux"}]
        self._stub_resolution(monkeypatch, rows)
        monkeypatch.setattr(m.reclaim, "reap_bound_copilots",
                            lambda *a, **k: (_ for _ in ()).throw(
                                AssertionError("must not reap self")))
        rc = m.cmd_reclaim(_ns(session_id="self", yes=True))
        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert out["targets"] == []
        assert [s["pid"] for s in out["self_skipped"]] == [me]

    def test_bare_only_filter(self, monkeypatch, capfd):
        rows = [
            {"session_id": "s1", "pid": 200, "cwd": "/w", "worktree_id": "wt",
             "homing": "bare"},
            {"session_id": "s1", "pid": 201, "cwd": "/w", "worktree_id": "wt",
             "homing": "mux"},
            # Un-muxed but unclassifiable (racing snapshot) -> still reclaimable.
            {"session_id": "s1", "pid": 202, "cwd": "/w", "worktree_id": "wt",
             "homing": "unknown"},
        ]
        self._stub_resolution(monkeypatch, rows)
        # The mux row's wt-<id> session is a live, Stop-able mux -> preserved.
        monkeypatch.setattr(
            m.reclaim.sessions, "mux_status_many",
            lambda ids: {i: m.reclaim.sessions.MuxInfo(exists=True, clients=1)
                         for i in ids})
        monkeypatch.setattr(m.reclaim, "reap_bound_copilots", lambda *a, **k: [])
        rc = m.cmd_reclaim(_ns(worktree_id=None, session_id="s1", bare_only=True))
        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        # bare + unknown kept (un-muxed); only the positively muxed one dropped.
        assert [t["pid"] for t in out["targets"]] == [200, 202]

    def test_bare_only_keeps_detached_mux(self, monkeypatch, capfd):
        # dotfiles #1447: a mux-homed Copilot in a DETACHED psmux server is
        # invisible to the mux control socket (has-session/list-sessions), so
        # Stop cannot reach it. bare_only must NOT drop it, else Reclaim no-ops.
        rows = [
            {"session_id": "s1", "pid": 200, "cwd": "/w", "worktree_id": "wt",
             "homing": "bare"},
            {"session_id": "s1", "pid": 201, "cwd": "/w", "worktree_id": "wt",
             "homing": "mux"},
        ]
        self._stub_resolution(monkeypatch, rows)
        # wt-<id> session unreachable (detached server) -> mux row stays.
        monkeypatch.setattr(
            m.reclaim.sessions, "mux_status_many",
            lambda ids: {i: m.reclaim.sessions.MuxInfo(exists=False, clients=0)
                         for i in ids})
        monkeypatch.setattr(m.reclaim, "reap_bound_copilots", lambda *a, **k: [])
        rc = m.cmd_reclaim(_ns(worktree_id=None, session_id="s1", bare_only=True))
        assert rc == 0
        out = json.loads(capfd.readouterr().out)
        assert [t["pid"] for t in out["targets"]] == [200, 201]

    def test_no_target_and_neutral_cwd_errors(self, monkeypatch, capfd):
        monkeypatch.setattr(m, "_infer_worktree_id_from_cwd", lambda: None)
        rc = m.cmd_reclaim(_ns())
        assert rc == 2
        assert "not a worktree" in capfd.readouterr().out


# ── find_bare_orphans (surfacing helper) ────────────────────────────────────
class TestFindBareOrphans:
    def test_returns_only_bare_excluding_self_subtree(self, monkeypatch):
        rows = [
            {"session_id": "bareA", "pid": 200, "cwd": "/w/a",
             "worktree_id": "wtA", "homing": "bare"},
            {"session_id": "muxB", "pid": 201, "cwd": "/w/b",
             "worktree_id": "wtB", "homing": "mux"},
            {"session_id": "self", "pid": 300, "cwd": "/w/c",
             "worktree_id": "wtC", "homing": "bare"},
        ]
        # 350 (this doctor command) is a child of the bare self-session 300, so
        # 300 must be excluded; 201 is mux; only the true orphan 200 remains.
        table = {
            200: {"ppid": 1, "name": "copilot"},
            201: {"ppid": 2, "name": "copilot"},
            300: {"ppid": 1, "name": "copilot"},
            350: {"ppid": 300, "name": "pwsh"},
        }
        monkeypatch.setattr(reclaim, "resolve_bound_copilots",
                            lambda **k: list(rows))
        out = reclaim.find_bare_orphans(table=table, self_pid=350)
        assert [o["pid"] for o in out] == [200]
        assert out[0] == {"session_id": "bareA", "pid": 200,
                          "worktree_id": "wtA", "cwd": "/w/a"}
        assert "homing" not in out[0]

    def test_empty_when_none_bound(self, monkeypatch):
        monkeypatch.setattr(reclaim, "resolve_bound_copilots", lambda **k: [])
        assert reclaim.find_bare_orphans(table={}, self_pid=1) == []

    def test_bare_orphan_worktree_ids_derives_deduped_set(self, monkeypatch):
        rows = [
            {"session_id": "a", "pid": 1, "cwd": "/w/a",
             "worktree_id": "wtA", "homing": "bare"},
            {"session_id": "b", "pid": 2, "cwd": "/w/b",
             "worktree_id": "wtB", "homing": "mux"},   # mux -> excluded
            {"session_id": "c", "pid": 3, "cwd": "/w/a2",
             "worktree_id": "wtA", "homing": "bare"},  # dupe wtA
            {"session_id": "d", "pid": 4, "cwd": "/w/d",
             "worktree_id": None, "homing": "bare"},    # no wt -> dropped
        ]
        table = {p: {"ppid": 0, "name": "copilot"} for p in (1, 2, 3, 4)}
        monkeypatch.setattr(reclaim, "resolve_bound_copilots",
                            lambda **k: list(rows))
        ids = reclaim.bare_orphan_worktree_ids(table=table, self_pid=999)
        assert ids == {"wtA"}


# ── ensure_session_copilot_reaped (retire process-death verification) ───────
class TestEnsureSessionCopilotReaped:
    _BOUND = [{"session_id": "sid", "pid": 4242,
               "worktree_id": "wt", "homing": "mux"}]

    def _seq(self, *returns):
        """A resolve_bound_copilots stub returning each value in turn."""
        state = {"n": 0}

        def _f(**kw):
            i = min(state["n"], len(returns) - 1)
            state["n"] += 1
            return list(returns[i])

        return _f

    def test_no_bound_is_noop(self, monkeypatch):
        monkeypatch.setattr(reclaim, "resolve_bound_copilots", lambda **k: [])
        called = {"reap": False}

        def _reap(t, **k):
            called["reap"] = True
            return []

        monkeypatch.setattr(reclaim, "reap_bound_copilots", _reap)
        out = reclaim.ensure_session_copilot_reaped("sid", grace=0, settle=0)
        assert out["found"] == 0 and out["reaped"] == 0
        assert out["survivors"] == 0 and out["pids"] == []
        assert called["reap"] is False  # nothing alive -> never reap

    def test_orphan_is_reaped(self, monkeypatch):
        # Bound Copilot survives the grace window -> reaped, then gone.
        monkeypatch.setattr(reclaim, "resolve_bound_copilots",
                            self._seq(self._BOUND, []))
        seen = {}

        def _reap(targets, **k):
            seen["targets"] = targets
            return [{"pid": 4242, "killed": True, "children_killed": 0}]

        monkeypatch.setattr(reclaim, "reap_bound_copilots", _reap)
        out = reclaim.ensure_session_copilot_reaped("sid", grace=0, settle=0)
        assert out["found"] == 1 and out["reaped"] == 1 and out["survivors"] == 0
        assert out["pids"] == [4242]
        assert seen["targets"] == self._BOUND

    def test_survivor_when_reap_fails(self, monkeypatch):
        # The old Copilot outlives the reap + settle window -> reported as a
        # survivor (caller then declares the retire a failure).
        monkeypatch.setattr(reclaim, "resolve_bound_copilots",
                            self._seq(self._BOUND, self._BOUND))
        monkeypatch.setattr(reclaim, "reap_bound_copilots",
                            lambda t, **k: [{"pid": 4242, "killed": False}])
        out = reclaim.ensure_session_copilot_reaped("sid", grace=0, settle=0)
        assert out["found"] == 1 and out["reaped"] == 0 and out["survivors"] == 1

    def test_reused_expected_pid_is_never_reaped(self, monkeypatch):
        monkeypatch.setattr(
            reclaim, "resolve_bound_copilots", lambda **k: list(self._BOUND),
        )
        monkeypatch.setattr(
            reclaim.locks, "process_start_time", lambda pid: "new-process",
        )
        monkeypatch.setattr(
            reclaim,
            "reap_bound_copilots",
            lambda *a, **k: pytest.fail("must not reap a reused pid"),
        )
        out = reclaim.ensure_session_copilot_reaped(
            "sid",
            expected_pid=4242,
            expected_start_time="old-process",
            grace=0,
            settle=0,
        )
        assert out["identity_verified"] is False
        assert out["reaped"] == 0

    def test_pid_reuse_after_initial_validation_is_not_terminated(
        self, monkeypatch
    ):
        bound = [{**self._BOUND[0], "start_time": "old-process"}]
        monkeypatch.setattr(
            reclaim, "resolve_bound_copilots", lambda **k: list(bound),
        )
        starts = iter(["old-process", "new-process", "new-process"])
        monkeypatch.setattr(
            reclaim.locks,
            "process_start_time",
            lambda pid: next(starts, "new-process"),
        )
        monkeypatch.setattr(reclaim, "build_process_table", lambda: {})
        monkeypatch.setattr(
            procs,
            "terminate_pid_if_identity",
            lambda pid, start: {
                "killed": False,
                "identity_verified": False,
                "method": "identity-mismatch",
            },
        )

        out = reclaim.ensure_session_copilot_reaped(
            "sid",
            expected_pid=4242,
            expected_start_time="old-process",
            grace=0,
            settle=0,
        )

        assert out["identity_verified"] is False
        assert out["reaped"] == 0

    def test_settle_waits_for_slow_termination(self, monkeypatch):
        # The reap lands but the process lingers a beat before exiting -> the
        # settle poll waits it out and reports survivors == 0 (not a false alarm).
        monkeypatch.setattr(reclaim, "resolve_bound_copilots",
                            self._seq(self._BOUND, self._BOUND, []))
        monkeypatch.setattr(reclaim, "reap_bound_copilots",
                            lambda t, **k: [{"pid": 4242, "killed": True}])
        out = reclaim.ensure_session_copilot_reaped(
            "sid", grace=0, settle=1.0, poll_interval=0.01)
        assert out["found"] == 1 and out["reaped"] == 1 and out["survivors"] == 0

    def test_lock_released_early_but_process_still_alive_is_still_reaped(
        self, monkeypatch
    ):
        # Live-observed bug: a graceful quit released inuse.<pid>.lock (so
        # resolve_bound_copilots -- lock-gated -- reports nothing bound) while
        # the OS process itself kept running for hours, orphaned off its
        # now-closed mux pane. The lock-independent OS pid check must still
        # catch and reap it instead of concluding "already gone".
        monkeypatch.setattr(reclaim, "resolve_bound_copilots", lambda **k: [])
        state = {"alive": True}
        monkeypatch.setattr(reclaim.sessions, "_is_process_alive",
                            lambda pid: pid == 4242 and state["alive"])
        monkeypatch.setattr(reclaim.sessions, "_is_copilot_process",
                            lambda pid: pid == 4242)
        monkeypatch.setattr(reclaim.locks, "process_start_time",
                            lambda pid: "old-process")
        seen = {}

        def _reap(targets, **k):
            seen["targets"] = targets
            state["alive"] = False
            return [{"pid": 4242, "killed": True, "identity_verified": True}]

        monkeypatch.setattr(reclaim, "reap_bound_copilots", _reap)
        out = reclaim.ensure_session_copilot_reaped(
            "sid", expected_pid=4242, expected_start_time="old-process",
            grace=0, settle=0,
        )
        assert out["identity_verified"] is True
        assert out["found"] == 1 and out["reaped"] == 1 and out["survivors"] == 0
        assert seen["targets"][0]["pid"] == 4242

    def test_lock_released_and_process_actually_gone_is_a_noop(self, monkeypatch):
        # The ordinary happy path still holds: no lock AND the OS pid is
        # genuinely gone -> no false reap attempt.
        monkeypatch.setattr(reclaim, "resolve_bound_copilots", lambda **k: [])
        monkeypatch.setattr(reclaim.sessions, "_is_process_alive",
                            lambda pid: False)
        monkeypatch.setattr(
            reclaim, "reap_bound_copilots",
            lambda *a, **k: pytest.fail("must not reap an already-gone pid"),
        )
        out = reclaim.ensure_session_copilot_reaped(
            "sid", expected_pid=4242, expected_start_time="old-process",
            grace=0, settle=0,
        )
        assert out["identity_verified"] is True
        assert out["found"] == 0 and out["reaped"] == 0 and out["survivors"] == 0

    def test_lock_independent_check_still_guards_pid_reuse(self, monkeypatch):
        # The pid is alive but its start-time no longer matches -- a reused
        # pid, never the original process -- so it must not be reaped.
        monkeypatch.setattr(reclaim, "resolve_bound_copilots", lambda **k: [])
        monkeypatch.setattr(reclaim.sessions, "_is_process_alive",
                            lambda pid: pid == 4242)
        monkeypatch.setattr(reclaim.sessions, "_is_copilot_process",
                            lambda pid: pid == 4242)
        monkeypatch.setattr(reclaim.locks, "process_start_time",
                            lambda pid: "new-process")
        monkeypatch.setattr(
            reclaim, "reap_bound_copilots",
            lambda *a, **k: pytest.fail("must not reap a reused pid"),
        )
        out = reclaim.ensure_session_copilot_reaped(
            "sid", expected_pid=4242, expected_start_time="old-process",
            grace=0, settle=0,
        )
        assert out["identity_verified"] is True
        assert out["found"] == 0 and out["reaped"] == 0 and out["survivors"] == 0

    def test_unreadable_start_time_is_unknown_not_gone(self, monkeypatch):
        # Copilot review catch: an alive pid whose start-time can't be read
        # (a transient /proc race, not a genuine mismatch) must not be
        # treated as proof of death -- report identity_verified=False
        # (undecided) rather than silently concluding the predecessor is
        # already gone.
        monkeypatch.setattr(reclaim, "resolve_bound_copilots", lambda **k: [])
        monkeypatch.setattr(reclaim.sessions, "_is_process_alive",
                            lambda pid: pid == 4242)
        monkeypatch.setattr(reclaim.sessions, "_is_copilot_process",
                            lambda pid: pid == 4242)
        monkeypatch.setattr(reclaim.locks, "process_start_time",
                            lambda pid: None)
        monkeypatch.setattr(
            reclaim, "reap_bound_copilots",
            lambda *a, **k: pytest.fail("must not reap on an unknown identity"),
        )
        out = reclaim.ensure_session_copilot_reaped(
            "sid", expected_pid=4242, expected_start_time="old-process",
            grace=0, settle=0,
        )
        assert out["identity_verified"] is False
        assert out["reaped"] == 0


class TestIdentityBoundTermination:
    @pytest.mark.parametrize("timeout", [0.0, 5.0])
    def test_requested_exit_wait_uses_shared_native_handle(self, monkeypatch, timeout):
        from zdd import diagnostics

        calls = []

        def native(pid, start, *, exit_timeout):
            calls.append((pid, start, exit_timeout))
            return {"killed": True, "identity_verified": True, "exit_confirmed": True}

        monkeypatch.setattr(diagnostics, "terminate_pid_if_identity", native)
        monkeypatch.setattr(
            procs, "_terminate_posix_if_identity",
            lambda *_: pytest.fail("legacy signal-only termination used for native exit wait"),
        )
        result = procs.terminate_pid_if_identity(202, "2020", exit_timeout=timeout)
        assert calls == [(202, "2020", timeout)] and result["exit_confirmed"] is True

    def test_windows_uses_same_verified_handle_for_termination(
        self, monkeypatch
    ):
        calls = []

        class Kernel:
            def OpenProcess(self, access, inherit, pid):
                calls.append(("open", pid))
                return 77

            def TerminateProcess(self, handle, code):
                calls.append(("terminate", handle))
                return True

            def CloseHandle(self, handle):
                calls.append(("close", handle))

        monkeypatch.setattr(procs.platform, "system", lambda: "Windows")
        monkeypatch.setattr(procs, "_win_kernel32", lambda: Kernel())
        monkeypatch.setattr(
            procs,
            "_windows_start_time_from_handle",
            lambda kernel, handle: "created-1",
        )

        out = procs.terminate_pid_if_identity(123, "created-1")

        assert out["killed"] is True
        assert out["identity_verified"] is True
        assert calls == [("open", 123), ("terminate", 77), ("close", 77)]

    def test_windows_reuse_on_open_handle_refuses_termination(
        self, monkeypatch
    ):
        terminated = []

        class Kernel:
            def OpenProcess(self, access, inherit, pid):
                return 88

            def TerminateProcess(self, handle, code):
                terminated.append(handle)
                return True

            def CloseHandle(self, handle):
                pass

        monkeypatch.setattr(procs.platform, "system", lambda: "Windows")
        monkeypatch.setattr(procs, "_win_kernel32", lambda: Kernel())
        monkeypatch.setattr(
            procs,
            "_windows_start_time_from_handle",
            lambda kernel, handle: "reused-process",
        )

        out = procs.terminate_pid_if_identity(123, "original-process")

        assert out["identity_verified"] is False
        assert out["killed"] is False
        assert terminated == []

    def test_posix_pidfd_binds_identity_through_signal(
        self, monkeypatch
    ):
        sent = []
        closed = []
        import signal

        monkeypatch.setattr(procs.platform, "system", lambda: "Linux")
        monkeypatch.setattr(
            procs.os, "pidfd_open", lambda pid, flags: 9, raising=False,
        )
        monkeypatch.setattr(
            signal,
            "pidfd_send_signal",
            lambda fd, sig: sent.append((fd, sig)),
            raising=False,
        )
        monkeypatch.setattr(procs.os, "close", closed.append)
        monkeypatch.setattr(
            locks, "process_start_time", lambda pid: "created-2",
        )

        out = procs.terminate_pid_if_identity(456, "created-2")

        assert out["method"] == "pidfd"
        assert out["killed"] is True
        assert sent == [(9, signal.SIGTERM)]
        assert closed == [9]

    def test_posix_without_pidfd_fails_closed(self, monkeypatch):
        import signal

        monkeypatch.setattr(procs.platform, "system", lambda: "Linux")
        monkeypatch.setattr(procs.os, "pidfd_open", None, raising=False)
        monkeypatch.setattr(
            signal, "pidfd_send_signal", None, raising=False,
        )

        out = procs.terminate_pid_if_identity(456, "created-2")

        assert out == {
            "killed": False,
            "identity_verified": False,
            "method": "pidfd-unavailable",
        }
