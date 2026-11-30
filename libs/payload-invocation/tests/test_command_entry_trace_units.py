"""Actor-free application-entry offers and their existing writer owner."""
from __future__ import annotations

import copy
import importlib
import os
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def entry(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    for library in ("process-telemetry", "agent-procutil", "single-instance-lease"):
        monkeypatch.syspath_prepend(str(ROOT / "libs" / library / "src"))
    module = importlib.import_module("process_telemetry.command_entry")
    monkeypatch.setattr(module, "_REPORT_OWNER", None)
    monkeypatch.setattr(module, "_REPORT_LOSS_PID", None)
    return module


def test_entry_offers_frozen_metadata_without_persistence_or_another_actor(
    entry: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = entry.CommandErrorRecorder("fixture-command", "fixture-source")
    offered: list[dict[str, Any]] = []
    persisted: list[dict[str, Any]] = []

    def offer(event: dict[str, Any]) -> str:
        offered.append(copy.deepcopy(event))
        return "accepted"

    def persist(_self: object, event: dict[str, Any]) -> bool:
        persisted.append(event)
        return True

    monkeypatch.setattr(entry.CommandErrorRecorder, "_persist", persist)
    monkeypatch.setattr(
        recorder, "_process_lock",
        lambda: pytest.fail("entry producer waited on a persistence-held recorder lock"),
    )
    owner = SimpleNamespace(
        recorder=recorder, pid=os.getpid(), writer=SimpleNamespace(offer=offer),
        trace_context=None,
    )
    monkeypatch.setattr(entry, "_REPORT_OWNER", owner)
    monkeypatch.setenv("WORKTREE_LAUNCH_ID", "fixture-launch")
    monkeypatch.setenv("PRIVATE_REQUEST", "private-environment-canary")
    correlation = recorder.correlation_id

    def action() -> None:
        recorder.command = "mutated-command"
        recorder.correlation_id = "mutated-correlation"

    entry._trace_entry(action, recorder)
    assert persisted == []
    assert [event["entry_trace"] for event in offered] == ["application-start", "application-returned"]
    context = owner.trace_context
    assert context.command == "fixture-command" and context.correlation_id == correlation
    assert context.parent_id != correlation and context.links == (("launch_id", "fixture-launch"),)
    assert all(set(event) == {
        "entry_trace", "sequence", "exit_code", "elapsed_ms", "observed_at",
    } for event in offered)
    assert all("private-" not in str(event) for event in offered)

    # Execute the real existing writer method without starting its thread.
    writer = object.__new__(entry._ReportOwner)
    writer.trace_recorder = None
    writer.trace_context = context
    for event in offered:
        writer._write(event)
    assert [event["sequence"] for event in persisted] == [0, 1]
    assert all(event["correlation_id"] == correlation for event in persisted)
    assert writer.trace_recorder.lock_wait_seconds == 2
    assert recorder.lock_wait_seconds == 2
    assert persisted[-1]["exit_code"] == 0
    assert persisted[-1]["code"] == "application-returned"


@pytest.mark.parametrize("failure", [SystemExit(23), KeyboardInterrupt(), ValueError("private-canary")])
def test_failed_offer_keeps_original_exception_and_does_not_replay(
    entry: ModuleType, monkeypatch: pytest.MonkeyPatch, failure: BaseException,
) -> None:
    recorder = entry.CommandErrorRecorder("fixture-command", "fixture-source")
    offered: list[dict[str, Any]] = []
    calls: list[str] = []

    def offer(event: dict[str, Any]) -> str:
        offered.append(copy.deepcopy(event))
        if len(offered) == 1:
            raise OSError("private-storage-canary")
        return "full"

    monkeypatch.setattr(entry, "_REPORT_OWNER", SimpleNamespace(
        recorder=recorder, pid=os.getpid(), writer=SimpleNamespace(offer=offer),
        trace_context=None,
    ))
    monkeypatch.setenv("WORKTREE_LAUNCH_ID", "private invalid identifier canary")

    def action() -> None:
        calls.append("called")
        raise failure

    with pytest.raises(type(failure)) as caught:
        entry._trace_entry(action, recorder)
    assert caught.value is failure and calls == ["called"]
    assert len(offered) == 2 and entry._REPORT_LOSS_PID == os.getpid()
    assert entry._REPORT_OWNER.trace_context.links == ()
    assert all("private-" not in str(event) for event in offered)
    terminal = offered[-1]
    assert terminal["entry_trace"] == (
        "application-system-exit" if isinstance(failure, SystemExit)
        else "application-interrupted" if isinstance(failure, KeyboardInterrupt)
        else "application-exception"
    )
    assert terminal["exit_code"] == (23 if isinstance(failure, SystemExit) else None)


def test_unqualified_or_foreign_writer_never_starts_an_owner(
    entry: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = entry.CommandErrorRecorder("fixture-command", "fixture-source")
    calls: list[str] = []

    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("entry attempted to start or write an unqualified owner")

    monkeypatch.setattr(entry, "_start_reports", forbidden)
    entry._trace_entry(lambda: calls.append("unavailable"), recorder)
    monkeypatch.setattr(entry, "_REPORT_OWNER", SimpleNamespace(
        recorder=recorder, pid=-1, writer=SimpleNamespace(offer=forbidden),
    ))
    entry._trace_entry(lambda: calls.append("foreign"), recorder)
    assert calls == ["unavailable", "foreign"]
    assert entry._REPORT_LOSS_PID is None


def test_automatic_and_explicit_traces_share_reserved_sequence(
    entry: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = entry.CommandErrorRecorder("fixture-command", "fixture-source")
    offered: list[dict[str, Any]] = []
    persisted: list[dict[str, Any]] = []

    def offer(event: dict[str, Any]) -> str:
        offered.append(copy.deepcopy(event))
        return "accepted"

    def persist(_self: object, event: dict[str, Any]) -> bool:
        persisted.append(event)
        return True

    monkeypatch.setattr(entry.CommandErrorRecorder, "_persist", persist)
    owner = SimpleNamespace(
        recorder=recorder, pid=os.getpid(), writer=SimpleNamespace(offer=offer),
        trace_context=None,
    )
    monkeypatch.setattr(entry, "_REPORT_OWNER", owner)

    def action() -> None:
        assert recorder.record_trace(
            "stage", "explicit-stage", "Explicit producer detail", phase="application",
        )

    entry._trace_entry(action, recorder)
    writer = object.__new__(entry._ReportOwner)
    writer.trace_recorder = None
    writer.trace_context = owner.trace_context
    for event in offered:
        writer._write(event)
    assert recorder.record_trace(
        "stage", "later-explicit", "Later explicit detail", phase="application",
    )
    assert [event["sequence"] for event in persisted] == [1, 0, 2, 3]
    assert len({event["correlation_id"] for event in persisted}) == 1
    assert [event["code"] for event in sorted(persisted, key=lambda event: event["sequence"])] == [
        "application-start", "explicit-stage", "application-returned", "later-explicit",
    ]


@pytest.mark.parametrize("width", [200, 512])
@pytest.mark.parametrize("outcome", ["returned", "exit", "unknown"])
def test_real_snapshot_admits_entry_outcomes_with_large_routing_context(
    entry: ModuleType, monkeypatch: pytest.MonkeyPatch, width: int, outcome: str,
) -> None:
    snapshot = importlib.import_module("process_telemetry.buffer").snapshot
    directory = Path("/" + ("d" * 80 + "/") * (width // 81) + "d" * (width % 81))
    recorder = entry.CommandErrorRecorder(
        "c" * 128, "s" * 128, directory=directory,
        correlation_id="r" * 128,
    )
    recorder.parent_id = "p" * 128
    offered: list[dict[str, Any]] = []

    def offer(event: dict[str, Any]) -> str:
        offered.append(snapshot(event))
        return "accepted"

    monkeypatch.setattr(entry, "_REPORT_OWNER", SimpleNamespace(
        recorder=recorder, pid=os.getpid(), writer=SimpleNamespace(offer=offer),
        trace_context=None,
    ))
    monkeypatch.setenv("WORKTREE_LAUNCH_ID", "l" * 128)

    def action() -> None:
        if outcome == "exit":
            raise SystemExit(0)
        if outcome == "unknown":
            raise ValueError("private-error-canary")

    if outcome == "returned":
        entry._trace_entry(action, recorder)
    else:
        with pytest.raises(SystemExit if outcome == "exit" else ValueError):
            entry._trace_entry(action, recorder)
    assert len(offered) == 2 and entry._REPORT_LOSS_PID is None
    assert [event["sequence"] for event in offered] == [0, 1]
    assert offered[-1]["entry_trace"] == {
        "returned": "application-returned", "exit": "application-system-exit",
        "unknown": "application-exception",
    }[outcome]
    assert entry._REPORT_OWNER.trace_context.correlation_id == "r" * 128


@pytest.mark.parametrize("delivered,joined,incomplete", [
    (2, True, False), (1, True, True), (2, False, True),
])
def test_late_writer_settlement_uses_final_counts_without_raising_shutdown_bounds(
    entry: ModuleType, monkeypatch: pytest.MonkeyPatch,
    delivered: int, joined: bool, incomplete: bool,
) -> None:
    calls: list[tuple[str, float | None]] = []
    warnings: list[str] = []

    def drain(timeout: float) -> bool:
        calls.append(("drain", timeout))
        return False

    def close() -> None:
        calls.append(("close", None))

    def join(timeout: float) -> bool:
        calls.append(("join", timeout))
        return joined

    owner = object.__new__(entry._ReportOwner)
    owner.pid = os.getpid()
    owner.writer = SimpleNamespace(
        closed=False, drain=drain, close=close, join=join,
        stats=lambda: {
            "accepted": 2, "delivered": delivered,
            "invalid": 0, "full": 0, "contended": 0, "inactive": 0,
        },
    )
    monkeypatch.setattr(entry, "_warn_incomplete_reports", lambda: warnings.append("incomplete"))
    owner.close()
    assert calls == [("drain", .25), ("close", None), ("join", .25)]
    assert warnings == (["incomplete"] if incomplete else [])
