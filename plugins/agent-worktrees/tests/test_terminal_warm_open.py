"""Regression coverage for WezTerm tab opens against an existing mux."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agent_worktrees.terminal_control import TerminalControlRuntime, WezTermCliBackend

_REFUSAL = "failed to connect to Socket(gui-sock): connection refused"
_BROKEN_PIPE = "failed to connect to Socket(gui-sock): broken pipe"


@pytest.mark.parametrize(
    ("rediscover", "failure", "first_code", "retry_code"),
    [
        (False, _REFUSAL, "backend-unavailable", None),
        (False, _BROKEN_PIPE, "command-failed", "outcome-unknown"),
        (True, _REFUSAL, "backend-unavailable", None),
        (True, _BROKEN_PIPE, "command-failed", "outcome-unknown"),
        (True, None, "timeout", "outcome-unknown"),
    ],
)
def test_existing_tab_open_does_not_start_a_mux_or_replay_ambiguous_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rediscover: bool,
    failure: str | None,
    first_code: str,
    retry_code: str | None,
) -> None:
    exe = tmp_path / "wezterm"
    exe.touch()
    endpoint = tmp_path / "gui-sock"
    replacement = tmp_path / "gui-sock-replacement"
    if rediscover:
        monkeypatch.delenv("WEZTERM_UNIX_SOCKET", raising=False)
    else:
        monkeypatch.setenv("WEZTERM_UNIX_SOCKET", str(endpoint))
    spawns: list[list[str]] = []
    spawn_endpoints: list[object] = []
    failed_attempt_count = 2 if rediscover else 1

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "spawn" in argv:
            spawns.append(argv)
            env = _kwargs.get("env")
            assert isinstance(env, dict)
            spawn_endpoints.append(env.get("WEZTERM_UNIX_SOCKET"))
            if rediscover and len(spawns) == 1:
                return subprocess.CompletedProcess(argv, 1, "", _REFUSAL)
            if len(spawns) == failed_attempt_count:
                if failure is None:
                    raise subprocess.TimeoutExpired(argv, 1.0)
                return subprocess.CompletedProcess(argv, 1, "", failure)
            return subprocess.CompletedProcess(argv, 0, "7\n", "")
        return subprocess.CompletedProcess(
            argv, 0, '[{"pane_id":7,"tab_id":3,"window_id":2}]', "",
        )

    backend = WezTermCliBackend(executable=str(exe), runner=run)
    candidates = iter((endpoint, replacement)) if rediscover else iter(())

    def select_socket() -> tuple[Path, str, bool]:
        target = next(candidates, replacement if rediscover else endpoint)
        return target, target.name, False

    monkeypatch.setattr(backend, "_select_socket", select_socket)
    runtime = TerminalControlRuntime(backend=backend, state_path=tmp_path / "receipts.sqlite3")
    runtime.activate()
    request = {
        "contract_version": 1,
        "op": "open",
        "argv": ["psmux", "attach-session", "-t", "example-agent"],
        "operation_key": "test-existing-tab",
    }
    if not rediscover:
        request["window_id"] = 2
    try:
        assert runtime.handle(request)["error"]["code"] == first_code
        retry = runtime.handle(request)
        if retry_code is None:
            assert retry["ok"] is True
            assert len(spawns) == failed_attempt_count + 1
        else:
            assert retry["error"]["code"] == retry_code
            assert len(spawns) == failed_attempt_count
        assert all(argv[1:4] == ["cli", "--no-auto-start", "spawn"] for argv in spawns)
        if rediscover:
            assert spawn_endpoints[:2] == [str(endpoint.resolve()), str(replacement.resolve())]
    finally:
        runtime.close()
