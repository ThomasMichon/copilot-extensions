"""Tests for Bridge service-owned automatic graceful slot adoption (CE #6389 Slice 2)."""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from zdd import breadcrumb, cutover_lock, diagnostics, routing

import agent_bridge
from agent_bridge import auto_adopt, self_retire
from agent_bridge.auto_adopt import (
    AutoAdoptEvaluation,
    AutoAdoptPlan,
    AutoAdoptSettings,
    default_auto_adopt_status,
    evaluate_auto_adopt_candidate,
    read_last_auto_adopt_outcome,
    revalidate_auto_adopt_request,
    run_auto_adopt_loop,
    write_auto_adopt_request,
)
from agent_bridge.client import BridgeClient
from agent_bridge.install_paths import CONFIG_DIR_ENV, INSTALL_DIR_ENV

_DUMMY_RUNTIME_IDENTITY = f"{'a' * 32}:{'b' * 64}"


def _make_complete_slot(
    install_root: Path,
    version: str,
    *,
    platform_name: str = "win32",
    with_complete: bool = True,
    complete_version: str | None = None,
    with_receipt: bool = True,
    receipt_version: str | None = None,
    receipt_state: str = "installed",
    with_interpreter: bool = True,
    supports_auto_adopt_request: bool = True,
    with_retention_bootstrap: bool = True,
) -> Path:
    slot = install_root / "versions" / version
    slot.mkdir(parents=True, exist_ok=True)
    if with_complete:
        ver = version if complete_version is None else complete_version
        payload_hash = hashlib.sha256(ver.encode("utf-8")).hexdigest()
        (slot / ".install-complete.json").write_text(
            f'{{"version": "{ver}", "completed_at": "2026-12-30T00:00:00Z", '
            f'"pid": 123, "payload_hash": "{payload_hash}"}}',
            encoding="utf-8",
        )
    if with_receipt:
        ver = version if receipt_version is None else receipt_version
        (slot / "install-success.json").write_text(
            json.dumps({"state": receipt_state, "version": ver}),
            encoding="utf-8",
        )
    if with_interpreter:
        rel = (
            Path(".venv/Scripts/python.exe")
            if platform_name == "win32"
            else Path(".venv/bin/python")
        )
        py = slot / rel
        py.parent.mkdir(parents=True, exist_ok=True)
        py.write_bytes(b"stub-python")
    sp_rel = (
        Path(".venv/Lib/site-packages/agent_bridge/venue_cli.py")
        if platform_name == "win32"
        else Path(".venv/lib/python3.12/site-packages/agent_bridge/venue_cli.py")
    )
    venue_cli = slot / sp_rel
    venue_cli.parent.mkdir(parents=True, exist_ok=True)
    if supports_auto_adopt_request:
        venue_cli.write_text('parser.add_argument("--auto-adopt-request")\n', encoding="utf-8")
    else:
        venue_cli.write_text('parser.add_argument("--reconcile-serving")\n', encoding="utf-8")
    if with_retention_bootstrap:
        bootstrap = slot / ".runtime-bootstrap"
        bootstrap.mkdir(parents=True, exist_ok=True)
        (bootstrap / "runtime_launcher.py").write_text("# stub launcher\n", encoding="utf-8")
        (bootstrap / "versioned_runtime.py").write_text("# stub vr\n", encoding="utf-8")
        (bootstrap / "runtime-generation").write_text("a" * 32 + "\n", encoding="utf-8")
    return slot


def _setup_app_root(
    tmp_path: Path,
    *,
    incumbent_version: str = "1.99.0",
    selected_version: str | None = "1.99.1",
    footprint_selector: str | None = "new",
    platform_name: str = "win32",
    active_pid: int | None = None,
    forwarded: bool = False,
) -> tuple[Path, Path]:
    suite = tmp_path / ".copilot-extensions"
    install_root = suite / "apps" / "agent-bridge"
    install_root.mkdir(parents=True, exist_ok=True)
    if footprint_selector is not None:
        (suite / "install-footprint").write_text(footprint_selector, encoding="utf-8")
    pid = os.getpid() if active_pid is None else active_pid
    start_time = diagnostics.process_start_time(pid) or "123456789"
    if forwarded:
        (install_root / "active.json").write_text(
            json.dumps({"active": {"bind": "127.0.0.1", "port": 9280, "forwarded": True}}),
            encoding="utf-8",
        )
    else:
        routing.publish_active(
            install_root,
            bind="127.0.0.1",
            port=45123,
            pid=pid,
            version=incumbent_version,
            process_start_time=start_time,
        )
    if selected_version is not None:
        _make_complete_slot(install_root, selected_version, platform_name=platform_name)
        (install_root / "current-version").write_text(selected_version, encoding="utf-8")
    return suite, install_root


# ---------------------------------------------------------------------------
# Fail-closed precondition unit tests
# ---------------------------------------------------------------------------


def test_settings_respect_kill_switch_and_subdaemon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_BRIDGE_AUTO_ADOPT", raising=False)
    monkeypatch.setattr(auto_adopt, "is_subdaemon", lambda: False)
    monkeypatch.setattr(sys, "platform", "win32")
    assert auto_adopt.auto_adopt_settings().enabled is True

    monkeypatch.setattr(sys, "platform", "linux")
    assert auto_adopt.auto_adopt_settings().enabled is False
    monkeypatch.setenv("AGENT_BRIDGE_AUTO_ADOPT", "1")
    assert auto_adopt.auto_adopt_settings().enabled is True

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("AGENT_BRIDGE_AUTO_ADOPT", "0")
    assert auto_adopt.auto_adopt_settings().enabled is False

    monkeypatch.setenv("AGENT_BRIDGE_AUTO_ADOPT", "1")
    monkeypatch.setattr(auto_adopt, "is_subdaemon", lambda: True)
    assert auto_adopt.auto_adopt_settings().enabled is False


def test_pid_alive_uses_windows_safe_diagnostics_never_os_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbidden_kill(_pid: int, _sig: int) -> None:
        raise AssertionError("os.kill must never be called for PID liveness checks")

    monkeypatch.setattr(os, "kill", _forbidden_kill)
    monkeypatch.setattr(diagnostics, "_pid_alive", lambda _pid: True)
    assert auto_adopt._pid_alive(12345) is True

    monkeypatch.setattr(diagnostics, "_pid_alive", lambda _pid: False)
    assert auto_adopt._pid_alive(12345) is False

    def _boom(_pid: int) -> bool:
        raise OSError("probe failed")

    monkeypatch.setattr(diagnostics, "_pid_alive", _boom)
    assert auto_adopt._pid_alive(12345) is True


def test_bridge_daemon_argv_recognizes_runtime_launcher_bootstrap(tmp_path: Path) -> None:
    from agent_bridge.service_process_identity import bridge_daemon_argv

    launcher = str((tmp_path / "runtime_launcher.py").resolve())
    assert bridge_daemon_argv([
        sys.executable, "-I", "-S", "-B", "-X", "utf8",
        launcher, "--runtime-identity", _DUMMY_RUNTIME_IDENTITY,
        "-m", "agent_bridge", "start", "--port", "9280", "--passive",
    ]) is True
    # Relative launcher path or non-start subcommand must be rejected.
    assert bridge_daemon_argv([
        sys.executable, "-I", "-S", "-B",
        "runtime_launcher.py", "--runtime-identity", _DUMMY_RUNTIME_IDENTITY,
        "-m", "agent_bridge", "start",
    ]) is False
    assert bridge_daemon_argv([
        sys.executable, "-I", "-S", "-B",
        launcher, "--runtime-identity", _DUMMY_RUNTIME_IDENTITY,
        "-m", "agent_bridge", "deploy", "--reconcile-serving",
    ]) is False


def test_uncertain_attempt_stays_blocked_when_start_time_none_but_pid_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempt_id = "c" * 32
    req_file = tmp_path / f"auto-adopt-request-{attempt_id}.json"
    req_file.write_text("{}", encoding="utf-8")
    attempt = auto_adopt._UncertainAttempt(
        error=RuntimeError("ambiguous"),
        attempt_id=attempt_id,
        target_version="1.99.1",
        config_root=tmp_path,
        process=None,
        instance_receipt=None,
        process_identity=(43210, "birth-orig"),
        admission_sent=True,
    )
    # Windows start-time query returns None while process is still alive -> stay uncertain!
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: None)
    monkeypatch.setattr(auto_adopt, "_pid_alive", lambda _pid: True)
    settled, outcome, reason = auto_adopt._settle_uncertain_attempt(attempt)
    assert (settled, outcome, reason) == (False, "spawn_uncertain", "spawn_outcome_uncertain")
    assert req_file.exists()

    # Once safe liveness probe confirms exit -> settle cleanly and delete request.
    monkeypatch.setattr(auto_adopt, "_pid_alive", lambda _pid: False)
    settled2, outcome2, reason2 = auto_adopt._settle_uncertain_attempt(attempt)
    assert (settled2, outcome2, reason2) == (True, "spawn_failed", "spawn_recovered_after_exit")
    assert not req_file.exists()


