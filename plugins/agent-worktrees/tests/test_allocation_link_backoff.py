"""A bound allocation the receiver has not acknowledged is retried with backoff."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import allocation_link_runtime as linker
from agent_worktrees import owned_worktree_remote as remote, tracking
from test_owned_worktree_transactions import observation, reserve
from test_resource_producer import owner as owner


def _runtime(clock: list[float]) -> linker.AllocationLinkRuntime:
    value = linker.AllocationLinkRuntime(
        elected=lambda: True, context_lock=threading.RLock(),
        wake=threading.Event(), now=lambda: clock[0],
    )
    value.activate()
    return value


def _attempt(value: linker.AllocationLinkRuntime) -> bool:
    """Run one due attempt to completion; False when nothing was due."""
    before = value._worker
    value.tick()
    worker = value._worker
    if worker is before:
        return False
    assert worker is not None
    worker.join(5)
    assert not worker.is_alive()
    return True


def _next_delay(value: linker.AllocationLinkRuntime, clock: list[float]) -> float:
    (due, _, _), = value._retry.values()
    return due - clock[0]


def _phase(path: Path) -> object:
    producer = tracking.load_record(path).resources[0].producer
    assert isinstance(producer, dict)
    return producer["phase"]


def _bind(path: Path, value: linker.AllocationLinkRuntime) -> None:
    value.observe("p", [tracking.load_record(path)])
    assert _attempt(value)
    assert _phase(path) == "bound"


def test_unacknowledged_binding_backs_off_instead_of_retrying_every_sweep(
    owner: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, _ = owner
    reserve(path)
    clock = [100.0]
    value = _runtime(clock)
    seen: list[str] = []

    def receive(operation: str, metadata: dict[str, Any], **_: object) -> dict[str, Any]:
        seen.append(operation)
        return observation(metadata, "allocated")

    monkeypatch.setattr(remote, "request", receive)
    try:
        _bind(path, value)
        # A fresh binding asks the receiver to acknowledge without waiting.
        assert _next_delay(value, clock) == 0.0
        delays = []
        for _ in range(6):
            assert _attempt(value)
            delays.append(_next_delay(value, clock))
            assert not _attempt(value), "an unacknowledged binding was retried immediately"
            clock[0] += delays[-1] - 0.5
            assert not _attempt(value)
            clock[0] += 0.5
        assert delays == [10.0, 20.0, 40.0, 60.0, 60.0, 60.0]
        assert seen == ["inspect"] + ["confirm"] * 6
        assert _phase(path) == "bound"
        assert value.has_demand()
    finally:
        value.shutdown_and_wait()


def test_acknowledgement_resets_to_the_steady_poll(
    owner: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, _ = owner
    reserve(path)
    clock = [100.0]
    value = _runtime(clock)
    status = ["allocated"]
    monkeypatch.setattr(
        remote, "request",
        lambda operation, metadata, **_: observation(
            metadata, status[0] if operation == "confirm" else "allocated",
        ),
    )
    try:
        _bind(path, value)
        for _ in range(3):
            assert _attempt(value)
            clock[0] += _next_delay(value, clock)
        status[0] = "confirmed"
        assert _attempt(value)
        assert _phase(path) == "confirmed"
        assert _next_delay(value, clock) == 60.0
        (_, failures, _), = value._retry.values()
        assert failures == 0
    finally:
        value.shutdown_and_wait()


def test_a_failed_acknowledgement_never_rearms_the_immediate_retry(
    owner: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, _ = owner
    reserve(path)
    clock = [100.0]
    value = _runtime(clock)
    outcome = ["allocated"]

    def receive(operation: str, metadata: dict[str, Any], **_: object) -> dict[str, Any]:
        if operation == "confirm" and outcome[0] == "fail":
            raise ValueError("receiver unreachable")
        return observation(metadata, "allocated")

    monkeypatch.setattr(remote, "request", receive)
    try:
        _bind(path, value)
        outcome[0] = "fail"
        assert _attempt(value)
        assert _next_delay(value, clock) == 10.0
        assert value.health()["allocationLinker"]["errors"] == 1
        clock[0] += 10.0
        outcome[0] = "allocated"
        assert _attempt(value)
        assert _phase(path) == "bound"
        # Still unacknowledged after the failure: keep backing off.
        assert _next_delay(value, clock) == 20.0
        assert not _attempt(value)
        assert value.health()["allocationLinker"]["errors"] == 0
    finally:
        value.shutdown_and_wait()


def test_error_backoff_scales_past_poll_cap_and_does_not_wake_sweep_on_failure(
    owner: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, _ = owner
    reserve(path)
    clock = [100.0]
    wake = threading.Event()
    value = linker.AllocationLinkRuntime(
        elected=lambda: True, context_lock=threading.RLock(),
        wake=wake, now=lambda: clock[0],
    )
    value.activate()
    should_fail = [True]

    def receive(operation: str, metadata: dict[str, Any], **_: object) -> dict[str, Any]:
        if should_fail[0]:
            raise RuntimeError("ssh connection reset")
        return observation(metadata, "allocated")

    monkeypatch.setattr(remote, "request", receive)
    try:
        value.observe("p", [tracking.load_record(path)])
        delays = []
        for _ in range(9):
            wake.clear()
            assert _attempt(value)
            assert not wake.is_set(), "failed allocation attempt should not wake a full monitor sweep"
            delays.append(_next_delay(value, clock))
            clock[0] += delays[-1]
        assert delays == [10.0, 20.0, 40.0, 80.0, 160.0, 320.0, 640.0, 900.0, 900.0]
        should_fail[0] = False
        wake.clear()
        assert _attempt(value)
        assert wake.is_set(), "successful allocation progress should wake the monitor sweep"
    finally:
        value.shutdown_and_wait()


def test_healthy_bound_polls_and_error_streaks_are_tracked_independently(
    owner: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, _ = owner
    reserve(path)
    clock = [100.0]
    value = _runtime(clock)
    mode = ["allocated"]

    def receive(operation: str, metadata: dict[str, Any], **_: object) -> dict[str, Any]:
        if mode[0] == "fail":
            raise RuntimeError("remote unreachable")
        return observation(metadata, "allocated")

    monkeypatch.setattr(remote, "request", receive)
    try:
        _bind(path, value)
        # Seven healthy unacknowledged polls saturate bound backoff at 60s.
        for _ in range(7):
            assert _attempt(value)
            clock[0] += _next_delay(value, clock)
        # First remote error after healthy polls must start at 10s, not 900s.
        mode[0] = "fail"
        assert _attempt(value)
        assert _next_delay(value, clock) == 10.0
        clock[0] += 10.0
        assert _attempt(value)
        assert _next_delay(value, clock) == 20.0
        clock[0] += 20.0
        # A healthy bound poll resets the error streak so a later error restarts at 10s.
        mode[0] = "allocated"
        assert _attempt(value)
        clock[0] += _next_delay(value, clock)
        mode[0] = "fail"
        assert _attempt(value)
        assert _next_delay(value, clock) == 10.0
    finally:
        value.shutdown_and_wait()
