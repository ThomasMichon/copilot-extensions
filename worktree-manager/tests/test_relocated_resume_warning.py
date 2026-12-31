"""Strict-typed regressions for call-scoped retained-warning deferral on relocated local resume."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from worktree_manager import __main__ as entrypoint
from worktree_manager import engine_client, launcher
from worktree_manager.picker_app import LaunchRequest


def test_relocated_resume_defers_retained_warning_only_for_relocated_existing_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_DEFER_RETAINED_WARNING", raising=False)
    monkeypatch.setattr(engine_client, "engine_base_command", lambda: ["engine"])
    seen_envs: list[dict[str, str]] = []

    def fake_run_json(
        project: str | None, args: list[str], **kwargs: Any,
    ) -> dict[str, Any]:
        if args[:2] == ["agent-policy", "check"]:
            return {
                "version": 1, "repository": str(tmp_path), "expose_agent": True,
                "sources": [], "denied_by": [], "allowed": True,
            }
        seen_envs.append(dict(kwargs.get("environment") or {}))
        return {"action": "exec", "work_dir": str(tmp_path), "cmd": ["copilot"], "worktree_id": "wt-a"}

    monkeypatch.setattr(engine_client, "run_json", fake_run_json)
    monkeypatch.setattr(launcher, "uses_ahp", lambda *_a, **_k: False)
    monkeypatch.setattr(entrypoint, "_run_relocated_mux_launch", lambda *_a, **_k: 0)
    monkeypatch.setattr(launcher, "launch", lambda *_a, **_k: 0)

    req = LaunchRequest(project="demo", worktree_id="wt-a", mode="resume", ahp=False, machine=None)
    monkeypatch.setattr(entrypoint, "_relocated_launch_script", lambda: Path("launch-session.sh"))
    assert entrypoint._run_launch(req) == 0
    assert seen_envs[-1].get("AGENT_WORKTREES_DEFER_RETAINED_WARNING") == "1"

    monkeypatch.setattr(entrypoint, "_relocated_launch_script", lambda: None)
    assert entrypoint._run_launch(req) == 0
    assert "AGENT_WORKTREES_DEFER_RETAINED_WARNING" not in seen_envs[-1]
    assert "AGENT_WORKTREES_DEFER_RETAINED_WARNING" not in os.environ
