"""Regression tests for stale-daemon version-skew warnings, HTTP 426 remediation,
and post-cutover unreattached session reporting.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import agent_bridge
from agent_bridge import __main__ as m
from agent_bridge.app import create_app
from agent_bridge.client import BridgeClient, BridgeClientError
from agent_bridge.client_protocol_floor import protocol_floored_request
from agent_bridge.daemon_skew import format_status_skew_warning
from agent_bridge.models import ServiceConfig
from agent_bridge.protocol import HTTP_PROTOCOL_MIN_SUPPORTED, HTTP_PROTOCOL_VERSION
from agent_bridge.session_manager import Session
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget


def _status_args(*, as_json: bool = False, probe: bool = False) -> argparse.Namespace:
    return argparse.Namespace(
        json=as_json,
        session_id=None,
        full=False,
        recovery_operation=None,
        worktree_writer=False,
        _service_status_probe=probe,
    )


def test_status_and_service_status_warn_on_older_daemon_version(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    class _FakeClient:
        _base = "http://127.0.0.1:54321"

        def health(self) -> dict[str, Any]:
            return {
                "service": "agent-bridge",
                "version": "0.9.59-dev1",
                "protocol_version": 40,
                "min_protocol_version": 1,
                "ready": True,
            }

    monkeypatch.setattr(agent_bridge, "__version__", "0.9.600.dev1")
    monkeypatch.setattr(m, "_get_client", lambda **_kw: _FakeClient())
    monkeypatch.setattr(m, "_active_endpoint_is_forward", lambda: False)
    monkeypatch.setattr(m, "_service_pid", lambda: 1234)
    monkeypatch.setattr(m, "_service_port", lambda: 54321)
    monkeypatch.setattr(m, "_print_reconcile_status", lambda: None)

    m._cmd_status(_status_args())
    status_out = capsys.readouterr().out
    assert "[OK] agent-bridge is running -- agent-bridge (http://127.0.0.1:54321)" in status_out
    assert "[WARN] Daemon version skew:" in status_out
    assert "0.9.59-dev1" in status_out
    assert "0.9.600.dev1" in status_out
    assert "HTTP 426" in status_out
    assert "agent-bridge service restart" in status_out

    m._cmd_service(
        argparse.Namespace(
            service_action="status",
            json=False,
            session_id=None,
            full=False,
            recovery_operation=None,
            worktree_writer=False,
        )
    )
    svc_out = capsys.readouterr().out
    assert "[WARN] Daemon version skew:" in svc_out
    assert "agent-bridge service restart" in svc_out
    assert "PID:  1234" in svc_out


def test_status_stays_clean_when_versions_match_and_json_stays_raw(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    health_payload: dict[str, Any] = {
        "service": "agent-bridge",
        "version": "0.9.600-dev1",
        "protocol_version": HTTP_PROTOCOL_VERSION,
        "min_protocol_version": HTTP_PROTOCOL_MIN_SUPPORTED,
        "ready": True,
    }

    class _FakeClient:
        _base = "http://127.0.0.1:54321"

        def health(self) -> dict[str, Any]:
            return dict(health_payload)

    monkeypatch.setattr(agent_bridge, "__version__", "0.9.600.dev1")
    monkeypatch.setattr(m, "_get_client", lambda **_kw: _FakeClient())
    monkeypatch.setattr(m, "_active_endpoint_is_forward", lambda: False)

    m._cmd_status(_status_args())
    out = capsys.readouterr().out
    assert out == "[OK] agent-bridge is running -- agent-bridge (http://127.0.0.1:54321)\n"

    # Even when skewed, `--json` preserves the raw `/health` schema.
    health_payload["version"] = "0.9.59-dev1"
    m._cmd_status(_status_args(as_json=True))
    assert json.loads(capsys.readouterr().out) == health_payload


def test_status_skew_remediation_adapts_for_forwarded_newer_and_selected_slot(
    tmp_path: Path,
) -> None:
    forwarded_warn = format_status_skew_warning(
        {"version": "0.9.59-dev1", "protocol_version": 40, "min_protocol_version": 1},
        base="http://127.0.0.1:54321",
        forwarded=True,
        client_version="0.9.600.dev1",
    )
    assert forwarded_warn is not None
    assert "host agent-bridge service" in forwarded_warn
    assert "agent-bridge service restart" not in forwarded_warn

    newer_warn = format_status_skew_warning(
        {
            "version": "0.9.700.dev1",
            "protocol_version": HTTP_PROTOCOL_VERSION,
            "min_protocol_version": HTTP_PROTOCOL_MIN_SUPPORTED,
        },
        base="http://127.0.0.1:54321",
        forwarded=False,
        client_version="0.9.600.dev1",
        install_root=tmp_path,
    )
    assert newer_warn is not None
    assert "Update the agent-bridge client" in newer_warn

    (tmp_path / "current-version").write_text("0.9.650.dev1", encoding="utf-8")
    slot_warn = format_status_skew_warning(
        {
            "version": "0.9.600.dev1",
            "protocol_version": HTTP_PROTOCOL_VERSION,
            "min_protocol_version": HTTP_PROTOCOL_MIN_SUPPORTED,
        },
        base="http://127.0.0.1:54321",
        forwarded=False,
        client_version="0.9.600.dev1",
        install_root=tmp_path,
    )
    assert slot_warn is not None
    assert "selected runtime slot is 0.9.650.dev1" in slot_warn
    assert "agent-bridge service restart" in slot_warn


def test_http_426_capability_and_protocol_errors_include_restart_remediation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent_bridge, "__version__", "0.9.600.dev1")

    # 1. Local capability mismatch names restart remediation and both versions.
    local = BridgeClient("http://127.0.0.1:54321", "tok")
    local._request = lambda method, path, *a, **k: {  # type: ignore[method-assign]
        "version": "0.9.59-dev1",
        "protocol_version": HTTP_PROTOCOL_VERSION,
        "min_protocol_version": 1,
        "capabilities": {"bridge_inventory": 1},
    }
    floored = protocol_floored_request(local, 1, capabilities={"bridge_inventory": 2})
    with pytest.raises(BridgeClientError) as cap_err:
        floored("GET", "/api/v1/bridges")
    assert cap_err.value.status == 426
    msg = str(cap_err.value)
    assert "does not support required capability bridge_inventory version 2" in msg
    assert "0.9.59-dev1" in msg
    assert "0.9.600.dev1" in msg
    assert "agent-bridge service restart" in msg

    # 2. Local protocol floor mismatch names restart.
    old_proto = BridgeClient("http://127.0.0.1:54321", "tok")
    old_proto._request = lambda method, path, *a, **k: {  # type: ignore[method-assign]
        "version": "0.9.59-dev1",
        "protocol_version": 10,
        "min_protocol_version": 1,
    }
    with pytest.raises(BridgeClientError) as floor_err:
        protocol_floored_request(old_proto, 20)("GET", "/api/v1/bridges")
    assert floor_err.value.status == 426
    assert "predates protocol 20" in str(floor_err.value)
    assert "agent-bridge service restart" in str(floor_err.value)

    # 3. Non-loopback daemon names target host restart.
    remote = BridgeClient("http://remote-host.invalid:9280", "tok")
    remote._request = lambda method, path, *a, **k: {  # type: ignore[method-assign]
        "version": "0.9.59-dev1",
        "protocol_version": HTTP_PROTOCOL_VERSION,
        "min_protocol_version": 1,
        "capabilities": {},
    }
    with pytest.raises(BridgeClientError) as remote_err:
        protocol_floored_request(
            remote, 1, capabilities={"bridge_inventory": 2},
        )("GET", "/api/v1/bridges")
    assert remote_err.value.status == 426
    assert "target host" in str(remote_err.value)

    # 4. Client older than daemon minimum range suggests updating client.
    newer_daemon = BridgeClient("http://127.0.0.1:54321", "tok")
    newer_daemon._request = lambda method, path, *a, **k: {  # type: ignore[method-assign]
        "version": "2.0.0",
        "protocol_version": HTTP_PROTOCOL_VERSION + 10,
        "min_protocol_version": HTTP_PROTOCOL_VERSION + 5,
    }
    with pytest.raises(BridgeClientError) as range_err:
        protocol_floored_request(newer_daemon, 1)("GET", "/api/v1/bridges")
    assert range_err.value.status == 426
    assert "update the agent-bridge client" in str(range_err.value)


def test_reattach_route_reports_previously_idle_sessions_left_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(tmp_path / "none.yaml"))
    cfg = ServiceConfig(port=0, bind="127.0.0.1", db_path=str(tmp_path / "t.db"))
    app = create_app(config=cfg, token="test-token")
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer test-token"
        app.state.uvicorn_server = SimpleNamespace(should_exit=False)
        mgr = app.state.session_manager
        monkeypatch.setattr(mgr, "reattach_session_hosts", AsyncMock(return_value=0))

        # Previously idle session that was not reattached (now STOPPED).
        unreattached = Session(
            "sess-idle-1", "idle-one", SpawnTarget(type="command", cwd=str(tmp_path)),
        )
        unreattached.restart_status = SessionStatus.IDLE.value
        unreattached.status = SessionStatus.STOPPED

        # Session that was already STOPPED before restart should not trigger notice.
        already_stopped = Session(
            "sess-old-2", "old-two", SpawnTarget(type="command", cwd=str(tmp_path)),
        )
        already_stopped.restart_status = SessionStatus.STOPPED.value
        already_stopped.status = SessionStatus.STOPPED

        # Previously idle session that WAS reattached (now IDLE) should not trigger notice.
        reattached = Session(
            "sess-ok-3", "ok-three", SpawnTarget(type="command", cwd=str(tmp_path)),
        )
        reattached.restart_status = SessionStatus.IDLE.value
        reattached.status = SessionStatus.IDLE

        mgr._sessions["sess-idle-1"] = unreattached
        mgr._sessions["sess-old-2"] = already_stopped
        mgr._sessions["sess-ok-3"] = reattached

        res = client.post("/api/v1/session-hosts/reattach")
        assert res.status_code == 200
        assert res.json() == {"reattached": 0, "stopped_sessions": ["sess-idle-1"]}

        # Once no previously active session remains stopped, key is omitted.
        unreattached.status = SessionStatus.IDLE
        res_clean = client.post("/api/v1/session-hosts/reattach")
        assert res_clean.status_code == 200
        assert res_clean.json() == {"reattached": 0}


def test_post_cutover_reattach_step_formatting_reports_stopped_sessions() -> None:
    from agent_bridge.venue_cli import _format_post_cutover_reattach_steps

    assert _format_post_cutover_reattach_steps({"reattached": 2}) == [
        "post-cutover reattach: 2 session(s)",
    ]

    steps = _format_post_cutover_reattach_steps({
        "reattached": 0,
        "stopped_sessions": ["s1", "s2", "s3", "s4", "s5", "s6"],
    })
    assert steps[0] == "post-cutover reattach: 0 session(s)"
    assert "6 previously active/idle session(s)" in steps[1]
    assert "s1, s2, s3, s4, s5 (+1 more)" in steps[1]
    assert "agent-bridge resume <id>" in steps[1]

