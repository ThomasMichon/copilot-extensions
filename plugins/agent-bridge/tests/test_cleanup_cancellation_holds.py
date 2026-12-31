"""A cleanup's irreversible step is reached through any cancellation of it.

A failed or cancelled launch's rollback closes sockets and streams before it
kills the launch. A loop shutdown cancels every Task at once -- the waiter
and the cleanup task it runs -- and a ``CancelledError`` landing in one of
those graceful closes must end only that close: the rollback still reaches
its kill and only then re-raises. A cleanup task cancelled before it began
is started again by its (still running) caller, and so is an idempotent stop
cut short; a step that raises ``CancelledError`` itself has failed, and is
neither repeated nor reported as a cancellation. Unpublished forward and
relay supervisors whose graceful stop is cut short are killed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from test_hosted_session_routing import admitted as admitted

from agent_bridge.committed_cleanup import run_held, run_owned, settle_held
from agent_bridge.db import Database
from agent_bridge.hosted_transport_launch import HostedLaunchCustody
from agent_bridge.session_host_launch_custody import UnownedLaunch
from agent_bridge.session_host.spawner import SpawnedHost
from agent_bridge.session_manager import SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget

_CUSTODY = "agent_bridge.session_host_launch_custody"


@pytest.fixture
def manager(tmp_db: Database, tmp_path: Path) -> SessionManager:
    return SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))


def _cancel_every_task(before: set[asyncio.Task[Any]]) -> None:
    """What a loop shutdown does: cancel every pending Task at once."""
    for task in asyncio.all_tasks() - before:
        task.cancel()


class _Blocking:
    """An async step that blocks (until cancelled) the first time it runs."""

    def __init__(self, blocks: bool = True) -> None:
        self.entered = asyncio.Event()
        self.calls = 0
        self.finished = 0
        self._blocks = blocks

    async def __call__(self, *_args: Any) -> bool:
        self.calls += 1
        self.entered.set()
        if self._blocks and self.calls == 1:
            await asyncio.Event().wait()
        self.finished += 1
        return True


class _Launch:
    """A failed local launch whose ``block`` close never returns until cancelled."""

    def __init__(self, block: str) -> None:
        self.closed: list[str] = []
        self.entered = asyncio.Event()
        self._block = block
        self.sock = SimpleNamespace(
            terminate=self._closer("terminate"), close=self._closer("close"),
        )
        self.streams = SimpleNamespace(aclose=self._closer("aclose"))
        self.spawned = SimpleNamespace(
            local_port=1, host_pid=4243, child_pid=4242, boundary="local",
            protocol_version=1, state_file="", nonce="n",
            aclose=self._closer("spawned"),
        )

    def _closer(self, name: str) -> Callable[[], Awaitable[None]]:
        async def close() -> None:
            self.closed.append(name)
            if name == self._block:
                self.entered.set()
                await asyncio.Event().wait()

        return close


def _custody(
    launch: _Launch, manager: SessionManager, result: dict[str, Any] | None,
) -> UnownedLaunch:
    custody = UnownedLaunch(manager, "s1", result)
    custody.spawned, custody.sock, custody.streams = launch.spawned, launch.sock, launch.streams
    return custody


async def _register(
    launch: _Launch, manager: SessionManager, result: dict[str, Any] | None,
) -> None:
    """What the connector does: index the launch, settling it on any exit."""
    custody = _custody(launch, manager, result)
    try:
        await custody.register({})
    except BaseException as exc:
        await custody.roll_back(exc)
        raise


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["register", "build"])
@pytest.mark.parametrize("block", ["terminate", "aclose", "close"])
async def test_a_shutdown_cancelling_the_rollback_and_its_waiter_still_reaps_the_host(
    manager: SessionManager, monkeypatch: pytest.MonkeyPatch, block: str, failure: str,
) -> None:
    """4844618499: shutdown cancels the waiter and its cleanup task together.

    The registration failed -- its index transaction on the writer, or its
    record before any transaction -- so nothing indexed will ever reap this
    Host. The rollback's close is cut short, but it still kills the pinned
    launch, forgets its handles and reports before the cancellation propagates.
    """
    launch = _Launch(block)
    kills: list[Any] = []

    async def reap(spawned: Any) -> tuple[bool, bool]:
        kills.append(spawned)
        return True, False

    def register(*_args: Any) -> Any:
        raise OSError("index unavailable")

    monkeypatch.setattr(f"{_CUSTODY}._reap_unindexed_local_launch", reap)
    if failure == "register":
        monkeypatch.setattr(manager._host_index, "register", register)
    else:
        monkeypatch.setattr(manager, "_host_record", register)
    manager._forwards["s1"] = object()
    manager._relays["s1"] = [object()]
    result: dict[str, Any] = {}

    before = asyncio.all_tasks()
    task = asyncio.ensure_future(_register(launch, manager, result))
    await asyncio.wait_for(launch.entered.wait(), 5)
    _cancel_every_task(before)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)

    assert kills == [launch.spawned], "the unregistered Host was left running"
    assert launch.closed[-1] == "spawned"
    assert "s1" not in manager._forwards and "s1" not in manager._relays
    assert result["host_process_removed"] is True and result["relay_removed"] is True


@pytest.mark.asyncio
async def test_a_cancelled_far_side_stop_runs_again_and_confirms(
    manager: SessionManager,
) -> None:
    """A remote rollback's far-side stop cut short by a shutdown is repeated to its end."""
    launch = _Launch(block="")
    launch.spawned.boundary = "ssh"
    abort = _Blocking()
    spawner = SimpleNamespace(abort_spawned=abort)
    result: dict[str, Any] = {}

    async def rollback() -> None:
        await manager._rollback_failed_host_launch(
            spawner, launch.spawned, launch.sock, launch.streams, "s1", result,
        )

    before = asyncio.all_tasks()
    task = asyncio.ensure_future(run_owned(rollback, "test rollback"))
    await asyncio.wait_for(abort.entered.wait(), 5)
    _cancel_every_task(before)

    assert await asyncio.wait_for(task, 5) is True
    assert abort.calls == 2
    assert result["remote_authority_removed"] is True
    assert launch.closed[-1] == "spawned"


