"""Unit tests for federation configuration, wire frames, two-writer safety, and hub store."""

from __future__ import annotations

import sys
from pathlib import Path
import pytest
from pydantic import ValidationError

from agent_bridge.config import load_config
from agent_bridge.federation_config import (
    FederationHubConfig,
    FederationSpokeConfig,
    build_federation_auth_headers,
    extract_federation_token,
)
from agent_bridge.federation_store import AmbiguousTargetError, FederationHubStore
from agent_bridge.federation_wire import (
    HelloFrame,
    LiveSessionEventFrame,
    PingFrame,
    RpcRequestFrame,
    RpcResponseFrame,
    SessionEventFrame,
    SnapshotFrame,
    StateDeltaFrame,
    parse_wire_frame,
    parse_wire_frame_json,
    sanitize_represented_event,
)
from agent_bridge.models import ServiceConfig


class TestFederationConfig:
    def test_unset_federation_has_zero_impact(self) -> None:
        cfg = ServiceConfig()
        assert cfg.federated_endpoint is None
        assert cfg.federation is None
        assert cfg.hub is None

    def test_federated_endpoint_shorthand_normalizes_into_federation(self) -> None:
        cfg = ServiceConfig(federated_endpoint="https://gateway.example.com/agent-bridge-hub/")
        assert cfg.federated_endpoint is None
        assert cfg.federation is not None
        assert cfg.federation.is_active is True
        assert cfg.federation.http_base_url() == "https://gateway.example.com/agent-bridge-hub"
        assert (
            cfg.federation.ws_url()
            == "wss://gateway.example.com/agent-bridge-hub/api/v1/federation/ws"
        )
        # Round-trip dump keeps only federation.endpoint so editing a single source wins
        dumped = cfg.model_dump()
        assert dumped["federated_endpoint"] is None
        assert dumped["federation"]["endpoint"] == "https://gateway.example.com/agent-bridge-hub"
        # Conflicting shorthand and nested endpoint fail closed
        with pytest.raises(ValidationError, match="Conflicting"):
            ServiceConfig(
                federated_endpoint="https://hub-b.example.com",
                federation=FederationSpokeConfig(endpoint="https://hub-a.example.com"),
            )

    def test_ws_url_derivation_preserves_scheme_and_avoids_double_suffix(self) -> None:
        http_cfg = FederationSpokeConfig(endpoint="http://192.0.2.10:9285")
        assert http_cfg.ws_url() == "ws://192.0.2.10:9285/api/v1/federation/ws"
        assert http_cfg.http_base_url() == "http://192.0.2.10:9285"

        ws_cfg = FederationSpokeConfig(endpoint="wss://hub.example.com/prefix/api/v1/federation/ws")
        assert ws_cfg.ws_url() == "wss://hub.example.com/prefix/api/v1/federation/ws"
        assert ws_cfg.http_base_url() == "https://hub.example.com/prefix"

    def test_invalid_endpoint_and_backoff_fail_validation(self) -> None:
        with pytest.raises(ValidationError):
            FederationSpokeConfig(endpoint="ftp://hub.example.com")
        with pytest.raises(ValidationError):
            FederationSpokeConfig(endpoint="https://")
        with pytest.raises(ValidationError):
            FederationSpokeConfig(
                endpoint="https://hub.example.com",
                reconnect_min_s=10.0,
                reconnect_max_s=5.0,
            )
        with pytest.raises(ValidationError):
            FederationSpokeConfig(endpoint="https://hub.example.com:99999")
        with pytest.raises(ValidationError):
            FederationSpokeConfig(endpoint="https://hub.example.com:0")
        with pytest.raises(ValidationError):
            FederationSpokeConfig(endpoint="https://hub.example.com:notaport")
        with pytest.raises(ValidationError):
            ServiceConfig(
                federated_endpoint="ftp://bad.example.com",
                federation=FederationSpokeConfig(token_env="HUB_TOKEN"),
            )

    def test_load_config_fails_closed_on_invalid_federation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("agent_bridge.config.config_dir", lambda: tmp_path)
        (tmp_path / "config.yaml").write_text(
            "federated_endpoint: ftp://bad.example.com\n", encoding="utf-8"
        )
        with pytest.raises(ValueError, match="Invalid federation configuration"):
            load_config()

    def test_token_resolution_priority_command_env_inline(self) -> None:
        cmd = [sys.executable, "-c", "print('cmd-secret-value')"]
        cfg = FederationSpokeConfig(
            endpoint="https://hub.example.com",
            token_command=cmd,
            token_env="TEST_FED_TOKEN",
            token="inline-secret",
        )
        assert cfg.resolve_token(env={"TEST_FED_TOKEN": "env-secret"}) == "cmd-secret-value"

        env_cfg = FederationSpokeConfig(
            endpoint="https://hub.example.com",
            token_env="TEST_FED_TOKEN",
            token="inline-secret",
        )
        assert env_cfg.resolve_token(env={"TEST_FED_TOKEN": "env-secret"}) == "env-secret"
        assert env_cfg.resolve_token(env={}) == "inline-secret"

    def test_auth_header_roundtrip_unmangled(self) -> None:
        fake_secret = "Tok-Regression-Check-987654"
        headers = build_federation_auth_headers(fake_secret)
        assert "Authorization" in headers
        assert headers["Authorization"].endswith(fake_secret)
        assert "*" not in headers["Authorization"]
        assert extract_federation_token(headers["Authorization"]) == fake_secret
        assert extract_federation_token("bear" + "er " + fake_secret) == fake_secret
        assert extract_federation_token("BEAR" + "ER " + fake_secret) == fake_secret
        assert extract_federation_token("") == ""

    def test_hub_config_fail_closed_and_authorization(self) -> None:
        empty = FederationHubConfig()
        with pytest.raises(ValueError, match="caller_token"):
            empty.validate_auth_ready()

        missing_spoke = FederationHubConfig(caller_token="caller-1")
        with pytest.raises(ValueError, match="spoke_token"):
            missing_spoke.validate_auth_ready()

        hub = FederationHubConfig(
            caller_token="caller-secret",
            spoke_token="shared-spoke-secret",
            spoke_tokens={"spoke-a": "per-spoke-a"},
        )
        hub.validate_auth_ready()
        assert hub.authorize_caller("caller-secret") is True
        assert hub.authorize_caller("wrong") is False
        assert hub.authorize_spoke("per-spoke-a", spoke_id="spoke-a") is True
        assert hub.authorize_spoke("shared-spoke-secret", spoke_id="spoke-b") is True
        assert hub.authorize_spoke("per-spoke-a", spoke_id="spoke-b") is False
        assert hub.authorize_spoke("wrong", spoke_id="spoke-a") is False

    def test_hub_config_from_env(self) -> None:
        hub = FederationHubConfig.from_env(
            env={
                "AGENT_BRIDGE_HUB_HOST": "127.0.0.1",
                "AGENT_BRIDGE_HUB_PORT": "9299",
                "AGENT_BRIDGE_HUB_ID": "hub-edge",
                "AGENT_BRIDGE_HUB_CALLER_TOKEN": "c-tok",
                "AGENT_BRIDGE_HUB_SPOKE_TOKEN": "s-tok",
                "AGENT_BRIDGE_HUB_HEARTBEAT_TIMEOUT_S": "30",
            }
        )
        assert hub.host == "127.0.0.1"
        assert hub.port == 9299
        assert hub.hub_id == "hub-edge"
        assert hub.heartbeat_timeout_s == 30.0
        hub.validate_auth_ready()


