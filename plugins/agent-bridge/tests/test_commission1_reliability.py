"""Regression tests for Commission 1 agent-bridge reliability fixes."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_bridge import __main__ as m
from agent_bridge.client import BridgeClient, BridgeConnectionError
from agent_bridge import service_process_state


def test_dynamic_port_zero_without_active_endpoint_never_dials_9280(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With config.yaml port: 0 and no active.json, BridgeClient reports missing dynamic endpoint without dialing 9280."""
    (tmp_path / "config.yaml").write_text("port: 0\nbind: 127.0.0.1\n", encoding="utf-8")
    (tmp_path / "auth.yaml").write_text("token: test-token\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("AGENT_BRIDGE_BASE_URL", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_NO_ROUTING_TABLE", raising=False)

    dialed: list[str] = []

    def _forbid_open(req: Any, **_kw: Any) -> Any:
        dialed.append(getattr(req, "full_url", str(req)))
        raise AssertionError(f"must not dial fallback URL: {req.full_url}")

    monkeypatch.setattr("agent_bridge.client_read_budget.open_response", _forbid_open)

    client = BridgeClient.from_config()
    assert client._base == ""
    with pytest.raises(BridgeConnectionError, match="active\\.json"):
        client.health()
    with pytest.raises(BridgeConnectionError, match="active\\.json"):
        client._request("GET", "/health", _endpoint="")
    with pytest.raises(BridgeConnectionError, match="active\\.json"):
        client.stream_events("sess-1")
    assert dialed == []


def test_win_task_is_running_uses_locale_independent_numeric_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_win_task_is_running queries COM numeric State == 4 regardless of Windows display locale."""
    monkeypatch.setattr(sys, "platform", "win32")
    captured: list[tuple[list[str], dict[str, str]]] = []

    def _fake_run(cmd: list[str], **kw: Any) -> SimpleNamespace:
        captured.append((list(cmd), dict(kw.get("env") or {})))
        return SimpleNamespace(returncode=0, stdout="4\r\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    assert service_process_state._win_task_is_running(timeout=1.0) is True
    assert captured[0][0][0].lower().startswith("powershell")
    assert captured[0][1].get("AB_TASK_NAME") == "Agent Bridge"

    monkeypatch.setattr(
        subprocess, "run",
        lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="3\r\n", stderr=""),
    )
    assert service_process_state._win_task_is_running(timeout=1.0) is False


def test_ensure_daemon_respects_command_deadline_on_unready_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Inside command_deadline, _ensure_daemon raises ReadDeadlineExpired instead of waiting 120s."""
    from agent_bridge.client_read_budget import ReadDeadlineExpired, command_deadline

    monkeypatch.delenv("AGENT_BRIDGE_NO_ENSURE", raising=False)
    monkeypatch.setattr(m, "_ENSURE_LOCK", str(tmp_path / ".ensure.lock"))
    monkeypatch.setattr(m, "_ENSURE_MARKER", str(tmp_path / ".ensure.marker"))
    monkeypatch.setattr(m, "_service_is_running", lambda: False)
    monkeypatch.setattr(m, "_active_endpoint_is_forward", lambda: False)
    monkeypatch.setattr(m, "_reconcile_live_dynamic_daemon", lambda: False)
    monkeypatch.setattr(m, "_service_process_is_live", lambda **_kw: True)
    monkeypatch.setattr(service_process_state, "_ensure_lock_is_fresh", lambda: False)

    with command_deadline(0.15):
        with pytest.raises(ReadDeadlineExpired):
            m._ensure_daemon()


def test_service_port_and_liveness_preserve_dynamic_port_zero_without_9280_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """With port: 0 and no active.json, _configured_port/_service_port return 0 and never probe 9280."""
    (tmp_path / "config.yaml").write_text("port: 0\n", encoding="utf-8")
    monkeypatch.setattr(m, "_INSTALL_DIR", str(tmp_path))
    probed: list[int] = []

    def _record_probe(p: int, **_k: Any) -> None:
        probed.append(p)

    monkeypatch.setattr(m, "_service_health_on_port", _record_probe)

    assert m._configured_port() == 0
    assert m._service_port() == 0
    assert m._service_is_running() is False
    assert probed == []

    monkeypatch.setattr(m, "_cmd_status", lambda _a: None)
    monkeypatch.setattr(m, "_service_pid", lambda: None)
    monkeypatch.setattr(m, "_print_reconcile_status", lambda: None)
    m._cmd_service(SimpleNamespace(service_action="status"))
    out = capsys.readouterr().out
    assert "9280" not in out
    assert "active.json" in out


