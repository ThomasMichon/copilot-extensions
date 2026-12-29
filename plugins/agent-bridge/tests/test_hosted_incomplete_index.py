"""Admission retains positive evidence of the original hosted launch only."""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_bridge import hosted_cleanup_pending as ledger, local_retirement_evidence
from agent_bridge.db import Database
from agent_bridge.hosted_relaunch import LocalRetirement
from agent_bridge.hosted_transport_launch import HostedLaunchCustody
from agent_bridge.hosted_transport_prepare import (
    _UNSETTLED, settle_local_launch_for_admission, settle_local_launch_for_session_end,
)
from agent_bridge.session_host.host_index import HostIndexFenceError, HostRecord
from agent_bridge.session_host import index_writer
from agent_bridge.session_host.pinned_host import PinnedSpawnedHost
from agent_bridge.session_host_launch_fence import LaunchFencePendingError
from agent_bridge.session_manager import RemoteHostRecoveryPendingError, Session, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget

SID = "fixture-session"
NONCE = "fixture-launch"


def manager_at(tmp_path: Path) -> SessionManager:
    return SessionManager(Database(tmp_path / "bridge.db"), session_host_state_dir=str(tmp_path / "hosts"))


def indexed_host(manager: SessionManager, *, group: bool | None = True) -> HostRecord:
    record = HostRecord(
        SID, 1234, 123, 124, nonce=NONCE, owner_generation=manager._generation_id,
        owner_pid=os.getpid(), extra={
            "hosted_transport": True, "host_process_start": "original-host",
            "child_process_start": "original-child", **({} if group is None else {"host_group_leader": group}),
        },
    )
    index = manager._host_index
    assert index is not None
    index.register(record)
    return record


@pytest.fixture
def retained(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> HostedLaunchCustody:
    monkeypatch.setattr(ledger, "_directory", lambda: tmp_path / "cleanup")
    monkeypatch.setattr(local_retirement_evidence, "_empty_slot_guards", {})
    custody = HostedLaunchCustody()
    custody.spawned = PinnedSpawnedHost(
        local_port=1234, host_pid=123, child_pid=124, protocol_version=1, nonce=NONCE,
        host_start="original-host", child_start="original-child",
    )
    monkeypatch.setitem(_UNSETTLED, SID, custody)
    return custody


@pytest.mark.asyncio
@pytest.mark.parametrize("index_state", ["empty", "unreadable", "replacement", "wrong-child"])
async def test_no_usable_record_preserves_receipt_across_restart_without_reaping(
    retained: HostedLaunchCustody, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, index_state: str,
) -> None:
    manager = manager_at(tmp_path)
    index = manager._host_index
    assert index is not None
    if index_state == "unreadable":
        index._path.write_text("not an index", encoding="utf-8")
    elif index_state in {"replacement", "wrong-child"}:
        index.register(HostRecord(
            SID, 1234, 123, 124, nonce="replacement" if index_state == "replacement" else NONCE,
            extra={"host_process_start": "original-host", "child_process_start": "different-child"},
        ))
    exited: set[int] = set()
    monkeypatch.setattr(ledger, "exited", lambda pid, start: pid in exited)
    reap = AsyncMock(side_effect=AssertionError("admission may not stop an ambiguous Host"))
    monkeypatch.setattr(retained, "reap", reap)

    with pytest.raises(ledger.HostedCleanupPendingError):
        await settle_local_launch_for_admission(manager, SID)
    path = ledger._path(SID, NONCE)
    receipt = json.loads(path.read_text(encoding="utf-8"))
    assert receipt["evidence"] == "incomplete-index"
    assert receipt["processes"] == [
        {"pid": 123, "start": "original-host"}, {"pid": 124, "start": "original-child"},
    ]
    assert _UNSETTLED[SID] is retained
    reap.assert_not_awaited()

    monkeypatch.delitem(_UNSETTLED, SID)
    restarted = manager_at(tmp_path)
    exited.add(123)
    with pytest.raises(ledger.HostedCleanupPendingError):
        await settle_local_launch_for_admission(restarted, SID)
    assert path.exists()
    exited.add(124)
    await settle_local_launch_for_admission(restarted, SID)
    assert not path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["from-empty", "holder", "handle"])
