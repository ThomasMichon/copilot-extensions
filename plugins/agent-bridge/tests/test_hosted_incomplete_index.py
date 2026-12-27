"""Admission retains positive evidence of the original hosted launch only."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_bridge import hosted_cleanup_pending as ledger
from agent_bridge import hosted_transport_launch as launch
from agent_bridge.db import Database
from agent_bridge.hosted_transport_launch import HostedLaunchCustody
from agent_bridge.hosted_transport_prepare import _UNSETTLED, settle_local_launch_for_admission
from agent_bridge.session_host.host_index import HostRecord
from agent_bridge.session_host import index_writer
from agent_bridge.session_host.pinned_host import PinnedSpawnedHost
from agent_bridge.session_manager import SessionManager

SID = "fixture-session"
NONCE = "fixture-launch"


def manager_at(tmp_path: Path) -> SessionManager:
    return SessionManager(Database(tmp_path / "bridge.db"), session_host_state_dir=str(tmp_path / "hosts"))


@pytest.fixture
def retained(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> HostedLaunchCustody:
    monkeypatch.setattr(ledger, "_directory", lambda: tmp_path / "cleanup")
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
async def test_index_replacement_before_retirement_cannot_authorize_a_signal(
    retained: HostedLaunchCustody, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    manager = manager_at(tmp_path)
    index = manager._host_index
    assert index is not None
    index.register(HostRecord(
        SID, 1234, 123, 124, nonce=NONCE,
        extra={"host_process_start": "original-host", "child_process_start": "original-child"},
    ))
    replacement = HostRecord(SID, 1234, 123, 125, nonce="replacement")
    mark = launch.mark_index_retiring

    def replace_and_mark(*args: Any, **kwargs: Any) -> Any:
        index.register(replacement)
        return mark(*args, **kwargs)

    monkeypatch.setattr(launch, "mark_index_retiring", replace_and_mark)
    monkeypatch.setattr(ledger, "exited", lambda *_args: False)
    monkeypatch.setattr(launch, "signal_pinned", lambda *_args: pytest.fail("ambiguous signal"))
    with pytest.raises(ledger.HostedCleanupPendingError):
        await settle_local_launch_for_admission(manager, SID)
    assert index.admit(SID) == replacement
    assert _UNSETTLED[SID] is retained
    receipt = ledger._read(ledger._path(SID, NONCE))
    assert receipt is not None and receipt["evidence"] == "incomplete-index"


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

    async def settle(*_args: object, require_index: bool) -> None:
        assert require_index
        retained.reaped = {"reaped": True}

    reap = AsyncMock(side_effect=settle)
    monkeypatch.setattr(retained, "reap", reap)
    await settle_local_launch_for_admission(manager, SID)
    assert reap.await_count == int(matching)
    assert not ledger._path(SID, NONCE).exists()
    assert SID not in _UNSETTLED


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
