"""A relaunch under a local Session Host decides before it retires anything.

:mod:`agent_bridge.hosted_relaunch` is not wired into resume, recreate or
resync yet; these tests pin its contract: selection and preparation leave the
session's launch in place, a pending cleanup refuses before the retirement,
the retirement precedes the connect, and a round retires only a launch it
started.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_bridge import hosted_cleanup_pending, hosted_relaunch
from agent_bridge.hosted_relaunch import (
    PreparedLaunch,
    RelaunchRound,
    prepare_relaunch,
    relaunch_hosted,
)
from agent_bridge.hosted_transport_prepare import _UNSETTLED, HostedLaunch
from agent_bridge.transport import SpawnTarget

_SID = "relaunch-session"
_HOSTED = HostedLaunch(argv=["provider", "exec"], env={}, cwd=None, policy_checked=True)


class _Custody:
    def __init__(self, *, finishes: bool = True, fails: bool = False) -> None:
        self.spawned: Any = None
        self.reaped: Any = None
        self._finishes, self._fails = finishes, fails
        self.reasons: list[str] = []

    async def reap(self, manager: Any, session_id: str, reason: str) -> Any:
        self.reasons.append(reason)
        if self._fails:
            raise OSError("reap failed")
        if self._finishes:
            self.reaped = {"session_id": session_id}
        return self.reaped


class _Manager:
    def __init__(self, *, connect_error: BaseException | None = None) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.custody = _Custody()
        self._connect_error = connect_error

    def _hosted_launch_custody(self) -> _Custody:
        return self.custody

    async def _retire_before_owned_spawn(
        self, session: Any, spawn_target: Any = None, *, reason: str = "",
    ) -> None:
        self.calls.append(("retire", (spawn_target, reason)))

    async def _connect_via_session_host(self, target: Any, **kwargs: Any) -> tuple[str, str]:
        self.calls.append(("connect-local", kwargs))
        if self._connect_error is not None:
            raise self._connect_error
        return "client", "acp-local"

    async def _connect_owned_host(self, session: Any, **kwargs: Any) -> tuple[str, str]:
        self.calls.append(("connect-command", kwargs))
        if self._connect_error is not None:
            raise self._connect_error
        return "client", "acp-command"


def _session() -> Any:
    return SimpleNamespace(
        session_id=_SID, mcp_servers=[], model_override=None, effort_override=None,
    )


@pytest.fixture(autouse=True)
def _settled(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    steps: list[str] = []

    async def settle(manager: Any, session_id: str) -> None:
        steps.append("settle")

    async def require(session_id: str) -> None:
        steps.append("require")

    monkeypatch.setattr(hosted_relaunch, "_settle_unsettled", settle)
    monkeypatch.setattr(hosted_cleanup_pending, "require_settled_async", require)
    monkeypatch.setattr("agent_bridge.session_manager._venue_workspace_cwd", lambda _t: None)
    yield steps
    _UNSETTLED.pop(_SID, None)


async def _relaunch(manager: Any, prepared: PreparedLaunch) -> tuple[RelaunchRound, Any]:
    relaunch = RelaunchRound(manager)
    result = await relaunch_hosted(
        manager, _session(), prepared=prepared, on_acp_event=None,
        permission_callback=None, load_session_id="native-1", relaunch=relaunch,
    )
    return relaunch, result


# ---------------------------------------------------------------------------
# prepare_relaunch: selection and preparation leave the running launch alone
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_local_agent_is_selected_without_command_preparation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr(hosted_relaunch, "prepare_hosted_launch", prepare)
    target = SpawnTarget(type="local")

    prepared = await prepare_relaunch(target, session_id=_SID)

    assert prepared == PreparedLaunch(target)
    assert prepared is not None and prepared.kind == "local"
    prepare.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [
    SpawnTarget(type="ssh", host="far-host"),
    SpawnTarget(type="command", spawn_command=["provider", "exec"], elevated=True),
    SpawnTarget(type="command", spawn_command=["sudo", "-A", "provider"]),
    SpawnTarget(type="command", spawn_command=["provider"], container={"name": "member"}),
], ids=["ssh", "elevated", "elevation-wrapper", "agent-containers"])
async def test_a_target_without_a_local_relaunch_is_left_to_the_caller(
    monkeypatch: pytest.MonkeyPatch, target: SpawnTarget,
) -> None:
    """An elevated command is never prepared: that could restart its relay daemon."""
    prepare = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr(hosted_relaunch, "prepare_hosted_launch", prepare)

    assert await prepare_relaunch(target, session_id=_SID) is None
    prepare.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_local_command_is_prepared_before_any_retirement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare = AsyncMock(return_value=_HOSTED)
    monkeypatch.setattr(hosted_relaunch, "prepare_hosted_launch", prepare)
    target = SpawnTarget(type="command", spawn_command=["provider", "exec"])

    prepared = await prepare_relaunch(target, session_id=_SID)

    assert prepared == PreparedLaunch(target, _HOSTED)
    assert prepared is not None and prepared.kind == "command"
    prepare.assert_awaited_once()
    assert prepare.await_args is not None
    assert prepare.await_args.kwargs["session_id"] == _SID


@pytest.mark.asyncio
async def test_a_client_command_for_another_machine_is_refused_while_preparing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refused before :func:`relaunch_hosted` exists to retire anything."""
    command = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr("agent_bridge.transport.prepare_command_launch", command)
    target = SpawnTarget(type="command", spawn_command=["ssh", "far-host", "copilot", "--acp"])

    with pytest.raises(RuntimeError, match="never runs under a local Session Host"):
        await prepare_relaunch(target, session_id=_SID)
    command.assert_not_awaited()


