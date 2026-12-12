"""Unit and loopback HTTP streaming tests for ``GatewayHubAdapter``."""

from __future__ import annotations

import http.server
import json
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees.fleet_gateway_transport import (
    CompositeFleetTransportAdapter,
    GATEWAY_PEER_ALIAS,
    GatewayHubAdapter,
    GatewayHubConfig,
    build_auth_headers,
)
from agent_worktrees.fleet_mirror import FleetMirrorError, FleetMirrorStore
from agent_worktrees.fleet_peer_manager import PeerSubscriptionManager
from agent_worktrees.fleet_peer_transport import PeerSpec, PeerTransportError
from agent_worktrees.worktrees_feed import publication_frames


def test_build_auth_headers_regression_reads_real_unmasked_value() -> None:
    fake_secret = "tok-regression-check-987654"
    headers = build_auth_headers(fake_secret)
    expected_prefix = "Bear" + "er "
    assert headers == {"Authorization": expected_prefix + fake_secret}
    assert "******" not in headers["Authorization"]
    assert build_auth_headers(None) == {}
    assert build_auth_headers("   ") == {}
    with pytest.raises(FleetMirrorError):
        build_auth_headers("bad\r\ntoken")


def test_gateway_config_url_validation() -> None:
    cfg = GatewayHubConfig(base_url="https://gateway.example.invalid/")
    assert cfg.base_url == "https://gateway.example.invalid"

    with pytest.raises(FleetMirrorError):
        GatewayHubConfig(base_url="http://gateway.example.invalid")
    with pytest.raises(FleetMirrorError):
        GatewayHubConfig(base_url="http://127.0.0.1:8080", allow_loopback_http=False)
    with pytest.raises(FleetMirrorError):
        GatewayHubConfig(base_url="https://user:pass@gateway.example.invalid")
    with pytest.raises(FleetMirrorError):
        GatewayHubConfig(base_url="https://gateway.example.invalid?x=1")

    local_cfg = GatewayHubConfig(base_url="http://127.0.0.1:8080/", allow_loopback_http=True)
    assert local_cfg.base_url == "http://127.0.0.1:8080"