def test_bootstrap_exit_cleans_up_orphaned_request_and_backoff_skips_full_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = AutoAdoptPlan(
        install_root=tmp_path,
        config_root=tmp_path,
        target_version="1.99.1",
        slot_dir=tmp_path / "versions" / "1.99.1",
        slot_python=Path(sys.executable),
        runtime_launcher=(
            tmp_path / "versions" / "1.99.1" / ".runtime-bootstrap" / "runtime_launcher.py"
        ),
        runtime_identity=_DUMMY_RUNTIME_IDENTITY,
        incumbent_pid=os.getpid(),
        incumbent_process_start_time="123456789",
        incumbent_generation=1,
        incumbent_version="1.99.0",
    )

    class _EarlyExitProc:
        def poll(self) -> int:
            return 2

    eval_calls = {"n": 0}
    attempt_ids: list[str] = []

    def _counting_eval() -> AutoAdoptEvaluation:
        eval_calls["n"] += 1
        return AutoAdoptEvaluation("ready", None, target_version="1.99.1", plan=plan)

    def _spawn_early(_plan: AutoAdoptPlan, *, attempt_id: str, settings: AutoAdoptSettings) -> Any:
        attempt_ids.append(attempt_id)
        # Simulate helper exiting during bootstrap before claiming/unlinking its request.
        (tmp_path / f"auto-adopt-request-{attempt_id}.json").write_text("{}", encoding="utf-8")
        return _EarlyExitProc()

    monkeypatch.setattr(auto_adopt, "evaluate_auto_adopt_candidate", _counting_eval)
    monkeypatch.setattr(auto_adopt, "spawn_auto_adopt_reconcile", _spawn_early)
    monkeypatch.setattr(auto_adopt, "peek_selected_version", lambda: (True, "1.99.1"))

    app = SimpleNamespace(
        state=SimpleNamespace(
            ready=True,
            shutting_down=False,
            uvicorn_server=SimpleNamespace(should_exit=False),
            session_manager=SimpleNamespace(is_draining=False),
            auto_adopt_status=default_auto_adopt_status(enabled=True),
        )
    )
    settings = AutoAdoptSettings(
        enabled=True,
        initial_delay_seconds=0.05,
        poll_seconds=0.05,
        health_timeout_seconds=10.0,
        drain_timeout_seconds=2.0,
        backoff_base_seconds=60.0,
        backoff_max_seconds=300.0,
    )

    async def _exercise() -> None:
        task = asyncio.create_task(run_auto_adopt_loop(cast(Any, app), None, settings=settings))
        try:
            deadline = time.monotonic() + 2.0
            while (
                app.state.auto_adopt_status["state"] != "backoff"
                and time.monotonic() < deadline
            ):
                await asyncio.sleep(0.02)
            assert len(attempt_ids) == 1
            # Orphaned request file from early bootstrap exit must be cleaned up.
            assert not (tmp_path / f"auto-adopt-request-{attempt_ids[0]}.json").exists()
            count_at_backoff = eval_calls["n"]
            # Multiple polls during backoff with unchanged selector must NOT re-scan!
            await asyncio.sleep(0.25)
            assert eval_calls["n"] == count_at_backoff
        finally:
            task.cancel()
            await task

    asyncio.run(_exercise())


def test_slot_evidence_cache_avoids_repeated_scans_for_unchanged_unsupported_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_bridge.auto_adopt_gates as gates

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    gates._SLOT_EVIDENCE_CACHE.clear()
    _, root = _setup_app_root(tmp_path, selected_version=None)
    _make_complete_slot(
        root, "1.99.1", platform_name="win32", supports_auto_adopt_request=False,
    )
    (root / "current-version").write_text("1.99.1", encoding="utf-8")

    scan_calls = {"n": 0}
    orig_scan = gates._slot_supports_auto_adopt_request

    def _counted_scan(slot: Path) -> bool:
        scan_calls["n"] += 1
        return orig_scan(slot)

    monkeypatch.setattr(gates, "_slot_supports_auto_adopt_request", _counted_scan)
    for _ in range(4):
        ev = evaluate_auto_adopt_candidate(
            running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
        )
        assert (ev.state, ev.reason) == ("deferred", "target_slot_unsupported")
    assert scan_calls["n"] == 1


def test_evaluate_defers_slot_without_retention_bootstrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    _, root = _setup_app_root(tmp_path, selected_version=None)
    _make_complete_slot(
        root, "1.99.1", platform_name="win32", with_retention_bootstrap=False,
    )
    (root / "current-version").write_text("1.99.1", encoding="utf-8")
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert ev.state == "deferred"
    assert ev.reason == "slot_retention_bootstrap_missing"
    assert ev.plan is None


def test_watcher_settles_uncertain_spawn_via_owned_handle_and_via_durable_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = AutoAdoptPlan(
        install_root=tmp_path,
        config_root=tmp_path,
        target_version="1.99.1",
        slot_dir=tmp_path / "versions" / "1.99.1",
        slot_python=Path(sys.executable),
        runtime_launcher=(
            tmp_path / "versions" / "1.99.1" / ".runtime-bootstrap" / "runtime_launcher.py"
        ),
        runtime_identity=_DUMMY_RUNTIME_IDENTITY,
        incumbent_pid=os.getpid(),
        incumbent_process_start_time="123456789",
        incumbent_generation=1,
        incumbent_version="1.99.0",
    )
    settings = AutoAdoptSettings(
        enabled=True,
        initial_delay_seconds=0.05,
        poll_seconds=0.05,
        health_timeout_seconds=10.0,
        drain_timeout_seconds=2.0,
        backoff_base_seconds=10.0,
        backoff_max_seconds=30.0,
    )

    # Case A: owned un-admitted child handle on uncertain error -> terminated & settled -> backoff.
    class _OwnedChild:
        def __init__(self) -> None:
            self.exited = False
            self.terminated = False

        def poll(self) -> int | None:
            return 1 if self.exited else None

        def terminate(self) -> None:
            self.terminated = True
            self.exited = True

        def wait(self, timeout: float | None = None) -> int:
            return 1

    owned = _OwnedChild()

    class _OwnedUncertainError(RuntimeError):
        process_created = True
        cleanup_confirmed = False
        admission_sent = False
        process = owned

    attempt_ids: list[str] = []

    def _spawn_a(_plan: AutoAdoptPlan, *, attempt_id: str, settings: AutoAdoptSettings) -> Any:
        attempt_ids.append(attempt_id)
        (tmp_path / f"auto-adopt-request-{attempt_id}.json").write_text("{}", encoding="utf-8")
        raise _OwnedUncertainError("commit failed before admission")

    monkeypatch.setattr(
        auto_adopt,
        "evaluate_auto_adopt_candidate",
        lambda: AutoAdoptEvaluation("ready", None, target_version="1.99.1", plan=plan),
    )
    monkeypatch.setattr(auto_adopt, "spawn_auto_adopt_reconcile", _spawn_a)
    app_a = SimpleNamespace(
        state=SimpleNamespace(
            ready=True,
            shutting_down=False,
            uvicorn_server=SimpleNamespace(should_exit=False),
            session_manager=SimpleNamespace(is_draining=False),
            auto_adopt_status=default_auto_adopt_status(enabled=True),
        )
    )

    async def _run_case_a() -> None:
        task = asyncio.create_task(run_auto_adopt_loop(cast(Any, app_a), None, settings=settings))
        try:
            deadline = time.monotonic() + 2.0
            while (
                app_a.state.auto_adopt_status["state"] != "backoff"
                and time.monotonic() < deadline
            ):
                await asyncio.sleep(0.02)
            assert owned.terminated is True
            assert len(attempt_ids) == 1
            assert app_a.state.auto_adopt_status["state"] == "backoff"
            assert app_a.state.auto_adopt_status["last_reason"] == "spawn_recovered_after_exit"
            assert not (tmp_path / f"auto-adopt-request-{attempt_ids[0]}.json").exists()
        finally:
            task.cancel()
            await task

    asyncio.run(_run_case_a())

    # Case B: no owned handle, helper later writes durable rolled_back outcome -> clears block.
    attempt_ids_b: list[str] = []

    class _DetachedUncertainError(RuntimeError):
        process_created = True
        cleanup_confirmed = False
        admission_sent = True

    def _spawn_b(_plan: AutoAdoptPlan, *, attempt_id: str, settings: AutoAdoptSettings) -> Any:
        attempt_ids_b.append(attempt_id)
        (tmp_path / f"auto-adopt-request-{attempt_id}.json").write_text("{}", encoding="utf-8")
        raise _DetachedUncertainError("broker dropped reply")

    monkeypatch.setattr(auto_adopt, "spawn_auto_adopt_reconcile", _spawn_b)
    app_b = SimpleNamespace(
        state=SimpleNamespace(
            ready=True,
            shutting_down=False,
            uvicorn_server=SimpleNamespace(should_exit=False),
            session_manager=SimpleNamespace(is_draining=False),
            auto_adopt_status=default_auto_adopt_status(enabled=True),
        )
    )

    async def _run_case_b() -> None:
        task = asyncio.create_task(run_auto_adopt_loop(cast(Any, app_b), None, settings=settings))
        try:
            deadline = time.monotonic() + 2.0
            while (
                app_b.state.auto_adopt_status["state"] != "blocked"
                and time.monotonic() < deadline
            ):
                await asyncio.sleep(0.02)
            assert app_b.state.auto_adopt_status["state"] == "blocked"
            assert len(attempt_ids_b) == 1
            # Helper later finishes and records a clean rollback outcome.
            auto_adopt.write_auto_adopt_outcome(
                tmp_path,
                {
                    "schema_version": 1,
                    "attempt_id": attempt_ids_b[0],
                    "target_version": "1.99.1",
                    "outcome": "rolled_back",
                    "rolled_back": True,
                    "reason": "drain_timeout",
                },
            )
            deadline = time.monotonic() + 2.0
            while (
                app_b.state.auto_adopt_status["state"] != "backoff"
                and time.monotonic() < deadline
            ):
                await asyncio.sleep(0.02)
            assert len(attempt_ids_b) == 1
            assert app_b.state.auto_adopt_status["state"] == "backoff"
            assert app_b.state.auto_adopt_status["last_outcome"] == "rolled_back"
            assert app_b.state.auto_adopt_status["last_reason"] == "drain_timeout"
            assert not (tmp_path / f"auto-adopt-request-{attempt_ids_b[0]}.json").exists()
        finally:
            task.cancel()
            await task

    asyncio.run(_run_case_b())