async def test_admission_cannot_accept_a_replacement_without_durable_evidence(
    retained: HostedLaunchCustody, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    change: str,
) -> None:
    manager = manager_at(tmp_path)
    if change == "from-empty":
        monkeypatch.delitem(_UNSETTLED, SID)
    monkeypatch.setattr(ledger, "exited", lambda pid, *_args: pid in {123, 124})
    replacement = HostedLaunchCustody()
    replacement.spawned = PinnedSpawnedHost(
        local_port=1235, host_pid=125, child_pid=126, protocol_version=1, nonce="replacement",
    )
    replacement_reap = AsyncMock(side_effect=AssertionError("replacement lacks durable evidence"))
    monkeypatch.setattr(replacement, "reap", replacement_reap)

    run_job = index_writer.run_index_job

    async def observe_then_change(job: Any, what: str) -> Any:
        result = await run_job(job, what)
        if job.op == "check-incomplete-index":
            if change == "handle":
                retained.spawned = replacement.spawned
            else:
                _UNSETTLED[SID] = replacement
        return result

    monkeypatch.setattr(index_writer, "run_index_job", observe_then_change)
    reap = AsyncMock(side_effect=AssertionError("admission cannot reap"))
    monkeypatch.setattr(retained, "reap", reap)
    with pytest.raises(ledger.HostedCleanupPendingError):
        await settle_local_launch_for_admission(manager, SID)
    assert _UNSETTLED[SID] is (retained if change == "handle" else replacement)
    assert getattr(_UNSETTLED[SID], "spawned") is replacement.spawned
    reap.assert_not_awaited()
    replacement_reap.assert_not_awaited()
    assert not ledger._path(SID, "replacement").exists()


