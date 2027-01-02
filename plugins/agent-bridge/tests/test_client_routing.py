"""Tests for BridgeClient.from_config() routing-table integration."""

from __future__ import annotations

import io
import json
import urllib.error
from http.client import HTTPMessage
from pathlib import Path
from typing import Any

import pytest
import yaml
from zdd import routing

from agent_bridge.client import BridgeClient, BridgeClientError, BridgeConnectionError


@pytest.fixture
def cfg_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A config dir with a valid auth token and a config.yaml port."""
    (tmp_path / "auth.yaml").write_text(yaml.dump({"token": "tok-123"}))
    (tmp_path / "config.yaml").write_text(yaml.dump({"port": 9281, "bind": "127.0.0.1"}))
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("AGENT_BRIDGE_BASE_URL", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_NO_ROUTING_TABLE", raising=False)
    return tmp_path


def test_falls_back_to_config_port_when_no_table(cfg_dir: Path) -> None:
    client = BridgeClient.from_config()
    assert client._base == "http://127.0.0.1:9281"


def test_prefers_routing_table_over_config(cfg_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Pretend the active endpoint moved to a new port (skip listener probe so
    # the test needs no real socket).
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    routing.publish_active(cfg_dir, bind="127.0.0.1", port=9290, version="v")
    client = BridgeClient.from_config()
    assert client._base == "http://127.0.0.1:9290"


def test_retired_storage_route_blocks_static_fallback_and_cached_client(cfg_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routing, "_listening", lambda *_args, **_kwargs: True)
    old, _ = routing.publish_active_with_previous_guarded(
        cfg_dir, bind="127.0.0.1", port=9281, pid=101, attest_storage=lambda _: "a" * 64,
    )
    cached = BridgeClient.from_config()
    cached_stream = BridgeClient.from_config()
    cached_after_publish = BridgeClient.from_config()
    cached_stream_after_publish = BridgeClient.from_config()
    assert cached._base == old.base_url
    assert routing.reap_stale_active(cfg_dir, listening=lambda *_: False, pid_alive=lambda _: False)["reaped"]
    new = BridgeClient.from_config()
    assert not new._base
    monkeypatch.setattr("agent_bridge.client_read_budget.open_response", lambda *_a, **_k: pytest.fail("HTTP request opened"))
    monkeypatch.setattr("urllib.request.urlopen", lambda *_a, **_k: pytest.fail("SSE request opened"))
    with pytest.raises(BridgeConnectionError, match="No current agent-bridge endpoint"):
        cached._request("GET", "/health", allow_retry=False)
    with pytest.raises(BridgeConnectionError):
        new._request("GET", "/health", allow_retry=False)
    with pytest.raises(BridgeConnectionError):
        cached_stream._stream_sse("/api/v1/sessions/example/events")
    successor = routing.publish_active(cfg_dir, bind="127.0.0.1", port=9282, pid=202)
    assert "retirement_only" not in (routing.read_table(cfg_dir) or {})
    requests: list[str] = []

    class Response(io.BytesIO):
        status = 200

    def observe(request: Any, **_kwargs: Any) -> Any:
        requests.append(request.full_url)
        assert request.full_url.startswith(successor.base_url + "/")
        return Response(b'{"ready":true}')

    monkeypatch.setattr("agent_bridge.client_read_budget.open_response", observe)
    monkeypatch.setattr("urllib.request.urlopen", observe)
    with pytest.raises(BridgeConnectionError, match="no longer selected"):
        cached_after_publish._request("GET", "/health", _endpoint=old.base_url)
    assert cached_after_publish._request("GET", "/health") == {"ready": True}
    with cached_stream_after_publish._stream_sse("/api/v1/sessions/example/events"):
        pass
    assert len(requests) == 2


def test_no_routing_table_env_forces_config_port(cfg_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    routing.publish_active(cfg_dir, bind="127.0.0.1", port=9290, version="v")
    monkeypatch.setenv("AGENT_BRIDGE_NO_ROUTING_TABLE", "1")
    client = BridgeClient.from_config()
    assert client._base == "http://127.0.0.1:9281"


def test_end_stop_thread_force_query_param(cfg_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`--force` on end/stop maps to the route's ?force=true (#191)."""
    client = BridgeClient.from_config()
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def _record(method: str, path: str, **kw: Any) -> None:
        calls.append((method, path, kw))

    monkeypatch.setattr(client, "_request", _record)
    client.end_session("s1")
    client.end_session("s2", force=True)
    client.stop_session("s3")
    client.stop_session("s4", force=True)
    client.stop_session("s5", force=True, reap_host=True)
    assert calls == [
        ("DELETE", "/api/v1/sessions/s1", {"params": None, "request_timeout": 180}),
        ("DELETE", "/api/v1/sessions/s2", {"params": {"force": "true"}, "request_timeout": 180}),
        ("POST", "/api/v1/sessions/s3/stop", {"params": None}),
        ("POST", "/api/v1/sessions/s4/stop", {"params": {"force": "true"}}),
        (
            "POST",
            "/api/v1/sessions/s5/stop",
            {"params": {"force": "true", "reap_host": "true"}},
        ),
    ]