def test_evaluate_defers_historical_slot_without_auto_adopt_request_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    _, root = _setup_app_root(tmp_path, selected_version=None)
    historical = f"1.99.0+source.{'b' * 40}.{'2' * 16}"
    _make_complete_slot(
        root, historical, platform_name="win32", supports_auto_adopt_request=False,
    )
    (root / "current-version").write_text(historical, encoding="utf-8")
    ev = evaluate_auto_adopt_candidate(
        running_version=f"1.99.0+source.{'a' * 40}.{'1' * 16}",
        install_root=root,
        config_root=root,
        platform_name="win32",
    )
    assert ev.state == "deferred"
    assert ev.reason == "target_slot_unsupported"
    assert ev.plan is None


def test_spawn_retains_request_on_uncertain_error_and_retries_confirmed_preadmission_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = AutoAdoptPlan(
        install_root=tmp_path,
        config_root=tmp_path,
        target_version="1.99.1",
        slot_dir=tmp_path / "versions" / "1.99.1",
        slot_python=Path(sys.executable),
        runtime_launcher=(
            tmp_path / "versions" / "1.99.1" / ".runtime-bootstrap" / "runtime_launcher.py"
        ),
        runtime_identity=_DUMMY_RUNTIME_IDENTITY,
        incumbent_pid=os.getpid(),
        incumbent_process_start_time="123456789",
        incumbent_generation=1,
        incumbent_version="1.99.0",
    )
    settings = AutoAdoptSettings(
        enabled=True,
        initial_delay_seconds=0.05,
        poll_seconds=0.05,
        health_timeout_seconds=10.0,
        drain_timeout_seconds=2.0,
        backoff_base_seconds=0.05,
        backoff_max_seconds=0.1,
    )

    class _UncertainError(RuntimeError):
        process_created = True
        cleanup_confirmed = False
        admission_sent = False

    class _SettledPreAdmissionError(RuntimeError):
        process_created = True
        cleanup_confirmed = True
        admission_sent = False

    import agent_bridge.service_process_cli as spc

    # 1. Uncertain spawn error must retain the written request file.
    def _raise_uncertain(*_a: Any, **_k: Any) -> Any:
        raise _UncertainError("broker lost")

    monkeypatch.setattr(spc, "_launch_bridge_daemon", _raise_uncertain)
    uncertain_id = "1" * 32
    with pytest.raises(_UncertainError):
        auto_adopt.spawn_auto_adopt_reconcile(plan, attempt_id=uncertain_id, settings=settings)
    assert (tmp_path / f"auto-adopt-request-{uncertain_id}.json").exists()

    # 2. Confirmed pre-admission cleanup removes the request file and allows retry backoff.
    def _raise_settled(*_a: Any, **_k: Any) -> Any:
        raise _SettledPreAdmissionError("child cleaned up before admission")

    monkeypatch.setattr(spc, "_launch_bridge_daemon", _raise_settled)
    settled_id = "2" * 32
    with pytest.raises(_SettledPreAdmissionError):
        auto_adopt.spawn_auto_adopt_reconcile(plan, attempt_id=settled_id, settings=settings)
    assert not (tmp_path / f"auto-adopt-request-{settled_id}.json").exists()

    calls = {"n": 0}

    def _fake_eval() -> AutoAdoptEvaluation:
        return AutoAdoptEvaluation(
            state="ready", reason=None, target_version="1.99.1", plan=plan,
        )

    def _retryable_spawn(*_a: Any, **_k: Any) -> Any:
        calls["n"] += 1
        raise _SettledPreAdmissionError("child cleaned up before admission")

    monkeypatch.setattr(auto_adopt, "evaluate_auto_adopt_candidate", _fake_eval)
    monkeypatch.setattr(auto_adopt, "spawn_auto_adopt_reconcile", _retryable_spawn)
    app = SimpleNamespace(
        state=SimpleNamespace(
            ready=True,
            shutting_down=False,
            uvicorn_server=SimpleNamespace(should_exit=False),
            session_manager=SimpleNamespace(is_draining=False),
            auto_adopt_status=default_auto_adopt_status(enabled=True),
        )
    )

    async def _exercise() -> None:
        task = asyncio.create_task(run_auto_adopt_loop(cast(Any, app), None, settings=settings))
        try:
            deadline = time.monotonic() + 2.0
            while calls["n"] < 2 and time.monotonic() < deadline:
                await asyncio.sleep(0.03)
            assert calls["n"] >= 2
            assert app.state.auto_adopt_status["state"] == "backoff"
        finally:
            task.cancel()
            await task

    asyncio.run(_exercise())


def test_deploy_rejects_auto_adopt_request_without_reconcile_serving() -> None:
    import argparse

    from agent_bridge.venue_cli import _cmd_deploy

    args = argparse.Namespace(
        auto_adopt_request="auto-adopt-request-" + "a" * 32 + ".json",
        reconcile_serving=False,
        probe_serving=False,
        probe_native_owner=False,
        probe_adoption=False,
        require_live_predecessor=False,
        force=False,
        recover=False,
        json=True,
    )
    with pytest.raises(ValueError, match="requires --reconcile-serving"):
        _cmd_deploy(args)


def test_compute_backoff_delay_saturates_without_overflow() -> None:
    assert auto_adopt.compute_backoff_delay(30.0, 900.0, 1) == 30.0
    assert auto_adopt.compute_backoff_delay(30.0, 900.0, 2) == 60.0
    assert auto_adopt.compute_backoff_delay(30.0, 900.0, 10) == 900.0
    assert auto_adopt.compute_backoff_delay(30.0, 900.0, 2000) == 900.0


def test_launch_bridge_daemon_marks_pre_spawn_prep_errors_retryable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.service_process_cli import _launch_bridge_daemon

    # Cross-platform pre-spawn preparation failure (makedirs before spawn_daemon).
    def _fail_makedirs(*_a: Any, **_k: Any) -> None:
        raise OSError("install root read-only")

    monkeypatch.setattr(os, "makedirs", _fail_makedirs)
    with pytest.raises(OSError, match="install root read-only") as exc_info:
        _launch_bridge_daemon(
            [sys.executable, "-m", "agent_bridge"],
            display="test",
            contained_last_resort=False,
            root_dir=tmp_path,
        )
    assert getattr(exc_info.value, "process_created", None) is False
    assert auto_adopt._spawn_error_is_settled_no_effect(exc_info.value) is True


@pytest.mark.skipif(os.name != "nt", reason="Windows direct_python preparation branch")
def test_launch_bridge_daemon_marks_windows_direct_python_error_retryable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_procutil

    from agent_bridge.service_process_cli import _launch_bridge_daemon

    def _fail_direct_python(_exe: str) -> tuple[str, dict[str, str]]:
        raise RuntimeError("base python.exe unavailable")

    monkeypatch.setattr(agent_procutil, "direct_python", _fail_direct_python)
    fake_py = str(tmp_path / "python.exe")
    with pytest.raises(RuntimeError, match=r"base python\.exe unavailable") as exc_info:
        _launch_bridge_daemon(
            [fake_py, "-m", "agent_bridge"],
            display="test",
            contained_last_resort=False,
            root_dir=tmp_path,
        )
    assert getattr(exc_info.value, "process_created", None) is False
    assert auto_adopt._spawn_error_is_settled_no_effect(exc_info.value) is True


def test_source_self_retire_ready_defers_during_active_cutover_breadcrumb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_bridge.config as cfg_mod
    from agent_bridge.app_supersession import source_self_retire_ready

    monkeypatch.setattr(cfg_mod, "config_dir", lambda: tmp_path)
    breadcrumb.write_breadcrumb(
        tmp_path, state="flipped", old={"bind": "127.0.0.1", "port": 1}, new_port=2,
    )
    app = SimpleNamespace(
        state=SimpleNamespace(
            session_manager=SimpleNamespace(
                drain_status=lambda: {"draining": False, "source": None, "since": None},
            ),
        )
    )
    result = asyncio.run(source_self_retire_ready(cast(Any, app), 1))
    assert result is False


def test_reason_sanitization_never_exposes_session_ids(tmp_path: Path) -> None:
    raw = "old daemon failed to drain (busy=['private-session-id-99'])"
    assert auto_adopt.sanitize_auto_adopt_reason(raw, rolled_back=True) == "drain_timeout"
    auto_adopt.write_auto_adopt_outcome(
        tmp_path,
        {
            "schema_version": 1,
            "attempt_id": "a" * 32,
            "outcome": "rolled_back",
            "rolled_back": True,
            "reason": raw,
        },
    )
    loaded = read_last_auto_adopt_outcome(tmp_path)
    assert loaded is not None
    assert loaded["reason"] == "drain_timeout"
    assert "private-session-id-99" not in json.dumps(loaded)


def test_rejected_request_path_outside_config_root_is_never_deleted(tmp_path: Path) -> None:
    cfg_root = tmp_path / "cfg"
    cfg_root.mkdir()
    outside = tmp_path / "unrelated.txt"
    outside.write_text("keep-me", encoding="utf-8")
    assert auto_adopt.is_valid_request_path(outside, cfg_root) is False
    bad_name = cfg_root / "not-a-request.json"
    bad_name.write_text("{}", encoding="utf-8")
    assert auto_adopt.is_valid_request_path(bad_name, cfg_root) is False
    good_name = cfg_root / f"auto-adopt-request-{'a' * 32}.json"
    good_name.write_text("{}", encoding="utf-8")
    assert auto_adopt.is_valid_request_path(good_name, cfg_root) is True
    assert outside.read_text(encoding="utf-8") == "keep-me"


