"""End-to-end tests for HttpMasterServer /v1/webhooks/<target> declarative action relays."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from agent_pull_requests.webhook_relay import (
    WEBHOOK_RELAY_SCHEMA,
    WebhookRelayConfig,
    WebhookRelayDispatcher,
)

from agent_pull_requests_service import http_master
from agent_pull_requests_service.http_master import HttpMasterConfig, HttpMasterServer
from agent_pull_requests_service.local_client import PROTOCOL as REPOSITORY_PROTOCOL
from agent_pull_requests_service.webhook_verify import WEBHOOK_PROTOCOL

_SHA = "c" * 40


def _hmac_hex(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


class _StubReader:
    def __init__(self, target: str) -> None:
        self.target = target
        self.deadline: float | None = None
        self.pings: list[tuple[str | None, str | None]] = []
        self.identity = {
            "namespace": "pr-master-ns",
            "provider": "github",
            "endpoint": "https://github.com",
            "account": "observer",
            "repo": "octocat/example",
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
        return {"accepted": True, "coalesced": False, "target": self.target}


class _MockGitHubReceiver:
    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(n) if n > 0 else b""
                owner.received.append(
                    {
                        "path": self.path,
                        "auth": self.headers.get("Authorization", ""),
                        "body": json.loads(raw.decode("utf-8")) if raw else {},
                    }
                )
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_port}"

    def __enter__(self) -> _MockGitHubReceiver:  # noqa: PYI034
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def test_http_master_webhook_relay_end_to_end() -> None:
    secret = "wh-relay-secret-123"
    fake_token = "gho_master_relay_token"
    reader = _StubReader("example")

    with _MockGitHubReceiver() as receiver:
        relay_cfg = WebhookRelayConfig.parse(
            {
                "schema": WEBHOOK_RELAY_SCHEMA,
                "version": 1,
                "rules": [
                    {
                        "id": "copilot-review-dispatch",
                        "target": "example",
                        "match": {
                            "event": "pull_request_review",
                            "actions": ["submitted"],
                            "actors": ["copilot-pull-request-reviewer[bot]"],
                            "review_states": ["approved", "commented"],
                            "base_branches": ["dev"],
                            "repository": "octocat/example",
                        },
                        "dispatch": {
                            "provider": "github",
                            "kind": "repository_dispatch",
                            "repository": "octocat/example",
                            "api_base": receiver.url,
                            "event_type": "maintainer-approval-review-submitted",
                            "payload_fields": ["pull_request_number", "head_sha"],
                            "cooldown_seconds": 60.0,
                        },
                    },
                    {
                        "id": "custom-ignored-event-relay",
                        "target": "example",
                        "match": {
                            "event": "deployment_status",
                            "actions": ["created"],
                            "repository": "octocat/example",
                        },
                        "dispatch": {
                            "provider": "github",
                            "kind": "repository_dispatch",
                            "repository": "octocat/example",
                            "api_base": receiver.url,
                            "event_type": "deployment-observed",
                            "payload_fields": ["event", "action"],
                            "cooldown_seconds": 0.0,
                        },
                    },
                ],
            },
            require_credential_command=False,
            allow_loopback_http=True,
        )
        dispatcher = WebhookRelayDispatcher(
            relay_cfg,
            token_provider=lambda _rule, _timeout: fake_token,
        )
        server = HttpMasterServer(
            HttpMasterConfig(
                namespace="pr-master-ns",
                targets=("example",),
                host="127.0.0.1",
                port=0,
                require_capability=False,
                webhook_secret=secret,
            ),
            lambda _t: reader,
            webhook_relay=dispatcher,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # 1. Matching pull_request_review wakes observer AND queues repository_dispatch.
            body = json.dumps(
                {
                    "action": "submitted",
                    "review": {
                        "id": 55,
                        "state": "commented",
                        "commit_id": _SHA,
                        "user": {
                            "login": "copilot-pull-request-reviewer[bot]",
                            "type": "Bot",
                        },
                    },
                    "pull_request": {
                        "number": 321,
                        "base": {"ref": "dev"},
                        "head": {"sha": _SHA},
                    },
                    "repository": {"full_name": "octocat/example"},
                    "sender": {"login": "copilot-pull-request-reviewer[bot]", "type": "Bot"},
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                server.url + "/v1/webhooks/example",
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "pull_request_review",
                    "X-GitHub-Delivery": "deliv-100",
                    "X-Hub-Signature-256": f"sha256={_hmac_hex(secret, body)}",
                },
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 202
                doc = json.loads(resp.read().decode("utf-8"))
                assert doc["protocol"] == WEBHOOK_PROTOCOL
                assert doc["accepted"] is True
                assert doc["relays"] == [
                    {
                        "rule_id": "copilot-review-dispatch",
                        "status": "queued",
                        "kind": "repository_dispatch",
                        "repository": "octocat/example",
                        "event_type": "maintainer-approval-review-submitted",
                    }
                ]
            assert reader.pings == [("pull_request_review", "deliv-100")]

            # 2. Invalid HMAC returns 401 and never relays.
            bad_req = urllib.request.Request(
                server.url + "/v1/webhooks/example",
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "pull_request_review",
                    "X-GitHub-Delivery": "deliv-bad",
                    "X-Hub-Signature-256": "sha256=" + ("0" * 64),
                },
            )
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(bad_req, timeout=5)
            assert exc.value.code == 401

            # 3. Non-matching actor still wakes observer, with no relays entry.
            human_body = json.dumps(
                {
                    "action": "submitted",
                    "review": {
                        "id": 56,
                        "state": "commented",
                        "commit_id": _SHA,
                        "user": {"login": "human-reviewer", "type": "User"},
                    },
                    "pull_request": {
                        "number": 321,
                        "base": {"ref": "dev"},
                        "head": {"sha": _SHA},
                    },
                    "repository": {"full_name": "octocat/example"},
                    "sender": {"login": "human-reviewer", "type": "User"},
                }
            ).encode("utf-8")
            human_req = urllib.request.Request(
                server.url + "/v1/webhooks/example",
                data=human_body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "pull_request_review",
                    "X-GitHub-Delivery": "deliv-101",
                    "X-Hub-Signature-256": f"sha256={_hmac_hex(secret, human_body)}",
                },
            )
            with urllib.request.urlopen(human_req, timeout=5) as resp:
                assert resp.status == 202
                human_doc = json.loads(resp.read().decode("utf-8"))
                assert "relays" not in human_doc

            # 4. Non-refresh event matched by relay rule is accepted (not dropped as ignored).
            dep_body = json.dumps(
                {"action": "created", "repository": {"full_name": "octocat/example"}}
            ).encode("utf-8")
            dep_req = urllib.request.Request(
                server.url + "/v1/webhooks/example",
                data=dep_body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "deployment_status",
                    "X-GitHub-Delivery": "deliv-102",
                    "X-Hub-Signature-256": f"sha256={_hmac_hex(secret, dep_body)}",
                },
            )
            with urllib.request.urlopen(dep_req, timeout=5) as resp:
                assert resp.status == 202
                dep_doc = json.loads(resp.read().decode("utf-8"))
                assert dep_doc["accepted"] is True
                assert dep_doc["ignored"] is False
                assert dep_doc["relays"][0]["rule_id"] == "custom-ignored-event-relay"

            assert dispatcher.drain(timeout=5.0)
        finally:
            server.close()
            dispatcher.close()
            thread.join(timeout=5)

    assert len(receiver.received) == 2
    by_event = {item["body"]["event_type"]: item for item in receiver.received}
    assert by_event["maintainer-approval-review-submitted"] == {
        "path": "/repos/octocat/example/dispatches",
        "auth": ("Bear" + "er ") + fake_token,
        "body": {
            "event_type": "maintainer-approval-review-submitted",
            "client_payload": {"pull_request_number": 321, "head_sha": _SHA},
        },
    }
    assert "deployment-observed" in by_event


def test_serve_master_cli_accepts_webhook_relay_config(tmp_path: Path) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    http_master.add_command(sub)
    relay_file = tmp_path / "relay.json"
    relay_file.write_text(
        json.dumps(
            {
                "schema": WEBHOOK_RELAY_SCHEMA,
                "version": 1,
                "rules": [
                    {
                        "id": "r1",
                        "target": "example",
                        "match": {
                            "event": "pull_request_review",
                            "repository": "octocat/example",
                        },
                        "dispatch": {
                            "provider": "github",
                            "kind": "repository_dispatch",
                            "repository": "octocat/example",
                            "event_type": "review-submitted",
                            "credential_command": [sys.executable, "-c", "print('tok')"],
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    ns = parser.parse_args(
        [
            "serve-master",
            "--socket",
            str(tmp_path / "local.sock"),
            "--namespace",
            "ns",
            "--target",
            "example",
            "--allow-loopback-unauthenticated",
            "--webhook-relay-config",
            str(relay_file),
        ]
    )
    assert ns.webhook_relay_config == relay_file


def test_http_master_returns_503_on_relay_saturation_and_preserves_partial_dedup() -> None:
    secret = "wh-sat-secret-123"
    reader = _StubReader("example")
    gate = threading.Event()
    entered = threading.Event()

    def slow_token(_rule: Any, _timeout: float) -> str:
        entered.set()
        gate.wait(timeout=5.0)
        return "gho_sat_tok"

    with _MockGitHubReceiver() as receiver:
        relay_cfg = WebhookRelayConfig.parse(
            {
                "schema": WEBHOOK_RELAY_SCHEMA,
                "version": 1,
                "max_concurrent_dispatches": 1,
                "max_queue_size": 2,
                "rules": [
                    {
                        "id": "rule-a",
                        "target": "example",
                        "match": {
                            "event": "pull_request_review",
                            "repository": "octocat/example",
                        },
                        "dispatch": {
                            "provider": "github",
                            "kind": "repository_dispatch",
                            "repository": "octocat/example",
                            "api_base": receiver.url,
                            "event_type": "event-a",
                            "cooldown_seconds": 0.0,
                        },
                    },
                    {
                        "id": "rule-b",
                        "target": "example",
                        "match": {
                            "event": "pull_request_review",
                            "repository": "octocat/example",
                        },
                        "dispatch": {
                            "provider": "github",
                            "kind": "repository_dispatch",
                            "repository": "octocat/example",
                            "api_base": receiver.url,
                            "event_type": "event-b",
                            "cooldown_seconds": 0.0,
                        },
                    },
                ],
            },
            require_credential_command=False,
            allow_loopback_http=True,
        )
        dispatcher = WebhookRelayDispatcher(relay_cfg, token_provider=slow_token)
        server = HttpMasterServer(
            HttpMasterConfig(
                namespace="pr-master-ns",
                targets=("example",),
                host="127.0.0.1",
                port=0,
                require_capability=False,
                webhook_secret=secret,
            ),
            lambda _t: reader,
            webhook_relay=dispatcher,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # First delivery puts rule-a into the single worker and rule-b into queue slot 1/2.
            body1 = json.dumps(
                {
                    "action": "submitted",
                    "pull_request": {"number": 1},
                    "repository": {"full_name": "octocat/example"},
                }
            ).encode()
            req1 = urllib.request.Request(
                server.url + "/v1/webhooks/example",
                data=body1,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "pull_request_review",
                    "X-GitHub-Delivery": "sat-1",
                    "X-Hub-Signature-256": f"sha256={_hmac_hex(secret, body1)}",
                },
            )
            with urllib.request.urlopen(req1, timeout=5) as resp:
                assert resp.status == 202
            assert entered.wait(timeout=5.0)

            # Second delivery hits partial admission: rule-a takes queue slot 2/2 (queued),
            # rule-b hits queue_full -> HTTP 503 with rule-a dedup AND observer ping preserved.
            body2 = json.dumps(
                {
                    "action": "submitted",
                    "pull_request": {"number": 2},
                    "repository": {"full_name": "octocat/example"},
                }
            ).encode()
            req2 = urllib.request.Request(
                server.url + "/v1/webhooks/example",
                data=body2,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "pull_request_review",
                    "X-GitHub-Delivery": "sat-2",
                    "X-Hub-Signature-256": f"sha256={_hmac_hex(secret, body2)}",
                },
            )
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(req2, timeout=5)
            assert exc.value.code == 503
            err_doc = json.loads(exc.value.read().decode("utf-8"))
            assert err_doc["error"] == "webhook_relay_unavailable"
            assert [(r["rule_id"], r["status"]) for r in err_doc["relays"]] == [
                ("rule-a", "queued"),
                ("rule-b", "queue_full"),
            ]
            assert ("pull_request_review", "sat-2") in reader.pings

            # Release worker; redelivering sat-2 deduplicates rule-a and queues rule-b -> 202.
            gate.set()
            assert dispatcher.drain(timeout=5.0)
            req2_retry = urllib.request.Request(
                server.url + "/v1/webhooks/example",
                data=body2,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "pull_request_review",
                    "X-GitHub-Delivery": "sat-2",
                    "X-Hub-Signature-256": f"sha256={_hmac_hex(secret, body2)}",
                },
            )
            with urllib.request.urlopen(req2_retry, timeout=5) as resp:
                assert resp.status == 202
                retry_doc = json.loads(resp.read().decode("utf-8"))
                assert [(r["rule_id"], r["status"]) for r in retry_doc["relays"]] == [
                    ("rule-a", "duplicate_delivery"),
                    ("rule-b", "queued"),
                ]
            assert dispatcher.drain(timeout=5.0)
        finally:
            gate.set()
            server.close()
            dispatcher.close()
            thread.join(timeout=5)

    assert len(receiver.received) == 4


def test_http_master_close_reports_unsettled_relay_and_handles_concurrent_shutdown() -> None:
    secret = "wh-close-secret-123"
    reader = _StubReader("example")
    gate = threading.Event()
    entered = threading.Event()

    def slow_token(_rule: Any, _timeout: float) -> str:
        entered.set()
        gate.wait(timeout=5.0)
        return "gho_close_tok"

    with _MockGitHubReceiver() as receiver:
        relay_cfg = WebhookRelayConfig.parse(
            {
                "schema": WEBHOOK_RELAY_SCHEMA,
                "version": 1,
                "max_concurrent_dispatches": 1,
                "rules": [
                    {
                        "id": "r-close",
                        "target": "example",
                        "match": {
                            "event": "pull_request_review",
                            "repository": "octocat/example",
                        },
                        "dispatch": {
                            "provider": "github",
                            "kind": "repository_dispatch",
                            "repository": "octocat/example",
                            "api_base": receiver.url,
                            "event_type": "close-test",
                            "cooldown_seconds": 0.0,
                        },
                    }
                ],
            },
            require_credential_command=False,
            allow_loopback_http=True,
        )
        server = HttpMasterServer(
            HttpMasterConfig(
                namespace="pr-master-ns",
                targets=("example",),
                host="127.0.0.1",
                port=0,
                require_capability=False,
                webhook_secret=secret,
                webhook_relay_config=relay_cfg,
            ),
            lambda _t: reader,
        )
        assert server._webhook_relay is not None
        server._webhook_relay._token_provider = slow_token
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            body = json.dumps(
                {
                    "action": "submitted",
                    "pull_request": {"number": 9},
                    "repository": {"full_name": "octocat/example"},
                }
            ).encode()
            req = urllib.request.Request(
                server.url + "/v1/webhooks/example",
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "pull_request_review",
                    "X-GitHub-Delivery": "close-1",
                    "X-Hub-Signature-256": f"sha256={_hmac_hex(secret, body)}",
                },
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 202
            assert entered.wait(timeout=5.0)

            # Bounded close() returns False when worker outlives shutdown timeout.
            assert server.close(relay_timeout=0.15) is False

            # Concurrent retry close() after worker unblocks settles cleanly (True).
            gate.set()
            results: list[bool] = []

            def _sig_close() -> None:
                results.append(server.close(relay_timeout=5.0))

            sig_thread = threading.Thread(target=_sig_close)
            sig_thread.start()
            main_settled = server.close(relay_timeout=5.0)
            sig_thread.join(timeout=5.0)
            assert main_settled is True
            assert results == [True]
        finally:
            gate.set()
            server.close(relay_timeout=5.0)
            thread.join(timeout=5)

    assert receiver.received == []
