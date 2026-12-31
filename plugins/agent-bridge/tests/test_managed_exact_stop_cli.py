"""Negotiated client and opt-in ``--bridge`` CLI stop over the local managed stop owner."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge import __main__ as cli
from agent_bridge import managed_exact_stop as exact
from agent_bridge.client import BridgeClient, BridgeClientError, BridgeConnectionError
from agent_bridge.protocol import HTTP_PROTOCOL_VERSION
from test_managed_exact_stop import held  # noqa: F401

pytestmark = pytest.mark.contract(
    "agent_bridge.client_managed_exact_stop", "agent_bridge.bridge_stop_cli",
)


def test_client_stop_managed_exact_refuses_when_capability_absent() -> None:
    client = BridgeClient("http://fixture", token="fixture")
    calls: list[tuple[str, str]] = []

    def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        calls.append((method, path))
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"managed_exact_stop_reader": 1},
            }
        raise AssertionError(f"unexpected mutation call without capability: {method} {path}")

    client._request = request  # type: ignore[method-assign]
    with pytest.raises(BridgeClientError) as refused:
        client.stop_managed_exact("managed-original", "native-original")
    assert refused.value.status == 426
    assert calls == [("GET", "/health")]


def test_client_stop_managed_exact_returns_unconfirmed_without_retry_after_attempt() -> None:
    client = BridgeClient("http://fixture", token="fixture")
    calls: list[tuple[str, str]] = []

    def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        calls.append((method, path))
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"managed_exact_stop": 1},
            }
        on_req = kwargs.get("_on_request")
        if callable(on_req):
            on_req()
        raise BridgeConnectionError("connection dropped after POST")

    client._request = request  # type: ignore[method-assign]
    with pytest.raises(BridgeClientError) as refused:
        client.stop_managed_exact("managed-original", "native-original")
    assert refused.value.status == 502
    assert isinstance(refused.value.detail, dict)
    assert refused.value.detail["code"] == "native_stop_unconfirmed"
    assert calls == [
        ("GET", "/health"),
        ("POST", "/api/v1/sessions/managed-original/stop/exact"),
    ]


@pytest.mark.parametrize("write_version", [0, 1])
def test_cli_stop_bridge_resolves_and_respects_writer_gate(
    held: tuple[Any, Any, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
    write_version: int,
) -> None:
    manager, session, _acp_client = held
    monkeypatch.setattr("agent_bridge.managed_stop_state.WRITE_VERSION", write_version)
    app = FastAPI()
    app.state.session_manager = manager
    app.include_router(exact.router)
    client = BridgeClient("http://fixture", token="fixture")
    posts: list[tuple[str, Any]] = []

    with TestClient(app) as api:
        def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
            if path == "/health":
                caps: dict[str, int] = {"bridge_inventory": 2, "managed_exact_stop_reader": 1}
                if write_version == 1:
                    caps["managed_exact_stop"] = 1
                return {
                    "protocol_version": HTTP_PROTOCOL_VERSION,
                    "min_protocol_version": 1,
                    "capabilities": caps,
                }
            if path == "/api/v1/bridges":
                assert kwargs["params"] == {"project": "example", "local_only": "true"}
                return {
                    "version": 1,
                    "complete": True,
                    "sources": {},
                    "bridges": [{
                        "handle": "wt-example",
                        "worktree_id": "wt-example",
                        "session_id": "native-original",
                        "managed_session_id": session.session_id,
                        "status": "running",
                        "control": "managed",
                    }],
                }
            posts.append((path, body))
            response = api.request(method, path, json=body)
            if response.status_code >= 400:
                raise BridgeClientError(response.status_code, response.json().get("detail"))
            return response.json()

        monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)
        monkeypatch.setattr(cli, "_PROJECT_OVERRIDE", None)
        monkeypatch.setattr(cli, "_PROJECT_ROUTED", False)
        monkeypatch.setattr(client, "_request", request)
        monkeypatch.delenv("AGENT_WORKTREES_PROJECT_ROUTED", raising=False)
        argv = ["--json", "--project", "example", "stop", "--bridge", "native-original"]
        if write_version == 0:
            with pytest.raises(SystemExit) as refused:
                cli.main(argv)
            assert refused.value.code == 1
        else:
            cli.main(argv)

    payload = json.loads(capsys.readouterr().out)
    if write_version == 0:
        assert payload["session_id"] == session.session_id
        assert payload["native_session_id"] == "native-original"
        assert posts == []
    else:
        assert payload == {
            "session_id": session.session_id,
            "native_session_id": "native-original",
            "status": "stopped",
            "host_reclaimed": False,
        }
        assert posts == [(
            f"/api/v1/sessions/{session.session_id}/stop/exact",
            {"native_session_id": "native-original"},
        )]


def test_cli_stop_bridge_rejects_incompatible_flags_and_preserves_legacy_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad_argv in (
        ["stop", "--all-projects", "s1"],
        ["stop", "--bridge", "--grace", "5", "s1"],
        ["stop", "--bridge", "--reap-host", "s1"],
    ):
        with pytest.raises(SystemExit) as refused:
            cli.main(bad_argv)
        assert refused.value.code == 2

    # Managed bridge target refuses --bridge --force with exit code 2 and sends no POST.
    managed_client = Mock()
    managed_client.resolve_bridge.return_value = {
        "bridge": {
            "handle": "wt-example",
            "worktree_id": "wt-example",
            "session_id": "native-original",
            "managed_session_id": "managed-original",
            "status": "running",
            "control": "managed",
        },
    }
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: managed_client)
    monkeypatch.setattr(cli, "_PROJECT_OVERRIDE", None)
    monkeypatch.setattr(cli, "_PROJECT_ROUTED", False)
    monkeypatch.delenv("AGENT_WORKTREES_PROJECT_ROUTED", raising=False)
    with pytest.raises(SystemExit) as refused_force:
        cli.main(["--project", "example", "stop", "--bridge", "--force", "native-original"])
    assert refused_force.value.code == 2
    managed_client.stop_managed_exact.assert_not_called()

    mock_client = Mock()
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: mock_client)
    cli.main(["stop", "legacy-session-1"])
    mock_client.stop_session.assert_called_once_with(
        "legacy-session-1", force=False, reap_host=False,
    )


def test_cli_stop_bridge_enforces_shared_command_deadline_across_phases(
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    from types import SimpleNamespace

    from agent_bridge import bridge_stop_cli

    clock = SimpleNamespace(now=500.0)
    monkeypatch.setattr("agent_bridge.client_read_budget.time.monotonic", lambda: clock.now)

    # Case 1: slow resolution exhausts the entire budget before stop POST is sent.
    stop_called: list[Any] = []
    slow_client = Mock()

    def slow_resolve(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        clock.now += bridge_stop_cli._STOP_TIMEOUT_SECONDS + 1.0
        return {
            "bridge": {
                "session_id": "native-original",
                "managed_session_id": "managed-original",
            },
        }

    slow_client.resolve_bridge.side_effect = slow_resolve
    slow_client.stop_managed_exact.side_effect = lambda *a, **kw: stop_called.append((a, kw))
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: slow_client)
    monkeypatch.setattr(cli, "_PROJECT_OVERRIDE", None)
    monkeypatch.setattr(cli, "_PROJECT_ROUTED", False)
    monkeypatch.delenv("AGENT_WORKTREES_PROJECT_ROUTED", raising=False)
    with pytest.raises(SystemExit) as expired:
        cli.main(["--json", "--project", "example", "stop", "--bridge", "native-original"])
    assert expired.value.code == 1
    assert stop_called == []
    expired_payload = json.loads(capsys.readouterr().out)
    assert expired_payload["reason"] == "bridge_stop_unavailable"
    assert "deadline" in str(expired_payload["error"]).lower()

    # Case 2: resolution uses 12s; stop_managed_exact receives only the remaining 18s.
    seen_timeouts: list[float | None] = []
    partial_client = Mock()

    def partial_resolve(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        clock.now += 12.0
        return {
            "bridge": {
                "session_id": "native-original",
                "managed_session_id": "managed-original",
            },
        }

    def record_stop(
        session_id: str, native_session_id: str, *, request_timeout: float | None = None,
    ) -> dict[str, Any]:
        seen_timeouts.append(request_timeout)
        return {
            "session_id": session_id,
            "native_session_id": native_session_id,
            "status": "stopped",
            "host_reclaimed": False,
        }

    partial_client.resolve_bridge.side_effect = partial_resolve
    partial_client.stop_managed_exact.side_effect = record_stop
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: partial_client)
    cli.main(["--json", "--project", "example", "stop", "--bridge", "native-original"])
    assert seen_timeouts == [bridge_stop_cli._STOP_TIMEOUT_SECONDS - 12.0]
    ok_payload = json.loads(capsys.readouterr().out)
    assert ok_payload["status"] == "stopped"


def test_client_stop_managed_exact_normalizes_unstructured_http_500_via_real_request_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import urllib.error
    from email.message import Message

    client = BridgeClient("http://fixture", token="fixture")
    seen_urls: list[str] = []

    class _HealthResp:
        status = 200

        def __enter__(self) -> _HealthResp:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps({
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"managed_exact_stop": 1},
            }).encode("utf-8")

    def fake_open(req: Any, **_kwargs: Any) -> Any:
        seen_urls.append(req.full_url)
        if req.full_url.endswith("/health"):
            return _HealthResp()
        if req.full_url.endswith("/sessions/busy-one/stop/exact"):
            raise urllib.error.HTTPError(
                req.full_url,
                409,
                "Conflict",
                Message(),
                io.BytesIO(json.dumps({"detail": {"code": "native_stop_busy"}}).encode("utf-8")),
            )
        raise urllib.error.HTTPError(
            req.full_url,
            500,
            "Internal Server Error",
            Message(),
            io.BytesIO(b"<html>upstream proxy failure</html>"),
        )

    monkeypatch.setattr("agent_bridge.client_read_budget.open_response", fake_open)
    with pytest.raises(BridgeClientError) as refused:
        client.stop_managed_exact("managed-original", "native-original")
    assert refused.value.status == 502
    assert isinstance(refused.value.detail, dict)
    assert refused.value.detail["code"] == "native_stop_unconfirmed"

    with pytest.raises(BridgeClientError) as explicit_refusal:
        client.stop_managed_exact("busy-one", "native-original")
    assert explicit_refusal.value.status == 409
    assert explicit_refusal.value.detail == {"code": "native_stop_busy"}
    assert seen_urls == [
        "http://fixture/health",
        "http://fixture/api/v1/sessions/managed-original/stop/exact",
        "http://fixture/health",
        "http://fixture/api/v1/sessions/busy-one/stop/exact",
    ]