def test_pre_spawn_error_backs_off_instead_of_permanent_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"n": 0}

    def _fake_eval() -> AutoAdoptEvaluation:
        return AutoAdoptEvaluation(
            state="ready",
            reason=None,
            target_version="1.99.1",
            plan=AutoAdoptPlan(
                install_root=tmp_path,
                config_root=tmp_path,
                target_version="1.99.1",
                slot_dir=tmp_path / "versions" / "1.99.1",
                slot_python=Path(sys.executable),
                runtime_launcher=(
                    tmp_path / "versions" / "1.99.1" / ".runtime-bootstrap" / "runtime_launcher.py"
                ),
                runtime_identity=_DUMMY_RUNTIME_IDENTITY,
                incumbent_pid=os.getpid(),
                incumbent_process_start_time="start-1",
                incumbent_generation=1,
                incumbent_version="1.99.0",
            ),
        )

    def _pre_spawn_fail(*_a: Any, **_k: Any) -> Any:
        calls["n"] += 1
        raise auto_adopt.PreSpawnError("transient disk error writing request")

    monkeypatch.setattr(auto_adopt, "evaluate_auto_adopt_candidate", _fake_eval)
    monkeypatch.setattr(auto_adopt, "spawn_auto_adopt_reconcile", _pre_spawn_fail)

    app = SimpleNamespace(
        state=SimpleNamespace(
            ready=True,
            shutting_down=False,
            uvicorn_server=SimpleNamespace(should_exit=False),
            session_manager=SimpleNamespace(is_draining=False),
            auto_adopt_status=default_auto_adopt_status(enabled=True),
        )
    )
    settings = AutoAdoptSettings(
        enabled=True,
        initial_delay_seconds=0.05,
        poll_seconds=0.05,
        health_timeout_seconds=10.0,
        drain_timeout_seconds=2.0,
        backoff_base_seconds=0.05,
        backoff_max_seconds=0.1,
    )

    async def _exercise() -> None:
        task = asyncio.create_task(run_auto_adopt_loop(cast(Any, app), None, settings=settings))
        try:
            deadline = time.monotonic() + 2.0
            while calls["n"] < 2 and time.monotonic() < deadline:
                await asyncio.sleep(0.03)
            assert calls["n"] >= 2
            assert app.state.auto_adopt_status["state"] == "backoff"
        finally:
            task.cancel()
            await task

    asyncio.run(_exercise())


def test_evaluate_ready_for_older_and_different_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    _, root = _setup_app_root(tmp_path, incumbent_version="1.99.0", selected_version="1.99.1")
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert ev.state == "ready"
    assert ev.plan is not None
    assert ev.plan.target_version == "1.99.1"
    assert ev.plan.incumbent_pid == os.getpid()

    # Different source build on same base package version also qualifies.
    target_src = f"1.99.0+source.{'b' * 40}.{'2' * 16}"
    _make_complete_slot(root, target_src, platform_name="win32")
    (root / "current-version").write_text(target_src, encoding="utf-8")
    ev2 = evaluate_auto_adopt_candidate(
        running_version=f"1.99.0+source.{'a' * 40}.{'1' * 16}",
        install_root=root,
        config_root=root,
        platform_name="win32",
    )
    assert ev2.state == "ready"
    assert ev2.plan is not None
    assert ev2.plan.target_version == target_src


@pytest.mark.parametrize(
    ("running_ver", "selected_ver", "expected_state", "expected_reason"),
    [
        ("1.99.1", "1.99.1", "idle", "current"),
        ("1.99.2", "1.99.1", "deferred", "serving_newer_than_selected"),
        ("1.99.1", f"1.99.1.profile.{'a' * 16}", "deferred", "profile_unconfirmed"),
        ("not-a-version", "1.99.1", "deferred", "version_incomparable"),
    ],
)
def test_evaluate_version_relation_gates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    running_ver: str,
    selected_ver: str,
    expected_state: str,
    expected_reason: str,
) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    _, root = _setup_app_root(
        tmp_path, incumbent_version=running_ver, selected_version=selected_ver,
    )
    ev = evaluate_auto_adopt_candidate(
        running_version=running_ver, install_root=root, config_root=root, platform_name="win32",
    )
    assert ev.state == expected_state
    assert ev.reason == expected_reason
    assert ev.plan is None


def test_evaluate_defers_on_unpromoted_passive_and_forwarded_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    _, root = _setup_app_root(tmp_path)
    ev_passive = evaluate_auto_adopt_candidate(
        running_version="1.99.0",
        install_root=root,
        config_root=root,
        my_pid=os.getpid() + 999999,
        platform_name="win32",
    )
    assert ev_passive.state == "idle"
    assert ev_passive.reason == "not_active_owner"

    _, root_fwd = _setup_app_root(tmp_path / "fwd", forwarded=True)
    ev_fwd = evaluate_auto_adopt_candidate(
        running_version="1.99.0",
        install_root=root_fwd,
        config_root=root_fwd,
        platform_name="win32",
    )
    assert ev_fwd.state == "deferred"
    assert ev_fwd.reason == "forwarded_route"


def test_evaluate_blocks_on_maintenance_fence_footprint_update_breadcrumb_lock_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    suite, root = _setup_app_root(tmp_path)

    # 1. Footprint not new
    (suite / "install-footprint").write_text("legacy", encoding="utf-8")
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert (ev.state, ev.reason) == ("blocked", "footprint_not_new")
    (suite / "install-footprint").write_text("new", encoding="utf-8")

    # 2. Maintenance marker & active / malformed maintenance.json
    (suite / "maintenance").write_text("active", encoding="utf-8")
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert (ev.state, ev.reason) == ("blocked", "maintenance_active")
    (suite / "maintenance").unlink()

    (suite / "maintenance.json").write_text(
        json.dumps({"version": 1, "status": "active", "ownerSessionId": "s1"}), encoding="utf-8",
    )
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert (ev.state, ev.reason) == ("blocked", "maintenance_active")

    (suite / "maintenance.json").write_text("{corrupt", encoding="utf-8")
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert (ev.state, ev.reason) == ("blocked", "maintenance_active")

    # Completed maintenance does NOT block.
    (suite / "maintenance.json").write_text(
        json.dumps({"version": 1, "status": "complete"}), encoding="utf-8",
    )
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert ev.state == "ready"
    (suite / "maintenance.json").unlink()

    # 3. Live-owner footprint-migration/fence & malformed fence
    fence = suite / "footprint-migration" / "fence"
    fence.parent.mkdir(parents=True, exist_ok=True)
    fence.write_text(f"{os.getpid()} {int(time.time()) + 3600} tok", encoding="utf-8")
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert (ev.state, ev.reason) == ("blocked", "footprint_migration_fence")

    fence.write_text("malformed", encoding="utf-8")
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert (ev.state, ev.reason) == ("blocked", "footprint_migration_fence")

    # Expired fence does NOT block.
    fence.write_text(f"{os.getpid()} 1 tok", encoding="utf-8")
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert ev.state == "ready"
    fence.unlink()

    # 4. update-in-progress (future epoch blocks, malformed blocks, expired ignored)
    marker = root / "update-in-progress"
    marker.write_text(str(int(time.time()) + 1200), encoding="utf-8")
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert (ev.state, ev.reason) == ("deferred", "update_in_progress")

    marker.write_text("not-an-epoch", encoding="utf-8")
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert (ev.state, ev.reason) == ("deferred", "update_in_progress")

    # Expired marker is ignored without deleting it.
    marker.write_text("1", encoding="utf-8")
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert ev.state == "ready"
    assert marker.exists()
    marker.unlink()

    # 5. Retained cutover.json breadcrumb
    breadcrumb.write_breadcrumb(
        root, state="flipped", old={"bind": "127.0.0.1", "port": 1}, new_port=2,
    )
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert (ev.state, ev.reason) == ("deferred", "retained_cutover_breadcrumb")
    breadcrumb.clear_breadcrumb(root)

    # 6. Held CutoverLock (use a subprocess so OS byte-range lock is cross-process on POSIX & Win)
    lock_holder = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            "-c",
            (
                "import sys, time; from zdd.cutover_lock import CutoverLock; "
                "lk = CutoverLock(sys.argv[1]); lk.acquire(timeout=0); "
                "print('LOCKED', flush=True); time.sleep(30)"
            ),
            str(root),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert lock_holder.stdout is not None
        assert lock_holder.stdout.readline().strip() == "LOCKED"
        ev = evaluate_auto_adopt_candidate(
            running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
        )
        assert (ev.state, ev.reason) == ("deferred", "cutover_lock_held")
    finally:
        lock_holder.kill()
        lock_holder.wait(timeout=5)

    # 7. Context-governed install defers instead of silently dropping governance.
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(tmp_path / "receipt.json"))
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert (ev.state, ev.reason) == ("deferred", "context_governed_install")


def test_evaluate_slot_completeness_receipt_and_reparse_interpreter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_file_symlink: Any,
) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    _, root = _setup_app_root(tmp_path, selected_version=None)

    # Incomplete slot (missing .install-complete.json)
    _make_complete_slot(root, "1.99.1", with_complete=False)
    (root / "current-version").write_text("1.99.1", encoding="utf-8")
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert (ev.state, ev.reason) == ("deferred", "slot_incomplete")

    # Missing install-success.json on app-footprint
    _make_complete_slot(root, "1.99.2", with_receipt=False)
    (root / "current-version").write_text("1.99.2", encoding="utf-8")
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert (ev.state, ev.reason) == ("deferred", "install_receipt_missing")

    # Mismatched install-success.json version
    _make_complete_slot(root, "1.99.3", receipt_version="1.99.0")
    (root / "current-version").write_text("1.99.3", encoding="utf-8")
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert (ev.state, ev.reason) == ("deferred", "install_receipt_invalid")

    # Reparse/symlink interpreter on Windows must fail closed
    slot = _make_complete_slot(root, "1.99.4", with_interpreter=False)
    real_target = tmp_path / "real-python.exe"
    real_target.write_bytes(b"real")
    link_py = slot / ".venv" / "Scripts" / "python.exe"
    link_py.parent.mkdir(parents=True, exist_ok=True)
    native_file_symlink(link_py, real_target)
    (root / "current-version").write_text("1.99.4", encoding="utf-8")
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert (ev.state, ev.reason) == ("deferred", "slot_interpreter_missing")


