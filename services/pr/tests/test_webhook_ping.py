"""Focused tests for Gateway webhook-ping HMAC verification and serve-master routes."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests_service.http_master import HttpMasterConfig, HttpMasterServer
from agent_pull_requests_service.local_client import (
    PROTOCOL as REPOSITORY_PROTOCOL,
)
from agent_pull_requests_service.local_client import LocalWebhookUnsupported
from agent_pull_requests_service.webhook_verify import (
    MAX_WEBHOOK_BYTES,
    WEBHOOK_PROTOCOL,
    classify_webhook_event,
    extract_webhook_event,
    verify_webhook_signature,
)


def _hmac_hex(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


class _StubWebhookReader:
    def __init__(self, target: str) -> None:
        self.target = target
        self.deadline: float | None = None
        self.pings: list[tuple[str | None, str | None]] = []
        self.identity = {
            "namespace": "pr-master-ns",
            "provider": "gitea",
            "endpoint": "https://forge.example",
            "account": "observer",
            "repo": "owner/project",
        }

    def capabilities(self) -> dict[str, Any]:
        return {
            "protocol": REPOSITORY_PROTOCOL,
            "namespace": "pr-master-ns",
            "repository_key": "a" * 64,
            "target": self.target,
            "identity": self.identity,
        }

    def request(self, _operation: str, _payload: dict[str, Any]) -> dict[str, Any]:
        return {"identity": self.identity}

    def webhook_ping(
        self, *, event: str | None = None, delivery_id: str | None = None,
    ) -> dict[str, Any]:
        self.pings.append((event, delivery_id))
        return {"accepted": True, "coalesced": len(self.pings) > 1, "target": self.target}


def test_verify_webhook_signature_github_and_gitea_and_fail_closed() -> None:
    secret = "test-webhook-secret-999"
    body = b'{"action":"synchronize","number":42}'
    digest = _hmac_hex(secret, body)

    assert verify_webhook_signature(body, {"X-Hub-Signature-256": f"sha256={digest}"}, secret)
    assert verify_webhook_signature(body, {"X-Gitea-Signature": digest}, secret)
    assert verify_webhook_signature(
        body,
        {"X-Hub-Signature-256": f"sha256={digest}", "X-Gitea-Signature": digest},
        secret,
    )
    # Fail closed on missing header, bad secret, wrong digest, malformed prefix, or spoofed dual header.
    assert not verify_webhook_signature(body, {}, secret)
    assert not verify_webhook_signature(body, {"X-Gitea-Signature": digest}, "")
    assert not verify_webhook_signature(body, {"X-Gitea-Signature": "0" * 64}, secret)
    assert not verify_webhook_signature(body, {"X-Hub-Signature-256": digest}, secret)
    assert not verify_webhook_signature(
        body,
        {"X-Hub-Signature-256": f"sha256={digest}", "X-Gitea-Signature": "0" * 64},
        secret,
    )

    assert extract_webhook_event({"X-Gitea-Event": "Pull_Request", "X-Gitea-Delivery": "d-1"}) == (
        "pull_request",
        "d-1",
    )
    assert classify_webhook_event("ping") == "ping"
    assert classify_webhook_event("pull_request") == "refresh"
    assert classify_webhook_event("pull_request_approved") == "refresh"
    assert classify_webhook_event("pull_request_rejected") == "refresh"
    assert classify_webhook_event("pull_request_comment") == "refresh"
    assert classify_webhook_event("pull_request_review") == "refresh"
    assert classify_webhook_event("star") == "ignore"


def test_http_master_webhook_routes_end_to_end() -> None:
    secret = "wh-secret-abc123"
    cap = "cap-token-xyz789"
    reader = _StubWebhookReader("project")
    server = HttpMasterServer(
        HttpMasterConfig(
            namespace="pr-master-ns",
            targets=("project",),
            host="127.0.0.1",
            port=0,
            capability=cap,
            require_capability=True,
            webhook_secret=secret,
        ),
        lambda _t: reader,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # 1. Valid Gitea PR webhook triggers wake -> 202 Accepted.
        body = b'{"action":"opened","number":7}'
        req = urllib.request.Request(
            server.url + "/v1/webhooks/project",
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Gitea-Event": "pull_request",
                "X-Gitea-Delivery": "gitea-deliv-1",
                "X-Gitea-Signature": _hmac_hex(secret, body),
            },
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 202
            doc = json.loads(resp.read().decode("utf-8"))
            assert doc["protocol"] == WEBHOOK_PROTOCOL
            assert doc["accepted"] is True
            assert doc["event"] == "pull_request"
        assert reader.pings == [("pull_request", "gitea-deliv-1")]

        # 1b. Gitea review event names (pull_request_approved/rejected/comment) wake observer.
        for idx, gitea_ev in enumerate(
            ("pull_request_approved", "pull_request_rejected", "pull_request_comment"), start=2,
        ):
            ev_body = json.dumps({"action": "reviewed", "number": 7}).encode("utf-8")
            ev_req = urllib.request.Request(
                server.url + "/v1/webhooks/project",
                data=ev_body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Gitea-Event": gitea_ev,
                    "X-Gitea-Delivery": f"gitea-deliv-{idx}",
                    "X-Gitea-Signature": _hmac_hex(secret, ev_body),
                },
            )
            with urllib.request.urlopen(ev_req, timeout=5) as resp:
                assert resp.status == 202
                ev_doc = json.loads(resp.read().decode("utf-8"))
                assert ev_doc["accepted"] is True and ev_doc["event"] == gitea_ev
        assert len(reader.pings) == 4

        # 2. Valid GitHub ping event returns 200 pong without waking a cycle.
        ping_body = b'{"zen":"keep it fast"}'
        req_ping = urllib.request.Request(
            server.url + "/v1/webhooks/project",
            data=ping_body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "ping",
                "X-Hub-Signature-256": f"sha256={_hmac_hex(secret, ping_body)}",
            },
        )
        with urllib.request.urlopen(req_ping, timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8"))["pong"] is True
        assert len(reader.pings) == 4

        # 3. Ignored event (e.g. star) returns 202 ignored without waking.
        star_body = b'{"action":"created"}'
        req_star = urllib.request.Request(
            server.url + "/v1/webhooks/project",
            data=star_body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "star",
                "X-Hub-Signature-256": f"sha256={_hmac_hex(secret, star_body)}",
            },
        )
        with urllib.request.urlopen(req_star, timeout=5) as resp:
            assert resp.status == 202
            assert json.loads(resp.read().decode("utf-8"))["ignored"] is True
        assert len(reader.pings) == 4

        # 4. Invalid signature -> 401; Origin -> 403; oversized -> 413; unknown target -> 403.
        for path, data, hdrs, expected_code in [
            (
                "/v1/webhooks/project",
                body,
                {"X-Gitea-Event": "pull_request", "X-Gitea-Signature": "0" * 64},
                401,
            ),
            (
                "/v1/webhooks/project",
                body,
                {
                    "Origin": "https://evil.example",
                    "X-Gitea-Event": "pull_request",
                    "X-Gitea-Signature": _hmac_hex(secret, body),
                },
                403,
            ),
            (
                "/v1/webhooks/other",
                body,
                {"X-Gitea-Event": "pull_request", "X-Gitea-Signature": _hmac_hex(secret, body)},
                403,
            ),
            (
                "/v1/webhooks/project",
                b"x" * (MAX_WEBHOOK_BYTES + 1),
                {"X-Gitea-Event": "pull_request", "X-Gitea-Signature": "0" * 64},
                413,
            ),
        ]:
            bad_req = urllib.request.Request(
                server.url + path, data=data, method="POST", headers=hdrs,
            )
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(bad_req, timeout=5)
            assert exc.value.code == expected_code

        # 5. Capability-authenticated /v1/repositories/project/webhook-ping -> 202 Accepted.
        scheme = "Bear" + "er "
        env_body = json.dumps(
            {
                "protocol": REPOSITORY_PROTOCOL,
                "namespace": "pr-master-ns",
                "repository_key": "a" * 64,
                "request": {"event": "pull_request_review", "delivery_id": "m2m-1"},
            }
        ).encode("utf-8")
        cap_req = urllib.request.Request(
            server.url + "/v1/repositories/project/webhook-ping",
            data=env_body,
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": scheme + cap},
        )
        with urllib.request.urlopen(cap_req, timeout=5) as resp:
            assert resp.status == 202
            cap_doc = json.loads(resp.read().decode("utf-8"))
            assert cap_doc["result"]["accepted"] is True
            assert cap_doc["result"]["coalesced"] is True
        assert reader.pings[-1] == ("pull_request_review", "m2m-1")

        # 6. Invalid webhook-ping request fields (empty/oversized/non-printable) -> 400 (not 503).
        for bad_req_payload in [
            {"event": ""},
            {"event": "a" * 65},
            {"event": "pull\nrequest"},
            {"delivery_id": ""},
            {"delivery_id": "d" * 129},
        ]:
            bad_env = json.dumps(
                {
                    "protocol": REPOSITORY_PROTOCOL,
                    "namespace": "pr-master-ns",
                    "repository_key": "a" * 64,
                    "request": bad_req_payload,
                }
            ).encode("utf-8")
            inv_req = urllib.request.Request(
                server.url + "/v1/repositories/project/webhook-ping",
                data=bad_env,
                method="POST",
                headers={"Content-Type": "application/json", "Authorization": scheme + cap},
            )
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(inv_req, timeout=5)
            assert exc.value.code == 400
    finally:
        server.close()
        thread.join(timeout=5)


def test_http_master_legacy_peer_without_wake_support_returns_501() -> None:
    secret = "wh-secret-legacy"
    cap = "cap-token-legacy"

    class _LegacyReader(_StubWebhookReader):
        def webhook_ping(
            self, *, event: str | None = None, delivery_id: str | None = None,
        ) -> dict[str, Any]:
            raise LocalWebhookUnsupported("legacy peer lacks webhook_ping")

    server = HttpMasterServer(
        HttpMasterConfig(
            namespace="pr-master-ns",
            targets=("project",),
            host="127.0.0.1",
            port=0,
            capability=cap,
            require_capability=True,
            webhook_secret=secret,
        ),
        lambda _t: _LegacyReader("project"),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        body = b'{"action":"opened"}'
        req_wh = urllib.request.Request(
            server.url + "/v1/webhooks/project",
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Gitea-Event": "pull_request",
                "X-Gitea-Signature": _hmac_hex(secret, body),
            },
        )
        with pytest.raises(urllib.error.HTTPError) as exc1:
            urllib.request.urlopen(req_wh, timeout=5)
        assert exc1.value.code == 501

        scheme = "Bear" + "er "
        env_body = json.dumps(
            {
                "protocol": REPOSITORY_PROTOCOL,
                "namespace": "pr-master-ns",
                "repository_key": "a" * 64,
                "request": {"event": "pull_request"},
            }
        ).encode("utf-8")
        req_cap = urllib.request.Request(
            server.url + "/v1/repositories/project/webhook-ping",
            data=env_body,
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": scheme + cap},
        )
        with pytest.raises(urllib.error.HTTPError) as exc2:
            urllib.request.urlopen(req_cap, timeout=5)
        assert exc2.value.code == 501
    finally:
        server.close()
        thread.join(timeout=5)


def test_http_master_unconfigured_webhook_returns_404() -> None:
    reader = _StubWebhookReader("project")
    server = HttpMasterServer(
        HttpMasterConfig(
            namespace="pr-master-ns",
            targets=("project",),
            host="127.0.0.1",
            port=0,
            require_capability=False,
        ),
        lambda _t: reader,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        req = urllib.request.Request(
            server.url + "/v1/webhooks/project", data=b"{}", method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req, timeout=5)
        assert exc.value.code == 404
    finally:
        server.close()
        thread.join(timeout=5)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux private local ingress required")
def test_local_client_webhook_ping_over_real_ingress_new_and_legacy_peer(tmp_path: Path) -> None:
    if sys.platform != "linux":
        return
    from agent_pull_requests.repository_contract import RepositoryIdentity
    from agent_pull_requests.repository_projection import RepositoryProjection
    from agent_pull_requests.watch_gateway import WatchGateway, WatchScopeBinding
    from agent_pull_requests.watch_local import LocalIngress
    from agent_pull_requests.watch_replay import ConsumerScope
    from agent_pull_requests.watch_replay_store import ReplayStore

    from agent_pull_requests_service.local_client import LocalClient

    async def scenario() -> None:
        now = int(time.time())
        identity = RepositoryIdentity(
            namespace="ns-unix",
            provider="gitea",
            endpoint="https://forge.example",
            account="observer",
            repo="owner/project",
        )
        loc_scope = ConsumerScope("consumer-1", identity.key, "owner/project")

        # 1. Modern peer advertises webhook_ping and accepts bound POST -> 202.
        store_new = ReplayStore(
            tmp_path / "new",
            "ns-unix",
            clock=lambda: now,
            repository_cache=True,
            repository_continuing=True,
            repository_activity=True,
        )
        proj_new = RepositoryProjection(store_new, (identity,))
        wakes: list[str] = []

        def record_wake(target: str) -> dict[str, Any]:
            wakes.append(target)
            return {"accepted": True, "coalesced": False, "target": target}

        gw_new = WatchGateway(
            store_new,
            fleet=None,
            gateway=None,
            slot=None,
            bindings=(WatchScopeBinding("caller-1", "project", loc_scope),),
            local=True,
            repositories=proj_new,
            on_wake=record_wake,
        )
        with tempfile.TemporaryDirectory(prefix="aprwh-") as sock_dir:
            sock_path = Path(sock_dir) / "new.sock"
            ingress = LocalIngress(
                path=sock_path,
                namespace="ns-unix",
                peers=((os.getuid(), "caller-1"),),
                handler=gw_new.handle_local,
                operation_seconds=30,
            )
            stop = asyncio.Event()
            task = asyncio.create_task(ingress.run(stop))
            try:
                await asyncio.wait_for(ingress.connected.wait(), timeout=5.0)
                client = LocalClient(sock_path, "ns-unix", "project")
                result = await asyncio.to_thread(
                    client.webhook_ping, event="pull_request", delivery_id="unix-1",
                )
                assert client.webhook_ping_supported is True
                assert result == {"accepted": True, "coalesced": False, "target": "project"}
                assert wakes == ["project"]
            finally:
                stop.set()
                await task

        # 2. Legacy peer omits webhook_ping capability -> explicit LocalWebhookUnsupported.
        store_old = ReplayStore(
            tmp_path / "old",
            "ns-unix",
            clock=lambda: now,
            repository_cache=True,
            repository_continuing=True,
            repository_activity=True,
        )
        proj_old = RepositoryProjection(store_old, (identity,))
        gw_old = WatchGateway(
            store_old,
            fleet=None,
            gateway=None,
            slot=None,
            bindings=(WatchScopeBinding("caller-1", "project", loc_scope),),
            local=True,
            repositories=proj_old,
            on_wake=None,
        )
        with tempfile.TemporaryDirectory(prefix="aprwh-") as sock_dir:
            sock_path = Path(sock_dir) / "old.sock"
            ingress = LocalIngress(
                path=sock_path,
                namespace="ns-unix",
                peers=((os.getuid(), "caller-1"),),
                handler=gw_old.handle_local,
                operation_seconds=30,
            )
            stop = asyncio.Event()
            task = asyncio.create_task(ingress.run(stop))
            try:
                await asyncio.wait_for(ingress.connected.wait(), timeout=5.0)
                client = LocalClient(sock_path, "ns-unix", "project")
                with pytest.raises(LocalWebhookUnsupported):
                    await asyncio.to_thread(client.webhook_ping, event="pull_request")
                assert client.webhook_ping_supported is False
            finally:
                stop.set()
                await task

    asyncio.run(scenario())