def test_restart_worktree_force_query_param(cfg_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`restart_worktree` maps `force` to POST .../restart?force=true (#6744
    Phase 3 -- the reclaim sequence's stop half)."""
    client = BridgeClient.from_config()
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def _record(method: str, path: str, **kw: Any) -> None:
        calls.append((method, path, kw))

    def request(method: str, path: str, **kw: Any) -> Any:
        if path == "/health":
            return {"protocol_version": 16, "min_protocol_version": 1}
        kw.pop("_endpoint", None)
        kw.pop("_route", None)
        kw.pop("allow_retry", None)
        return _record(method, path, **kw)

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(client, "daemon_supports", lambda min_version: True)
    client.restart_worktree("wt-1")
    client.restart_worktree("wt-2", force=True)
    client.restart_worktree("wt-3", expected_holder="sess-a")
    client.restart_worktree("wt-4", force=True, expected_holder="sess-b")
    assert calls == [
        ("POST", "/api/v1/worktrees/wt-1/restart", {"params": None, "request_timeout": None}),
        (
            "POST", "/api/v1/worktrees/wt-2/restart",
            {"params": {"force": "true"}, "request_timeout": None},
        ),
        (
            "POST", "/api/v1/worktrees/wt-3/restart",
            {"params": {"expected_holder": "sess-a"}, "request_timeout": None},
        ),
        (
            "POST", "/api/v1/worktrees/wt-4/restart",
            {
                "params": {"force": "true", "expected_holder": "sess-b"},
                "request_timeout": None,
            },
        ),
    ]


def test_restart_worktree_expected_holder_fails_closed_on_old_daemon(
    cfg_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``expected_holder`` is protocol-16 behavior -- a daemon that doesn't
    advertise it would silently ignore the query param and run its old
    unfenced restart, so this refuses the call outright rather than sending
    an unfenced restart the daemon can't honor (#2906 race hardening)."""
    client = BridgeClient.from_config()
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def _record(method: str, path: str, **kw: Any) -> None:
        calls.append((method, path, kw))

    monkeypatch.setattr(client, "_request", _record)
    monkeypatch.setattr(client, "daemon_supports", lambda min_version: False)
    result = client.restart_worktree("wt-1", expected_holder="sess-a")
    assert result["ok"] is False
    assert calls == []  # never even sent


def test_explicit_base_url_env_wins(cfg_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    routing.publish_active(cfg_dir, bind="127.0.0.1", port=9290, version="v")
    monkeypatch.setenv("AGENT_BRIDGE_BASE_URL", "http://127.0.0.1:9299/")
    client = BridgeClient.from_config()
    assert client._base == "http://127.0.0.1:9299"


def test_unreachable_active_never_dials_previous(cfg_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    routing.publish_active(cfg_dir, bind="127.0.0.1", port=9281)
    active = routing.publish_active(cfg_dir, bind="127.0.0.1", port=9290, demote_existing=True)
    monkeypatch.setattr(routing, "_listening", lambda *_a, **_kw: pytest.fail("unexpected TCP probe"))
    client = BridgeClient.from_config()

    def refused(request: Any, **_kwargs: Any) -> Any:
        assert request.full_url.startswith(active.base_url + "/")
        raise urllib.error.URLError(ConnectionRefusedError())

    monkeypatch.setattr("agent_bridge.client_read_budget.open_response", refused)
    monkeypatch.setattr("urllib.request.urlopen", refused)
    with pytest.raises(BridgeConnectionError, match="Cannot connect"):
        client._request("GET", "/health", allow_retry=False)
    with pytest.raises(BridgeConnectionError, match="Cannot connect"):
        client._stream_sse("/events")


def test_legacy_forward_is_dialed_without_a_tcp_probe(cfg_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    routing.routing_table_path(cfg_dir).write_text('{"active":{"port":9290}}', encoding="utf-8")
    monkeypatch.setattr("socket.create_connection", lambda *_a, **_kw: pytest.fail("unexpected TCP probe"))
    client = BridgeClient.from_config()
    assert client._base == client._forwarded_endpoint == "http://127.0.0.1:9290"


def test_forward_without_serving_identity_refuses_guarded_delete(
    cfg_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.protocol import CONDITIONAL_IDLE_END_PROTOCOL_VERSION

    routing.routing_table_path(cfg_dir).write_text(
        '{"active":{"bind":"127.0.0.1","port":9290,"forwarded":true}}', encoding="utf-8",
    )
    client = BridgeClient.from_config()
    methods: list[str] = []

    def observe(request: Any, **_kwargs: Any) -> Any:
        methods.append(request.method)
        assert request.full_url == "http://127.0.0.1:9290/health"
        return _Response(json.dumps({
            "protocol_version": CONDITIONAL_IDLE_END_PROTOCOL_VERSION, "min_protocol_version": 1,
        }).encode())

    monkeypatch.setattr("agent_bridge.client_read_budget.open_response", observe)
    with pytest.raises(BridgeClientError, match="does not bind the serving daemon incarnation"):
        client.end_session("example", if_idle=True)
    assert client.health()["protocol_version"] == CONDITIONAL_IDLE_END_PROTOCOL_VERSION
    assert methods == ["GET", "GET"]


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("forwarded", [False, True])
def test_qualified_lookup_requires_the_same_protocol_checked_owner(
    cfg_dir: Path, monkeypatch: pytest.MonkeyPatch, remote: bool, forwarded: bool,
) -> None:
    from agent_bridge.protocol import QUALIFIED_LIVE_PEER_PROTOCOL_VERSION as floor

    if forwarded:
        routing.routing_table_path(cfg_dir).write_text(
            '{"active":{"bind":"127.0.0.1","port":9281,"forwarded":true}}', encoding="utf-8",
        )
    else:
        routing.publish_active(cfg_dir, bind="127.0.0.1", port=9281)
    client = BridgeClient.from_config()
    client._daemon_proto = (floor, 1)
    calls: list[str] = []

    def observe(request: Any, **_kwargs: Any) -> Any:
        calls.append(request.full_url)
        assert request.full_url.endswith("/health")
        if not forwarded and len(calls) == 1:
            routing.publish_active(cfg_dir, bind="127.0.0.1", port=9282)
        return _Response(json.dumps({
            "protocol_version": floor if len(calls) == 1 else floor - 1, "min_protocol_version": 1,
        }).encode())

    monkeypatch.setattr("agent_bridge.client_read_budget.open_response", observe)
    monkeypatch.setattr("agent_bridge.client_read_budget.pause", lambda _: None)
    with pytest.raises(BridgeClientError) as refused:
        if remote:
            client.resolve_remote_live_session("host", "live:host:project:tree", qualified_peer=True)
        else:
            client.resolve_live_session("live:host:project:tree", qualified_peer=True)
    assert refused.value.status == 426
    expected = ["http://127.0.0.1:9281/health"]
    assert calls == (expected if forwarded else expected + ["http://127.0.0.1:9282/health"])


@pytest.mark.parametrize("compatible", [False, True])
def test_guarded_request_honors_loading_retry_after_and_rechecks_protocol(
    cfg_dir: Path, monkeypatch: pytest.MonkeyPatch, compatible: bool,
) -> None:
    from agent_bridge.protocol import CONDITIONAL_IDLE_END_PROTOCOL_VERSION as floor

    routing.publish_active(cfg_dir, bind="127.0.0.1", port=9281)
    client = BridgeClient.from_config()
    client._connect_grace = .6
    pauses: list[float] = []
    calls: list[tuple[str, str]] = []

    def next_route(delay: float) -> None:
        pauses.append(delay)
        routing.publish_active(cfg_dir, bind="127.0.0.1", port=9282)

    def observe(request: Any, **_kwargs: Any) -> Any:
        calls.append((request.method, request.full_url))
        if request.method == "GET":
            return _Response(json.dumps({
                "protocol_version": floor if not pauses or compatible else floor - 1,
                "min_protocol_version": 1,
            }).encode())
        if not pauses:
            headers = HTTPMessage()
            headers["Retry-After"] = "2"
            raise urllib.error.HTTPError(
                request.full_url, 503, "loading", headers,
                io.BytesIO(b'{"code":"sessions_loading","detail":"sessions are loading"}'),
            )
        return _Response(b"{}")

    monkeypatch.setattr("time.monotonic", lambda: sum(pauses))
    monkeypatch.setattr("agent_bridge.client_read_budget.open_response", observe)
    monkeypatch.setattr("agent_bridge.client_read_budget.pause", next_route)
    expected = [
        ("GET", "http://127.0.0.1:9281/health"),
        ("DELETE", "http://127.0.0.1:9281/api/v1/sessions/example?if_idle=true"),
        ("GET", "http://127.0.0.1:9282/health"),
    ]
    if compatible:
        client.end_session("example", if_idle=True)
        expected.append(("DELETE", "http://127.0.0.1:9282/api/v1/sessions/example?if_idle=true"))
    else:
        with pytest.raises(BridgeClientError) as refused:
            client.end_session("example", if_idle=True)
        assert refused.value.status == 426
    assert pauses == [2.0] and calls == expected


def test_restart_gap_retries_route_only_for_unpinned_requests(
    cfg_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = routing.publish_active(cfg_dir, bind="127.0.0.1", port=9281, pid=101)
    client = BridgeClient.from_config()
    assert routing.clear_if_owner(cfg_dir, 101)
    fresh = BridgeClient.from_config()
    calls: list[str] = []
    sleeps: list[float] = []

    def publish_after_wait(delay: float) -> None:
        sleeps.append(delay)
        routing.publish_active(cfg_dir, bind="127.0.0.1", port=9282, pid=202)

    def observe(request: Any, **_kwargs: Any) -> Any:
        calls.append(request.full_url)
        return _Response(b'{"ready":true}')

    monkeypatch.setattr("agent_bridge.client_read_budget.open_response", observe)
    monkeypatch.setattr("time.sleep", publish_after_wait)
    with pytest.raises(BridgeConnectionError, match="No current"):
        client._request("GET", "/health", _endpoint=old.base_url)
    with pytest.raises(BridgeConnectionError, match="No current"):
        fresh._request("GET", "/health", allow_retry=False)
    assert not calls and not sleeps
    assert client._request("GET", "/health") == {"ready": True}
    assert calls == ["http://127.0.0.1:9282/health"] and len(sleeps) == 1


@pytest.mark.parametrize("grace", [0.0, 0.6])
def test_missing_publication_never_sleeps_past_connection_grace(
    cfg_dir: Path, monkeypatch: pytest.MonkeyPatch, grace: float,
) -> None:
    routing.publish_active(cfg_dir, bind="127.0.0.1", port=9281, pid=101)
    client = BridgeClient.from_config()
    assert routing.clear_if_owner(cfg_dir, 101)
    client._connect_grace = grace
    waits: list[float] = []
    monkeypatch.setattr("time.monotonic", lambda: sum(waits))
    monkeypatch.setattr("time.sleep", waits.append)
    monkeypatch.setattr("agent_bridge.client_read_budget.open_response", lambda *_a, **_kw: pytest.fail("HTTP opened"))
    with pytest.raises(BridgeConnectionError, match="No current"):
        client._request("GET", "/health")
    assert waits == ([0.25] if grace else [])


class _Response(io.BytesIO):
    status = 200


@pytest.mark.parametrize("port", [9281, 9282])
@pytest.mark.parametrize("compatible", [False, True])
@pytest.mark.parametrize("release", [False, True])
def test_guarded_delete_renegotiates_after_active_generation_changes(
    cfg_dir: Path, monkeypatch: pytest.MonkeyPatch, port: int, compatible: bool, release: bool,
) -> None:
    from agent_bridge.protocol import (
        CLI_MODE_UNCLAIMED_RELEASE_PROTOCOL_VERSION,
        CONDITIONAL_IDLE_END_PROTOCOL_VERSION,
    )

    floor = CLI_MODE_UNCLAIMED_RELEASE_PROTOCOL_VERSION if release else CONDITIONAL_IDLE_END_PROTOCOL_VERSION
    old = routing.publish_active(cfg_dir, bind="127.0.0.1", port=9281)
    client = BridgeClient.from_config()
    client._daemon_proto = (floor, 1)
    successor_url = f"http://127.0.0.1:{port}"
    calls: list[tuple[str, str]] = []

    def observe(request: Any, **_kwargs: Any) -> Any:
        calls.append((request.method, request.full_url))
        if request.method == "DELETE":
            return _Response(b'{"removed":1}')
        if len(calls) == 1:
            new = routing.publish_active(cfg_dir, bind="127.0.0.1", port=port)
            assert new.generation != old.generation
        version = floor if len(calls) == 1 or compatible else floor - 1
        return _Response(json.dumps({"protocol_version": version, "min_protocol_version": 1}).encode())

    def delete() -> None:
        if release:
            assert client.release_cli_mode_reservation("example", unclaimed_only=True) == 1
        else:
            client.end_session("example", if_idle=True)

    monkeypatch.setattr("agent_bridge.client_read_budget.open_response", observe)
    monkeypatch.setattr("agent_bridge.client_read_budget.pause", lambda _: None)
    expected = [("GET", old.base_url + "/health"), ("GET", successor_url + "/health")]
    if compatible:
        delete()
        path = ("/api/v1/live-sessions/cli-mode-reservations/example?unclaimed_only=true"
                if release else "/api/v1/sessions/example?if_idle=true")
        expected.append(("DELETE", successor_url + path))
    else:
        with pytest.raises(BridgeClientError) as refused:
            delete()
        assert refused.value.status == 426
    assert calls == expected


def test_list_agents_preserves_topology_diagnostics(cfg_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = BridgeClient.from_config()
    monkeypatch.setattr(
        client,
        "_request",
        lambda *args, **kwargs: {
            "agents": [{"name": "valid"}],
            "topology_errors": ["stale: machines.yaml not found"],
        },
    )
    agents, errors = client.list_agents_with_diagnostics()
    assert agents == [{"name": "valid"}]
    assert errors == ["stale: machines.yaml not found"]


def test_list_agents_with_incomplete_reports_incomplete_namespaces(
    cfg_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `--stream`/`--subscribe` consumer needs to know which namespace(s)
    silently dropped their agents on THIS call, so it never reports a false
    `removed` for them."""
    client = BridgeClient.from_config()
    monkeypatch.setattr(
        client,
        "_request",
        lambda *args, **kwargs: {
            "agents": [{"name": "local-agent"}],
            "topology_errors": [],
            "incomplete_namespaces": ["codespace"],
        },
    )
    agents, errors, incomplete, known = client.list_agents_with_incomplete()
    assert agents == [{"name": "local-agent"}]
    assert errors == []
    assert incomplete == ["codespace"]
    assert known is True


def test_list_agents_with_incomplete_unknown_capability_never_trusts_empty(
    cfg_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A daemon whose response omits ``incomplete_namespaces`` entirely must
    report ``capability_known=False`` -- an empty `incomplete_namespaces`
    read from a MISSING key is NOT proof the scan was complete; its
    namespace resolvers may be silently dropping agents with no signal
    whatsoever. Distinguish this from a daemon that explicitly reports zero
    incomplete namespaces (the key present, just an empty list)."""
    client = BridgeClient.from_config()
    monkeypatch.setattr(
        client,
        "_request",
        lambda *args, **kwargs: {"agents": [{"name": "a"}], "topology_errors": []},
    )
    agents, errors, incomplete, known = client.list_agents_with_incomplete()
    assert agents == [{"name": "a"}]
    assert errors == []
    assert incomplete == []
    assert known is False


def test_list_agents_with_incomplete_true_when_key_present_but_empty(
    cfg_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The converse of the above: a capability-aware daemon that explicitly
    reports zero incomplete namespaces (key present, empty list) must be
    trusted -- `capability_known` is keyed on presence, not truthiness."""
    client = BridgeClient.from_config()
    monkeypatch.setattr(
        client,
        "_request",
        lambda *args, **kwargs: {
            "agents": [{"name": "a"}],
            "topology_errors": [],
            "incomplete_namespaces": [],
        },
    )
    agents, errors, incomplete, known = client.list_agents_with_incomplete()
    assert agents == [{"name": "a"}]
    assert incomplete == []
    assert known is True


def test_list_agents_with_incomplete_defaults_empty_on_older_daemon(
    cfg_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older daemon's response predates `incomplete_namespaces` -- must
    default to empty, not raise/KeyError."""
    client = BridgeClient.from_config()
    monkeypatch.setattr(
        client,
        "_request",
        lambda *args, **kwargs: {"agents": [{"name": "a"}], "topology_errors": []},
    )
    agents, errors, incomplete, known = client.list_agents_with_incomplete()
    assert agents == [{"name": "a"}]
    assert errors == []
    assert incomplete == []
    assert known is False


def test_list_agents_with_incomplete_omits_params_for_old_daemon(
    cfg_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`force_refresh`/`require_complete` (Phase 3b, generation 22) must
    never be sent to a daemon that doesn't advertise
    `AGENT_ROSTER_CACHE_PROTOCOL_VERSION` -- an old daemon would otherwise
    silently ignore them while returning its own old-shape response, but
    the gate keeps intent explicit and avoids a gating regression that
    could someday send a param an old daemon mishandles."""
    client = BridgeClient.from_config()
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def _record(method: str, path: str, **kw: Any) -> dict[str, Any]:
        calls.append((method, path, kw))
        return {"agents": [], "topology_errors": []}

    monkeypatch.setattr(client, "_request", _record)
    monkeypatch.setattr(client, "daemon_supports", lambda min_version: False)
    client.list_agents_with_incomplete(force_refresh=True, require_complete=True)
    assert calls == [("GET", "/api/v1/agents", {"params": None})]


def test_list_agents_with_incomplete_sends_params_for_generation_22_daemon(
    cfg_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Against a daemon that does advertise the capability, both params are
    serialized as the literal string `"true"` (the wire contract's own
    boolean-as-string convention, matching every other query-param flag in
    this client)."""
    client = BridgeClient.from_config()
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def _record(method: str, path: str, **kw: Any) -> dict[str, Any]:
        calls.append((method, path, kw))
        return {"agents": [], "topology_errors": []}

    monkeypatch.setattr(client, "_request", _record)
    monkeypatch.setattr(client, "daemon_supports", lambda min_version: True)
    client.list_agents_with_incomplete(force_refresh=True, require_complete=True)
    assert calls == [
        (
            "GET", "/api/v1/agents",
            {"params": {"force_refresh": "true", "require_complete": "true"}},
        ),
    ]


def test_list_agents_with_incomplete_omits_params_when_neither_requested(
    cfg_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even against a capability-aware daemon, neither param is sent unless
    the caller actually asked for one -- the plain default call stays a
    plain `GET` with no query string at all."""
    client = BridgeClient.from_config()
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def _record(method: str, path: str, **kw: Any) -> dict[str, Any]:
        calls.append((method, path, kw))
        return {"agents": [], "topology_errors": []}

    monkeypatch.setattr(client, "_request", _record)
    monkeypatch.setattr(client, "daemon_supports", lambda min_version: True)
    client.list_agents_with_incomplete()
    assert calls == [("GET", "/api/v1/agents", {"params": None})]


def test_live_message_payload_includes_expected_session(cfg_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = BridgeClient.from_config()
    calls: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []

    def _record(method: str, path: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        calls.append((method, path, payload, kwargs))
        return {}

    monkeypatch.setattr(client, "_request", _record)
    client.send_live_message(
        "session-1",
        sender="dispatch",
        body="wake",
        idempotency_key="wake-1",
        expected_session_id="session-1",
    )
    assert calls[0][2]["idempotency_key"] == "wake-1"
    assert calls[0][2]["expected_session_id"] == "session-1"


def test_live_message_payload_includes_non_default_delivery(cfg_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = BridgeClient.from_config()
    calls: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []

    def _record(method: str, path: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        calls.append((method, path, payload, kwargs))
        return {}

    monkeypatch.setattr(client, "_request", _record)
    client.send_live_message(
        "session-1",
        sender="dispatch",
        body="wake",
        delivery="queue",
    )
    assert calls[0][2]["delivery"] == "queue"