# ---------------------------------------------------------------------------
# self_retire rollback-window fence test
# ---------------------------------------------------------------------------


def test_self_retire_defers_during_rollback_capable_cutover_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(self_retire, "is_replaced_by_forward", lambda _d: False)
    monkeypatch.setattr(self_retire, "is_superseded", lambda *_a, **_k: True)

    # 1. Breadcrumb present -> defers even when idle (count_active == 0)
    breadcrumb.write_breadcrumb(
        tmp_path, state="flipped", old={"bind": "127.0.0.1", "port": 1}, new_port=2,
    )
    superseded, ready, why = self_retire.retire_check(tmp_path, os.getpid(), 1, lambda: 0)
    assert superseded is True
    assert ready is False
    assert "breadcrumb" in why.lower()
    breadcrumb.clear_breadcrumb(tmp_path)

    # 2. CutoverLock held -> defers even when idle
    holder = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            "-c",
            (
                "import sys, time; from zdd.cutover_lock import CutoverLock; "
                "lk = CutoverLock(sys.argv[1]); lk.acquire(timeout=0); "
                "print('LOCKED', flush=True); time.sleep(30)"
            ),
            str(tmp_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "LOCKED"
        superseded, ready, why = self_retire.retire_check(tmp_path, os.getpid(), 1, lambda: 0)
        assert superseded is True
        assert ready is False
        assert "lock" in why.lower()
    finally:
        holder.kill()
        holder.wait(timeout=5)

    # 3. Once settled (no breadcrumb, lock released) -> idle superseded daemon retires
    superseded, ready, _why = self_retire.retire_check(tmp_path, os.getpid(), 1, lambda: 0)
    assert (superseded, ready) == (True, True)


# ---------------------------------------------------------------------------
# Watcher loop state-machine tests (single-flight, uncertain spawn, backoff)
# ---------------------------------------------------------------------------


def test_watcher_loop_single_flight_non_adoption_backoff_and_target_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeProc:
        def __init__(self) -> None:
            self.rc: int | None = None
            self.killed = False

        def poll(self) -> int | None:
            return self.rc

        def kill(self) -> None:
            self.killed = True

    procs: list[_FakeProc] = []
    target_box = {"version": "1.99.1"}
    gov_status = {"status": "ready"}

    def _fake_eval() -> AutoAdoptEvaluation:
        ver = target_box["version"]
        return AutoAdoptEvaluation(
            state="ready",
            reason=None,
            target_version=ver,
            plan=AutoAdoptPlan(
                install_root=tmp_path,
                config_root=tmp_path,
                target_version=ver,
                slot_dir=tmp_path / "versions" / ver,
                slot_python=Path(sys.executable),
                runtime_launcher=(
                    tmp_path / "versions" / ver / ".runtime-bootstrap" / "runtime_launcher.py"
                ),
                runtime_identity=_DUMMY_RUNTIME_IDENTITY,
                incumbent_pid=os.getpid(),
                incumbent_process_start_time="start-1",
                incumbent_generation=1,
                incumbent_version="1.99.0",
            ),
        )

    def _fake_spawn(
        plan: AutoAdoptPlan, *, attempt_id: str, settings: AutoAdoptSettings,
    ) -> _FakeProc:
        p = _FakeProc()
        procs.append(p)
        return p

    monkeypatch.setattr(auto_adopt, "evaluate_auto_adopt_candidate", _fake_eval)
    monkeypatch.setattr(auto_adopt, "spawn_auto_adopt_reconcile", _fake_spawn)

    class _Gov:
        def recheck(self, checkpoint: str) -> dict[str, Any]:
            assert checkpoint == "pre-mutation:auto-adopt"
            return dict(gov_status)

    app = SimpleNamespace(
        state=SimpleNamespace(
            ready=True,
            shutting_down=False,
            uvicorn_server=SimpleNamespace(should_exit=False),
            session_manager=SimpleNamespace(is_draining=False),
            auto_adopt_status=default_auto_adopt_status(enabled=True),
        )
    )
    settings = AutoAdoptSettings(
        enabled=True,
        initial_delay_seconds=0.05,
        poll_seconds=0.05,
        health_timeout_seconds=10.0,
        drain_timeout_seconds=2.0,
        backoff_base_seconds=60.0,
        backoff_max_seconds=300.0,
    )

    async def _exercise() -> None:
        # 1. Governance backoff defers initiation.
        gov_status["status"] = "backoff"
        task = asyncio.create_task(
            run_auto_adopt_loop(cast(Any, app), cast(Any, _Gov()), settings=settings)
        )
        try:
            await asyncio.sleep(0.18)
            assert app.state.auto_adopt_status["state"] == "deferred"
            assert app.state.auto_adopt_status["last_reason"] == "governance_backoff"
            assert len(procs) == 0

            # 2. Clearing governance initiates once; changing target while in-flight
            #    MUST NOT launch a second helper.
            gov_status["status"] = "ready"
            deadline = time.monotonic() + 2.0
            while len(procs) < 1 and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            assert len(procs) == 1
            assert app.state.auto_adopt_status["state"] == "in_progress"

            target_box["version"] = "1.99.2"
            await asyncio.sleep(0.2)
            assert len(procs) == 1, "must never launch a second helper while first is in-flight"

            # 3. Child exits rc=0 while incumbent is still alive -> treated as
            #    non-adoption -> enters backoff (never tight-loops).
            procs[0].rc = 0
            # Keep target same as launched so backoff applies first.
            target_box["version"] = "1.99.1"
            deadline = time.monotonic() + 2.0
            while (
                app.state.auto_adopt_status["state"] != "backoff"
                and time.monotonic() < deadline
            ):
                await asyncio.sleep(0.02)
            assert app.state.auto_adopt_status["state"] == "backoff"
            assert app.state.auto_adopt_status["last_outcome"] == "not_adopted"
            assert len(procs) == 1

            # 4. Publishing a distinct target resets settled backoff immediately!
            target_box["version"] = "1.99.2"
            deadline = time.monotonic() + 2.0
            while len(procs) < 2 and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            assert len(procs) == 2
            assert app.state.auto_adopt_status["target_version"] == "1.99.2"
        finally:
            # 5. Cancelling on shutdown must NOT kill an in-flight helper!
            task.cancel()
            await task
            assert procs[-1].killed is False

    asyncio.run(_exercise())


def test_watcher_loop_blocks_on_uncertain_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"n": 0}

    def _fake_eval() -> AutoAdoptEvaluation:
        return AutoAdoptEvaluation(
            state="ready",
            reason=None,
            target_version="1.99.1",
            plan=AutoAdoptPlan(
                install_root=tmp_path,
                config_root=tmp_path,
                target_version="1.99.1",
                slot_dir=tmp_path / "versions" / "1.99.1",
                slot_python=Path(sys.executable),
                runtime_launcher=(
                    tmp_path / "versions" / "1.99.1" / ".runtime-bootstrap" / "runtime_launcher.py"
                ),
                runtime_identity=_DUMMY_RUNTIME_IDENTITY,
                incumbent_pid=os.getpid(),
                incumbent_process_start_time="start-1",
                incumbent_generation=1,
                incumbent_version="1.99.0",
            ),
        )

    class _UncertainSpawnError(RuntimeError):
        process_created = True

    def _uncertain_spawn(*_a: Any, **_k: Any) -> Any:
        calls["n"] += 1
        raise _UncertainSpawnError("broker lost contact after CreateProcess")

    monkeypatch.setattr(auto_adopt, "evaluate_auto_adopt_candidate", _fake_eval)
    monkeypatch.setattr(auto_adopt, "spawn_auto_adopt_reconcile", _uncertain_spawn)

    app = SimpleNamespace(
        state=SimpleNamespace(
            ready=True,
            shutting_down=False,
            uvicorn_server=SimpleNamespace(should_exit=False),
            session_manager=SimpleNamespace(is_draining=False),
            auto_adopt_status=default_auto_adopt_status(enabled=True),
        )
    )
    settings = AutoAdoptSettings(
        enabled=True,
        initial_delay_seconds=0.05,
        poll_seconds=0.05,
        health_timeout_seconds=10.0,
        drain_timeout_seconds=2.0,
        backoff_base_seconds=0.05,
        backoff_max_seconds=0.2,
    )

    async def _exercise() -> None:
        task = asyncio.create_task(run_auto_adopt_loop(cast(Any, app), None, settings=settings))
        try:
            await asyncio.sleep(0.3)
            assert calls["n"] == 1
            assert app.state.auto_adopt_status["state"] == "blocked"
            assert app.state.auto_adopt_status["last_reason"] == "spawn_outcome_uncertain"
        finally:
            task.cancel()
            await task

    asyncio.run(_exercise())


# ---------------------------------------------------------------------------
# Pinned --auto-adopt-request lock-time revalidation test
# ---------------------------------------------------------------------------