@pytest.mark.asyncio
async def test_receipt_write_failure_does_not_admit_or_discard_custody(
    retained: HostedLaunchCustody, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    def fail(*_args: object) -> None:
        raise OSError("fixture write failure")

    monkeypatch.setattr(ledger, "exited", lambda *_args: False)
    monkeypatch.setattr(ledger, "_write", fail)
    reap = AsyncMock()
    monkeypatch.setattr(retained, "reap", reap)
    with pytest.raises(ledger.HostedCleanupPendingError):
        await settle_local_launch_for_admission(manager_at(tmp_path), SID)
    assert _UNSETTLED[SID] is retained
    reap.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger_available", [False, True])
async def test_stopped_index_writer_keeps_admission_pending(
    retained: HostedLaunchCustody, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ledger_available: bool,
) -> None:
    real = index_writer.index_job_outcome

    async def stopped(job: index_writer.IndexJob | index_writer.LedgerJob) -> tuple[asyncio.Future[Any], bool]:
        if job.op == "admit" or not ledger_available:
            work = asyncio.get_running_loop().create_future()
            work.cancel()
            return work, False
        return await real(job)

    monkeypatch.setattr(index_writer, "index_job_outcome", stopped)
    monkeypatch.setattr(ledger, "exited", lambda *_args: False)
    reap = AsyncMock(side_effect=AssertionError("admission cannot reap"))
    monkeypatch.setattr(retained, "reap", reap)
    with pytest.raises(ledger.HostedCleanupPendingError):
        await settle_local_launch_for_admission(manager_at(tmp_path), SID)
    assert _UNSETTLED[SID] is retained
    reap.assert_not_awaited()
    receipt = ledger._read(ledger._path(SID, NONCE))
    assert (receipt is not None) is ledger_available
    if receipt is not None:
        assert receipt["evidence"] == "incomplete-index"


@pytest.mark.asyncio
async def test_absent_index_and_ledger_do_not_clear_retained_local_retirement(
    retained: HostedLaunchCustody, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    manager = manager_at(tmp_path)
    index = manager._host_index
    assert index is not None
    record = HostRecord(SID, 1234, 123, 124, nonce=NONCE)
    index.register(record)
    owner = LocalRetirement(record)
    monkeypatch.setitem(_UNSETTLED, SID, owner)
    assert index.remove(SID)
    reap = AsyncMock(side_effect=AssertionError("admission cannot reap"))
    monkeypatch.setattr(owner, "reap", reap)
    with pytest.raises(
        ledger.HostedCleanupPendingError, match="LocalRetirement.*existing session owner.*explicit retirement",
    ):
        await settle_local_launch_for_admission(manager, SID)
    assert _UNSETTLED[SID] is owner
    reap.assert_not_awaited()
    assert not ledger._path(SID, NONCE).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("matching", [False, True])
async def test_confirmed_exit_or_matching_index_does_not_create_an_incomplete_receipt(
    retained: HostedLaunchCustody, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, matching: bool,
) -> None:
    manager = manager_at(tmp_path)
    index = manager._host_index
    assert index is not None
    if matching:
        index.register(HostRecord(
            SID, 1234, 123, 124, nonce=NONCE,
            extra={"host_process_start": "original-host", "child_process_start": "original-child"},
        ))
    monkeypatch.setattr(ledger, "exited", lambda *_args: not matching)

    reap = AsyncMock(side_effect=AssertionError("admission cannot reap"))
    monkeypatch.setattr(retained, "reap", reap)
    if matching:
        with pytest.raises(ledger.HostedCleanupPendingError):
            await settle_local_launch_for_admission(manager, SID)
        assert _UNSETTLED[SID] is retained
    else:
        await settle_local_launch_for_admission(manager, SID)
        assert SID not in _UNSETTLED
    reap.assert_not_awaited()
    assert not ledger._path(SID, NONCE).exists()


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="POSIX process group absence observation")
@pytest.mark.asyncio
@pytest.mark.parametrize("pin", ["original-host", None])
@pytest.mark.parametrize("direct_exit", [False, True])
@pytest.mark.parametrize("swap", [False, True])
async def test_known_group_and_holder_are_required_until_admission(
    retained: HostedLaunchCustody, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    pin: str | None, direct_exit: bool, swap: bool,
) -> None:
    manager = manager_at(tmp_path)
    retained.spawned = PinnedSpawnedHost(
        local_port=1234, host_pid=123, child_pid=124, protocol_version=1, nonce=NONCE,
        host_start=pin, child_start="original-child", host_group_leader=True,
    )
    group_absent = False

    def observe_group(group: int, signum: int) -> None:
        assert (group, signum) == (123, 0)
        if group_absent:
            raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", observe_group)
    monkeypatch.setattr(ledger, "exited", lambda *_args: direct_exit)
    monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda _pid: "original-host")
    reap = AsyncMock(side_effect=AssertionError("admission may not stop an ambiguous Host"))
    monkeypatch.setattr(retained, "reap", reap)
    with pytest.raises(ledger.HostedCleanupPendingError):
        await settle_local_launch_for_admission(manager, SID)
    path = ledger._path(SID, NONCE)
    receipt = ledger._read(path)
    assert receipt is not None
    assert receipt["groups"] == [{"pgid": 123, "leader_start": pin}]
    reap.assert_not_awaited()

    group_absent = direct_exit = True
    other = HostedLaunchCustody()
    other_reap = AsyncMock(side_effect=AssertionError("replacement holder is not checked"))
    monkeypatch.setattr(other, "reap", other_reap)
    run_job = index_writer.run_index_job

    async def observe_then_swap(job: Any, what: str) -> Any:
        result = await run_job(job, what)
        if job.op == "check-incomplete-index" and swap:
            _UNSETTLED[SID] = other
        return result

    monkeypatch.setattr(index_writer, "run_index_job", observe_then_swap)
    if swap:
        with pytest.raises(ledger.HostedCleanupPendingError):
            await settle_local_launch_for_admission(manager, SID)
        assert _UNSETTLED[SID] is other
        other_reap.assert_not_awaited()
    else:
        await settle_local_launch_for_admission(manager, SID)
        assert SID not in _UNSETTLED
    assert not path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("group_flag", [None, False])
