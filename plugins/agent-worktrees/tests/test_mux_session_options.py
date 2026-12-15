"""Tests for session-scoped tmux/psmux options applied on programmatic new-session."""

from __future__ import annotations

import subprocess
import types
from pathlib import Path

import pytest

from agent_worktrees import mux_session_options, pane_lifecycle, remux, sessions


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

    monkeypatch.setattr(mux_session_options.subprocess, "run", fake_run)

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
    assert "set-option -t wt-demo-1234 focus-events on" in joined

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

    monkeypatch.setattr(mux_session_options.subprocess, "run", fake_run)
    assert mux_session_options.apply_mux_session_options("wt-old-tmux", mux="tmux") is True
    assert count[0] == 2


def test_apply_tmux_returns_false_on_subprocess_error_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions, "_mux_bin", lambda mux=None: "tmux")

    def boom(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise OSError("tmux missing")

    monkeypatch.setattr(mux_session_options.subprocess, "run", boom)
    assert mux_session_options.apply_mux_session_options("wt-missing", mux="tmux") is False


def test_apply_psmux_session_options_and_passthrough_fragment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fragment = bin_dir / "psmux-passthrough.conf"
    fragment.write_text("set -g prefix C-b\n", encoding="utf-8")
    monkeypatch.setattr(mux_session_options.cfg, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(sessions, "_mux_bin", lambda mux=None: "psmux.exe")

    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(mux_session_options.subprocess, "run", fake_run)

    assert mux_session_options.apply_mux_session_options("wt-win-1234", mux="psmux") is True
    set_opts = {argv[4]: argv[5] for argv in calls if argv[1] == "set-option"}
    assert set_opts["status-left"] == "#{@aw_ctx} "
    assert set_opts["status-right"] == "#{@aw_seg} %H:%M "
    assert set_opts["window-status-format"] == " "
    assert set_opts["mouse"] == "on"
    assert set_opts["scroll-enter-copy-mode"] == "off"
    assert set_opts["pwsh-mouse-selection"] == "off"
    assert ["psmux.exe", "source-file", "-t", "wt-win-1234", str(fragment)] in calls


def test_mux_new_session_applies_session_options(monkeypatch: pytest.MonkeyPatch) -> None:
    applied: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        mux_session_options,
        "apply_mux_session_options",
        lambda sess, *, mux=None, timeout=5.0: applied.append((sess, mux)) or True,
    )
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _ok("%2\n"))
    out = sessions.mux_new_session("id", "/w", ["copilot"], None, mux="tmux")
    assert out["ok"] is True
    assert applied == [("wt-id", "tmux")]


def test_pane_create_applies_session_options_only_for_new_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    receipt = tmp_path / "receipt"
    applied: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        mux_session_options,
        "apply_mux_session_options",
        lambda sess, *, mux=None, timeout=5.0: applied.append((sess, mux)) or True,
    )
    monkeypatch.setattr(sessions, "_initial_prompt_receipt_path", lambda token: receipt)
    monkeypatch.setattr(sessions, "_mux_bin", lambda mux=None: "tmux")
    monkeypatch.setattr(sessions, "_mux_pane_alive", lambda *a, **k: True)
    monkeypatch.setattr(sessions, "mux_focus_pane", lambda *a, **k: True)
    monkeypatch.setattr(pane_lifecycle.activity, "log_event", lambda *a, **k: None)

    def _run(argv, **kwargs):
        receipt.write_text("launching", encoding="utf-8")
        return _ok("%9\n")

    monkeypatch.setattr(pane_lifecycle.mux_creation, "run", lambda argv: _run(argv))

    # Existing session -> new-window -> no session-option re-apply
    monkeypatch.setattr(sessions, "has_mux_session", lambda wt: True)
    monkeypatch.setattr(sessions, "build_mux_new_window_argv", lambda *a, **k: ["tmux", "new-window"])
    res_win = pane_lifecycle.pane_create("abc", "/w/abc", ["copilot"], mux="tmux", prompt_startup_grace=0.0)
    assert res_win["ok"] is True
    assert applied == []

    # Missing session -> new-session -> applies session options
    monkeypatch.setattr(sessions, "has_mux_session", lambda wt: False)
    monkeypatch.setattr(sessions, "build_mux_new_session_argv", lambda *a, **k: ["tmux", "new-session"])
    res_sess = pane_lifecycle.pane_create("def", "/w/def", ["copilot"], mux="tmux", prompt_startup_grace=0.0)
    assert res_sess["ok"] is True
    assert applied == [("wt-def", "tmux")]


def test_remux_applies_session_options_only_when_creating_new_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    applied: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        mux_session_options,
        "apply_mux_session_options",
        lambda sess, *, mux=None, timeout=5.0: applied.append((sess, mux)) or True,
    )
    monkeypatch.setattr(remux, "is_windows", lambda: False)
    monkeypatch.setattr(remux, "reptyr_path", lambda: "/usr/bin/reptyr")
    monkeypatch.setattr(remux, "_needs_sudo", lambda: False)
    monkeypatch.setattr(remux.reclaim, "build_process_table", lambda: {})
    monkeypatch.setattr(
        remux.reclaim,
        "resolve_bound_copilots",
        lambda **k: [{
            "session_id": "s1", "pid": 1234, "cwd": "/w/wtA",
            "worktree_id": "wtA", "homing": "bare", "start_time": "start-1234",
        }],
    )
    monkeypatch.setattr(remux.reclaim, "descendants_of", lambda pid, t: set())
    monkeypatch.setattr(remux.sessions, "build_mux_new_session_argv", lambda *a, **k: ["tmux", "new-session"])
    monkeypatch.setattr(remux.sessions, "build_mux_new_window_argv", lambda *a, **k: ["tmux", "new-window"])
    monkeypatch.setattr(
        remux.subprocess, "run",
        lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="%3\n", stderr=""),
    )
    monkeypatch.setattr(remux.sessions, "_is_process_alive", lambda p: True)
    monkeypatch.setattr(remux, "is_in_mux_pane", lambda pid: True)

    monkeypatch.setattr(remux.sessions, "has_mux_session", lambda wt: True)
    out_win = remux.remux_bare_copilot(worktree_id="wtA")
    assert out_win["ok"] is True
    assert applied == []

    monkeypatch.setattr(remux.sessions, "has_mux_session", lambda wt: False)
    out_sess = remux.remux_bare_copilot(worktree_id="wtA")
    assert out_sess["ok"] is True
    assert applied == [("wt-wtA", "tmux")]
