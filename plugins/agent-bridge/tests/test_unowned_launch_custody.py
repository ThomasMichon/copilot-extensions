"""A Session Host launch no owner holds but its caller is never left running unindexed.

A local start, resume or relaunch spawns its Host without a launch owner, so
an :class:`~agent_bridge.session_host_launch_custody.UnownedLaunch` holds it
from before the spawn. Every exit of the connection settles that launch:

* indexed -- the caller receives it, or a failure after registration reaps
  it through the committed record;
* reaped -- an unindexed launch is stopped and seen to exit;
* retained -- an unindexed launch whose stop is not confirmed raises the
  pending-cleanup classification at top level (a cancellation stays one); a
  local launch stays in the session's unsettled launches, so the next launch
  retries the stop first and is refused while it cannot finish.

A local spawn starts the Host in a worker thread no cancellation can stop --
of the caller or of the launching task itself -- so the custody still
receives the Host it started.

A far-side v2 launch is journaled: its journal holds it ``live``, so a failed
or cancelled start closes only this bridge's holders, never stops or retires
it, and never retains it among the unsettled launches.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_remote_driver.session_host.client import SessionHostClient

from agent_bridge import hosted_transport_prepare, session_host_launch_custody
from agent_bridge.connect import ConnectError, ConnectTracker
from agent_bridge.db import Database
from agent_bridge.hosted_cleanup_pending import HostedCleanupPendingError
from agent_bridge.hosted_relaunch import LocalRetirement
from agent_bridge.session_host.host_record import HostRecord
from agent_bridge.session_host.local_spawner import LocalSpawner
from agent_bridge.session_host.spawner import RemoteSpawnCleanupPendingError
from agent_bridge.session_host_launch_fence import LaunchFencePendingError
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget

_SID = "new"
_REAL_REAP = session_host_launch_custody._reap_unindexed_local_launch


class _Harness:
    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, boundary: str = "local",
    ) -> None:
        self.monkeypatch = monkeypatch
        self.db = Database(tmp_path / "sessions.db")
        self.manager = SessionManager(self.db, session_host_state_dir=str(tmp_path / "hosts"))
        remote = boundary != "local"
        self.spawned = SimpleNamespace(
            nonce="launch", local_port=1, host_pid=10, child_pid=11, boundary=boundary,
            protocol_version=1, state_file="",
            forward=object() if remote else None, relay=[object()] if remote else None,
            aclose=AsyncMock(),
        )
        self.spawner: Any = SimpleNamespace(
            boundary=boundary, spawn=AsyncMock(return_value=self.spawned),
            abort_spawned=AsyncMock(return_value=True),
        )
        self.sock = SimpleNamespace(
            attach=AsyncMock(return_value=SimpleNamespace(preference_receipt=None)),
            terminate=AsyncMock(), close=AsyncMock(),
        )
        self.streams = SimpleNamespace(
            aclose=AsyncMock(), reader=object(), writer=object(),
            on_transport_lost=None, on_child_exit=None, child_exit_code=None,
        )
        self.client = MagicMock()
        self.client.start_streams = AsyncMock()
        self.client.new_session = AsyncMock(return_value="acp-1")
        self.connect = AsyncMock(return_value=self.sock)
        self.open_streams = AsyncMock(return_value=self.streams)
        self.reap = AsyncMock(return_value=(True, False))
        # The real reap never confirms a launch without creation pins.
        self.pinned = True

        async def reap(spawned: Any) -> tuple[bool, bool]:
            gone, interrupted = await self.reap(spawned)
            return gone and self.pinned, interrupted

        self.result: dict[str, Any] = {}
        monkeypatch.setattr(SessionHostClient, "connect", self.connect)
        monkeypatch.setattr(
            "agent_bridge.session_host.acp_adapter.open_acp_streams", self.open_streams,
        )
        monkeypatch.setattr(
            "agent_bridge.session_manager.AcpClient", MagicMock(return_value=self.client),
        )
        monkeypatch.setattr(
            "agent_bridge.session_host_launch_custody._reap_unindexed_local_launch", reap,
        )

    async def connect_session(self, **options: Any) -> Any:
        return await self.manager._connect_via_session_host(
            SpawnTarget(type="command", cwd="/workspace"),
            tracker=ConnectTracker(lambda *_a: None, session_id=_SID), session_id=_SID,
            on_acp_event=lambda *_a: None, permission_callback=None, spawner=self.spawner,
            remote_child_argv=["agent", "--acp"], remote_cwd="/workspace",
            parity_fault_result=self.result, **options,
        )

    def gate(self, attribute: Any, value: Any) -> tuple[asyncio.Event, asyncio.Event]:
        """Make ``attribute`` (an AsyncMock) wait for a gate before ``value``."""
        began, opened = asyncio.Event(), asyncio.Event()

        async def gated(*_a: Any, **_kw: Any) -> Any:
            began.set()
            await opened.wait()
            if isinstance(value, BaseException):
                raise value
            return value

        attribute.side_effect = gated
        return began, opened

    def gate_local_launch(
        self, outcome: BaseException | None = None,
    ) -> tuple[threading.Event, threading.Event]:
        """Spawn through a real :class:`LocalSpawner` whose worker waits for a gate."""
        from agent_bridge.session_host import spawner

        started, release = threading.Event(), threading.Event()
        handle = SimpleNamespace(
            port=1, host_pid=10, child_pid=11, protocol_version=1, state_file="", proc=None,
        )

        def gated_launch(*_args: Any, **_kwargs: Any) -> Any:
            started.set()
            assert release.wait(10), "the test never released the launch"
            if outcome is not None:
                raise outcome
            return handle

        self.monkeypatch.setattr(spawner, "launch_session_host", gated_launch)
        self.spawner = LocalSpawner()
        return started, release


@pytest.fixture
def harness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, permitted_provider_hosting: Any,
) -> Any:
    world = _Harness(monkeypatch, tmp_path)
    yield world
    world.db.close()


def _assert_pending_connect_error(raised: BaseException, cause: type[BaseException]) -> None:
    """The pending classification is the top-level type a claim or lock owner checks."""
    assert isinstance(raised, RemoteSpawnCleanupPendingError)
    assert isinstance(raised, ConnectError)
    staged = raised.__cause__
    assert isinstance(staged, ConnectError) or isinstance(staged, RemoteSpawnCleanupPendingError)
    root: BaseException | None = staged
    while root is not None and not isinstance(root, cause):
        root = root.__cause__
    assert isinstance(root, cause)


async def _cancel_while_held(
    task: asyncio.Task[Any], started: threading.Event, how: str,
) -> None:
    """Cancel ``task`` (or every task but the test's) while its spawn's worker is gated."""
    before = {asyncio.current_task()}
    assert await asyncio.to_thread(started.wait, 10)
    for _ in range(3):
        if how == "every task":
            for pending in asyncio.all_tasks() - before:
                pending.cancel()
        else:
            task.cancel()
        await asyncio.sleep(0)
    assert not task.done()  # The spawn's Host is not dropped with the caller.


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["connect", "attach", "streams"])
async def test_a_failed_connection_setup_reaps_the_unindexed_local_host(
    harness: _Harness, stage: str,
) -> None:
    """4851579143: a setup failure no longer strands the Host it spawned."""
    failing = {
        "connect": harness.connect, "attach": harness.sock.attach,
        "streams": harness.open_streams,
    }[stage]
    failing.side_effect = OSError(f"{stage} failed")

    with pytest.raises(ConnectError) as raised:
        await harness.connect_session()

    assert not isinstance(raised.value, RemoteSpawnCleanupPendingError)
    assert isinstance(raised.value.__cause__, OSError)
    harness.reap.assert_awaited_once_with(harness.spawned)
    harness.spawned.aclose.assert_awaited_once()
    connected = stage != "connect"
    assert harness.sock.terminate.await_count == int(connected)
    assert harness.sock.close.await_count == int(connected)
    harness.streams.aclose.assert_not_awaited()
    assert harness.result["host_process_removed"] is True
    assert harness.manager._host_index.get(_SID) is None
    assert _SID not in hosted_transport_prepare._UNSETTLED


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["kill unconfirmed", "unpinned"])
async def test_an_inconclusive_setup_rollback_is_retained_with_its_classification(
    harness: _Harness, why: str,
) -> None:
    """4851907055/4851907091: pending at top level, and a retryable holder kept."""
    harness.connect.side_effect = OSError("connect failed")
    if why == "unpinned":
        harness.pinned = False
    else:
        harness.reap.return_value = (False, False)

    with pytest.raises(ConnectError) as raised:
        await harness.connect_session()

    _assert_pending_connect_error(raised.value, OSError)
    assert harness.result["host_process_removed"] is False
    assert hosted_transport_prepare._UNSETTLED[_SID].spawned is harness.spawned


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [True, False])
async def test_a_failed_local_acp_start_reaps_or_retains_the_launch(
    harness: _Harness, confirmed: bool,
) -> None:
    harness.reap.return_value = (confirmed, False)
    harness.client.start_streams.side_effect = OSError("handshake failed")

    with pytest.raises(ConnectError) as raised:
        await harness.connect_session()

    harness.reap.assert_awaited_once_with(harness.spawned)
    harness.sock.terminate.assert_awaited_once()
    harness.streams.aclose.assert_awaited_once()
    assert harness.manager._host_index.get(_SID) is None
    if confirmed:
        assert not isinstance(raised.value, RemoteSpawnCleanupPendingError)
        assert _SID not in hosted_transport_prepare._UNSETTLED
    else:
        _assert_pending_connect_error(raised.value, OSError)
        assert hosted_transport_prepare._UNSETTLED[_SID].spawned is harness.spawned


@pytest.mark.asyncio
async def test_the_next_launch_waits_for_a_retained_launch_to_be_reaped(
    harness: _Harness,
) -> None:
    """4851907091: no launch spawns beside a Host whose stop is unconfirmed."""
    harness.connect.side_effect = OSError("connect failed")
    harness.reap.return_value = (False, False)
    with pytest.raises(RemoteSpawnCleanupPendingError):
        await harness.connect_session()

    with pytest.raises(HostedCleanupPendingError):
        await harness.connect_session()
    assert harness.spawner.spawn.await_count == 1
    assert harness.reap.await_count == 1  # Admission never retries the stop.

    harness.reap.return_value = (True, False)
    await hosted_transport_prepare.settle_local_launch_for_session_end(harness.manager, _SID, exact=False)
    with pytest.raises(ConnectError) as raised:
        await harness.connect_session()

    assert not isinstance(raised.value, RemoteSpawnCleanupPendingError)
    assert harness.spawner.spawn.await_count == 2
    assert _SID not in hosted_transport_prepare._UNSETTLED


@pytest.mark.asyncio
async def test_a_retained_unpinned_launch_stays_refused(harness: _Harness) -> None:
    """With no pin and no TERMINATE sent, no retry can confirm the stop."""
    harness.connect.side_effect = OSError("connect failed")
    harness.pinned = False
    with pytest.raises(RemoteSpawnCleanupPendingError):
        await harness.connect_session()

    for _ in range(2):
        with pytest.raises(HostedCleanupPendingError):
            await harness.connect_session()
    assert harness.spawner.spawn.await_count == 1
    assert _SID in hosted_transport_prepare._UNSETTLED


@pytest.mark.asyncio
async def test_an_unpinned_host_whose_terminate_failed_is_retained(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4852924353: an opened socket and a failed TERMINATE confirm nothing."""
    monkeypatch.setattr(
        session_host_launch_custody, "_reap_unindexed_local_launch", _REAL_REAP,
    )
    harness.sock.attach.side_effect = OSError("attach failed")
    harness.sock.terminate.side_effect = OSError("terminate failed")

    with pytest.raises(ConnectError) as raised:
        await harness.connect_session()

    _assert_pending_connect_error(raised.value, OSError)
    harness.sock.terminate.assert_awaited_once()
    assert harness.result["host_process_removed"] is False
    assert hosted_transport_prepare._UNSETTLED[_SID].spawned is harness.spawned
    with pytest.raises(HostedCleanupPendingError):
        await harness.connect_session()
    assert harness.spawner.spawn.await_count == 1


@pytest.mark.asyncio
async def test_a_hosted_launch_is_retained_through_its_own_custody(harness: _Harness) -> None:
    """The next launch retries the hosted custody's reap, which keeps its durable intent."""
    from agent_bridge.hosted_transport_launch import HostedLaunchCustody

    custody = HostedLaunchCustody()

    async def spawn(*_a: Any, **_kw: Any) -> Any:
        custody.spawned = cast(Any, harness.spawned)
        return harness.spawned

    reaps = [None, {"reaped": True}]

    async def reap(*_a: Any) -> Any:
        custody.reaped = reaps.pop(0)
        return custody.reaped

    custody.spawn = spawn  # type: ignore[method-assign]
    custody.reap = reap  # type: ignore[method-assign, assignment]
    harness.spawner = custody
    harness.connect.side_effect = OSError("connect failed")
    with pytest.raises(RemoteSpawnCleanupPendingError):
        await harness.connect_session()
    assert hosted_transport_prepare._UNSETTLED[_SID] is custody
    harness.reap.assert_not_awaited()  # Never the unpinned-launch kill.

    await hosted_transport_prepare._settle_unsettled(harness.manager, _SID)
    assert _SID not in hosted_transport_prepare._UNSETTLED


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["task", "every task"])
async def test_a_cancelled_local_spawn_is_held_until_its_host_can_be_reaped(
    harness: _Harness, how: str,
) -> None:
    """4851907118: a cancel of the launching task itself still reaps the worker's Host."""
    started, release = harness.gate_local_launch()
    task = asyncio.ensure_future(harness.connect_session())
    await _cancel_while_held(task, started, how)
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    harness.reap.assert_awaited_once()
    assert harness.reap.await_args is not None
    assert harness.reap.await_args.args[0].host_pid == 10
    harness.connect.assert_not_awaited()
    assert _SID not in hosted_transport_prepare._UNSETTLED