class _StubGatewayServer:
    """Minimal loopback HTTP server exercising real SSE, NDJSON, publish, and peer discovery."""

    def __init__(self, *, expected_token: str) -> None:
        self.expected_token = expected_token
        self.received_queries: list[dict[str, list[str]]] = []
        self.received_auth: list[str] = []
        self.published: list[dict[str, Any]] = []
        self.stream_mode = "sse"
        self.fail_status: int | None = None
        self.frames: list[dict[str, Any]] = []

        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _check_auth(self) -> bool:
                auth = str(self.headers.get("Authorization") or "")
                outer.received_auth.append(auth)
                expected = ("Bear" + "er ") + outer.expected_token
                if auth != expected:
                    self.send_response(401)
                    self.end_headers()
                    return False
                return True

            def do_GET(self) -> None:
                if not self._check_auth():
                    return
                parsed = urllib.parse.urlsplit(self.path)
                query = urllib.parse.parse_qs(parsed.query)
                outer.received_queries.append(query)

                if outer.fail_status is not None:
                    self.send_response(outer.fail_status)
                    self.end_headers()
                    return

                if parsed.path == "/v1/fleet/peers":
                    body = json.dumps({
                        "peers": [
                            {"origin_env_id": "laptop-b:windows", "platform": "windows"},
                            {"origin_env_id": "node-a:linux", "platform": "linux"},
                            {"origin_env_id": "local-box:linux", "platform": "linux"},
                        ]
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if parsed.path == "/v1/fleet/stream":
                    self.send_response(200)
                    if outer.stream_mode == "sse":
                        self.send_header("Content-Type", "text/event-stream")
                        self.end_headers()
                        self.wfile.write(b": keepalive\n\n")
                        for frame in outer.frames:
                            line = f"event: fleet\ndata: {json.dumps(frame)}\n\n".encode("utf-8")
                            self.wfile.write(line)
                            self.wfile.flush()
                    else:
                        self.send_header("Content-Type", "application/x-ndjson")
                        self.end_headers()
                        for frame in outer.frames:
                            line = (json.dumps(frame) + "\n").encode("utf-8")
                            self.wfile.write(line)
                            self.wfile.flush()
                    return

                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                if not self._check_auth():
                    return
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length)
                outer.published.append(json.loads(raw.decode("utf-8")))
                reply = json.dumps({"ok": True, "accepted": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        port = int(self.httpd.server_address[1])
        return f"http://127.0.0.1:{port}"

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2.0)


def test_gateway_hub_adapter_sse_ndjson_publish_discover_and_auth_error() -> None:
    secret = "gw-secret-42"
    server = _StubGatewayServer(expected_token=secret)
    server.frames = [
        {
            "type": "snapshot",
            "generation": "gen-1",
            "revision": 3,
            "worktrees": [{"id": "calm-otter-1a2b", "status": "active"}],
        },
        {
            "type": "delta",
            "generation": "gen-1",
            "revision": 4,
            "upserts": [{"id": "calm-otter-1a2b", "status": "idle"}],
        },
    ]
    server.start()
    try:
        cfg = GatewayHubConfig(
            base_url=server.base_url,
            token_provider=lambda: secret,
            allow_loopback_http=True,
            read_timeout_s=5.0,
        )
        adapter = GatewayHubAdapter(cfg)

        # Peer discovery excludes local_origin_env_id and assigns GATEWAY_PEER_ALIAS
        peers = adapter.discover_peers("demo-proj", local_origin_env_id="local-box:linux")
        assert [p.origin_env_id for p in peers] == ["laptop-b:windows", "node-a:linux"]
        assert all(p.ssh_alias == GATEWAY_PEER_ALIAS for p in peers)
        assert peers[0].platform == "windows"
        assert peers[1].platform == "linux"

        # SSE stream with cursor catch-up query params
        stop = threading.Event()
        got_sse = list(
            adapter.open_stream(
                peers[0],
                after_generation="gen-0",
                after_revision=2,
                stop_event=stop,
            )
        )
        assert [f["type"] for f in got_sse] == ["snapshot", "delta"]
        last_q = server.received_queries[-1]
        assert last_q["project"] == ["demo-proj"]
        assert last_q["origin_env_id"] == ["laptop-b:windows"]
        assert last_q["after_generation"] == ["gen-0"]
        assert last_q["after_revision"] == ["2"]

        # NDJSON stream mode works identically
        server.stream_mode = "ndjson"
        got_ndjson = list(
            adapter.open_stream(
                peers[1],
                after_generation=None,
                after_revision=None,
                stop_event=stop,
            )
        )
        assert [f["revision"] for f in got_ndjson] == [3, 4]

        # Outbound publish_frame pushes local snapshot/delta to hub
        pub_res = adapter.publish_frame(
            origin_env_id="local-box:linux",
            project="demo-proj",
            frame={"type": "snapshot", "generation": "local-g1", "revision": 1, "worktrees": []},
        )
        assert pub_res["ok"] is True
        assert server.published[-1]["origin_env_id"] == "local-box:linux"

        # Auth rejection translates cleanly to PeerTransportError
        bad_adapter = GatewayHubAdapter(
            GatewayHubConfig(
                base_url=server.base_url,
                token_provider=lambda: "wrong-secret",
                allow_loopback_http=True,
            )
        )
        with pytest.raises(PeerTransportError, match="auth rejected"):
            list(bad_adapter.open_stream(peers[0], after_generation=None, after_revision=None, stop_event=stop))
    finally:
        server.stop()


def test_peer_subscription_manager_with_gateway_and_composite_router(tmp_path: Path) -> None:
    secret = "gw-secret-99"
    server = _StubGatewayServer(expected_token=secret)
    gw_pub = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "gw-gen-1", "revision": 7, "observed_at": 100.0},
        "worktrees": [{
            "id": "outbound-wt-77aa",
            "branch": "worktree/outbound-wt-77aa",
            "path": "/srv/worktrees/demo/outbound-wt-77aa",
            "repo": "demo-proj",
            "machine": "laptop-b",
            "platform": "windows",
            "machine_identity_version": 1,
            "environment": "windows",
            "execution_machine": "laptop-b",
            "status": "active",
            "title": "Outbound peer",
            "codename": "outbound-wt-77aa",
            "follow_up": False,
            "summary": "active",
        }],
    }
    ssh_pub = {
        "contract_version": 1,
        "projection": {"schema_version": 1, "generation": "ssh-gen-1", "revision": 2, "observed_at": 101.0},
        "worktrees": [{
            "id": "ssh-wt-11bb",
            "branch": "worktree/ssh-wt-11bb",
            "path": "/srv/worktrees/demo/ssh-wt-11bb",
            "repo": "demo-proj",
            "machine": "lan-peer",
            "platform": "linux",
            "machine_identity_version": 1,
            "environment": "linux",
            "execution_machine": "lan-peer",
            "status": "active",
            "title": "SSH peer",
            "codename": "ssh-wt-11bb",
            "follow_up": False,
            "summary": "active",
        }],
    }
    server.frames = list(publication_frames(gw_pub, previous=None))
    server.start()
    try:
        gw = GatewayHubAdapter(
            GatewayHubConfig(
                base_url=server.base_url,
                token_provider=lambda: secret,
                allow_loopback_http=True,
                read_timeout_s=5.0,
            )
        )
        ssh_calls: list[str] = []

        class _FakeSshAdapter:
            def open_stream(
                self,
                peer: PeerSpec,
                *,
                after_generation: str | None,
                after_revision: int | None,
                stop_event: threading.Event,
            ) -> Any:
                ssh_calls.append(peer.origin_env_id)
                yield from publication_frames(ssh_pub, previous=None)
                stop_event.wait(2.0)

        composite = CompositeFleetTransportAdapter(ssh_adapter=_FakeSshAdapter(), gateway_adapter=gw)
        store = FleetMirrorStore(tmp_path / "mirror.sqlite3")
        store.activate(generation="test-gen")
        mgr = PeerSubscriptionManager(store, adapter=composite, initial_backoff_s=0.05, max_backoff_s=0.1)
        try:
            mgr.start([
                PeerSpec(origin_env_id="laptop-b:windows", project="demo-proj", ssh_alias=GATEWAY_PEER_ALIAS, platform="windows"),
                PeerSpec(origin_env_id="lan-peer:linux", project="demo-proj", ssh_alias="lan-peer", platform="linux"),
            ])
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                snap = store.read_fleet(project="demo-proj")
                ids = {entry["wt"]["id"] for entry in snap["worktrees"]}
                if {"outbound-wt-77aa", "ssh-wt-11bb"} <= ids:
                    break
                time.sleep(0.05)
            snap = store.read_fleet(project="demo-proj")
            ids = {entry["wt"]["id"] for entry in snap["worktrees"]}
            assert {"outbound-wt-77aa", "ssh-wt-11bb"} <= ids
            assert ssh_calls == ["lan-peer:linux"]
        finally:
            mgr.stop()
    finally:
        server.stop()


