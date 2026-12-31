"""Tests for the zero-agent federation Hub ASGI server, WS/SSE ingress, fan-out, and RPC."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from pathlib import Path
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from agent_bridge.__main__ import build_parser
from agent_bridge.federation_config import (
    FederationHubConfig,
    build_federation_auth_headers,
)
from agent_bridge.federation_hub_app import create_hub_app
from agent_bridge.federation_wire import (
    FEDERATION_CAPABILITY,
    HelloFrame,
    LiveSessionEventFrame,
    PingFrame,
    RpcResponseFrame,
    SessionEventFrame,
    SnapshotFrame,
    StateDeltaFrame,
)


def _make_hub_config(**overrides: Any) -> FederationHubConfig:
    defaults: dict[str, Any] = {
        "hub_id": "hub-test",
        "caller_token": "caller-tok-123",
        "spoke_token": "spoke-shared-456",
        "spoke_tokens": {"spoke-a": "spoke-a-tok", "spoke-b": "spoke-b-tok"},
        "heartbeat_timeout_s": 30.0,
        "disconnect_evict_s": 60.0,
        "rpc_timeout_s": 5.0,
    }
    defaults.update(overrides)
    return FederationHubConfig(**defaults)


def test_hub_fails_closed_without_tokens() -> None:
    with pytest.raises(ValueError, match="caller_token"):
        create_hub_app(FederationHubConfig())


def test_hub_health_and_caller_auth_boundaries() -> None:
    app = create_hub_app(_make_hub_config())
    with TestClient(app) as client:
        # Unauthenticated liveness & full health
        live = client.get("/health?probe=liveness")
        assert live.status_code == 200
        assert live.json()["mode"] == "hub"

        health = client.get("/health")
        assert health.status_code == 200
        body = health.json()
        assert body["mode"] == "hub"
        assert body["capabilities"][FEDERATION_CAPABILITY] == 1
        assert body["federation"]["connected_spokes"] == 0

        # Missing or wrong caller token rejected on API routes
        assert client.get("/api/v1/agents").status_code == 401
        assert client.get(
            "/api/v1/agents", headers=build_federation_auth_headers("wrong-tok")
        ).status_code == 403
        # Spoke token cannot access caller routes
        assert client.get(
            "/api/v1/agents", headers=build_federation_auth_headers("spoke-a-tok")
        ).status_code == 403

        ok = client.get(
            "/api/v1/agents", headers=build_federation_auth_headers("caller-tok-123")
        )
        assert ok.status_code == 200
        assert ok.json()["agents"] == []


@pytest.mark.parametrize("removed", [None, "canary", "dashboard"])
def test_hub_named_caller_credentials_can_be_removed_independently(removed: str | None) -> None:
    callers = {"canary": "canary-example", "dashboard": "dashboard-example"}
    app = create_hub_app(
        _make_hub_config(
            caller_token=None,
            caller_tokens={name: value for name, value in callers.items() if name != removed},
        )
    )
    with TestClient(app) as client:
        for name, value in callers.items():
            response = client.get("/api/v1/agents", headers=build_federation_auth_headers(value))
            assert response.status_code == (403 if name == removed else 200)
        assert client.get(
            "/api/v1/agents", headers=build_federation_auth_headers("spoke-a-tok")
        ).status_code == 403


@pytest.mark.parametrize(
    ("tokens", "error"),
    [
        ({"dashboard": " caller-tok-123 "}, "caller credentials must be distinct"),
        ({"dashboard": "spoke-a-tok"}, "caller and spoke credentials must be distinct"),
        ({"dashboard": ""}, "requires non-empty names and tokens"),
    ],
)
def test_hub_rejects_ambiguous_named_caller_credentials(tokens: dict[str, str], error: str) -> None:
    with pytest.raises(ValueError, match=error):
        create_hub_app(_make_hub_config(caller_tokens=tokens))


@pytest.fixture
def credential_pipe(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[bytes], None]]:
    reader, writer = os.pipe()
    with os.fdopen(reader, encoding="utf-8") as stdin, os.fdopen(writer, "wb") as out:
        def inject(record: bytes) -> None:
            monkeypatch.setattr(sys, "stdin", stdin)
            out.write(record)
            out.close()

        yield inject


def test_hub_cli_admits_credentials_from_stdin_without_persisting_them(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    credential_pipe: Callable[[bytes], None],
) -> None:
    from agent_bridge import federation_hub_app

    argv = ["hub", "--credentials-stdin"]
    record = {
        "caller_tokens": {"operator": "operator-example", "dashboard": "dashboard-example"},
        "spoke_token": "spoke-example",
    }
    credential_pipe(json.dumps(record).encode() + b"\n")
    workdir = tmp_path / "hub-workdir"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    admitted: list[FederationHubConfig] = []

    def run(config: FederationHubConfig, *, log_level: str) -> None:
        admitted.append(config)

    monkeypatch.setattr(federation_hub_app, "run_hub_server", run)
    parsed = build_parser().parse_args(argv)
    parsed.func(parsed)
    assert not list(workdir.iterdir())
    output = capsys.readouterr()
    for token in ("operator-example", "dashboard-example", "spoke-example"):
        assert token not in " ".join(argv)
        reached_env = any(token in value for value in os.environ.values())
        assert not reached_env
        assert token not in output.out + output.err
    assert admitted[0].authorize_caller("dashboard-example")
    assert admitted[0].authorize_spoke("spoke-example")
    assert not admitted[0].authorize_caller("spoke-example")


@pytest.mark.parametrize(
    "record",
    [
        b'{"caller_tokens":{"dashboard":"private-example","dashboard":"duplicate"},"spoke_token":"spoke"}\n',
        b'{"caller_tokens":{"dashboard":"private-example"}}\n',
        b"x" * 257,
    ],
)
def test_hub_cli_invalid_stdin_never_starts_or_discloses_input(
    record: bytes,
    monkeypatch: pytest.MonkeyPatch,
    credential_pipe: Callable[[bytes], None],
) -> None:
    from agent_bridge import federation_hub_app, federation_hub_credentials

    def refused(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Hub started before credential admission")

    monkeypatch.setattr(federation_hub_credentials, "_MAX_CREDENTIAL_BYTES", 256)
    credential_pipe(record)
    monkeypatch.setattr(federation_hub_app, "run_hub_server", refused)
    parsed = build_parser().parse_args(["hub", "--credentials-stdin"])
    with pytest.raises(SystemExit, match="Hub credential stdin admission refused") as exc:
        parsed.func(parsed)
    assert "private-example" not in str(exc.value)


def test_hub_cli_refuses_credential_file_redirect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = tmp_path / "synthetic-credentials"
    fixture.write_text('{"caller_tokens":{"gui":"demo"},"spoke_token":"spoke"}\n')
    with fixture.open(encoding="utf-8") as file:
        monkeypatch.setattr(sys, "stdin", file)
        parsed = build_parser().parse_args(["hub", "--credentials-stdin"])
        with pytest.raises(SystemExit, match="Hub credential stdin admission refused"):
            parsed.func(parsed)


def test_hub_cli_stdin_mode_refuses_legacy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_HUB_CALLER_TOKEN", "old-example")
    parsed = build_parser().parse_args(["hub", "--credentials-stdin"])
    with pytest.raises(SystemExit, match="cannot be combined with legacy authentication"):
        parsed.func(parsed)


def test_spoke_ws_auth_and_impersonation_refusal() -> None:
    app = create_hub_app(_make_hub_config(spoke_token=None))
    with TestClient(app) as client:
        # Missing token closes with 4401
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect("/api/v1/federation/ws"):
                pass
        assert exc.value.code == 4401

        # Token for spoke-a cannot register as spoke-b
        with client.websocket_connect(
            "/api/v1/federation/ws",
            headers=build_federation_auth_headers("spoke-a-tok"),
        ) as ws:
            ws.send_text(
                HelloFrame(spoke_id="spoke-b", epoch="ep-1").model_dump_json()
            )
            with pytest.raises(WebSocketDisconnect) as exc2:
                ws.receive_text()
            assert exc2.value.code == 4403


def test_spoke_ws_snapshot_deltas_live_sse_two_writer_safety_and_shutdown() -> None:
    app = create_hub_app(_make_hub_config())
    caller_hdrs = build_federation_auth_headers("caller-tok-123")
    spoke_hdrs = build_federation_auth_headers("spoke-a-tok")

    with TestClient(app) as client:
        with client.websocket_connect("/api/v1/federation/ws", headers=spoke_hdrs) as ws:
            ws.send_text(
                HelloFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    machine="host-a",
                    environment="linux",
                ).model_dump_json()
            )
            ack = json.loads(ws.receive_text())
            assert ack["type"] == "hello_ack"
            assert ack["hub_id"] == "hub-test"

            ws.send_text(
                SnapshotFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    agents=[{"name": "host-a", "project": "demo", "spawnable": True}],
                    worktrees=[{"id": "wt-1", "agent_name": "host-a"}],
                    sessions=[{"session_id": "sess-1", "worktree_id": "wt-1", "status": "idle"}],
                    live_sessions=[
                        {
                            "session_id": "live-1",
                            "worktree_id": "wt-live",
                            "machine": "host-a",
                            "status": "live",
                            "updated_at": 100.0,
                        }
                    ],
                ).model_dump_json()
            )

            # Ping/pong heartbeat confirms snapshot was processed in order
            ws.send_text(PingFrame(spoke_id="spoke-a").model_dump_json())
            pong = json.loads(ws.receive_text())
            assert pong["type"] == "pong"

            # Verify cached reads
            spokes = client.get("/api/v1/federation/spokes", headers=caller_hdrs).json()
            assert spokes["summary"]["connected_spokes"] == 1
            assert spokes["spokes"][0]["spoke_id"] == "spoke-a"

            live_list = client.get(
                "/api/v1/live-sessions?worktree_id=wt-live", headers=caller_hdrs
            ).json()
            assert len(live_list["live_sessions"]) == 1
            assert live_list["live_sessions"][0]["session_id"] == "live-1"

            resolved = client.get(
                "/api/v1/live-sessions/resolve?handle=wt-live", headers=caller_hdrs
            ).json()
            assert resolved["session_id"] == "live-1"

            # Two-writer safety: permission answers targeting represented sessions refused (409)
            # on both canonical singular /permission and plural /permissions routes.
            for perm_path in (
                "/api/v1/live-sessions/live-1/permission",
                "/api/v1/live-sessions/live-1/permission/",
                "/api/v1/live-sessions/live-1/permissions",
                "/api/v1/sessions/live-1/permission",
                "/api/v1/sessions/live-1/permission/",
                "/api/v1/sessions/live-1/permissions",
            ):
                refused = client.post(
                    perm_path,
                    headers=caller_hdrs,
                    json={"request_id": "r1", "approved": True},
                )
                assert refused.status_code == 409
                assert refused.json()["detail"]["reason"] == "represented_permission_readonly"

            # Push a represented permission event (must strip requestId) + immediate session_ended
            ws.send_text(
                LiveSessionEventFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    session_id="live-1",
                    worktree_id="wt-live",
                    seq=1,
                    event="permission_request",
                    data={"requestId": "secret-req", "tool": "bash"},
                ).model_dump_json()
            )
            ws.send_text(
                LiveSessionEventFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    session_id="live-1",
                    worktree_id="wt-live",
                    seq=2,
                    event="session_ended",
                    data={"reason": "cli_exit", "source": "mux_wrapper"},
                ).model_dump_json()
            )
            ws.send_text(PingFrame(spoke_id="spoke-a").model_dump_json())
            assert json.loads(ws.receive_text())["type"] == "pong"

            # Caller SSE stream replays sanitized permission_request + closes cleanly on session_ended
            with client.stream(
                "GET", "/api/v1/live-sessions/live-1/events", headers=caller_hdrs
            ) as stream_resp:
                assert stream_resp.status_code == 200
                text = "".join(stream_resp.iter_text())
            assert "event: permission_request" in text
            assert "secret-req" not in text
            assert '"read_only":true' in text
            assert "event: session_ended" in text

            # Immediate shutdown removed live-1 from active live-sessions list
            after_end = client.get("/api/v1/live-sessions", headers=caller_hdrs).json()
            assert after_end["live_sessions"] == []

            # State delta upsert/remove works
            ws.send_text(
                StateDeltaFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    kind="worktree",
                    action="upsert",
                    key="wt-2",
                    item={"id": "wt-2", "agent_name": "host-a"},
                ).model_dump_json()
            )
            ws.send_text(PingFrame(spoke_id="spoke-a").model_dump_json())
            assert json.loads(ws.receive_text())["type"] == "pong"
            wts_payload = client.get("/api/v1/worktrees", headers=caller_hdrs).json()
            assert "groups" in wts_payload
            assert {w["id"] for w in wts_payload["groups"]["host-a"]} == {"wt-1", "wt-2"}
            assert {w["id"] for w in wts_payload["worktrees"]} == {"wt-1", "wt-2"}


def test_interactive_rpc_routing_over_spoke_ws_and_disconnect_503() -> None:
    app = create_hub_app(_make_hub_config(rpc_timeout_s=2.0))
    caller_hdrs = build_federation_auth_headers("caller-tok-123")
    spoke_hdrs = build_federation_auth_headers("spoke-a-tok")

    with TestClient(app) as client:
        with client.websocket_connect("/api/v1/federation/ws", headers=spoke_hdrs) as ws:
            ws.send_text(HelloFrame(spoke_id="spoke-a", epoch="ep-1").model_dump_json())
            assert json.loads(ws.receive_text())["type"] == "hello_ack"
            ws.send_text(
                SnapshotFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    agents=[{"name": "host-a"}],
                    sessions=[{"session_id": "sess-1", "worktree_id": "wt-1", "status": "idle"}],
                    live_sessions=[
                        {"session_id": "live-1", "worktree_id": "wt-live", "status": "live"}
                    ],
                    worktrees=[{"id": "wt-1", "agent_name": "host-a"}],
                ).model_dump_json()
            )
            ws.send_text(PingFrame(spoke_id="spoke-a").model_dump_json())
            assert json.loads(ws.receive_text())["type"] == "pong"

            received_rpcs: list[dict[str, Any]] = []

            def _caller_ops(results: list[tuple[int, Any]]) -> None:
                r1 = client.post(
                    "/api/v1/sessions",
                    headers=caller_hdrs,
                    json={"agent": "spoke-a:host-a", "name": "new-session"},
                )
                results.append((r1.status_code, r1.json()))

                r2 = client.post(
                    "/api/v1/sessions/sess-1/turns",
                    headers=caller_hdrs,
                    json={"prompt": "hello"},
                )
                results.append((r2.status_code, r2.json()))

                r3 = client.post(
                    "/api/v1/live-sessions/live-1/messages",
                    headers=caller_hdrs,
                    json={"content": "steer"},
                )
                results.append((r3.status_code, r3.json()))

                r4 = client.post(
                    "/api/v1/worktrees/wt-1/resume",
                    headers=caller_hdrs,
                    json={},
                )
                results.append((r4.status_code, r4.json()))

            results: list[tuple[int, Any]] = []
            t = threading.Thread(target=_caller_ops, args=(results,))
            t.start()

            for _ in range(4):
                req = json.loads(ws.receive_text())
                assert req["type"] == "rpc_request"
                received_rpcs.append(req)
                ws.send_text(
                    RpcResponseFrame(
                        rpc_id=req["rpc_id"],
                        status_code=200,
                        body={"handled_path": req["path"], "body": req["body"]},
                    ).model_dump_json()
                )
            t.join(timeout=5.0)
            assert len(results) == 4
            assert results[0] == (
                200,
                {"handled_path": "/api/v1/sessions", "body": {"agent": "host-a", "name": "new-session"}},
            )
            assert results[1][0] == 200 and results[1][1]["handled_path"] == "/api/v1/sessions/sess-1/turns"
            assert results[2][0] == 200 and results[2][1]["handled_path"] == "/api/v1/live-sessions/live-1/messages"
            assert results[3][0] == 200 and results[3][1]["handled_path"] == "/api/v1/worktrees/wt-1/resume"

        # After WS closes, spoke is disconnected -> RPC returns 503 spoke_disconnected
        disconnected_resp = client.post(
            "/api/v1/sessions/sess-1/turns",
            headers=caller_hdrs,
            json={"prompt": "after-disconnect"},
        )
        assert disconnected_resp.status_code == 503
        assert disconnected_resp.json()["detail"]["reason"] == "spoke_disconnected"


def test_http_sse_fallback_ingress_and_fleet_ws_stream() -> None:
    app = create_hub_app(_make_hub_config())
    caller_hdrs = build_federation_auth_headers("caller-tok-123")
    spoke_hdrs = build_federation_auth_headers("spoke-b-tok")

    with TestClient(app) as client:
        # Unregistered epoch rejected on commands SSE
        bad_cmd = client.get(
            "/api/v1/federation/spokes/spoke-b/commands?epoch=ep-missing",
            headers=spoke_hdrs,
        )
        assert bad_cmd.status_code == 409

        # Register via HTTP hello + snapshot + events
        hello_resp = client.post(
            "/api/v1/federation/spokes/spoke-b/hello",
            headers=spoke_hdrs,
            json=HelloFrame(spoke_id="spoke-b", epoch="ep-b1", machine="host-b").model_dump(),
        )
        assert hello_resp.status_code == 200
        assert hello_resp.json()["hub_id"] == "hub-test"

        snap_resp = client.post(
            "/api/v1/federation/spokes/spoke-b/snapshot",
            headers=spoke_hdrs,
            json=SnapshotFrame(
                spoke_id="spoke-b",
                epoch="ep-b1",
                sessions=[{"session_id": "sb-1", "status": "running"}],
            ).model_dump(),
        )
        assert snap_resp.status_code == 200

        ev_resp = client.post(
            "/api/v1/federation/spokes/spoke-b/events",
            headers=spoke_hdrs,
            json=[
                SessionEventFrame(
                    spoke_id="spoke-b",
                    epoch="ep-b1",
                    session_id="sb-1",
                    seq=1,
                    event="agent_message",
                    data={"content": "via-http-fallback"},
                ).model_dump()
            ],
        )
        assert ev_resp.status_code == 200
        assert ev_resp.json()["ingested"] == 1

        # Caller fleet WS stream receives the ingested session_event
        with client.websocket_connect(
            "/api/v1/federation/stream?spoke_id=spoke-b&session_id=sb-1",
            headers=caller_hdrs,
        ) as caller_ws:
            msg = json.loads(caller_ws.receive_text())
            assert msg["event"] == "session_event"
            assert msg["data"]["session_id"] == "sb-1"
            assert msg["data"]["data"]["content"] == "via-http-fallback"


def test_hub_cli_parser_and_dockerfile_present() -> None:
    parser = build_parser()
    args = parser.parse_args(
        ["hub", "--host", "127.0.0.1", "--port", "9299", "--hub-id", "hub-cli"]
    )
    assert args.command == "hub"
    assert args.host == "127.0.0.1"
    assert args.port == 9299
    assert args.hub_id == "hub-cli"

    dockerfile = Path(__file__).resolve().parent.parent / "Dockerfile.hub"
    assert dockerfile.is_file()
    text = dockerfile.read_text(encoding="utf-8")
    assert 'ENTRYPOINT ["agent-bridge", "hub"]' in text
    assert "USER 10001:10001" in text
    assert "uv sync --no-dev --no-editable" in text
    assert 'HOME="/tmp"' in text
    assert "COPILOT_EXTENSIONS_DAEMON_REGISTRY" in text


@pytest.mark.asyncio
async def test_rpc_timeout_bounds_stuck_sender() -> None:
    import asyncio

    from agent_bridge.federation_hub_rpc import FederationRpcRouter, FederationRpcTimeoutError

    rpc = FederationRpcRouter(default_timeout_s=0.1)

    async def _never_finishes(_frame: dict[str, Any]) -> None:
        await asyncio.sleep(30.0)

    rpc.register_connection("spoke-stuck", "ep-1", _never_finishes)
    with pytest.raises(FederationRpcTimeoutError):
        await rpc.dispatch_rpc("spoke-stuck", "POST", "/api/v1/sessions/s1/turns", timeout_s=0.05)
    assert rpc.has_active_connection("spoke-stuck") is False


def test_http_hello_invalidates_prior_epoch_rpc_and_paging_translates_before_cursor() -> None:
    app = create_hub_app(_make_hub_config(rpc_timeout_s=2.0))
    caller_hdrs = build_federation_auth_headers("caller-tok-123")
    spoke_hdrs = build_federation_auth_headers("spoke-a-tok")

    with TestClient(app) as client:
        with client.websocket_connect("/api/v1/federation/ws", headers=spoke_hdrs) as ws:
            ws.send_text(HelloFrame(spoke_id="spoke-a", epoch="ep-1").model_dump_json())
            assert json.loads(ws.receive_text())["type"] == "hello_ack"
            ws.send_text(
                SnapshotFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    sessions=[{"session_id": "sess-1", "status": "idle", "continuity_id": "log-1"}],
                ).model_dump_json()
            )
            # Ingest spoke seq 101 and 102 (assigned hub SSE IDs 1 and 2)
            ws.send_text(
                SessionEventFrame(
                    spoke_id="spoke-a", epoch="ep-1", session_id="sess-1", seq=101, event="agent_message", data={"content": "a"}
                ).model_dump_json()
            )
            ws.send_text(
                SessionEventFrame(
                    spoke_id="spoke-a", epoch="ep-1", session_id="sess-1", seq=102, event="agent_message", data={"content": "b"}
                ).model_dump_json()
            )
            ws.send_text(PingFrame(spoke_id="spoke-a").model_dump_json())
            assert json.loads(ws.receive_text())["type"] == "pong"

            # Verify canonical /permission forwarding + hub->spoke before=2 -> before=102 translation
            results: list[tuple[int, Any]] = []

            def _run_calls() -> None:
                r_perm = client.post(
                    "/api/v1/sessions/sess-1/permission",
                    headers=caller_hdrs,
                    json={"request_id": "req-9", "option_id": "allow"},
                )
                results.append((r_perm.status_code, r_perm.json()))
                r_page = client.get(
                    "/api/v1/sessions/sess-1/events?before=102&limit=10",
                    headers=caller_hdrs,
                )
                results.append((r_page.status_code, r_page.json()))

            t = threading.Thread(target=_run_calls)
            t.start()
            for _ in range(2):
                req = json.loads(ws.receive_text())
                ws.send_text(
                    RpcResponseFrame(
                        rpc_id=req["rpc_id"],
                        status_code=200,
                        body={"path": req["path"], "query": req["query"]},
                    ).model_dump_json()
                )
            t.join(timeout=5.0)
            assert results[0] == (200, {"path": "/api/v1/sessions/sess-1/permission", "query": {}})
            assert results[1] == (
                200,
                {"path": "/api/v1/sessions/sess-1/events", "query": {"before": 102, "limit": 10}},
            )

            # Stale continuity_id on initial SSE stream attachment emits cursor_invalidated
            with client.stream(
                "GET",
                "/api/v1/sessions/sess-1/events?after=100&continuity_id=log-old",
                headers=caller_hdrs,
            ) as stale_stream:
                assert stale_stream.status_code == 200
                assert stale_stream.headers.get("x-agent-bridge-continuity") == "log-1"
                stale_text = "".join(stale_stream.iter_text())
            assert "event: bridge_control" in stale_text
            assert "cursor_invalidated" in stale_text

            # HTTP hello under ep-2 invalidates ep-1's WS RPC connection immediately
            hello2 = client.post(
                "/api/v1/federation/spokes/spoke-a/hello",
                headers=spoke_hdrs,
                json=HelloFrame(spoke_id="spoke-a", epoch="ep-2").model_dump(),
            )
            assert hello2.status_code == 200
            snap2 = client.post(
                "/api/v1/federation/spokes/spoke-a/snapshot",
                headers=spoke_hdrs,
                json=SnapshotFrame(
                    spoke_id="spoke-a",
                    epoch="ep-2",
                    sessions=[{"session_id": "sess-2", "status": "idle"}],
                ).model_dump(),
            )
            assert snap2.status_code == 200
            # No ep-2 command link attached yet -> RPC returns 503 (never routes to old ep-1 WS!)
            after_ep2 = client.post(
                "/api/v1/sessions/sess-2/turns",
                headers=caller_hdrs,
                json={"prompt": "test"},
            )
            assert after_ep2.status_code == 503
            assert after_ep2.json()["detail"]["reason"] == "spoke_disconnected"


def test_fast_read_cli_parsers_avoid_importing_hub_server_modules(tmp_path: Path) -> None:
    """Fast-read status/version parsers must not eagerly import federation hub or FastAPI."""
    import os
    import subprocess
    import sys

    cfg_dir = tmp_path / "bridge-cfg"
    cfg_dir.mkdir()
    (cfg_dir / "config.yaml").write_text("port: 9280\nbind: 127.0.0.1\n", encoding="utf-8")
    (cfg_dir / "auth.yaml").write_text("token: test-tok\n", encoding="utf-8")

    probe = (
        "import json, sys\n"
        "import agent_bridge.__main__ as m\n"
        "for verb in ('status', 'version'):\n"
        "    parser = m._build_fast_read_parser(verb)\n"
        "    parser.parse_args([verb])\n"
        "forbidden = [\n"
        "    mod for mod in (\n"
        "        'fastapi', 'starlette', 'uvicorn', 'pydantic',\n"
        "        'agent_bridge.federation_hub_app',\n"
        "        'agent_bridge.federation_hub_routes',\n"
        "        'agent_bridge.federation_hub_ingress',\n"
        "        'agent_bridge.federation_store',\n"
        "    ) if mod in sys.modules\n"
        "]\n"
        "print(json.dumps({'forbidden': forbidden}))\n"
    )
    env = {
        **os.environ,
        "AGENT_BRIDGE_CONFIG_DIR": str(cfg_dir),
        "AGENT_BRIDGE_NO_ROUTING_TABLE": "1",
    }
    completed = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", probe],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert json.loads(completed.stdout)["forbidden"] == []


def test_ws_rpc_send_timeout_closes_transport_and_recovers_on_reconnect() -> None:
    """A WS send timeout closes that exact socket so the spoke reconnects and RPC recovers."""
    app = create_hub_app(_make_hub_config(rpc_timeout_s=0.15))
    caller_hdrs = build_federation_auth_headers("caller-tok-123")
    spoke_hdrs = build_federation_auth_headers("spoke-a-tok")

    with TestClient(app) as client:
        with client.websocket_connect("/api/v1/federation/ws", headers=spoke_hdrs) as ws1:
            ws1.send_text(HelloFrame(spoke_id="spoke-a", epoch="ep-1").model_dump_json())
            assert json.loads(ws1.receive_text())["type"] == "hello_ack"
            ws1.send_text(
                SnapshotFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    sessions=[{"session_id": "sess-1", "status": "idle"}],
                ).model_dump_json()
            )
            ws1.send_text(PingFrame(spoke_id="spoke-a").model_dump_json())
            assert json.loads(ws1.receive_text())["type"] == "pong"

            # Simulate a wedged/backpressured WS send on the active connection.
            conn = app.state.hub_rpc._connections["spoke-a"]

            async def _stalled_send(_payload: dict[str, Any]) -> None:
                await asyncio.sleep(60.0)

            conn.send_frame = _stalled_send

            timed_out = client.post(
                "/api/v1/sessions/sess-1/turns",
                headers=caller_hdrs,
                json={"prompt": "stalled"},
            )
            assert timed_out.status_code == 504

            # The hub must actively close the timed-out WS rather than leaving it open.
            with pytest.raises(WebSocketDisconnect):
                ws1.receive_text()

        # Reconnect over WS and verify interactive RPC recovers cleanly.
        with client.websocket_connect("/api/v1/federation/ws", headers=spoke_hdrs) as ws2:
            ws2.send_text(HelloFrame(spoke_id="spoke-a", epoch="ep-2").model_dump_json())
            assert json.loads(ws2.receive_text())["type"] == "hello_ack"
            ws2.send_text(
                SnapshotFrame(
                    spoke_id="spoke-a",
                    epoch="ep-2",
                    sessions=[{"session_id": "sess-1", "status": "idle"}],
                ).model_dump_json()
            )
            ws2.send_text(PingFrame(spoke_id="spoke-a").model_dump_json())
            assert json.loads(ws2.receive_text())["type"] == "pong"

            holder: dict[str, Any] = {}

            def _call() -> None:
                r = client.post(
                    "/api/v1/sessions/sess-1/turns",
                    headers=caller_hdrs,
                    json={"prompt": "recovered"},
                )
                holder["status"] = r.status_code
                holder["body"] = r.json()

            t = threading.Thread(target=_call)
            t.start()
            req = json.loads(ws2.receive_text())
            ws2.send_text(
                RpcResponseFrame(
                    rpc_id=req["rpc_id"],
                    status_code=200,
                    body={"turn": "ok"},
                ).model_dump_json()
            )
            t.join(timeout=5.0)
            assert holder == {"status": 200, "body": {"turn": "ok"}}


def test_http_heartbeat_sse_envelope_gap_detection_and_same_epoch_replace() -> None:
    """Cover HTTP fallback heartbeat, GET /permission 405, continuity_id paging, replay_gap, and same-epoch replace."""
    app = create_hub_app(_make_hub_config(max_events_per_session=2))
    caller_hdrs = build_federation_auth_headers("caller-tok-123")
    spoke_hdrs = build_federation_auth_headers("spoke-a-tok")

    with TestClient(app) as client:
        # HTTP fallback hello + heartbeat
        assert (
            client.post(
                "/api/v1/federation/spokes/spoke-a/hello",
                headers=spoke_hdrs,
                json=HelloFrame(spoke_id="spoke-a", epoch="ep-1").model_dump(),
            ).status_code
            == 200
        )
        hb_ok = client.post(
            "/api/v1/federation/spokes/spoke-a/heartbeat",
            headers=spoke_hdrs,
            json={"epoch": "ep-1"},
        )
        assert hb_ok.status_code == 200
        assert hb_ok.json()["type"] == "pong"
        assert (
            client.post(
                "/api/v1/federation/spokes/spoke-a/heartbeat",
                headers=spoke_hdrs,
                json={"epoch": "ep-stale"},
            ).status_code
            == 409
        )

        # Connect over WS for session events + RPC checks
        with client.websocket_connect("/api/v1/federation/ws", headers=spoke_hdrs) as ws:
            ws.send_text(HelloFrame(spoke_id="spoke-a", epoch="ep-1").model_dump_json())
            assert json.loads(ws.receive_text())["type"] == "hello_ack"
            ws.send_text(
                SnapshotFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    sessions=[{"session_id": "sess-1", "status": "idle", "continuity_id": "log-1"}],
                ).model_dump_json()
            )
            for seq in (101, 102, 103):
                ws.send_text(
                    SessionEventFrame(
                        spoke_id="spoke-a",
                        epoch="ep-1",
                        session_id="sess-1",
                        seq=seq,
                        event="agent_message",
                        data={"content": f"m-{seq}"},
                    ).model_dump_json()
                )
            ws.send_text(PingFrame(spoke_id="spoke-a").model_dump_json())
            assert json.loads(ws.receive_text())["type"] == "pong"

            # GET /permission is rejected with 405 (never turned into a POST mutation)
            assert (
                client.get("/api/v1/sessions/sess-1/permission", headers=caller_hdrs).status_code
                == 405
            )

            # Cache only holds 102..103 (max_events_per_session=2), so after=100 signals replay_gap
            with client.stream(
                "GET",
                "/api/v1/sessions/sess-1/events?after=100",
                headers=caller_hdrs,
            ) as gap_stream:
                assert gap_stream.status_code == 200
                gap_text = "".join(gap_stream.iter_text())
            assert "event: bridge_control" in gap_text
            assert '"code":"replay_gap"' in gap_text

            # Backward pagination forwards continuity_id verbatim to spoke
            page_res: dict[str, Any] = {}

            def _fetch_page() -> None:
                r = client.get(
                    "/api/v1/sessions/sess-1/events?before=103&limit=5&continuity_id=log-1",
                    headers=caller_hdrs,
                )
                page_res["status"] = r.status_code
                page_res["body"] = r.json()

            t = threading.Thread(target=_fetch_page)
            t.start()
            req = json.loads(ws.receive_text())
            ws.send_text(
                RpcResponseFrame(
                    rpc_id=req["rpc_id"], status_code=200, body={"query": req["query"]}
                ).model_dump_json()
            )
            t.join(timeout=5.0)
            assert page_res == {
                "status": 200,
                "body": {"query": {"before": 103, "limit": 5, "continuity_id": "log-1"}},
            }

            # Same-epoch WS replacement settles in-flight RPCs instead of timing out
            rpc_res: dict[str, Any] = {}

            def _in_flight_call() -> None:
                r = client.post(
                    "/api/v1/sessions/sess-1/turns",
                    headers=caller_hdrs,
                    json={"prompt": "in-flight"},
                )
                rpc_res["status"] = r.status_code

            t2 = threading.Thread(target=_in_flight_call)
            t2.start()
            _pending_req = json.loads(ws.receive_text())
            with client.websocket_connect("/api/v1/federation/ws", headers=spoke_hdrs) as ws_rep:
                ws_rep.send_text(HelloFrame(spoke_id="spoke-a", epoch="ep-1").model_dump_json())
                assert json.loads(ws_rep.receive_text())["type"] == "hello_ack"
                t2.join(timeout=5.0)
                assert rpc_res["status"] == 503

                # Controlled stream enforces transient args, invalidation, cursor_mismatch, and head_id
                assert (
                    client.get(
                        "/api/v1/sessions/sess-1/events?caller_id=nf&controlled=true&transient=true",
                        headers=caller_hdrs,
                    ).status_code
                    == 422
                )
                ctrl_results: list[tuple[int, Any]] = []

                def _run_controlled_checks() -> None:
                    r1 = client.get(
                        "/api/v1/sessions/sess-1/events?caller_id=nf&controlled=true&after=102",
                        headers=caller_hdrs,
                    )
                    ctrl_results.append((r1.status_code, r1.json()))
                    r2 = client.get(
                        "/api/v1/sessions/sess-1/events?caller_id=nf&controlled=true&after=103",
                        headers=caller_hdrs,
                    )
                    ctrl_results.append((r2.status_code, r2.json()))

                t3 = threading.Thread(target=_run_controlled_checks)
                t3.start()
                req1 = json.loads(ws_rep.receive_text())
                ws_rep.send_text(
                    RpcResponseFrame(
                        rpc_id=req1["rpc_id"],
                        status_code=200,
                        body={
                            "last_acked_id": 100,
                            "head_id": 103,
                            "continuity_id": "log-1",
                            "cursor_registered": True,
                            "invalidation": {"reason": "rebuilt"},
                        },
                    ).model_dump_json()
                )
                req2 = json.loads(ws_rep.receive_text())
                ws_rep.send_text(
                    RpcResponseFrame(
                        rpc_id=req2["rpc_id"],
                        status_code=200,
                        body={
                            "last_acked_id": 101,
                            "head_id": 103,
                            "continuity_id": "log-1",
                            "cursor_registered": True,
                            "invalidation": None,
                        },
                    ).model_dump_json()
                )
                t3.join(timeout=5.0)
                assert ctrl_results[0][0] == 409
                assert ctrl_results[0][1]["detail"]["code"] == "cursor_invalidated"
                assert ctrl_results[1][0] == 409
                assert ctrl_results[1][1]["detail"]["code"] == "cursor_mismatch"


def test_keyed_creation_repeated_query_worktree_ref_and_filtered_fleet_session_events() -> None:
    """Cover workspace-creations, repeated query params, /sessions/<wt>/result, and worktree-filtered fleet streams."""
    app = create_hub_app(_make_hub_config())
    caller_hdrs = build_federation_auth_headers("caller-tok-123")
    spoke_hdrs = build_federation_auth_headers("spoke-a-tok")

    with TestClient(app) as client:
        with client.websocket_connect("/api/v1/federation/ws", headers=spoke_hdrs) as ws:
            ws.send_text(HelloFrame(spoke_id="spoke-a", epoch="ep-1").model_dump_json())
            assert json.loads(ws.receive_text())["type"] == "hello_ack"
            ws.send_text(
                SnapshotFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    agents=[{"name": "alpha", "project": "p1"}],
                    worktrees=[{"id": "wt-9", "agent": "alpha", "path": "/repo/wt-9"}],
                    # Ordinary SessionInfo without synthetic continuity_id
                    sessions=[{"session_id": "sess-9", "worktree_id": "wt-9", "status": "idle"}],
                ).model_dump_json()
            )
            ws.send_text(
                SessionEventFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    session_id="sess-9",
                    seq=1,
                    event="agent_message",
                    data={"content": "hello"},
                ).model_dump_json()
            )
            ws.send_text(PingFrame(spoke_id="spoke-a").model_dump_json())
            assert json.loads(ws.receive_text())["type"] == "pong"

            # Worktree-filtered fleet WS receives managed session_event carrying worktree_id=wt-9
            with client.websocket_connect(
                "/api/v1/federation/stream?worktree_id=wt-9", headers=caller_hdrs
            ) as fleet_ws:
                msg = json.loads(fleet_ws.receive_text())
                assert msg["event"] == "session_event"
                assert msg["data"]["session_id"] == "sess-9"
                assert msg["data"]["worktree_id"] == "wt-9"

            # Keyed workspace-creations, repeated query params on attention, and /sessions/<wt>/result fallback
            rpc_out: list[tuple[int, Any]] = []

            def _run_rpcs() -> None:
                r1 = client.post(
                    "/api/v1/sessions/workspace-creations",
                    headers=caller_hdrs,
                    json={"agent": "alpha", "creation_key": "k-1"},
                )
                rpc_out.append((r1.status_code, r1.json()))
                r2 = client.get(
                    "/api/v1/sessions/wt-9/attention?reason=permission&reason=turn_end",
                    headers=caller_hdrs,
                )
                rpc_out.append((r2.status_code, r2.json()))
                r3 = client.get(
                    "/api/v1/sessions/wt-9/result",
                    headers=caller_hdrs,
                )
                rpc_out.append((r3.status_code, r3.json()))

            t = threading.Thread(target=_run_rpcs)
            t.start()
            for _ in range(3):
                req = json.loads(ws.receive_text())
                ws.send_text(
                    RpcResponseFrame(
                        rpc_id=req["rpc_id"],
                        status_code=200,
                        body={"path": req["path"], "query": req["query"]},
                    ).model_dump_json()
                )
            t.join(timeout=5.0)
            assert rpc_out[0] == (200, {"path": "/api/v1/sessions/workspace-creations", "query": {}})
            assert rpc_out[1] == (
                200,
                {
                    "path": "/api/v1/sessions/wt-9/attention",
                    "query": {"reason": ["permission", "turn_end"]},
                },
            )
            assert rpc_out[2] == (200, {"path": "/api/v1/sessions/wt-9/result", "query": {}})


def test_fleet_sse_and_ws_validate_hub_epoch_and_evicted_history() -> None:
    """Fleet SSE and WS emit bridge_control reconciliation notices on stale hub_epoch, ahead cursor, or cache eviction."""
    app = create_hub_app(_make_hub_config(max_fleet_events=2))
    caller_hdrs = build_federation_auth_headers("caller-tok-123")
    spoke_hdrs = build_federation_auth_headers("spoke-a-tok")

    with TestClient(app) as client:
        with client.websocket_connect("/api/v1/federation/ws", headers=spoke_hdrs) as ws:
            ws.send_text(HelloFrame(spoke_id="spoke-a", epoch="ep-1").model_dump_json())
            assert json.loads(ws.receive_text())["type"] == "hello_ack"
            for i in range(1, 5):
                ws.send_text(
                    StateDeltaFrame(
                        spoke_id="spoke-a",
                        epoch="ep-1",
                        kind="agent",
                        action="upsert",
                        key=f"a-{i}",
                        item={"name": f"a-{i}"},
                    ).model_dump_json()
                )
            ws.send_text(PingFrame(spoke_id="spoke-a").model_dump_json())
            assert json.loads(ws.receive_text())["type"] == "pong"

            # Stale hub_epoch on fleet SSE -> cursor_invalidated
            with client.stream(
                "GET", "/api/v1/federation/events?hub_epoch=old-hub", headers=caller_hdrs
            ) as s1:
                assert s1.status_code == 200
                t1 = "".join(s1.iter_text())
            assert '"code":"cursor_invalidated"' in t1

            # Evicted cursor (after=1 when max_fleet_events=2 retained only 4..5) -> replay_gap
            with client.stream(
                "GET", "/api/v1/federation/events?after=1", headers=caller_hdrs
            ) as s2:
                assert s2.status_code == 200
                t2 = "".join(s2.iter_text())
            assert '"code":"replay_gap"' in t2

            # Ahead-of-head cursor on fleet WS -> cursor_invalidated
            with client.websocket_connect(
                "/api/v1/federation/stream?after=999", headers=caller_hdrs
            ) as fws1:
                msg = json.loads(fws1.receive_text())
                assert msg["event"] == "bridge_control"
                assert msg["data"]["code"] == "cursor_invalidated"

            # Evicted cursor on fleet WS -> replay_gap
            with client.websocket_connect(
                "/api/v1/federation/stream?after=1", headers=caller_hdrs
            ) as fws2:
                msg = json.loads(fws2.receive_text())
                assert msg["event"] == "bridge_control"
                assert msg["data"]["code"] == "replay_gap"