@pytest.mark.asyncio
async def test_a_cancelled_local_spawn_whose_reap_is_unconfirmed_is_retained(
    harness: _Harness,
) -> None:
    harness.reap.return_value = (False, False)
    started, release = harness.gate_local_launch()
    task = asyncio.ensure_future(harness.connect_session())
    await _cancel_while_held(task, started, "every task")
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert hosted_transport_prepare._UNSETTLED[_SID].spawned.host_pid == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled_after_settlement", [False, True])
async def test_end_keeps_the_worktree_owner_of_an_unsettled_cancelled_launch(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, cancelled_after_settlement: bool,
) -> None:
    now = time.time()
    worktree = "fixture-worktree"
    target = SpawnTarget(type="local", worktree_id=worktree)
    session = Session(_SID, "fixture", target)
    harness.manager._sessions[_SID] = session
    harness.db.create_session(
        _SID, "fixture", None, None, "local", "starting", now,
    )
    assert harness.db.reserve_worktree_ownership(worktree, _SID, now=now)
    monkeypatch.setattr("agent_bridge.session_manager._cleanup_worktree", AsyncMock())

    harness.reap.return_value = (False, False)
    began, _opened = harness.gate(harness.connect, harness.sock)
    task = asyncio.create_task(harness.connect_session())
    await began.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    session.status = SessionStatus.FAILED
    harness.db.update_session_status(_SID, "failed", now)
    assert harness.manager._host_index.get(_SID) is None

    with pytest.raises(RuntimeError, match="retained session and ownership"):
        await harness.manager.end_session(_SID)
    assert harness.manager._sessions[_SID] is session
    assert harness.db.get_session(_SID) is not None
    assert harness.db.get_worktree_ownership(worktree) is not None
    assert _SID in hosted_transport_prepare._UNSETTLED

    harness.reap.return_value = (True, cancelled_after_settlement)
    if cancelled_after_settlement:
        from agent_bridge.managed_exact_end import end_exact

        session.acp_session_id = "fixture-native"
        harness.db.update_session_acp_id(_SID, session.acp_session_id)
        with pytest.raises(asyncio.CancelledError):
            await harness.manager.end_session(_SID)
        assert harness.db.get_worktree_ownership(worktree) is not None
        before = harness.reap.await_count
        await end_exact(harness.manager, _SID, session.acp_session_id)
        assert harness.reap.await_count == before
    else:
        await harness.manager.end_session(_SID)
    assert _SID not in harness.manager._sessions
    assert harness.db.get_worktree_ownership(worktree) is None
    assert _SID not in hosted_transport_prepare._UNSETTLED


