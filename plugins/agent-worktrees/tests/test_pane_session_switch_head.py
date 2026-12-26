"""Focused tests for pane session-switch head tracking."""

from __future__ import annotations

import argparse
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import (
    __main__ as m,
    config as cfg,
    session_liveness,
    sessions,
    tracking,
    tracking_lifecycle,
    tracking_session_registry,
)
from agent_worktrees.tracking import WorktreeRecord, load_record, save_record


@pytest.fixture(autouse=True)
def synthetic_folder_trust(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_worktrees.worktree_trust.ensure_record_trusted", lambda record: False)


def _save_record(
    tracking_dir: Path, wt_id: str, wt_path: str, *, platform: str | None = None,
) -> Path:
    rec = WorktreeRecord(
        worktree_id=wt_id,
        branch=f"worktree/{wt_id}",
        worktree_path=wt_path,
        repo="test-repo",
        machine="test",
        platform=platform or cfg.detect_platform(),
        started_at="2026-06-01T10:00:00",
        last_resumed_at="2026-06-01T10:00:00",
        resume_count=0,
        title=None,
        status="active",
        completed_at=None,
        sessions=[],
    )
    path = tracking_dir / f"{wt_id}.yaml"
    save_record(rec, path)
    return path


def _args(**kw: Any) -> argparse.Namespace:
    base: dict[str, Any] = {
        "worktree_id": None,
        "session_id": None,
        "cwd": None,
        "stdin": False,
        "pid": None,
        "pane": None,
        "emit_context": False,
        "handoff_token": None,
        "handoff_candidate_token": None,
    }
    base.update(kw)
    return argparse.Namespace(**base)


class TestPaneHeadReplacement:
    @pytest.fixture
    def session_locks(
        self, tmp_tracking_dir: Path, tmp_session_state_dir: Path, monkeypatch_config: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> Callable[..., None]:
        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_tracking_dir.parent)
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
        monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: True)

        def write(session_id: str, *pids: int) -> None:
            directory = tmp_session_state_dir / session_id
            directory.mkdir()
            for pid in pids:
                (directory / f"inuse.{pid}.lock").touch()

        return write

    @pytest.mark.parametrize("previous", [None, "active", "concluded"])
    def test_resume_reclaims_a_shared_process(
        self, tmp_tracking_dir: Path, session_locks: Callable[..., None], previous: str | None,
    ) -> None:
        path = _save_record(
            tmp_tracking_dir, "wt-1", str(tmp_tracking_dir / "wt-1"), platform="wsl",
        )
        session_locks("old", 1001)
        tracking_session_registry.register_session(
            "wt-1", "old", pane_id="%0", started_at="2026-06-01T10:00:00",
        )
        if previous is not None:
            tracking_session_registry.register_session(
                "wt-1", "new", started_at="2026-06-01T10:01:00",
            )
            if previous == "concluded":
                tracking_lifecycle.conclude_session(load_record(path), "new", state="concluded")
            assert load_record(path).resolved_head_session == "old"

        session_locks("new", 1001)
        tracking_session_registry.register_session(
            "wt-1", "new", pane_id="%0", started_at="2026-06-01T10:02:00", source="hook:resume",
        )

        record = load_record(path)
        assert record.resolved_head_session == "new"
        transition = record.replayed_head_transition
        assert transition is not None and transition.reason == "reclaim"
        resumed = record.session_entry("new")
        assert resumed is not None and resumed.state == "active"

    @pytest.mark.parametrize(("old_pids", "new_pid", "pane"), [
        ((1001,), 1002, "%1"),
        ((1001,), 1002, "%0"),
        ((1001, 1002), 1001, "%0"),
    ])
    def test_a_live_process_not_running_the_incoming_session_keeps_head(
        self, tmp_tracking_dir: Path, session_locks: Callable[..., None],
        old_pids: tuple[int, ...], new_pid: int, pane: str,
    ) -> None:
        path = _save_record(
            tmp_tracking_dir, "wt-1", str(tmp_tracking_dir / "wt-1"), platform="wsl",
        )
        session_locks("old", *old_pids)
        session_locks("new", new_pid)
        tracking_session_registry.register_session("wt-1", "old", pane_id="%0")

        tracking_session_registry.register_session(
            "wt-1", "new", pane_id=pane, source="hook:resume",
        )

        assert load_record(path).resolved_head_session == "old"

    @pytest.mark.parametrize(("ended", "pane", "unreadable", "expected"), [
        (False, "%0", True, "old"),
        (True, "%0", True, "new"),
        (True, "%1", True, "old"),
        (True, None, True, "old"),
        (True, "%0", False, "old"),
    ])
    def test_same_pane_reclaim_requires_an_explicit_end_and_no_other_live_process(
        self, tmp_tracking_dir: Path, session_locks: Callable[..., None],
        monkeypatch: pytest.MonkeyPatch, ended: bool, pane: str | None, unreadable: bool,
        expected: str,
    ) -> None:
        path = _save_record(
            tmp_tracking_dir, "wt-1", str(tmp_tracking_dir / "wt-1"), platform="wsl",
        )
        session_locks("old", 1001)
        session_locks("new", 1002)
        tracking_session_registry.register_session("wt-1", "old", pane_id="%0")
        if ended:
            tracking_session_registry.deregister_session("wt-1", "old")
        if unreadable:
            denied = sessions._session_state_dir() / "old"
            scandir = os.scandir

            def deny_head(target: Path | str | None = None) -> Iterator[os.DirEntry[str]]:
                if target == denied:
                    raise PermissionError("Cannot read the head session directory")
                return scandir(target)

            monkeypatch.setattr(os, "scandir", deny_head)
            assert session_liveness.session_liveness("old") == "unknown"

        tracking_session_registry.register_session(
            "wt-1", "new", pane_id=pane, source="hook:new",
        )

        record = load_record(path)
        assert record.resolved_head_session == expected
        if expected == "new":
            transition = record.replayed_head_transition
            assert transition is not None and transition.reason == "reclaim"


