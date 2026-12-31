"""Actor-free coverage for the finite namespace accounting consumer."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "performance" / "namespace_accounting_report.py"


@pytest.fixture
def report(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("namespace_accounting_report", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def event(completed: int, stamp: int, *, epoch: str = "a" * 32) -> dict[str, Any]:
    return {
        "event": "reader_cpu_observation",
        "plugin": "agent-bridge",
        "role": "namespace-list",
        "namespace": "sample",
        "ts": stamp,
        "pid": 735,
        "collector": {
            "epoch": epoch,
            "completed": completed,
            "succeeded": completed,
            "failed": 0,
            "wall_seconds": 0.0 if completed else None,
            "wall_known": completed,
            "wall_unknown": 0,
            "thread_cpu_seconds": None,
            "thread_cpu_known": 0,
            "thread_cpu_unknown": completed,
            "issues": [],
            "coverage": "observed_lower_bound",
        },
    }


def export(*records: dict[str, Any]) -> io.BytesIO:
    return io.BytesIO(b"".join(json.dumps(record).encode() + b"\n" for record in records))


def test_out_of_order_snapshots_and_cached_copies_are_not_added(
    report: ModuleType,
) -> None:
    newest = event(2, 20)
    repeated = {**newest, "event": "reader_cpu_sample_completed", "ts": 25}
    old_epoch = event(3, 26, epoch="b" * 32)
    result = report.reduce_export(
        export(repeated, event(1, 21), event(2, 9), newest, old_epoch, event(4, 30)),
        since=10, until=30,
    )
    a, b = result["epochs"]
    assert (a["epoch"], a["collector"]["completed"], a["first_seen_at_ms"]) == ("a" * 32, 2, 20)
    assert a["collector"]["wall_seconds"] == 0.0
    assert a["collector"]["thread_cpu_seconds"] is None
    assert a["collector"]["thread_cpu_unknown"] == 2
    assert b["collector"]["completed"] == 3
    assert "pid" not in a and "sample" not in a


def test_conflicting_latest_totals_are_unavailable_and_invalid_records_are_counted(
    report: ModuleType,
) -> None:
    left, right, malformed = event(2, 12), event(2, 14), event(3, 15)
    right["collector"]["wall_seconds"] = 1.0
    right["collector"]["issues"] = ["sample_continuity_lost"]
    malformed["collector"]["thread_cpu_unknown"] = True
    result = report.reduce_export(export(left, malformed, right), since=10, until=30)
    (row,) = result["epochs"]
    assert result["invalid_records"] == 1
    assert row["coverage"] == "unavailable"
    assert row["collector"] is None and row["producer_issues"]


def test_partial_or_oversized_input_does_not_claim_complete_coverage(
    report: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = export(event(1, 12)).getvalue()
    monkeypatch.setattr(report, "MAX_BYTES", len(first) + 10)
    result = report.reduce_export(io.BytesIO(first + b"x" * 20), since=10, until=30)
    assert result["limited"] is True
    assert result["epochs"][0]["collector"]["completed"] == 1
    assert report.reduce_export(io.BytesIO(b""), since=10, until=30)["epochs"] == []