@pytest.mark.asyncio
async def test_a_spawn_failing_under_a_cancelled_caller_has_nothing_to_reap(
    harness: _Harness,
) -> None:
    started, release = harness.gate_local_launch(OSError("spawn failed"))
    task = asyncio.ensure_future(harness.connect_session())
    await _cancel_while_held(task, started, "task")
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    harness.reap.assert_not_awaited()
    harness.connect.assert_not_awaited()
    assert _SID not in hosted_transport_prepare._UNSETTLED


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [True, False])
async def test_a_cancelled_connect_reaps_or_retains_the_unindexed_local_host(
    harness: _Harness, confirmed: bool,
) -> None:
    harness.reap.return_value = (confirmed, False)
    began, _opened = harness.gate(harness.connect, harness.sock)
    task = asyncio.create_task(harness.connect_session())
    await began.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    harness.reap.assert_awaited_once_with(harness.spawned)
    harness.spawned.aclose.assert_awaited_once()
    assert harness.manager._host_index.get(_SID) is None
    assert (_SID in hosted_transport_prepare._UNSETTLED) is not confirmed


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [True, False])
async def test_a_failed_registration_reaps_or_retains_the_launch(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, confirmed: bool,
) -> None:
    """The index refused the record: the launch is still unindexed."""
    harness.reap.return_value = (confirmed, False)

    def refuse(_record: Any) -> None:
        raise RuntimeError("index refused")

    monkeypatch.setattr(harness.manager._host_index, "register", refuse)

    with pytest.raises(Exception) as raised:
        await harness.connect_session()

    harness.reap.assert_awaited_once_with(harness.spawned)
    harness.sock.terminate.assert_awaited_once()
    harness.streams.aclose.assert_awaited_once()
    if confirmed:
        assert str(raised.value) == "index refused"
        assert _SID not in hosted_transport_prepare._UNSETTLED
    else:
        assert isinstance(raised.value, RemoteSpawnCleanupPendingError)
        assert str(raised.value.__cause__) == "index refused"
        assert _SID in hosted_transport_prepare._UNSETTLED


