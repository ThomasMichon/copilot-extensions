"""Resume stops on a deliberate launch-preparation refusal instead of retrying.

A non-retryable refusal while preparing the launch (an unsupported SSH route,
a dead auth-hook relay, a missing binstub or worktree) is an answer, not a
stalled start: the resume ladder must not repeat the preparation, recreate
the session, or record a retry marker. ACP startup failures and retryable
SSH reachability failures stay retryable rounds.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent_bridge.connect import ConnectError, ConnectStage
from agent_bridge.db import Database
from agent_bridge.hosted_transport_launch import HostedLaunch
from agent_bridge.session_manager import _MAX_RESUME_ROUNDS, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget


@dataclass
class _Preparation:
    """The SSH launch preparation: the start succeeds, every later call fails."""

    failure: BaseException | None = None
    calls: int = 0
    connects: list[dict[str, Any]] = field(default_factory=list)


@pytest.fixture
def preparation(monkeypatch: pytest.MonkeyPatch) -> _Preparation:
    state = _Preparation()

    async def prepare(target: SpawnTarget, **_: Any) -> HostedLaunch:
        state.calls += 1
        if state.calls > 1 and state.failure is not None:
            raise state.failure
        return HostedLaunch(argv=["ssh", "--", target.host or ""], boundary="ssh")

    monkeypatch.setattr("agent_bridge.hosted_transport_launch.prepare_hosted_launch", prepare)
    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())
    return state


async def _stopped_session(
    sm: SessionManager, tmp_path: Path, mock_acp_client: MagicMock,
    hosted_acp_open: Any, preparation: _Preparation,
) -> Any:
    async def connect(target: SpawnTarget, **kwargs: Any) -> tuple[Any, str]:
        preparation.connects.append(kwargs)
        opened: tuple[Any, str] = await hosted_acp_open(mock_acp_client, kwargs)
        return opened

    cast(Any, sm)._connect_via_session_host = connect
    target = SpawnTarget(type="ssh", host="mesh-host", ssh_shell="bash", cwd=str(tmp_path))
    session = await sm.start_session(target, agent_name="a")
    session.status = SessionStatus.STOPPED
    sm._db.update_session_status(session.session_id, SessionStatus.STOPPED.value, 0.0)
    cast(Any, sm)._try_reattach_live_host = AsyncMock(return_value=False)
    return session


def _events(session: Any, event_type: str) -> list[Any]:
    return [e for e in session.event_log.get_events() if e.event == event_type]


@pytest.mark.parametrize("stage", [
    ConnectStage.SSH_TO_TARGET, ConnectStage.TARGET_AUTH_ENV,
    ConnectStage.TARGET_BINSTUB, ConnectStage.WORKTREE,
])
@pytest.mark.asyncio
async def test_preparation_refusal_stops_without_retry_or_recreate(
    stage: ConnectStage, tmp_db: Database, tmp_path: Path, mock_acp_client: MagicMock,
    hosted_acp_open: Any, preparation: _Preparation,
) -> None:
    refusal = ConnectError(
        stage, "the route needs a broker the Host does not own", retryable=False,
    )
    preparation.failure = refusal
    with patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp_client):
        sm = SessionManager(tmp_db)
        session = await _stopped_session(
            sm, tmp_path, mock_acp_client, hosted_acp_open, preparation,
        )
        mock_acp_client.new_session.reset_mock()

        with pytest.raises(ConnectError) as raised:
            await sm.resume_session(session.session_id, drain=False, allow_recreate=True)

    assert raised.value is refusal
    assert preparation.calls == 2 and len(preparation.connects) == 1
    assert session.status is SessionStatus.STOPPED
    row = tmp_db.get_session(session.session_id)
    assert row is not None and row["status"] == SessionStatus.STOPPED.value
    assert _events(session, "acp_resume_retry") == []
    assert _events(session, "acp_resume_recreated") == []
    mock_acp_client.new_session.assert_not_awaited()
    stopped = [e.data for e in _events(session, "session_state_changed") if e.data.get("reason")]
    assert stopped[-1] == {
        "status": SessionStatus.STOPPED.value, "reason": "launch_preparation_refused",
    }


@pytest.mark.parametrize("failure", [
    ConnectError(ConnectStage.LAUNCH_ACP, "ACP launch timed out", retryable=False),
    ConnectError(ConnectStage.SSH_TO_TARGET, "host still booting", retryable=True),
])
@pytest.mark.asyncio
async def test_startup_stalls_and_transient_reachability_still_retry(
    failure: ConnectError, tmp_db: Database, tmp_path: Path, mock_acp_client: MagicMock,
    hosted_acp_open: Any, preparation: _Preparation,
) -> None:
    preparation.failure = failure
    with patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp_client):
        sm = SessionManager(tmp_db)
        session = await _stopped_session(
            sm, tmp_path, mock_acp_client, hosted_acp_open, preparation,
        )

        with pytest.raises(ConnectError):
            await sm.resume_session(session.session_id, drain=False)

    assert preparation.calls == 1 + _MAX_RESUME_ROUNDS
    retries = _events(session, "acp_resume_retry")
    assert [r.data["will_retry"] for r in retries] == [True] * (_MAX_RESUME_ROUNDS - 1) + [False]