def test_pinned_auto_adopt_request_defers_under_lock_if_selection_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    _, root = _setup_app_root(tmp_path, incumbent_version="1.99.0", selected_version="1.99.1")
    ev = evaluate_auto_adopt_candidate(
        running_version="1.99.0", install_root=root, config_root=root, platform_name="win32",
    )
    assert ev.plan is not None
    req_path = write_auto_adopt_request(ev.plan, attempt_id="deadbeef01")
    req = auto_adopt.read_auto_adopt_request(req_path)

    # Simulate executing inside slot 1.99.1, then selection changes before cutover.
    import agent_bridge.auto_adopt_gates as auto_adopt_gates

    monkeypatch.setattr(auto_adopt_gates, "_executing_in_selected_slot", lambda *_a, **_k: True)
    ok, reason = revalidate_auto_adopt_request(
        req,
        running_version="1.99.1",
        install_root=root.resolve(),
        config_root=root.resolve(),
        platform_name="win32",
    )
    assert (ok, reason) == (True, None)

    (root / "current-version").write_text("1.99.2", encoding="utf-8")
    ok2, reason2 = revalidate_auto_adopt_request(
        req,
        running_version="1.99.1",
        install_root=root.resolve(),
        config_root=root.resolve(),
        platform_name="win32",
    )
    assert (ok2, reason2) == (False, "selection_changed")


# ---------------------------------------------------------------------------
# Isolated real-process Windows production-path WMI survival proofs
# ---------------------------------------------------------------------------

_SYNCHRONIZE = 0x00100000
_PROCESS_TERMINATE = 0x0001
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WAIT_OBJECT_0 = 0


def _win_kernel32() -> Any:
    k32 = cast(Any, ctypes).WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    return k32


def _terminate_verified_windows_pid(pid: int, process_start_time: str) -> None:
    """Terminate only the exact birth-verified Windows PID started by this test."""
    if sys.platform != "win32" or pid <= 0 or not process_start_time:
        return
    try:
        current_start = diagnostics.process_start_time(pid)
    except Exception:
        return
    if current_start != process_start_time:
        return
    k32 = _win_kernel32()
    handle = k32.OpenProcess(
        _SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_TERMINATE, False, pid,
    )
    if not handle:
        return
    try:
        if diagnostics.process_start_time(pid) == process_start_time:
            if k32.WaitForSingleObject(handle, 0) != _WAIT_OBJECT_0:
                k32.TerminateProcess(handle, 1)
                k32.WaitForSingleObject(handle, 5000)
    finally:
        k32.CloseHandle(handle)


def test_terminate_verified_windows_pid_identity_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct safety tests for birth-verified PID termination helper."""
    monkeypatch.setattr(sys, "platform", "win32")

    class _FakeKernel32:
        def __init__(self, *, wait_result: int = 0x102) -> None:
            self.opened: list[int] = []
            self.terminated: list[int] = []
            self.closed: list[int] = []
            self.wait_result = wait_result

        def OpenProcess(self, _access: int, _inherit: bool, pid: int) -> int:
            self.opened.append(pid)
            return 777

        def WaitForSingleObject(self, _handle: int, timeout: int) -> int:
            return self.wait_result if timeout == 0 else _WAIT_OBJECT_0

        def TerminateProcess(self, handle: int, _code: int) -> int:
            self.terminated.append(handle)
            return 1

        def CloseHandle(self, handle: int) -> int:
            self.closed.append(handle)
            return 1

    # 1. Live matching identity -> terminates and closes handle.
    k_live = _FakeKernel32(wait_result=0x102)
    monkeypatch.setattr(sys.modules[__name__], "_win_kernel32", lambda: k_live)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: "111")
    _terminate_verified_windows_pid(4242, "111")
    assert k_live.opened == [4242]
    assert k_live.terminated == [777]
    assert k_live.closed == [777]

    # 2. Initial birth mismatch -> refuses without opening handle or terminating.
    k_mismatch = _FakeKernel32()
    monkeypatch.setattr(sys.modules[__name__], "_win_kernel32", lambda: k_mismatch)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: "222")
    _terminate_verified_windows_pid(4242, "111")
    assert k_mismatch.opened == []
    assert k_mismatch.terminated == []
    assert k_mismatch.closed == []

    # 3. Birth change after OpenProcess -> refuses termination, still closes handle.
    k_raced = _FakeKernel32()
    births = iter(["111", "999"])
    monkeypatch.setattr(sys.modules[__name__], "_win_kernel32", lambda: k_raced)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: next(births))
    _terminate_verified_windows_pid(4242, "111")
    assert k_raced.opened == [4242]
    assert k_raced.terminated == []
    assert k_raced.closed == [777]

    # 4. Already-exited handle -> skips TerminateProcess, still closes handle.
    k_exited = _FakeKernel32(wait_result=_WAIT_OBJECT_0)
    monkeypatch.setattr(sys.modules[__name__], "_win_kernel32", lambda: k_exited)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: "111")
    _terminate_verified_windows_pid(4242, "111")
    assert k_exited.opened == [4242]
    assert k_exited.terminated == []
    assert k_exited.closed == [777]


def _current_site_packages_paths() -> list[str]:
    """Collect the active test venv's site-packages and editable library roots."""
    src_pkg_root = Path(agent_bridge.__file__).resolve().parent.parent
    paths: list[str] = []
    for entry in sys.path:
        if not entry:
            continue
        resolved = Path(entry).resolve()
        if resolved == src_pkg_root:
            continue
        if resolved.exists():
            paths.append(str(resolved))
    return paths


def _populate_immutable_site_packages(site_packages: Path) -> None:
    """Copy self-contained runtime dependencies into *site_packages* (zero `.pth` redirects).

    ``versioned_runtime.require_immutable_environment`` rejects `.pth` files or
    editable redirects pointing outside the slot, so real-process slots receive
    ordinary in-slot copies of the test venv's third-party & workspace sibling
    distributions.
    """
    src_bridge_pkg = Path(agent_bridge.__file__).resolve().parent
    src_bridge_root = src_bridge_pkg.parent
    venv_sp = Path(sys.prefix).resolve() / "Lib" / "site-packages"
    if venv_sp.is_dir():
        for entry in venv_sp.iterdir():
            name = entry.name
            if name in ("__pycache__", "agent_bridge", "_pytest", "pytest", "pip"):
                continue
            if (
                name.endswith(".pth")
                or name.startswith("agent_bridge-")
                or name.startswith("__editable__")
            ):
                continue
            if name.endswith(".dist-info") and (entry / "direct_url.json").exists():
                # Editable workspace dist-info is copied below without direct_url redirects.
                dest_di = site_packages / name
                shutil.copytree(
                    entry,
                    dest_di,
                    ignore=shutil.ignore_patterns("direct_url.json", "__pycache__"),
                )
                continue
            dest = site_packages / name
            if entry.is_dir():
                shutil.copytree(
                    entry, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                )
            elif entry.is_file():
                shutil.copy2(entry, dest)
    # Materialize workspace editable sibling libraries (`libs/*/src/*`) directly as
    # ordinary packages inside the slot's site-packages.
    repo_root = Path(__file__).resolve().parents[3]
    libs_dir = repo_root / "libs"
    if libs_dir.is_dir():
        for lib_src in libs_dir.glob("*/src"):
            if lib_src.resolve() == src_bridge_root:
                continue
            for pkg in lib_src.iterdir():
                if pkg.name == "__pycache__" or pkg.name.endswith(".egg-info"):
                    continue
                dest = site_packages / pkg.name
                if dest.exists():
                    continue
                if pkg.is_dir():
                    shutil.copytree(
                        pkg, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                    )
                elif pkg.is_file() and pkg.suffix == ".py":
                    shutil.copy2(pkg, dest)


