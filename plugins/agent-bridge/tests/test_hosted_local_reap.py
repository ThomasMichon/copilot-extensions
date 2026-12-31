"""A hosted transport's index record is reaped through its Session Host.

``_reap_host_record`` is the teardown for every post-launch path (session end,
idle reap, child exit, prune, recovery). A hosted SSH/command transport's
child may run as another user (sudo), so its reap never force-kills pins: it
sends the one identity-bound SIGTERM to the Host, which stops the tree it
owns, and retires the record only once every member is confirmed gone. An
unconfirmed stop keeps both the ``retiring`` record and the durable ledger
hold, and the heartbeat's retry observes once without waiting out the grace.
The stop admits the cleanup ledger (lock, lease, disk flush) and waits for
the Host, so it never runs on the event loop: a background pass schedules it
as a task that reaps in a worker thread under the session's launch lock.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from agent_bridge import hosted_cleanup_pending, hosted_transport_launch
from agent_bridge.session_host.host_index import HostIndex, HostRecord
from agent_bridge.session_host_launch_fence import LaunchFencePendingError, is_retiring
from agent_bridge.session_launch_lock import launch_lock_scope
from agent_bridge.spawn_target import SpawnTarget

_HOST, _CHILD = 999_970, 999_971
_SIGKILL = int(getattr(signal, "SIGKILL", 9))


class _World:
    """The Host stops its tree on SIGTERM unless told to ignore it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, ledger: Path) -> None:
        self.gone: set[int] = set()
        self.host_stops = True
        self.signals: list[tuple[int, str]] = []
        self.kills: list[int] = []
        self.group_kills: list[int] = []
        monkeypatch.setattr(os, "killpg", self.killpg, raising=False)
        monkeypatch.setattr(hosted_cleanup_pending, "_directory", lambda: ledger)
        monkeypatch.setattr(hosted_cleanup_pending, "exited", lambda pid, _start: pid in self.gone)
        monkeypatch.setattr(
            hosted_cleanup_pending, "group_gone", lambda _pgid, _start: _HOST in self.gone,
        )
        monkeypatch.setattr("zdd.diagnostics.terminate_pid_if_identity", self.terminate)
        monkeypatch.setattr(hosted_transport_launch, "_reap_original_host", lambda *_a: None)
        monkeypatch.setattr(
            "agent_remote_driver.session_host.osutil.kill_pid",
            lambda pid, **_kw: self.kills.append(pid),
        )
        monkeypatch.setattr("agent_remote_driver.session_host.osutil.reap_zombie", lambda *_a: None)
        monkeypatch.setattr(hosted_transport_launch, "_REAP_GRACE_S", 0.1)
        monkeypatch.setattr(hosted_transport_launch, "ELEVATED_EXIT_GRACE_S", 0.1)

    def killpg(self, pgid: int, sig: int) -> None:
        if sig == _SIGKILL:
            self.group_kills.append(pgid)
            self.gone |= {_HOST, _CHILD}

    def terminate(self, pid: int, start: str) -> dict[str, Any]:
        self.signals.append((pid, start))
        if self.host_stops:
            self.gone |= {_HOST, _CHILD}
        return {"method": "pidfd", "killed": True}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _World:
    return _World(monkeypatch, tmp_path / "ledger")


def _hosted(session_manager: Any, *, elevated: bool = False, hosted: bool = True) -> HostRecord:
    from agent_bridge.session_manager import Session

    target = SpawnTarget(type="local", project="p", cwd="/w")
    session_manager._sessions["s1"] = Session("s1", "one", target, "local:p")
    extra: dict[str, Any] = {
        "host_process_start": "tok-host", "child_process_start": "tok-child",
        **({"hosted_transport": "ssh"} if hosted else {}),
        **({"elevated": True} if elevated else {}),
    }
    rec = HostRecord(
        session_id="s1", port=5555, host_pid=_HOST, child_pid=_CHILD, nonce="launch-1",
        boundary="local", created_at=100.0, endpoint={}, extra=extra,
    )
    session_manager._host_index.register(rec)
    return rec