@pytest.mark.asyncio
async def test_a_failure_after_registration_reaps_through_the_committed_record(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    reap_launch = AsyncMock()
    monkeypatch.setattr(harness.manager, "_reap_launch", reap_launch)

    def fail(_record: Any) -> None:
        raise RuntimeError("caller bookkeeping failed")

    with pytest.raises(RuntimeError, match="caller bookkeeping failed"):
        await harness.connect_session(on_registered=fail)

    assert reap_launch.await_args is not None
    record = reap_launch.await_args.args[0]
    assert record.host_pid == 10 and record is harness.manager._host_index.get(_SID)
    harness.reap.assert_not_awaited()
    harness.streams.aclose.assert_awaited_once()
    harness.sock.close.assert_awaited_once()
    harness.spawned.aclose.assert_awaited_once()
    assert _SID not in hosted_transport_prepare._UNSETTLED


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["cancelled", "failed"])
@pytest.mark.parametrize("reap_error", [
    RuntimeError("index flush failed"),
    LaunchFencePendingError(_SID, "exit", signalled=True),
], ids=["before-marker", "signalled"])
async def test_a_reap_without_a_confirmed_stop_is_retained_on_the_record(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, how: str, reap_error: BaseException,
) -> None:
    """4852679310, 4853085658: a committed launch whose reap fails keeps a holder.

    ``cancelled``: the registration commits while a cancellation is pending,
    so no caller ever receives the record. ``failed``: the caller's
    bookkeeping fails after receiving it. The record's reap fails either
    before its ``retiring`` marker (``before-marker``) or after signalling
    under it, the processes not yet seen to exit (``signalled``); either
    way the launch may still run, and the marker alone refuses no launch.
    """
    from agent_bridge.session_host import index_writer

    reap_launch = AsyncMock(side_effect=reap_error)
    monkeypatch.setattr(harness.manager, "_reap_launch", reap_launch)
    options: dict[str, Any] = {}
    real = index_writer.index_job_outcome
    if how == "cancelled":
        async def interrupted(job: Any) -> Any:
            work, was_interrupted = await real(job)
            # Inject cancellation through registration, not the admission read.
            return work, was_interrupted or job.op == "register"

        monkeypatch.setattr(index_writer, "index_job_outcome", interrupted)
        expected: type[BaseException] = asyncio.CancelledError
    else:
        def fail(_record: Any) -> None:
            raise RuntimeError("caller bookkeeping failed")

        options["on_registered"] = fail
        expected = RuntimeError

    with pytest.raises(expected):
        await harness.connect_session(**options)

    record = harness.manager._host_index.get(_SID)
    assert record is not None and reap_launch.await_count == 1
    retained = hosted_transport_prepare._UNSETTLED[_SID]
    assert retained.record is record and retained.reaped is None
    harness.streams.aclose.assert_awaited_once()

    # A new admission does not take over the retained record's retirement.
    for _ in range(2):
        with pytest.raises(HostedCleanupPendingError):
            await harness.connect_session()
        assert hosted_transport_prepare._UNSETTLED[_SID] is retained
    assert harness.spawner.spawn.await_count == 1
    assert [call.args[0] for call in reap_launch.await_args_list] == [record]

    reap_launch.side_effect = None
    # The next registration commits without a cancellation.
    monkeypatch.setattr(index_writer, "index_job_outcome", real)
    await hosted_transport_prepare.settle_local_launch_for_session_end(harness.manager, _SID, exact=False)
    await harness.connect_session()
    assert reap_launch.await_count == 2 and harness.spawner.spawn.await_count == 2
    assert _SID not in hosted_transport_prepare._UNSETTLED


