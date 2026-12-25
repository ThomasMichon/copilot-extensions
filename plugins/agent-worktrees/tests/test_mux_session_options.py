"""Strictly-typed tests for session-scoped tmux/psmux options on programmatic new-session."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from agent_remote_driver import mux_creation

from agent_worktrees import (
    activity,
    config,
    manager_launch_cli,
    mux_session_options,
    pane_lifecycle,
    reclaim,
    remux,
    sessions,
    status_monitor_discovery,
    status_monitor_runtime,
)


def _ok(stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["mux"], 0, stdout=stdout, stderr="")


def test_apply_tmux_session_options_batches_session_scoped_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []
    sentinel = {"creationflags": 0x08000000}
    monkeypatch.setattr(mux_session_options, "no_window_kwargs", lambda: sentinel)
    monkeypatch.setattr(sessions, "_mux_bin", lambda mux=None: "/usr/bin/tmux")

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert mux_session_options.apply_mux_session_options("wt-demo-1234", mux="tmux") is True
    assert len(calls) == 2

    primary_argv, primary_kwargs = calls[0]
    assert primary_argv[0] == "/usr/bin/tmux"
    assert "-g" not in primary_argv
    assert primary_kwargs["stdin"] is subprocess.DEVNULL
    assert primary_kwargs["capture_output"] is True
    assert primary_kwargs["creationflags"] == sentinel["creationflags"]

    joined = " ".join(primary_argv)
    assert "set-option -t wt-demo-1234 status on" in joined
    assert "set-option -t wt-demo-1234 status-interval 15" in joined
    assert "set-option -t wt-demo-1234 status-left-length 100" in joined
    assert "set-option -t wt-demo-1234 status-left #{@aw_ctx} " in joined
    assert "set-option -t wt-demo-1234 status-right-length 150" in joined
    assert "set-option -t wt-demo-1234 status-right #{@aw_seg} %H:%M " in joined
    assert "set-option -w -t wt-demo-1234 window-status-format  " in joined
    assert "set-option -w -t wt-demo-1234 window-status-current-format  " in joined
    assert "set-option -t wt-demo-1234 mouse on" in joined
    assert "focus-events" not in joined

    remain_argv, _ = calls[1]
    assert remain_argv == [
        "/usr/bin/tmux", "set-option", "-w", "-t", "wt-demo-1234", "remain-on-exit", "failed",
    ]


def test_apply_tmux_tolerates_older_tmux_without_remain_on_exit_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions, "_mux_bin", lambda mux=None: "tmux")
    count = [0]

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        count[0] += 1
        return subprocess.CompletedProcess(argv, 0 if count[0] == 1 else 1, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert mux_session_options.apply_mux_session_options("wt-old-tmux", mux="tmux") is True
    assert count[0] == 2


def test_apply_tmux_returns_false_on_subprocess_error_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions, "_mux_bin", lambda mux=None: "tmux")

    def boom(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise OSError("tmux missing")

    monkeypatch.setattr(subprocess, "run", boom)
    assert mux_session_options.apply_mux_session_options("wt-missing", mux="tmux") is False


def test_apply_psmux_resolves_fragment_from_manager_slot_without_spawning_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    worktrees_root = tmp_path / "agent-worktrees"
    (worktrees_root / "bin").mkdir(parents=True)
    manager_root = tmp_path / "worktree-manager"
    slot_bin = manager_root / "versions" / "0.17.2-dev1" / "payload" / "bin"
    slot_bin.mkdir(parents=True)
    manager_fragment = slot_bin / "psmux-passthrough.conf"
    manager_fragment.write_text("set -g prefix C-b\n", encoding="utf-8")

    monkeypatch.setattr(config, "install_dir", lambda: worktrees_root)
    monkeypatch.setattr(manager_launch_cli, "_worktree_manager_root", lambda: manager_root)
    monkeypatch.setattr(
        manager_launch_cli,
        "_current_version_slot",
        lambda _root: manager_root / "versions" / "0.17.2-dev1",
    )
    monkeypatch.setattr(
        manager_launch_cli,
        "_usable_worktree_manager_launcher_dir",
        lambda: pytest.fail("must not launch Manager probe subprocess"),
    )
    monkeypatch.setattr(sessions, "_mux_bin", lambda mux=None: mux or "psmux.exe")

    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert mux_session_options.apply_mux_session_options("wt-win-1234", mux="psmux.exe") is True
    set_opts = {argv[4]: argv[5] for argv in calls if argv[1] == "set-option"}
    assert set_opts["status-left"] == "#{@aw_ctx} "
    assert set_opts["status-right"] == "#{@aw_seg} %H:%M "
    assert set_opts["window-status-format"] == " "
    assert set_opts["mouse"] == "on"
    assert set_opts["scroll-enter-copy-mode"] == "off"
    assert set_opts["pwsh-mouse-selection"] == "off"
    assert ["psmux.exe", "source-file", "-t", "wt-win-1234", str(manager_fragment)] in calls


def test_apply_psmux_falls_back_to_legacy_worktrees_bin_when_manager_slot_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    worktrees_root = tmp_path / "agent-worktrees"
    legacy_bin = worktrees_root / "bin"
    legacy_bin.mkdir(parents=True)
    legacy_fragment = legacy_bin / "psmux-passthrough.conf"
    legacy_fragment.write_text("set -g prefix C-b\n", encoding="utf-8")

    monkeypatch.setattr(config, "install_dir", lambda: worktrees_root)
    monkeypatch.setattr(manager_launch_cli, "_worktree_manager_root", lambda: tmp_path / "absent-wm")
    monkeypatch.setattr(manager_launch_cli, "_current_version_slot", lambda _root: None)
    monkeypatch.setattr(sessions, "_mux_bin", lambda mux=None: mux or "psmux.exe")

    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert mux_session_options.apply_mux_session_options("wt-win-legacy", mux="psmux.exe") is True
    assert ["psmux.exe", "source-file", "-t", "wt-win-legacy", str(legacy_fragment)] in calls


def test_apply_psmux_stops_immediately_on_timeout_or_shared_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions, "_mux_bin", lambda mux=None: mux or "psmux.exe")
    calls: list[list[str]] = []

    def slow_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        raise subprocess.TimeoutExpired(argv, 1.0)

    monkeypatch.setattr(subprocess, "run", slow_run)
    assert mux_session_options.apply_mux_session_options("wt-hung", mux="psmux.exe", timeout=5.0) is False
    assert len(calls) == 1

    calls.clear()
    ticks = iter([100.0, 100.1, 105.5])
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks))

    def record_ok(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", record_ok)
    assert mux_session_options.apply_mux_session_options("wt-expired", mux="psmux.exe", timeout=5.0) is False
    assert len(calls) == 1


def test_mux_new_session_applies_session_options_on_posix_and_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicitly report session absence to has-session so POSIX run_or_join creates."""
    applied: list[tuple[str, str | None]] = []

    def record_apply(sess: str, *, mux: str | None = None, timeout: float = 5.0) -> bool:
        applied.append((sess, mux))
        return True

    def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if len(argv) > 1 and argv[1] == "has-session":
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="can't find session: wt-id")
        return subprocess.CompletedProcess(argv, 0, stdout="%2\n", stderr="")

    monkeypatch.setattr(mux_session_options, "apply_mux_session_options", record_apply)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(activity, "log_event", lambda *_a, **_k: None)

    out = sessions.mux_new_session("id", "/w", ["copilot"], None, mux="tmux")
    assert out["ok"] is True
    assert out["created"] is True
    assert applied == [("wt-id", "tmux")]


