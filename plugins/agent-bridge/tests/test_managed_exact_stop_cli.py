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
        assert posts == [(f"/api/v1/sessions/{session.session_id}/stop/exact", {"native_session_id": "native-original"})]


def test_cli_stop_bridge_rejects_incompatible_flags_and_preserves_legacy_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad_argv in (
        ["stop", "--all-projects", "s1"],
        ["stop", "--bridge", "--force", "s1"],
        ["stop", "--bridge", "--grace", "5", "s1"],
        ["stop", "--bridge", "--reap-host", "s1"],
    ):
        with pytest.raises(SystemExit) as refused:
            cli.main(bad_argv)
        assert refused.value.code == 2

    mock_client = Mock()
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: mock_client)
    cli.main(["stop", "legacy-session-1"])
    mock_client.stop_session.assert_called_once_with("legacy-session-1", force=False, reap_host=False)
