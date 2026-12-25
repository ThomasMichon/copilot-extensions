"""Strict worktree resume imports only admitted, still-current SSH owners."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

from fastapi import HTTPException
import pytest
from test_worktree_native_resume import _resume, boundary as boundary

from agent_bridge import hosting_policy
from agent_bridge.session_manager import Session
from agent_bridge.session_status import SessionStatus
from agent_bridge.spawn_target import SpawnTarget


@pytest.mark.asyncio
@pytest.mark.parametrize("final_check", ["allowed", "denied", "changed-head", "different-receiver"])
async def test_exact_ssh_resume_requires_receiver_policy_then_current_head(
    boundary: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, final_check: str,
) -> None:
    resolver = boundary.request.app.state.resolver
    workspace = "/srv/worktrees/existing"
    boundary.entry.path = workspace
    boundary.state["record"]["path"] = workspace
    boundary.state["preflight"]["work_dir"] = workspace
    resolver.agents["example"].host = "remote-owner"
    resolver.resolve.return_value = SpawnTarget(
        type="ssh", host="remote-owner", project="example-project",
        cwd="/srv/checkout", ssh_shell="bash",
    )
    existing = None
    if final_check == "different-receiver":
        target = replace(
            resolver.resolve.return_value, host="other-owner", cwd=workspace, worktree_id="wt-example",
        )
        existing = Session("original", "retained", target, agent_name="example")
        existing.acp_session_id = "native-original"
        existing.status = SessionStatus.STOPPED
        boundary.manager._sessions[existing.session_id] = existing
    checks: list[SpawnTarget] = []

    async def receiving_policy(target: SpawnTarget, *, operation: str) -> dict[str, Any]:
        assert operation == "native resume"
        assert target.host == "remote-owner"
        assert target.cwd == workspace and target.explicit_cwd
        checks.append(replace(target))
        denied = final_check == "denied" and len(checks) == 2
        if final_check == "changed-head" and len(checks) == 2:
            boundary.state["head"]["head_revision"] += 1
        return {
            "version": 1, "allowed": not denied, "repository": workspace,
            "expose_agent": not denied, "sources": [], "denied_by": [],
        }

    monkeypatch.setattr(hosting_policy, "query_ssh_policy", receiving_policy)
    monkeypatch.setattr(hosting_policy, "require_path_hosting", Mock(
        side_effect=AssertionError("SSH owner must not be evaluated as a local checkout"),
    ))
    if final_check == "allowed":
        result = await _resume("wt-example", boundary.request, "acp", strict=True)
        assert result.acp_session_id == "native-original"
        saved = boundary.manager.get_session(result.session_id)
        assert saved.target.type == "ssh" and saved.target.host == "remote-owner"
        assert saved.target.cwd == workspace and saved.target.worktree_id == "wt-example"
        assert boundary.db.get_session(result.session_id)["acp_session_id"] == "native-original"
        boundary.manager.resume_session.assert_awaited_once()
    else:
        with pytest.raises(HTTPException) as refused:
            await _resume("wt-example", boundary.request, "acp", strict=True)
        detail = refused.value.detail
        assert isinstance(detail, dict)
        assert detail["reason"] == (
            "head_changed" if final_check == "changed-head" else "native_import_refused"
        )
        assert boundary.manager.list_sessions() == ([existing] if existing is not None else [])
        boundary.manager.resume_session.assert_not_called()
    assert checks[1].worktree_id == "wt-example"
    boundary.manager.start_session.assert_not_called()