@pytest.mark.asyncio
async def test_a_bridge_owned_relaunch_settles_a_retained_launch_first(
    harness: _Harness,
) -> None:
    """4852679373: no process-owned agent starts beside a retained local Host.

    Every process-owned resume, recreate and resync calls
    ``_retire_before_owned_spawn`` before ``core.spawn``.
    """
    harness.connect.side_effect = OSError("connect failed")
    harness.reap.return_value = (False, False)
    with pytest.raises(RemoteSpawnCleanupPendingError):
        await harness.connect_session()
    session = SimpleNamespace(session_id=_SID, target=SpawnTarget(type="command", cwd="/w"))

    with pytest.raises(HostedCleanupPendingError):
        await harness.manager._retire_before_owned_spawn(session)
    assert harness.reap.await_count == 1  # Admission does not own the retained stop.
    assert _SID in hosted_transport_prepare._UNSETTLED

    harness.reap.return_value = (True, False)
    await hosted_transport_prepare.settle_local_launch_for_session_end(harness.manager, _SID, exact=False)
    await harness.manager._retire_before_owned_spawn(session)
    assert harness.reap.await_count == 2
    assert _SID not in hosted_transport_prepare._UNSETTLED


@pytest.mark.asyncio
async def test_a_failed_remote_connection_setup_stops_the_far_side_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, permitted_provider_hosting: Any,
) -> None:
    harness = _Harness(monkeypatch, tmp_path, boundary="codespace")
    try:
        harness.connect.side_effect = OSError("connect failed")

        with pytest.raises(ConnectError) as raised:
            await harness.connect_session()

        assert not isinstance(raised.value, RemoteSpawnCleanupPendingError)
        assert isinstance(raised.value.__cause__, OSError)
        harness.spawner.abort_spawned.assert_awaited_once_with(harness.spawned, _SID)
        harness.reap.assert_not_awaited()
        harness.spawned.aclose.assert_awaited_once()
        assert _SID not in harness.manager._forwards and _SID not in harness.manager._relays
        assert harness.result["remote_authority_removed"] is True
    finally:
        harness.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["setup", "acp"])
