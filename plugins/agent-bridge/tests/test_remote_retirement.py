"""A far-side Session Host record is retired only once its stop is confirmed.

A remote launch's processes live on the far side, so its durable record is the
bridge's only handle on them: a reap marks it ``retiring`` and keeps it until
the Host-owned stop reports that exact launch gone. An unconfirmed stop is
retried by the heartbeat with bounded backoff (orphans included), at most
``_RETRY_ATTEMPTS`` times per exact launch; the record stays as the cleanup
obligation after that, and an explicit resume still finishes it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_bridge.session_host.host_index import (
    HostIndex,
    HostIndexFenceError,
    HostRecord,
    launch_identity,
)
from agent_bridge.session_host.remote_stop import STOP_MARKER
from agent_bridge.session_host_launch_fence import LaunchFencePendingError, is_retiring
from agent_bridge.session_host_retirement import _RETRY_ATTEMPTS
from agent_bridge.session_launch_lock import launch_lock_scope
from agent_bridge.session_manager import RemoteHostRecoveryPendingError
from agent_bridge.spawn_target import SpawnTarget

NONCE = "this-launch"


def _verdict(state: str) -> Any:
    reason = "host exited" if state == "gone" else "host did not exit"
    payload = {"state": state, "reason": reason, "authority": "kept"}
    return SimpleNamespace(exit_code=0, stdout=STOP_MARKER + json.dumps(payload))


def _record(**overrides: Any) -> HostRecord:
    fields: dict[str, Any] = {
        "session_id": "s1", "port": 4100, "host_pid": 900, "child_pid": 901,
        "boundary": "codespace", "endpoint": {"host_alias": "cs-one"},
        "state_file": "/home/u/.agent-bridge/session-hosts/host-s1.json",
        "nonce": NONCE, "created_at": 1000.0,
    }
    return HostRecord(**{**fields, **overrides})


def _retiring(rec: HostRecord) -> HostRecord:
    return replace(rec, extra={**rec.extra, "retiring": True})


@pytest.fixture
def far_side(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The far-side stop: each command is recorded; ``state`` drives the verdict."""
    from ssh_manager import SSHConfig

    sent: dict[str, Any] = {"commands": [], "state": "gone"}

    async def spawn(*args: str, **_kwargs: Any) -> Any:
        sent["commands"].append(args[-1])
        during = sent.get("during")
        if during is not None:
            during()
        verdict = _verdict(sent["state"])
        stdout = (verdict.stdout or "").encode("utf-8")

        class _Proc:
            returncode = verdict.exit_code

            async def communicate(self) -> tuple[bytes, bytes]:
                return stdout, b""

        return _Proc()

    monkeypatch.setattr("agent_bridge.session_host.remote_reap.create_ssh_subprocess", spawn)
    # This fixture starts after endpoint selection; it must not resolve an
    # account for a synthetic CodeSpace before it can reach the SSH double.
    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.ssh_config_from_endpoint",
        lambda endpoint: SSHConfig(host_alias="synthetic", process_env={}),
    )
    return sent