class TestFederationWireAndTwoWriterSafety:
    def test_permission_request_strips_all_correlation_ids(self) -> None:
        raw = {
            "tool": "bash",
            "requestId": "req-1",
            "request_id": "req-2",
            "correlation_id": "corr-3",
            "nested": {"requestId": "nested-req", "keep": "ok"},
            "items": [{"request_id": "list-req", "label": "a"}],
        }
        cleaned = sanitize_represented_event("permission_request", raw)
        assert "requestId" not in cleaned
        assert "request_id" not in cleaned
        assert "correlation_id" not in cleaned
        assert "requestId" not in cleaned["nested"]
        assert cleaned["nested"]["keep"] == "ok"
        assert "request_id" not in cleaned["items"][0]
        assert cleaned["read_only"] is True

    def test_live_session_event_frame_auto_sanitizes_permissions(self) -> None:
        frame = LiveSessionEventFrame(
            spoke_id="spoke-a",
            epoch="ep-1",
            session_id="live-1",
            worktree_id="wt-1",
            seq=1,
            event="permission_request",
            data={"requestId": "forbidden", "title": "Approve tool"},
        )
        assert "requestId" not in frame.data
        assert frame.data["read_only"] is True
        assert frame.data["title"] == "Approve tool"

    def test_wire_frame_roundtrip_parsing(self) -> None:
        frames = [
            HelloFrame(spoke_id="s1", epoch="e1", machine="host-a", environment="linux"),
            PingFrame(spoke_id="s1", ts=100.0),
            RpcRequestFrame(rpc_id="r1", method="POST", path="/api/v1/sessions/s1/turns", body={"prompt": "hi"}),
            RpcResponseFrame(rpc_id="r1", status_code=200, body={"ok": True}),
        ]
        for frame in frames:
            raw_json = frame.model_dump_json()
            parsed = parse_wire_frame_json(raw_json)
            assert parsed == frame
            assert parse_wire_frame(frame.model_dump()) == frame


