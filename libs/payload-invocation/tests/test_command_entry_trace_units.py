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
    monkeypatch.setattr(entry, "_REPORT_OWNER", SimpleNamespace(
        recorder=recorder, pid=os.getpid(), writer=SimpleNamespace(offer=offer),
    ))
    monkeypatch.setenv("WORKTREE_LAUNCH_ID", "fixture-launch")
    monkeypatch.setenv("PRIVATE_REQUEST", "private-environment-canary")
    correlation = recorder.correlation_id

    def action() -> None:
        recorder.command = "mutated-command"
        recorder.correlation_id = "mutated-correlation"

    entry._trace_entry(action, recorder)
    assert persisted == []
    assert [event["trace_event"] for event in offered] == ["start", "finish"]
    assert {event["command"] for event in offered} == {"fixture-command"}
    assert {event["correlation_id"] for event in offered} == {correlation}
    assert all(event["parent_id"] != correlation for event in offered)
    assert all(event["links"] == {"launch_id": "fixture-launch"} for event in offered)
    assert all("private-" not in str(event) for event in offered)

    # Execute the real existing writer method without starting its thread.
    writer = object.__new__(entry._ReportOwner)
    writer.trace_recorder = None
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
    ))
    monkeypatch.setenv("WORKTREE_LAUNCH_ID", "private invalid identifier canary")

    def action() -> None:
        calls.append("called")
        raise failure

    with pytest.raises(type(failure)) as caught:
        entry._trace_entry(action, recorder)
    assert caught.value is failure and calls == ["called"]
    assert len(offered) == 2 and entry._REPORT_LOSS_PID == os.getpid()
    assert all(event["links"] == {} for event in offered)
    assert all("private-" not in str(event) for event in offered)
    terminal = offered[-1]
    assert terminal["trace_event"] == ("finish" if isinstance(failure, SystemExit) else "unknown")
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
