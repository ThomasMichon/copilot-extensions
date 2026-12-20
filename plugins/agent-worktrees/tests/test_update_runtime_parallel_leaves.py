"""Bounded parallel leaf runtimes followed by a strict serial tail."""

from __future__ import annotations

import contextvars
import dataclasses
import json
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import installer_run, output, update_events, update_installer_process
from agent_worktrees import update_runtime, update_runtime_plan
from agent_worktrees.installer_capabilities import HUMAN_UTF8_ENV

PLUGINS = Path(__file__).resolve().parents[2]
_MARKER: contextvars.ContextVar[str] = contextvars.ContextVar("parallel_leaf_marker", default="unset")
Journal = tuple[list[tuple[str, str]], dict[str, Any]]
LEAVES = ("agent-containers", "agent-machines")


def _step(tmp_path: Path, name: str, *, leaf: bool, **manifest: object) -> update_runtime_plan.RuntimeUpdateStep:
    payload = tmp_path / name
    (payload / "scripts").mkdir(parents=True)
    document = {"name": name, **({"parallelLeafReconcile": True} if leaf else {}), **manifest}
    (payload / "plugin.json").write_text(json.dumps(document), encoding="utf-8")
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
    leaves = [_step(tmp_path, name, leaf=True) for name in LEAVES]
    tail = [_step(tmp_path, name, leaf=False) for name in ("agent-pull-requests", "agent-mcp", "agent-logger")]
    barrier = threading.Barrier(len(leaves), timeout=10)
    lock = threading.Lock()
    finished: list[str] = []
    calls: list[tuple[str, dict[str, Any]]] = []

    def execute(step: update_runtime_plan.RuntimeUpdateStep, **options: Any) -> str:
        with lock:
            calls.append((step.name, options))
        if step.name not in LEAVES:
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
    plan = tuple(_step(tmp_path, name, leaf=True) for name in LEAVES)

    assert update_runtime._reconcile_registered_runtimes(tmp_path, "linux", plan=plan)
    assert seen == [(True, {}), (True, {})]


def test_buffered_installer_lines_bypass_an_active_human_operation(monkeypatch: pytest.MonkeyPatch) -> None:
    operations: list[bool] = []

    @contextmanager
    def human_operation(label: str, *, enabled: bool) -> Iterator[None]:
        operations.append(enabled)
        yield None

    @contextmanager
    def native_output() -> Iterator[None]:
        yield None

    def run_installer(argv: object, **kwargs: Any) -> SimpleNamespace:
        assert "output_fd" not in kwargs
        kwargs["log"]("installer line")
        return SimpleNamespace(status="OK")

    monkeypatch.setattr(output, "current_operation", lambda: object())
    monkeypatch.setattr(output, "human_operation", human_operation)
    monkeypatch.setattr(output, "native_output", native_output)
    monkeypatch.setattr(installer_run, "run_installer", run_installer)
    captured: list[str] = []

    result = update_installer_process._run_human_installer(
        ["installer"], label="agent-machines", receipt_owned=True, capture_log=captured,
    )

    # The worker never draws its own progress; the main thread replays the lines in plan order.
    assert result.status == "OK" and captured == ["installer line"] and operations == [False]


@contextmanager
def _no_native_output() -> Iterator[None]:
    yield None


def _quiet_operation(monkeypatch: pytest.MonkeyPatch, operations: list[bool]) -> None:
    @contextmanager
    def human_operation(label: str, *, enabled: bool) -> Iterator[None]:
        operations.append(enabled)
        yield None

    monkeypatch.setattr(output, "current_operation", lambda: object())
    monkeypatch.setattr(output, "human_operation", human_operation)
    monkeypatch.setattr(output, "native_output", _no_native_output)