async def test_restart_cannot_retire_a_surviving_group_hidden_by_the_index(
    retained: HostedLaunchCustody, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    group_flag: bool | None,
) -> None:
    manager = manager_at(tmp_path)
    record = indexed_host(manager, group=group_flag)
    assert isinstance(retained.spawned, PinnedSpawnedHost)
    retained.spawned = replace(retained.spawned, host_group_leader=True)
    group_gone = False
    monkeypatch.setattr(ledger, "exited", lambda *_args: True)
    monkeypatch.setattr(ledger, "group_gone", lambda *_args: group_gone)
    monkeypatch.setattr("agent_bridge.hosted_transport_launch._reap_original_host", lambda *_: None)

    with pytest.raises(ledger.HostedCleanupPendingError):
        await settle_local_launch_for_admission(manager, SID)
    receipt = ledger._read(ledger._path(SID, NONCE))
    assert receipt is not None and receipt["groups"] == [{"pgid": 123, "leader_start": "original-host"}]

    monkeypatch.delitem(_UNSETTLED, SID)
    restarted = manager_at(tmp_path)
    with pytest.raises(LaunchFencePendingError, match=r"\(flush\)"):
        await restarted._reap_launch(record, "synthetic retirement after restart")
    assert restarted._host_index is not None
    assert restarted._host_index.get(SID) is not None
    with pytest.raises(ledger.HostedCleanupPendingError):
        await settle_local_launch_for_admission(restarted, SID)

    group_gone = True
    await restarted._reap_launch(record, "synthetic retirement after group exit")
    assert restarted._host_index.get(SID) is None
    await settle_local_launch_for_admission(restarted, SID)


@pytest.mark.asyncio
@pytest.mark.parametrize("during", [
    "none", "holder", "generation", "ledger", "index", "indexed-replacement", "after-settlement",
])
async def test_background_retirement_publishes_only_to_original_holder_after_verified_exit(
    retained: HostedLaunchCustody, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, during: str,
) -> None:
    manager = manager_at(tmp_path)
    record = indexed_host(manager)
    original = LocalRetirement(record)
    monkeypatch.setitem(_UNSETTLED, SID, original)
    entered, finish = Event(), Event()
    monkeypatch.setattr(ledger, "exited", lambda *_: True)
    monkeypatch.setattr(ledger, "group_gone", lambda *_: True)
    monkeypatch.setattr("agent_bridge.hosted_transport_launch._reap_original_host", lambda *_: None)
    release = ledger.release
    fence = manager._fence_launch

    def pause_release(*args: str) -> bool:
        entered.set()
        assert finish.wait(5)
        return False if during == "ledger" else release(*args)

    def fence_then_fail(*args: Any, **kwargs: Any) -> None:
        if kwargs.get("retire") and during == "index":
            raise LaunchFencePendingError(SID, "flush")
        fence(*args, **kwargs)

    monkeypatch.setattr(ledger, "release", pause_release)
    monkeypatch.setattr(manager, "_fence_launch", fence_then_fail)
    assert manager._schedule_hosted_reap(record, "synthetic background retirement", require_exit=False)
    task, _ = manager._hosted_reap_tasks[SID]
    replacement = LocalRetirement(replace(record, nonce="replacement"))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        with pytest.raises(ledger.HostedCleanupPendingError):
            await settle_local_launch_for_admission(manager, SID)
        assert original.retirement is None
        if during == "holder":
            monkeypatch.setitem(_UNSETTLED, SID, replacement)
        elif during == "generation":
            original.record = replace(record, owner_generation="replacement-owner")
        elif during == "indexed-replacement":
            assert manager._host_index is not None
            await asyncio.to_thread(manager._host_index.register, replacement.record)
    finally:
        finish.set()
        await task

    if during in {"none", "after-settlement"}:
        assert original.retirement is not None and original.retirement.settled
        assert original.retirement.identity.owner_generation == record.owner_generation
        assert original.retirement.identity.host == (123, "original-host")
        assert original.retirement.identity.child == (124, "original-child")
        if during == "none":
            await settle_local_launch_for_admission(manager, SID)
            assert SID not in _UNSETTLED
        else:
            assert manager._host_index is not None
            await asyncio.to_thread(manager._host_index.register, replacement.record)
            with pytest.raises(ledger.HostedCleanupPendingError):
                await settle_local_launch_for_admission(manager, SID)
            assert _UNSETTLED[SID] is original
            current = manager._host_index.get(SID)
            assert current is not None and current.nonce == "replacement"
    else:
        if during in {"ledger", "index", "indexed-replacement"}:
            assert original.retirement is not None and not original.retirement.settled
        else:
            assert original.retirement is None
        assert original.reaped is None and replacement.retirement is None
        with pytest.raises(ledger.HostedCleanupPendingError):
            await settle_local_launch_for_admission(manager, SID)
        assert _UNSETTLED[SID] is (replacement if during == "holder" else original)
        if during == "indexed-replacement":
            assert manager._host_index is not None
            current = manager._host_index.get(SID)
            assert current is not None and current.nonce == "replacement"