async def test_an_unconfirmed_remote_stop_is_pending_at_top_level(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, permitted_provider_hosting: Any,
    stage: str,
) -> None:
    """4851907055: through the launch stage's wrapping, a claim owner still sees it."""
    harness = _Harness(monkeypatch, tmp_path, boundary="codespace")
    try:
        harness.spawner.abort_spawned.return_value = False
        if stage == "setup":
            harness.connect.side_effect = OSError("connect failed")
        else:
            harness.client.start_streams.side_effect = OSError("handshake failed")

        with pytest.raises(ConnectError) as raised:
            await harness.connect_session()

        _assert_pending_connect_error(raised.value, OSError)
        assert harness.result["remote_authority_removed"] is False
        # A far-side Host is held by its claim or lock owner, not this bridge's retry.
        assert _SID not in hosted_transport_prepare._UNSETTLED
    finally:
        harness.db.close()


@pytest.mark.asyncio
async def test_a_container_start_keeps_its_lock_while_the_far_side_stop_is_pending(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, permitted_provider_hosting: Any,
) -> None:
    """4851907055: the connector's caller sees the pending classification through the stage."""

    harness = _Harness(monkeypatch, tmp_path, boundary="container")
    try:
        harness.connect.side_effect = OSError("connect failed")
        harness.spawner.abort_spawned.return_value = False
        harness.spawner.transport = object()
        released: list[str] = []
        prepared = {
            "name": "example-1", "workspace_folder": "/workspaces/example",
            "ssh": {"host_alias": "agent-container-example-1"},
            "acp_command": "copilot --acp --stdio",
            "state_command": ["agent-containers", "session-host-state", "example-1"],
        }
        transport = "agent_bridge.session_host.container_transport"
        monkeypatch.setattr(
            f"{transport}.prepare_container_session_host", AsyncMock(return_value=prepared),
        )
        monkeypatch.setattr(f"{transport}.ensure_container_ready", AsyncMock())
        monkeypatch.setattr(
            f"{transport}.cleanup_container_session_host", AsyncMock(return_value=True),
        )
        monkeypatch.setattr(
            f"{transport}.build_container_spawner", lambda *_a, **_kw: harness.spawner,
        )
        monkeypatch.setattr(
            "agent_bridge.venue_plugins.prepare_venue_plugins", AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(
            "agent_bridge.session_manager._claim_container", lambda *_a: ("ok", ""),
        )
        def release_claim(*_args: Any) -> bool:
            released.append("claim")
            return True

        monkeypatch.setattr(
            "agent_bridge.session_manager._release_container_claim", release_claim,
        )
        monkeypatch.setattr(
            SessionManager, "_release_container_lock",
            lambda _self, *_a: released.append("lock"),
        )
        monkeypatch.setattr(
            SessionManager, "_recover_remote_host_records", AsyncMock(return_value=0),
        )
        monkeypatch.setattr("agent_bridge.relay_state.get_live_relay_port", lambda: 61234)
        target = SpawnTarget(
            type="command", caller_worktree=str(tmp_path),
            container={
                "name": "example-1", "workspace_folder": "/workspaces/example",
                "provider_command": ["agent-containers"],
                "acp_command": "copilot --acp --stdio",
            },
        )

        session = await harness.manager.start_session(
            target, agent_name="container:example-1", caller_id=str(tmp_path),
        )

        assert session.status == SessionStatus.FAILED
        harness.spawner.abort_spawned.assert_awaited_once()
        assert released == []
        assert session.session_id in harness.manager._container_lock_sessions
        container = session.target.container
        assert container is not None
        assert container["launch_pending_session_id"] == session.session_id
    finally:
        harness.db.close()


_LAUNCH = "0123456789abcdef0123456789abcdef"


def _v2_route(remote: int, local: int) -> dict[str, Any]:
    return {
        "kind": "container", "remote_port": remote, "local_port": local,
        "reverse_forwards": [], "ssh": {"host_alias": "venue.example"}, "container": "abc",
    }


async def _journal_v2(harness: _Harness) -> HostRecord:
    """Journal a live far-side v2 launch for the session; the harness spawns it."""
    index = harness.manager._host_index
    launching = HostRecord(
        session_id=_SID, port=0, host_pid=0, child_pid=0, protocol_version=2,
        boundary="container", launch_id=_LAUNCH, launch_secret="5e" * 32,
        launch_state="launching", instance_scope="start", p3_eligible=True,
        instance={
            "boot_id": "00000000-0000-4000-8000-000000000001", "pidns": "pid:[4026532001]",
            "init_start": 17, "dir_token": "b" * 32, "machine_id": "c" * 32,
        },
        runtime_identity={"kind": "container", "id": "abc"}, endpoint=_v2_route(0, 0),
    )
    await asyncio.to_thread(index.reserve_launch, launching)
    live: HostRecord = await asyncio.to_thread(
        index.advance_launch, _SID, _LAUNCH, launch_state="live", port=40000,
        host_pid=4242, child_pid=4243, host_start_ticks=123456, host_sid=4242,
        host_generation="d" * 32, endpoint=_v2_route(40000, 51000),
    )
    harness.spawned.v2 = live
    harness.spawned.protocol_version = 2
    return live


async def _assert_left_journaled(harness: _Harness, live: HostRecord) -> None:
    """Only this bridge's holders closed; the v2 Host and its live record untouched."""
    harness.sock.terminate.assert_not_awaited()
    harness.spawner.abort_spawned.assert_not_awaited()
    harness.reap.assert_not_awaited()
    harness.streams.aclose.assert_awaited_once()
    harness.sock.close.assert_awaited_once()
    harness.spawned.aclose.assert_awaited_once()
    assert _SID not in harness.manager._forwards and _SID not in harness.manager._relays
    assert harness.result["host_process_removed"] is False
    assert harness.result["remote_authority_removed"] is False
    assert _SID not in hosted_transport_prepare._UNSETTLED
    launches = await asyncio.to_thread(harness.manager._host_index.v2_launches)
    assert launches == {_SID: live}


def _fence_retirements(harness: _Harness) -> AsyncMock:
    return cast(AsyncMock, harness.manager._reap_launch)


async def _assert_next_launch_admitted(harness: _Harness) -> None:
    harness.client.start_streams.side_effect = None
    await harness.connect_session()
    assert harness.spawner.spawn.await_count == 2


@pytest.fixture
def v2_harness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, permitted_provider_hosting: Any,
) -> Iterator[_Harness]:
    world = _Harness(monkeypatch, tmp_path, boundary="container")
    monkeypatch.setattr(world.manager, "_reap_launch", AsyncMock())
    yield world
    world.db.close()


