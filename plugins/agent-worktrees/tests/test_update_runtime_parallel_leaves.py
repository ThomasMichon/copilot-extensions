"""Bounded parallel leaf runtimes followed by a strict serial tail."""

from __future__ import annotations

import contextvars
import dataclasses
import json
import threading
import time
from pathlib import Path

import pytest

from agent_worktrees import output, update_events, update_runtime, update_runtime_plan

PLUGINS = Path(__file__).resolve().parents[2]
_MARKER: contextvars.ContextVar[str] = contextvars.ContextVar("parallel_leaf_marker", default="unset")


def _step(tmp_path: Path, name: str, **manifest: object) -> update_runtime_plan.RuntimeUpdateStep:
    payload = tmp_path / name
    (payload / "scripts").mkdir(parents=True)
    (payload / "plugin.json").write_text(json.dumps({"name": name, **manifest}), encoding="utf-8")
    return update_runtime_plan.RuntimeUpdateStep(name=name, phase="runtime_reconcile", payload=payload)


@pytest.fixture
def journal(monkeypatch: pytest.MonkeyPatch) -> tuple[list[tuple[str, str]], dict[str, object]]:
    events: list[tuple[str, str]] = []
    for kind in ("header", "info", "ok", "warn"):
        monkeypatch.setattr(output, kind, lambda text, kind=kind: events.append((kind, text)))
    records: dict[str, object] = {}
    monkeypatch.setattr(
        update_events, "record",
        lambda phase, component, status, **options: records.__setitem__(
            component.split("@")[0], options.get("duration_ms"),
        ),
    )
    monkeypatch.delenv("AGENT_WORKTREES_UPDATE_PARALLEL_LEAVES", raising=False)
    return events, records


def test_leaves_run_concurrently_and_the_serial_tail_waits(tmp_path, monkeypatch, journal) -> None:
    events, records = journal
    leaves = [_step(tmp_path, name) for name in ("agent-containers", "agent-machines", "agent-mcp")]
    first, last = _step(tmp_path, "agent-pull-requests"), _step(tmp_path, "agent-logger")
    barrier = threading.Barrier(len(leaves), timeout=10)
    lock = threading.Lock()
    finished: list[str] = []
    calls: list[tuple[str, dict]] = []

    def execute(step, **options):
        with lock:
            calls.append((step.name, options))
        if step.name not in update_runtime._PARALLEL_LEAF_ALLOWLIST:
            assert len(finished) == len(leaves), "serial tail started before every leaf settled"
            return "OK"
        assert _MARKER.get() == "main"  # each task runs in its own copied context
        barrier.wait()  # only passes when every leaf runs at the same time
        time.sleep(0.4 if step.name == "agent-mcp" else 0)
        options["capture_log"].append(f"{step.name} installer line")
        with lock:
            finished.append(step.name)
        return "OK"

    monkeypatch.setattr(update_runtime, "_execute_runtime_step", execute)
    _MARKER.set("main")

    assert update_runtime._reconcile_registered_runtimes(
        tmp_path, "linux", plan=(first, *leaves, last),
    )

    assert [name for name, options in calls if not options] == ["agent-pull-requests", "agent-logger"]
    assert all(options["suppress_header"] for name, options in calls if options)
    headers = [text for kind, text in events if kind == "header"]
    assert headers == [f"Updating Runtime: {step.name}" for step in leaves]
    for step in leaves:
        header = events.index(("header", f"Updating Runtime: {step.name}"))
        assert events[header + 1] == ("info", f"{step.name} installer line")
    assert records["agent-mcp"] >= 300
    assert records["agent-containers"] < 400  # not charged for its slow sibling


def test_override_of_one_worker_keeps_every_step_serial(tmp_path, monkeypatch, journal) -> None:
    monkeypatch.setenv("AGENT_WORKTREES_UPDATE_PARALLEL_LEAVES", "1")
    seen: list[tuple[bool, dict]] = []
    monkeypatch.setattr(
        update_runtime, "_execute_runtime_step",
        lambda step, **options: seen.append(
            (threading.current_thread() is threading.main_thread(), options),
        ) or "OK",
    )
    plan = tuple(_step(tmp_path, name) for name in ("agent-containers", "agent-machines"))

    assert update_runtime._reconcile_registered_runtimes(tmp_path, "linux", plan=plan)
    assert seen == [(True, {}), (True, {})]


@pytest.mark.parametrize(
    "variant", ["zero-downtime", "service", "scheduled-task", "resolved", "not-allowlisted", "no-manifest"],
)
def test_leaf_classification_fails_closed(tmp_path, variant: str) -> None:
    name = "agent-logger" if variant == "not-allowlisted" else "agent-mcp"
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
    assert update_runtime._is_parallel_leaf_step(_step(tmp_path / "plain", "agent-mcp")) is True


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
            for marker in ("restart --if-running", "Register-ScheduledTask", "Set-ScheduledTask"):
                assert marker not in text, f"{script} owns a service or task: {marker}"
    assert not {"agent-pull-requests", "agent-logger"} & update_runtime._PARALLEL_LEAF_ALLOWLIST