@pytest.mark.asyncio
@pytest.mark.parametrize("readable", [True, False])
async def test_failed_ledger_hold_still_requires_readback_after_exact_exit(
    retained: HostedLaunchCustody, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, readable: bool,
) -> None:
    manager = manager_at(tmp_path)
    record = indexed_host(manager)
    holder = LocalRetirement(record)
    monkeypatch.setitem(_UNSETTLED, SID, holder)
    monkeypatch.setattr(ledger, "exited", lambda *_: True)
    monkeypatch.setattr(ledger, "group_gone", lambda *_: True)
    monkeypatch.setattr("agent_bridge.hosted_transport_launch._reap_original_host", lambda *_: None)

    def failed_write(*_: object) -> None:
        raise OSError("fixture ledger write refusal")

    monkeypatch.setattr(ledger, "_write", failed_write)
    if not readable:
        path = ledger._path(SID, NONCE)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("invalid ledger content", encoding="utf-8")
        with pytest.raises(LaunchFencePendingError, match=r"\(flush\)"):
            await manager._reap_launch(record, "synthetic retirement")
    else:
        await manager._reap_launch(record, "synthetic retirement")

    assert holder.retirement is not None and holder.retirement.settled is readable
    assert manager._host_index is not None
    assert (manager._host_index.get(SID) is None) is readable


@pytest.mark.skipif(os.name == "nt", reason="POSIX group leadership is a launch pin")
@pytest.mark.asyncio
async def test_exact_retirement_refuses_changed_group_evidence_before_stopping(
    retained: HostedLaunchCustody, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    manager = manager_at(tmp_path)
    record = indexed_host(manager)
    original = LocalRetirement(record)
    monkeypatch.setitem(_UNSETTLED, SID, original)
    assert manager._host_index is not None
    unproved = replace(record, extra={**record.extra, "host_group_leader": False})
    await asyncio.to_thread(manager._host_index.register, unproved)

    def forbid(*_: object, **__: object) -> None:
        pytest.fail("the changed launch may not start physical retirement")

    monkeypatch.setattr("agent_bridge.session_host_launch_fence.retire_hosted_record", forbid)
    with pytest.raises(LaunchFencePendingError, match=r"\(superseded\)"):
        await manager._reap_launch(record, "stale group evidence")
    assert original.retirement is None and _UNSETTLED[SID] is original
    assert manager._host_index.get(SID) == unproved


@pytest.mark.skipif(os.name == "nt", reason="POSIX group leadership is a launch pin")
@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [None, False])
async def test_background_weakened_row_preserves_original_group_across_restart(
    retained: HostedLaunchCustody, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flag: bool | None,
) -> None:
    manager = manager_at(tmp_path)
    original = LocalRetirement(indexed_host(manager))
    monkeypatch.setitem(_UNSETTLED, SID, original)
    weakened = indexed_host(manager, group=flag)
    monkeypatch.setattr(ledger, "exited", lambda *_: True)
    monkeypatch.setattr(ledger, "group_gone", lambda *_: False)

    def forbid(*_: object, **__: object) -> None:
        pytest.fail("the background pass cannot stop a launch using weakened pins")

    with monkeypatch.context() as patch:
        patch.setattr("agent_bridge.session_host_launch_fence.retire_hosted_record", forbid)
        assert manager._schedule_hosted_reap(weakened, "synthetic weakened background snapshot")
        await manager._hosted_reap_tasks[SID][0]
    assert original.retirement is None and _UNSETTLED[SID] is original
    receipt = ledger._read(ledger._path(SID, NONCE))
    assert receipt is not None and receipt["groups"] == [{"pgid": 123, "leader_start": "original-host"}]
    assert manager._host_index is not None and manager._host_index.get(SID) == weakened

    monkeypatch.delitem(_UNSETTLED, SID)
    restarted = manager_at(tmp_path)
    with pytest.raises(ledger.HostedCleanupPendingError):
        await settle_local_launch_for_admission(restarted, SID)