class TestStaleLaunchBindingsOnSwitch:
    def _set_binding(
        self, monkeypatch: pytest.MonkeyPatch, session_id: str = "target-session",
    ) -> None:
        monkeypatch.setenv(m._SESSION_BIND_PROJECT, "test-project")
        monkeypatch.setenv(m._SESSION_BIND_WORKTREE, "wt-bound")
        monkeypatch.setenv(m._SESSION_BIND_SESSION, session_id)
        monkeypatch.setattr(
            m, "_resolve_active_project",
            lambda project: (project, Path("/tmp/project")),
        )

    def test_in_process_resume_uses_stale_binding_from_home(
        self, tmp_tracking_dir: Path, tmp_session_state_dir: Path, monkeypatch_config: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        path = _save_record(tmp_tracking_dir, "wt-bound", str(tmp_tracking_dir / "wt-bound"))
        self._set_binding(monkeypatch)
        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_tracking_dir.parent)
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
        monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: True)
        monkeypatch.setattr(sessions, "mux_binding_for_session", lambda _sid: None)
        for session_id in ("target-session", "resumed-session"):
            directory = tmp_session_state_dir / session_id
            directory.mkdir()
            (directory / "inuse.1001.lock").touch()
        (tmp_session_state_dir / "resumed-session" / "inuse.1002.lock").touch()
        tracking_session_registry.register_session("wt-bound", "target-session")

        assert m.cmd_register_session(_args(hook_payload={
            "sessionId": "resumed-session", "source": "resume", "cwd": "/home/user",
            "_agentWorktrees": {"terminal": {"ancestors": [{"pid": 1001}, {"pid": 1002}]}},
        })) == 0

        record = load_record(path)
        assert record.resolved_head_session == "resumed-session"
        transition = record.replayed_head_transition
        assert transition is not None and transition.reason == "reclaim"
        resumed = record.session_entry("resumed-session")
        assert resumed is not None and resumed.pid == 1001

    @pytest.mark.parametrize("mode", ["interactive", "linked-prompt", "pending-prompt"])
    def test_launch_token_behavior_depends_on_handoff_state(
        self, tmp_tracking_dir: Path, tmp_session_state_dir: Path, monkeypatch_config: None,
        monkeypatch: pytest.MonkeyPatch, mode: str,
    ) -> None:
        path = _save_record(tmp_tracking_dir, "wt-bound", str(tmp_tracking_dir / "wt-bound"))
        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_tracking_dir.parent)
        tracking_session_registry.register_session("wt-bound", "predecessor")
        tracking_lifecycle.open_handoff(load_record(path), "predecessor", "launch-token")
        if mode != "pending-prompt":
            tracking_session_registry.register_session(
                "wt-bound", "old", pane_id="%0", handoff_token="launch-token",
            )
        monkeypatch.setenv(m._SESSION_HANDOFF_TOKEN, "launch-token")
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
        monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: True)
        if mode.endswith("-prompt"):
            monkeypatch.setattr(
                session_liveness, "_process_argv", lambda pid: ["copilot", "-p", "probe"],
            )
            if mode == "linked-prompt":
                tracking_session_registry.deregister_session("wt-bound", "old")
        else:
            for session_id in ("old", "new"):
                directory = tmp_session_state_dir / session_id
                directory.mkdir()
                (directory / "inuse.1001.lock").touch()

        assert m.cmd_register_session(_args(
            worktree_id="wt-bound", session_id="new", pane="%0", pid=1001,
        )) == 0

        record = load_record(path)
        if mode == "pending-prompt":
            assert record.handoffs[0].state == "pending"
            assert record.handoffs[0].candidate == "new"
            assert record.resolved_head_session is None
            return
        assert record.handoffs[0].state == "linked"
        assert record.handoffs[0].successor == "old"
        if mode == "linked-prompt":
            assert record.resolved_head_session == "old"
            assert record.session_entry("new") is None
        else:
            assert record.resolved_head_session == "new"
            transition = record.replayed_head_transition
            assert transition is not None and transition.reason == "reclaim"

    @pytest.mark.parametrize(("incoming_pid", "ended_head"), [
        (1002, False),
        (None, False),
        (1002, True),
    ])
    def test_stale_incoming_lock_does_not_displace_live_head_from_another_pid(
        self, tmp_tracking_dir: Path, tmp_session_state_dir: Path, monkeypatch_config: None,
        monkeypatch: pytest.MonkeyPatch, incoming_pid: int | None, ended_head: bool,
    ) -> None:
        path = _save_record(tmp_tracking_dir, "wt-stale", str(tmp_tracking_dir / "wt-stale"))
        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_tracking_dir.parent)
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
        monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: True)
        # Process 1001 holds "old" and left a historical lock under "new";
        # registering process 1002 now resumes "new" and must not exclude 1001.
        for sid, pids in (("old", (1001,)), ("new", (1001, 1002))):
            directory = tmp_session_state_dir / sid
            directory.mkdir()
            for lock_pid in pids:
                (directory / f"inuse.{lock_pid}.lock").touch()
        tracking_session_registry.register_session("wt-stale", "old", pane_id="%0", pid=1001)
        if ended_head:
            tracking_session_registry.deregister_session("wt-stale", "old")

        tracking_session_registry.register_session(
            "wt-stale", "new", pane_id="%0", pid=incoming_pid, source="hook:resume",
        )

        assert load_record(path).resolved_head_session == "old"

    def test_stale_bare_resume_binding_rejects_different_registering_pid(
        self, tmp_tracking_dir: Path, tmp_session_state_dir: Path, monkeypatch_config: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        path = _save_record(tmp_tracking_dir, "wt-bound", str(tmp_tracking_dir / "wt-bound"))
        self._set_binding(monkeypatch)
        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_tracking_dir.parent)
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
        monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: True)
        monkeypatch.setattr(sessions, "mux_binding_for_session", lambda _sid: None)
        for sid, pids in (("target-session", (1001,)), ("resumed-session", (1001, 1002))):
            directory = tmp_session_state_dir / sid
            directory.mkdir()
            for lock_pid in pids:
                (directory / f"inuse.{lock_pid}.lock").touch()
        tracking_session_registry.register_session("wt-bound", "target-session", pid=1001)

        assert m.cmd_register_session(_args(hook_payload={
            "sessionId": "resumed-session", "source": "resume", "cwd": "/home/user",
            "_agentWorktrees": {"terminal": {"ancestors": [{"pid": 1002}]}},
        })) == 0

        record = load_record(path)
        assert record.resolved_head_session == "target-session"
        assert record.session_entry("resumed-session") is None

    @pytest.mark.parametrize("with_pending_token", [True, False])
    def test_home_prompt_uses_mux_recovery_only_with_pending_handoff_token(
        self, tmp_tracking_dir: Path, tmp_session_state_dir: Path, monkeypatch_config: None,
        monkeypatch: pytest.MonkeyPatch, with_pending_token: bool,
    ) -> None:
        path = _save_record(tmp_tracking_dir, "wt-home", str(tmp_tracking_dir / "wt-home"))
        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_tracking_dir.parent)
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
        monkeypatch.setattr(m, "_activate_project_for_path", lambda _cwd, *, force=False: None)
        monkeypatch.setattr(tracking, "find_worktree_id_by_cwd", lambda _cwd: None)
        monkeypatch.setattr(m, "_activate_project_for_worktree_id", lambda _wt: "test-repo")
        monkeypatch.setattr(
            session_liveness, "_process_argv", lambda pid: ["copilot", "-p", "probe"],
        )
        tracking_session_registry.register_session("wt-home", "predecessor")
        tracking_lifecycle.open_handoff(load_record(path), "predecessor", "pending-token")
        mux_calls: list[str] = []

        def fake_mux(sid: str) -> dict[str, Any]:
            mux_calls.append(sid)
            return {
                "worktree_id": "wt-home", "session_name": "wt-wt-home",
                "pane_id": "%9", "pane_pid": 200, "copilot_pid": 300,
            }

        monkeypatch.setattr(sessions, "mux_binding_for_session", fake_mux)
        if with_pending_token:
            monkeypatch.setenv(m._SESSION_HANDOFF_TOKEN, "pending-token")
        else:
            monkeypatch.delenv(m._SESSION_HANDOFF_TOKEN, raising=False)

        assert m.cmd_register_session(_args(hook_payload={
            "sessionId": "successor", "source": "new", "cwd": "/home/user",
            "_agentWorktrees": {"terminal": {"ancestors": [{"pid": 300}]}},
        }, resident_environment=False)) == 0

        record = load_record(path)
        if with_pending_token:
            assert mux_calls == ["successor"]
            assert record.session_entry("successor") is not None
            assert record.handoffs[0].candidate == "successor"
            assert record.resolved_head_session is None
        else:
            assert mux_calls == []
            assert record.session_entry("successor") is None

    def test_same_process_switch_probes_locks_once_outside_record_lock(
        self, tmp_tracking_dir: Path, tmp_session_state_dir: Path, monkeypatch_config: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from agent_worktrees import tracking

        path = _save_record(tmp_tracking_dir, "wt-probe", str(tmp_tracking_dir / "wt-probe"))
        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_tracking_dir.parent)
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
        monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: True)
        for sid in ("old", "new"):
            directory = tmp_session_state_dir / sid
            directory.mkdir()
            (directory / "inuse.1001.lock").touch()
        tracking_session_registry.register_session("wt-probe", "old", pane_id="%0", pid=1001)

        counts: dict[str, int] = {}
        while_locked: list[str] = []
        original_probe = session_liveness.probe_session_locks
        lock_key = os.path.normcase(os.path.abspath(path))

        def counting_probe(
            session_id: str | None, *, expected_births: dict[int, str | int] | None = None,
        ) -> session_liveness.SessionLockProbe:
            key = str(session_id)
            counts[key] = counts.get(key, 0) + 1
            if tracking._thread_sidecar_counts().get(lock_key, 0) > 0:
                while_locked.append(key)
            return original_probe(session_id, expected_births=expected_births)

        monkeypatch.setattr(session_liveness, "probe_session_locks", counting_probe)
        tracking_session_registry.register_session(
            "wt-probe", "new", pane_id="%0", pid=1001, source="hook:resume",
        )

        assert load_record(path).resolved_head_session == "new"
        assert while_locked == []
        assert counts == {"old": 1, "new": 1}

    def test_duplicate_or_older_resume_does_not_move_head_backwards(
        self, tmp_tracking_dir: Path, tmp_session_state_dir: Path, monkeypatch_config: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        path = _save_record(tmp_tracking_dir, "wt-order", str(tmp_tracking_dir / "wt-order"))
        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_tracking_dir.parent)
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
        monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: True)
        for sid in ("sess-b", "sess-a"):
            directory = tmp_session_state_dir / sid
            directory.mkdir()
            (directory / "inuse.1001.lock").touch()

        tracking_session_registry.register_session(
            "wt-order", "sess-b", pane_id="%0", pid=1001,
            started_at="2026-06-01T10:00:00", source="hook:resume",
        )
        tracking_session_registry.register_session(
            "wt-order", "sess-a", pane_id="%0", pid=1001,
            started_at="2026-06-01T10:05:00", source="hook:resume",
        )
        assert load_record(path).resolved_head_session == "sess-a"

        # Exact duplicate replay of B's original resume must not move head back.
        tracking_session_registry.register_session(
            "wt-order", "sess-b", pane_id="%0", pid=1001,
            started_at="2026-06-01T10:00:00", source="hook:resume",
        )
        assert load_record(path).resolved_head_session == "sess-a"

        # Out-of-order older hook event for B must not move head back either.
        tracking_session_registry.register_session(
            "wt-order", "sess-b", pane_id="%0", pid=1001,
            started_at="2026-06-01T10:02:00", source="hook:resume",
        )
        assert load_record(path).resolved_head_session == "sess-a"

        # Explicit bind recovery still works when the operator intentionally rebinds B.
        tracking_session_registry.register_session(
            "wt-order", "sess-b", pane_id="%0", pid=1001, source="bind",
        )
        assert load_record(path).resolved_head_session == "sess-b"

    def test_legacy_record_without_head_transitions_still_reclaims_dead_head(
        self, tmp_tracking_dir: Path, tmp_session_state_dir: Path, monkeypatch_config: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from agent_worktrees.tracking import SessionEntry

        path = _save_record(tmp_tracking_dir, "wt-legacy", str(tmp_tracking_dir / "wt-legacy"))
        record = load_record(path)
        record.sessions = [SessionEntry(session_id="old-dead", started_at="2026-06-01T09:00:00")]
        record.head_session = "old-dead"
        record.head_transitions = []
        record.lifecycle_revision = 0
        save_record(record, path)

        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_tracking_dir.parent)
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
        (tmp_session_state_dir / "old-dead").mkdir()
        assert session_liveness.session_liveness("old-dead") == "dead"

        tracking_session_registry.register_session("wt-legacy", "fresh", pane_id="%0")

        updated = load_record(path)
        assert updated.resolved_head_session == "fresh"
        transition = updated.replayed_head_transition
        assert transition is not None and transition.reason == "reclaim"

    @pytest.mark.parametrize("case", ["conflicting-pid", "unreadable-inner-ancestor"])
    def test_cli_and_binding_never_fall_back_to_historical_or_outer_holder(
        self, tmp_tracking_dir: Path, tmp_session_state_dir: Path, monkeypatch_config: None,
        monkeypatch: pytest.MonkeyPatch, case: str,
    ) -> None:
        path = _save_record(tmp_tracking_dir, "wt-bound", str(tmp_tracking_dir / "wt-bound"))
        self._set_binding(monkeypatch)
        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_tracking_dir.parent)
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
        monkeypatch.setattr(sessions, "mux_binding_for_session", lambda _sid: None)
        states: dict[int, bool | None] = (
            {1001: True, 1002: True} if case == "conflicting-pid"
            else {1001: True, 1002: None}
        )
        monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: states.get(pid, False))
        for sid in ("target-session", "resumed-session"):
            directory = tmp_session_state_dir / sid
            directory.mkdir()
            (directory / "inuse.1001.lock").touch()
        if case == "unreadable-inner-ancestor":
            (tmp_session_state_dir / "resumed-session" / "inuse.1002.lock").touch()
        tracking_session_registry.register_session("wt-bound", "target-session", pane_id="%0", pid=1001)

        # Stale bare-resume binding must reject when caller identity conflicts or is unreadable.
        payload: dict[str, Any] = {
            "sessionId": "resumed-session", "source": "resume", "cwd": "/home/user",
            "_agentWorktrees": {"terminal": {"ancestors": [{"pid": 1002}, {"pid": 1001}]}},
        }
        assert m.cmd_register_session(_args(
            hook_payload=payload, pid=1002 if case == "conflicting-pid" else None,
        )) == 0
        record = load_record(path)
        assert record.resolved_head_session == "target-session"
        assert record.session_entry("resumed-session") is None

        # Direct CLI registration against the worktree must also keep target-session as head.
        assert m.cmd_register_session(_args(
            worktree_id="wt-bound", session_id="resumed-session", pane="%0",
            pid=1002 if case == "conflicting-pid" else None, hook_payload=payload,
        )) == 0
        assert load_record(path).resolved_head_session == "target-session"

    def test_stale_binding_associates_when_bound_session_has_another_live_holder_without_moving_head(
        self, tmp_tracking_dir: Path, tmp_session_state_dir: Path, monkeypatch_config: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        path = _save_record(tmp_tracking_dir, "wt-bound", str(tmp_tracking_dir / "wt-bound"))
        self._set_binding(monkeypatch)
        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_tracking_dir.parent)
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
        monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: True)
        monkeypatch.setattr(sessions, "mux_binding_for_session", lambda _sid: None)
        # Bound session A is live in both P=1001 and Q=1002; P switches to B.
        for sid, pids in (("target-session", (1001, 1002)), ("resumed-session", (1001,))):
            directory = tmp_session_state_dir / sid
            directory.mkdir()
            for lock_pid in pids:
                (directory / f"inuse.{lock_pid}.lock").touch()
        tracking_session_registry.register_session("wt-bound", "target-session", pane_id="%0", pid=1001)

        assert m.cmd_register_session(_args(hook_payload={
            "sessionId": "resumed-session", "source": "resume", "cwd": "/home/user",
            "_agentWorktrees": {"terminal": {"ancestors": [{"pid": 1001}]}},
        })) == 0

        record = load_record(path)
        # B is associated with the worktree, while A keeps head because Q still runs A.
        assert record.session_entry("resumed-session") is not None
        assert record.resolved_head_session == "target-session"

    def test_legacy_record_live_head_same_process_resume_ignores_synthetic_import_time(
        self, tmp_tracking_dir: Path, tmp_session_state_dir: Path, monkeypatch_config: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from agent_worktrees.tracking import SessionEntry

        path = _save_record(tmp_tracking_dir, "wt-legacy-live", str(tmp_tracking_dir / "wt-legacy-live"))
        record = load_record(path)
        record.sessions = [SessionEntry(session_id="old-live", started_at="2026-06-01T09:00:00", pane_id="%0")]
        record.head_session = "old-live"
        record.head_transitions = []
        record.lifecycle_revision = 0
        save_record(record, path)

        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_tracking_dir.parent)
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
        monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: True)
        monkeypatch.setattr(tracking, "_now_iso", lambda: "2026-12-26T18:00:00")
        for sid in ("old-live", "resumed-live"):
            directory = tmp_session_state_dir / sid
            directory.mkdir()
            (directory / "inuse.1001.lock").touch()

        # Hook timestamp is newer than old-live's 09:00 start, but earlier than
        # the synthetic legacy-import timestamp 2026-12-26T18:00:00.
        tracking_session_registry.register_session(
            "wt-legacy-live", "resumed-live", pane_id="%0", pid=1001,
            started_at="2026-06-01T10:00:00", source="hook:resume",
        )

        updated = load_record(path)
        assert updated.resolved_head_session == "resumed-live"
        transition = updated.replayed_head_transition
        assert transition is not None and transition.reason == "reclaim"

    def test_non_utc_host_bind_to_same_process_hook_resume_normalizes_timestamps(
        self, tmp_tracking_dir: Path, tmp_session_state_dir: Path, monkeypatch_config: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from datetime import timedelta, timezone
        from agent_worktrees import tracking_session_registration_write as reg_write

        path = _save_record(tmp_tracking_dir, "wt-tz", str(tmp_tracking_dir / "wt-tz"))
        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_tracking_dir.parent)
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
        monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: True)
        # Simulate a UTC+02 host where tracking._now_iso() stamps naive local time 12:00:00
        # (= 10:00:00Z), and hook payloads stamp naive UTC.
        monkeypatch.setattr(reg_write, "_local_tz", lambda: timezone(timedelta(hours=2)))
        monkeypatch.setattr(tracking, "_now_iso", lambda: "2026-06-01T12:00:00")
        for sid in ("bound-head", "resumed-b"):
            directory = tmp_session_state_dir / sid
            directory.mkdir()
            (directory / "inuse.1001.lock").touch()

        tracking_session_registry.register_session(
            "wt-tz", "bound-head", pane_id="%0", pid=1001, source="bind",
        )
        assert load_record(path).resolved_head_session == "bound-head"

        # Delayed older hook event from 11:58 local (09:58 UTC) must be rejected.
        tracking_session_registry.register_session(
            "wt-tz", "resumed-b", pane_id="%0", pid=1001,
            started_at="2026-06-01T09:58:00", source="hook:resume",
        )
        assert load_record(path).resolved_head_session == "bound-head"

        # Genuine same-process resume at 12:01 local (10:01 UTC) must reclaim head.
        tracking_session_registry.register_session(
            "wt-tz", "resumed-b", pane_id="%0", pid=1001,
            started_at="2026-06-01T10:01:00", source="hook:resume",
        )
        updated = load_record(path)
        assert updated.resolved_head_session == "resumed-b"
        transition = updated.replayed_head_transition
        assert transition is not None and transition.reason == "reclaim"

    def test_hook_driven_rebind_preserves_utc_domain_on_negative_offset_host(
        self, tmp_tracking_dir: Path, tmp_session_state_dir: Path, monkeypatch_config: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from datetime import timedelta, timezone
        from agent_worktrees import tracking_session_registration_write as reg_write

        path = _save_record(tmp_tracking_dir, "wt-rebind-tz", str(tmp_tracking_dir / "wt-rebind-tz"))
        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_tracking_dir.parent)
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
        monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: True)
        # Simulate a UTC-05 host: a hook-driven rebind of a yielded session records
        # reason="rebind" with a naive UTC timestamp (10:00:00Z, not 10:00 local).
        monkeypatch.setattr(reg_write, "_local_tz", lambda: timezone(timedelta(hours=-5)))
        monkeypatch.setattr(tracking, "_now_iso", lambda: "2026-06-01T05:00:00")
        for sid in ("yielded-a", "resumed-b"):
            directory = tmp_session_state_dir / sid
            directory.mkdir()
            (directory / "inuse.1001.lock").touch()

        tracking_session_registry.register_session(
            "wt-rebind-tz", "yielded-a", pane_id="%0", pid=1001,
            started_at="2026-06-01T09:50:00", source="hook:startup",
        )
        tracking_lifecycle.open_handoff(load_record(path), "yielded-a", "stale-tok")
        # Yielded session reclaims its own vacant head via hook:resume -> reason="rebind" at 10:00Z.
        tracking_session_registry.register_session(
            "wt-rebind-tz", "yielded-a", pane_id="%0", pid=1001,
            started_at="2026-06-01T10:00:00", source="hook:resume",
        )
        rebound = load_record(path)
        assert rebound.resolved_head_session == "yielded-a"
        assert rebound.replayed_head_transition is not None
        assert rebound.replayed_head_transition.reason == "rebind"

        # Genuine shared-process switch at 10:01Z must not be blocked by misreading 10:00Z as 15:00Z.
        tracking_session_registry.register_session(
            "wt-rebind-tz", "resumed-b", pane_id="%0", pid=1001,
            started_at="2026-06-01T10:01:00", source="hook:resume",
        )
        updated = load_record(path)
        assert updated.resolved_head_session == "resumed-b"
        transition = updated.replayed_head_transition
        assert transition is not None and transition.reason == "reclaim"

    def test_stale_binding_rejects_conflicting_explicit_pid_without_ancestors(
        self, tmp_tracking_dir: Path, tmp_session_state_dir: Path, monkeypatch_config: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        path = _save_record(tmp_tracking_dir, "wt-bound", str(tmp_tracking_dir / "wt-bound"))
        self._set_binding(monkeypatch)
        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_tracking_dir.parent)
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
        monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: True)
        monkeypatch.setattr(sessions, "mux_binding_for_session", lambda _sid: None)
        for sid in ("target-session", "resumed-session"):
            directory = tmp_session_state_dir / sid
            directory.mkdir()
            (directory / "inuse.1001.lock").touch()
        tracking_session_registry.register_session("wt-bound", "target-session", pane_id="%0", pid=1001)

        # No transported ancestors, but explicit --pid 1002 conflicts with historical lock 1001.
        assert m.cmd_register_session(_args(
            pid=1002, resident_environment=True,
            hook_payload={
                "sessionId": "resumed-session", "source": "resume", "cwd": "/home/user",
                "_agentWorktrees": {"environment": {
                    m._SESSION_BIND_PROJECT: "test-project",
                    m._SESSION_BIND_WORKTREE: "wt-bound",
                    m._SESSION_BIND_SESSION: "target-session",
                }},
            },
        )) == 0

        record = load_record(path)
        assert record.resolved_head_session == "target-session"
        assert record.session_entry("resumed-session") is None

    def test_bind_reclaiming_open_hook_activation_preserves_utc_transition_boundary(
        self, tmp_tracking_dir: Path, tmp_session_state_dir: Path, monkeypatch_config: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from datetime import timedelta, timezone
        from agent_worktrees import tracking_session_registration_write as reg_write

        path = _save_record(tmp_tracking_dir, "wt-bind-open", str(tmp_tracking_dir / "wt-bind-open"))
        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_tracking_dir.parent)
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
        monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: True)
        monkeypatch.setattr(reg_write, "_local_tz", lambda: timezone(timedelta(hours=-5)))
        monkeypatch.setattr(tracking, "_now_iso", lambda: "2026-06-01T05:00:00")
        for sid in ("sess-a", "sess-b"):
            directory = tmp_session_state_dir / sid
            directory.mkdir()
            (directory / "inuse.1001.lock").touch()

        # A opens a hook activation at 09:00Z, B claims head at 09:30Z, then explicit bind
        # reclaims A at 05:00 local (10:00Z) without adding a new activation on A.
        tracking_session_registry.register_session(
            "wt-bind-open", "sess-a", pane_id="%0", pid=1001,
            started_at="2026-06-01T09:00:00", source="hook:resume",
        )
        tracking_session_registry.register_session(
            "wt-bind-open", "sess-b", pane_id="%0", pid=1001,
            started_at="2026-06-01T09:30:00", source="hook:resume",
        )
        assert load_record(path).resolved_head_session == "sess-b"

        tracking_session_registry.register_session(
            "wt-bind-open", "sess-a", pane_id="%0", pid=1001, source="bind",
        )
        reclaimed = load_record(path)
        assert reclaimed.resolved_head_session == "sess-a"
        assert reclaimed.replayed_head_transition is not None
        assert reclaimed.replayed_head_transition.at == "2026-06-01T10:00:00Z"

        # Delayed 09:59Z hook for B must not displace A bound at 10:00Z.
        tracking_session_registry.register_session(
            "wt-bind-open", "sess-b", pane_id="%0", pid=1001,
            started_at="2026-06-01T09:59:00", source="hook:resume",
        )
        assert load_record(path).resolved_head_session == "sess-a"

        # Fresh 10:01Z hook for B succeeds.
        tracking_session_registry.register_session(
            "wt-bind-open", "sess-b", pane_id="%0", pid=1001,
            started_at="2026-06-01T10:01:00", source="hook:resume",
        )
        assert load_record(path).resolved_head_session == "sess-b"

    def test_resuming_current_head_advances_ordering_boundary_against_delayed_other_hook(
        self, tmp_tracking_dir: Path, tmp_session_state_dir: Path, monkeypatch_config: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        path = _save_record(tmp_tracking_dir, "wt-adv", str(tmp_tracking_dir / "wt-adv"))
        monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_tracking_dir.parent)
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
        monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid: True)
        for sid in ("sess-a", "sess-b"):
            directory = tmp_session_state_dir / sid
            directory.mkdir()
            (directory / "inuse.1001.lock").touch()

        tracking_session_registry.register_session(
            "wt-adv", "sess-a", pane_id="%0", pid=1001,
            started_at="2026-06-01T10:00:00", source="hook:startup",
        )
        # Resume current head A at 10:10Z (adds activation without a new head transition).
        tracking_session_registry.register_session(
            "wt-adv", "sess-a", pane_id="%0", pid=1001,
            started_at="2026-06-01T10:10:00", source="hook:resume",
        )
        assert load_record(path).resolved_head_session == "sess-a"

        # Delayed B hook from 10:05Z (newer than 10:00Z transition, older than 10:10Z resume) must fail.
        tracking_session_registry.register_session(
            "wt-adv", "sess-b", pane_id="%0", pid=1001,
            started_at="2026-06-01T10:05:00", source="hook:resume",
        )
        assert load_record(path).resolved_head_session == "sess-a"

        # Fresh B hook from 10:11Z succeeds.
        tracking_session_registry.register_session(
            "wt-adv", "sess-b", pane_id="%0", pid=1001,
            started_at="2026-06-01T10:11:00", source="hook:resume",
        )
        assert load_record(path).resolved_head_session == "sess-b"
