"""Regression coverage for WezTerm tab opens against an existing mux."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agent_worktrees.terminal_control import TerminalControlRuntime, WezTermCliBackend


@pytest.mark.parametrize(
    ("failure", "first_code", "retry_code"),
    [
        ("failed to connect to Socket(gui-sock): connection refused", "backend-unavailable", None),
        ("failed to connect to Socket(gui-sock): broken pipe", "command-failed", "outcome-unknown"),
    ],
)
def test_existing_tab_open_does_not_start_a_mux_or_replay_ambiguous_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    first_code: str,
    retry_code: str | None,
) -> None:
    exe = tmp_path / "wezterm"
    exe.touch()
    endpoint = tmp_path / "gui-sock"
    monkeypatch.setenv("WEZTERM_UNIX_SOCKET", str(endpoint))
    spawns: list[list[str]] = []

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "spawn" in argv:
            spawns.append(argv)
            if len(spawns) == 1:
                return subprocess.CompletedProcess(argv, 1, "", failure)
            return subprocess.CompletedProcess(argv, 0, "7\n", "")
        return subprocess.CompletedProcess(
            argv, 0, '[{"pane_id":7,"tab_id":3,"window_id":2}]', "",
        )

    backend = WezTermCliBackend(executable=str(exe), runner=run)
    monkeypatch.setattr(backend, "_select_socket", lambda: (endpoint, "incarnation", False))
    runtime = TerminalControlRuntime(backend=backend, state_path=tmp_path / "receipts.sqlite3")
    runtime.activate()
    request = {
        "contract_version": 1,
        "op": "open",
        "argv": ["psmux", "attach-session", "-t", "example-agent"],
        "window_id": 2,
        "operation_key": "test-existing-tab",
    }
    try:
        assert runtime.handle(request)["error"]["code"] == first_code
        retry = runtime.handle(request)
        if retry_code is None:
            assert retry["ok"] is True
            assert len(spawns) == 2
        else:
            assert retry["error"]["code"] == retry_code
            assert len(spawns) == 1
        assert all(argv[1:4] == ["cli", "--no-auto-start", "spawn"] for argv in spawns)
    finally:
        runtime.close()
