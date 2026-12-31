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
    assert "worktree-manager update" in status_out
    assert "agent-bridge service restart" not in status_out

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
    assert "worktree-manager update" in svc_out
    assert "agent-bridge service restart" not in svc_out
    assert "PID:  1234" in svc_out


def _make_usable_slot(root: Path, logical_version: str) -> None:
    import os

    rel_py = Path("Scripts", "python.exe") if os.name == "nt" else Path("bin", "python")
    slot = root / "versions" / logical_version
    (slot / ".venv" / rel_py).parent.mkdir(parents=True, exist_ok=True)
    (slot / ".venv" / rel_py).touch()
    (slot / ".install-complete.json").write_text(
        json.dumps({"version": logical_version}), encoding="utf-8",
    )


def test_status_stays_clean_when_versions_match_and_json_includes_serving_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_bridge.install_paths import INSTALL_DIR_ENV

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

    _make_usable_slot(tmp_path, "0.9.600.dev1")
    (tmp_path / "current-version").write_text("0.9.600.dev1", encoding="utf-8")
    monkeypatch.setenv(INSTALL_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(agent_bridge, "__version__", "0.9.600.dev1")
    monkeypatch.setattr(m, "_get_client", lambda **_kw: _FakeClient())
    monkeypatch.setattr(m, "_active_endpoint_is_forward", lambda: False)

    m._cmd_status(_status_args())
    out = capsys.readouterr().out
    assert out.startswith("[OK] agent-bridge is running -- agent-bridge (http://127.0.0.1:54321)\n")
    assert "Serving:  0.9.600-dev1 (unqualified) | Selected: 0.9.600.dev1 (unqualified) [match]\n" in out
    assert "[WARN]" not in out

    # `--json` preserves every original `/health` field and adds `serving_identity`.
    health_payload["version"] = "0.9.59-dev1"
    m._cmd_status(_status_args(as_json=True))
    doc = json.loads(capsys.readouterr().out)
    identity = doc.pop("serving_identity")
    assert doc == health_payload
    assert identity["verdict"] == "mismatch"
    assert identity["serving"]["version"] == "0.9.59-dev1"
    assert identity["selected"]["version"] == "0.9.600.dev1"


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

    _make_usable_slot(tmp_path, "0.9.650.dev1")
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
    # Executing CLI is still 0.9.600.dev1 (not the selected 0.9.650.dev1), so
    # remediation directs to the installation owner rather than relaunching 0.9.600.dev1.
    assert "worktree-manager update" in slot_warn

    slot_dir = tmp_path / "versions" / "0.9.650.dev1"
    verified_cli_slot_warn = format_status_skew_warning(
        {
            "version": "0.9.600.dev1",
            "protocol_version": HTTP_PROTOCOL_VERSION,
            "min_protocol_version": HTTP_PROTOCOL_MIN_SUPPORTED,
        },
        base="http://127.0.0.1:54321",
        forwarded=False,
        client_version="0.9.650.dev1",
        install_root=tmp_path,
        cli_prefix=slot_dir / ".venv",
        cli_module_path=slot_dir / ".venv" / "lib" / "agent_bridge" / "daemon_skew.py",
    )
    assert verified_cli_slot_warn is not None
    assert "agent-bridge service restart" in verified_cli_slot_warn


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
    cfg = ServiceConfig(
        port=0, bind="127.0.0.1", db_path=str(tmp_path / "t.db"), enable_credential_relay=False,
    )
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

        # Intentionally stopped session (`background_recovery_enabled=False`)
        # must not trigger notice.
        already_stopped = Session(
            "sess-old-2", "old-two", SpawnTarget(type="command", cwd=str(tmp_path)),
        )
        already_stopped.restart_status = SessionStatus.STOPPED.value
        already_stopped.status = SessionStatus.STOPPED
        already_stopped.background_recovery_enabled = False

        # Session gracefully detached on shutdown (`restart_status="stopped"` with
        # `background_recovery_enabled=True`) that failed to reattach MUST trigger notice.
        detached_lost = Session(
            "sess-detached-4", "detached-four", SpawnTarget(type="command", cwd=str(tmp_path)),
        )
        detached_lost.restart_status = SessionStatus.STOPPED.value
        detached_lost.status = SessionStatus.STOPPED
        detached_lost.background_recovery_enabled = True

        # Previously idle session that WAS reattached (now IDLE) should not trigger notice.
        reattached = Session(
            "sess-ok-3", "ok-three", SpawnTarget(type="command", cwd=str(tmp_path)),
        )
        reattached.restart_status = SessionStatus.IDLE.value
        reattached.status = SessionStatus.IDLE

        mgr._sessions["sess-idle-1"] = unreattached
        mgr._sessions["sess-old-2"] = already_stopped
        mgr._sessions["sess-ok-3"] = reattached
        mgr._sessions["sess-detached-4"] = detached_lost

        res = client.post("/api/v1/session-hosts/reattach")
        assert res.status_code == 200
        assert res.json() == {
            "reattached": 0,
            "stopped_sessions": ["sess-detached-4", "sess-idle-1"],
        }

        # Once no previously recoverable session remains stopped, key is omitted.
        unreattached.status = SessionStatus.IDLE
        detached_lost.status = SessionStatus.IDLE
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


def test_http_426_forwarded_loopback_uses_host_restart_and_tracks_reresolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent_bridge, "__version__", "0.9.600.dev1")
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("AGENT_BRIDGE_BASE_URL", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_NO_ROUTING_TABLE", raising=False)
    (tmp_path / "config.yaml").write_text("port: 0\nbind: 127.0.0.1\n", encoding="utf-8")
    (tmp_path / "auth.yaml").write_text("token: test-tok\n", encoding="utf-8")

    # Initial active route is a loopback forward to a host bridge.
    (tmp_path / "active.json").write_text(
        json.dumps({"active": {"bind": "127.0.0.1", "port": 54321, "forwarded": True}}),
        encoding="utf-8",
    )
    client = BridgeClient.from_config()
    assert client._base == "http://127.0.0.1:54321"
    assert client._forwarded_endpoint == "http://127.0.0.1:54321"
    client._request = lambda method, path, *a, **k: {  # type: ignore[method-assign]
        "version": "0.9.59-dev1",
        "protocol_version": HTTP_PROTOCOL_VERSION,
        "min_protocol_version": 1,
        "capabilities": {"bridge_inventory": 1},
    }
    with pytest.raises(BridgeClientError) as fwd_err:
        protocol_floored_request(
            client, 1, capabilities={"bridge_inventory": 2},
        )("GET", "/api/v1/bridges")
    assert fwd_err.value.status == 426
    assert "host agent-bridge service" in str(fwd_err.value)
    assert "agent-bridge service restart" not in str(fwd_err.value)

    # After a retry re-resolves from a local route to a forwarded loopback URL,
    # forwarding provenance follows the newly selected endpoint.
    from agent_bridge.client import BridgeConnectionError

    retrying: BridgeClient | None = None

    def _reresolve_to_forward() -> str:
        assert retrying is not None
        retrying._forwarded_endpoint = "http://127.0.0.1:54322"
        return "http://127.0.0.1:54322"

    retrying = BridgeClient(
        "http://127.0.0.1:54320",
        "tok",
        connect_grace=5.0,
        reresolve=_reresolve_to_forward,
    )
    calls = {"n": 0}

    def _retry_req(method: str, path: str, *a: Any, **k: Any) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise BridgeConnectionError("cutover in progress")
        return {
            "version": "0.9.59-dev1",
            "protocol_version": HTTP_PROTOCOL_VERSION,
            "min_protocol_version": 1,
            "capabilities": {},
        }

    retrying._request = _retry_req  # type: ignore[method-assign]
    monkeypatch.setattr("agent_bridge.client_read_budget.pause", lambda _s: None)
    with pytest.raises(BridgeClientError) as retry_err:
        protocol_floored_request(
            retrying, 1, capabilities={"bridge_inventory": 2},
        )("GET", "/api/v1/bridges")
    assert retry_err.value.status == 426
    assert "host agent-bridge service" in str(retry_err.value)
    assert "agent-bridge service restart" not in str(retry_err.value)


def test_selected_slot_resolves_short_runtime_slot_without_false_lkg_skew(
    tmp_path: Path,
) -> None:
    import os

    from agent_bridge._installation_slot_binding import (
        SHORT_RUNTIME_OWNERSHIP_FILE,
        short_runtime_name,
    )

    rel_py = Path("Scripts", "python.exe") if os.name == "nt" else Path("bin", "python")
    versions_dir = tmp_path / "versions"

    # Older legacy LKG slot.
    legacy = versions_dir / "0.9.500.dev1"
    (legacy / ".venv" / rel_py).parent.mkdir(parents=True)
    (legacy / ".venv" / rel_py).touch()
    (legacy / ".install-complete.json").write_text(
        json.dumps({"version": "0.9.500.dev1"}), encoding="utf-8",
    )

    # Current logical version stored in a canonical short slot `versions/~s-...`.
    logical = "0.9.600.dev1+source.abcdef123456"
    short_dir = versions_dir / short_runtime_name(logical)
    (short_dir / ".venv" / rel_py).parent.mkdir(parents=True)
    (short_dir / ".venv" / rel_py).touch()
    (short_dir / ".install-complete.json").write_text(
        json.dumps({"version": logical}), encoding="utf-8",
    )
    (short_dir / SHORT_RUNTIME_OWNERSHIP_FILE).write_text(
        json.dumps({
            "schema": "copilot-extensions.runtime-slot-ownership",
            "version": 1,
            "runtime": {"version": logical, "root": str(short_dir)},
        }),
        encoding="utf-8",
    )
    (tmp_path / "current-version").write_text(logical, encoding="utf-8")
    (tmp_path / "last-known-good").write_text("0.9.500.dev1", encoding="utf-8")

    warn = format_status_skew_warning(
        {
            "version": logical,
            "protocol_version": HTTP_PROTOCOL_VERSION,
            "min_protocol_version": HTTP_PROTOCOL_MIN_SUPPORTED,
        },
        base="http://127.0.0.1:54321",
        forwarded=False,
        client_version=logical,
        install_root=tmp_path,
    )
    assert warn is None


def test_status_non_overlapping_protocol_ranges_and_real_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Client too old (`daemon_min > client_protocol`) recommends client update.
    too_old_client = format_status_skew_warning(
        {
            "version": "2.0.0",
            "protocol_version": HTTP_PROTOCOL_VERSION + 10,
            "min_protocol_version": HTTP_PROTOCOL_VERSION + 5,
        },
        base="http://127.0.0.1:54321",
        client_version="0.9.600.dev1",
        install_root=tmp_path,
    )
    assert too_old_client is not None
    assert "predates the daemon's minimum supported protocol" in too_old_client
    assert "Update the agent-bridge client" in too_old_client
    assert "agent-bridge service restart" not in too_old_client

    # 2. Daemon too old (`daemon_proto < client_min_protocol`) with no verified
    # selected slot recommends installation-owner reconciliation rather than restart.
    too_old_daemon = format_status_skew_warning(
        {
            "version": "0.1.0",
            "protocol_version": 2,
            "min_protocol_version": 1,
        },
        base="http://127.0.0.1:54321",
        client_version="2.0.0",
        client_protocol=10,
        client_min_protocol=5,
        install_root=tmp_path,
    )
    assert too_old_daemon is not None
    assert "worktree-manager update" in too_old_daemon
    assert "agent-bridge service restart" not in too_old_daemon

    # 3. Real `_get_client()` preflight: top-level status / service status bypass
    # `assert_client_supported()` to print skew guidance, while ordinary commands
    # keep the exit-3 HTTP 426 refusal gate intact.
    incompatible_health = {
        "service": "agent-bridge",
        "version": "2.0.0",
        "protocol_version": HTTP_PROTOCOL_VERSION + 10,
        "min_protocol_version": HTTP_PROTOCOL_VERSION + 5,
        "ready": True,
    }
    real_client = BridgeClient("http://127.0.0.1:54321", "tok")
    real_client.health = lambda: dict(incompatible_health)  # type: ignore[method-assign]
    monkeypatch.setattr(agent_bridge, "__version__", "0.9.600.dev1")
    monkeypatch.setattr(BridgeClient, "from_config", classmethod(lambda cls: real_client))
    monkeypatch.setattr(m, "_ensure_daemon", lambda: True)
    monkeypatch.setattr(m, "_active_endpoint_is_forward", lambda: False)

    m._cmd_status(_status_args())
    out = capsys.readouterr().out
    assert "[OK] agent-bridge is running" in out
    assert "Update the agent-bridge client" in out

    with pytest.raises(SystemExit) as gate_exit:
        m._get_client(ensure=False)
    assert gate_exit.value.code == 3
    assert "no compatible agent-bridge HTTP contract range" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_reattach_clears_restart_status_and_excludes_intentional_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.db import Database
    from agent_bridge.session_host.host_index import HostRecord
    from agent_bridge.session_manager import SessionManager

    db = Database(str(tmp_path / "legacy.db"))
    mgr = SessionManager(db)
    try:
        reattached_sess = Session(
            "sess-reattached", "reattached-one", SpawnTarget(type="command", cwd=str(tmp_path)),
        )
        reattached_sess.acp_session_id = "acp-reattached"
        reattached_sess.restart_status = SessionStatus.IDLE.value
        reattached_sess.status = SessionStatus.STOPPED
        db.create_session(
            reattached_sess.session_id,
            reattached_sess.name,
            None,
            str(tmp_path),
            "command",
            SessionStatus.STOPPED.value,
            1.0,
            target_json=reattached_sess.target.to_json(),
            acp_session_id="acp-reattached",
        )
        mgr._sessions["sess-reattached"] = reattached_sess
        rec = HostRecord(
            session_id="sess-reattached",
            port=9123,
            host_pid=999991,
            child_pid=999992,
        )
        mgr._host_index.register(rec)
        monkeypatch.setattr(mgr, "_prune_dead_hosts", lambda: 0)
        monkeypatch.setattr(mgr, "_rec_child_alive", lambda _rec: True)
        monkeypatch.setattr(mgr, "_live_host_records", lambda: [rec])
        monkeypatch.setattr(mgr, "_claim_host_record", lambda _rec: True)

        async def _fake_reattach_one(_rec: Any, sess: Session, **_kw: Any) -> bool:
            sess.status = SessionStatus.IDLE
            return True

        monkeypatch.setattr(mgr, "_reattach_one", _fake_reattach_one)
        assert await mgr.reattach_session_hosts() == 1
        assert reattached_sess.restart_status == SessionStatus.IDLE.value

        monkeypatch.setattr(mgr, "_reap_launch", AsyncMock())
        await mgr.stop_session("sess-reattached", reap_host=True, allow_background_recovery=False)
        assert reattached_sess.status == SessionStatus.STOPPED
        assert reattached_sess.background_recovery_enabled is False
        assert "sess-reattached" not in mgr.unreattached_restart_sessions()

        # Also exclude any dormant session even if restart_status remained set.
        dormant = Session(
            "sess-dormant", "dormant-one", SpawnTarget(type="command", cwd=str(tmp_path)),
        )
        dormant.restart_status = SessionStatus.IDLE.value
        dormant.status = SessionStatus.STOPPED
        dormant.background_recovery_enabled = False
        mgr._sessions["sess-dormant"] = dormant
        assert "sess-dormant" not in mgr.unreattached_restart_sessions()
    finally:
        db.close()


def test_reattach_route_includes_v2_session_with_absent_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Mapping
    from typing import cast

    from agent_bridge.core_v2.actor import SessionState
    from agent_bridge.core_v2.actor_types import SessionDriver
    from agent_bridge.core_v2.engine import SessionEngine
    from agent_bridge.core_v2.facade import CoreV2SessionFacade
    from agent_bridge.core_v2.session_view import SessionRegistryStore
    from agent_bridge.core_v2.transports import VenueCapabilities, VenueTransport

    class _AbsentTransport:
        venue_id = "local-test"
        capabilities = VenueCapabilities()

        async def is_target_awake(self) -> bool:
            return True

        async def list_registrations(self, _session_id: str) -> list[Any]:
            return []

    def _unexpected_driver(_host: Any) -> SessionDriver:
        raise AssertionError("driver should not be created when Host is absent")

    def _make_transport(_venue_id: str, _meta: Mapping[str, Any]) -> VenueTransport:
        return cast(VenueTransport, _AbsentTransport())

    monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(tmp_path / "none.yaml"))
    cfg = ServiceConfig(
        port=0, bind="127.0.0.1", db_path=str(tmp_path / "t.db"), enable_credential_relay=False,
    )
    app = create_app(config=cfg, token="test-token")

    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws3 = tmp_path / "ws3"
    ws1.mkdir()
    ws2.mkdir()
    ws3.mkdir()
    registry = SessionRegistryStore(tmp_path / "v2.db")
    registry.upsert(
        session_id="v2-lost",
        venue_id="local-test",
        secret_hex="00" * 32,
        cwd=str(ws1),
        state=SessionState.IDLE,
        background_recovery_enabled=True,
    )
    registry.upsert(
        session_id="v2-detached-lost",
        venue_id="local-test",
        secret_hex="22" * 32,
        cwd=str(ws2),
        state=SessionState.STOPPED,
        background_recovery_enabled=True,
    )
    registry.upsert(
        session_id="v2-dormant",
        venue_id="local-test",
        secret_hex="11" * 32,
        cwd=str(ws3),
        state=SessionState.STOPPED,
        background_recovery_enabled=False,
    )
    engine = SessionEngine(tmp_path / "ops.db", driver_factory=_unexpected_driver)
    try:
        with TestClient(app) as client:
            client.headers["Authorization"] = "Bearer test-token"
            app.state.uvicorn_server = SimpleNamespace(should_exit=False)
            mgr = app.state.session_manager
            monkeypatch.setattr(mgr, "_live_host_records", list)
            facade = CoreV2SessionFacade(
                legacy_manager=mgr,
                engine=engine,
                registry=registry,
                transport_factory=_make_transport,
                enabled=True,
            )
            app.state.session_manager = facade
            try:
                res = client.post("/api/v1/session-hosts/reattach")
                assert res.status_code == 200
                assert res.json() == {
                    "reattached": 0,
                    "stopped_sessions": ["v2-detached-lost", "v2-lost"],
                }
            finally:
                app.state.session_manager = mgr
                assert client.portal is not None
                client.portal.call(engine.shutdown)
    finally:
        registry.close()


