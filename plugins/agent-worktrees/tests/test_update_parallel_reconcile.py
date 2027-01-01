"""Bounded parallel execution and thread-safety tests for planned runtime updates."""

from __future__ import annotations

import contextvars
from pathlib import Path
import threading
from typing import Any

import pytest

from agent_worktrees import config as cfg, update_events, update_runtime, update_runtime_plan


def _configure_parallelism(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: object,
) -> Path:
    """Point global ``config.yaml`` at an isolated file with ``update_parallelism``."""
    config_file = tmp_path / "global-config.yaml"
    if value is None:
        config_file.write_text("{}\n", encoding="utf-8")
    else:
        config_file.write_text(f"update_parallelism: {value!r}\n", encoding="utf-8")
    monkeypatch.setattr(cfg, "active_project", lambda: None)
    monkeypatch.setattr(cfg, "global_config_path", lambda: config_file)
    return config_file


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
    _configure_parallelism(monkeypatch, tmp_path, 3)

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
    _configure_parallelism(monkeypatch, tmp_path, 2)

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
    # Default when unset in config.yaml, and env-var overrides are ignored.
    _configure_parallelism(monkeypatch, tmp_path, None)
    monkeypatch.setenv("AGENT_WORKTREES_UPDATE_PARALLELISM", "1")
    assert update_runtime._reconcile_max_workers() == 3

    # Clamping and invalid/bool rejection from global config.yaml.
    _configure_parallelism(monkeypatch, tmp_path, 99)
    assert update_runtime._reconcile_max_workers() == 4
    _configure_parallelism(monkeypatch, tmp_path, 0)
    assert update_runtime._reconcile_max_workers() == 1
    _configure_parallelism(monkeypatch, tmp_path, True)
    assert update_runtime._reconcile_max_workers() == 3
    _configure_parallelism(monkeypatch, tmp_path, "not-an-int")
    assert update_runtime._reconcile_max_workers() == 3

    # Project machine-local config.yaml and active project drop-ins override global config.yaml
    # even when global config.yaml carries a different legacy repo_name.
    global_cfg = _configure_parallelism(monkeypatch, tmp_path, 4)
    global_cfg.write_text("repo_name: old\nupdate_parallelism: 4\n", encoding="utf-8")
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    project_cfg = project_dir / "config.yaml"
    project_cfg.write_text("{}\n", encoding="utf-8")
    seen_projects: list[str] = []
    real_load_config_d = cfg._load_config_d

    def _recording_load_config_d(directory: Path, *, project_name: str = "", **kw: Any) -> dict[str, Any]:
        seen_projects.append(project_name)
        if project_name == "demo":
            return {"update_parallelism": 1}
        return real_load_config_d(directory, project_name=project_name, **kw)

    monkeypatch.setattr(cfg, "active_project", lambda: "demo")
    monkeypatch.setattr(cfg, "default_config_path", lambda: project_cfg)
    monkeypatch.setattr(cfg, "_load_config_d", _recording_load_config_d)
    assert update_runtime._reconcile_max_workers() == 1
    assert seen_projects == ["demo"]
    monkeypatch.setattr(cfg, "_load_config_d", real_load_config_d)

    project_cfg.write_text("update_parallelism: 2\n", encoding="utf-8")
    assert update_runtime._reconcile_max_workers() == 2

    # Config.load_config() exposes the same file-backed update_parallelism field.
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    project_cfg.write_text(
        f"update_parallelism: 2\nrepos:\n  demo:\n    anchor: {str(anchor)!r}\n",
        encoding="utf-8",
    )
    loaded = cfg.load_config(project_cfg, project="demo", include_knowledge_preferences=False)
    assert loaded.update_parallelism == 2
    assert global_cfg.exists()
    _configure_parallelism(monkeypatch, tmp_path, None)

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
    outcomes, error = update_runtime._execute_planned_steps(plan)
    assert error is None
    assert [outcomes[i][0] for i in range(len(plan))] == ["OK", "OK", "OK"]
    assert tids == [caller_tid, caller_tid, caller_tid]


def test_prepared_source_without_application_stays_serial_outside_worker_pool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from types import SimpleNamespace
    from typing import cast

    caller_tid = threading.get_ident()
    tids: dict[str, int] = {}

    def _fake_step(step: update_runtime_plan.RuntimeUpdateStep) -> str:
        tids[step.name] = threading.get_ident()
        return "OK"

    monkeypatch.setattr(update_runtime, "_execute_runtime_step", _fake_step)
    _configure_parallelism(monkeypatch, tmp_path, 3)

    non_app_source = cast(Any, SimpleNamespace(application=None))
    app_source = cast(Any, SimpleNamespace(application=object()))
    plan = (
        update_runtime_plan.RuntimeUpdateStep(
            "agent-probe-a", "runtime_reconcile", tmp_path / "a",
            runtime_root=tmp_path / "rt-a", source=non_app_source,
        ),
        update_runtime_plan.RuntimeUpdateStep(
            "agent-probe-b", "runtime_reconcile", tmp_path / "b",
            runtime_root=tmp_path / "rt-b", source=non_app_source,
        ),
        update_runtime_plan.RuntimeUpdateStep(
            "agent-app-c", "runtime_reconcile", tmp_path / "c",
            runtime_root=tmp_path / "rt-c", source=app_source,
        ),
    )
    outcomes, error = update_runtime._execute_planned_steps(plan)
    assert error is None
    assert [outcomes[i][0] for i in range(len(plan))] == ["OK", "OK", "OK"]
    assert tids["agent-probe-a"] == caller_tid
    assert tids["agent-probe-b"] == caller_tid


