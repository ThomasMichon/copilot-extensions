"""Focused tests for services/pr HttpMasterServer and LocalClient 202 refresh-hint."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests_service.http_master import HttpMasterConfig, HttpMasterServer
from agent_pull_requests_service.local_client import (
    PROTOCOL as REPOSITORY_PROTOCOL,
    LocalClient,
    LocalClientError,
    LocalRefreshHintUnsupported,
)


class _StubRefreshHintReader:
    def __init__(
        self,
        target: str,
        *,
        supported: bool = True,
        full: bool = False,
    ) -> None:
        self.target = target
        self.supported = supported
        self.full = full
        self.deadline: float | None = None
        self.hints: list[int] = []
        self.identity = {
            "namespace": "pr-master-ns",
            "provider": "azure-devops",
            "endpoint": "https://dev.azure.com/org",
            "account": "ado-acct",
            "repo": "Proj/Repo",
        }

    def capabilities(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "protocol": REPOSITORY_PROTOCOL,
            "namespace": "pr-master-ns",
            "repository_key": "a" * 64,
            "target": self.target,
            "identity": self.identity,
        }
        if self.supported:
            doc["refresh_hint"] = {
                "protocol": "agent-pull-requests.refresh-hint/v1",
                "supported": True,
                "max_pending": 128,
            }
        return doc

    def request(self, _operation: str, _payload: dict[str, Any]) -> dict[str, Any]:
        return {"identity": self.identity}

    def refresh_hint(self, *, number: int) -> dict[str, Any]:
        if not self.supported:
            raise LocalRefreshHintUnsupported("unsupported")
        if self.full:
            raise LocalClientError("refresh_hint_queue_full")
        coalesced = number in self.hints
        self.hints.append(number)
        return {
            "accepted": True,
            "coalesced": coalesced,
            "number": number,
            "pending": len(set(self.hints)),
            "target": self.target,
        }


def _post(url: str, body: dict[str, Any], token: str) -> tuple[int, dict[str, Any]]:
    scheme = "Bear" + "er "
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": scheme + token,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_http_master_refresh_hint_routes_and_error_mapping() -> None:
    cap = "cap-token-refresh-hint"
    reader = _StubRefreshHintReader("proj")
    server = HttpMasterServer(
        HttpMasterConfig(
            namespace="pr-master-ns",
            targets=("proj",),
            host="127.0.0.1",
            port=0,
            capability=cap,
            require_capability=True,
        ),
        lambda _t: reader,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_env = {
            "protocol": REPOSITORY_PROTOCOL,
            "namespace": "pr-master-ns",
            "repository_key": "a" * 64,
        }
        url = server.url + "/v1/repositories/proj/refresh-hint"

        # 1. Valid refresh hint -> 202 Accepted.
        status, doc = _post(url, {**base_env, "request": {"number": 42}}, cap)
        assert status == 202
        assert doc["result"] == {
            "accepted": True, "coalesced": False, "number": 42, "pending": 1, "target": "proj",
        }
        assert reader.hints == [42]

        # 2. Invalid request shapes (booleans, 0, negative, overflow, extra keys) -> 400.
        for bad_req in (
            {"number": True},
            {"number": False},
            {"number": 0},
            {"number": -3},
            {"number": 2_147_483_648},
            {"number": 42, "extra": "nope"},
            {},
        ):
            st, err = _post(url, {**base_env, "request": bad_req}, cap)
            assert st == 400
            assert err["error"] == "invalid_repository_request"

        # 3. Binding mismatch -> 409; extra/unsupported envelope keys (including expected_consumer) -> 400.
        st, err = _post(url, {**base_env, "repository_key": "b" * 64, "request": {"number": 42}}, cap)
        assert st == 409
        assert err["error"] == "repository_binding_mismatch"
        for bad_env in (
            {**base_env, "expected_consumer": "other", "request": {"number": 42}},
            {**base_env, "extra": "nope", "request": {"number": 42}},
        ):
            st, err = _post(url, bad_env, cap)
            assert st == 400
            assert err["error"] == "invalid_repository_request"

        # 4. Queue capacity overflow -> 429 refresh_hint_queue_full.
        reader.full = True
        st, err = _post(url, {**base_env, "request": {"number": 43}}, cap)
        assert st == 429
        assert err["error"] == "refresh_hint_queue_full"
        reader.full = False

        # 5. Unsupported local service -> 501 refresh_hint_unsupported.
        reader.supported = False
        st, err = _post(url, {**base_env, "request": {"number": 42}}, cap)
        assert st == 501
        assert err["error"] == "refresh_hint_unsupported"
    finally:
        server.close()


def test_local_client_refresh_hint_capability_gate_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    client = LocalClient(Path("/tmp/nonexistent.sock"), "ns-1", "proj")

    # Rejects booleans and out-of-range ints before touching the socket.
    for bad in (True, False, 0, -1, 2_147_483_648):
        with pytest.raises(LocalClientError, match="invalid_repository_request"):
            client.refresh_hint(number=bad)

    # Fails closed with LocalRefreshHintUnsupported when service omits capability.
    def fake_http_no_cap(_method: str, op: str, _body: Any = None) -> dict[str, Any]:
        assert op == "capabilities"
        return {
            "protocol": REPOSITORY_PROTOCOL,
            "namespace": "ns-1",
            "repository_key": "k" * 64,
            "continuing": True,
            "storage": "repository_cache_version:2",
            "forge_writes": False,
            "task_emissions": False,
        }

    monkeypatch.setattr(client, "_http", fake_http_no_cap)
    with pytest.raises(LocalRefreshHintUnsupported):
        client.refresh_hint(number=12)

    # Succeeds when advertised.
    calls: list[tuple[str, str, Any]] = []
    client2 = LocalClient(Path("/tmp/nonexistent.sock"), "ns-1", "proj")

    def fake_http_with_cap(method: str, op: str, body: Any = None) -> dict[str, Any]:
        calls.append((method, op, body))
        if op == "capabilities":
            return {
                "protocol": REPOSITORY_PROTOCOL,
                "namespace": "ns-1",
                "repository_key": "k" * 64,
                "continuing": True,
                "storage": "repository_cache_version:2",
                "forge_writes": False,
                "task_emissions": False,
                "refresh_hint": {
                    "protocol": "agent-pull-requests.refresh-hint/v1",
                    "supported": True,
                    "max_pending": 128,
                },
            }
        assert op == "refresh-hint"
        return {
            "protocol": REPOSITORY_PROTOCOL,
            "namespace": "ns-1",
            "repository_key": "k" * 64,
            "result": {"accepted": True, "coalesced": False, "number": 12, "pending": 1},
        }

    monkeypatch.setattr(client2, "_http", fake_http_with_cap)
    res = client2.refresh_hint(number=12)
    assert res == {"accepted": True, "coalesced": False, "number": 12, "pending": 1}
    assert calls[1][0] == "POST"
    assert calls[1][2]["request"] == {"number": 12}

    # Fails closed if reply repository_key does not match the selected binding.
    client3 = LocalClient(Path("/tmp/nonexistent.sock"), "ns-1", "proj")

    def fake_http_mismatch(_method: str, op: str, _body: Any = None) -> dict[str, Any]:
        if op == "capabilities":
            return {
                "protocol": REPOSITORY_PROTOCOL,
                "namespace": "ns-1",
                "repository_key": "k" * 64,
                "continuing": True,
                "storage": "repository_cache_version:2",
                "forge_writes": False,
                "task_emissions": False,
                "refresh_hint": {
                    "protocol": "agent-pull-requests.refresh-hint/v1",
                    "supported": True,
                    "max_pending": 128,
                },
            }
        return {
            "protocol": REPOSITORY_PROTOCOL,
            "namespace": "ns-1",
            "repository_key": "z" * 64,
            "result": {"accepted": True, "coalesced": False, "number": 12, "pending": 1},
        }

    monkeypatch.setattr(client3, "_http", fake_http_mismatch)
    with pytest.raises(LocalClientError, match="local binding/result differs"):
        client3.refresh_hint(number=12)
