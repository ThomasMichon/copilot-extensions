"""Regression tests for pre-ownership CodeSpace claim handling and controller diagnostics."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_bridge.acquisition_contract import AcquisitionRefused
from agent_bridge.models import SessionStatus
from agent_bridge.session_manager import (
    _REQUEST_OVERRIDES_KEY,
    SessionManager,
    _codespace_claim_key,
)
from agent_bridge.transport import SpawnTarget
from agent_bridge.venue_plugins import resolve_controller_cwd


def _controller_fixture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> tuple[SimpleNamespace, AsyncMock]:
    checkout = tmp_path / "controller"
    checkout.mkdir()
    owner = AsyncMock(return_value={
        "worktrees": [{
            "id": "controller",
            "repo": "control",
            "machine": "example-host",
            "status": "active",
            "path": str(checkout),
        }],
    })
    monkeypatch.setattr("agent_bridge.acquisition_authority._run_worktree_command", owner)
    caller = SimpleNamespace(
        caller_worktree=str(checkout),
        caller_owner_ref="example-host/control/controller",
    )
    return caller, owner


@pytest.mark.asyncio
async def test_codespace_context_refusal_records_no_claim_and_ends_without_release(
    monkeypatch: pytest.MonkeyPatch, session_manager: SessionManager, tmp_path: Path,
) -> None:
    caller, owner = _controller_fixture(monkeypatch, tmp_path)
    owner.side_effect = AcquisitionRefused(
        "owner_refused",
        "worktree owner exit_code=1: timed out waiting for current roster: current roster refresh overdue (363s > 90s)",
    )
    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())
    claim = MagicMock()
    release = MagicMock(return_value=False)
    acquire_lock = MagicMock()
    monkeypatch.setattr("agent_bridge.session_manager._claim_codespace", claim)
    monkeypatch.setattr("agent_bridge.session_manager._release_codespace_claim", release)
    monkeypatch.setattr(session_manager, "_acquire_codespace_lock", acquire_lock)
    target = SpawnTarget(type="command", codespace={
        "name": "synthetic",
        "repo": "example/project",
        "provider_command": ["provider"],
        "workspace_folder": "/workspaces/project",
        "acp_command": "cd /workspaces/project && copilot --acp --stdio",
    })
    failed = await session_manager.start_session(
        target,
        caller_id=caller.caller_worktree,
        caller_owner_ref=caller.caller_owner_ref,
    )
    assert failed.status == SessionStatus.FAILED
    assert isinstance(failed.target.venue, dict)
    overrides = failed.target.venue[_REQUEST_OVERRIDES_KEY]
    assert isinstance(overrides, dict)
    assert overrides["codespace_claim"] is None
    assert _codespace_claim_key(failed.target) is None
    claim.assert_not_called()
    acquire_lock.assert_not_called()

    await session_manager.end_session(failed.session_id)
    release.assert_not_called()
    acquire_lock.assert_not_called()
    assert failed.session_id not in session_manager._sessions
    assert not session_manager._codespace_locks


@pytest.mark.asyncio
async def test_controller_inventory_refusal_preserves_actionable_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    caller, owner = _controller_fixture(monkeypatch, tmp_path)
    owner.side_effect = AcquisitionRefused(
        "owner_refused",
        "worktree owner exit_code=1: timed out waiting for current roster: current roster refresh overdue (363s > 90s)",
    )
    with pytest.raises(
        RuntimeError,
        match="Venue controller context could not be verified.*owner_refused.*current roster refresh overdue",
    ):
        await resolve_controller_cwd(caller)