@pytest.mark.asyncio
async def test_a_failed_v2_acp_start_leaves_the_journaled_host_live(v2_harness: _Harness) -> None:
    live = await _journal_v2(v2_harness)
    v2_harness.client.start_streams.side_effect = OSError("handshake failed")

    with pytest.raises(ConnectError) as raised:
        await v2_harness.connect_session()

    # Pending: the caller keeps the session's targets while the Host runs.
    _assert_pending_connect_error(raised.value, OSError)
    await _assert_left_journaled(v2_harness, live)
    _fence_retirements(v2_harness).assert_not_awaited()
    await _assert_next_launch_admitted(v2_harness)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["failed", "cancelled"])
async def test_a_v2_start_ended_after_registration_leaves_the_journaled_host_live(
    v2_harness: _Harness, how: str,
) -> None:
    live = await _journal_v2(v2_harness)
    registered: list[Any] = []
    ended = RuntimeError("caller bookkeeping failed") if how == "failed" else (
        asyncio.CancelledError()
    )

    def end(record: Any) -> None:
        registered.append(record)
        raise ended

    expected = RemoteSpawnCleanupPendingError if how == "failed" else asyncio.CancelledError
    with pytest.raises(expected) as raised:
        await v2_harness.connect_session(on_registered=end)

    assert registered == [live]  # The journalled record, never registered again.
    if how == "failed":
        assert raised.value.__cause__ is ended
    await _assert_left_journaled(v2_harness, live)
    _fence_retirements(v2_harness).assert_not_awaited()  # Never through its record's v1 fence.
    await _assert_next_launch_admitted(v2_harness)


@pytest.mark.asyncio
async def test_a_v2_record_is_settled_journaled_without_the_launch_fence(
    v2_harness: _Harness,
) -> None:
    live = await _journal_v2(v2_harness)
    retirement = LocalRetirement(live)

    await retirement.reap(v2_harness.manager, _SID, "test")

    assert retirement.reaped == {"retired": False, "journaled": True}
    _fence_retirements(v2_harness).assert_not_awaited()
    launches = await asyncio.to_thread(v2_harness.manager._host_index.v2_launches)
    assert launches == {_SID: live}
