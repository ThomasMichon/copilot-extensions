"""Bounded parallel execution and thread-safety tests for planned runtime updates."""

from __future__ import annotations

import contextvars
from pathlib import Path
import threading
from typing import Any

import pytest

from agent_worktrees import update_events, update_runtime, update_runtime_plan


def test_planned_reconcile_runs_independent_apps_in_parallel_and_preserves_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    marker: contextvars.ContextVar[str] = contextvars.ContextVar("reconcile_ctx", default="unset")
    token = marker.set("parent-scope")
    barrier = threading.Barrier(3, timeout=5.0)
    seen_ctx: dict[str, str] = {}
    recorded_order: list[str] = []

    def _fake_step(step: update_runtime_plan.RuntimeUpdateStep) -> str:
        seen_ctx[step.name] = marker.get()
        if not step.status:
            barrier.wait()
        return step.status or "OK"

    monkeypatch.setattr(update_runtime, "_execute_runtime_step", _fake_step)
    monkeypatch.setattr(
        update_events,
        "record",
        lambda phase, component, status, **_kw: recorded_order.append(f"{component}:{status}"),
    )
    monkeypatch.setenv("AGENT_WORKTREES_UPDATE_PARALLELISM", "3")

    plan = (
        update_runtime_plan.RuntimeUpdateStep("agent-a", "runtime_reconcile", tmp_path / "a", runtime_root=tmp_path / "rt-a"),
        update_runtime_plan.RuntimeUpdateStep("agent-skip", "runtime_reconcile", tmp_path / "s", status="SKIPPED (current)"),
        update_runtime_plan.RuntimeUpdateStep("agent-b", "runtime_reconcile", tmp_path / "b", runtime_root=tmp_path / "rt-b"),
        update_runtime_plan.RuntimeUpdateStep("agent-c", "runtime_reconcile", tmp_path / "c", runtime_root=tmp_path / "rt-c"),
    )
    try:
        ok = update_runtime._reconcile_registered_runtimes(tmp_path, "linux", plan=plan)
    finally:
        marker.reset(token)

    assert ok is True
    assert seen_ctx == {
        "agent-a": "parent-scope",
        "agent-skip": "parent-scope",
        "agent-b": "parent-scope",
        "agent-c": "parent-scope",
    }
    assert recorded_order == [
        "agent-a@copilot-extensions:OK",
        "agent-skip@copilot-extensions:SKIPPED (current)",
        "agent-b@copilot-extensions:OK",
        "agent-c@copilot-extensions:OK",
    ]


def test_planned_module_update_runs_independent_modules_in_parallel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    barrier = threading.Barrier(2, timeout=5.0)
    recorded_order: list[str] = []

    def _fake_step(step: update_runtime_plan.RuntimeUpdateStep) -> str:
        barrier.wait()
        return "OK"

    monkeypatch.setattr(update_runtime, "_execute_runtime_step", _fake_step)
    monkeypatch.setattr(
        update_events,
        "record",
        lambda phase, component, status, **_kw: recorded_order.append(f"{phase}:{component}:{status}"),
    )
    monkeypatch.setenv("AGENT_WORKTREES_UPDATE_PARALLELISM", "2")

    plan = (
        update_runtime_plan.RuntimeUpdateStep("mod-a", "module_update", tmp_path / "a", runtime_root=tmp_path / "rt-a"),
        update_runtime_plan.RuntimeUpdateStep("mod-b", "module_update", tmp_path / "b", runtime_root=tmp_path / "rt-b"),
    )
    ok = update_runtime._update_modules(tmp_path, "linux", None, plan=plan)
    assert ok is True
    assert recorded_order == [
        "module_update:mod-a@copilot-extensions:OK",
        "module_update:mod-b@copilot-extensions:OK",
    ]


