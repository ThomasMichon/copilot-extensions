from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import self_retire
from agent_worktrees.status_monitor_handover import MonitorHandover


def test_passive_route_visibility_is_not_promotion_authority() -> None:
    state = MonitorHandover(passive=True)
    state.generation = 2
    assert not state.promotion_requested and not state.read_admitted()
    state.reopen()
    assert state.read_admitted()


def test_ready_handoff_latches_even_if_the_successor_dies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    readiness = iter([False, True])
    monkeypatch.setattr(self_retire, "is_superseded", lambda *a, **k: next(readiness))
    state = MonitorHandover(passive=False)
    state.generation = 1
    assert state.read_admitted() and not state.observe(tmp_path, 101)
    assert state.observe(tmp_path, 101) and not state.read_admitted()
    assert state.observe(tmp_path, 101)
    state.reopen()
    assert state.read_admitted()


@pytest.mark.parametrize("error_type", [ValueError, OSError])
def test_discovery_contention_reports_retry_without_unwinding_the_resident(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    error_type: type[Exception],
) -> None:
    from agent_worktrees import runtime_monitor_identity as identity
    from zdd import routing

    def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise error_type("temporary discovery contention")

    monkeypatch.setattr(routing, "routing_lock", unavailable)
    assert not identity.publish_lock(tmp_path / "status-monitor.lock", extra={})
    assert "publication deferred" in caplog.text


def test_strict_discovery_refusal_is_retryable_not_resident_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from agent_worktrees import runtime_monitor_identity as identity
    from zdd import routing

    def refused(*args: Any, **kwargs: Any) -> Any:
        raise routing.ActivePublicationRefused("route read unavailable")

    monkeypatch.setattr(routing, "routing_lock", refused)
    assert not identity.publish_lock(tmp_path / "status-monitor.lock", extra={})
    assert "publication deferred" in caplog.text


def test_installation_cutover_lease_blocks_a_racing_idle_exit(tmp_path: Path) -> None:
    from agent_worktrees import status_monitor_cutover as cutover

    state = MonitorHandover(passive=False)
    held = cutover._acquire_cutover_lock(tmp_path, timeout_s=0)
    try:
        assert state.idle_guard(tmp_path) is None
    finally:
        held.release()
    idle = state.idle_guard(tmp_path)
    assert idle is not None
    idle.release()


@pytest.mark.parametrize("alive,recorded,current,released", [
    (True, "1001", "1002", True),
    (True, "1001", "1001", False),
    (True, "1001", None, False),
    (True, None, "1002", False),
    (False, "1001", None, True),
])
def test_cold_lease_release_requires_dead_successor_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    alive: bool, recorded: str | None, current: str | None, released: bool,
) -> None:
    from agent_worktrees import status_monitor_cutover as cutover
    from zdd import process_exit, routing

    endpoint = routing.Endpoint(
        generation=2, bind="127.0.0.1", port=12345, pid=202,
        process_start_time=recorded,
    )
    monkeypatch.setattr(routing, "read_table", lambda directory: {"active": endpoint.to_dict()})

    def observe(pid: int, token: str) -> bool:
        if current is None and alive:
            raise OSError("native birth is unavailable")
        return not alive or current != token

    monkeypatch.setattr(process_exit, "observe_original_exit", observe)
    state = MonitorHandover(passive=False)
    held = cutover._acquire_cutover_lock(tmp_path, timeout_s=0)
    remaining = held
    try:
        remaining = state.release_cold_lease(held, tmp_path, 101)
        assert (remaining is None) is released
        contender = state.idle_guard(tmp_path)
        assert (contender is not None) is released
        if contender is not None:
            contender.release()
        assert not state.retiring
    finally:
        if remaining is not None:
            remaining.release()


@pytest.mark.parametrize("role,generation,outcome,released", [
    ("previous", 2, True, True),
    ("previous", 1, True, False),
    ("previous", 0, True, False),
    ("previous", 2, False, False),
    ("previous", 2, None, False),
    ("active", 2, True, True),
])
def test_withdrawn_newer_dead_successor_releases_only_cold_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    role: str, generation: int, outcome: bool | None, released: bool,
) -> None:
    from types import SimpleNamespace
    from zdd import process_exit, routing

    endpoint = routing.Endpoint("127.0.0.1", 41002, 202, generation=generation, process_start_time="2002")
    monkeypatch.setattr(routing, "read_table", lambda directory: {role: endpoint.to_dict()})

    def observe(pid: int, token: str) -> bool:
        assert (pid, token) == (202, "2002")
        if outcome is None:
            raise PermissionError("native exit unavailable")
        return outcome

    monkeypatch.setattr(process_exit, "observe_original_exit", observe)
    events: list[str] = []
    lease = SimpleNamespace(release=lambda: events.append("release"))
    handover = MonitorHandover(passive=False)
    handover.generation = 1
    assert (handover.release_cold_lease(lease, tmp_path, 101) is None) is released
    assert bool(events) is released
    assert handover.read_admitted() and not handover.retiring


def test_retirement_drain_keeps_accepted_work_mandatory_and_bounds_advisory_reasons() -> None:
    handover = MonitorHandover(passive=False)
    # Mandatory accepted work (classify, tracking-write) must block even past max_grace_s.
    assert not handover.retirement_drain_satisfied(
        superseded=True, reasons=["classify"], observation_busy=False, max_grace_s=0.0,
    )
    assert not handover.retirement_drain_satisfied(
        superseded=True, reasons=["tracking-write", "sweep"], observation_busy=False, max_grace_s=0.0,
    )
    # Pure advisory refresh reasons yield once max_grace_s elapses and observation is idle.
    assert not handover.retirement_drain_satisfied(
        superseded=True, reasons=["sweep", "repos-map-producer"], observation_busy=True, max_grace_s=0.0,
    )
    assert handover.retirement_drain_satisfied(
        superseded=True, reasons=["sweep", "repos-map-producer"], observation_busy=False, max_grace_s=0.0,
    )
    # Empty busy reasons satisfy immediately.
    assert handover.retirement_drain_satisfied(
        superseded=True, reasons=[], observation_busy=False, max_grace_s=999.0,
    )


def test_passive_monitor_superseded_exit_threshold_reset_and_promotion_survival() -> None:
    handover = MonitorHandover(passive=True)
    # 1. Counter resets on a non-superseded tick so transient blips never exit early.
    assert not handover.passive_superseded_ready(True, confirmations=3)
    assert not handover.passive_superseded_ready(True, confirmations=3)
    assert not handover.passive_superseded_ready(False, confirmations=3)
    assert handover.passive_superseded_confirms == 0

    # 2. Exits only after the configured number of consecutive superseded ticks.
    assert not handover.passive_superseded_ready(True, confirmations=3)
    assert not handover.passive_superseded_ready(True, confirmations=3)
    assert handover.passive_superseded_ready(True, confirmations=3)

    # 3. A passive runtime that remains selected (superseded=False) or is promoted
    #    before reaching the threshold stays alive.
    promoted = MonitorHandover(passive=True)
    assert not promoted.passive_superseded_ready(False, confirmations=2)
    assert not promoted.passive_superseded_ready(True, confirmations=2)
    promoted.reopen()
    assert promoted.promotion_requested is True
    assert promoted.passive_superseded_confirms < 2