def test_passive_reads_skip_auto_start_by_default_and_honor_explicit_ensure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """status, service status, list, show, and remote status stay passive by default; --ensure opts in."""
    seen: list[dict[str, Any]] = []

    class _FakeClient:
        _base = "http://127.0.0.1:54321"

        def health(self) -> dict[str, Any]:
            return {"service": "agent-bridge", "ready": True}

        def list_bridges(self, **_kw: Any) -> dict[str, Any]:
            return {"version": 1, "bridges": [], "sources": {}, "complete": True}

        def resolve_bridge(self, target: str, **_kw: Any) -> dict[str, Any]:
            return {"version": 1, "bridge": {"handle": target, "status": "idle", "control": "managed"}, "complete": True}

        def get_remote_session_status(self, host: str, sid: str, **_kw: Any) -> dict[str, Any]:
            return {"session_id": sid, "status": "idle", "last_acked_id": 0, "head_id": 0}

    def _record_get_client(**kwargs: Any) -> _FakeClient:
        seen.append(dict(kwargs))
        return _FakeClient()

    monkeypatch.setattr(m, "_get_client", _record_get_client)
    monkeypatch.setattr(m, "_sender_repo", lambda: "demo")
    monkeypatch.delenv("AGENT_BRIDGE_NO_ENSURE", raising=False)

    # 1. Ordinary status is passive by default (ensure=False).
    m._cmd_status(argparse.Namespace(json=True, session_id=None, full=False, recovery_operation=None, worktree_writer=False))
    assert seen[-1].get("ensure") is False

    # 2. `service status` passes _service_status_probe=True -> always passive (ensure=False).
    monkeypatch.setattr(m, "_service_pid", lambda: None)
    monkeypatch.setattr(m, "_service_port", lambda: 54321)
    monkeypatch.setattr(m, "_print_reconcile_status", lambda: None)
    m._cmd_service(argparse.Namespace(service_action="status", json=True, session_id=None, full=False, recovery_operation=None, worktree_writer=False))
    assert seen[-1].get("ensure") is False

    # 3. list / show / remote status stay passive by default and opt in with --ensure.
    m.main(["list", "--all-projects", "--json"])
    assert seen[-1].get("ensure") is False
    m.main(["list", "--all-projects", "--ensure", "--json"])
    assert seen[-1].get("ensure") is True
    m.main(["show", "workspace-a", "--all-projects", "--json"])
    assert seen[-1].get("ensure") is False
    m.main(["remote", "status", "host-a", "sess-1", "--caller-id", "caller-1", "--json"])
    assert seen[-1].get("ensure") is False
    m.main(["--ensure", "remote", "status", "host-a", "sess-1", "--caller-id", "caller-1", "--json"])
    assert seen[-1].get("ensure") is True


def test_windows_service_start_waits_for_27s_scheduled_task_without_double_spawn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A 27s Windows schtasks boot must be awaited without triggering a fallback duplicate spawn."""
    import time as _time

    clock = [0.0]

    def _sleep(s: float) -> None:
        clock[0] += s

    monkeypatch.setattr(_time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(_time, "sleep", _sleep)
    monkeypatch.setattr(m, "_ENSURE_LOCK", str(tmp_path / ".ensure.lock"))
    monkeypatch.setattr(m, "_systemd_available", lambda: False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(m, "_win_task_exists", lambda: True)
    monkeypatch.setattr(m, "_service_port", lambda: 54321)
    monkeypatch.setattr(m, "_active_endpoint", lambda: None)
    monkeypatch.setattr(m, "_read_pid_file", lambda: None)
    monkeypatch.setattr(m, "_reconcile_live_dynamic_daemon", lambda: False)
    monkeypatch.setattr(m, "_service_process_is_live", lambda **_kw: False)
    com_queries: list[int] = []

    def _record_com(**_kw: Any) -> bool:
        com_queries.append(1)
        return clock[0] < 27.0

    monkeypatch.setattr(service_process_state, "_win_task_is_running", _record_com)
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    # Daemon comes up at t=27s (within the 45s win_task launch_grace, with zero per-poll COM queries).
    monkeypatch.setattr(m, "_service_is_running", lambda: clock[0] >= 27.0)

    spawned: list[int] = []
    monkeypatch.setattr(m, "_spawn_detached_daemon", lambda: spawned.append(1))

    m._service_start()
    assert spawned == []
    assert com_queries == []
    assert clock[0] >= 27.0


def test_windows_service_start_skips_fallback_spawn_when_launcher_lock_is_fresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """When _wait_for_service_start returns early while a launcher lock or task is still active, wait instead of double-spawning."""
    lock = tmp_path / ".ensure.lock"
    lock.write_text("1234", encoding="utf-8")
    monkeypatch.setattr(m, "_ENSURE_LOCK", str(lock))
    monkeypatch.setattr(m, "_systemd_available", lambda: False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(m, "_win_task_exists", lambda: True)
    monkeypatch.setattr(m, "_service_port", lambda: 54321)
    monkeypatch.setattr(m, "_reconcile_live_dynamic_daemon", lambda: False)
    monkeypatch.setattr(m, "_service_process_is_live", lambda **_kw: False)
    monkeypatch.setattr(m, "_service_is_running", lambda: False)
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    waits = {"n": 0}

    def _fake_wait(*, platform_manager: str | None = None) -> bool:
        waits["n"] += 1
        return waits["n"] >= 2

    monkeypatch.setattr(m, "_wait_for_service_start", _fake_wait)
    spawned: list[int] = []
    monkeypatch.setattr(m, "_spawn_detached_daemon", lambda: spawned.append(1))

    m._service_start()
    assert waits["n"] == 2
    assert spawned == []
