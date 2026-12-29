"""A relaunch under a local Session Host decides before it retires anything.

:mod:`agent_bridge.hosted_relaunch` is not wired into resume, recreate or
resync yet; these tests pin its contract: selection and preparation leave the
session's launch in place, a pending cleanup refuses before the retirement,
the retirement precedes the connect, and a round retires only a launch it
started -- the one it registered, never a replacement another writer indexed --
keeping a retirement that did not finish unsettled until one does.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_bridge import hosted_cleanup_pending, hosted_relaunch, hosted_transport_prepare
from agent_bridge.hosted_relaunch import (
    PreparedLaunch,
    RelaunchRound,
    prepare_relaunch,
    relaunch_hosted,
)
from agent_bridge.hosted_transport_prepare import _UNSETTLED, HostedLaunch
from agent_bridge.session_host_launch_fence import LaunchFencePendingError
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
    def __init__(
        self, *, connect_error: BaseException | None = None, registers: bool = True,
    ) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.custody = _Custody()
        self._connect_error = connect_error
        self._registers = registers
        self.record = SimpleNamespace(session_id=_SID, boundary="local", nonce="round")
        self.reap_error: BaseException | None = None
        self._sessions: dict[str, Any] = {}

    def _hosted_launch_custody(self) -> _Custody:
        return self.custody

    async def _retire_before_owned_spawn(
        self, session: Any, spawn_target: Any = None, *, reason: str = "",
    ) -> None:
        self.calls.append(("retire", (spawn_target, reason)))

    async def _await_hosted_reap(self, session_id: str, own_lock: Any) -> None:
        pass

    async def _reap_launch(self, rec: Any, reason: str) -> None:
        self.calls.append(("reap", (rec, reason)))
        if self.reap_error is not None:
            raise self.reap_error

    async def _connect_via_session_host(self, target: Any, **kwargs: Any) -> tuple[str, str]:
        self.calls.append(("connect-local", kwargs))
        if self._registers:  # The launch is indexed before its connect can fail.
            kwargs["on_registered"](self.record)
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

    monkeypatch.setattr(hosted_relaunch, "settle_local_launch_for_admission", settle)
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
    assert manager.calls[1][1]["on_registered"] == relaunch._registered
    assert result == ("client", "acp-local")
    assert relaunch.started == "local"
    assert relaunch.local is not None and relaunch.local.record is manager.record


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
@pytest.mark.parametrize("step", ["settle_local_launch_for_admission", "require_settled_async"])
async def test_a_pending_cleanup_refuses_before_the_launch_is_retired(
    monkeypatch: pytest.MonkeyPatch, step: str,
) -> None:
    async def pending(*_: Any) -> None:
        raise hosted_cleanup_pending.HostedCleanupPendingError()

    owner = hosted_relaunch if step == "settle_local_launch_for_admission" else hosted_cleanup_pending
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
    manager: Any = _Manager(connect_error=RuntimeError("connect failed"), registers=False)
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
async def test_a_connect_failing_after_registration_retires_that_launch() -> None:
    """4851579100: the launch indexed for this round, not whatever is indexed later."""
    manager: Any = _Manager(connect_error=RuntimeError("connect failed"))
    relaunch = RelaunchRound(manager)

    with pytest.raises(RuntimeError, match="connect failed"):
        await relaunch_hosted(
            manager, _session(), prepared=PreparedLaunch(SpawnTarget(type="local")),
            on_acp_event=None, permission_callback=None, load_session_id=None, relaunch=relaunch,
        )
    assert relaunch.started == "local"

    assert await relaunch.retire_owned(manager, _session(), "round failed") is False
    assert manager.calls[-1] == ("reap", (manager.record, "round failed"))
    assert [name for name, _ in manager.calls] == ["retire", "connect-local", "reap"]
    assert relaunch.started is None and _SID not in _UNSETTLED


@pytest.mark.asyncio
async def test_a_round_retires_its_local_launch_through_the_fence() -> None:
    manager: Any = _Manager()
    relaunch = RelaunchRound(manager)
    record = SimpleNamespace(session_id=_SID, boundary="local")
    relaunch._registered(record)

    await relaunch.retire(manager, _session(), "round failed")

    assert manager.calls == [("reap", (record, "round failed"))]
    assert relaunch.started is None
    await relaunch.retire(manager, _session(), "again")
    assert len(manager.calls) == 1
    assert _SID not in _UNSETTLED


@pytest.mark.asyncio
async def test_a_round_without_an_index_has_no_local_launch_to_retire() -> None:
    manager: Any = _Manager()
    relaunch = RelaunchRound(manager)
    relaunch._registered(None)

    await relaunch.retire(manager, _session(), "round failed")

    assert manager.calls == []
    assert relaunch.started is None and _SID not in _UNSETTLED


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["superseded", "retiring"])
async def test_a_launch_no_longer_indexed_as_the_rounds_is_left_to_its_owner(
    reason: str,
) -> None:
    """4851579100: the fence refuses a replacement; the round owes nothing more."""
    manager: Any = _Manager()
    manager.reap_error = LaunchFencePendingError(_SID, reason)
    relaunch = RelaunchRound(manager)
    relaunch._registered(manager.record)

    await relaunch.retire(manager, _session(), "round failed")

    assert relaunch.local is not None and relaunch.local.reaped == {
        "retired": False, "superseded": reason,
    }
    assert _SID not in _UNSETTLED


@pytest.mark.asyncio
async def test_a_signalled_stop_stays_owed_until_its_exit_is_confirmed() -> None:
    """4853085658: a committed ``retiring`` marker alone does not refuse a launch.

    The round's retirement stays unsettled, so every later launch of the
    session retries it and is refused until the processes are seen gone.
    """
    manager: Any = _Manager()
    manager.reap_error = LaunchFencePendingError(_SID, "exit", signalled=True)
    relaunch = RelaunchRound(manager)
    relaunch._registered(manager.record)

    with pytest.raises(LaunchFencePendingError):
        await relaunch.retire(manager, _session(), "round failed")
    assert relaunch.local is not None and relaunch.local.reaped is None
    assert _UNSETTLED[_SID] is relaunch.local

    for _ in range(2):  # Each retry re-signals; the exit is still unseen.
        with pytest.raises(hosted_cleanup_pending.HostedCleanupPendingError):
            await hosted_transport_prepare._settle_unsettled(manager, _SID)
        assert _UNSETTLED[_SID] is relaunch.local
    manager.reap_error = None
    await hosted_transport_prepare._settle_unsettled(manager, _SID)
    assert relaunch.local.reaped == {"retired": True}
    assert _SID not in _UNSETTLED
    assert [args[0] for name, args in manager.calls if name == "reap"] == [manager.record] * 4


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    LaunchFencePendingError(_SID, "lock"),
    LaunchFencePendingError(_SID, "read"),
    LaunchFencePendingError(_SID, "flush"),
    OSError("index unavailable"),
], ids=["lock", "read", "flush", "os-error"])
async def test_a_local_retirement_failing_before_its_marker_stays_unsettled(
    error: BaseException,
) -> None:
    """4851579173: nothing durable owns the stop yet, so the session still owes it."""
    manager: Any = _Manager()
    manager.reap_error = error
    relaunch = RelaunchRound(manager)
    relaunch._registered(manager.record)

    with pytest.raises(type(error)):
        await relaunch.retire(manager, _session(), "round failed")
    assert relaunch.started is None
    assert _UNSETTLED[_SID] is relaunch.local

    # The next launch of the session settles it first, refusing while it cannot.
    with pytest.raises(hosted_cleanup_pending.HostedCleanupPendingError):
        await hosted_transport_prepare._settle_unsettled(manager, _SID)
    assert _UNSETTLED[_SID] is relaunch.local
    manager.reap_error = None
    await hosted_transport_prepare._settle_unsettled(manager, _SID)
    assert _SID not in _UNSETTLED
    assert [args[0] for name, args in manager.calls if name == "reap"] == [manager.record] * 3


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

    async def reap(rec: Any, reason: str) -> None:
        began.set()
        await gate.wait()
        retired.append(reason)

    manager._reap_launch = reap
    relaunch = RelaunchRound(manager)
    relaunch._registered(manager.record)

    task = asyncio.create_task(relaunch.retire_owned(manager, _session(), "cancelled"))
    await began.wait()
    task.cancel()
    await asyncio.sleep(0)
    gate.set()

    assert await task is True
    assert retired == ["cancelled"]
    assert relaunch.started is None and _SID not in _UNSETTLED