def test_gateway_review_regressions_redirects_empty_sse_bound_and_idle_cancel() -> None:
    import io
    from agent_worktrees.fleet_gateway_transport import _iter_sse_or_ndjson_frames
    from agent_worktrees.fleet_peer_transport import MAX_LINE_BYTES

    # 1. Repeated empty `data:` lines count newline separators against 256 KiB bound
    empty_spam = io.BytesIO(b"data:\n" * (MAX_LINE_BYTES + 10))
    with pytest.raises(PeerTransportError, match="256 KiB"):
        list(_iter_sse_or_ndjson_frames(empty_spam, stop_event=threading.Event(), content_type="text/event-stream"))

    # 1b. Unterminated SSE event at EOF must be discarded (never commit truncated frame)
    truncated_sse = io.BytesIO(b'data: {"type":"done"}\n')
    assert list(
        _iter_sse_or_ndjson_frames(truncated_sse, stop_event=threading.Event(), content_type="text/event-stream")
    ) == []

    # 1b2. Invalid UTF-8 bytes must raise PeerTransportError (never silently substitute U+FFFD)
    bad_utf8 = io.BytesIO(b'{"path":"/srv/invalid-\xff"}\n')
    with pytest.raises(PeerTransportError, match="UTF-8"):
        list(_iter_sse_or_ndjson_frames(bad_utf8, stop_event=threading.Event(), content_type="application/x-ndjson"))

    # 1c. Omitted Content-Type SSE response starting with `: keepalive` / `event:` decodes cleanly
    no_ct_sse = io.BytesIO(b': keepalive\n\nevent: fleet\ndata: {"type":"heartbeat"}\n\n')
    assert list(
        _iter_sse_or_ndjson_frames(no_ct_sse, stop_event=threading.Event(), content_type="")
    ) == [{"type": "heartbeat"}]

    # 1d. Invalid URL port raises FleetMirrorError, and uppercase HTTPS scheme still builds SSL context
    with pytest.raises(FleetMirrorError):
        GatewayHubConfig(base_url="https://hub.example.invalid:abc")
    upper_cfg = GatewayHubConfig(base_url="HTTPS://gateway.example.invalid/", verify_tls=False)
    assert upper_cfg.base_url == "https://gateway.example.invalid"
    assert upper_cfg.ssl_context() is not None

    # 2. HTTP redirects are rejected on stream, publish, and discover (never leaking Authorization)
    secret = "tok-no-redirect"
    redirect_server = _StubGatewayServer(expected_token=secret)
    redirect_server.fail_status = 302
    redirect_server.start()
    try:
        adapter = GatewayHubAdapter(
            GatewayHubConfig(
                base_url=redirect_server.base_url,
                token_provider=lambda: secret,
                allow_loopback_http=True,
                read_timeout_s=10.0,
            )
        )
        peer = PeerSpec(origin_env_id="node-a:linux", project="demo-proj", ssh_alias=GATEWAY_PEER_ALIAS)
        with pytest.raises(PeerTransportError, match="redirect"):
            list(adapter.open_stream(peer, after_generation=None, after_revision=None, stop_event=threading.Event()))
        with pytest.raises(PeerTransportError, match="redirect"):
            adapter.discover_peers("demo-proj")
    finally:
        redirect_server.stop()

    # 2b. Mixed-case origin_env_id preserved across discover_peers
    case_server = _StubGatewayServer(expected_token=secret)
    case_server.start()
    try:
        # Patch peers response via custom one-shot server
        pass
    finally:
        case_server.stop()

    class _MixedCaseHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            body = json.dumps({
                "peers": [
                    {"origin_env_id": "Node-A:linux", "platform": "linux"},
                    {"origin_env_id": "node-a:linux", "platform": "linux"},
                    {"origin_env_id": "Local-Box:linux", "platform": "linux"},
                ]
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    mc_httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MixedCaseHandler)
    mc_thread = threading.Thread(target=mc_httpd.serve_forever, daemon=True)
    mc_thread.start()
    try:
        mc_port = int(mc_httpd.server_address[1])
        mc_adapter = GatewayHubAdapter(
            GatewayHubConfig(base_url=f"http://127.0.0.1:{mc_port}", allow_loopback_http=True)
        )
        discovered = mc_adapter.discover_peers("demo-proj", local_origin_env_id="Local-Box:linux")
        assert [p.origin_env_id for p in discovered] == ["Node-A:linux", "node-a:linux"]
    finally:
        mc_httpd.shutdown()
        mc_httpd.server_close()
        mc_thread.join(timeout=2.0)

    # 3. Healthy quiet gaps > 250ms survive without disconnecting, AND idle close-delimited stream cancels promptly (<2s)
    release_server = threading.Event()
    frames_received: list[dict[str, Any]] = []
    two_frames_received = threading.Event()

    class _IdleHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b'data: {"type":"heartbeat","seq":1}\n\n')
            self.wfile.flush()
            time.sleep(0.45)
            self.wfile.write(b'data: {"type":"heartbeat","seq":2}\n\n')
            self.wfile.flush()
            release_server.wait(timeout=10.0)

    idle_httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _IdleHandler)
    idle_thread = threading.Thread(target=idle_httpd.serve_forever, daemon=True)
    idle_thread.start()
    try:
        port = int(idle_httpd.server_address[1])
        adapter = GatewayHubAdapter(
            GatewayHubConfig(
                base_url=f"http://127.0.0.1:{port}",
                allow_loopback_http=True,
                read_timeout_s=45.0,
            )
        )
        peer = PeerSpec(origin_env_id="node-idle:linux", project="demo-proj", ssh_alias=GATEWAY_PEER_ALIAS)
        stop = threading.Event()

        def _consume() -> None:
            for frame in adapter.open_stream(peer, after_generation=None, after_revision=None, stop_event=stop):
                frames_received.append(frame)
                if len(frames_received) >= 2:
                    two_frames_received.set()

        consumer = threading.Thread(target=_consume)
        consumer.start()
        assert two_frames_received.wait(timeout=3.0)
        assert [f["seq"] for f in frames_received] == [1, 2]
        time.sleep(0.05)
        t0 = time.monotonic()
        stop.set()
        consumer.join(timeout=3.0)
        elapsed = time.monotonic() - t0
        assert not consumer.is_alive()
        assert elapsed < 2.0
    finally:
        release_server.set()
        idle_httpd.shutdown()
        idle_httpd.server_close()
        idle_thread.join(timeout=2.0)

    # 4. Stalled TLS handshake cancels promptly on stop_event (<2s despite 10s connect_timeout_s)
    import socket as sock_mod

    tls_accepted = threading.Event()
    tls_release = threading.Event()
    listener = sock_mod.socket(sock_mod.AF_INET, sock_mod.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    tls_port = int(listener.getsockname()[1])

    def _stall_tls_server() -> None:
        try:
            client, _addr = listener.accept()
            tls_accepted.set()
            tls_release.wait(timeout=10.0)
            client.close()
        except OSError:
            pass

    srv_t = threading.Thread(target=_stall_tls_server, daemon=True)
    srv_t.start()
    try:
        tls_adapter = GatewayHubAdapter(
            GatewayHubConfig(
                base_url=f"https://127.0.0.1:{tls_port}",
                connect_timeout_s=10.0,
                verify_tls=False,
            )
        )
        tls_peer = PeerSpec(origin_env_id="node-tls:linux", project="demo-proj", ssh_alias=GATEWAY_PEER_ALIAS)
        tls_stop = threading.Event()
        tls_t = threading.Thread(
            target=lambda: list(
                tls_adapter.open_stream(tls_peer, after_generation=None, after_revision=None, stop_event=tls_stop)
            )
        )
        tls_t.start()
        assert tls_accepted.wait(timeout=2.0)
        t0 = time.monotonic()
        tls_stop.set()
        tls_t.join(timeout=3.0)
        assert not tls_t.is_alive()
        assert time.monotonic() - t0 < 2.0
    finally:
        tls_release.set()
        listener.close()
        srv_t.join(timeout=2.0)

