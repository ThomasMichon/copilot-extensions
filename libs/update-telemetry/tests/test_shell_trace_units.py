"""Retained shell setup scopes exclude human output and backend claims."""
from __future__ import annotations

import io
import importlib
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest


@pytest.fixture
def shell(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "src"))
    return importlib.import_module("update_telemetry.shell")


class Recorder:
    def __init__(self) -> None:
        self.records: list[dict[str, object]] = []

    def record_trace(self, event: str, code: str, message: str, **fields: Any) -> bool:
        self.records.append({"event": event, "code": code, "message": message,
                             **fields, "links": dict(fields["links"])})
        return True


@pytest.mark.parametrize("outcome", ["done", "failed"])
def test_setup_trace_keeps_scope_outcomes_not_child_output(
    shell: ModuleType, outcome: str,
) -> None:
    recorder = Recorder()
    flow = shell.ShellProgress(
        io.StringIO(), io.StringIO(), trace=recorder, launch_id="launch-fixture",
    )
    with flow.root:
        flow.trace_event("start", "setup-started", phase="entry")
        flow.record("begin", "1", "maintenance")
        for _ in range(200):
            flow.record("log", "INFO", "private-child-output-canary")
        flow.record("status", "INFO", "private-status-canary")
        flow.record("end", outcome, "private-result-canary",
                    completed_at=flow.action.started + 0.125)
        assert not flow.record("finish", "", "")
    records = recorder.records
    assert [record["event"] for record in records] == ["start", "stage", "stage", "finish"]
    assert records[2]["code"] == "maintenance-" + outcome
    assert records[2]["elapsed_ms"] == 125
    assert records[2]["links"] == {
        "launch_id": "launch-fixture", "operation_id": "setup-action-1",
    }
    assert records[-1]["links"] == {"launch_id": "launch-fixture"}
    assert records[-1]["code"] == (
        "setup-finished" if outcome == "done" else "setup-finished-with-warnings"
    )
    assert "private-" not in repr(records)
    assert all(record["completeness"] == "metadata-only" for record in records)


def test_action_labels_and_protocol_numbers_are_not_archived(shell: ModuleType) -> None:
    recorder = Recorder()
    flow = shell.ShellProgress(io.StringIO(), io.StringIO(), trace=recorder)
    with flow.root:
        for _ in range(2):
            flow.record("begin", "private-sequence-canary", "private-scope-canary")
            flow.record("end", "done", "")
        flow.record("finish", "", "")
    assert "private-" not in repr(recorder.records)
    assert recorder.records[0]["code"] == "setup-action-started"
    assert recorder.records[2]["links"] == {"operation_id": "setup-action-2"}


@pytest.mark.parametrize("failure", ["return", "raise"])
def test_trace_failure_preserves_formatter_result(
    shell: ModuleType, failure: str, capsys: pytest.CaptureFixture[str],
) -> None:
    class Broken:
        def record_trace(self, *_args: Any, **_kwargs: Any) -> bool:
            if failure == "raise":
                raise OSError("private-error-canary")
            return False

    log = io.StringIO()
    flow = shell.ShellProgress(log, io.StringIO(), trace=Broken())
    with flow.root:
        flow.trace_event("start", "setup-started", phase="entry")
        assert not flow.record("finish", "", "")
    captured = capsys.readouterr()
    assert captured == ("", "")
    assert log.getvalue().count("Launch setup trace incomplete") == 1
    assert "private-error-canary" not in log.getvalue()


def test_recovered_writer_keeps_prior_loss_visible(
    shell: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = Recorder()
    flow = shell.ShellProgress(io.StringIO(), io.StringIO(), trace=recorder)
    with flow.root:
        with monkeypatch.context() as first:
            first.setattr(recorder, "record_trace", lambda *_a, **_kw: False)
            flow.trace_event("start", "setup-started", phase="entry")
        assert not flow.record("finish", "", "")
    assert recorder.records[-1]["event"] == "finish"
    assert recorder.records[-1]["completeness"] == "incomplete"


@pytest.mark.parametrize("provider", ["missing", "old", "new", "broken", "no-trace"])
def test_optional_provider_support_is_visible_without_changing_primary_behavior(
    shell: ModuleType, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], provider: str,
) -> None:
    recorder = Recorder()
    diagnostics = io.StringIO()

    def load(_name: str) -> SimpleNamespace:
        if provider == "missing":
            raise ModuleNotFoundError("private-import-canary")
        if provider == "broken":
            raise RuntimeError("private-import-canary")
        if provider == "old":
            return SimpleNamespace(CommandErrorRecorder=lambda *_args: recorder)

        def construct(*_args: Any, **kwargs: Any) -> object:
            assert kwargs["lock_wait_seconds"] == 0
            assert kwargs["diagnostic_stream"] is diagnostics
            return recorder if provider == "new" else object()

        return SimpleNamespace(CommandErrorRecorder=construct)

    monkeypatch.setattr(shell.importlib, "import_module", load)
    assert shell._launch_recorder("launch-fixture", diagnostics) is (
        recorder if provider == "new" else None
    )
    captured = capsys.readouterr()
    assert captured == ("", "")
    assert bool(diagnostics.getvalue()) == (provider != "new")
    assert "private-import-canary" not in diagnostics.getvalue()


def test_no_launch_context_does_not_import_or_start_trace(
    shell: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def forbidden(*_args: Any) -> None:
        pytest.fail("unscoped renderer imported a trace provider")

    monkeypatch.setattr(shell.importlib, "import_module", forbidden)
    assert shell._launch_recorder(None, io.StringIO()) is None
    assert capsys.readouterr() == ("", "")


def test_invalid_launch_identity_is_not_imported_or_echoed(
    shell: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        shell.importlib, "import_module",
        lambda *_args: pytest.fail("invalid link reached provider"),
    )
    diagnostics = io.StringIO()
    assert shell._launch_recorder("private launch canary", diagnostics) is None
    assert diagnostics.getvalue()
    assert "private launch canary" not in diagnostics.getvalue()
    assert capsys.readouterr() == ("", "")