@pytest.mark.asyncio
async def test_a_cleanup_cancelled_before_it_began_is_started_again() -> None:
    """A Task cancelled before its first step runs none of its body.

    Shutdown cancels the cleanup task ``run_owned`` just created along with
    its caller; the caller, still running, starts the cleanup again.
    """
    ran: list[str] = []

    async def cleanup() -> None:
        ran.append("cleanup")

    before = asyncio.all_tasks()
    task = asyncio.ensure_future(run_owned(cleanup, "test cleanup"))
    await asyncio.sleep(0)  # the caller waits on a cleanup task that has not begun
    _cancel_every_task(before)

    assert await asyncio.wait_for(task, 5) is True
    assert ran == ["cleanup"]


@pytest.mark.asyncio
async def test_run_held_repeats_an_idempotent_step_a_shutdown_cut_short() -> None:
    step = _Blocking()
    before = asyncio.all_tasks()
    task = asyncio.ensure_future(run_held(step, "test step"))
    await asyncio.wait_for(step.entered.wait(), 5)
    _cancel_every_task(before)

    assert await asyncio.wait_for(task, 5) == (True, True)
    assert step.calls == 2


@pytest.mark.asyncio
async def test_settle_held_ends_every_stop_when_a_shutdown_cancels_it_and_its_caller() -> None:
    """4854306698: a stop cut short by the shutdown is run again, and the next one still runs."""
    first, second = _Blocking(), _Blocking(blocks=False)
    before = asyncio.all_tasks()
    caller = asyncio.ensure_future(settle_held([first, second], "test stops"))
    await asyncio.wait_for(first.entered.wait(), 5)
    _cancel_every_task(before)  # The caller and the stop task it waits on.

    assert await asyncio.wait_for(caller, 5) is True
    assert (first.calls, first.finished, second.calls, second.finished) == (2, 1, 1, 1)


@pytest.mark.asyncio
async def test_a_stop_raising_cancelled_error_itself_is_a_failure_not_a_cancellation() -> None:
    """No cancellation reached the caller, so none is reported and the stop is not repeated."""
    calls: list[str] = []

    async def raises() -> None:
        calls.append("raises")
        raise asyncio.CancelledError

    after = _Blocking(blocks=False)

    assert await settle_held([raises, after], "test stops") is False
    assert await run_held(raises, "test step") == (None, False)
    assert await run_owned(raises, "test cleanup") is False
    assert calls == ["raises"] * 3
    assert (after.calls, after.finished) == (1, 1)


