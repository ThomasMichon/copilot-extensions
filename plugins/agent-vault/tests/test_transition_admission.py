"""Writer exclusion independent of predecessor cleanup and diagnostics."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import NoReturn, cast

import pytest

from agent_vault import service, service_generation as generation
from agent_vault import service_predecessor as predecessor
from agent_vault.rendezvous import Endpoint
from agent_vault.service_handoff import AuthReceiver
from agent_vault.service_connections import VaultConnections


@pytest.mark.parametrize("original_exited", [False, True])
@pytest.mark.parametrize("writer_busy", [False, True])
def test_writer_admission_uses_exclusive_lease_not_predecessor_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, original_exited: bool,
    writer_busy: bool,
) -> None:
    monkeypatch.setattr(service, "run_dir", lambda: tmp_path / "run")
    monkeypatch.setattr(generation, "home_dir", lambda: tmp_path)
    monkeypatch.setattr(generation, "selected", lambda: True)
    monkeypatch.setattr(generation, "read_endpoint", lambda _: SimpleNamespace(pid=os.getpid()))

    def controller() -> generation.ServiceGeneration:
        return generation.ServiceGeneration(
            cast(service.VaultService, SimpleNamespace()),
            cast(VaultConnections, SimpleNamespace()), [], [],
        )

    incoming = controller()
    incoming.hooks_started = True
    incoming.aliases_after_exit = True
    custody = object()
    original = SimpleNamespace(
        custody=custody, recover=lambda: False, exited=lambda: original_exited,
    )
    incoming.predecessor = cast(predecessor.Predecessor, original)
    incumbent = controller()
    if writer_busy:
        incumbent.writer.acquire()
    try:
        asyncio.run(incoming.tick())
        assert incoming.has_writer is (not writer_busy)
        assert original.custody is custody
        assert asyncio.run(incoming._recover_predecessors()) is False
    finally:
        if incoming.has_writer:
            incoming.writer.release()
        if writer_busy:
            incumbent.writer.release()


@pytest.mark.parametrize("writer_busy", [False, True])
def test_unowned_discovery_pid_does_not_veto_writer_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer_busy: bool,
) -> None:
    monkeypatch.setattr(service, "run_dir", lambda: tmp_path / "run")
    monkeypatch.setattr(generation, "home_dir", lambda: tmp_path)
    monkeypatch.setattr(generation, "pid_alive", lambda _: True)
    incoming = generation.ServiceGeneration(
        cast(service.VaultService, SimpleNamespace()),
        cast(VaultConnections, SimpleNamespace()), [], [],
    )
    incoming.previous = cast(Endpoint, SimpleNamespace(pid=os.getpid()))
    incoming.legacy_predecessor = True
    incoming.predecessor_retirement = "refused-owner"
    incumbent = generation.ServiceGeneration(
        cast(service.VaultService, SimpleNamespace()),
        cast(VaultConnections, SimpleNamespace()), [], [],
    )
    if writer_busy:
        incumbent.writer.acquire()
    try:
        assert incoming._take_writer() is (not writer_busy)
        if writer_busy:
            assert not incoming.has_writer
            incumbent.writer.release()
            writer_busy = False
            assert incoming._take_writer()
    finally:
        if incoming.has_writer:
            incoming.writer.release()
        if writer_busy:
            incumbent.writer.release()


def _gated_incoming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, alive: list[bool],
    closed: list[bool],
) -> generation.ServiceGeneration:
    monkeypatch.setattr(service, "run_dir", lambda: tmp_path / "run")
    monkeypatch.setattr(generation, "home_dir", lambda: tmp_path)
    monkeypatch.setattr(generation, "selected", lambda: True)
    monkeypatch.setattr(generation, "pid_alive", lambda _: alive[0])
    monkeypatch.setattr(generation, "read_endpoint", lambda _: SimpleNamespace(pid=os.getpid()))
    incoming = generation.ServiceGeneration(
        cast(service.VaultService, SimpleNamespace(_runtime_can_work=False)),
        cast(VaultConnections, SimpleNamespace()), [], [],
    )
    incoming.previous = cast(Endpoint, SimpleNamespace(pid=os.getpid() + 1))
    incoming.aliases_after_exit = True
    incoming.predecessor_retirement = "grace"
    incoming.predecessor_deadline = time.monotonic() + 30

    async def close_handoff() -> None:
        closed[0] = True

    monkeypatch.setattr(incoming, "close_handoff", close_handoff)
    monkeypatch.setattr(incoming, "_publish_writer_pid", lambda: False)
    return incoming


def test_captured_legacy_writer_outside_lease_is_excluded_until_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    alive, closed = [True], [False]
    incoming = _gated_incoming(tmp_path, monkeypatch, alive=alive, closed=closed)
    exited = [False]
    incoming.predecessor = cast(predecessor.Predecessor, SimpleNamespace(
        custody=None, exited=lambda: exited[0],
    ))
    try:
        asyncio.run(incoming.tick())
        assert incoming.has_writer and not closed[0]
        assert incoming.service._runtime_can_work is False
        # Grace expiry with refused retirement (live backend work) keeps exclusion.
        incoming.predecessor_deadline = time.monotonic() - 1
        incoming.predecessor_retirement = "refused-live-workers"
        assert incoming._legacy_writer_pending()
        asyncio.run(incoming.tick())
        assert not closed[0]
        exited[0] = True
        asyncio.run(incoming.tick())
        assert closed[0]
    finally:
        if incoming.has_writer:
            incoming.writer.release()


def test_successor_waits_for_donor_auth_sent_after_lease_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    alive, closed = [True], [False]
    incoming = _gated_incoming(tmp_path, monkeypatch, alive=alive, closed=closed)
    done = [False]
    released = [True]
    incoming.receiver = cast(AuthReceiver, SimpleNamespace(
        task=SimpleNamespace(done=lambda: done[0]),
        writer_released=lambda: released[0],
    ))
    try:
        # Donor released the lease, so the lease is free, but auth is still in flight.
        asyncio.run(incoming.tick())
        assert incoming.has_writer and not closed[0]
        done[0] = True
        asyncio.run(incoming.tick())
        assert closed[0]
    finally:
        if incoming.has_writer:
            incoming.writer.release()


def test_captured_donor_released_after_grace_still_gets_settle_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    alive, closed = [True], [False]
    incoming = _gated_incoming(tmp_path, monkeypatch, alive=alive, closed=closed)
    incoming.predecessor_deadline = time.monotonic() - 1
    incoming.predecessor_retirement = "refused-live-workers"
    incoming.predecessor = cast(predecessor.Predecessor, SimpleNamespace(
        custody=None, exited=lambda: False,
    ))
    done = [False]
    incoming.receiver = cast(AuthReceiver, SimpleNamespace(
        task=SimpleNamespace(done=lambda: done[0]), writer_released=lambda: True,
    ))
    try:
        asyncio.run(incoming.tick())
        assert incoming.has_writer and not closed[0]
        assert incoming._handoff_pending()
        done[0] = True
        asyncio.run(incoming.tick())
        assert closed[0]
    finally:
        if incoming.has_writer:
            incoming.writer.release()


def test_uncaptured_donor_handoff_wait_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    alive, closed = [True], [False]
    incoming = _gated_incoming(tmp_path, monkeypatch, alive=alive, closed=closed)
    incoming.receiver = cast(AuthReceiver, SimpleNamespace(
        task=SimpleNamespace(done=lambda: False), writer_released=lambda: False,
    ))
    try:
        asyncio.run(incoming.tick())
        assert incoming.has_writer and not closed[0]
        incoming.writer_acquired_at -= generation.HANDOFF_SETTLE_SECONDS + 1
        asyncio.run(incoming.tick())
        assert closed[0]
    finally:
        if incoming.has_writer:
            incoming.writer.release()


def test_native_refusal_reports_phase_not_private_error_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    target = predecessor.Predecessor(123, tmp_path, {"birth": "fixture-birth"}, None)
    monkeypatch.setattr(target, "exited", lambda: False)
    monkeypatch.setattr(target, "_owned", lambda _: True)
    monkeypatch.setattr(predecessor, "inspect_instances", lambda _: [])
    error = PermissionError("private credential path must not enter diagnostics")
    setattr(error, "winerror", 5)

    class Custody:
        def __enter__(self) -> None:
            pass

        def pin(self, pid: int, birth: str) -> NoReturn:
            assert (pid, birth) == (123, "fixture-birth")
            raise error

        def close(self) -> None:
            pass

    monkeypatch.setattr(predecessor, "RetirementCustody", lambda _: Custody())
    assert target.retire(lambda: True) == "refused-native-retirement"
    assert "phase=native-pin error_type=PermissionError winerror=5" in caplog.text
    assert "private credential" not in caplog.text


def test_writer_publication_retries_after_lease_acquisition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service, "run_dir", lambda: tmp_path / "run")
    monkeypatch.setattr(generation, "home_dir", lambda: tmp_path)
    monkeypatch.setattr(generation, "selected", lambda: True)
    monkeypatch.setattr(generation, "read_endpoint", lambda _: SimpleNamespace(pid=os.getpid()))
    incoming = generation.ServiceGeneration(
        cast(service.VaultService, SimpleNamespace(_runtime_can_work=False)),
        cast(VaultConnections, SimpleNamespace()), [], [],
    )
    incoming.aliases_after_exit = True
    custody = object()
    original = SimpleNamespace(custody=custody, recover=lambda: False, exited=lambda: True)
    incoming.predecessor = cast(predecessor.Predecessor, original)
    publications: list[bool] = []
    startups: list[object] = []

    def publish() -> bool:
        publications.append(incoming.has_writer)
        return len(publications) > 1

    monkeypatch.setattr(incoming, "_publish_writer_pid", publish)
    monkeypatch.setattr(incoming.api, "get_registry", lambda: SimpleNamespace(
        run_startup=lambda *_: startups.append(object()),
    ))
    monkeypatch.setattr(incoming.api, "resolve_context", lambda: SimpleNamespace(
        kpdb=None, group=None, vault_name=None,
    ))
    try:
        asyncio.run(incoming.tick())
        assert incoming.has_writer and not incoming.hooks_started
        assert not incoming.service._runtime_can_work and not startups
        asyncio.run(incoming.tick())
        assert publications == [True, True] and len(startups) == 1
        assert incoming.hooks_started and incoming.service._runtime_can_work
        assert original.custody is custody
        assert asyncio.run(incoming._recover_predecessors()) is False
    finally:
        if incoming.has_writer:
            incoming.writer.release()