@pytest.mark.parametrize("fails", [False, True], ids=["exit", "exception"])
def test_buffered_credential_continuation_is_coalesced_and_flushed(
    monkeypatch: pytest.MonkeyPatch, fails: bool,
) -> None:
    human = pytest.importorskip("update_telemetry.human")
    operations: list[bool] = []
    _quiet_operation(monkeypatch, operations)

    scheme = "Bea" + "rer"  # split literal, matching redact.py's own convention

    def run_installer(argv: object, **kwargs: Any) -> SimpleNamespace:
        kwargs["log"](scheme)
        kwargs["log"]("super-secret-token")
        kwargs["log"](scheme)  # a trailing prefix still pending at exit
        if fails:
            raise RuntimeError("installer crashed")
        return SimpleNamespace(status="OK")

    monkeypatch.setattr(installer_run, "run_installer", run_installer)
    captured: list[str] = []
    try:
        update_installer_process._run_human_installer(
            ["installer"], label="agent-machines", receipt_owned=True, capture_log=captured,
        )
    except RuntimeError:
        assert fails

    assert captured == [f"{scheme}\nsuper-secret-token", scheme]
    assert "super-secret-token" not in human.redact(captured[0])
    assert operations == [False]


@pytest.mark.parametrize("supported", [True, False])
def test_buffered_powershell_target_keeps_the_utf8_contract(
    monkeypatch: pytest.MonkeyPatch, supported: bool,
) -> None:
    operations: list[bool] = []
    _quiet_operation(monkeypatch, operations)
    environments: list[dict[str, str]] = []

    def run_installer(argv: object, **kwargs: Any) -> SimpleNamespace:
        environments.append(kwargs["env"])
        return SimpleNamespace(status="OK")

    target = Path("install.ps1")  # created before os.name is pinned below
    monkeypatch.setattr(installer_run, "run_installer", run_installer)
    monkeypatch.setattr(update_installer_process, "powershell_file_target", lambda argv: target)
    monkeypatch.setattr(update_installer_process, "powershell_human_utf8_supported", lambda path: supported)
    monkeypatch.setattr(os, "name", "nt")

    update_installer_process._run_human_installer(
        ["pwsh", "-File", "install.ps1"], label="agent-machines", receipt_owned=True,
        capture_log=[], env={HUMAN_UTF8_ENV: "stale"},
    )

    expected = "1" if supported else None
    assert environments[0].get(HUMAN_UTF8_ENV) == expected
    assert operations == [False]  # no child human operation is opened


@pytest.mark.parametrize(
    "variant",
    ["undeclared", "non-bool", "zero-downtime", "service", "scheduled-task", "resolved", "no-manifest"],
)
def test_leaf_classification_fails_closed(tmp_path: Path, variant: str) -> None:
    overrides: dict[str, dict[str, object]] = {
        "zero-downtime": {"zeroDowntimeUpdate": True}, "non-bool": {"parallelLeafReconcile": "true"},
    }
    manifest = overrides.get(variant, {})
    step = _step(tmp_path, "agent-machines", leaf=variant != "undeclared", **manifest)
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
    assert update_runtime._is_parallel_leaf_step(_step(tmp_path / "plain", "agent-machines", leaf=True)) is True


def _declared_leaves() -> list[Path]:
    return sorted(
        manifest.parent for manifest in PLUGINS.glob("*/plugin.json")
        if json.loads(manifest.read_text(encoding="utf-8")).get("parallelLeafReconcile") is True
    )


@pytest.mark.guard
def test_declared_leaves_own_no_service_task_route_or_unguarded_path_write() -> None:
    declared = _declared_leaves()
    assert {plugin.name for plugin in declared} == set(LEAVES)
    for plugin in declared:
        manifest = json.loads((plugin / "plugin.json").read_text(encoding="utf-8"))
        assert not manifest.get("zeroDowntimeUpdate")
        assert not (plugin / "scripts" / "service.yaml").exists()
        assert not (plugin / "scripts" / "windows-scheduled-task.ps1").exists()
        for script in (plugin / "scripts").glob("*"):
            if script.stem not in {"install", "init"}:
                continue
            text = script.read_text(encoding="utf-8", errors="replace")
            for marker in (
                "restart --if-running", "Register-ScheduledTask", "Set-ScheduledTask", "publish_incoming",
            ):
                assert marker not in text, f"{script} owns a service, task or route: {marker}"
            if "Set-CopilotPersistentEnvironmentVariable -Name 'PATH'" in text:
                assert "copilot-extensions-user-path-update" in text, f"{script} writes User PATH unguarded"


@pytest.mark.guard
def test_service_owning_runtimes_never_declare_parallel_leaf() -> None:
    names = {plugin.name for plugin in _declared_leaves()}
    assert not {"agent-mcp", "agent-pull-requests", "agent-logger"} & names