@pytest.fixture
def manager(session_manager: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    session_manager.released = []
    monkeypatch.setattr(
        session_manager, "_release_launch_targets", session_manager.released.append,
    )
    session_manager._kill_forward_sync = MagicMock()
    return session_manager


def _nonce_of(command: str) -> bool:
    return hashlib.sha256(NONCE.encode()).hexdigest() in command


async def _settle(manager: Any) -> None:
    while manager._remote_reap_tasks:
        await asyncio.gather(*list(manager._remote_reap_tasks))


def _make_due(manager: Any) -> None:
    for entry in manager._retirement_book()._entries.values():
        entry.due = 0.0


def _session(manager: Any, target: SpawnTarget | None = None) -> Any:
    from agent_bridge.session_manager import Session

    session = Session("s1", "one", target or SpawnTarget(type="codespace", cwd="/w"), "cs:p")
    session.acp_session_id = "acp-1"
    manager._sessions["s1"] = session
    return session


@pytest.mark.asyncio
async def test_a_pending_stop_keeps_the_retiring_record_and_backs_off(
    manager: Any, far_side: dict[str, Any],
) -> None:
    rec = _record()
    manager._host_index.register(rec)
    far_side["state"] = "pending"

    manager._reap_host_record(rec, "test reap")
    await _settle(manager)

    kept = manager._host_index.get("s1")
    assert kept is not None and is_retiring(kept)
    assert launch_identity(kept) == launch_identity(rec)
    assert not manager._remote_retirement_due()
    entry = manager._retirement_book()._entries["s1"]
    assert entry.attempts == 1
    assert manager._remote_retirement_due(entry.due)
    assert manager.released == []


@pytest.mark.asyncio
async def test_a_retry_confirms_and_retires_exactly_that_record(
    manager: Any, far_side: dict[str, Any],
) -> None:
    rec = _record()
    manager._host_index.register(rec)
    far_side["state"] = "pending"
    manager._reap_host_record(rec, "test reap")
    await _settle(manager)

    far_side["state"] = "gone"
    _make_due(manager)
    assert await manager.retry_remote_retirements() == 1
    await _settle(manager)

    assert manager._host_index.get("s1") is None
    assert manager.released == ["s1"]
    assert manager._retirement_book()._entries == {}
    assert len(far_side["commands"]) == 2 and all(map(_nonce_of, far_side["commands"]))


@pytest.mark.asyncio
async def test_attempts_are_capped_per_exact_launch_and_a_prune_does_not_reset_them(
    manager: Any, far_side: dict[str, Any],
) -> None:
    rec = _record()
    manager._host_index.register(rec)
    far_side["state"] = "pending"
    manager._reap_host_record(rec, "test reap")
    await _settle(manager)
    for _ in range(_RETRY_ATTEMPTS - 1):
        _make_due(manager)
        assert await manager.retry_remote_retirements() == 1
        await _settle(manager)

    manager._prune_dead_hosts()
    await manager.sweep_stranded_hosts()
    _make_due(manager)

    assert await manager.retry_remote_retirements() == 0
    assert len(far_side["commands"]) == _RETRY_ATTEMPTS
    assert not manager._note_remote_retirement(manager._host_index.get("s1"))
    kept = manager._host_index.get("s1")
    assert kept is not None and is_retiring(kept)


@pytest.mark.asyncio
async def test_an_orphan_retiring_record_is_retried_and_retired(
    manager: Any, far_side: dict[str, Any],
) -> None:
    manager._host_index.register(_retiring(_record()))

    await manager.sweep_stranded_hosts()
    assert manager.heartbeat_work_pending()
    assert await manager.retry_remote_retirements() == 1
    await _settle(manager)

    assert manager._host_index.get("s1") is None
    assert len(far_side["commands"]) == 1


@pytest.mark.asyncio
async def test_startup_notes_a_retiring_remote_record_for_the_heartbeat(
    manager: Any, far_side: dict[str, Any],
) -> None:
    manager._host_index.register(_retiring(_record()))

    assert await manager._finish_interrupted_retirements() == 0
    assert far_side["commands"] == []
    assert is_retiring(manager._host_index.get("s1"))
    assert manager.heartbeat_work_pending()
    assert await manager.retry_remote_retirements() == 1
    await _settle(manager)

    assert manager._host_index.get("s1") is None


@pytest.mark.asyncio
async def test_local_reap_does_not_restore_a_remote_retirement_that_finished(
    manager: Any, far_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    local = _retiring(_record(session_id="local", boundary="local", endpoint={}))
    remote = _retiring(_record())
    manager._host_index.register(local)
    manager._host_index.register(remote)
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    reserve = MagicMock(return_value=True)
    monkeypatch.setattr("agent_bridge.session_host_recovery_outcomes.reserve_retiring_target", reserve)

    def wait_for_exit(_pins: Any, _group: Any = None) -> bool:
        loop.call_soon_threadsafe(entered.set)
        return release.wait(5)

    monkeypatch.setattr("agent_bridge.session_host_launch_fence._kill_pinned", wait_for_exit)
    finish: asyncio.Task[int] = asyncio.create_task(manager._finish_interrupted_retirements())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        manager._note_remote_retirement(remote)
        assert await manager._finish_remote_retirement(remote)
        assert manager._host_index.get(remote.session_id) is None
        assert len(far_side["commands"]) == 1
        reserve.reset_mock()
    finally:
        release.set()
        assert await finish == 1
    reserve.assert_not_called()
    assert remote.session_id not in manager._retirement_book()._entries
    assert manager._host_index.all() == []


@pytest.mark.asyncio
async def test_a_replaced_launch_is_still_stopped_and_its_replacement_kept(
    manager: Any, far_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from agent_bridge.session_status import SessionStatus

    session = _session(manager)
    session.status = SessionStatus.IDLE
    manager._db.create_session("s1", "one", None, "/w", "codespace", "idle", time.time())
    monkeypatch.setattr(manager, "_quiesce_session", AsyncMock(return_value=False))
    old = _retiring(_record())
    replacement = _record(nonce="next-launch", host_pid=950, child_pid=951, created_at=2000.0)
    manager._host_index.register(replacement)

    manager._schedule_remote_reap(old, "test reap")
    await _settle(manager)

    (command,) = far_side["commands"]
    assert _nonce_of(command)
    assert manager._host_index.get("s1") == replacement
    assert manager.released == []
    assert manager._retirement_book()._entries == {}

    # The old launch's expected fence refusal must not poison the replacement's
    # local baseline; ending the replacement afterward still succeeds cleanly.
    await manager.end_session("s1")
    assert len(far_side["commands"]) == 2
    assert hashlib.sha256(b"next-launch").hexdigest() in far_side["commands"][1]
    assert _other_writer(manager).get("s1") is None
    assert "s1" not in manager._sessions


@pytest.mark.asyncio
async def test_a_readopted_far_side_host_is_not_stopped(
    manager: Any, far_side: dict[str, Any],
) -> None:
    old = _retiring(_record())
    readopted = _record(created_at=2000.0)
    manager._host_index.register(readopted)

    manager._schedule_remote_reap(old, "test reap")
    await _settle(manager)

    assert far_side["commands"] == []
    assert manager._host_index.get("s1") == readopted
    assert manager._retirement_book()._entries == {}


def _other_writer(manager: Any) -> HostIndex:
    """The same durable index as another bridge sees it, bypassing this one's cache."""
    return HostIndex(manager._host_index._path)


@pytest.mark.asyncio
async def test_a_host_readopted_by_another_writer_is_not_stopped(
    manager: Any, far_side: dict[str, Any],
) -> None:
    old = _retiring(_record())
    manager._host_index.register(old)
    readopted = _record(created_at=2000.0)
    _other_writer(manager).register(readopted)
    assert manager._host_index.get("s1") == old  # this bridge has not seen it

    manager._schedule_remote_reap(old, "test reap")
    await _settle(manager)

    assert far_side["commands"] == []
    assert _other_writer(manager).get("s1") == readopted
    assert manager._retirement_book()._entries == {}


@pytest.mark.asyncio
async def test_a_same_launch_readopted_by_another_writer_is_not_stopped(
    manager: Any, far_side: dict[str, Any],
) -> None:
    old = _retiring(_record())
    manager._host_index.register(old)
    # A writer that predates the marker fence rebuilt the same launch: same
    # nonce, PIDs and creation time, so only the cleared marker tells it apart.
    readopted = _record()
    assert launch_identity(readopted) == launch_identity(old)
    _other_writer(manager).register(readopted)

    manager._schedule_remote_reap(old, "test reap")
    await _settle(manager)

    assert far_side["commands"] == []
    assert _other_writer(manager).get("s1") == readopted
    assert manager.released == []
    assert manager._retirement_book()._entries == {}


@pytest.mark.asyncio
async def test_an_in_flight_recovery_cannot_clear_another_writers_retiring_mark(
    manager: Any, far_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _session(manager, SpawnTarget(type="codespace", cwd="/w", codespace={"name": "cs-one"}))
    live = _record(extra={"remote_authority_v2": True})
    manager._host_index.register(live)

    class Spawner:
        async def can_inspect_without_wake(self) -> bool:
            return True

        async def recover_record(self, _session_id: str) -> HostRecord:
            # Another bridge commits a reap decision while this recovery reads
            # the far side, then the recovery rebuilds the very same launch.
            _other_writer(manager).fenced_launch("s1", live, replacement=_retiring(live))
            return replace(live, extra=dict(live.extra))

    monkeypatch.setattr(
        "agent_bridge.session_host.codespace_transport.build_codespace_spawner",
        lambda *_args, **_kwargs: Spawner(),
    )
    assert await manager._recover_remote_host_records(session_ids={"s1"}) == 0

    kept = _other_writer(manager).get("s1")
    assert kept is not None and is_retiring(kept)
    assert launch_identity(kept) == launch_identity(live)
    assert kept.created_at == live.created_at


def test_the_fence_refuses_only_a_replacement_that_clears_the_mark(tmp_path: Path) -> None:
    index = HostIndex(tmp_path / "hosts.json")
    live = _record()
    index.register(live)
    marked = _retiring(live)
    HostIndex(tmp_path / "hosts.json").fenced_launch("s1", live, replacement=marked)

    for expected in (live, marked):
        # A marker clear is refused as ``retiring`` and names the standing row,
        # so a caller keeps that retirement's venue reserved.
        with pytest.raises(HostIndexFenceError, match="retiring") as refused:
            index.fenced_launch("s1", expected, replacement=_record())
        assert is_retiring(refused.value.current)
    with pytest.raises(HostIndexFenceError, match="superseded") as replaced:
        index.fenced_launch("s1", replace(live, nonce="other"), replacement=_record())
    assert is_retiring(replaced.value.current)
    assert is_retiring(HostIndex(tmp_path / "hosts.json").get("s1"))

    # Re-committing the mark and retiring the marked launch on its confirmed
    # stop stay admitted.
    index.fenced_launch("s1", live, replacement=_retiring(_record()))
    index.fenced_launch("s1", live, retire=True, confirmed_stop=True)
    assert HostIndex(tmp_path / "hosts.json").get("s1") is None


def test_only_a_confirmed_stop_removes_a_retiring_record(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    path = tmp_path / "hosts.json"
    index = HostIndex(path)
    live = _record()
    index.register(live)
    index.fenced_launch("s1", live, retire=True)  # an unmarked launch needs no token
    index.register(live)
    # Another writer commits a reap decision after this one read the launch.
    HostIndex(path).fenced_launch("s1", live, replacement=_retiring(live))

    with caplog.at_level(logging.WARNING):
        for _attempt in range(2):
            with pytest.raises(HostIndexFenceError, match="retiring"):
                index.fenced_launch("s1", live, retire=True, allow_absent=True)
            assert index.remove("s1") is False
            assert index.retire_matching("s1", lambda _rec: True) is False
            assert index.prune_dead(lambda _pid: False) == []
    kept = HostIndex(path).get("s1")
    assert kept is not None and is_retiring(kept)
    assert launch_identity(kept) == launch_identity(live)
    refusals = [r for r in caplog.records if "is retiring" in r.getMessage()]
    assert len(refusals) == 1  # once per launch

    index.fenced_launch("s1", live, retire=True, confirmed_stop=True)
    assert HostIndex(path).get("s1") is None
    index.register(_retiring(live))
    remove: Any = index.remove
    with pytest.raises(TypeError):
        remove("s1", confirmed_stop=True)  # a verified stop must name its launch
    assert index.retire_matching("s1", lambda _rec: True, confirmed_stop=True) is True
    assert HostIndex(path).get("s1") is None


@pytest.mark.parametrize("site", ["unchanged launch", "registered replacement"])
@pytest.mark.parametrize("replaced_by", [None, "live", "retiring"])
def test_a_cold_settlement_retires_only_the_launch_whose_exit_it_verified(
    manager: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    site: str, replaced_by: str | None,
) -> None:
    """Both cold-outage settlement sites retire the exact exited launch.

    Another writer indexes a new launch between the exit check and the
    removal: that replacement, live or retiring with its stop unconfirmed,
    keeps its record and settlement stays pending instead of reporting no
    record.
    """
    from zdd import process_exit

    from agent_bridge import cold_outages

    state_file = tmp_path / "host-s1.json"
    state_file.write_text(json.dumps({
        "session_id": "s1", "nonce": "cold-launch",
        "host_pid": 700, "host_process_start_time": "h-700",
        "child_pid": 701, "child_process_start_time": "c-701",
    }))
    rec = _record(
        boundary="local", endpoint={}, state_file=str(state_file), nonce="cold-launch",
        host_pid=700, child_pid=701, owner_generation="gen-1", owner_pid=55,
    )
    manager._host_index.register(rec)
    execution = {
        "host": {"pid": 700, "start_time": "h-700"},
        "child": {"pid": 701, "start_time": "c-701"},
    }
    original = execution if site == "unchanged launch" else {
        "host": {"pid": 600, "start_time": "h-600"},
        "child": {"pid": 601, "start_time": "c-601"},
    }
    row = {
        "outage_id": "o1", "state": "interrupted", "native_session_id": "native",
        "reconnect_evidence_json": None, "execution_json": json.dumps(original),
        "replacement_json": None, "recovery_phase": "launching",
        "recovery_generation": "gen-1", "recovery_pid": 55, "recovery_start_time": "o-55",
    }
    replacement = _record(boundary="local", endpoint={}, nonce="newer-launch", host_pid=800)
    if replaced_by == "retiring":
        replacement = _retiring(replacement)

    def exited(_execution: Any) -> bool:
        if replaced_by is not None:
            # A second writer indexes a new launch after the exit check.
            HostIndex(manager._host_index._path).register(replacement)
        return True

    monkeypatch.setattr(cold_outages, "_exited", exited)
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_a: True)
    session: Any = SimpleNamespace(session_id="s1")

    if replaced_by is None:
        assert cold_outages._record(manager, session, row) is None
        assert HostIndex(manager._host_index._path).get("s1") is None
        return
    with pytest.raises(ValueError, match="changed during settlement"):
        cold_outages._record(manager, session, row)
    kept = HostIndex(manager._host_index._path).get("s1")
    assert kept is not None and launch_identity(kept) == launch_identity(replacement)
    assert is_retiring(kept) is (replaced_by == "retiring")


@pytest.mark.asyncio
async def test_an_unreadable_index_leaves_the_retirement_pending(
    manager: Any, far_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = _retiring(_record())
    manager._host_index.register(old)

    def unreadable(_session_id: str) -> Any:
        raise HostIndexFenceError("read")

    monkeypatch.setattr(manager._host_index, "admit", unreadable)
    manager._schedule_remote_reap(old, "test reap")
    await _settle(manager)

    assert far_side["commands"] == []
    assert manager._retirement_book()._entries["s1"].attempts == 1
    assert manager._host_index.get("s1") == old
    assert manager.released == []


@pytest.mark.asyncio
async def test_a_replacement_indexed_during_the_resume_stop_keeps_the_resume_pending(
    manager: Any, far_side: dict[str, Any],
) -> None:
    session = _session(manager)
    old = _retiring(_record())
    manager._host_index.register(old)
    assert manager._note_remote_retirement(old)
    replacement = _record(nonce="next-launch", host_pid=950, child_pid=951, created_at=2000.0)
    far_side["during"] = lambda: _other_writer(manager).register(replacement)

    async with launch_lock_scope(session):
        with pytest.raises(LaunchFencePendingError):
            await manager._admit_relaunch(session)

    (command,) = far_side["commands"]
    assert _nonce_of(command)
    assert _other_writer(manager).get("s1") == replacement
    assert manager.released == []
    assert manager._retirement_book().pending(old)


@pytest.mark.asyncio
async def test_a_record_without_an_endpoint_is_retired_at_once(
    manager: Any, far_side: dict[str, Any],
) -> None:
    rec = _record(endpoint={})
    manager._host_index.register(rec)

    manager._reap_host_record(rec, "test reap")

    assert not manager._remote_reap_tasks
    assert manager._host_index.get("s1") is None
    assert far_side["commands"] == []


def test_a_reap_without_a_running_loop_waits_for_the_heartbeat(
    manager: Any, far_side: dict[str, Any],
) -> None:
    rec = _record()
    manager._host_index.register(rec)

    manager._reap_host_record(rec, "test reap")

    kept = manager._host_index.get("s1")
    assert kept is not None and is_retiring(kept)
    assert manager._remote_retirement_due() and manager.heartbeat_work_pending()

    async def heartbeat() -> int:
        started: int = await manager.retry_remote_retirements()
        await _settle(manager)
        return started

    assert asyncio.run(heartbeat()) == 1
    assert manager._host_index.get("s1") is None
    assert len(far_side["commands"]) == 1


@pytest.mark.asyncio
async def test_a_detached_retirement_waits_for_the_reaping_operations_lock(
    manager: Any, far_side: dict[str, Any],
) -> None:
    session = _session(manager)
    rec = _record()
    manager._host_index.register(rec)

    async with launch_lock_scope(session):
        manager._reap_host_record(rec, "test reap")
        await asyncio.sleep(0.05)
        assert far_side["commands"] == []
    await _settle(manager)

    assert len(far_side["commands"]) == 1
    assert manager._host_index.get("s1") is None


@pytest.mark.asyncio
async def test_the_heartbeat_leaves_a_busy_sessions_retirement_alone(
    manager: Any, far_side: dict[str, Any],
) -> None:
    session = _session(manager)
    manager._note_remote_retirement(_retiring(_record()))
    held, release = asyncio.Event(), asyncio.Event()

    async def operation() -> None:
        async with launch_lock_scope(session):
            held.set()
            await release.wait()

    task = asyncio.create_task(operation())
    await held.wait()
    try:
        assert await manager.retry_remote_retirements() == 0
    finally:
        release.set()
        await task
    assert await manager.retry_remote_retirements() == 1
    await _settle(manager)
    assert len(far_side["commands"]) == 1


@pytest.mark.asyncio
async def test_resume_confirms_a_retiring_launch_and_never_adopts_it(
    manager: Any, far_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _session(manager)
    rec = _retiring(_record())
    manager._host_index.register(rec)
    rebuild = AsyncMock(return_value=0)
    monkeypatch.setattr(manager, "_recover_remote_host_records", rebuild)
    for _ in range(_RETRY_ATTEMPTS):  # background attempts exhausted
        manager._retirement_book().note(rec)
        manager._retirement_book().settle(rec, done=False, now=0.0)
    assert not manager._retirement_book().note(rec)
    far_side["state"] = "pending"

    async with launch_lock_scope(session):
        with pytest.raises(RemoteHostRecoveryPendingError):
            await manager._try_reattach_live_host(session)
    assert manager._host_index.get("s1") == rec

    far_side["state"] = "gone"
    async with launch_lock_scope(session):
        assert not await manager._try_reattach_live_host(session)

    assert manager._host_index.get("s1") is None
    assert manager.released == ["s1"]
    assert manager._retirement_book().note(rec)  # the exhausted mark is cleared


@pytest.mark.asyncio
@pytest.mark.parametrize("retiring", [False, True])
async def test_recovery_never_rebuilds_a_retiring_launch(
    manager: Any, monkeypatch: pytest.MonkeyPatch, retiring: bool,
) -> None:
    class Rebuilt(Exception):
        pass

    def build(*_args: Any, **_kwargs: Any) -> Any:
        raise Rebuilt

    monkeypatch.setattr(
        "agent_bridge.session_host.codespace_transport.build_codespace_spawner", build,
    )
    _session(manager, SpawnTarget(type="codespace", cwd="/w", codespace={"name": "cs-one"}))
    rec = _record(extra={"remote_authority_v2": True})
    manager._host_index.register(_retiring(rec) if retiring else rec)

    if retiring:
        assert await manager._recover_remote_host_records(session_ids={"s1"}) == 0
    else:
        with pytest.raises(Rebuilt):
            await manager._recover_remote_host_records(session_ids={"s1"})


def _install_handles(manager: Any, events: list[str], tag: str) -> tuple[Any, Any]:
    """A forward and a relay supervisor this daemon holds; ``events`` logs their teardown."""
    forward = SimpleNamespace(_proc=SimpleNamespace(
        returncode=None, kill=lambda: events.append(f"{tag}-forward"),
    ))
    relay = SimpleNamespace(stop_nowait=lambda: events.append(f"{tag}-relay"))
    manager._forwards["s1"] = forward
    manager._relays["s1"] = [relay]
    return forward, relay


@pytest.mark.asyncio
@pytest.mark.parametrize("marked_by", ["startup", "another_writer"])
async def test_the_heartbeat_stops_this_daemons_handles_before_releasing_targets(
    manager: Any, far_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch, marked_by: str,
) -> None:
    events: list[str] = []
    monkeypatch.setattr(manager, "_release_launch_targets", lambda _sid: events.append("release"))
    _install_handles(manager, events, "old")
    marked = _retiring(_record())
    if marked_by == "startup":
        manager._host_index.register(marked)
        await manager._finish_interrupted_retirements()
    else:
        manager._host_index.register(_record())
        _other_writer(manager).register(marked)
        assert manager._note_remote_retirement(marked)
    far_side["during"] = lambda: events.append("stop")

    assert await manager.retry_remote_retirements() == 1
    await _settle(manager)

    assert events == ["old-relay", "old-forward", "stop", "release"]
    assert "s1" not in manager._forwards and "s1" not in manager._relays
    assert _other_writer(manager).get("s1") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["admit_relaunch", "reattach"])
async def test_a_resume_stops_this_daemons_handles_before_releasing_targets(
    manager: Any, far_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch, entry: str,
) -> None:
    events: list[str] = []
    monkeypatch.setattr(manager, "_release_launch_targets", lambda _sid: events.append("release"))
    session = _session(manager)
    _install_handles(manager, events, "old")
    manager._host_index.register(_retiring(_record()))
    far_side["during"] = lambda: events.append("stop")

    async with launch_lock_scope(session):
        if entry == "admit_relaunch":
            assert await manager._admit_relaunch(session) is None
        else:
            assert not await manager._try_reattach_live_host(session)

    assert events == ["old-relay", "old-forward", "stop", "release"]
    assert "s1" not in manager._forwards and "s1" not in manager._relays
    assert manager._host_index.get("s1") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["heartbeat", "resume"])
async def test_a_replacements_handles_installed_during_the_stop_are_kept(
    manager: Any, far_side: dict[str, Any], entry: str,
) -> None:
    events: list[str] = []
    session = _session(manager) if entry == "resume" else None
    _install_handles(manager, events, "old")
    old = _retiring(_record())
    manager._host_index.register(old)
    installed: list[Any] = []
    far_side["during"] = lambda: installed.extend(_install_handles(manager, events, "new"))

    if session is not None:
        async with launch_lock_scope(session):
            assert await manager._admit_relaunch(session) is None
    else:
        manager._schedule_remote_reap(old, "test reap")
        await _settle(manager)

    forward, relay = installed
    assert events == ["old-relay", "old-forward"]
    assert manager._forwards["s1"] is forward
    assert manager._relays["s1"] == [relay]


@pytest.mark.asyncio
@pytest.mark.parametrize("standing", ["absent", "replacement", "readopted"])
async def test_handles_are_left_alone_unless_the_retiring_launch_still_stands(
    manager: Any, far_side: dict[str, Any], standing: str,
) -> None:
    events: list[str] = []
    forward, relay = _install_handles(manager, events, "current")
    old = _retiring(_record())
    if standing == "replacement":
        _other_writer(manager).register(
            _record(nonce="next-launch", host_pid=950, child_pid=951, created_at=2000.0),
        )
    elif standing == "readopted":
        _other_writer(manager).register(_record())

    manager._schedule_remote_reap(old, "test reap")
    await _settle(manager)

    assert events == []
    assert manager._forwards["s1"] is forward
    assert manager._relays["s1"] == [relay]


@pytest.mark.asyncio
async def test_an_unreadable_index_leaves_the_resumes_handles_and_targets_alone(
    manager: Any, far_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    session = _session(manager)
    forward, relay = _install_handles(manager, events, "old")
    old = _retiring(_record())
    manager._host_index.register(old)

    def unreadable(_session_id: str) -> Any:
        raise HostIndexFenceError("read")

    monkeypatch.setattr(manager._host_index, "admit", unreadable)
    async with launch_lock_scope(session):
        with pytest.raises(RemoteHostRecoveryPendingError):
            await manager._try_reattach_live_host(session)

    assert events == [] and far_side["commands"] == []
    assert manager._forwards["s1"] is forward and manager._relays["s1"] == [relay]
    assert manager._host_index.get("s1") == old
    assert manager.released == []


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["admit_relaunch", "reattach"])
@pytest.mark.parametrize("fresh", ["same_launch", "rebuilt", "still_retiring"])
async def test_a_resume_never_stops_a_host_another_writer_readopted(
    manager: Any, far_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
    entry: str, fresh: str,
) -> None:
    events: list[str] = []
    monkeypatch.setattr(manager, "_release_launch_targets", lambda _sid: events.append("release"))
    session = _session(manager)
    forward, relay = _install_handles(manager, events, "old")
    old = _retiring(_record())
    manager._host_index.register(old)
    second_writer = {
        "same_launch": _record(),  # the same launch, its marker cleared
        "rebuilt": _record(created_at=2000.0),  # the same far-side Host, rebuilt
        "still_retiring": _retiring(_record()),  # negative: the marker stands
    }[fresh]
    far_side["during"] = lambda: events.append("stop")

    if entry == "admit_relaunch":
        # The re-adoption lands after the resume's first strict read admitted
        # the retiring row, before the retirement's own read.
        admit = manager._host_index.admit
        reads: list[str] = []

        def admit_then_readopt(session_id: str) -> Any:
            row = admit(session_id)
            if not reads:
                _other_writer(manager).register(second_writer)
            reads.append(session_id)
            return row

        monkeypatch.setattr(manager._host_index, "admit", admit_then_readopt)
    else:
        # Reattach starts from this daemon's cache, which has not seen it.
        _other_writer(manager).register(second_writer)
        assert manager._host_index.get("s1") == old

    async def resume() -> None:
        async with launch_lock_scope(session):
            if entry == "admit_relaunch":
                assert await manager._admit_relaunch(session) is None
            else:
                assert not await manager._try_reattach_live_host(session)

    if fresh == "still_retiring":
        await resume()
        assert events == ["old-relay", "old-forward", "stop", "release"]
        assert _other_writer(manager).get("s1") is None
        return

    with pytest.raises(LaunchFencePendingError):
        await resume()

    assert far_side["commands"] == []
    assert events == []
    assert manager._forwards["s1"] is forward and manager._relays["s1"] == [relay]
    assert _other_writer(manager).get("s1") == second_writer
    # The resume stays pending; the next one is handed the live launch to reattach.
    async with launch_lock_scope(session):
        assert await manager._admit_relaunch(session) == second_writer


def _relaunch_stop(far_side: dict[str, Any], manager: Any, rec: HostRecord, how: str) -> list[Any]:
    """Make the far-side stop answer ``how``; record what was durable when it ran."""
    seen: list[Any] = []

    def during() -> None:
        seen.append((_other_writer(manager).get("s1"), manager._retirement_book().pending(rec)))
        if how == "lost_response":
            raise ConnectionError("the stop's response was lost")
        if how == "interrupted":
            raise asyncio.CancelledError

    far_side["state"] = "pending"
    far_side["during"] = during
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["unconfirmed", "lost_response"])
async def test_a_relaunch_commits_the_far_side_retirement_before_stopping_it(
    manager: Any, far_side: dict[str, Any], how: str,
) -> None:
    session = _session(manager)
    events: list[str] = []
    _install_handles(manager, events, "old")
    rec = _record()
    manager._host_index.register(rec)
    seen = _relaunch_stop(far_side, manager, rec, how)

    async with launch_lock_scope(session):
        with pytest.raises(LaunchFencePendingError):
            await manager._retire_before_owned_spawn(session)

    # The retiring intent and its retry obligation were durable before the
    # stop was asked for, and this daemon's handles were already stopped.
    ((durable, noted),) = seen
    assert durable is not None and is_retiring(durable) and noted
    assert launch_identity(durable) == launch_identity(rec)
    assert sorted(events) == ["old-forward", "old-relay"]
    kept = manager._host_index.get("s1")
    assert kept is not None and is_retiring(kept)
    assert manager._retirement_book()._entries["s1"].attempts == 1
    assert not manager._remote_retirement_due() and manager.released == []

    far_side.pop("during")
    far_side["state"] = "gone"
    _make_due(manager)
    assert await manager.retry_remote_retirements() == 1
    await _settle(manager)

    assert manager._host_index.get("s1") is None
    assert manager.released == ["s1"]
    assert len(far_side["commands"]) == 2 and all(map(_nonce_of, far_side["commands"]))


@pytest.mark.asyncio
async def test_an_interrupted_relaunch_retirement_is_finished_and_never_adopted(
    manager: Any, far_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _session(manager)
    rec = _record()
    manager._host_index.register(rec)
    _relaunch_stop(far_side, manager, rec, "interrupted")
    async with launch_lock_scope(session):
        with pytest.raises(asyncio.CancelledError):
            await manager._retire_before_owned_spawn(session)

    # A new daemon: its retirement book starts empty.
    vars(manager).pop("_remote_retirements")
    monkeypatch.setattr(manager, "_recover_remote_host_records", AsyncMock(return_value=0))
    assert await manager._finish_interrupted_retirements() == 0
    assert manager._retirement_book().pending(rec)
    far_side.pop("during")
    far_side["state"] = "gone"

    async with launch_lock_scope(session):
        assert not await manager._try_reattach_live_host(session)

    assert manager._host_index.get("s1") is None
    assert manager.released == ["s1"]
    assert not manager._retirement_book().pending(rec)
    assert len(far_side["commands"]) == 2 and all(map(_nonce_of, far_side["commands"]))


@pytest.mark.asyncio
async def test_a_relaunch_retires_a_far_side_launch_without_an_endpoint_at_once(
    manager: Any, far_side: dict[str, Any],
) -> None:
    session = _session(manager)
    manager._host_index.register(_record(endpoint={}))

    async with launch_lock_scope(session):
        await manager._retire_before_owned_spawn(session)

    assert manager._host_index.get("s1") is None
    assert manager.released == ["s1"] and far_side["commands"] == []


# An explicit stop's reap (``contain_errors``) and an end's reap share
# :meth:`_reap_remote_launch`; both commit the retirement before the stop.
_REAP_CALLERS = {"stop": {"contain_errors": True}, "end": {"kind": "Remote"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", sorted(_REAP_CALLERS))
@pytest.mark.parametrize("how", ["unconfirmed", "lost_response"])
async def test_a_stop_or_end_commits_the_far_side_retirement_before_stopping_it(
    manager: Any, far_side: dict[str, Any], caller: str, how: str,
) -> None:
    session = _session(manager)
    events: list[str] = []
    _install_handles(manager, events, "old")
    rec = _record()
    manager._host_index.register(rec)
    seen = _relaunch_stop(far_side, manager, rec, how)

    async with launch_lock_scope(session):
        with pytest.raises(RemoteHostRecoveryPendingError, match="inconclusive"):
            await manager._reap_remote_launch(session, rec, **_REAP_CALLERS[caller])

    ((durable, noted),) = seen
    assert durable is not None and is_retiring(durable) and noted
    assert launch_identity(durable) == launch_identity(rec)
    assert sorted(events) == ["old-forward", "old-relay"]
    kept = manager._host_index.get("s1")
    assert kept is not None and is_retiring(kept)
    assert manager._retirement_book()._entries["s1"].attempts == 1
    assert not manager._remote_retirement_due() and manager.released == []

    far_side.pop("during")
    far_side["state"] = "gone"
    _make_due(manager)
    assert await manager.retry_remote_retirements() == 1
    await _settle(manager)

    assert manager._host_index.get("s1") is None
    assert manager.released == ["s1"]
    assert len(far_side["commands"]) == 2 and all(map(_nonce_of, far_side["commands"]))


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", sorted(_REAP_CALLERS))
async def test_an_interrupted_stop_or_end_retirement_is_finished_and_never_adopted(
    manager: Any, far_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caller: str,
) -> None:
    session = _session(manager)
    rec = _record()
    manager._host_index.register(rec)
    _relaunch_stop(far_side, manager, rec, "interrupted")
    async with launch_lock_scope(session):
        with pytest.raises(asyncio.CancelledError):
            await manager._reap_remote_launch(session, rec, **_REAP_CALLERS[caller])

    assert is_retiring(_other_writer(manager).get("s1"))
    # A new daemon: its retirement book starts empty.
    vars(manager).pop("_remote_retirements")
    monkeypatch.setattr(manager, "_recover_remote_host_records", AsyncMock(return_value=0))
    assert await manager._finish_interrupted_retirements() == 0
    assert manager._retirement_book().pending(rec)
    far_side.pop("during")
    far_side["state"] = "gone"

    async with launch_lock_scope(session):
        assert not await manager._try_reattach_live_host(session)

    assert manager._host_index.get("s1") is None
    assert manager.released == ["s1"]
    assert not manager._retirement_book().pending(rec)
    assert len(far_side["commands"]) == 2 and all(map(_nonce_of, far_side["commands"]))


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", sorted(_REAP_CALLERS))
async def test_a_confirmed_stop_or_end_leaves_the_marked_record_to_its_caller(
    manager: Any, far_side: dict[str, Any], caller: str,
) -> None:
    session = _session(manager)
    rec = _record()
    manager._host_index.register(rec)
    seen = _relaunch_stop(far_side, manager, rec, "unconfirmed")
    far_side["state"] = "gone"

    async with launch_lock_scope(session):
        await manager._reap_remote_launch(session, rec, **_REAP_CALLERS[caller])
        ((durable, noted),) = seen
        assert is_retiring(durable) and noted
        assert not manager._retirement_book().pending(rec)
        settled: list[str] = []
        manager._retire_reaped_record(rec, lambda: settled.append("caller"))

    assert manager._host_index.get("s1") is None
    assert settled == ["caller"] and manager.released == ["s1"]


async def _run_lifecycle_reap(manager: Any, entry: str) -> None:
    if entry == "idle_reap":
        await manager.stop_session("s1", reap_host=True)
    else:
        await manager.end_session("s1")


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["idle_reap", "end_session"])
@pytest.mark.parametrize("fresh", ["same_launch", "rebuilt", "claimed", "unchanged"])
async def test_idle_reap_and_end_read_durably_and_never_stop_a_readopted_host(
    manager: Any, far_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
    entry: str, fresh: str,
) -> None:
    """#15688: both lifecycle paths read strictly from disk before tearing down or stopping."""
    import time
    from agent_bridge.session_status import SessionStatus

    events: list[str] = []
    session = _session(manager)
    session.status = SessionStatus.IDLE
    session.background_recovery_enabled = True
    manager._db.create_session("s1", "one", None, "/w", "codespace", "idle", time.time())
    forward, relay = _install_handles(manager, events, "old")
    # Also attach a stubbed async relay.stop for end_session's handle stop.
    relay.stop = AsyncMock(side_effect=lambda: events.append("old-relay-stop"))
    quiesced: list[str] = []

    async def fake_quiesce(sess: Any, **_kwargs: Any) -> bool:
        quiesced.append(sess.session_id)
        return False

    monkeypatch.setattr(manager, "_quiesce_session", fake_quiesce)
    initial = _retiring(_record()) if fresh == "same_launch" else _record()
    manager._host_index.register(initial)
    if fresh == "same_launch":
        expected_durable = _record()
        _other_writer(manager).register(expected_durable)
    elif fresh == "rebuilt":
        expected_durable = _record(created_at=2000.0)
        _other_writer(manager).register(expected_durable)
    elif fresh == "claimed":
        expected_durable = _other_writer(manager).claim(
            "s1", generation="gen-other", owner_pid=999999, pid_alive=lambda _p: False,
        )
    else:
        expected_durable = initial

    assert manager._host_index.get("s1") == initial  # cache has not seen the other writer

    if fresh == "unchanged":
        await _run_lifecycle_reap(manager, entry)
        assert len(far_side["commands"]) == 1 and _nonce_of(far_side["commands"][0])
        assert _other_writer(manager).get("s1") is None
        if entry == "idle_reap":
            assert session.status is SessionStatus.STOPPED
        else:
            assert "s1" not in manager._sessions
        return

    # Two consecutive attempts must both refuse: HostIndex.admit() refreshes the
    # cache on the first attempt, so the second attempt must not match the
    # re-adopted row against itself (including a foreign owner_generation).
    for _attempt in range(2):
        with pytest.raises(LaunchFencePendingError):
            await _run_lifecycle_reap(manager, entry)

        assert far_side["commands"] == []
        assert quiesced == []
        assert events == []
        assert manager._forwards["s1"] is forward and manager._relays["s1"] == [relay]
        assert manager._sessions.get("s1") is session
        assert session.status is SessionStatus.IDLE
        assert session.background_recovery_enabled is True
        assert _other_writer(manager).get("s1") == expected_durable
        assert manager.released == []

    # Once this daemon legitimately takes ownership again (reattach/claim),
    # updating its adopted launch allows teardown of the owned Host.
    if fresh == "claimed":
        adopted = manager._host_index.claim(
            "s1", generation=manager._generation_id, owner_pid=999998,
            pid_alive=lambda _p: False,
        )
    else:
        adopted = expected_durable
    manager._note_adopted_launch(adopted)
    await _run_lifecycle_reap(manager, entry)
    assert len(far_side["commands"]) == 1 and _nonce_of(far_side["commands"][0])
    assert _other_writer(manager).get("s1") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["idle_reap", "end_session"])
@pytest.mark.parametrize("fresh", ["same_launch", "rebuilt", "claimed"])
async def test_unrelated_session_admission_does_not_hide_readoption_before_first_attempt(
    manager: Any, far_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
    entry: str, fresh: str,
) -> None:
    """An unrelated HostIndex.admit('s2') refreshes the cache without hiding s1's re-adoption."""
    import time
    from agent_bridge.session_status import SessionStatus

    session = _session(manager)
    session.status = SessionStatus.IDLE
    manager._db.create_session("s1", "one", None, "/w", "codespace", "idle", time.time())
    quiesced: list[str] = []

    async def fake_quiesce(sess: Any, **_kwargs: Any) -> bool:
        quiesced.append(sess.session_id)
        return False

    monkeypatch.setattr(manager, "_quiesce_session", fake_quiesce)
    initial = _retiring(_record()) if fresh == "same_launch" else _record()
    manager._host_index.register(initial)
    manager._host_index.register(_record(session_id="s2", nonce="other-session"))
    if fresh == "same_launch":
        expected_durable = _record()
        _other_writer(manager).register(expected_durable)
    elif fresh == "rebuilt":
        expected_durable = _record(created_at=2000.0)
        _other_writer(manager).register(expected_durable)
    else:
        expected_durable = _other_writer(manager).claim(
            "s1", generation="gen-other", owner_pid=999999, pid_alive=lambda _p: False,
        )

    # Unrelated session s2 runs a strict admission, refreshing the entire cache
    # so index.get("s1") now holds expected_durable BEFORE s1's first stop/end.
    assert await manager._admitted_record_off_loop("s2") is not None
    assert manager._host_index.get("s1") == expected_durable

    with pytest.raises(LaunchFencePendingError):
        await _run_lifecycle_reap(manager, entry)

    assert far_side["commands"] == []
    assert quiesced == []
    assert manager._sessions.get("s1") is session
    assert session.status is SessionStatus.IDLE
    assert _other_writer(manager).get("s1") == expected_durable
    assert manager.released == []


@pytest.mark.asyncio
@pytest.mark.parametrize("predecessor", ["dead", "live", "replaced", "replaced_before_claim"])
async def test_dormant_session_end_after_unclean_restart_recovers_only_dead_owner(
    tmp_db: Any, tmp_path: Path, far_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
    predecessor: str,
) -> None:
    """After an unclean restart, explicit end recovers a dead predecessor's unchanged claim."""
    import os
    import time
    from agent_bridge.session_manager import SessionManager
    from agent_bridge.session_status import SessionStatus

    hosts_dir = tmp_path / "restart-hosts"
    HostIndex.provision_root(hosts_dir)
    owner_pid = os.getpid() if predecessor == "live" else 999999
    prior = _record(owner_generation="gen-prior", owner_pid=owner_pid)
    HostIndex(hosts_dir / "index.json").register(prior)

    # Simulate a fresh daemon constructed after an unclean restart (loads prior
    # from disk at HostIndex.__init__, skips dormant session during startup).
    restarted = SessionManager(tmp_db, session_host_state_dir=str(hosts_dir))
    released: list[str] = []
    monkeypatch.setattr(restarted, "_release_launch_targets", released.append)
    monkeypatch.setattr(restarted, "_kill_forward_sync", MagicMock())
    session = _session(restarted)
    session.status = SessionStatus.STOPPED
    session.background_recovery_enabled = False
    tmp_db.create_session("s1", "one", None, "/w", "codespace", "stopped", time.time())
    monkeypatch.setattr(restarted, "_quiesce_session", AsyncMock(return_value=False))

    replacement: HostRecord | None = None
    if predecessor == "replaced":
        replacement = _record(
            created_at=2000.0, owner_generation="gen-prior", owner_pid=999999,
        )
        _other_writer(restarted).register(replacement)
    elif predecessor == "replaced_before_claim":
        replacement = _record(
            created_at=2000.0, owner_generation="gen-prior", owner_pid=999999,
        )
        admit_orig = restarted._admitted_record_off_loop
        injected: list[bool] = []

        async def admit_then_replace(sid: str) -> Any:
            row = await admit_orig(sid)
            if not injected and replacement is not None:
                injected.append(True)
                await asyncio.to_thread(_other_writer(restarted).register, replacement)
            return row

        monkeypatch.setattr(restarted, "_admitted_record_off_loop", admit_then_replace)

    if predecessor == "dead":
        await restarted.end_session("s1")
        assert len(far_side["commands"]) == 1 and _nonce_of(far_side["commands"][0])
        assert _other_writer(restarted).get("s1") is None
        assert "s1" not in restarted._sessions
        return

    for _attempt in range(2):
        with pytest.raises(LaunchFencePendingError):
            await restarted.end_session("s1")
        assert far_side["commands"] == []
        assert restarted._sessions.get("s1") is session
        assert released == []
        if replacement is not None:
            durable = _other_writer(restarted).get("s1")
            assert durable == replacement
            assert durable is not None and durable.owner_generation == "gen-prior"


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["cancel", "shutdown"])
async def test_queued_dead_owner_claim_cancels_before_mutating_on_cancel_or_shutdown(
    tmp_db: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str,
) -> None:
    """Dead-owner claim recovery runs on the index writer and honours cancel/shutdown fences."""
    import threading
    from agent_bridge.session_host.index_writer import IndexJob, run_index_job, shutdown_index_writer
    from agent_bridge.session_manager import SessionManager

    hosts_dir = tmp_path / "writer-hosts"
    HostIndex.provision_root(hosts_dir)
    prior = _record(owner_generation="gen-prior", owner_pid=999999)
    HostIndex(hosts_dir / "index.json").register(prior)
    restarted = SessionManager(tmp_db, session_host_state_dir=str(hosts_dir))

    entered = threading.Event()
    release = threading.Event()
    orig_admit = restarted._host_index.admit

    def blocking_admit(sid: str) -> Any:
        if sid == "blocker":
            entered.set()
            release.wait(timeout=5.0)
            return None
        return orig_admit(sid)

    monkeypatch.setattr(restarted._host_index, "admit", blocking_admit)
    blocker = asyncio.create_task(
        run_index_job(IndexJob(restarted._host_index, "admit", ("blocker",)), "blocker"),
    )
    assert await asyncio.to_thread(entered.wait, 5.0)

    claim_task = asyncio.create_task(restarted._recover_dead_owner_claim("s1", prior))
    await asyncio.sleep(0)  # let claim_task queue behind the running blocker job
    assert not claim_task.done()

    loop = asyncio.get_running_loop()
    try:
        if how == "cancel":
            claim_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await claim_task
            release.set()
            await blocker
        else:
            shutting = loop.run_in_executor(None, shutdown_index_writer, loop)
            await asyncio.sleep(0.05)
            release.set()
            await shutting
            with pytest.raises(RuntimeError, match="index writer shut down"):
                await claim_task
            assert await blocker is None
    finally:
        release.set()

    # The queued dead-owner claim never ran after cancellation or shutdown.
    durable = _other_writer(restarted).get("s1")
    assert durable == prior
    assert durable is not None and durable.owner_generation == "gen-prior"


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["idle_reap", "end_session"])
async def test_idle_reap_and_end_refuse_same_launch_readoption_during_quiesce(
    manager: Any, far_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch, entry: str,
) -> None:
    """A same-launch re-adoption (clearing retiring) during quiesce never stops the Host."""
    import time
    from agent_bridge.session_status import SessionStatus

    session = _session(manager)
    session.status = SessionStatus.IDLE
    manager._db.create_session("s1", "one", None, "/w", "codespace", "idle", time.time())
    old = _retiring(_record())
    readopted = _record()
    manager._host_index.register(old)

    async def quiesce_then_readopt(_sess: Any, **_kwargs: Any) -> bool:
        _other_writer(manager).register(readopted)
        return False

    monkeypatch.setattr(manager, "_quiesce_session", quiesce_then_readopt)

    for _attempt in range(2):
        with pytest.raises(LaunchFencePendingError):
            await _run_lifecycle_reap(manager, entry)

        assert far_side["commands"] == []
        assert manager._sessions.get("s1") is session
        assert session.status is SessionStatus.IDLE
        assert _other_writer(manager).get("s1") == readopted
        assert manager.released == []


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["idle_reap", "end_session"])
async def test_idle_reap_and_end_retain_state_when_durable_index_is_unreadable(
    manager: Any, far_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch, entry: str,
) -> None:
    """Unreadable durable index stays pending before teardown even with a cached record."""
    import time
    from agent_bridge.session_status import SessionStatus

    events: list[str] = []
    session = _session(manager)
    session.status = SessionStatus.IDLE
    session.background_recovery_enabled = True
    manager._db.create_session("s1", "one", None, "/w", "codespace", "idle", time.time())
    forward, relay = _install_handles(manager, events, "old")
    relay.stop = AsyncMock(side_effect=lambda: events.append("old-relay-stop"))
    quiesced: list[str] = []

    async def fake_quiesce(sess: Any, **_kwargs: Any) -> bool:
        quiesced.append(sess.session_id)
        return False

    monkeypatch.setattr(manager, "_quiesce_session", fake_quiesce)
    rec = _record()
    manager._host_index.register(rec)
    manager._host_index._path.write_text("{corrupt", encoding="utf-8")
    assert manager._host_index.get("s1") == rec  # cache still looks valid

    with pytest.raises(LaunchFencePendingError):
        await _run_lifecycle_reap(manager, entry)

    assert far_side["commands"] == []
    assert quiesced == []
    assert events == []
    assert manager._forwards["s1"] is forward and manager._relays["s1"] == [relay]
    assert manager._sessions.get("s1") is session
    assert session.status is SessionStatus.IDLE
    assert session.background_recovery_enabled is True
    assert manager.released == []