@pytest.mark.asyncio
@pytest.mark.parametrize("arrival", ["already-indexed", "while-reading-ledger", "after-empty-index"])
async def test_hosted_admission_does_not_clear_holder_beside_indexed_replacement(
    retained: HostedLaunchCustody, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    arrival: str,
) -> None:
    manager = manager_at(tmp_path)
    index = manager._host_index
    assert index is not None
    replacement = HostRecord(SID, 1235, 125, 126, nonce="replacement")
    if arrival == "already-indexed":
        await asyncio.to_thread(index.register, replacement)
    monkeypatch.setattr(ledger, "exited", lambda *_: True)
    run_job = index_writer.run_index_job

    async def ledger_then_index(job: Any, what: str) -> Any:
        result = await run_job(job, what)
        if arrival == "while-reading-ledger" and job.op == "check-incomplete-index":
            await asyncio.to_thread(index.register, replacement)
        return result

    monkeypatch.setattr(index_writer, "run_index_job", ledger_then_index)
    if arrival == "after-empty-index":
        admitted = await settle_local_launch_for_admission(manager, SID)
        assert admitted and SID not in _UNSETTLED
        read_index = manager._admitted_record_off_loop

        async def insert_after_empty_read(sid: str) -> Any:
            row = await read_index(sid)
            if row is None:
                await asyncio.to_thread(index.register, replacement)
            return row

        session = SimpleNamespace(session_id=SID)
        with monkeypatch.context() as patch:
            patch.setattr(manager, "_admitted_record_off_loop", insert_after_empty_read)
            with pytest.raises(LaunchFencePendingError, match=r"\(superseded\)"):
                await manager._retire_before_owned_spawn(session)
        for _ in range(2):
            with pytest.raises(ledger.HostedCleanupPendingError):
                await manager._retire_before_owned_spawn(session)

        assert isinstance(retained.spawned, PinnedSpawnedHost)
        candidate = replace(retained.spawned, nonce="new-launch", host_pid=127, child_pid=128)
        monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda pid: f"start-{pid}")
        with pytest.raises(HostIndexFenceError, match=r"\(superseded\)"):
            await manager._register_host_launch_off_loop(candidate, SID)
        assert index.get(SID) == replacement
        assert await asyncio.to_thread(index.remove, SID)  # Simulate the replacement owner settling its row.
        await manager._register_host_launch_off_loop(candidate, SID)
        assert local_retirement_evidence.empty_slot_guard(SID) is None
        record = index.get(SID)
        assert record is not None and record.nonce == "new-launch"
        return
    with pytest.raises(ledger.HostedCleanupPendingError):
        await settle_local_launch_for_admission(manager, SID)
    assert _UNSETTLED[SID] is retained
    assert index.get(SID) == replacement