def test_planned_reconcile_serializes_duplicate_targets_retirements_and_clamps_parallelism(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delenv("AGENT_WORKTREES_UPDATE_PARALLELISM", raising=False)
    assert update_runtime._reconcile_max_workers() == 3
    monkeypatch.setenv("AGENT_WORKTREES_UPDATE_PARALLELISM", "99")
    assert update_runtime._reconcile_max_workers() == 4
    monkeypatch.setenv("AGENT_WORKTREES_UPDATE_PARALLELISM", "0")
    assert update_runtime._reconcile_max_workers() == 1
    monkeypatch.setenv("AGENT_WORKTREES_UPDATE_PARALLELISM", "not-an-int")
    assert update_runtime._reconcile_max_workers() == 3

    caller_tid = threading.get_ident()
    tids: list[int] = []
    shared_root = tmp_path / "shared-rt"

    def _fake_step(_step: update_runtime_plan.RuntimeUpdateStep) -> str:
        tids.append(threading.get_ident())
        return "OK"

    monkeypatch.setattr(update_runtime, "_execute_runtime_step", _fake_step)
    # Shared runtime_root and runtime_retirement steps must run serially on caller thread.
    plan = (
        update_runtime_plan.RuntimeUpdateStep("agent-x", "runtime_reconcile", tmp_path / "x", runtime_root=shared_root),
        update_runtime_plan.RuntimeUpdateStep("agent-y", "runtime_reconcile", tmp_path / "y", runtime_root=shared_root),
        update_runtime_plan.RuntimeUpdateStep("agent-retire", "runtime_retirement", tmp_path / "r", runtime_root=tmp_path / "rt-r"),
    )
    outcomes = update_runtime._execute_planned_steps(plan)
    assert [status for status, _elapsed in outcomes] == ["OK", "OK", "OK"]
    assert tids == [caller_tid, caller_tid, caller_tid]


def test_planned_reconcile_drains_siblings_before_propagating_worker_exception(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    started = threading.Event()
    sibling_finished = threading.Event()

    def _fake_step(step: update_runtime_plan.RuntimeUpdateStep) -> str:
        if step.name == "agent-boom":
            started.wait(timeout=5.0)
            raise RuntimeError("boom")
        started.set()
        threading.Event().wait(0.05)
        sibling_finished.set()
        return "OK"

    monkeypatch.setattr(update_runtime, "_execute_runtime_step", _fake_step)
    monkeypatch.setenv("AGENT_WORKTREES_UPDATE_PARALLELISM", "2")
    plan = (
        update_runtime_plan.RuntimeUpdateStep("agent-boom", "runtime_reconcile", tmp_path / "a", runtime_root=tmp_path / "rt-a"),
        update_runtime_plan.RuntimeUpdateStep("agent-sibling", "runtime_reconcile", tmp_path / "b", runtime_root=tmp_path / "rt-b"),
    )
    with pytest.raises(RuntimeError, match="boom"):
        update_runtime._execute_planned_steps(plan)
    assert sibling_finished.is_set()


def test_update_events_record_and_diagnostics_are_thread_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events_seen: list[tuple[str, str]] = []

    class _FakeRun:
        def target(self, phase: str, component: str, *_a: Any, **_kw: Any) -> None:
            events_seen.append((phase, component))

        def emit(self, phase: str, component: str, *_a: Any, **_kw: Any) -> None:
            events_seen.append((f"emit:{phase}", component))

    monkeypatch.setattr(update_events, "_run", _FakeRun())
    monkeypatch.setattr(update_events, "_required_failures", set())

    barrier = threading.Barrier(4, timeout=5.0)

    def _worker(idx: int) -> None:
        barrier.wait()
        update_events.installer_diagnostics(f"app-{idx}", {"path": f"/tmp/{idx}"}, phase="runtime_reconcile")
        update_events.record("runtime_reconcile", f"app-{idx}", "OK" if idx % 2 == 0 else "installer exited 1")

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
        assert not t.is_alive()

    assert len(events_seen) == 8
    assert "other" in update_events._required_failures