def _stored(session_manager: Any) -> HostRecord | None:
    return HostIndex(session_manager._host_index._path).get("s1")


@pytest.mark.asyncio
@pytest.mark.parametrize("elevated", [False, True], ids=["plain", "elevated"])
async def test_a_hosted_record_is_stopped_through_its_host_never_force_killed(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    elevated: bool,
) -> None:
    rec = _hosted(session_manager, elevated=elevated)
    async with launch_lock_scope(session_manager._sessions["s1"]):
        await session_manager._reap_launch(rec, "session ended")
    assert world.signals == [(_HOST, "tok-host")]
    assert world.kills == []
    assert _stored(session_manager) is None
    assert not list((tmp_path / "ledger").glob("*.json"))


async def _background_reaps(session_manager: Any) -> None:
    tasks = [task for task, _lock in list(session_manager._hosted_reap_tasks.values())]
    if tasks:
        await asyncio.wait(tasks)


@pytest.mark.asyncio
async def test_an_unconfirmed_hosted_stop_keeps_its_record_and_hold_until_seen_gone(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    world.host_stops = False
    rec = _hosted(session_manager)
    with pytest.raises(LaunchFencePendingError) as raised:
        async with launch_lock_scope(session_manager._sessions["s1"]):
            await session_manager._reap_launch(rec, "session ended")
    assert (raised.value.reason, raised.value.signalled) == ("exit", True)
    stored = _stored(session_manager)
    assert stored is not None and is_retiring(stored)
    assert len(list((tmp_path / "ledger").glob("*.json"))) == 1
    assert world.kills == []

    # The background pass's retry observes once: it must not wait out a long
    # grace, and the dead-host prune leaves a retiring record to it.
    monkeypatch.setattr(hosted_transport_launch, "_REAP_GRACE_S", 30.0)
    session_manager._prune_dead_hosts()
    started = time.monotonic()
    assert await session_manager._finish_interrupted_retirements() == 1
    await _background_reaps(session_manager)
    assert time.monotonic() - started < 5.0
    stored = _stored(session_manager)
    assert stored is not None and is_retiring(stored)

    world.gone |= {_HOST, _CHILD}
    assert await session_manager._finish_interrupted_retirements() == 1
    await _background_reaps(session_manager)
    assert _stored(session_manager) is None
    assert not list((tmp_path / "ledger").glob("*.json"))
    assert {pid for pid, _start in world.signals} == {_HOST}
    assert world.kills == []


@pytest.mark.asyncio
async def test_a_non_hosted_local_record_is_still_killed_by_its_pins(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda pid: {
        _HOST: "tok-host", _CHILD: "tok-child",
    }.get(pid))
    monkeypatch.setattr(
        "agent_bridge.session_host_launch_fence._exited", lambda pid, _token: pid in world.kills,
    )
    rec = _hosted(session_manager, hosted=False)
    async with launch_lock_scope(session_manager._sessions["s1"]):
        session_manager._reap_host_record(rec, "session ended")
    assert world.kills == [_CHILD, _HOST]
    assert world.signals == []
    # The Host leads the group its child's tools run in (4845486989).
    assert world.group_kills == ([] if sys.platform == "win32" else [_HOST])
    assert _stored(session_manager) is None


@pytest.mark.asyncio
async def test_a_hosted_stop_is_refused_on_the_event_loop_before_any_effect(
    session_manager: Any, world: _World, tmp_path: Path,
) -> None:
    rec = _hosted(session_manager)
    with pytest.raises(LaunchFencePendingError) as raised:
        session_manager._reap_host_record(rec, "stranded host")
    assert (raised.value.reason, raised.value.signalled) == ("lock", False)
    assert world.signals == []
    stored = _stored(session_manager)
    assert stored is not None and not is_retiring(stored)
    assert not list((tmp_path / "ledger").glob("*.json"))


@pytest.mark.asyncio
async def test_a_launch_bound_reap_waits_out_the_grace_in_its_worker_thread(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.host_stops = False
    monkeypatch.setattr(hosted_transport_launch, "_REAP_GRACE_S", 10.0)

    def stop_later(pid: int, start: str) -> dict[str, Any]:
        world.signals.append((pid, start))
        threading.Timer(0.3, lambda: world.gone.update({_HOST, _CHILD})).start()
        return {"method": "pidfd", "killed": True}

    monkeypatch.setattr("zdd.diagnostics.terminate_pid_if_identity", stop_later)
    rec = _hosted(session_manager)
    started = time.monotonic()
    async with launch_lock_scope(session_manager._sessions["s1"]):
        await session_manager._reap_launch(rec, "session ended")
    assert 0.25 <= time.monotonic() - started < 5.0
    assert _stored(session_manager) is None
    assert world.signals == [(_HOST, "tok-host")]
    assert world.kills == []


async def _max_tick_gap(stop: asyncio.Event) -> float:
    gap, last = 0.0, time.monotonic()
    while not stop.is_set():
        await asyncio.sleep(0.01)
        now = time.monotonic()
        gap, last = max(gap, now - last), now
    return gap


async def _reap_in_background(session_manager: Any, rec: HostRecord) -> float:
    """Admit ``rec`` from a background pass; the loop's longest stall meanwhile."""
    stop = asyncio.Event()
    ticker = asyncio.create_task(_max_tick_gap(stop))
    await asyncio.sleep(0.02)
    assert await session_manager._reap_unless_busy(rec, "stranded host", require_exit=False) is True
    # The session reads busy to other passes until its reap finishes.
    assert session_manager._launch_lock_busy("s1")
    assert await session_manager._reap_unless_busy(rec, "stranded host", require_exit=False) is False
    await _background_reaps(session_manager)
    stop.set()
    return await ticker


@pytest.mark.asyncio
async def test_a_background_hosted_reap_keeps_the_loop_responsive_on_slow_storage(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    rec = _hosted(session_manager)
    real_fsync = os.fsync
    flushes: list[int] = []

    def slow_fsync(fd: int) -> None:
        flushes.append(fd)
        time.sleep(0.3)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", slow_fsync)
    gap = await _reap_in_background(session_manager, rec)
    assert flushes, "the ledger admission never reached storage"
    assert gap < 0.2
    assert world.signals == [(_HOST, "tok-host")]
    assert _stored(session_manager) is None
    assert not list((tmp_path / "ledger").glob("*.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("holder", ["thread", "process"])
async def test_a_background_hosted_reap_waits_for_a_busy_cleanup_ledger_off_the_loop(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    holder: str,
) -> None:
    import single_instance_lease as single_instance

    rec = _hosted(session_manager)
    release = threading.Event()
    if holder == "thread":
        held = threading.Event()

        def hold_lock() -> None:
            with hosted_cleanup_pending._LOCK:
                held.set()
                release.wait(10)

        threading.Thread(target=hold_lock, daemon=True).start()
        assert held.wait(5)
    else:
        real_acquire = single_instance.SingleInstance.acquire

        def busy_lease(self: Any, *a: Any, **k: Any) -> Any:
            if self.service == "agent-bridge-hosted-cleanup-pending" and not release.is_set():
                raise single_instance.AlreadyRunningError(self.lock_path, holder_pid=1)
            return real_acquire(self, *a, **k)

        monkeypatch.setattr(single_instance.SingleInstance, "acquire", busy_lease)
    threading.Timer(0.4, release.set).start()
    try:
        gap = await _reap_in_background(session_manager, rec)
    finally:
        release.set()
    assert gap < 0.2
    # The hold was written before the signal, once the ledger was free.
    assert world.signals == [(_HOST, "tok-host")]
    assert _stored(session_manager) is None
    assert not list((tmp_path / "ledger").glob("*.json"))


@pytest.mark.asyncio
async def test_a_relaunch_waits_for_an_in_flight_background_hosted_reap(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = _hosted(session_manager)
    # Unloaded: the background reap takes a private lock, not the session's.
    session = session_manager._sessions.pop("s1")
    release = threading.Event()
    held = threading.Event()

    def hold_lock() -> None:
        with hosted_cleanup_pending._LOCK:
            held.set()
            release.wait(10)

    reaps: list[str] = []
    real_reap_launch = session_manager._reap_launch

    async def spy_reap_launch(record: Any, reason: str) -> None:
        reaps.append(reason)
        await real_reap_launch(record, reason)

    monkeypatch.setattr(session_manager, "_reap_launch", spy_reap_launch)
    threading.Thread(target=hold_lock, daemon=True).start()
    assert held.wait(5)
    try:
        assert await session_manager._reap_unless_busy(rec, "stranded host", require_exit=False) is True
        session_manager._sessions["s1"] = session

        async def relaunch() -> Any:
            async with launch_lock_scope(session):
                return await session_manager._admit_relaunch(session)

        waiter = asyncio.create_task(relaunch())
        await asyncio.sleep(0.2)
        assert not waiter.done() and world.signals == []
    finally:
        release.set()
    assert await asyncio.wait_for(waiter, 5) is None
    # The relaunch found the launch already retired: no second, racing reap.
    assert reaps == ["stranded host"]
    assert world.signals == [(_HOST, "tok-host")]
    assert _stored(session_manager) is None
    assert session_manager._hosted_reap_tasks == {}


def _dead_host_live_child(session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch) -> HostRecord:
    world.host_stops = False
    world.gone.add(_HOST)
    monkeypatch.setattr(session_manager, "_rec_host_alive", lambda r: r.host_pid not in world.gone)
    return _hosted(session_manager)


def _held_until_child_gone(session_manager: Any, world: _World, tmp_path: Path) -> None:
    stored = _stored(session_manager)
    assert stored is not None and is_retiring(stored)
    assert len(list((tmp_path / "ledger").glob("*.json"))) == 1
    # The Host was already gone: nothing is signalled, least of all its child.
    assert world.signals == [] and world.kills == []


@pytest.mark.asyncio
async def test_a_dead_host_prune_keeps_custody_of_a_surviving_hosted_child(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _dead_host_live_child(session_manager, world, monkeypatch)
    session = session_manager._sessions["s1"]
    session_manager._prune_dead_hosts()
    await _background_reaps(session_manager)
    _held_until_child_gone(session_manager, world, tmp_path)

    # No relaunch alongside the survivor.
    with pytest.raises(LaunchFencePendingError):
        async with launch_lock_scope(session):
            await session_manager._admit_relaunch(session)
    _held_until_child_gone(session_manager, world, tmp_path)

    world.gone.add(_CHILD)
    assert await session_manager._finish_interrupted_retirements() == 1
    await _background_reaps(session_manager)
    assert _stored(session_manager) is None
    assert not list((tmp_path / "ledger").glob("*.json"))
    async with launch_lock_scope(session):
        assert await session_manager._admit_relaunch(session) is None


@pytest.mark.asyncio
async def test_a_failed_reattach_keeps_custody_of_a_surviving_hosted_child(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    rec = _dead_host_live_child(session_manager, world, monkeypatch)
    with pytest.raises(LaunchFencePendingError):
        async with launch_lock_scope(session_manager._sessions["s1"]):
            await session_manager._prune_failed_reattach(rec)
    _held_until_child_gone(session_manager, world, tmp_path)


@pytest.mark.asyncio
async def test_an_absent_remote_verdict_keeps_custody_of_a_local_hosted_child(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_bridge.session_host_recovery_outcomes import _apply_absent

    rec = _dead_host_live_child(session_manager, world, monkeypatch)
    session = session_manager._sessions["s1"]
    with pytest.raises(LaunchFencePendingError):
        async with launch_lock_scope(session):
            await _apply_absent(session_manager, session, rec, "dead")
    _held_until_child_gone(session_manager, world, tmp_path)


def _reconnect(session_manager: Any, monkeypatch: pytest.MonkeyPatch, failure: str | None) -> None:
    """The Host answers (or not) a reattach; ``failure`` is how the attempt fails."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    async def connect(*_a: object, **_kw: object) -> Any:
        if failure == "refused":
            raise ConnectionRefusedError("refused")
        return SimpleNamespace(
            attach=AsyncMock(return_value=SimpleNamespace(child_pid=_CHILD)), close=AsyncMock(),
        )

    async def start_streams(*_a: object, **_kw: object) -> None:
        if failure == "timeout":
            raise asyncio.TimeoutError

    streams = SimpleNamespace(reader=object(), writer=object(), child_exit_code=None, aclose=AsyncMock())
    client = MagicMock(shutdown=AsyncMock(), start_streams=start_streams, pid=_CHILD)
    monkeypatch.setattr("agent_remote_driver.session_host.client.SessionHostClient.connect", connect)
    monkeypatch.setattr(
        "agent_bridge.session_host.acp_adapter.open_acp_streams", AsyncMock(return_value=streams),
    )
    monkeypatch.setattr("agent_bridge.session_manager.AcpClient", lambda **_kw: client)
    monkeypatch.setattr("agent_bridge.privileged_plugins.restore_host_launch", lambda *_a: None)
    monkeypatch.setattr(session_manager, "_ensure_forward", AsyncMock())


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["refused", "timeout"])
async def test_a_failed_reattach_to_a_live_host_keeps_the_launch_unsignalled(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    failure: str,
) -> None:
    """4828189913: a reconnect failure is not the launch's end.

    Startup reattach prunes a failed local attach, but a refused connection or
    an ACP initialization timeout leaves the Host and child running: nothing
    is signalled, no cleanup hold is written and the record stays reattachable.
    """
    from agent_bridge.session_status import SessionStatus

    rec = _hosted(session_manager)
    session = session_manager._sessions["s1"]
    session.acp_session_id = "native-1"
    _reconnect(session_manager, monkeypatch, failure)
    async with launch_lock_scope(session):
        assert await session_manager._reattach_one(
            rec, session, new_status=SessionStatus.IDLE, prune_on_fail=True,
        ) is False
    await _background_reaps(session_manager)
    stored = _stored(session_manager)
    assert stored is not None and stored.nonce == "launch-1" and not is_retiring(stored)
    assert world.signals == [] and world.kills == []
    assert not list((tmp_path / "ledger").glob("*.json"))

    # The Host answers again: the kept launch is reattached, not replaced.
    _reconnect(session_manager, monkeypatch, None)
    async with launch_lock_scope(session):
        assert await session_manager._reattach_one(
            rec, session, new_status=SessionStatus.IDLE, prune_on_fail=True,
        ) is True
    assert world.signals == [] and _stored(session_manager) is not None


@pytest.mark.asyncio
async def test_an_absent_remote_verdict_never_signals_a_live_local_host(
    session_manager: Any, world: _World, tmp_path: Path,
) -> None:
    from agent_bridge.session_host_recovery_outcomes import _apply_absent

    rec = _hosted(session_manager)
    session = session_manager._sessions["s1"]
    async with launch_lock_scope(session):
        await _apply_absent(session_manager, session, rec, "dead")
    stored = _stored(session_manager)
    assert stored is not None and not is_retiring(stored)
    assert world.signals == [] and not list((tmp_path / "ledger").glob("*.json"))
    assert "s1" in session_manager._remote_recovery_inconclusive


def _unqueryable_live_launch(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch, *, protocol: int = 1,
) -> HostRecord:
    """A live hosted launch whose process queries fail (Windows ``pid_alive`` reads dead)."""
    world.host_stops = False
    monkeypatch.setattr(session_manager, "_rec_host_alive", lambda _r: False)
    monkeypatch.setattr(session_manager, "_rec_child_alive", lambda _r: False)
    rec = _hosted(session_manager)
    if protocol != 1:
        rec = HostRecord(**{**rec.__dict__, "protocol_version": protocol})
        session_manager._host_index.register(rec)
    return rec


def _kept_unmarked(session_manager: Any, world: _World, tmp_path: Path) -> None:
    stored = _stored(session_manager)
    assert stored is not None and stored.nonce == "launch-1" and not is_retiring(stored)
    assert world.signals == [] and world.kills == []
    assert not list((tmp_path / "ledger").glob("*.json"))


@pytest.mark.asyncio
async def test_an_unqueryable_live_host_is_neither_pruned_nor_marked_retiring(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """4828959264: a failed liveness query is not exit evidence."""
    _unqueryable_live_launch(session_manager, world, monkeypatch)
    for _ in range(2):  # a later pass does not escalate an unknown Host either
        session_manager._prune_dead_hosts()
        await _background_reaps(session_manager)
        _kept_unmarked(session_manager, world, tmp_path)

    # Positive pinned exit evidence then authorizes the custody reap.
    world.gone |= {_HOST, _CHILD}
    session_manager._prune_dead_hosts()
    await _background_reaps(session_manager)
    assert _stored(session_manager) is None and world.signals == []


@pytest.mark.asyncio
async def test_a_stranded_sweep_needs_exit_evidence_for_a_stopped_verdict(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _unqueryable_live_launch(session_manager, world, monkeypatch, protocol=0)
    monkeypatch.setattr(session_manager, "_rec_host_alive", lambda _r: True)
    await session_manager.sweep_stranded_hosts()
    await _background_reaps(session_manager)
    _kept_unmarked(session_manager, world, tmp_path)


@pytest.mark.asyncio
async def test_settling_a_dead_child_needs_exit_evidence_for_a_hosted_launch(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _unqueryable_live_launch(session_manager, world, monkeypatch)
    session = session_manager._sessions["s1"]
    assert await session_manager.settle_dead_local_session(session) is False
    _kept_unmarked(session_manager, world, tmp_path)


@pytest.mark.asyncio
async def test_a_resume_never_respawns_over_an_unqueryable_hosted_launch(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_bridge.session_manager import RemoteHostRecoveryPendingError

    _unqueryable_live_launch(session_manager, world, monkeypatch)
    session = session_manager._sessions["s1"]
    session.acp_session_id = "native-1"
    with pytest.raises(RemoteHostRecoveryPendingError):
        async with launch_lock_scope(session):
            await session_manager._try_reattach_live_host(session)
    _kept_unmarked(session_manager, world, tmp_path)

    world.gone |= {_HOST, _CHILD}
    async with launch_lock_scope(session):
        assert await session_manager._try_reattach_live_host(session) is False
    assert _stored(session_manager) is None and world.signals == []


@pytest.mark.asyncio
async def test_startup_reattach_needs_exit_evidence_for_a_stopped_verdict(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """4829336447: an incompatible launch with an unqueryable live child."""
    _unqueryable_live_launch(session_manager, world, monkeypatch, protocol=0)
    monkeypatch.setattr(session_manager, "_rec_host_alive", lambda _r: True)
    session_manager._sessions["s1"].background_recovery_enabled = True
    await session_manager.reattach_session_hosts()
    await _background_reaps(session_manager)
    _kept_unmarked(session_manager, world, tmp_path)

    world.gone |= {_CHILD}  # the child's pinned exit then authorizes the reap
    world.host_stops = True
    await session_manager.reattach_session_hosts()
    await _background_reaps(session_manager)
    assert _stored(session_manager) is None and world.signals == [(_HOST, "tok-host")]


@pytest.mark.asyncio
async def test_a_relaunch_round_never_retires_a_launch_indexed_after_its_own(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4851579100: another bridge's replacement is refused as superseded, untouched."""
    from agent_bridge.hosted_relaunch import RelaunchRound

    monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda pid: {
        _HOST: "tok-host", _CHILD: "tok-child",
    }.get(pid))
    ours = _hosted(session_manager, hosted=False)
    relaunch = RelaunchRound(session_manager)
    relaunch._registered(ours)
    theirs = HostRecord(
        session_id="s1", port=5556, host_pid=_HOST + 2, child_pid=_CHILD + 2,
        nonce="launch-2", boundary="local", created_at=200.0, endpoint={}, extra={},
    )
    HostIndex(session_manager._host_index._path).register(theirs)  # another writer

    session = session_manager._sessions["s1"]
    async with launch_lock_scope(session):
        await relaunch.retire(session_manager, session, "round failed")

    stored = _stored(session_manager)
    assert stored is not None and stored.nonce == "launch-2" and not is_retiring(stored)
    assert world.kills == [] and world.signals == [] and world.group_kills == []
    assert relaunch.local is not None
    assert relaunch.local.reaped == {"retired": False, "superseded": "superseded"}