@pytest.mark.skipif(os.name == "nt", reason="POSIX group leadership is a launch pin")
@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["gone", "group-survives", "ledger-unreadable", "replacement"])
async def test_explicit_end_can_settle_absent_exact_holder_without_stopping(
    retained: HostedLaunchCustody, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str,
) -> None:
    manager = manager_at(tmp_path)
    record = indexed_host(manager)
    holder = LocalRetirement(record)
    monkeypatch.setitem(_UNSETTLED, SID, holder)
    index = manager._host_index
    assert index is not None and await asyncio.to_thread(index.remove, SID)
    replacement = replace(record, nonce="replacement")
    release = ledger.release

    def observe_release(sid: str, nonce: str) -> bool:
        if outcome == "replacement":
            index.register(replacement)
            assert index.get(sid) == replacement
        return release(sid, nonce)

    def forbid(*_: object, **__: object) -> None:
        pytest.fail("explicit absent-index settlement cannot stop a Host")

    monkeypatch.setattr(ledger, "exited", lambda *_: True)
    monkeypatch.setattr(ledger, "group_gone", lambda *_: outcome != "group-survives")
    monkeypatch.setattr(ledger, "release", observe_release)
    monkeypatch.setattr("agent_bridge.session_host_launch_fence.retire_hosted_record", forbid)
    if outcome == "ledger-unreadable":
        path = ledger._path(SID, NONCE)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("invalid ledger content", encoding="utf-8")
    with pytest.raises(ledger.HostedCleanupPendingError):
        await settle_local_launch_for_admission(manager, SID)
    if outcome == "gone":
        await settle_local_launch_for_session_end(manager, SID, exact=False)
        assert holder.retirement is not None and holder.retirement.settled
        assert SID not in _UNSETTLED
        assert local_retirement_evidence.empty_slot_guard(SID) is not None
    else:
        with pytest.raises(RemoteHostRecoveryPendingError):
            await settle_local_launch_for_session_end(manager, SID, exact=False)
        assert _UNSETTLED[SID] is holder and holder.reaped is None
        if outcome == "replacement":
            assert index.get(SID) == replacement


@pytest.mark.asyncio
@pytest.mark.parametrize("retiring", [False, True])
async def test_resume_admission_refuses_a_pending_holder_before_touching_indexed_launch(
    retained: HostedLaunchCustody, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, retiring: bool,
) -> None:
    manager = manager_at(tmp_path)
    record = indexed_host(manager)
    holder = LocalRetirement(record)
    monkeypatch.setitem(_UNSETTLED, SID, holder)
    assert manager._host_index is not None
    if retiring:
        record = replace(record, extra={**record.extra, "retiring": True})
        await asyncio.to_thread(manager._host_index.register, record)
    retire = AsyncMock(side_effect=AssertionError("resume admission does not own retirement"))
    reattach = AsyncMock(side_effect=AssertionError("resume must not reattach a holder's launch"))
    monkeypatch.setattr(manager, "_finish_retirement", retire)
    monkeypatch.setattr(manager, "_try_reattach_live_host", reattach)
    target = SpawnTarget(type="local", cwd=str(tmp_path), project="example")
    manager.db.create_session(SID, "retained", None, str(tmp_path), "local", "stopped",
                              time.time(), target_json=target.to_json())
    manager.db.update_session_acp_id(SID, "original-native")
    session = Session(SID, "retained", target)
    session.status = SessionStatus.STOPPED
    session.acp_session_id = "original-native"
    monkeypatch.setitem(manager._sessions, SID, session)
    with pytest.raises(ledger.HostedCleanupPendingError):
        await manager.resume_session(SID)
    retire.assert_not_awaited()
    reattach.assert_not_awaited()
    assert _UNSETTLED[SID] is holder and manager._host_index.get(SID) == record