class TestFederationHubStore:
    def test_registration_snapshot_deltas_and_queries(self) -> None:
        store = FederationHubStore(hub_id="hub-test", heartbeat_timeout_s=30.0, disconnect_evict_s=60.0)
        ack = store.register_spoke(
            HelloFrame(spoke_id="spoke-a", epoch="ep-1", machine="host-a", environment="linux"),
            now=1000.0,
        )
        assert ack.hub_id == "hub-test"
        assert ack.known_cursors == {}
        assert ack.live_cursors == {}

        store.apply_snapshot(
            SnapshotFrame(
                spoke_id="spoke-a",
                epoch="ep-1",
                agents=[{"name": "host-a", "project": "demo", "spawnable": True}],
                worktrees=[{"id": "wt-1", "agent_name": "host-a", "branch": "worktree/wt-1"}],
                sessions=[{"session_id": "sess-1", "acp_session_id": "acp-1", "worktree_id": "wt-1", "status": "idle"}],
                live_sessions=[
                    {
                        "session_id": "live-1",
                        "worktree_id": "wt-2",
                        "machine": "host-a",
                        "status": "live",
                        "updated_at": 1005.0,
                    }
                ],
            ),
            now=1005.0,
        )

        agents = store.list_agents(project="demo")
        assert len(agents) == 1
        assert agents[0]["spoke_id"] == "spoke-a"
        assert agents[0]["stale"] is False

        assert store.resolve_spoke_for_agent("host-a") == "spoke-a"
        assert store.resolve_spoke_for_worktree("wt-1") == "spoke-a"
        assert store.resolve_spoke_for_session("sess-1") == "spoke-a"
        assert store.resolve_spoke_for_session("acp-1") == "spoke-a"
        assert store.resolve_spoke_for_live_session("live-1") == "spoke-a"
        assert store.resolve_spoke_for_live_session("wt-2") == "spoke-a"
        assert store.is_represented_live_session("live-1") is True
        assert store.is_represented_live_session("sess-1") is False

        resolved = store.resolve_live_session("wt-2")
        assert resolved is not None
        assert resolved["session_id"] == "live-1"

        # Apply an upsert + remove delta
        store.apply_delta(
            StateDeltaFrame(
                spoke_id="spoke-a",
                epoch="ep-1",
                kind="live_session",
                action="upsert",
                key="live-2",
                item={"session_id": "live-2", "worktree_id": "wt-3", "status": "live", "updated_at": 1010.0},
            ),
            now=1010.0,
        )
        assert len(store.list_live_sessions()) == 2

        store.apply_delta(
            StateDeltaFrame(
                spoke_id="spoke-a",
                epoch="ep-1",
                kind="live_session",
                action="remove",
                key="live-2",
            ),
            now=1011.0,
        )
        assert len(store.list_live_sessions()) == 1

    def test_event_dedup_cursor_resync_and_live_shutdown(self) -> None:
        store = FederationHubStore(hub_id="hub-test")
        store.register_spoke(HelloFrame(spoke_id="spoke-a", epoch="ep-1"), now=100.0)
        store.apply_snapshot(
            SnapshotFrame(
                spoke_id="spoke-a",
                epoch="ep-1",
                sessions=[{"session_id": "sess-1", "status": "idle"}],
                live_sessions=[{"session_id": "live-1", "worktree_id": "wt-1", "status": "live"}],
                cursors={"sess-1": 10},
                live_cursors={"live-1": 10},
            ),
            now=100.0,
        )

        # Snapshot watermarks alone must NOT advance hello_ack replay cursors
        ack_pre = store.register_spoke(HelloFrame(spoke_id="spoke-a", epoch="ep-1"), now=100.5)
        assert ack_pre.known_cursors == {}
        assert ack_pre.live_cursors == {}

        # Ingest managed session event and verify dedup on replay
        ev1 = store.ingest_session_event(
            SessionEventFrame(
                spoke_id="spoke-a",
                epoch="ep-1",
                session_id="sess-1",
                seq=1,
                event="agent_message",
                data={"content": "hello"},
            ),
            now=101.0,
        )
        assert ev1 is not None
        dup = store.ingest_session_event(
            SessionEventFrame(
                spoke_id="spoke-a",
                epoch="ep-1",
                session_id="sess-1",
                seq=1,
                event="agent_message",
                data={"content": "hello"},
            ),
            now=102.0,
        )
        assert dup is None

        # Ingest represented live permission event -- verify requestId stripped
        live_ev = store.ingest_live_event(
            LiveSessionEventFrame(
                spoke_id="spoke-a",
                epoch="ep-1",
                session_id="live-1",
                worktree_id="wt-1",
                seq=1,
                event="permission_request",
                data={"requestId": "must-strip", "tool": "shell"},
            ),
            now=103.0,
        )
        assert live_ev is not None
        assert "requestId" not in live_ev.data
        assert live_ev.data["read_only"] is True

        # Reconnect with same epoch returns only ingested cursors
        ack_same = store.register_spoke(HelloFrame(spoke_id="spoke-a", epoch="ep-1"), now=105.0)
        assert ack_same.known_cursors == {"sess-1": 1}
        assert ack_same.live_cursors == {"live-1": 1}

        # Immediate session_ended removes the live session from active cache
        end_ev = store.ingest_live_event(
            LiveSessionEventFrame(
                spoke_id="spoke-a",
                epoch="ep-1",
                session_id="live-1",
                worktree_id="wt-1",
                seq=2,
                event="session_ended",
                data={"reason": "cli_exit", "source": "mux_wrapper"},
            ),
            now=106.0,
        )
        assert end_ev is not None
        assert store.list_live_sessions() == []

        # Reconnect with new epoch resets cursors AND retained logs cleanly
        ack_new = store.register_spoke(HelloFrame(spoke_id="spoke-a", epoch="ep-2"), now=110.0)
        assert ack_new.known_cursors == {}
        assert ack_new.live_cursors == {}
        assert store.get_session_event_log("sess-1", spoke_id="spoke-a") is None
        assert store.get_live_event_log("live-1", spoke_id="spoke-a") is None

    def test_liveness_state_machine_stale_recover_disconnect_evict(self) -> None:
        store = FederationHubStore(heartbeat_timeout_s=30.0, disconnect_evict_s=60.0)
        store.register_spoke(HelloFrame(spoke_id="spoke-a", epoch="ep-1"), now=1000.0)
        store.apply_snapshot(
            SnapshotFrame(
                spoke_id="spoke-a",
                epoch="ep-1",
                agents=[{"name": "host-a"}],
            ),
            now=1000.0,
        )
        assert store.summary_counts()["connected_spokes"] == 1

        # Silent past heartbeat_timeout_s -> stale, cache retained with stale=True
        res = store.reap_liveness(now=1040.0)
        assert res == {"staled": 1, "evicted": 0}
        assert store.summary_counts()["stale_spokes"] == 1
        agents = store.list_agents()
        assert len(agents) == 1
        assert agents[0]["stale"] is True
        assert agents[0]["spoke_status"] == "stale"

        # Heartbeat heals stale -> connected
        assert store.record_heartbeat("spoke-a", now=1045.0) is True
        assert store.summary_counts()["connected_spokes"] == 1

        # Disconnect + eviction after disconnect_evict_s
        assert store.mark_disconnected("spoke-a", epoch="wrong-epoch", now=1050.0) is False
        assert store.mark_disconnected("spoke-a", epoch="ep-1", now=1050.0) is True
        assert store.summary_counts()["disconnected_spokes"] == 1
        assert len(store.list_agents()) == 1  # retained until eviction window expires

        res_evict = store.reap_liveness(now=1120.0)
        assert res_evict == {"staled": 0, "evicted": 1}
        assert store.list_spokes() == []
        assert store.list_agents() == []

    def test_stale_epoch_frames_rejected_and_timestamps_preserved(self) -> None:
        store = FederationHubStore(hub_id="hub-test")
        # Unregistered spoke frames are rejected
        assert (
            store.apply_snapshot(
                SnapshotFrame(spoke_id="spoke-a", epoch="ep-1", agents=[{"name": "a"}]),
                now=100.0,
            )
            is False
        )
        store.register_spoke(HelloFrame(spoke_id="spoke-a", epoch="ep-1"), now=100.0)
        assert (
            store.apply_snapshot(
                SnapshotFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    sessions=[{"session_id": "s1", "status": "idle"}],
                    live_sessions=[{"session_id": "l1", "worktree_id": "w1", "status": "live"}],
                ),
                now=101.0,
            )
            is True
        )

        # Spoke restarts with ep-2
        store.register_spoke(HelloFrame(spoke_id="spoke-a", epoch="ep-2"), now=110.0)
        assert (
            store.apply_snapshot(
                SnapshotFrame(
                    spoke_id="spoke-a",
                    epoch="ep-2",
                    sessions=[{"session_id": "s2", "status": "idle"}],
                ),
                now=111.0,
            )
            is True
        )

        # Delayed ep-1 frames must be rejected without mutating state, cursors, or logs
        assert (
            store.apply_snapshot(
                SnapshotFrame(spoke_id="spoke-a", epoch="ep-1", sessions=[]),
                now=112.0,
            )
            is False
        )
        assert (
            store.apply_delta(
                StateDeltaFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    kind="session",
                    action="remove",
                    key="s2",
                ),
                now=112.0,
            )
            is False
        )
        assert (
            store.ingest_session_event(
                SessionEventFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    session_id="s2",
                    seq=99,
                    event="agent_message",
                    data={"content": "stale"},
                    timestamp=50.0,
                ),
                now=112.0,
            )
            is None
        )
        assert (
            store.ingest_live_event(
                LiveSessionEventFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    session_id="l1",
                    seq=99,
                    event="user_message",
                    data={"content": "stale"},
                    timestamp=50.0,
                ),
                now=112.0,
            )
            is None
        )
        assert len(store.list_sessions()) == 1
        assert store.list_sessions()[0]["session_id"] == "s2"

        # Active epoch preserves source timestamp on both session and live events
        sess_ev = store.ingest_session_event(
            SessionEventFrame(
                spoke_id="spoke-a",
                epoch="ep-2",
                session_id="s2",
                seq=1,
                event="agent_message",
                data={"content": "fresh"},
                timestamp=1234.5,
            ),
            now=2000.0,
        )
        assert sess_ev is not None
        assert sess_ev.timestamp == 1234.5

        live_ev = store.ingest_live_event(
            LiveSessionEventFrame(
                spoke_id="spoke-a",
                epoch="ep-2",
                session_id="l2",
                worktree_id="w2",
                seq=1,
                event="user_message",
                data={"content": "fresh"},
                timestamp=1235.25,
            ),
            now=2000.0,
        )
        assert live_ev is not None
        assert live_ev.timestamp == 1235.25

    def test_retired_event_logs_bounded_and_spoke_eviction_releases_logs(self) -> None:
        store = FederationHubStore(
            heartbeat_timeout_s=30.0, disconnect_evict_s=60.0, max_retired_logs=2
        )
        store.register_spoke(HelloFrame(spoke_id="spoke-a", epoch="ep-1"), now=100.0)
        for i in range(1, 5):
            sid = f"s-{i}"
            lid = f"l-{i}"
            store.apply_delta(
                StateDeltaFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    kind="session",
                    action="upsert",
                    key=sid,
                    item={"session_id": sid, "status": "idle"},
                ),
                now=100.0 + i,
            )
            store.ingest_session_event(
                SessionEventFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    session_id=sid,
                    seq=1,
                    event="agent_message",
                    data={"content": sid},
                ),
                now=100.0 + i,
            )
            store.apply_delta(
                StateDeltaFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    kind="session",
                    action="remove",
                    key=sid,
                ),
                now=110.0 + i,
            )
            store.ingest_live_event(
                LiveSessionEventFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    session_id=lid,
                    seq=1,
                    event="session_ended",
                    data={"reason": "exit"},
                ),
                now=110.0 + i,
            )

        # Only the 2 most-recently retired logs remain for each kind
        assert store.get_session_event_log("s-1") is None
        assert store.get_session_event_log("s-2") is None
        assert store.get_session_event_log("s-3") is not None
        assert store.get_session_event_log("s-4") is not None
        assert store.get_live_event_log("l-1") is None
        assert store.get_live_event_log("l-2") is None
        assert store.get_live_event_log("l-3") is not None
        assert store.get_live_event_log("l-4") is not None

        # Spoke disconnect + eviction drops all remaining logs for that spoke
        store.mark_disconnected("spoke-a", epoch="ep-1", now=200.0)
        store.reap_liveness(now=300.0)
        assert store.get_session_event_log("s-3") is None
        assert store.get_session_event_log("s-4") is None
        assert store.get_live_event_log("l-3") is None
        assert store.get_live_event_log("l-4") is None

    def test_retired_watermark_dedup_and_cursor_pruning(self) -> None:
        store = FederationHubStore(max_retired_logs=0)
        store.register_spoke(HelloFrame(spoke_id="spoke-a", epoch="ep-1"), now=100.0)
        # Catch-up event for absent session stays retired (evicted immediately when max_retired_logs=0)
        ev = store.ingest_session_event(
            SessionEventFrame(
                spoke_id="spoke-a",
                epoch="ep-1",
                session_id="gone-1",
                seq=1,
                event="agent_message",
                data={"content": "first"},
            ),
            now=101.0,
        )
        assert ev is not None
        assert store.get_session_event_log("gone-1", spoke_id="spoke-a") is None
        # Cursor metadata is pruned from hello_ack once retired log is evicted
        ack = store.register_spoke(HelloFrame(spoke_id="spoke-a", epoch="ep-1"), now=102.0)
        assert "gone-1" not in ack.known_cursors
        # Replaying seq=1 is STILL deduplicated via retained watermark
        dup = store.ingest_session_event(
            SessionEventFrame(
                spoke_id="spoke-a",
                epoch="ep-1",
                session_id="gone-1",
                seq=1,
                event="agent_message",
                data={"content": "first"},
            ),
            now=103.0,
        )
        assert dup is None

        # Same for live session_ended when max_retired_logs=0
        end_ev = store.ingest_live_event(
            LiveSessionEventFrame(
                spoke_id="spoke-a",
                epoch="ep-1",
                session_id="live-gone",
                seq=1,
                event="session_ended",
                data={"reason": "exit"},
            ),
            now=104.0,
        )
        assert end_ev is not None
        assert store.get_live_event_log("live-gone", spoke_id="spoke-a") is None
        assert (
            store.ingest_live_event(
                LiveSessionEventFrame(
                    spoke_id="spoke-a",
                    epoch="ep-1",
                    session_id="live-gone",
                    seq=1,
                    event="session_ended",
                    data={"reason": "exit"},
                ),
                now=105.0,
            )
            is None
        )

    def test_multi_spoke_isolation_ambiguity_and_consistent_routing(self) -> None:
        store = FederationHubStore(heartbeat_timeout_s=30.0, disconnect_evict_s=60.0)
        store.register_spoke(HelloFrame(spoke_id="spoke-a", epoch="ep-a"), now=100.0)
        store.register_spoke(HelloFrame(spoke_id="spoke-b", epoch="ep-b"), now=100.0)
        store.apply_snapshot(
            SnapshotFrame(
                spoke_id="spoke-a",
                epoch="ep-a",
                agents=[{"name": "demo"}],
                sessions=[{"session_id": "shared-sid", "status": "idle"}],
                live_sessions=[
                    {"session_id": "la", "worktree_id": "wt-shared", "status": "live", "updated_at": 10.0}
                ],
            ),
            now=101.0,
        )
        store.apply_snapshot(
            SnapshotFrame(
                spoke_id="spoke-b",
                epoch="ep-b",
                agents=[{"name": "demo"}],
                sessions=[{"session_id": "shared-sid", "status": "idle"}],
                live_sessions=[
                    {"session_id": "lb", "worktree_id": "wt-shared", "status": "live", "updated_at": 50.0}
                ],
            ),
            now=101.0,
        )

        # Ambiguous unqualified agent lookup raises; spoke-qualified lookup succeeds
        with pytest.raises(AmbiguousTargetError):
            store.resolve_spoke_for_agent("demo")
        assert store.resolve_spoke_for_agent("demo", spoke_id="spoke-b") == "spoke-b"
        assert store.resolve_spoke_for_agent("spoke-a:demo") == "spoke-a"
        agent_b = store.get_agent("spoke-b:demo")
        assert agent_b is not None and agent_b["spoke_id"] == "spoke-b"

        # Worktree-handle live routing matches resolve_live_session (newest wins -> spoke-b)
        resolved = store.resolve_live_session("wt-shared")
        assert resolved is not None and resolved["spoke_id"] == "spoke-b"
        assert store.resolve_spoke_for_live_session("wt-shared") == "spoke-b"

        # Colliding session IDs keep isolated logs per spoke; evicting spoke-a keeps spoke-b's log
        store.ingest_session_event(
            SessionEventFrame(
                spoke_id="spoke-a", epoch="ep-a", session_id="shared-sid", seq=1, event="agent_message", data={"content": "from-a"}
            ),
            now=102.0,
        )
        store.ingest_session_event(
            SessionEventFrame(
                spoke_id="spoke-b", epoch="ep-b", session_id="shared-sid", seq=1, event="agent_message", data={"content": "from-b"}
            ),
            now=102.0,
        )
        log_a = store.get_session_event_log("shared-sid", spoke_id="spoke-a")
        log_b = store.get_session_event_log("shared-sid", spoke_id="spoke-b")
        assert log_a is not None and log_b is not None and log_a is not log_b
        assert [e.data["content"] for e in log_a.get_events(after=0)] == ["from-a"]
        assert [e.data["content"] for e in log_b.get_events(after=0)] == ["from-b"]

        store.mark_disconnected("spoke-a", epoch="ep-a", now=110.0)
        store.reap_liveness(now=200.0)
        assert store.get_session_event_log("shared-sid", spoke_id="spoke-a") is None
        assert store.get_session_event_log("shared-sid", spoke_id="spoke-b") is not None

        # Stale recovery via event ingestion rebuilds ownership indexes
        store.register_spoke(HelloFrame(spoke_id="spoke-c", epoch="ep-c"), now=200.0)
        store.apply_snapshot(
            SnapshotFrame(spoke_id="spoke-c", epoch="ep-c", agents=[{"name": "demo"}]),
            now=200.0,
        )
        store.reap_liveness(now=250.0)  # both spoke-b and spoke-c become stale
        store.ingest_session_event(
            SessionEventFrame(
                spoke_id="spoke-b", epoch="ep-b", session_id="shared-sid", seq=2, event="agent_message", data={"content": "healed"}
            ),
            now=251.0,
        )
        # Now spoke-b is connected while spoke-c is still stale -> resolves uniquely to spoke-b
        assert store.resolve_spoke_for_agent("demo") == "spoke-b"

    def test_no_cross_spoke_log_fallback_qualified_represented_and_bounded_locks(self) -> None:
        store = FederationHubStore(max_retired_logs=2)
        store.register_spoke(HelloFrame(spoke_id="spoke-a", epoch="ep-a"), now=100.0)
        store.register_spoke(HelloFrame(spoke_id="spoke-b", epoch="ep-b"), now=100.0)
        store.apply_snapshot(
            SnapshotFrame(
                spoke_id="spoke-a",
                epoch="ep-a",
                sessions=[{"session_id": "dup-s", "status": "idle"}],
                live_sessions=[{"session_id": "dup-l", "worktree_id": "w-a", "status": "live"}],
            ),
            now=101.0,
        )
        store.apply_snapshot(
            SnapshotFrame(
                spoke_id="spoke-b",
                epoch="ep-b",
                sessions=[{"session_id": "dup-s", "status": "idle"}],
                live_sessions=[{"session_id": "dup-l", "worktree_id": "w-b", "status": "live"}],
            ),
            now=101.0,
        )

        # Spoke-qualified represented check succeeds immediately after snapshot (before any events)
        assert store.is_represented_live_session("dup-l") is True
        assert store.is_represented_live_session("dup-l", spoke_id="spoke-a") is True
        assert store.is_represented_live_session("dup-l", spoke_id="spoke-b") is True
        assert store.is_represented_live_session("dup-l", spoke_id="spoke-missing") is False

        # Only spoke-b emits events; selected owner spoke-a has no log yet -> MUST return None,
        # never fall back to spoke-b's transcript!
        store.ingest_session_event(
            SessionEventFrame(
                spoke_id="spoke-b", epoch="ep-b", session_id="dup-s", seq=1, event="agent_message", data={"content": "b-only"}
            ),
            now=102.0,
        )
        store.ingest_live_event(
            LiveSessionEventFrame(
                spoke_id="spoke-b", epoch="ep-b", session_id="dup-l", seq=1, event="user_message", data={"content": "b-only"}
            ),
            now=102.0,
        )
        assert store.get_session_event_log("dup-s") is None
        assert store.get_session_event_log("dup-s", spoke_id="spoke-a") is None
        assert store.get_session_event_log("dup-s", spoke_id="spoke-b") is not None
        assert store.get_live_event_log("dup-l") is None
        assert store.get_live_event_log("dup-l", spoke_id="spoke-a") is None
        assert store.get_live_event_log("dup-l", spoke_id="spoke-b") is not None

        # Session churn and unregistered frames never grow lock table beyond registered spokes
        for idx in range(50):
            store.ingest_session_event(
                SessionEventFrame(
                    spoke_id="spoke-a", epoch="ep-a", session_id=f"churn-{idx}", seq=1, event="agent_message", data={}
                ),
                now=110.0 + idx,
            )
            store.ingest_session_event(
                SessionEventFrame(
                    spoke_id=f"unregistered-{idx}", epoch="ep-x", session_id=f"u-{idx}", seq=1, event="agent_message", data={}
                ),
                now=110.0 + idx,
            )
        assert len(store._spoke_locks) == 2

    def test_epoch_replacement_coordinates_with_event_publication(self) -> None:
        import threading

        store = FederationHubStore()
        store.register_spoke(HelloFrame(spoke_id="spoke-a", epoch="ep-1"), now=100.0)
        store.apply_snapshot(
            SnapshotFrame(
                spoke_id="spoke-a",
                epoch="ep-1",
                sessions=[{"session_id": "s1", "status": "idle"}],
                live_sessions=[{"session_id": "l1", "worktree_id": "w1", "status": "live"}],
            ),
            now=100.0,
        )

        # Interleave epoch-2 registration with old-epoch session and live ingestion
        def emit_old_session() -> None:
            for seq in range(1, 20):
                store.ingest_session_event(
                    SessionEventFrame(
                        spoke_id="spoke-a", epoch="ep-1", session_id="s1", seq=seq, event="agent_message", data={"seq": seq}
                    ),
                    now=101.0 + seq,
                )

        def emit_old_live() -> None:
            for seq in range(1, 20):
                store.ingest_live_event(
                    LiveSessionEventFrame(
                        spoke_id="spoke-a", epoch="ep-1", session_id="l1", seq=seq, event="user_message", data={"seq": seq}
                    ),
                    now=101.0 + seq,
                )

        t1 = threading.Thread(target=emit_old_session)
        t2 = threading.Thread(target=emit_old_live)
        t1.start()
        t2.start()
        store.register_spoke(HelloFrame(spoke_id="spoke-a", epoch="ep-2"), now=150.0)
        t1.join()
        t2.join()

        fleet_events = store.fleet_event_log.get_events(after=0)
        ep2_connect_idx = next(
            i
            for i, e in enumerate(fleet_events)
            if e.event == "spoke_connected" and e.data["spoke"]["epoch"] == "ep-2"
        )
        # No ep-1 session_event or live_session_event may ever appear after ep-2 spoke_connected
        for later in fleet_events[ep2_connect_idx + 1 :]:
            assert later.data.get("epoch") != "ep-1"
        # Registering ep-2 clears prior epoch's cached entities until a new snapshot arrives
        assert store.list_sessions() == []
        assert store.list_live_sessions() == []

    def test_exact_namespaced_agent_and_acp_alias_event_log_lookup(self) -> None:
        store = FederationHubStore()
        store.register_spoke(HelloFrame(spoke_id="spoke-a", epoch="ep-a"), now=100.0)
        store.apply_snapshot(
            SnapshotFrame(
                spoke_id="spoke-a",
                epoch="ep-a",
                agents=[{"name": "ssh:host-a"}],
                sessions=[{"session_id": "escrow-1", "acp_session_id": "acp-durable-1", "status": "idle"}],
            ),
            now=101.0,
        )
        # Exact colon-containing agent name matches before '<spoke>:<agent>' splitting
        assert store.resolve_spoke_for_agent("ssh:host-a") == "spoke-a"
        agent = store.get_agent("ssh:host-a")
        assert agent is not None and agent["name"] == "ssh:host-a"

        # Event log indexed by canonical escrow session_id is also reachable via acp_session_id alias
        store.ingest_session_event(
            SessionEventFrame(
                spoke_id="spoke-a",
                epoch="ep-a",
                session_id="escrow-1",
                seq=1,
                event="agent_message",
                data={"content": "via-canonical"},
            ),
            now=102.0,
        )
        canonical_log = store.get_session_event_log("escrow-1")
        alias_log = store.get_session_event_log("acp-durable-1")
        assert canonical_log is not None and alias_log is canonical_log