def test_mux_new_session_passes_side_by_side_selected_psmux_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When run_or_join replaces argv[0] with a side-by-side psmux path, setup reuses it."""
    selected_exe = r"C:\Apps\side-by-side\psmux.exe"
    applied: list[tuple[str, str | None]] = []

    def record_apply(sess: str, *, mux: str | None = None, timeout: float = 5.0) -> bool:
        applied.append((sess, mux))
        return True

    def fake_run_or_join(
        argv: list[str], *, binary: str, session: str, prepare: Any,
    ) -> subprocess.CompletedProcess[str]:
        argv[:] = [selected_exe, "new-session", "-d", "-s", session]
        return subprocess.CompletedProcess(argv, 0, stdout="%1\n", stderr="")

    monkeypatch.setattr(mux_session_options, "apply_mux_session_options", record_apply)
    monkeypatch.setattr(mux_creation, "run_or_join", fake_run_or_join)
    monkeypatch.setattr(activity, "log_event", lambda *_a, **_k: None)

    out = sessions.mux_new_session("win-id", r"C:\w", ["copilot"], None, mux="psmux")
    assert out["ok"] is True
    assert applied == [("wt-win-id", selected_exe)]


def test_pane_create_applies_session_options_only_for_new_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    receipt = tmp_path / "receipt"
    applied: list[tuple[str, str | None]] = []

    def record_apply(sess: str, *, mux: str | None = None, timeout: float = 5.0) -> bool:
        applied.append((sess, mux))
        return True

    def fake_run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        receipt.write_text("launching", encoding="utf-8")
        return _ok("%9\n")

    monkeypatch.setattr(mux_session_options, "apply_mux_session_options", record_apply)
    monkeypatch.setattr(sessions, "_initial_prompt_receipt_path", lambda _token: receipt)
    monkeypatch.setattr(sessions, "_mux_bin", lambda mux=None: mux or "tmux")
    monkeypatch.setattr(sessions, "_mux_pane_alive", lambda *_a, **_k: True)
    monkeypatch.setattr(sessions, "mux_focus_pane", lambda *_a, **_k: True)
    monkeypatch.setattr(activity, "log_event", lambda *_a, **_k: None)
    monkeypatch.setattr(mux_creation, "run", fake_run)

    # Existing session -> new-window -> no session-option re-apply
    monkeypatch.setattr(sessions, "has_mux_session", lambda _wt: True)
    monkeypatch.setattr(sessions, "build_mux_new_window_argv", lambda *_a, **_k: ["tmux", "new-window"])
    res_win = pane_lifecycle.pane_create("abc", "/w/abc", ["copilot"], mux="tmux", prompt_startup_grace=0.0)
    assert res_win["ok"] is True
    assert applied == []

    # Missing session -> new-session -> applies session options using argv[0]
    monkeypatch.setattr(sessions, "has_mux_session", lambda _wt: False)
    monkeypatch.setattr(
        sessions, "build_mux_new_session_argv", lambda *_a, **_k: ["/usr/bin/tmux", "new-session"],
    )
    res_sess = pane_lifecycle.pane_create("def", "/w/def", ["copilot"], mux="tmux", prompt_startup_grace=0.0)
    assert res_sess["ok"] is True
    assert applied == [("wt-def", "/usr/bin/tmux")]


def test_remux_applies_session_options_only_when_creating_new_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    applied: list[tuple[str, str | None]] = []

    def record_apply(sess: str, *, mux: str | None = None, timeout: float = 5.0) -> bool:
        applied.append((sess, mux))
        return True

    def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, stdout="%3\n", stderr="")

    monkeypatch.setattr(mux_session_options, "apply_mux_session_options", record_apply)
    monkeypatch.setattr(remux, "is_windows", lambda: False)
    monkeypatch.setattr(remux, "reptyr_path", lambda: "/usr/bin/reptyr")
    monkeypatch.setattr(remux, "_needs_sudo", lambda: False)
    monkeypatch.setattr(reclaim, "build_process_table", lambda: {})
    monkeypatch.setattr(
        reclaim,
        "resolve_bound_copilots",
        lambda **_k: [{
            "session_id": "s1", "pid": 1234, "cwd": "/w/wtA",
            "worktree_id": "wtA", "homing": "bare", "start_time": "start-1234",
        }],
    )
    monkeypatch.setattr(reclaim, "descendants_of", lambda _pid, _t: set())
    monkeypatch.setattr(sessions, "build_mux_new_session_argv", lambda *_a, **_k: ["tmux", "new-session"])
    monkeypatch.setattr(sessions, "build_mux_new_window_argv", lambda *_a, **_k: ["tmux", "new-window"])
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(sessions, "_is_process_alive", lambda _p: True)
    monkeypatch.setattr(remux, "is_in_mux_pane", lambda _pid: True)

    monkeypatch.setattr(sessions, "has_mux_session", lambda _wt: True)
    out_win = remux.remux_bare_copilot(worktree_id="wtA")
    assert out_win["ok"] is True
    assert applied == []

    monkeypatch.setattr(sessions, "has_mux_session", lambda _wt: False)
    out_sess = remux.remux_bare_copilot(worktree_id="wtA")
    assert out_sess["ok"] is True
    assert applied == [("wt-wtA", "tmux")]


def test_standalone_presentation_clears_window_status_formats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written: dict[str, str] = {}

    def fake_set(mux_bin: str, name: str, option: str, value: str) -> bool:
        assert mux_bin == "tmux" and name == "wt-one"
        written[option] = value
        return True

    monkeypatch.setattr(status_monitor_runtime, "_monitor_mux_set", fake_set)
    assert status_monitor_discovery._initialize_standalone_presentation("tmux", "wt-one") is True
    assert written["status-left"] == "#{@aw_ctx} "
    assert written["status-right"] == "#{@aw_seg} %H:%M "
    assert written["window-status-format"] == " "
    assert written["window-status-current-format"] == " "