def test_no_plan_module_update_stays_serial_for_multiple_modules(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    caller_tid = threading.get_ident()
    tids: list[int] = []
    fake_plan = (
        update_runtime_plan.RuntimeUpdateStep("mod-a", "module_update", tmp_path / "a", runtime_root=tmp_path / "rt-a"),
        update_runtime_plan.RuntimeUpdateStep("mod-b", "module_update", tmp_path / "b", runtime_root=tmp_path / "rt-b"),
    )
    def _record_tid(_step: update_runtime_plan.RuntimeUpdateStep) -> str:
        tids.append(threading.get_ident())
        return "OK"

    monkeypatch.setattr(update_runtime_plan, "plan_modules", lambda *_a, **_kw: fake_plan)
    monkeypatch.setattr(update_runtime, "_execute_runtime_step", _record_tid)
    _configure_parallelism(monkeypatch, tmp_path, 3)

    assert update_runtime._update_modules(tmp_path, "linux", None, targets={}) is True
    assert tids == [caller_tid, caller_tid]


def test_planned_reconcile_and_module_update_record_completed_siblings_before_reraising(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    started = threading.Event()
    sibling_finished = threading.Event()
    recorded: list[tuple[str, str, str]] = []

    def _fake_step(step: update_runtime_plan.RuntimeUpdateStep) -> str:
        if step.name == "agent-boom":
            started.wait(timeout=5.0)
            raise RuntimeError("boom")
        started.set()
        threading.Event().wait(0.05)
        sibling_finished.set()
        return "OK"

    monkeypatch.setattr(update_runtime, "_execute_runtime_step", _fake_step)
    monkeypatch.setattr(
        update_events,
        "record",
        lambda phase, component, status, **_kw: recorded.append((phase, component, status)),
    )
    _configure_parallelism(monkeypatch, tmp_path, 2)

    reconcile_plan = (
        update_runtime_plan.RuntimeUpdateStep("agent-boom", "runtime_reconcile", tmp_path / "a", runtime_root=tmp_path / "rt-a"),
        update_runtime_plan.RuntimeUpdateStep("agent-sibling", "runtime_reconcile", tmp_path / "b", runtime_root=tmp_path / "rt-b"),
    )
    with pytest.raises(RuntimeError, match="boom"):
        update_runtime._reconcile_registered_runtimes(tmp_path, "linux", plan=reconcile_plan)
    assert sibling_finished.is_set()
    assert ("runtime_reconcile", "agent-sibling@copilot-extensions", "OK") in recorded

    started.clear()
    sibling_finished.clear()
    recorded.clear()
    module_plan = (
        update_runtime_plan.RuntimeUpdateStep("agent-boom", "module_update", tmp_path / "a", runtime_root=tmp_path / "rt-a"),
        update_runtime_plan.RuntimeUpdateStep("agent-sibling", "module_update", tmp_path / "b", runtime_root=tmp_path / "rt-b"),
    )
    with pytest.raises(RuntimeError, match="boom"):
        update_runtime._update_modules(tmp_path, "linux", None, plan=module_plan)
    assert sibling_finished.is_set()
    assert ("module_update", "agent-sibling@copilot-extensions", "OK") in recorded


def test_parallel_interruption_cancels_queued_steps_and_signals_active_workers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_worktrees import _update_parallel, installer_run

    worker_started = threading.Event()
    worker_cancelled = threading.Event()
    queued_ran: list[str] = []

    def _fake_step(step: update_runtime_plan.RuntimeUpdateStep) -> str:
        if step.name == "agent-queued":
            queued_ran.append(step.name)
            return "OK"
        cancel = _update_parallel.current_cancel_event()
        assert cancel is not None
        worker_started.set()
        # Simulate installer_run polling cancel_event via on_wait until interrupted.
        assert cancel.wait(timeout=5.0), "cancel event was not signalled on interruption"
        worker_cancelled.set()
        raise _update_parallel._ParallelUpdateCancelled("cancelled")

    # Interrupt the caller while waiting on as_completed() with max_workers=1-style
    # saturation (2 workers for 3 steps -> 1 step stays queued in the pool).
    real_as_completed = _update_parallel.as_completed

    def _interrupting_as_completed(fs: Any) -> Any:
        assert worker_started.wait(timeout=5.0)
        raise KeyboardInterrupt("Ctrl-C")
        yield from real_as_completed(fs)  # pragma: no cover

    monkeypatch.setattr(_update_parallel, "as_completed", _interrupting_as_completed)
    _configure_parallelism(monkeypatch, tmp_path, 2)
    plan = (
        update_runtime_plan.RuntimeUpdateStep("agent-run-1", "runtime_reconcile", tmp_path / "a", runtime_root=tmp_path / "rt-a"),
        update_runtime_plan.RuntimeUpdateStep("agent-run-2", "runtime_reconcile", tmp_path / "b", runtime_root=tmp_path / "rt-b"),
        update_runtime_plan.RuntimeUpdateStep("agent-queued", "runtime_reconcile", tmp_path / "c", runtime_root=tmp_path / "rt-c"),
    )
    outcomes, error = _update_parallel.execute_planned_steps(plan, _fake_step, parallel=True)
    assert isinstance(error, KeyboardInterrupt)
    assert worker_cancelled.is_set()
    assert queued_ran == []
    assert outcomes == {}

    # Also verify installer_run._run_installer honours an already-set cancel event
    # before spawning any child process.
    ev = threading.Event()
    ev.set()
    tok = _update_parallel._CANCEL_EVENT.set(ev)
    try:
        with pytest.raises(KeyboardInterrupt, match="parallel runtime update cancelled"):
            installer_run._run_installer(
                ["echo", "never-runs"], cwd=tmp_path, env={}, deadline_s=5.0,
                target_version=None, receipt=None, log=None, output_fd=None,
                require_tree_exit=False, output_spools=None,
            )
    finally:
        _update_parallel._CANCEL_EVENT.reset(tok)


def test_parallel_preserves_multiple_worker_and_shutdown_cleanup_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_worktrees import _update_parallel

    class _CleanupError(RuntimeError):
        pass

    # 1. Multiple sibling exceptions must all be preserved (never silently drop the second).
    barrier = threading.Barrier(2, timeout=5.0)

    def _both_fail(step: update_runtime_plan.RuntimeUpdateStep) -> str:
        barrier.wait()
        if step.name == "agent-a":
            raise RuntimeError("worker-a-failed")
        raise _CleanupError("worker-b-cleanup-unconfirmed")

    _configure_parallelism(monkeypatch, tmp_path, 2)
    plan = (
        update_runtime_plan.RuntimeUpdateStep("agent-a", "runtime_reconcile", tmp_path / "a", runtime_root=tmp_path / "rt-a"),
        update_runtime_plan.RuntimeUpdateStep("agent-b", "runtime_reconcile", tmp_path / "b", runtime_root=tmp_path / "rt-b"),
    )
    outcomes, error = _update_parallel.execute_planned_steps(plan, _both_fail, parallel=True)
    assert outcomes == {}
    assert isinstance(error, _update_parallel.ParallelUpdateError)
    types = {type(exc) for exc in error.exceptions}
    assert types == {RuntimeError, _CleanupError}

    # 2. A cleanup failure raised during cancellation shutdown must be preserved alongside Ctrl-C.
    worker_started = threading.Event()

    def _fail_on_cancel(step: update_runtime_plan.RuntimeUpdateStep) -> str:
        cancel = _update_parallel.current_cancel_event()
        assert cancel is not None
        worker_started.set()
        assert cancel.wait(timeout=5.0)
        if step.name == "agent-b":
            raise _CleanupError("job-cleanup-unconfirmed-on-cancel")
        raise _update_parallel._ParallelUpdateCancelled("cancelled")

    def _interrupting_as_completed(_fs: Any) -> Any:
        assert worker_started.wait(timeout=5.0)
        raise KeyboardInterrupt("Ctrl-C")
        yield  # pragma: no cover

    monkeypatch.setattr(_update_parallel, "as_completed", _interrupting_as_completed)
    outcomes2, error2 = _update_parallel.execute_planned_steps(plan, _fail_on_cancel, parallel=True)
    assert outcomes2 == {}
    assert isinstance(error2, _update_parallel.ParallelUpdateAbort)
    assert any(isinstance(exc, KeyboardInterrupt) for exc in error2.exceptions)
    assert any(isinstance(exc, _CleanupError) for exc in error2.exceptions)


def test_required_agent_ssh_stays_serial_and_validation_subprocess_cancels_promptly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import sys
    import time
    from agent_worktrees import _update_parallel

    # 1. Required agent-ssh stays on the caller thread so post-install SSH maintenance
    #    never blocks parallel shutdown on Ctrl-C.
    caller_tid = threading.get_ident()
    tids: dict[str, int] = {}

    def _record(step: update_runtime_plan.RuntimeUpdateStep) -> str:
        tids[step.name] = threading.get_ident()
        return "OK"

    _configure_parallelism(monkeypatch, tmp_path, 3)
    plan = (
        update_runtime_plan.RuntimeUpdateStep("agent-ssh", "runtime_reconcile", tmp_path / "ssh", runtime_root=tmp_path / "rt-ssh", required=True),
        update_runtime_plan.RuntimeUpdateStep("agent-a", "runtime_reconcile", tmp_path / "a", runtime_root=tmp_path / "rt-a"),
        update_runtime_plan.RuntimeUpdateStep("agent-b", "runtime_reconcile", tmp_path / "b", runtime_root=tmp_path / "rt-b"),
    )
    outcomes, error = _update_parallel.execute_planned_steps(plan, _record, parallel=True)
    assert error is None
    assert len(outcomes) == 3
    assert tids["agent-ssh"] == caller_tid

    # 2. run_cancellable_subprocess aborts a long-running child promptly when _CANCEL_EVENT fires.
    ev = threading.Event()
    timer = threading.Timer(0.15, ev.set)
    tok = _update_parallel._CANCEL_EVENT.set(ev)
    started = time.monotonic()
    timer.start()
    try:
        with pytest.raises(_update_parallel._ParallelUpdateCancelled):
            _update_parallel.run_cancellable_subprocess(
                [sys.executable, "-I", "-c", "import time; time.sleep(30)"],
                timeout=30.0,
                env={},
            )
    finally:
        timer.cancel()
        _update_parallel._CANCEL_EVENT.reset(tok)
    assert time.monotonic() - started < 5.0


def test_prepared_runtime_source_validate_cancels_promptly_through_runtime_step(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import json
    import time
    from types import SimpleNamespace
    from typing import cast
    from agent_worktrees import _update_parallel, reconcile, update_runtime_source

    owner = tmp_path / "owner"
    (owner / "scripts").mkdir(parents=True)
    # Slow validator script declaring SOURCE_PIN_ENV so PreparedRuntimeSource.validate()
    # spawns it via run_cancellable_subprocess() inside the real runtime-step pipeline.
    validator = owner / "scripts" / "versioned_runtime_source.py"
    validator.write_text(
        f'SOURCE_PIN_ENV = {update_runtime_source.PIN_ENV!r}\n'
        'import time\n'
        'time.sleep(30)\n',
        encoding="utf-8",
    )
    payload = tmp_path / "payload"
    (payload / "scripts").mkdir(parents=True)
    (payload / "scripts" / "versioned_runtime_source.py").write_text(
        f'SOURCE_PIN_ENV = {update_runtime_source.PIN_ENV!r}\n',
        encoding="utf-8",
    )
    identity = json.dumps({
        "runtime_source": {"package_version": "1.0.0", "plugin": "agent-val"},
        "runtime_version": "1.0.0",
    }, sort_keys=True)
    app_stub = SimpleNamespace(
        payload=payload.resolve(),
        identity=identity,
        helper=lambda name, owner=None: (owner or payload) / "scripts" / name,
        deployed_version=lambda *_a, **_kw: None,
        validate=lambda *_a, **_kw: None,
        verify_global_commands=lambda *_a, **_kw: None,
    )
    prepared = update_runtime_source.PreparedRuntimeSource(
        payload=payload,
        identity=identity,
        application=cast(Any, app_stub),
    )
    monkeypatch.setattr(reconcile, "_home", lambda: tmp_path)
    monkeypatch.setattr(
        "agent_worktrees.reconcile_application_footprint.is_application_footprint_managed",
        lambda *_a, **_kw: False,
    )
    _configure_parallelism(monkeypatch, tmp_path, 2)

    started_validation = threading.Event()
    real_run_cancellable = _update_parallel.run_cancellable_subprocess

    def _observed_run_cancellable(*args: Any, **kwargs: Any) -> Any:
        started_validation.set()
        return real_run_cancellable(*args, **kwargs)

    monkeypatch.setattr(_update_parallel, "run_cancellable_subprocess", _observed_run_cancellable)

    def _interrupt_during_validation(_fs: Any) -> Any:
        assert started_validation.wait(timeout=5.0)
        raise KeyboardInterrupt("Ctrl-C during source validation")
        yield  # pragma: no cover

    monkeypatch.setattr(_update_parallel, "as_completed", _interrupt_during_validation)

    plan = (
        update_runtime_plan.RuntimeUpdateStep(
            "agent-val-a", "runtime_reconcile", owner,
            runtime_root=tmp_path / "rt-a", project_root=tmp_path,
            argv=("echo", "noop"), source=prepared, environment={},
        ),
        update_runtime_plan.RuntimeUpdateStep(
            "agent-val-b", "runtime_reconcile", owner,
            runtime_root=tmp_path / "rt-b", project_root=tmp_path,
            argv=("echo", "noop"), source=prepared, environment={},
        ),
    )
    t0 = time.monotonic()
    outcomes, error = _update_parallel.execute_planned_steps(
        plan, update_runtime._execute_runtime_step, parallel=True,
    )
    assert time.monotonic() - t0 < 8.0
    assert isinstance(error, KeyboardInterrupt)
    assert outcomes == {}


def test_cancellable_subprocess_terminates_descendant_tree_on_cancel(
    tmp_path: Path,
) -> None:
    import importlib
    import sys
    import time
    from agent_worktrees import _update_parallel

    psutil_mod: Any = importlib.import_module("psutil")

    pid_file = tmp_path / "descendant.pid"
    launcher = tmp_path / "spawn_descendant.py"
    launcher.write_text(
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(30)'])\n"
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid), encoding='utf-8')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    ev = threading.Event()
    tok = _update_parallel._CANCEL_EVENT.set(ev)

    def _cancel_once_descendant_live() -> None:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if pid_file.is_file() and pid_file.read_text(encoding="utf-8").strip():
                break
            time.sleep(0.05)
        ev.set()

    canceller = threading.Thread(target=_cancel_once_descendant_live, daemon=True)
    canceller.start()
    started = time.monotonic()
    try:
        with pytest.raises(_update_parallel._ParallelUpdateCancelled):
            _update_parallel.run_cancellable_subprocess(
                [sys.executable, "-I", str(launcher), str(pid_file)],
                timeout=30.0,
                env={},
            )
    finally:
        canceller.join(timeout=5.0)
        _update_parallel._CANCEL_EVENT.reset(tok)

    assert time.monotonic() - started < 10.0
    descendant_pid = int(pid_file.read_text(encoding="utf-8").strip())
    # Allow brief OS process-table settlement after tree kill.
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and psutil_mod.pid_exists(descendant_pid):
        time.sleep(0.05)
    assert not psutil_mod.pid_exists(descendant_pid)


def test_cancellable_subprocess_preserves_cleanup_error_and_live_job_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    import agent_procutil
    from agent_worktrees import _update_parallel
    from agent_worktrees.installer_run import InstallerCleanupError

    class _FakeProc:
        pid = 999999
        returncode = None

        def poll(self) -> None:
            return None

        def kill(self) -> None:
            pass

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            raise subprocess.TimeoutExpired(["fake"], timeout or 0.1)

    class _FailingJob:
        def __init__(self) -> None:
            self.closed = False

        def terminate_and_wait(self, _timeout: float) -> None:
            raise OSError("simulated Job termination failure")

        def close(self) -> None:
            self.closed = True

    fake_proc = _FakeProc()
    fake_job = _FailingJob()
    monkeypatch.setattr(
        agent_procutil,
        "spawn_sync_in_kill_on_close_job",
        lambda *_a, **_kw: (fake_proc, fake_job),
    )

    ev = threading.Event()
    timer = threading.Timer(0.05, ev.set)
    tok = _update_parallel._CANCEL_EVENT.set(ev)
    timer.start()
    try:
        with pytest.raises(InstallerCleanupError) as caught:
            _update_parallel.run_cancellable_subprocess(["fake"], timeout=30.0, env={})
    finally:
        timer.cancel()
        _update_parallel._CANCEL_EVENT.reset(tok)

    from typing import cast

    assert cast(object, caught.value.job) is fake_job
    assert cast(object, caught.value.process) is fake_proc
    assert fake_job.closed is False


def test_parallel_workers_serialize_shared_borrowed_custody_ipc_round_trips(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import importlib
    import os
    import time
    from agent_worktrees import _update_parallel, installer_run

    participant_mod: Any = importlib.import_module("update_driver.participant")

    # Simulate a shared BorrowedCustody IPC pipe where an interleaved _send/_receive
    # would pop another worker's nonce and fail with ParticipantError.
    in_flight = 0
    overlap_detected = False
    pending_nonces: list[str] = []

    def _fake_send(_conn: Any, frame: dict[str, Any]) -> None:
        nonlocal in_flight, overlap_detected
        in_flight += 1
        if in_flight > 1:
            overlap_detected = True
        pending_nonces.append(str(frame["nonce"]))
        time.sleep(0.03)

    def _fake_receive(_conn: Any) -> dict[str, Any]:
        nonlocal in_flight
        nonce = pending_nonces.pop(0)
        in_flight -= 1
        return {"valid": True, "nonce": nonce}

    monkeypatch.setattr(participant_mod, "_send", _fake_send)
    monkeypatch.setattr(participant_mod, "_receive", _fake_receive)

    custody = object.__new__(participant_mod.BorrowedCustody)
    custody._connection = object()
    custody._process_id = os.getpid()
    custody._transport = "fixture-transport"
    custody._source_environ = None
    custody._scope_token = None
    custody._execution_failed = False
    custody.root = tmp_path
    custody.request_id = "req-1"

    token = participant_mod._current_custody.set((custody, "fixture-transport"))
    barrier = threading.Barrier(3, timeout=5.0)
    observed: list[dict[str, str]] = []

    def _worker_step(_step: update_runtime_plan.RuntimeUpdateStep) -> str:
        barrier.wait()
        env = installer_run._participant_environment()
        observed.append(env)
        return "OK"

    monkeypatch.setenv("AGENT_WORKTREES_UPDATE_PARALLELISM", "3")
    plan = (
        update_runtime_plan.RuntimeUpdateStep("agent-a", "runtime_reconcile", tmp_path / "a", runtime_root=tmp_path / "rt-a"),
        update_runtime_plan.RuntimeUpdateStep("agent-b", "runtime_reconcile", tmp_path / "b", runtime_root=tmp_path / "rt-b"),
        update_runtime_plan.RuntimeUpdateStep("agent-c", "runtime_reconcile", tmp_path / "c", runtime_root=tmp_path / "rt-c"),
    )
    try:
        outcomes, error = _update_parallel.execute_planned_steps(plan, _worker_step, parallel=True)
    finally:
        participant_mod._current_custody.reset(token)

    assert error is None
    assert len(outcomes) == 3
    assert len(observed) == 3
    assert all("fixture-transport" in env.values() for env in observed)
    assert overlap_detected is False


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


def test_parallel_preflight_tasks_preserve_order_context_and_heartbeat() -> None:
    from collections.abc import Callable
    import contextvars
    import time
    from agent_worktrees import _update_parallel

    marker: contextvars.ContextVar[str] = contextvars.ContextVar("marker", default="unset")
    tok = marker.set("inherited")
    barrier = threading.Barrier(3, timeout=5.0)
    try:
        def _make_task(idx: int) -> Callable[[], tuple[int, str]]:
            def _run() -> tuple[int, str]:
                barrier.wait()
                return idx, marker.get()
            return _run

        results = _update_parallel.run_parallel_tasks(
            [_make_task(i) for i in range(3)], max_workers=3,
        )
        beats: list[tuple[str, str]] = []
        with _update_parallel.phase_heartbeat(
            "runtime_preflight",
            emit=lambda msg: beats.append((msg, marker.get())),
            interval_s=0.03,
        ):
            time.sleep(0.11)
    finally:
        marker.reset(tok)
    assert results == [(0, "inherited"), (1, "inherited"), (2, "inherited")]
    assert len(beats) >= 2
    assert all("runtime_preflight: still working" in msg and ctx == "inherited" for msg, ctx in beats)


def test_plan_portfolio_runs_engine_modules_and_registered_in_single_parallel_wave(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from types import SimpleNamespace
    from agent_worktrees import _update_parallel

    plugin_dir = tmp_path / "plugins" / "agent-worktrees"
    mod_dir = tmp_path / "plugins" / "agent-bridge"
    reg_dir = tmp_path / "plugins" / "agent-mcp"
    for directory in (plugin_dir, mod_dir, reg_dir):
        directory.mkdir(parents=True)
    (plugin_dir / "modules.json").write_text(
        json.dumps({"modules": [{"name": "agent-bridge", "source": "agent-bridge"}]}),
        encoding="utf-8",
    )

    class _FakeTarget:
        def __init__(self, ctx: Path) -> None:
            self.context = ctx
            self.required = True

        def planning_contexts(self, _name: str) -> tuple[Path, ...]:
            return (self.context,)

    fake_source = SimpleNamespace(application=object())
    sources = {
        "agent-worktrees": fake_source,
        "agent-bridge": fake_source,
        "agent-mcp": fake_source,
    }
    targets = {
        "agent-worktrees": _FakeTarget(tmp_path),
        "agent-bridge": _FakeTarget(tmp_path),
        "agent-mcp": _FakeTarget(tmp_path),
    }
    barrier = threading.Barrier(3, timeout=5.0)

    def _plan_engine(pdir: Path, *_a: Any, **_kw: Any) -> update_runtime_plan.RuntimeUpdateStep:
        barrier.wait()
        return update_runtime_plan.RuntimeUpdateStep("agent-worktrees", "engine_runtime", pdir)

    def _plan_module(name: str, pdir: Path, *_a: Any, **_kw: Any) -> update_runtime_plan.RuntimeUpdateStep:
        barrier.wait()
        return update_runtime_plan.RuntimeUpdateStep(name, "module_update", pdir)

    def _plan_registered(name: str, *_a: Any, **_kw: Any) -> update_runtime_plan.RuntimeUpdateStep:
        barrier.wait()
        return update_runtime_plan.RuntimeUpdateStep(name, "runtime_reconcile", reg_dir)

    monkeypatch.setattr(_update_parallel, "reconcile_max_workers", lambda: 3)
    monkeypatch.setattr(update_runtime_plan, "plan_engine", _plan_engine)
    monkeypatch.setattr(update_runtime_plan, "plan_module", _plan_module)
    monkeypatch.setattr(update_runtime_plan, "plan_registered", _plan_registered)
    monkeypatch.setattr(update_runtime_plan, "_live_directory_lookup", lambda *_a, **_kw: ("inactive", None))

    engine, modules, registered = update_runtime_plan.plan_portfolio(
        plugin_dir, "linux", None, force=False,
        targets=targets,  # type: ignore[arg-type]
        force_runtimes=(),
        sources=sources,  # type: ignore[arg-type]
    )
    assert engine is not None and engine.name == "agent-worktrees"
    assert [step.name for step in modules] == ["agent-bridge"]
    assert [step.name for step in registered] == ["agent-mcp"]


def test_overlapping_preflight_scripts_preserve_sys_argv(tmp_path: Path) -> None:
    import sys
    from agent_worktrees import _preflight_inprocess

    script = tmp_path / "probe.py"
    script.write_text("import sys, time; time.sleep(0.05); print(sys.argv[1])\n", encoding="utf-8")
    original_argv = list(sys.argv)
    barrier = threading.Barrier(2, timeout=5.0)
    outputs: list[tuple[int, str]] = []

    def _run_probe(tag: str) -> None:
        barrier.wait()
        outputs.append(
            _preflight_inprocess.run_preflight_script(
                script, [tag], cwd=tmp_path, environment={}, timeout_s=10.0,
            )
        )

    t1 = threading.Thread(target=_run_probe, args=("alpha",))
    t2 = threading.Thread(target=_run_probe, args=("beta",))
    t1.start(); t2.start()
    t1.join(timeout=5.0); t2.join(timeout=5.0)
    assert sys.argv == original_argv
    assert sorted(outputs) == [(0, "alpha\n"), (0, "beta\n")]


def test_partitioned_plan_keeps_global_mutating_probes_serial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from types import SimpleNamespace
    from typing import cast

    caller_tid = threading.get_ident()
    tids: dict[str, int] = {}
    app_source = cast(Any, SimpleNamespace(application=object()))
    legacy_source = cast(Any, SimpleNamespace(application=None))

    def _record(name: str) -> update_runtime_plan.RuntimeUpdateStep:
        tids[name] = threading.get_ident()
        return update_runtime_plan.RuntimeUpdateStep(name, "runtime_reconcile", tmp_path / name)

    _configure_parallelism(monkeypatch, tmp_path, 3)
    steps = update_runtime_plan._run_partitioned_plan([
        (update_runtime_plan._can_parallelize_plan("agent-index", app_source), lambda: _record("agent-index")),
        (update_runtime_plan._can_parallelize_plan("agent-bridge", app_source), lambda: _record("agent-bridge")),
        (update_runtime_plan._can_parallelize_plan("agent-vault", app_source), lambda: _record("agent-vault")),
        (update_runtime_plan._can_parallelize_plan("agent-legacy", legacy_source), lambda: _record("agent-legacy")),
        (update_runtime_plan._can_parallelize_plan("agent-mcp", app_source), lambda: _record("agent-mcp")),
    ])
    assert [s.name for s in steps] == [
        "agent-index", "agent-bridge", "agent-vault", "agent-legacy", "agent-mcp",
    ]
    assert tids["agent-index"] == caller_tid
    assert tids["agent-vault"] == caller_tid
    assert tids["agent-legacy"] == caller_tid


def test_prepared_application_current_step_avoids_duplicate_deployed_version_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from types import SimpleNamespace
    from typing import cast
    from agent_worktrees import reconcile

    probe_calls = 0

    def _deployed(root: Path, owner: Path) -> str:
        nonlocal probe_calls
        probe_calls += 1
        return "1.0.0+source.aaa.profile.1234567890abcdef"

    app = SimpleNamespace(
        version="1.0.0+source.aaa.profile.1234567890abcdef",
        payload=tmp_path / "payload",
        deployed_version=_deployed,
        validate=lambda *_a, **_kw: None,
        resolved_runtime_scope=lambda *_a, **_kw: "universal",
    )
    source = SimpleNamespace(
        payload=tmp_path / "payload",
        identity='{"runtime_source":{"package_version":"1.0.0","plugin":"agent-demo"},"runtime_version":"1.0.0+source.aaa"}',
        version="1.0.0+source.aaa.profile.1234567890abcdef",
        application=app,
        validate=lambda *_a, **_kw: None,
        deployed_version=lambda root, owner, **_kw: _deployed(root, owner),
    )
    (tmp_path / "payload").mkdir()
    owner = tmp_path / "owner"
    owner.mkdir()
    for d in (owner, tmp_path / "payload"):
        (d / "plugin.json").write_text(
            '{"name":"agent-demo","version":"1.0.0","runtimeScope":"universal"}',
            encoding="utf-8",
        )
    monkeypatch.setattr(reconcile, "runtime_installer_environment", lambda _n, _p: ({}, tmp_path / "rt"))
    monkeypatch.setattr(reconcile, "core_installed_payload_dir", lambda _n: owner)
    monkeypatch.setattr(reconcile, "hook_shims_drifted", lambda _p: False)
    monkeypatch.setattr(update_runtime_plan, "_machine_gate_blocks", lambda *_a: False)

    step = update_runtime_plan.plan_module(
        "agent-demo", owner, "linux", force=False, source=cast(Any, source),
    )
    assert step.status == "SKIPPED (current)"
    assert probe_calls == 1


def test_phase_heartbeat_emits_during_locked_probe_and_stops_on_teardown() -> None:
    import io
    import sys
    import time
    from agent_worktrees import _preflight_inprocess, _update_parallel

    captured = io.StringIO()
    redirected = io.StringIO()
    orig_stdout = sys.stdout
    sys.stdout = captured
    try:
        with _update_parallel.phase_heartbeat("runtime_preflight", interval_s=0.03):
            with _preflight_inprocess._INPROCESS_LOCK:
                sys.stdout = redirected
                try:
                    time.sleep(0.11)
                finally:
                    sys.stdout = captured
        count_after_exit = len(captured.getvalue().splitlines())
        time.sleep(0.08)
    finally:
        sys.stdout = orig_stdout
    assert count_after_exit >= 2
    assert len(captured.getvalue().splitlines()) == count_after_exit
    assert redirected.getvalue() == ""


def test_application_profile_probe_cancels_promptly_under_parallel_preflight(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import json
    import time
    from agent_worktrees import _update_parallel, update_runtime_target

    owner = tmp_path / "owner"
    (owner / "scripts").mkdir(parents=True)
    planner = owner / "scripts" / "planner.py"
    planner.write_text("import time; time.sleep(30)\n", encoding="utf-8")
    (owner / "runtime-source-target.json").write_text(
        json.dumps({"schema": "copilot-extensions.runtime-source-target-provider", "version": 1, "planner": "scripts/planner.py"}),
        encoding="utf-8",
    )
    started = threading.Event()
    real_run = _update_parallel.run_cancellable_subprocess

    def _observed(*args: Any, **kwargs: Any) -> Any:
        started.set()
        return real_run(*args, **kwargs)

    monkeypatch.setattr(_update_parallel, "run_cancellable_subprocess", _observed)

    def _interrupt(_fs: Any) -> Any:
        assert started.wait(timeout=5.0)
        raise KeyboardInterrupt("Ctrl-C during profile probe")
        yield  # pragma: no cover

    monkeypatch.setattr(_update_parallel, "as_completed", _interrupt)
    t0 = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        _update_parallel.run_parallel_tasks([
            lambda: update_runtime_target.application_profile("agent-containers", owner, tmp_path / "rt-a", {}),
            lambda: update_runtime_target.application_profile("agent-containers", owner, tmp_path / "rt-b", {}),
        ], max_workers=2)
    assert time.monotonic() - t0 < 8.0


def test_run_parallel_tasks_cancels_started_worker_on_submit_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from concurrent.futures import ThreadPoolExecutor
    from agent_worktrees import _update_parallel

    started = threading.Event()
    cancelled = threading.Event()

    def _slow_worker() -> str:
        ev = _update_parallel.current_cancel_event()
        assert ev is not None
        started.set()
        assert ev.wait(timeout=5.0)
        cancelled.set()
        raise _update_parallel._ParallelUpdateCancelled("cancelled during submit")

    real_submit = ThreadPoolExecutor.submit
    calls = 0

    def _interrupt_on_second(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            assert started.wait(timeout=5.0)
            raise KeyboardInterrupt("Ctrl-C during submit")
        return real_submit(self, *args, **kwargs)

    monkeypatch.setattr(ThreadPoolExecutor, "submit", _interrupt_on_second)
    t0 = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        _update_parallel.run_parallel_tasks([_slow_worker, _slow_worker], max_workers=2)
    assert cancelled.is_set()
    assert time.monotonic() - t0 < 5.0


def test_phase_heartbeat_teardown_is_immediate_when_sink_blocks() -> None:
    import time
    from agent_worktrees import _update_parallel

    entered = threading.Event()
    release = threading.Event()
    delivered: list[str] = []

    def _blocking_sink(msg: str) -> None:
        delivered.append(msg)
        entered.set()
        release.wait(timeout=5.0)

    threads_before = threading.active_count()
    t0 = time.monotonic()
    try:
        with _update_parallel.phase_heartbeat("blocked-phase", emit=_blocking_sink, interval_s=0.02):
            assert entered.wait(timeout=2.0)
            # Let a second beat queue while sink is blocked.
            time.sleep(0.05)
        exit_elapsed = time.monotonic() - t0
        assert exit_elapsed < 1.0
        # Additional phases reuse the shared dispatcher without accumulating threads.
        with _update_parallel.phase_heartbeat("second-phase", emit=lambda _m: None, interval_s=0.02):
            pass
        assert threading.active_count() <= threads_before + 2
    finally:
        release.set()
    time.sleep(0.05)
    # Any beat queued after the first blocked beat must have been dropped on close.
    assert len(delivered) == 1


def test_run_parallel_tasks_ignores_induced_cancellation_after_primary_error() -> None:
    from agent_worktrees import _update_parallel

    sibling_waiting = threading.Event()
    queued_ran: list[str] = []

    def _primary_fail() -> str:
        assert sibling_waiting.wait(timeout=5.0)
        raise ValueError("primary-boom")

    def _cooperative_sibling() -> str:
        ev = _update_parallel.current_cancel_event()
        assert ev is not None
        sibling_waiting.set()
        assert ev.wait(timeout=5.0)
        raise _update_parallel._ParallelUpdateCancelled("sibling cancelled")

    def _queued_sibling() -> str:
        queued_ran.append("ran")
        return "ok"

    with pytest.raises(ValueError, match="primary-boom"):
        _update_parallel.run_parallel_tasks(
            [_primary_fail, _cooperative_sibling, _queued_sibling], max_workers=2,
        )
    assert queued_ran == []

    # Also verify cancellation-first completion order still preserves ValueError.
    cancelled_first = threading.Event()
    sibling_ready = threading.Event()

    def _delayed_primary_fail() -> str:
        assert sibling_ready.wait(timeout=5.0)
        ev = _update_parallel.current_cancel_event()
        assert ev is not None
        ev.set()
        assert cancelled_first.wait(timeout=5.0)
        raise ValueError("primary-boom-second")

    def _cancels_first() -> str:
        ev = _update_parallel.current_cancel_event()
        assert ev is not None
        sibling_ready.set()
        assert ev.wait(timeout=5.0)
        cancelled_first.set()
        raise _update_parallel._ParallelUpdateCancelled("cancelled first")

    with pytest.raises(ValueError, match="primary-boom-second"):
        _update_parallel.run_parallel_tasks([_delayed_primary_fail, _cancels_first], max_workers=2)




