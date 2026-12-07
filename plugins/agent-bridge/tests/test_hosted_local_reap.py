"""A hosted transport's index record is reaped through its Session Host.

``_reap_host_record`` is the teardown for every post-launch path (session end,
idle reap, child exit, prune, recovery). A hosted SSH/command transport's
child may run as another user (sudo), so its reap never force-kills pins: it
sends the one identity-bound SIGTERM to the Host, which stops the tree it
owns, and retires the record only once every member is confirmed gone. An
unconfirmed stop keeps both the ``retiring`` record and the durable ledger
hold, and the heartbeat's retry observes once without waiting out the grace.
"""

from __future__ import annotations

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


class _World:
    """The Host stops its tree on SIGTERM unless told to ignore it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, ledger: Path) -> None:
        self.gone: set[int] = set()
        self.host_stops = True
        self.signals: list[tuple[int, str]] = []
        self.kills: list[int] = []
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
        session_manager._reap_host_record(rec, "session ended")
    assert world.signals == [(_HOST, "tok-host")]
    assert world.kills == []
    assert _stored(session_manager) is None
    assert not list((tmp_path / "ledger").glob("*.json"))


@pytest.mark.asyncio
async def test_an_unconfirmed_hosted_stop_keeps_its_record_and_hold_until_seen_gone(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    world.host_stops = False
    rec = _hosted(session_manager)
    with pytest.raises(LaunchFencePendingError) as raised:
        async with launch_lock_scope(session_manager._sessions["s1"]):
            session_manager._reap_host_record(rec, "session ended")
    assert (raised.value.reason, raised.value.signalled) == ("exit", True)
    stored = _stored(session_manager)
    assert stored is not None and is_retiring(stored)
    assert len(list((tmp_path / "ledger").glob("*.json"))) == 1
    assert world.kills == []

    # The background pass's retry observes once: it must not wait out a long
    # grace on the loop, and the dead-host prune leaves a retiring record to it.
    monkeypatch.setattr(hosted_transport_launch, "_REAP_GRACE_S", 30.0)
    session_manager._prune_dead_hosts()
    started = time.monotonic()
    assert session_manager._finish_interrupted_retirements() == 0
    assert time.monotonic() - started < 5.0
    stored = _stored(session_manager)
    assert stored is not None and is_retiring(stored)

    world.gone |= {_HOST, _CHILD}
    assert session_manager._finish_interrupted_retirements() == 1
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
    assert _stored(session_manager) is None


@pytest.mark.asyncio
async def test_an_on_loop_reap_observes_the_host_stop_once_without_the_grace(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.host_stops = False
    monkeypatch.setattr(hosted_transport_launch, "_REAP_GRACE_S", 30.0)
    rec = _hosted(session_manager)
    started = time.monotonic()
    with pytest.raises(LaunchFencePendingError) as raised:
        session_manager._reap_host_record(rec, "stranded host")
    assert time.monotonic() - started < 5.0
    assert (raised.value.reason, raised.value.signalled) == ("exit", True)
    stored = _stored(session_manager)
    assert stored is not None and is_retiring(stored)
    assert world.signals == [(_HOST, "tok-host")]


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


@pytest.mark.asyncio
@pytest.mark.parametrize("holder", ["thread", "process"])
async def test_an_on_loop_reap_defers_while_the_cleanup_ledger_is_busy(
    session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    holder: str,
) -> None:
    import single_instance_lease as single_instance

    rec = _hosted(session_manager)
    release = threading.Event()
    attempts: list[int] = []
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
                attempts.append(1)
                raise single_instance.AlreadyRunningError(self.lock_path, holder_pid=1)
            return real_acquire(self, *a, **k)

        monkeypatch.setattr(single_instance.SingleInstance, "acquire", busy_lease)
    try:
        started = time.monotonic()
        with pytest.raises(LaunchFencePendingError) as raised:
            session_manager._reap_host_record(rec, "stranded host")
        # Neither the thread lock nor the lease's retry window is waited on.
        assert time.monotonic() - started < 1.0
    finally:
        release.set()
    assert raised.value.reason == "exit"
    assert len(attempts) <= 1
    # Nothing was signalled without its durable hold; the record stays retiring.
    assert world.signals == []
    stored = _stored(session_manager)
    assert stored is not None and is_retiring(stored)

    # Once the ledger is free, the next pass holds, signals and retires it.
    time.sleep(0.05)
    session_manager._reap_host_record(stored, "stranded host")
    assert world.signals == [(_HOST, "tok-host")]
    assert _stored(session_manager) is None
    assert not list((tmp_path / "ledger").glob("*.json"))