@pytest.mark.skipif(os.name == "nt", reason="POSIX group leadership is a launch pin")
@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["absent-index", "missing-group", "false-group"])
@pytest.mark.parametrize("missing", [None, "host_process_start", "child_process_start"])
async def test_admission_persists_pinned_local_retirement_group_for_restart(
    retained: HostedLaunchCustody, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flag: str,
    missing: str | None,
) -> None:
    manager = manager_at(tmp_path)
    record = indexed_host(manager)
    if missing is not None:
        record = replace(record, extra={k: v for k, v in record.extra.items() if k != missing})
    holder = LocalRetirement(record)
    assert (holder.identity is None) is (missing is not None)
    monkeypatch.setitem(_UNSETTLED, SID, holder)
    assert manager._host_index is not None
    if flag == "absent-index":
        assert await asyncio.to_thread(manager._host_index.remove, SID)
    else:
        indexed_host(manager, group=False if flag == "false-group" else None)
    monkeypatch.setattr(ledger, "exited", lambda *_: True)
    monkeypatch.setattr(ledger, "group_gone", lambda *_: False)
    reap = AsyncMock(side_effect=AssertionError("admission cannot stop or settle the original holder"))
    monkeypatch.setattr(holder, "reap", reap)

    with pytest.raises(ledger.HostedCleanupPendingError):
        await settle_local_launch_for_admission(manager, SID)
    assert _UNSETTLED[SID] is holder and holder.retirement is None
    reap.assert_not_awaited()
    receipt = ledger._read(ledger._path(SID, NONCE))
    leader_start = None if missing == "host_process_start" else "original-host"
    assert receipt is not None and receipt["groups"] == [{"pgid": 123, "leader_start": leader_start}]

    monkeypatch.delitem(_UNSETTLED, SID)
    restarted = manager_at(tmp_path)
    with pytest.raises(ledger.HostedCleanupPendingError):
        await restarted._admit_relaunch(SimpleNamespace(session_id=SID))


@pytest.mark.skipif(os.name == "nt", reason="POSIX group leadership is a launch pin")
@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["gone", "survives", "replacement", "writer"])
@pytest.mark.parametrize("index_present", [True, False])
async def test_explicit_end_settles_matching_incomplete_holder_only_after_observed_exit(
    retained: HostedLaunchCustody, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str,
    index_present: bool,
) -> None:
    manager = manager_at(tmp_path)
    record = indexed_host(manager)
    index = manager._host_index
    assert index is not None
    incomplete = replace(record, extra={k: v for k, v in record.extra.items() if k != "host_process_start"})
    await asyncio.to_thread(index.register, incomplete)
    if not index_present:
        assert await asyncio.to_thread(index.remove, SID)
    holder = LocalRetirement(incomplete)
    assert holder.identity is None
    monkeypatch.setitem(_UNSETTLED, SID, holder)
    monkeypatch.setattr(ledger, "exited", lambda *_: True)
    monkeypatch.setattr(ledger, "group_gone", lambda *_: outcome != "survives")
    stop = AsyncMock(side_effect=AssertionError("observation cannot authorize a stop"))
    monkeypatch.setattr(manager, "_reap_launch", stop)
    replacement = replace(record, nonce="replacement")
    fence = manager._fence_launch_off_loop

    async def inject(*args: Any, **kwargs: Any) -> None:
        if outcome == "replacement":
            await asyncio.to_thread(index.register, replacement)
        if outcome == "writer":
            raise LaunchFencePendingError(SID, "flush")
        await fence(*args, **kwargs)

    monkeypatch.setattr(manager, "_fence_launch_off_loop", inject)
    with pytest.raises(ledger.HostedCleanupPendingError):
        await settle_local_launch_for_admission(manager, SID)
    if outcome == "gone":
        await settle_local_launch_for_session_end(manager, SID, exact=False)
        assert holder.reaped == {"retired": True} and SID not in _UNSETTLED
        assert index.get(SID) is None and local_retirement_evidence.empty_slot_guard(SID) is not None
    else:
        with pytest.raises(RemoteHostRecoveryPendingError):
            await settle_local_launch_for_session_end(manager, SID, exact=False)
        assert holder.reaped is None and _UNSETTLED[SID] is holder
        expected = replacement if outcome == "replacement" else incomplete if index_present else None
        assert index.get(SID) == expected
    stop.assert_not_awaited()