class _Holder:
    """A relay or forward stop that records whether the bridge still maps it when it ends.

    A blocking holder's first stop waits for ``release`` (or a cancellation).
    """

    def __init__(self, manager: SessionManager, blocks: bool = False) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0
        self.finished = 0
        self.mapped_at_end: list[bool] = []
        self._blocks = blocks
        self._manager = manager

    async def __call__(self, *_args: Any) -> None:
        self.calls += 1
        self.entered.set()
        if self._blocks and self.calls == 1:
            await self.release.wait()
        self.finished += 1
        self.mapped_at_end.append(
            "s1" in self._manager._forwards and "s1" in self._manager._relays,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", ["caller", "shutdown"])
async def test_a_cancelled_v2_rollback_stops_every_relay_and_the_forward_before_forgetting_them(
    manager: SessionManager, cancel: str,
) -> None:
    """4854306767: a cancellation in the first relay's stop skips no later stop or the pops."""
    from agent_bridge import hosted_transport_prepare

    first, second, forward = _Holder(manager, blocks=True), _Holder(manager), _Holder(manager)
    relays = [SimpleNamespace(stop=first), SimpleNamespace(stop=second)]
    spawned = SpawnedHost(
        local_port=1, host_pid=0, child_pid=0, protocol_version=2, boundary="container",
        forward=SimpleNamespace(cancel=forward), relay=relays, v2=object(),
    )
    manager._forwards["s1"], manager._relays["s1"] = spawned.forward, relays
    custody = UnownedLaunch(manager, "s1", None)
    custody.spawner, custody.spawned = object(), spawned

    before = asyncio.all_tasks()
    task = asyncio.ensure_future(custody.roll_back(RuntimeError("ACP start failed")))
    await asyncio.wait_for(first.entered.wait(), 5)
    if cancel == "caller":
        task.cancel()  # The relay's stop is not cut short; it ends on its own.
        await asyncio.sleep(0)
        first.release.set()
    else:
        _cancel_every_task(before)  # The stop is cut short and started again.
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)

    assert [h.finished for h in (first, second, forward)] == [1, 1, 1]
    assert first.mapped_at_end + second.mapped_at_end + forward.mapped_at_end == [True] * 3
    assert "s1" not in manager._forwards and "s1" not in manager._relays
    assert custody.reaped == {"journaled": True}
    assert "s1" not in hosted_transport_prepare._UNSETTLED


@pytest.mark.asyncio
async def test_a_cancelled_abandon_still_closes_everything_and_forgets_the_handles(
    manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Abandoning a registered launch: a cut-short close skips neither the next nor the pops."""
    launch = _Launch(block="aclose")
    reaped = AsyncMock()
    monkeypatch.setattr(manager, "_reap_launch", reaped)
    manager._forwards["s1"] = object()
    manager._relays["s1"] = [object()]

    before = asyncio.all_tasks()
    custody = _custody(launch, manager, None)
    custody.record = object()
    task = asyncio.ensure_future(custody.roll_back(RuntimeError("abandoned")))
    await asyncio.wait_for(launch.entered.wait(), 5)
    _cancel_every_task(before)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)

    reaped.assert_awaited_once()
    assert launch.closed == ["aclose", "close", "spawned"]
    assert "s1" not in manager._forwards and "s1" not in manager._relays


def _blocking_client() -> tuple[MagicMock, asyncio.Event]:
    entered = asyncio.Event()

    async def shutdown() -> None:
        entered.set()
        await asyncio.Event().wait()

    client = MagicMock(is_running=True, pid=4242, acp_session_id="acp-1")
    client.shutdown = shutdown
    client.stderr_tail = MagicMock(return_value="")
    return client, entered


@pytest.mark.usefixtures("admitted")
@pytest.mark.asyncio
@pytest.mark.parametrize("cut", ["shutdown", "reap"])
async def test_a_cancelled_shutdown_of_a_failed_hosted_start_still_reaps_the_host(
    session_manager: SessionManager, monkeypatch: pytest.MonkeyPatch, cut: str,
) -> None:
    """A loop shutdown landing in the client's shutdown or the reap still fails it reaped."""
    client, entered = _blocking_client()
    if cut == "reap":
        client.shutdown = AsyncMock()
    reaped: list[str] = []

    async def connect(_self: Any, _session: Any, *, custody: Any, **_kw: Any) -> Any:
        custody.spawned = SimpleNamespace(host_pid=4243, child_pid=4242, boundary="local")
        return client, "acp-1"

    async def reap(self: HostedLaunchCustody, _manager: Any, session_id: str, _why: str) -> Any:
        reaped.append(session_id)
        self.reaped = {"pid": 4242, "reaped": True}
        if cut == "reap":  # the real reap holds its worker, then re-raises
            entered.set()
            await asyncio.Event().wait()
        return self.reaped

    def failing(*_args: Any) -> None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(SessionManager, "_connect_owned_host", connect)
    monkeypatch.setattr(HostedLaunchCustody, "reap", reap)
    monkeypatch.setattr(session_manager._db, "update_session_acp_id", failing)

    before = asyncio.all_tasks()
    task = asyncio.ensure_future(session_manager.start_session(
        SpawnTarget(type="command", spawn_command=["provider"]), agent_name="a",
    ))
    await asyncio.wait_for(entered.wait(), 5)
    _cancel_every_task(before)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)

    assert len(reaped) == 1, "the failed launch's Host was left running"
    session = session_manager._sessions[reaped[0]]
    assert session.client is None and session.status is SessionStatus.FAILED
    assert session.event_log is not None
    events = session.event_log.get_events()
    cleanups = [e.data for e in events if e.event == "failed_launch_cleanup"]
    assert cleanups == [{"pid": 4242, "reaped": True}]


