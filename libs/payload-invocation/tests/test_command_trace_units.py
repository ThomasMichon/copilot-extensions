"""Actor-free trace schema, failure and bounded-discovery controls."""
from __future__ import annotations

import importlib
import io
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def trace_owner(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    for library in ("process-telemetry", "agent-procutil", "single-instance-lease"):
        monkeypatch.syspath_prepend(str(ROOT / "libs" / library / "src"))
    return importlib.import_module("process_telemetry.command_errors")


def test_trace_preserves_observed_scope_links_order_and_safe_cause(
    trace_owner: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = trace_owner.CommandErrorRecorder("fixture-command", "fixture-source")
    records: list[dict[str, Any]] = []

    def persist(record: dict[str, Any]) -> bool:
        records.append(record)
        return True

    monkeypatch.setattr(owner, "_persist", persist)
    with owner.activate():
        child = trace_owner.CommandErrorRecorder("child-command", "fixture-source")
    monkeypatch.setattr(child, "_persist", persist)
    links = {"attempt_id": "a" * 32, "launch_id": "b" * 12}
    assert child.record_trace(
        "start", "setup-started", "Safe setup detail", phase="application",
        observed_at=1_800_000_000, links=links,
    )
    links["launch_id"] = "changed"
    assert child.record_trace(
        "finish", "wrapper-returned", "password=private-cause-canary",
        phase="completion", exit_code=23, elapsed_ms=42,
    )
    first, last = records
    assert first["ts"] == "2027-01-15T08:00:00+00:00"
    assert first["sequence"] == 0 and last["sequence"] == 1
    assert first["launch_id"] == "b" * 12
    assert first["parent_id"] == owner.correlation_id
    assert last["exit_code"] == 23 and last["elapsed_ms"] == 42
    assert "private-cause-canary" not in json.dumps(records)


@pytest.mark.parametrize("options", [
    {"event": "unobserved"}, {"phase": "raw-stream"},
    {"exit_code": 0}, {"elapsed_ms": float("inf")}, {"elapsed_ms": -1},
    {"observed_at": float("nan")}, {"links": {"prompt": "private-prompt-canary"}},
    {"links": {"attempt_id": "private argument canary"}},
    {"completeness": "complete-without-evidence"},
])
def test_invalid_trace_never_reaches_persistence(
    trace_owner: ModuleType, monkeypatch: pytest.MonkeyPatch, options: dict[str, Any],
) -> None:
    owner = trace_owner.CommandErrorRecorder("fixture-command", "fixture-source")
    records: list[dict[str, Any]] = []
    monkeypatch.setattr(owner, "_persist", records.append)
    fields = {"event": "stage", "phase": "application", **options}
    assert not owner.record_trace(
        code="setup-started", message="Safe setup detail", **fields,
    )
    assert records == []


def test_failed_trace_is_not_replayed_or_hidden_by_later_sequence(
    trace_owner: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = trace_owner.CommandErrorRecorder("fixture-command", "fixture-source")
    records: list[dict[str, Any]] = []

    def persist(record: dict[str, Any]) -> bool:
        records.append(record)
        if record["sequence"] == 1:
            raise OSError("private-storage-canary")
        return True

    monkeypatch.setattr(owner, "_persist", persist)
    assert owner.record_trace("start", "launch-started", "Launch started", phase="entry")
    assert not owner.record_trace("stage", "setup-started", "Setup started", phase="application")
    assert owner.record_trace(
        "unknown", "observation-lost", "Evidence incomplete",
        phase="completion", completeness="incomplete",
    )
    assert [record["sequence"] for record in records] == [0, 1, 2]
    assert records[-1]["event"] == "unknown" and records[-1]["exit_code"] is None


def test_filtered_trace_discovery_bounds_mixed_history_without_maintenance(
    trace_owner: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("reader attempted storage mutation")

    monkeypatch.setattr(trace_owner, "_prepare", forbidden)
    monkeypatch.setattr(trace_owner, "_custody", forbidden)
    for name in ("check_ancestors", "check", "check_file"):
        monkeypatch.setattr(trace_owner.permissions, name, lambda *_args, **_kwargs: None)
    events = [
        {"schema": trace_owner.TRACE_SCHEMA, "ts": f"2027-01-15T08:00:0{index}+00:00",
         "event": "start", "command": "fixture-command", "attempt_id": "a" * 32}
        for index in range(3)
    ]
    events.append({"schema": trace_owner.SCHEMA, "ts": "2027-01-15T08:00:04+00:00"})
    (tmp_path / "command-errors.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8",
    )
    evidence = trace_owner.recent_traces(tmp_path, limit=2, attempt_id="a" * 32)
    assert evidence["truncated"] is True
    assert evidence["records"] == [events[2], events[1]]
    assert evidence["missing_completion"] == "unknown"
    assert trace_owner.recent_errors(tmp_path)["records"] == [events[-1]]
    assert trace_owner.recent_traces(tmp_path, command="absent-command")["records"] == []


def test_nonblocking_trace_custody_has_no_retry_under_contention(
    trace_owner: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    attempts: list[str] = []

    class Contended:
        def __init__(self, _path: Path) -> None:
            pass

        def acquire(self) -> None:
            attempts.append("acquire")
            raise trace_owner.OperationLockedError("synthetic contention")

    monkeypatch.setattr(trace_owner, "OperationLock", Contended)
    monkeypatch.setattr(trace_owner.permissions, "check", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        trace_owner.time, "sleep", lambda *_a: pytest.fail("nonblocking writer slept"),
    )
    owner = trace_owner.CommandErrorRecorder(
        "fixture-command", "fixture-source", directory=tmp_path, lock_wait_seconds=0,
    )
    with pytest.raises(trace_owner.OperationLockedError):
        with owner._writer()._custody(create_parent=False):
            pytest.fail("contended writer entered storage")
    assert attempts == ["acquire"]


def test_warning_sink_covers_recorder_and_storage_failures(
    trace_owner: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    diagnostics = io.StringIO()
    owner = trace_owner.CommandErrorRecorder(
        "fixture-command", "fixture-source", directory=tmp_path,
        diagnostic_stream=diagnostics,
    )
    assert not owner.record_trace(
        "stage", "invalid-outcome", "Safe detail", phase="application", exit_code=0,
    )
    owner._writer()._degraded(OSError("private-error-canary"))
    assert "command evidence unavailable" in diagnostics.getvalue()
    assert "diagnostics degraded" in diagnostics.getvalue()
    assert "private-error-canary" not in diagnostics.getvalue()
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("wait", [-1, 2.1, float("nan"), float("inf"), True, "private-wait"])
def test_invalid_lock_wait_never_initializes_storage(
    trace_owner: ModuleType, tmp_path: Path, wait: object,
) -> None:
    directory = tmp_path / "evidence"
    with pytest.raises(ValueError):
        trace_owner.CommandErrorRecorder(
            "fixture-command", "fixture-source", directory=directory, lock_wait_seconds=wait,
        )
    assert not directory.exists()