# ---------------------------------------------------------------------------
# relaunch_hosted: refuse, then retire, then connect
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_local_relaunch_retires_the_indexed_launch_before_connecting(
    _settled: list[str],
) -> None:
    manager: Any = _Manager()
    target = SpawnTarget(type="local")

    relaunch, result = await _relaunch(manager, PreparedLaunch(target))

    assert _settled == ["settle", "require"]
    assert [name for name, _ in manager.calls] == ["retire", "connect-local"]
    assert manager.calls[0][1] == (target, "replaced by a hosted relaunch")
    assert manager.calls[1][1]["load_session_id"] == "native-1"
    assert result == ("client", "acp-local")
    assert relaunch.started == "local"


@pytest.mark.asyncio
async def test_a_command_relaunch_connects_its_prepared_child_under_the_round_custody(
    _settled: list[str],
) -> None:
    manager: Any = _Manager()
    target = SpawnTarget(type="command", spawn_command=["provider", "exec"])

    relaunch, result = await _relaunch(manager, PreparedLaunch(target, _HOSTED))

    assert [name for name, _ in manager.calls] == ["retire", "connect-command"]
    connect = manager.calls[1][1]
    assert connect["hosted"] is _HOSTED
    assert connect["custody"] is relaunch.custody
    assert connect["target"] is target
    assert result == ("client", "acp-command")
    assert relaunch.started == "command"


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["_settle_unsettled", "require_settled_async"])
async def test_a_pending_cleanup_refuses_before_the_launch_is_retired(
    monkeypatch: pytest.MonkeyPatch, step: str,
) -> None:
    async def pending(*_: Any) -> None:
        raise hosted_cleanup_pending.HostedCleanupPendingError()

    owner = hosted_relaunch if step == "_settle_unsettled" else hosted_cleanup_pending
    monkeypatch.setattr(owner, step, pending)
    manager: Any = _Manager()
    relaunch = RelaunchRound(manager)

    with pytest.raises(hosted_cleanup_pending.HostedCleanupPendingError):
        await relaunch_hosted(
            manager, _session(), prepared=PreparedLaunch(SpawnTarget(type="local")),
            on_acp_event=None, permission_callback=None, load_session_id=None, relaunch=relaunch,
        )
    assert manager.calls == []
    assert relaunch.started is None


@pytest.mark.asyncio
async def test_a_failed_connect_leaves_the_round_nothing_to_retire() -> None:
    manager: Any = _Manager(connect_error=RuntimeError("connect failed"))
    relaunch = RelaunchRound(manager)

    with pytest.raises(RuntimeError, match="connect failed"):
        await relaunch_hosted(
            manager, _session(), prepared=PreparedLaunch(SpawnTarget(type="local")),
            on_acp_event=None, permission_callback=None, load_session_id=None, relaunch=relaunch,
        )

    assert relaunch.started is None
    assert await relaunch.retire_owned(manager, _session(), "round failed") is False
    assert [name for name, _ in manager.calls] == ["retire", "connect-local"]


# ---------------------------------------------------------------------------
# RelaunchRound: retire only what this round started
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_round_retires_its_local_launch_through_the_fence() -> None:
    manager: Any = _Manager()
    relaunch = RelaunchRound(manager)
    relaunch.started = "local"

    await relaunch.retire(manager, _session(), "round failed")

    assert manager.calls == [("retire", (None, "round failed"))]
    assert relaunch.started is None
    await relaunch.retire(manager, _session(), "again")
    assert len(manager.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("finishes", "fails"), [(True, False), (False, False), (False, True)],
                         ids=["reaped", "unfinished", "failed"])
async def test_a_command_launch_whose_reap_does_not_finish_stays_unsettled(
    finishes: bool, fails: bool,
) -> None:
    manager: Any = _Manager()
    manager.custody = _Custody(finishes=finishes, fails=fails)
    manager.custody.spawned = object()
    relaunch = RelaunchRound(manager)
    relaunch.started = "command"

    if fails:
        with pytest.raises(OSError, match="reap failed"):
            await relaunch.retire(manager, _session(), "round failed")
    else:
        await relaunch.retire(manager, _session(), "round failed")

    assert manager.custody.reasons == ["round failed"]
    assert manager.calls == []
    assert (_UNSETTLED.get(_SID) is manager.custody) is not finishes


@pytest.mark.asyncio
async def test_a_cancelled_caller_still_finishes_the_round_retirement() -> None:
    gate = asyncio.Event()
    began = asyncio.Event()
    manager: Any = _Manager()
    retired: list[str] = []

    async def retire(session: Any, spawn_target: Any = None, *, reason: str = "") -> None:
        began.set()
        await gate.wait()
        retired.append(reason)

    manager._retire_before_owned_spawn = retire
    relaunch = RelaunchRound(manager)
    relaunch.started = "local"

    task = asyncio.create_task(relaunch.retire_owned(manager, _session(), "cancelled"))
    await began.wait()
    task.cancel()
    await asyncio.sleep(0)
    gate.set()

    assert await task is True
    assert retired == ["cancelled"]
    assert relaunch.started is None