def _build_real_windows_slot(
    install_root: Path,
    version: str,
    *,
    extra_sitecustomize: str | None = None,
) -> tuple[Path, Path]:
    """Build a genuine isolated Windows `.venv` slot admitted by `versioned_runtime`.

    All packages and metadata reside strictly inside
    ``<install_root>/versions/<version>/.venv`` (zero `.pth` redirects) with
    canonical `.runtime-bootstrap` companions so ``runtime_launcher.py`` acquires
    a real OS-backed ``retention_lease`` for both helper and passive successor.
    """
    slot = install_root / "versions" / version
    venv_dir = slot / ".venv"
    subprocess.run(  # noqa: S603
        [sys.executable, "-m", "venv", "--without-pip", str(venv_dir)],
        check=True,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    slot_python = venv_dir / "Scripts" / "python.exe"
    assert slot_python.is_file()

    site_packages = venv_dir / "Lib" / "site-packages"
    _populate_immutable_site_packages(site_packages)
    # Copy the real `agent_bridge` package into the slot's own site-packages.
    src_bridge_pkg = Path(agent_bridge.__file__).resolve().parent
    shutil.copytree(
        src_bridge_pkg,
        site_packages / "agent_bridge",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    # Write a real dist-info so importlib.metadata.version("agent-bridge") == version.
    dist_info = site_packages / f"agent_bridge-{version}.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: agent-bridge\nVersion: {version}\n",
        encoding="utf-8",
    )
    (dist_info / "INSTALLER").write_text("uv\n", encoding="utf-8")
    (dist_info / "RECORD").write_text("", encoding="utf-8")

    if extra_sitecustomize:
        (site_packages / "sitecustomize.py").write_text(extra_sitecustomize, encoding="utf-8")

    complete_line = (
        f'{{"version": "{version}", "completed_at": "2026-12-30T00:00:00Z", '
        f'"pid": {os.getpid()}, "payload_hash": "{hashlib.sha256(version.encode()).hexdigest()}"}}'
    )
    (slot / ".install-complete.json").write_text(
        complete_line,
        encoding="utf-8",
    )
    (slot / "install-success.json").write_text(
        json.dumps({"state": "installed", "version": version}),
        encoding="utf-8",
    )
    # Install the canonical slot-local `.runtime-bootstrap` companions so both
    # helper and passive successor execute through `runtime_launcher.py` with
    # independent OS-backed `retention_lease` protection.
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    bootstrap = slot / ".runtime-bootstrap"
    bootstrap.mkdir(parents=True, exist_ok=True)
    for helper in (
        "runtime_launcher.py",
        "_short_runtime_slot.py",
        "versioned_runtime.py",
        "versioned_runtime_cache.py",
        "versioned_runtime_construction.py",
        "versioned_runtime_fingerprint.py",
        "versioned_runtime_identity.py",
        "versioned_runtime_leases.py",
        "versioned_runtime_publication.py",
        "versioned_runtime_readiness.py",
        "versioned_runtime_source.py",
    ):
        src_helper = scripts_dir / helper
        if src_helper.is_file():
            shutil.copy2(src_helper, bootstrap / helper)
    gen_hex = hashlib.sha256(f"gen-{version}".encode()).hexdigest()[:32]
    (bootstrap / "runtime-generation").write_text(gen_hex + "\n", encoding="utf-8")
    return slot, slot_python


def _publish_selector(install_root: Path, version: str) -> None:
    tmp = install_root / f".current-version.{os.getpid()}.tmp"
    tmp.write_text(version, encoding="utf-8")
    os.replace(tmp, install_root / "current-version")


def _http_health(port: int, timeout: float = 1.0) -> dict[str, Any]:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as resp:
        return cast(dict[str, Any], json.loads(resp.read().decode("utf-8")))


def _pick_ephemeral_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_active_version(
    install_root: Path,
    expected_version: str,
    *,
    timeout: float = 90.0,
    min_generation: int = 1,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_table: Any = None
    last_health: Any = None
    while time.monotonic() < deadline:
        try:
            table = routing.read_table(install_root, strict=True)
            last_table = table
            active = table.get("active") if isinstance(table, dict) else None
            if (
                isinstance(active, dict)
                and active.get("version") == expected_version
                and isinstance(active.get("generation"), int)
                and active["generation"] >= min_generation
                and isinstance(active.get("port"), int)
            ):
                health = _http_health(active["port"], timeout=1.0)
                last_health = health
                if (
                    health.get("status") == "ok"
                    and health.get("ready") is True
                    and health.get("version") == expected_version
                    and isinstance(health.get("slot"), dict)
                    and health["slot"].get("pid") == active.get("pid")
                    and health["slot"].get("role") == "active"
                ):
                    return {"active": active, "health": health}
        except (OSError, ValueError):
            last_health = last_health
        time.sleep(0.25)
    log_tail = ""
    for name in (
        "incumbent.log",
        "agent-bridge.log",
        "agent-bridge-err.log",
        "agent-bridge-auto-adopt.log",
        "agent-bridge-auto-adopt-err.log",
    ):
        p = install_root / name
        if p.exists():
            tail = p.read_text(encoding="utf-8", errors="replace")[-2500:]
            log_tail += f"\n--- {name} ---\n{tail}"
    pytest.fail(
        f"Timed out waiting for version {expected_version} (gen>={min_generation}); "
        f"last_table={last_table!r} last_health={last_health!r}{log_tail}"
    )


def _clean_isolated_env(
    install_root: Path,
    registry_root: Path,
    *,
    drain_timeout: str = "15",
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        not in {
            "PYTHONHOME",
            "PYTHONPATH",
            "VIRTUAL_ENV",
            "UV_PROJECT",
            "UV_PROJECT_ENVIRONMENT",
            "__PYVENV_LAUNCHER__",
            "COPILOT_EXTENSIONS_CONTEXT",
            "COPILOT_EXTENSIONS_TEST_CONTAINED",
            "AGENT_PROCUTIL_INSTANCE_ID",
            "AGENT_PROCUTIL_TEST_CONTEXT",
        }
    }
    env.update(
        {
            INSTALL_DIR_ENV: str(install_root),
            CONFIG_DIR_ENV: str(install_root),
            "AGENT_RT_ROOT": str(install_root),
            "AGENT_PROCUTIL_REGISTRY_ROOT": str(registry_root),
            "AGENT_BRIDGE_WATCHDOG": "0",
            "AGENT_BRIDGE_AUTO_ADOPT": "1",
            "AGENT_BRIDGE_AUTO_ADOPT_INITIAL_DELAY_SECONDS": "0.3",
            "AGENT_BRIDGE_AUTO_ADOPT_POLL_SECONDS": "0.4",
            "AGENT_BRIDGE_AUTO_ADOPT_HEALTH_TIMEOUT_SECONDS": "90",
            "AGENT_BRIDGE_AUTO_ADOPT_DRAIN_TIMEOUT_SECONDS": drain_timeout,
            "AGENT_BRIDGE_AUTO_ADOPT_BACKOFF_BASE_SECONDS": "1.5",
            "AGENT_BRIDGE_SELF_RETIRE_POLL_S": "0.2",
            "AGENT_BRIDGE_SELF_RETIRE_CONFIRMATIONS": "2",
            "PYTHONUTF8": "1",
        }
    )
    if extra:
        env.update(extra)
    return env


@pytest.mark.skipif(sys.platform != "win32", reason="Windows real-process WMI survival proof")
def test_windows_real_process_auto_adopt_chain_and_session_continuity(tmp_path: Path) -> None:
    """Real isolated Windows WMI proof: 1.99.0 -> 1.99.1 -> 1.99.2 with NO deploy/restart."""
    suite = tmp_path / ".copilot-extensions"
    install_root = suite / "apps" / "agent-bridge"
    registry_root = tmp_path / "instances"
    install_root.mkdir(parents=True)
    registry_root.mkdir(parents=True)
    (suite / "install-footprint").write_text("new", encoding="utf-8")

    token = "win-auto-adopt-proof-token"  # noqa: S105
    (install_root / "auth.yaml").write_text(f"token: {token}\n", encoding="utf-8")
    (install_root / "config.yaml").write_text(
        "schema_version: 2\nbind: '127.0.0.1'\nenable_credential_relay: false\n"
        "topologies: {}\nretention:\n  enabled: false\n",
        encoding="utf-8",
    )

    _, py_v0 = _build_real_windows_slot(install_root, "1.99.0")
    _publish_selector(install_root, "1.99.0")

    tracked_daemons: list[tuple[int, str]] = []
    incumbent_port = _pick_ephemeral_port()
    env = _clean_isolated_env(install_root, registry_root)

    incumbent_log = (install_root / "incumbent.log").open("wb")
    incumbent_proc: subprocess.Popen[bytes] | None = None
    try:
        incumbent_proc = subprocess.Popen(  # noqa: S603
            [
                str(py_v0),
                "-I",
                "-B",
                "-X",
                "utf8",
                "-m",
                "agent_bridge",
                "start",
                "--port",
                str(incumbent_port),
            ],
            cwd=str(install_root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=incumbent_log,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        gen1 = _wait_for_active_version(install_root, "1.99.0", timeout=60.0, min_generation=1)
        pid1 = int(gen1["active"]["pid"])
        start1 = str(gen1["active"]["process_start_time"])
        tracked_daemons.append((pid1, start1))
        assert gen1["health"]["auto_adopt"]["enabled"] is True

        # Persist a protected live session + inbox message on gen 1 and verify it is readable.
        client1 = BridgeClient(f"http://127.0.0.1:{gen1['active']['port']}", token, timeout=10)
        protected_sid = "protected-live-session-auto-adopt-1"
        reg = client1._request(
            "POST",
            "/api/v1/live-sessions",
            body={
                "session_id": protected_sid,
                "pid": os.getpid(),
                "worktree_id": "wt-proof",
                "project": "copilot-extensions",
                "cwd": str(install_root),
                "title": "Protected across auto-adopt",
            },
        )
        assert isinstance(reg, dict)
        client1._request(
            "POST",
            f"/api/v1/live-sessions/{protected_sid}/messages",
            body={"sender": "proof-sender", "body": "survive-cutover"},
        )
        listed1 = client1._request("GET", "/api/v1/live-sessions") or {}
        assert any(
            isinstance(item, dict) and item.get("session_id") == protected_sid
            for item in listed1.get("live_sessions", [])
        )

        # Publish slot 1.99.1 via normal markers ONLY — NO explicit deploy/restart!
        _build_real_windows_slot(install_root, "1.99.1")
        _publish_selector(install_root, "1.99.1")

        gen2 = _wait_for_active_version(
            install_root,
            "1.99.1",
            timeout=90.0,
            min_generation=int(gen1["active"]["generation"]) + 1,
        )
        pid2 = int(gen2["active"]["pid"])
        start2 = str(gen2["active"]["process_start_time"])
        tracked_daemons.append((pid2, start2))
        assert pid2 != pid1
        assert start2 != start1

        # Incumbent gen 1 must drain and exit cleanly on its own.
        incumbent_proc.wait(timeout=30)
        assert incumbent_proc.poll() is not None

        # Durable outcome recorded & surfaced on successor /health.
        deadline = time.monotonic() + 20.0
        outcome = None
        while time.monotonic() < deadline:
            outcome = read_last_auto_adopt_outcome(install_root)
            if (
                isinstance(outcome, dict)
                and outcome.get("target_version") == "1.99.1"
                and outcome.get("outcome") == "succeeded"
            ):
                break
            time.sleep(0.2)
        assert isinstance(outcome, dict)
        assert outcome.get("outcome") == "succeeded"
        assert outcome.get("successor_pid") == pid2

        health2 = _http_health(gen2["active"]["port"], timeout=2.0)
        assert health2["auto_adopt"]["last_completed"]["outcome"] == "succeeded"
        assert health2["draining"] is False

        # Protected session + inbox message are STILL usable through the 1.99.1 successor!
        client2 = BridgeClient(f"http://127.0.0.1:{gen2['active']['port']}", token, timeout=10)
        listed2 = client2._request("GET", "/api/v1/live-sessions") or {}
        assert any(
            isinstance(item, dict) and item.get("session_id") == protected_sid
            for item in listed2.get("live_sessions", [])
        )
        msgs2 = client2._request("GET", f"/api/v1/live-sessions/{protected_sid}/messages") or {}
        assert any(
            isinstance(m, dict) and m.get("body") == "survive-cutover"
            for m in msgs2.get("messages", [])
        )

        # Third publication: build 1.99.2, hold CutoverLock while moving BOTH
        # selectors (`current-version` AND `last-known-good`) away from `1.99.1`
        # so the 1.99.1 watcher cannot race the retention assertions, and prove
        # canonical `gc()` REFUSES to reclaim `versions/1.99.1` while the
        # auto-adopted `1.99.1` successor holds its independent `retention_lease`.
        _build_real_windows_slot(install_root, "1.99.2")
        retention_fence = cutover_lock.CutoverLock(install_root)
        retention_fence.acquire(timeout=10.0)
        try:
            (install_root / "last-known-good").write_text("1.99.2", encoding="utf-8")
            _publish_selector(install_root, "1.99.2")

            vr_path = (
                install_root
                / "versions"
                / "1.99.2"
                / ".runtime-bootstrap"
                / "versioned_runtime.py"
            )
            vr_spec = importlib.util.spec_from_file_location("_test_vr_cleanup", vr_path)
            assert vr_spec is not None and vr_spec.loader is not None
            vr_mod = importlib.util.module_from_spec(vr_spec)
            vr_spec.loader.exec_module(vr_mod)
            removed = vr_mod.gc(install_root, keep=[], protect_pids=False, min_age_days=0.0)
            assert "1.99.1" not in removed
            assert (install_root / "versions" / "1.99.1").is_dir()
            assert _http_health(gen2["active"]["port"], timeout=2.0)["version"] == "1.99.1"
        finally:
            retention_fence.release()

        gen3 = _wait_for_active_version(
            install_root,
            "1.99.2",
            timeout=90.0,
            min_generation=int(gen2["active"]["generation"]) + 1,
        )
        pid3 = int(gen3["active"]["pid"])
        start3 = str(gen3["active"]["process_start_time"])
        tracked_daemons.append((pid3, start3))
        assert pid3 != pid2

        # Wait for gen 2 native exit confirmation.
        exit_deadline = time.monotonic() + 30.0
        while time.monotonic() < exit_deadline:
            if diagnostics.process_start_time(pid2) != start2:
                break
            time.sleep(0.2)
        assert diagnostics.process_start_time(pid2) != start2, "gen 2 predecessor did not exit"

        # Protected session + inbox message STILL survive gen 1 -> gen 2 -> gen 3!
        client3 = BridgeClient(f"http://127.0.0.1:{gen3['active']['port']}", token, timeout=10)
        listed3 = client3._request("GET", "/api/v1/live-sessions") or {}
        assert any(
            isinstance(item, dict) and item.get("session_id") == protected_sid
            for item in listed3.get("live_sessions", [])
        )
        msgs3 = client3._request("GET", f"/api/v1/live-sessions/{protected_sid}/messages") or {}
        assert any(
            isinstance(m, dict) and m.get("body") == "survive-cutover"
            for m in msgs3.get("messages", [])
        )
    finally:
        incumbent_log.close()
        # Cleanly terminate any live test-started daemons using birth verification.
        try:
            table = routing.read_table(install_root)
            active = table.get("active") if isinstance(table, dict) else None
            if (
                isinstance(active, dict)
                and isinstance(active.get("pid"), int)
                and active.get("process_start_time")
            ):
                tracked_daemons.append((int(active["pid"]), str(active["process_start_time"])))
        except (OSError, ValueError):
            table = None
        for pid, start in reversed(tracked_daemons):
            _terminate_verified_windows_pid(pid, start)
        if incumbent_proc is not None and incumbent_proc.poll() is None:
            incumbent_proc.kill()
            incumbent_proc.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows real-process rollback proof")
def test_windows_real_process_auto_adopt_busy_drain_rollback_and_backoff(tmp_path: Path) -> None:
    """Real Windows proof: busy drain rolls back, restores admission, keeps markers, backs off."""
    suite = tmp_path / ".copilot-extensions"
    install_root = suite / "apps" / "agent-bridge"
    registry_root = tmp_path / "instances"
    install_root.mkdir(parents=True)
    registry_root.mkdir(parents=True)
    (suite / "install-footprint").write_text("new", encoding="utf-8")

    token = "win-auto-adopt-rollback-token"  # noqa: S105
    (install_root / "auth.yaml").write_text(f"token: {token}\n", encoding="utf-8")
    (install_root / "config.yaml").write_text(
        "schema_version: 2\nbind: '127.0.0.1'\nenable_credential_relay: false\n"
        "topologies: {}\nretention:\n  enabled: false\n",
        encoding="utf-8",
    )

    busy_flag = tmp_path / "hold-busy.flag"
    busy_flag.write_text("busy", encoding="utf-8")
    # Minimal slot sitecustomize so incumbent genuinely reports one busy session
    # on /api/v1/drain while `busy_flag` exists, without modifying production code.
    busy_hook = (
        "import os\n"
        "from pathlib import Path\n"
        "from agent_bridge.session_manager import SessionManager\n"
        "_orig_busy = SessionManager.busy_sessions\n"
        "def _test_busy(self):\n"
        "    res = list(_orig_busy(self))\n"
        "    flag = os.environ.get('AGENT_BRIDGE_TEST_BUSY_FLAG', '')\n"
        "    if flag and Path(flag).exists() and 'busy-protected-turn' not in res:\n"
        "        res.append('busy-protected-turn')\n"
        "    return res\n"
        "SessionManager.busy_sessions = _test_busy\n"
    )
    _, py_v0 = _build_real_windows_slot(install_root, "1.99.0", extra_sitecustomize=busy_hook)
    _publish_selector(install_root, "1.99.0")

    tracked_daemons: list[tuple[int, str]] = []
    incumbent_port = _pick_ephemeral_port()
    env = _clean_isolated_env(
        install_root,
        registry_root,
        drain_timeout="2",
        extra={
            "AGENT_BRIDGE_TEST_BUSY_FLAG": str(busy_flag),
            "AGENT_BRIDGE_AUTO_ADOPT_BACKOFF_BASE_SECONDS": "30",
        },
    )

    incumbent_log = (install_root / "incumbent.log").open("wb")
    incumbent_proc: subprocess.Popen[bytes] | None = None
    try:
        incumbent_proc = subprocess.Popen(  # noqa: S603
            [
                str(py_v0),
                "-I",
                "-B",
                "-X",
                "utf8",
                "-m",
                "agent_bridge",
                "start",
                "--port",
                str(incumbent_port),
            ],
            cwd=str(install_root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=incumbent_log,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        gen1 = _wait_for_active_version(install_root, "1.99.0", timeout=60.0, min_generation=1)
        pid1 = int(gen1["active"]["pid"])
        start1 = str(gen1["active"]["process_start_time"])
        tracked_daemons.append((pid1, start1))

        # Publish valid slot 1.99.1 while incumbent has an active busy turn.
        slot_v1, _ = _build_real_windows_slot(install_root, "1.99.1")
        receipt_before = (slot_v1 / "install-success.json").read_bytes()
        _publish_selector(install_root, "1.99.1")

        # Wait for incumbent to observe rollback and enter backoff.
        deadline = time.monotonic() + 90.0
        health_after: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            try:
                health_after = _http_health(incumbent_port, timeout=1.0)
                aa = health_after.get("auto_adopt", {})
                if aa.get("state") == "backoff" and int(aa.get("attempt_count", 0)) >= 1:
                    break
            except (OSError, ValueError):
                health_after = health_after
            time.sleep(0.3)
        assert health_after is not None
        aa = health_after["auto_adopt"]
        assert aa["state"] == "backoff", f"expected backoff after busy rollback, got {aa!r}"
        assert aa["attempt_count"] >= 1
        assert aa["last_outcome"] == "rolled_back"
        assert aa["last_reason"] == "drain_timeout"
        assert aa["next_attempt_at"] is not None
        assert "busy-protected-turn" not in json.dumps(aa)

        # Incumbent survived with EXACT same PID & birth time and open admission!
        assert incumbent_proc.poll() is None
        assert diagnostics.process_start_time(pid1) == start1
        assert health_after["draining"] is False
        table = routing.read_table(install_root, strict=True)
        assert isinstance(table, dict)
        assert table["active"]["pid"] == pid1
        assert table["active"]["process_start_time"] == start1
        assert table["active"]["version"] == "1.99.0"

        # Clean rollback cleared cutover.json and NEVER touched install markers/receipt!
        assert not breadcrumb.breadcrumb_path(install_root).exists()
        assert (install_root / "current-version").read_text(encoding="utf-8").strip() == "1.99.1"
        assert (slot_v1 / "install-success.json").read_bytes() == receipt_before
    finally:
        incumbent_log.close()
        try:
            table = routing.read_table(install_root)
            active = table.get("active") if isinstance(table, dict) else None
            if (
                isinstance(active, dict)
                and isinstance(active.get("pid"), int)
                and active.get("process_start_time")
            ):
                tracked_daemons.append((int(active["pid"]), str(active["process_start_time"])))
        except (OSError, ValueError):
            table = None
        for pid, start in reversed(tracked_daemons):
            _terminate_verified_windows_pid(pid, start)
        if incumbent_proc is not None and incumbent_proc.poll() is None:
            incumbent_proc.kill()
            incumbent_proc.wait(timeout=5)
