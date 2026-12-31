"""Tests verifying headless Session Host ACP children suppress live_sessions registration."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


@pytest.mark.asyncio
async def test_session_host_spawn_child_marks_acp_session_and_scrubs_interactive_markers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_remote_driver.session_host import launcher

    captured_env: dict[str, str] = {}

    async def fake_exec(*_args: Any, **kwargs: Any) -> Any:
        captured_env.update(kwargs["env"])
        return SimpleNamespace(pid=42, stdin=None, stdout=None, stderr=None)

    monkeypatch.setenv("AGENT_BRIDGE_REMOTE_DRIVER_ROOT", "/tmp/interactive-driver")
    monkeypatch.setenv("COPILOT_DRIVER_HEADED_CLIENT", "1")
    monkeypatch.setattr(launcher, "_require_receiving_policy", lambda *_a, **_kw: None)
    monkeypatch.setattr(launcher, "capture_stderr", lambda proc, _log: proc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    await launcher._spawn_child(["copilot", "--acp", "--stdio"], str(tmp_path), {})
    assert captured_env.get("AGENT_BRIDGE_ACP_SESSION") == "1"
    assert "AGENT_BRIDGE_REMOTE_DRIVER_ROOT" not in captured_env
    assert "COPILOT_DRIVER_HEADED_CLIENT" not in captured_env
