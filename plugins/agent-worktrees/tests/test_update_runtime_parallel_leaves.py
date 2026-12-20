"""Bounded parallel leaf runtimes followed by a strict serial tail."""

from __future__ import annotations

import contextvars
import dataclasses
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import output, update_events, update_runtime, update_runtime_plan

PLUGINS = Path(__file__).resolve().parents[2]
_MARKER: contextvars.ContextVar[str] = contextvars.ContextVar("parallel_leaf_marker", default="unset")
Journal = tuple[list[tuple[str, str]], dict[str, Any]]


def _step(tmp_path: Path, name: str, **manifest: object) -> update_runtime_plan.RuntimeUpdateStep:
    payload = tmp_path / name
    (payload / "scripts").mkdir(parents=True)
    (payload / "plugin.json").write_text(json.dumps({"name": name, **manifest}), encoding="utf-8")
    return update_runtime_plan.RuntimeUpdateStep(name=name, phase="runtime_reconcile", payload=payload)


@pytest.fixture
def journal(monkeypatch: pytest.MonkeyPatch) -> Journal:
    events: list[tuple[str, str]] = []
    records: dict[str, Any] = {}

    def emitter(kind: str) -> Any:
        def emit(text: str) -> None:
            events.append((kind, text))
        return emit

    def record(phase: str, component: str, status: str, **options: Any) -> None:
        records[component.split("@")[0]] = options.get("duration_ms")

    for kind in ("header", "info", "ok", "warn"):
        monkeypatch.setattr(output, kind, emitter(kind))
    monkeypatch.setattr(update_events, "record", record)
    monkeypatch.delenv("AGENT_WORKTREES_UPDATE_PARALLEL_LEAVES", raising=False)
    return events, records


def test_leaves_run_concurrently_and_the_serial_tail_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, journal: Journal,
) -> None:
    events, records = journal
    leaves = [_step(tmp_path, name) for name in ("agent-containers", "agent-machines")]
    tail = [_step(tmp_path, name) for name in ("agent-pull-requests", "agent-mcp", "agent-logger")]
    barrier = threading.Barrier(len(leaves), timeout=10)
    lock = threading.Lock()
    finished: list[str] = []
    calls: list[tuple[str, dict[str, Any]]] = []

    def execute(step: update_runtime_plan.RuntimeUpdateStep, **options: Any) -> str:
        with lock:
            calls.append((step.name, options))
        if step.name not in update_runtime._PARALLEL_LEAF_ALLOWLIST:
            assert len(finished) == len(leaves), "serial tail started before every leaf settled"
            return "OK"
        assert _MARKER.get() == "main"  # each task runs in its own copied context
        barrier.wait()  # only passes when every leaf runs at the same time
        time.sleep(0.4 if step.name == "agent-machines" else 0)
        options["capture_log"].append(f"{step.name} installer line")
        with lock:
            finished.append(step.name)
        return "OK"

    monkeypatch.setattr(update_runtime, "_execute_runtime_step", execute)
    _MARKER.set("main")

    assert update_runtime._reconcile_registered_runtimes(
        tmp_path, "linux", plan=(tail[0], leaves[0], tail[1], leaves[1], tail[2]),
    )

    assert [name for name, options in calls if not options] == [step.name for step in tail]
    assert all(options["suppress_header"] for _, options in calls if options)
    assert [text for kind, text in events if kind == "header"] == [
        f"Updating Runtime: {step.name}" for step in leaves
    ]
    for step in leaves:
        header = events.index(("header", f"Updating Runtime: {step.name}"))
        assert events[header + 1] == ("info", f"{step.name} installer line")
    assert records["agent-machines"] >= 300
    assert records["agent-containers"] < 400  # not charged for its slow sibling


def test_override_of_one_worker_keeps_every_step_serial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, journal: Journal,
) -> None:
    monkeypatch.setenv("AGENT_WORKTREES_UPDATE_PARALLEL_LEAVES", "1")
    seen: list[tuple[bool, dict[str, Any]]] = []

    def execute(step: update_runtime_plan.RuntimeUpdateStep, **options: Any) -> str:
        seen.append((threading.current_thread() is threading.main_thread(), options))
        return "OK"

    monkeypatch.setattr(update_runtime, "_execute_runtime_step", execute)
    plan = tuple(_step(tmp_path, name) for name in ("agent-containers", "agent-machines"))

    assert update_runtime._reconcile_registered_runtimes(tmp_path, "linux", plan=plan)
    assert seen == [(True, {}), (True, {})]


@pytest.mark.parametrize(
    "variant", ["zero-downtime", "service", "scheduled-task", "resolved", "not-allowlisted", "no-manifest"],
)
def test_leaf_classification_fails_closed(tmp_path: Path, variant: str) -> None:
    name = "agent-mcp" if variant == "not-allowlisted" else "agent-machines"
    step = _step(tmp_path, name, **({"zeroDowntimeUpdate": True} if variant == "zero-downtime" else {}))
    scripts = step.artifact / "scripts"
    if variant == "service":
        (scripts / "service.yaml").write_text("", encoding="utf-8")
    elif variant == "scheduled-task":
        (scripts / "windows-scheduled-task.ps1").write_text("", encoding="utf-8")
    elif variant == "no-manifest":
        (step.artifact / "plugin.json").unlink()
    elif variant == "resolved":
        step = dataclasses.replace(step, status="SKIPPED (current)")

    assert update_runtime._is_parallel_leaf_step(step) is False
    assert update_runtime._is_parallel_leaf_step(_step(tmp_path / "plain", "agent-machines")) is True


@pytest.mark.guard
@pytest.mark.parametrize("name", sorted(update_runtime._PARALLEL_LEAF_ALLOWLIST))
def test_allowlisted_leaves_own_no_service_task_or_cutover(name: str) -> None:
    plugin = PLUGINS / name
    manifest = json.loads((plugin / "plugin.json").read_text(encoding="utf-8"))
    assert not manifest.get("zeroDowntimeUpdate")
    assert not (plugin / "scripts" / "service.yaml").exists()
    assert not (plugin / "scripts" / "windows-scheduled-task.ps1").exists()
    for script in (plugin / "scripts").glob("*"):
        if script.stem in {"install", "init"}:
            text = script.read_text(encoding="utf-8", errors="replace")
            for marker in (
                "restart --if-running", "Register-ScheduledTask", "Set-ScheduledTask", "publish_incoming",
            ):
                assert marker not in text, f"{script} owns a service, task or route: {marker}"


@pytest.mark.guard
def test_service_owning_runtimes_stay_in_the_serial_tail() -> None:
    assert not {"agent-pull-requests", "agent-logger", "agent-mcp"} & update_runtime._PARALLEL_LEAF_ALLOWLIST