def test_status_handles_missing_short_slot_receipt_and_endpoint_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_bridge._installation_slot_binding import short_runtime_name
    from agent_bridge.install_paths import INSTALL_DIR_ENV

    # 1. Incomplete short slot (directory exists, ownership receipt missing)
    # must never turn a healthy /health response into `[FAIL]`.
    logical = "0.9.600.dev1+source.deadbeef1234"
    (tmp_path / "versions" / short_runtime_name(logical)).mkdir(parents=True)
    (tmp_path / "current-version").write_text(logical, encoding="utf-8")
    monkeypatch.setenv(INSTALL_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(agent_bridge, "__version__", logical)

    class _HealthyClient:
        _base = "http://127.0.0.1:54321"
        _forwarded_endpoint = None

        def health(self) -> dict[str, Any]:
            return {
                "service": "agent-bridge",
                "version": logical,
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": HTTP_PROTOCOL_MIN_SUPPORTED,
                "ready": True,
            }

    monkeypatch.setattr(m, "_get_client", lambda **_kw: _HealthyClient())
    m._cmd_status(_status_args())
    out = capsys.readouterr().out
    assert "[OK] agent-bridge is running -- agent-bridge (http://127.0.0.1:54321)" in out

    # 2. Explicit AGENT_BRIDGE_BASE_URL overrides a forwarded active.json route:
    # status uses client._forwarded_endpoint provenance (local restart) rather
    # than active.json presence, and refreshes _base if health() re-resolves.
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "config.yaml").write_text("port: 0\nbind: 127.0.0.1\n", encoding="utf-8")
    (cfg_dir / "auth.yaml").write_text("token: test-tok\n", encoding="utf-8")
    (cfg_dir / "active.json").write_text(
        json.dumps({"active": {"bind": "127.0.0.1", "port": 59999, "forwarded": True}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("AGENT_BRIDGE_BASE_URL", "http://127.0.0.1:54321")
    monkeypatch.setattr(agent_bridge, "__version__", "0.9.600.dev1")
    monkeypatch.setattr(m, "_ensure_daemon", lambda: True)

    local_client = BridgeClient.from_config()
    assert local_client._forwarded_endpoint is None
    local_client.health = lambda: {  # type: ignore[method-assign]
        "service": "agent-bridge",
        "version": "0.9.59-dev1",
        "protocol_version": 40,
        "min_protocol_version": 1,
        "ready": True,
    }
    monkeypatch.setattr(m, "_get_client", lambda **_kw: local_client)
    m._cmd_status(_status_args())
    local_out = capsys.readouterr().out
    assert "worktree-manager update" in local_out
    assert "agent-bridge service restart" not in local_out
    assert "host agent-bridge service" not in local_out

    # 3. If health() re-resolves to a forwarded endpoint, status prints the
    # refreshed URL and host-restart remediation.
    class _ReresolvingForwardClient:
        _base = "http://127.0.0.1:54320"
        _forwarded_endpoint: str | None = None

        def health(self) -> dict[str, Any]:
            self._base = "http://127.0.0.1:59999"
            self._forwarded_endpoint = "http://127.0.0.1:59999"
            return {
                "service": "agent-bridge",
                "version": "0.9.59-dev1",
                "protocol_version": 40,
                "min_protocol_version": 1,
                "ready": True,
            }

    monkeypatch.setattr(m, "_get_client", lambda **_kw: _ReresolvingForwardClient())
    m._cmd_status(_status_args())
    fwd_out = capsys.readouterr().out
    assert "(http://127.0.0.1:59999)" in fwd_out
    assert "host agent-bridge service" in fwd_out
    assert "agent-bridge service restart" not in fwd_out