class _AgentProcess:
    pid = 4242

    def __init__(self) -> None:
        self.proc = MagicMock(pid=4242, returncode=None)

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None

    async def kill(self) -> None:
        self.proc.returncode = -9


@pytest.mark.usefixtures("admitted")
@pytest.mark.asyncio
async def test_a_cancelled_shutdown_of_a_failed_process_owned_start_still_kills_it(
    session_manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, entered = _blocking_client()
    agent_proc = _AgentProcess()
    monkeypatch.setattr("agent_bridge.session_manager.spawn", AsyncMock(return_value=agent_proc))
    monkeypatch.setattr("agent_bridge.session_manager.AcpClient", lambda **_kw: client)
    monkeypatch.setattr(
        "agent_bridge.session_start.start_client", AsyncMock(side_effect=RuntimeError("boom")),
    )

    before = asyncio.all_tasks()
    task = asyncio.ensure_future(session_manager.start_session(
        SpawnTarget(type="ssh", host="mesh-host"), agent_name="a",
    ))
    await asyncio.wait_for(entered.wait(), 5)
    _cancel_every_task(before)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)

    assert agent_proc.proc.returncode == -9, "the failed process-owned launch was left running"
    session = next(iter(session_manager._sessions.values()))
    assert session.event_log is not None
    cleanup = [
        e.data for e in session.event_log.get_events() if e.event == "failed_launch_cleanup"
    ]
    assert cleanup == [{"pid": 4242, "reaped": True}]


class _Supervisor:
    """A forward or relay whose graceful stop blocks until cancelled."""

    def __init__(self, start_blocks: bool) -> None:
        self.started = asyncio.Event()
        self.stopping = asyncio.Event()
        self._start_blocks = start_blocks
        self.killed = False
        self._proc = SimpleNamespace(returncode=None, kill=self._kill)

    def _kill(self) -> None:
        self.killed = True

    def stop_nowait(self) -> None:
        self.killed = True

    async def _start(self) -> int:
        self.started.set()
        if self._start_blocks:
            await asyncio.Event().wait()
        return 4300

    async def _stop(self) -> None:
        self.stopping.set()
        await asyncio.Event().wait()

    establish = start = _start
    cancel = stop = _stop


async def _cancel_twice(
    task: asyncio.Future[Any], started: asyncio.Event, stopping: asyncio.Event,
) -> None:
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    await asyncio.wait_for(stopping.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
async def test_an_unpublished_forward_whose_stop_is_cut_short_is_killed(
    session_manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fwd = _Supervisor(start_blocks=True)
    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.forward_from_endpoint", lambda _e: fwd,
    )
    record = SimpleNamespace(
        session_id="s1", boundary="codespace", endpoint={"kind": "codespace"}, port=0,
    )

    task = asyncio.ensure_future(session_manager._ensure_forward(record))
    await _cancel_twice(task, fwd.started, fwd.stopping)

    assert fwd.killed, "the unpublished forward was abandoned"
    assert "s1" not in session_manager._forwards


@pytest.mark.asyncio
async def test_unpublished_relays_whose_stop_is_cut_short_are_killed(
    session_manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    prior, blocked = _Supervisor(start_blocks=False), _Supervisor(start_blocks=True)
    endpoints = "agent_bridge.session_host.endpoints"
    monkeypatch.setattr(
        f"{endpoints}.relay_forwards_from_endpoint", lambda *_a, **_k: [prior, blocked],
    )
    monkeypatch.setattr(f"{endpoints}.relay_ports_from_reverse_forwards", lambda _f: [4100, 4101])
    monkeypatch.setattr(f"{endpoints}.endpoint_serving_probe_factory", lambda *_a, **_k: None)

    task = asyncio.ensure_future(
        session_manager._replace_relays_from_endpoint("s1", {"kind": "codespace"}),
    )
    await _cancel_twice(task, blocked.started, blocked.stopping)

    assert blocked.killed and prior.killed, "an unpublished relay supervisor was abandoned"
    assert "s1" not in session_manager._relays
