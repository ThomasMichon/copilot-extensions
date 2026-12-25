"""Tests for opt-in upstream-master federation in agent-pull-requests."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fleet_manager.gateway_service_channel import BODY_BYTES
from fleet_manager.gateway_service_handler import BoundedServiceResponse, RequestLifetime
from fleet_manager.local_service_handler import LocalCallerContext, LocalServiceRequest

from agent_pull_requests import __main__ as cli_main
from agent_pull_requests import repository_gateway, watch_entry
from agent_pull_requests.master_federation import (
    SCHEMA,
    MasterClient,
    MasterConfig,
    MasterUnavailableError,
    discover_master_config,
    federated_fetch,
    load_master_config,
)
from agent_pull_requests.repository_contract import PROTOCOL as REPOSITORY_PROTOCOL
from agent_pull_requests.repository_contract import RepositoryIdentity
from agent_pull_requests.repository_projection import RepositoryProjection
from agent_pull_requests.watch_contract import PRSnapshot
from agent_pull_requests.watch_daemon import WatchDaemon
from agent_pull_requests.watch_gateway import WatchGateway, WatchScopeBinding
from agent_pull_requests.watch_provider import decode_snapshot
from agent_pull_requests.watch_replay import ConsumerScope
from agent_pull_requests.watch_replay_store import ReplayStore


class _FakeRepositoryGatewayServer:
    """In-process loopback HTTP server speaking the shipped /v1/repositories/* wire contract."""

    def __init__(self, *, required_auth: str | None = None) -> None:
        self.required_auth = required_auth
        self.received_headers: list[dict[str, str]] = []
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []
        self.now = int(time.time())
        self.namespace = "ns-test"
        self.repo_key = "1" * 64
        self.identity_repo = "owner/sample"
        self.identity_provider = "github"
        self.identity_endpoint = "https://api.github.com"
        self.query_identity_override: dict[str, Any] | None = None
        self.extra_repos: list[dict[str, Any]] = []
        self.malformed_list_next = False
        self.fail_list_next = False
        self.inventory_outcome = "complete"
        self.inventory_observed_at = self.now
        self.pr_observed_at = self.now
        self.pr_state = "open"
        self.merged = False
        self.head_sha = "a" * 40
        self.reviews: list[dict[str, Any]] = []
        self.reviews_complete: bool | None = True
        self.review_decision: str | None = None
        self.redirect_next = False
        self.oversized_next = False
        self.slow_stream_next = False
        self.refresh_hint_supported = False
        server_ref = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _check_auth(self) -> bool:
                server_ref.received_headers.append(
                    {k.lower(): v for k, v in self.headers.items()}
                )
                if server_ref.required_auth is not None:
                    if self.headers.get("Authorization") != server_ref.required_auth:
                        self.send_response(403)
                        self.end_headers()
                        self.wfile.write(b'{"error":"unauthorized"}')
                        return False
                return True

            def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if not self._check_auth():
                    return
                if server_ref.slow_stream_next:
                    server_ref.slow_stream_next = False
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    for _ in range(100):
                        try:
                            self.wfile.write(b" ")
                            self.wfile.flush()
                        except OSError:
                            return
                        time.sleep(0.08)
                    return
                if server_ref.redirect_next:
                    server_ref.redirect_next = False
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1/evil")
                    self.end_headers()
                    return
                server_ref.requests.append(("GET", self.path, None))
                if self.path == "/v1/repositories":
                    if server_ref.fail_list_next:
                        server_ref.fail_list_next = False
                        self._send_json({"error": "unavailable"}, status=503)
                        return
                    if server_ref.malformed_list_next:
                        server_ref.malformed_list_next = False
                        self._send_json({"error": "not_ready"}, status=200)
                        return
                    repos = [
                        {
                            "target": "sample-repo",
                            "identity": {
                                "namespace": server_ref.namespace,
                                "provider": server_ref.identity_provider,
                                "endpoint": server_ref.identity_endpoint,
                                "account": "reviewer-a",
                                "repo": server_ref.identity_repo,
                            },
                            "inventory": {
                                "outcome": server_ref.inventory_outcome,
                                "observed_at": server_ref.inventory_observed_at,
                            },
                            "known_members": 1,
                        },
                        *server_ref.extra_repos,
                    ]
                    self._send_json(
                        {
                            "protocol": REPOSITORY_PROTOCOL,
                            "namespace": server_ref.namespace,
                            "repositories": repos,
                        }
                    )
                    return
                if self.path == "/v1/repositories/sample-repo/capabilities":
                    cap_doc: dict[str, Any] = {
                        "protocol": REPOSITORY_PROTOCOL,
                        "namespace": server_ref.namespace,
                        "repository_key": server_ref.repo_key,
                        "target": "sample-repo",
                        "identity": {
                            "namespace": server_ref.namespace,
                            "provider": server_ref.identity_provider,
                            "endpoint": server_ref.identity_endpoint,
                            "account": "reviewer-a",
                            "repo": server_ref.identity_repo,
                        },
                    }
                    if server_ref.refresh_hint_supported:
                        cap_doc["refresh_hint"] = {
                            "protocol": "agent-pull-requests.refresh-hint/v1",
                            "supported": True,
                            "max_pending": 128,
                        }
                    self._send_json(cap_doc)
                    return
                if self.path == "/v1/repositories/added-repo/capabilities":
                    self._send_json(
                        {
                            "protocol": REPOSITORY_PROTOCOL,
                            "namespace": server_ref.namespace,
                            "repository_key": "2" * 64,
                            "target": "added-repo",
                            "identity": {
                                "namespace": server_ref.namespace,
                                "provider": "github",
                                "endpoint": "https://api.github.com",
                                "account": "reviewer-a",
                                "repo": "owner/added",
                            },
                        }
                    )
                    return
                self._send_json({"error": "not_found"}, status=404)

            def do_POST(self) -> None:
                if not self._check_auth():
                    return
                if server_ref.oversized_next:
                    server_ref.oversized_next = False
                    blob = b"x" * (1_048_576 + 64)
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(blob)))
                    self.end_headers()
                    self.wfile.write(blob)
                    return
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                body = json.loads(raw.decode("utf-8")) if raw else {}
                server_ref.requests.append(("POST", self.path, body))
                assert body.get("protocol") == REPOSITORY_PROTOCOL
                assert body.get("namespace") == server_ref.namespace
                req = body.get("request") or {}
                if self.path.endswith("/refresh-hint"):
                    self._send_json(
                        {
                            "protocol": REPOSITORY_PROTOCOL,
                            "namespace": server_ref.namespace,
                            "repository_key": server_ref.repo_key,
                            "target": "sample-repo",
                            "result": {
                                "accepted": True,
                                "number": req.get("number"),
                            },
                        },
                        status=202,
                    )
                    return
                if self.path == "/v1/repositories/sample-repo/query":
                    num = req.get("number", 42)
                    pulls = []
                    if num == 42:
                        pulls.append(
                            {
                                "number": 42,
                                "member": not server_ref.merged,
                                "observed_at": server_ref.pr_observed_at,
                                "error": "",
                                "facts": {
                                    "provider": server_ref.identity_provider,
                                    "pr_state": server_ref.pr_state,
                                    "merged": server_ref.merged,
                                    "head_sha": server_ref.head_sha,
                                    "base_ref": "main",
                                    "base_sha": "b" * 40,
                                    "mergeable": True,
                                    "checks_state": "success",
                                    "title": "Federated sample PR",
                                    "draft": False,
                                    "reviews": list(server_ref.reviews),
                                    "reviews_complete": server_ref.reviews_complete,
                                    **(
                                        {"review_decision": server_ref.review_decision}
                                        if server_ref.review_decision is not None
                                        else {}
                                    ),
                                    "updated_at": "2026-12-11T08:00:00Z",
                                },
                            }
                        )
                    self._send_json(
                        {
                            "protocol": REPOSITORY_PROTOCOL,
                            "namespace": server_ref.namespace,
                            "repository_key": server_ref.repo_key,
                            "target": "sample-repo",
                            "result": {
                                "identity": server_ref.query_identity_override or {
                                    "namespace": server_ref.namespace,
                                    "provider": server_ref.identity_provider,
                                    "endpoint": server_ref.identity_endpoint,
                                    "account": "reviewer-a",
                                    "repo": server_ref.identity_repo,
                                },
                                "inventory": {
                                    "outcome": server_ref.inventory_outcome,
                                    "observed_at": server_ref.inventory_observed_at,
                                    "pages": 1,
                                    "error": "",
                                    "last_complete_at": server_ref.inventory_observed_at,
                                },
                                "pulls": pulls,
                                "more": False,
                                "cursor": 7,
                                "now": server_ref.now,
                            },
                        }
                    )
                    return
                if self.path == "/v1/repositories/added-repo/query":
                    self._send_json({
                        "protocol": REPOSITORY_PROTOCOL, "namespace": server_ref.namespace,
                        "repository_key": "2" * 64, "target": "added-repo",
                        "result": {
                            "identity": {
                                "namespace": server_ref.namespace, "provider": "github",
                                "endpoint": "https://api.github.com", "account": "reviewer-a",
                                "repo": "owner/added",
                            },
                            "inventory": {
                                "outcome": "complete", "observed_at": server_ref.now,
                                "pages": 1, "error": "", "last_complete_at": server_ref.now,
                            },
                            "pulls": [{
                                "number": 9, "member": True, "observed_at": server_ref.now,
                                "error": "",
                                "facts": {
                                    "provider": "github", "pr_state": "open", "merged": False,
                                    "head_sha": "d" * 40, "base_ref": "main", "base_sha": "e" * 40,
                                    "mergeable": True, "checks_state": "success",
                                    "title": "Added repo PR", "draft": False, "reviews": [],
                                    "reviews_complete": True, "updated_at": "2026-12-11T08:00:00Z",
                                },
                            }],
                            "more": False, "cursor": 1, "now": server_ref.now,
                        },
                    })
                    return
                if self.path == "/v1/repositories/sample-repo/worklists":
                    self._send_json(
                        {
                            "protocol": REPOSITORY_PROTOCOL,
                            "namespace": server_ref.namespace,
                            "repository_key": server_ref.repo_key,
                            "target": "sample-repo",
                            "result": {
                                "protocol": "agent-pull-requests.repository-worklists/v1",
                                "counts": {
                                    "actionable": 1, "waiting": 0, "unavailable": 0, "none": 0,
                                },
                                "total": 1,
                            },
                        }
                    )
                    return
                if self.path == "/v1/repositories/sample-repo/next-actions":
                    self._send_json(
                        {
                            "protocol": REPOSITORY_PROTOCOL,
                            "namespace": server_ref.namespace,
                            "repository_key": server_ref.repo_key,
                            "target": "sample-repo",
                            "result": {
                                "protocol": "agent-pull-requests.repository-next-actions/v1",
                                "actions": [{"pr": 42, "action": "initial_verdict"}],
                            },
                        }
                    )
                    return
                if self.path == "/v1/repositories/sample-repo/audit":
                    self._send_json(
                        {
                            "protocol": REPOSITORY_PROTOCOL,
                            "namespace": server_ref.namespace,
                            "repository_key": server_ref.repo_key,
                            "target": "sample-repo",
                            "result": {"pr": 42, "status": "actionable"},
                        }
                    )
                    return
                self._send_json({"error": "not_found"}, status=404)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def _write_config(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, 0o600)
    return path


def test_real_shipped_repository_gateway_interoperability(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """MasterClient and CLI interoperate end-to-end with the actual shipped WatchGateway."""
    now = int(time.time())
    store = ReplayStore(
        tmp_path, "ns-real", clock=lambda: float(now),
        repository_cache=True, repository_continuing=True, repository_activity=True,
    )
    store.provision()
    identity = RepositoryIdentity(
        "ns-real", "github", "https://api.github.com", "reviewer-a", "owner/real",
    )
    projection = RepositoryProjection(store, (identity,))

    def _make_snap(num: int, *, reviews: list[dict[str, Any]] | None = None) -> PRSnapshot:
        return decode_snapshot(
            {
                "schema": "agent-worktrees.pr-snapshot", "version": 1, "provider": "github",
                "api_base": "https://api.github.com", "repo": "owner/real", "pr": num,
                "pr_state": "open", "merged": False, "head_sha": "a" * 40, "base_ref": "main",
                "base_sha": "b" * 40, "mergeable": True, "checks_state": "success",
                "checks_complete": True, "title": f"Real gateway PR {num}", "draft": False,
                "author": "author-a", "reviews": reviews or [], "reviews_complete": True,
                "updated_at": "2026-12-11T08:05:00Z",
            },
            "owner/real", num,
        )

    projection.apply(
        {identity.key: {"outcome": "complete", "numbers": [77, 78], "pages": 1, "error": ""}},
        {
            (identity.key, "owner/real", 77): _make_snap(77),
            (identity.key, "owner/real", 78): _make_snap(78),
        },
        expires_at=now + 60,
    )
    gateway = WatchGateway(
        store,
        fleet=None,
        gateway=None,
        slot=None,
        local=True,
        repositories=projection,
        bindings=(
            WatchScopeBinding(
                principal="reader-a",
                target="real-repo",
                scope=ConsumerScope("local-reader", identity.key, "owner/real"),
            ),
        ),
    )

    class _GatewayBridge(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _dispatch(self, method: str) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length else b""
            headers = tuple((k.lower(), v) for k, v in self.headers.items())
            req = LocalServiceRequest(
                method=method,
                target=self.path,
                headers=headers,
                body=body,
                context=LocalCallerContext(
                    namespace="ns-real", principal="reader-a", expires_at=now + 60,
                ),
                response_limit=BODY_BYTES,
                lifetime=RequestLifetime(),
            )
            resp = asyncio.run(repository_gateway.handle(gateway, req))
            if not isinstance(resp, BoundedServiceResponse):
                raise AssertionError(f"unexpected response type: {type(resp)!r}")
            self.send_response(resp.status)
            for name, val in resp.headers:
                self.send_header(name, val)
            self.send_header("Content-Length", str(len(resp.body)))
            self.end_headers()
            self.wfile.write(resp.body)

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _GatewayBridge)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}"
        cfg_path = _write_config(
            tmp_path / "real-master.json",
            {"schema": SCHEMA, "version": 1, "url": url},
        )
        client = MasterClient(MasterConfig(url=url), clock=lambda: float(now))
        listing = client.list_repositories()
        assert listing["protocol"] == REPOSITORY_PROTOCOL
        assert listing["repositories"][0]["target"] == "real-repo"
        snap_out, status_out = client.fetch_pr("owner/real", 77)
        assert snap_out.head_sha == "a" * 40
        assert snap_out.review_decision == ""
        assert status_out["source"] == "master"
        assert status_out["repo"] == "owner/real"
        audit_doc = client.audit("real-repo", {"number": 77, "reviewer": "reviewer-a"})
        assert audit_doc["pull"]["number"] == 77

        # CLI query and subscription lifecycle with --exclude-author against real WatchGateway.
        rc = cli_main.main(
            ["master", "query", "--target", "real-repo", "--exclude-author", "AUTHOR-A",
             "--master-config", str(cfg_path), "--json"]
        )
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["pulls"] == []

        rc = cli_main.main(
            ["master", "subscribe", "--target", "real-repo", "--request-id", "sub-cli-1",
             "--ttl", "600", "--exclude-author", "maintainer-b",
             "--master-config", str(cfg_path), "--json"]
        )
        assert rc == 0
        sub_doc = json.loads(capsys.readouterr().out)
        reg_id = sub_doc["subscription"]["registration_id"]
        assert sub_doc["subscription"]["request"]["exclude_authors"] == ["maintainer-b"]
        assert [p["number"] for p in sub_doc["baseline"]["pulls"]] == [77, 78]

        rc = cli_main.main(
            ["master", "inspect-request", "--target", "real-repo", "--request-id", "sub-cli-1",
             "--master-config", str(cfg_path), "--json"]
        )
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["subscription"]["registration_id"] == reg_id

        rc = cli_main.main(
            ["master", "inspect", "--target", "real-repo", "--registration-id", reg_id,
             "--master-config", str(cfg_path), "--json"]
        )
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["status"] == "active"

        rc = cli_main.main(
            ["master", "events", "--target", "real-repo", "--registration-id", reg_id,
             "--master-config", str(cfg_path), "--json"]
        )
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["events"] == []

        rc = cli_main.main(
            ["master", "cancel", "--target", "real-repo", "--registration-id", reg_id,
             "--master-config", str(cfg_path), "--json"]
        )
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["status"] == "cancelled"

        # Mixed-version negotiation: legacy master without author_exclusions refuses before POST.
        legacy = _FakeRepositoryGatewayServer()
        try:
            legacy_client = MasterClient(
                MasterConfig(url=legacy.url, targets={"owner/sample": "sample-repo"}),
                clock=lambda: float(legacy.now),
            )
            with pytest.raises(MasterUnavailableError) as exc_info:
                legacy_client.query("sample-repo", {"exclude_authors": ["maintainer-b"]})
            assert exc_info.value.code == "master_author_exclusions_unsupported"
            assert not any(m == "POST" for m, _, _ in legacy.requests)
        finally:
            legacy.close()

        # CLI worklists (--role author and paginated --role reviewer with --cursor).
        rc = cli_main.main(
            ["master", "worklists", "--target", "real-repo", "--role", "author",
             "--master-config", str(cfg_path), "--json"]
        )
        assert rc == 0
        author_wl = json.loads(capsys.readouterr().out)
        assert author_wl["role"] == "author"

        rc = cli_main.main(
            ["master", "worklists", "--target", "real-repo", "--role", "reviewer",
             "--reviewer", "reviewer-a", "--limit", "1",
             "--master-config", str(cfg_path), "--json"]
        )
        assert rc == 0
        wl_p1 = json.loads(capsys.readouterr().out)
        assert wl_p1["more"] is True
        rc = cli_main.main(
            ["master", "worklists", "--target", "real-repo", "--role", "reviewer",
             "--reviewer", "reviewer-a", "--after", str(wl_p1["next_after"]),
             "--limit", "1", "--cursor", wl_p1["cursor"],
             "--master-config", str(cfg_path), "--json"]
        )
        assert rc == 0
        wl_p2 = json.loads(capsys.readouterr().out)
        assert wl_p2["returned"] == 1

        # CLI next-actions paginated second page using --cursor.
        rc = cli_main.main(
            ["master", "next-actions", "--target", "real-repo", "--reviewer", "reviewer-a",
             "--limit", "1", "--master-config", str(cfg_path), "--json"]
        )
        assert rc == 0
        na_p1 = json.loads(capsys.readouterr().out)
        assert na_p1["more"] is True
        rc = cli_main.main(
            ["master", "next-actions", "--target", "real-repo", "--reviewer", "reviewer-a",
             "--after", str(na_p1["next_after"]), "--limit", "1", "--cursor", na_p1["cursor"],
             "--master-config", str(cfg_path), "--json"]
        )
        assert rc == 0
        na_p2 = json.loads(capsys.readouterr().out)
        assert len(na_p2["next_actions"]) == 1

        # Prove real shipped WatchGateway review update fires review_changed via fingerprints.
        fired: list[Any] = []
        sig = threading.Event()
        def _on_review(ev: Any) -> int:
            fired.append(ev)
            sig.set()
            return 0

        daemon = WatchDaemon(
            fetch=federated_fetch(
                client, lambda *_: (_ for _ in ()).throw(AssertionError("forge")),
            ),
            notify=_on_review, poll_interval=0.05, idle_exit=0.5, persist=False,
        )
        try:
            reg = daemon.compute(
                "register",
                {
                    "repo": "owner/real", "number": 77, "subscriber_id": "sub-real-review",
                    "until": ["review_changed"],
                    "notify": {"kind": "command", "argv": [sys.executable, "-c", "pass"]},
                },
            )
            assert reg.get("registered") is True
            time.sleep(0.15)
            assert not sig.is_set()
            updated = _make_snap(
                77,
                reviews=[{
                    "id": 50, "state": "APPROVED", "user": "reviewer-a",
                    "commit_id": "a" * 40, "dismissed": False,
                    "submitted_at": "2026-12-11T08:10:00Z",
                }],
            )
            inv_ok = {
                identity.key: {
                    "outcome": "complete", "numbers": [77, 78], "pages": 1, "error": "",
                },
            }
            projection.apply(
                inv_ok, {(identity.key, "owner/real", 77): updated}, expires_at=now + 60,
            )
            assert sig.wait(timeout=3.0)
            assert "review_changed" in fired[0].transitions
        finally:
            daemon.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_load_master_config_validation(tmp_path: Path) -> None:
    cfg_path = _write_config(
        tmp_path / "master.json",
        {
            "schema": SCHEMA,
            "version": 1,
            "url": "https://gateway.example.test/pr-master/",
            "credential_command": [sys.executable, "-c", "print('tok')"],
            "max_age_seconds": 900,
            "discovery_ttl_seconds": 60,
            "targets": {"Owner/Sample": "sample-repo"},
        },
    )
    cfg = load_master_config(cfg_path)
    assert cfg.url == "https://gateway.example.test/pr-master"
    assert cfg.targets == {"owner/sample": "sample-repo"}
    assert cfg.max_age_seconds == 900
    assert cfg.discovery_ttl_seconds == 60

    bad_https = _write_config(
        tmp_path / "bad.json",
        {"schema": SCHEMA, "version": 1, "url": "https://gateway.example.test/pr-master"},
    )
    with pytest.raises(ValueError, match="credential_command"):
        load_master_config(bad_https)

    bad_http = _write_config(
        tmp_path / "bad-http.json",
        {"schema": SCHEMA, "version": 1, "url": "http://gateway.example.test/pr-master"},
    )
    with pytest.raises(ValueError, match="https://"):
        load_master_config(bad_http)

    bad_extra = _write_config(
        tmp_path / "bad-extra.json",
        {
            "schema": SCHEMA,
            "version": 1,
            "url": "http://127.0.0.1:18080",
            "unexpected": True,
        },
    )
    with pytest.raises(ValueError, match="unknown master config fields"):
        load_master_config(bad_extra)


def test_authorization_header_reused_across_requests_and_refreshed_on_403(tmp_path: Path) -> None:
    """Verify wire Authorization header bytes, bounded credential reuse, and 403 invalidation."""
    expected_v1 = "fed-fixture-9f31a7b2c4d8"
    expected_v2 = "fed-fixture-rotated-1234"
    expected_scheme = "Bear" + "er "
    server = _FakeRepositoryGatewayServer(required_auth=expected_scheme + expected_v1)
    counter = tmp_path / "calls.txt"
    token_file = tmp_path / "tok.txt"
    token_file.write_text(expected_v1, encoding="utf-8")
    cred_script = tmp_path / "emit_tok.py"
    cred_script.write_text(
        "from pathlib import Path\n"
        f"c = Path({str(counter)!r})\n"
        "c.write_text(str(int(c.read_text()) + 1 if c.exists() else 1))\n"
        f"print(Path({str(token_file)!r}).read_text().strip())\n",
        encoding="utf-8",
    )
    try:
        client = MasterClient(
            MasterConfig(
                url=server.url,
                credential_command=(sys.executable, str(cred_script)),
                credential_ttl_seconds=300,
                targets={"owner/sample": "sample-repo"},
            ),
            clock=lambda: float(server.now),
        )
        # Multiple requests reuse one credential subprocess call.
        for _ in range(5):
            client.fetch_pr("owner/sample", 42)
        assert int(counter.read_text()) == 1
        assert server.received_headers[-1]["authorization"] == expected_scheme + expected_v1
        assert "*" not in server.received_headers[-1]["authorization"]

        # Rotate required auth on server -> first 403 invalidates cache and refreshes once.
        token_file.write_text(expected_v2, encoding="utf-8")
        server.required_auth = expected_scheme + expected_v2
        client.fetch_pr("owner/sample", 42)
        assert int(counter.read_text()) == 2
        assert server.received_headers[-1]["authorization"] == expected_scheme + expected_v2
    finally:
        server.close()


def test_review_decision_preserves_authoritative_aggregate_only() -> None:
    server = _FakeRepositoryGatewayServer()
    try:
        client = MasterClient(
            MasterConfig(
                url=server.url, max_age_seconds=600, targets={"owner/sample": "sample-repo"},
            ),
            clock=lambda: float(server.now),
        )
        # Without an authoritative upstream aggregate review_decision, stay unknown ("").
        server.reviews = [
            {
                "id": 9,
                "state": "APPROVED",
                "user": "reviewer-a",
                "commit_id": server.head_sha,
                "dismissed": False,
                "submitted_at": "2026-12-11T08:05:00Z",
            },
        ]
        server.review_decision = None
        snap, _ = client.fetch_pr("owner/sample", 42)
        assert snap.review_decision == ""

        # Authoritative upstream aggregate review_decision is preserved verbatim.
        for value in ("APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED"):
            server.review_decision = value
            snap, _ = client.fetch_pr("owner/sample", 42)
            assert snap.review_decision == value
    finally:
        server.close()


def test_identity_mismatch_closed_unmerged_staleness_and_malformed_discovery() -> None:
    server = _FakeRepositoryGatewayServer()
    try:
        # Mismatched target identity must fail closed.
        mismatch_client = MasterClient(
            MasterConfig(
                url=server.url, max_age_seconds=600, targets={"owner/other": "sample-repo"},
            ),
            clock=lambda: float(server.now),
        )
        with pytest.raises(MasterUnavailableError) as exc:
            mismatch_client.fetch_pr("owner/other", 42)
        assert exc.value.code == "master_identity_mismatch"

        client = MasterClient(
            MasterConfig(
                url=server.url, max_age_seconds=600, targets={"owner/sample": "sample-repo"},
            ),
            clock=lambda: float(server.now),
        )
        # Closed-unmerged stale PR must fail closed (can reopen).
        server.pr_state = "closed"
        server.merged = False
        server.pr_observed_at = server.now - 1200
        with pytest.raises(MasterUnavailableError) as exc:
            client.fetch_pr("owner/sample", 42)
        assert exc.value.code == "master_pr_stale"

        # Merged PR is irreversibly terminal and accepted even with old observed_at.
        server.merged = True
        snap, status = client.fetch_pr("owner/sample", 42)
        assert snap.merged is True
        assert status["state"] == "MERGED"
        server.pr_state = "open"
        server.merged = False
        server.pr_observed_at = server.now

        # Malformed /v1/repositories response must fail closed and never cache empty coverage.
        disc_client = MasterClient(MasterConfig(url=server.url, auto_discover=True))
        server.malformed_list_next = True
        with pytest.raises(MasterUnavailableError) as exc:
            disc_client.covers("owner/sample")
        assert exc.value.code == "master_response_invalid"
        assert disc_client.covers("owner/sample") is True

        # Ambiguous owner/repo slug across providers must fail closed during discovery.
        server.extra_repos.append(
            {
                "target": "sample-gitea",
                "identity": {
                    "namespace": server.namespace,
                    "provider": "gitea",
                    "endpoint": "https://forge.example",
                    "account": "reviewer-a",
                    "repo": "owner/sample",
                },
                "inventory": {"outcome": "complete", "observed_at": server.now},
                "known_members": 1,
            }
        )
        ambig_client = MasterClient(MasterConfig(url=server.url, auto_discover=True))
        with pytest.raises(MasterUnavailableError) as exc:
            ambig_client.resolve_target("owner/sample")
        assert exc.value.code == "master_target_ambiguous"
        server.extra_repos.clear()

        # Provider mismatch must fail closed when GitHub provider is expected.
        with pytest.raises(MasterUnavailableError) as exc:
            client.fetch_pr("owner/sample", 42, expected_provider="gitea")
        assert exc.value.code == "master_identity_mismatch"

        # Redirects and oversized responses still fail closed.
        server.redirect_next = True
        with pytest.raises(MasterUnavailableError) as exc:
            client.health()
        assert exc.value.code == "master_redirect_refused"

        server.oversized_next = True
        with pytest.raises(MasterUnavailableError) as exc:
            client.query("sample-repo", {"number": 42})
        assert exc.value.code == "master_response_too_large"
        # Slow-streaming server must hit end-to-end deadline instead of blocking indefinitely.
        server.slow_stream_next = True
        fast_client = MasterClient(MasterConfig(url=server.url, timeout_seconds=0.5))
        started = time.monotonic()
        with pytest.raises(MasterUnavailableError) as exc:
            fast_client.health()
        assert exc.value.code in ("master_timeout", "master_unreachable")
        assert time.monotonic() - started < 2.0
    finally:
        server.close()


def test_discovery_ttl_refresh_and_fail_closed_retention() -> None:
    server = _FakeRepositoryGatewayServer()
    fake_mono = [100.0]
    direct_calls: list[tuple[str, int]] = []

    def _direct(repo: str, number: int) -> PRSnapshot:
        direct_calls.append((repo, number))
        return PRSnapshot(pr_state="open", merged=False, head_sha="c" * 40, provider="github")

    try:
        client = MasterClient(
            MasterConfig(url=server.url, auto_discover=True, discovery_ttl_seconds=30),
            clock=lambda: float(server.now),
            monotonic_clock=lambda: fake_mono[0],
        )
        fetch = federated_fetch(client, _direct)

        # Initially owner/added is uncovered -> direct fallback.
        assert fetch("owner/added", 9).head_sha == "c" * 40
        assert direct_calls == [("owner/added", 9)]

        # Master adds owner/added; after TTL expires, local daemon switches to master!
        server.extra_repos.append(
            {
                "target": "added-repo",
                "identity": {
                    "namespace": server.namespace,
                    "provider": "github",
                    "endpoint": "https://api.github.com",
                    "account": "reviewer-a",
                    "repo": "owner/added",
                },
                "inventory": {"outcome": "complete", "observed_at": server.now},
                "known_members": 1,
            }
        )
        fake_mono[0] += 35.0
        assert fetch("owner/added", 9).head_sha == "d" * 40
        assert direct_calls == [("owner/added", 9)]

        # When next TTL refresh fails, previously covered repo fails closed (zero forge calls).
        fake_mono[0] += 35.0
        server.fail_list_next = True
        with pytest.raises(MasterUnavailableError):
            fetch("owner/added", 9)
        assert direct_calls == [("owner/added", 9)]
    finally:
        server.close()


def test_watch_daemon_fires_review_changed_on_authoritative_decision_transition() -> None:
    server = _FakeRepositoryGatewayServer()
    server.review_decision = "APPROVED"
    fired_events: list[Any] = []
    fired_signal = threading.Event()
    direct_calls: list[tuple[str, int]] = []

    def _direct(repo: str, number: int) -> PRSnapshot:
        direct_calls.append((repo, number))
        raise AssertionError("direct forge fetch must not be called for master-covered repo")

    def _notify(event: Any) -> int:
        fired_events.append(event)
        fired_signal.set()
        return 0

    try:
        client = MasterClient(
            MasterConfig(url=server.url, targets={"owner/sample": "sample-repo"}),
            clock=lambda: float(server.now),
        )
        daemon = WatchDaemon(
            fetch=federated_fetch(client, _direct),
            notify=_notify,
            poll_interval=0.05,
            idle_exit=0.5,
            persist=False,
        )
        try:
            reg = daemon.compute(
                "register",
                {
                    "repo": "owner/sample",
                    "number": 42,
                    "subscriber_id": "sub-dismiss",
                    "until": ["review_changed"],
                    "notify": {"kind": "command", "argv": [sys.executable, "-c", "pass"]},
                },
            )
            assert reg.get("registered") is True
            time.sleep(0.15)
            assert not fired_signal.is_set()
            server.review_decision = "REVIEW_REQUIRED"
            assert fired_signal.wait(timeout=3.0)
            assert "review_changed" in fired_events[0].transitions
            assert direct_calls == []
        finally:
            daemon.close()
    finally:
        server.close()


def test_cli_installation_state_root_and_governed_serve_forwarding(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _FakeRepositoryGatewayServer()
    try:
        inst_state = tmp_path / "inst-state"
        inst_state.mkdir(mode=0o700)
        _write_config(
            inst_state / "master.json",
            {"schema": SCHEMA, "version": 1, "url": server.url,
             "targets": {"owner/sample": "sample-repo"}},
        )
        assert discover_master_config(state_root=inst_state) is not None

        fake_inv = SimpleNamespace(
            fresh_installation=lambda: SimpleNamespace(state_root=inst_state),
        )
        monkeypatch.setattr(
            cli_main,
            "_github_status",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected direct gh call")),
        )
        monkeypatch.setattr(
            "agent_pull_requests.watch_invocation.WatchInvocation.capture",
            staticmethod(lambda require_selected=True: fake_inv),
        )

        # `master health` resolves master.json from installation state_root automatically.
        rc = cli_main.main(["master", "health", "--json"])
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["protocol"] == REPOSITORY_PROTOCOL

        # `status` resolves master.json from installation state_root without --master-config.
        rc = cli_main.main(["status", "--repo", "owner/sample", "--number", "42", "--json"])
        assert rc == 0
        st = json.loads(capsys.readouterr().out)
        assert st["source"] == "master"
        assert st["state"] == "OPEN"

        # `status` with --worktrees-command preserves native Worktrees route untouched.
        native_calls: list[str] = []

        def _fake_native(a: Any) -> int:
            native_calls.append(a.command)
            return 0

        monkeypatch.setattr(cli_main, "_cmd_native", _fake_native)
        rc = cli_main.main(
            ["status", "--repo", "owner/sample", "--number", "42",
             "--worktrees-command", sys.executable, "--json"]
        )
        assert rc == 0 and native_calls == ["status"]
        # `wait` reuses one MasterClient across multiple polls (only 1 capabilities fetch).
        server.requests.clear()

        def _flip_merged() -> None:
            time.sleep(0.15)
            server.pr_state, server.merged = "closed", True

        flipper = threading.Thread(target=_flip_merged, daemon=True)
        flipper.start()
        rc = cli_main.main(
            ["wait", "--repo", "owner/sample", "--number", "42", "--interval", "0.05",
             "--timeout", "3", "--json"]
        )
        flipper.join(timeout=3)
        assert rc == 0
        wt = json.loads(capsys.readouterr().out)
        assert wt["state"] == "MERGED" and wt["timedOut"] is False
        cap_calls = [
            p for m, p, _ in server.requests if m == "GET" and p.endswith("/capabilities")
        ]
        query_calls = [p for m, p, _ in server.requests if m == "POST" and p.endswith("/query")]
        assert len(cap_calls) == 1 and len(query_calls) >= 2
    finally:
        server.close()


def test_federated_status_and_watch_support_gitea_and_verify_binding(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _FakeRepositoryGatewayServer()
    server.identity_provider = "gitea"
    server.identity_endpoint = "https://forge.example"
    try:
        cfg_path = _write_config(
            tmp_path / "master.json",
            {"schema": SCHEMA, "version": 1, "url": server.url, "auto_discover": True},
        )
        # CLI `status` and `federated_fetch` work for Gitea targets without hardcoded github pin.
        rc = cli_main.main(
            ["status", "--repo", "owner/sample", "--number", "42",
             "--master-config", str(cfg_path), "--json"]
        )
        assert rc == 0
        st = json.loads(capsys.readouterr().out)
        assert st["source"] == "master" and st["provider"] == "gitea"

        client = MasterClient(
            MasterConfig(url=server.url, auto_discover=True),
            clock=lambda: float(server.now),
        )
        fetch = federated_fetch(
            client, lambda *_: (_ for _ in ()).throw(AssertionError("unexpected direct fetch")),
        )
        snap = fetch("owner/sample", 42)
        assert snap.provider == "gitea" and snap.head_sha == "a" * 40

        # Explicit expected_provider='github' still rejects a Gitea target fail-closed.
        with pytest.raises(MasterUnavailableError) as exc:
            client.fetch_pr("owner/sample", 42, expected_provider="github")
        assert exc.value.code == "master_identity_mismatch"

        # Spoofed query endpoint/provider mismatching target binding fails closed.
        server.query_identity_override = {
            "namespace": server.namespace,
            "provider": "gitea",
            "endpoint": "https://other.example",
            "account": "reviewer-a",
            "repo": server.identity_repo,
        }
        with pytest.raises(MasterUnavailableError) as exc:
            client.fetch_pr("owner/sample", 42)
        assert exc.value.code == "master_identity_mismatch"

        # Path-case mismatch on canonical endpoint must also fail closed.
        server.identity_endpoint = "https://forge.example/Forge"
        server.query_identity_override = {
            "namespace": server.namespace,
            "provider": "gitea",
            "endpoint": "https://forge.example/forge",
            "account": "reviewer-a",
            "repo": server.identity_repo,
        }
        path_client = MasterClient(
            MasterConfig(url=server.url, auto_discover=True),
            clock=lambda: float(server.now),
        )
        with pytest.raises(MasterUnavailableError) as exc:
            path_client.fetch_pr("owner/sample", 42)
        assert exc.value.code == "master_identity_mismatch"

        # Empty provider/endpoint in both capabilities and query must fail closed.
        server.identity_provider = ""
        server.identity_endpoint = ""
        server.query_identity_override = None
        empty_client = MasterClient(
            MasterConfig(url=server.url, auto_discover=True),
            clock=lambda: float(server.now),
        )
        with pytest.raises(MasterUnavailableError) as exc:
            empty_client.fetch_pr("owner/sample", 42)
        assert exc.value.code == "master_identity_mismatch"
    finally:
        server.close()


def test_governed_ensure_refuses_incumbent_when_state_root_master_config_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ensure() refuses an existing unfederated incumbent when state_root/master.json is added."""
    from contextlib import contextmanager

    inst_state = tmp_path / "inst-state"
    run_root = tmp_path / "run-root"
    plugin_root = tmp_path / "plugin-root"
    for d in (inst_state, run_root, plugin_root):
        d.mkdir(mode=0o700)
    _write_config(
        inst_state / "master.json",
        {"schema": SCHEMA, "version": 1, "url": "http://127.0.0.1:19999"},
    )

    @contextmanager
    def _tx(**_kw: Any) -> Any:
        yield SimpleNamespace()

    inst = SimpleNamespace(
        state_root=inst_state, run_root=run_root, plugin_root=plugin_root, transaction=_tx,
    )
    fake_runtime = SimpleNamespace(runtime_version="1.0.0")
    inv = SimpleNamespace(
        require_current=lambda: None, fresh_installation=lambda: inst, runtime=fake_runtime,
    )
    fake_owner = SimpleNamespace(
        instance=SimpleNamespace(runtime=fake_runtime), health=lambda **_kw: {},
    )
    monkeypatch.setattr(watch_entry, "preflight_watch_state", lambda *_a, **_kw: None)
    monkeypatch.setattr(watch_entry, "incumbent", lambda *_a, **_kw: fake_owner)
    monkeypatch.setattr(
        "agent_pull_requests.watch_transition_fresh.bootstrap_fresh_isolated_root",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "agent_pull_requests.watch_transition_fresh.has_pending_fresh_bootstrap",
        lambda *_a, **_kw: True,
    )
    with pytest.raises(PermissionError, match="different master configuration"):
        watch_entry.ensure(inv)  # type: ignore[arg-type]


def test_federated_azure_devops_spaced_repo_urls_binding_and_post_write_refresh_hint(
    tmp_path: Path,
) -> None:
    from agent_pull_requests.dynamic_subscriptions import DynamicSubscriptionStore
    from agent_pull_requests.master_cli import _master_binding_matches
    from agent_pull_requests.repo_config import ResolvedRepoConfig
    from agent_pull_requests.standalone_subscriptions import notify_master_refresh_hint

    server = _FakeRepositoryGatewayServer()
    server.identity_provider = "azure-devops"
    server.identity_endpoint = "https://contoso.visualstudio.com"
    server.identity_repo = "My Project/My.Repo"
    server.refresh_hint_supported = True
    try:
        cfg_path = _write_config(
            tmp_path / "master.json",
            {
                "schema": SCHEMA,
                "version": 1,
                "url": server.url,
                "targets": {"My Project/My.Repo": "sample-repo"},
            },
        )
        client = MasterClient(
            discover_master_config(explicit=cfg_path),  # type: ignore[arg-type]
            clock=lambda: float(server.now),
        )
        # Spaced ADO Project/repo succeeds through list_repositories, capabilities, and fetch_pr.
        listed = client.list_repositories()
        assert listed["repositories"][0]["identity"]["repo"] == "My Project/My.Repo"
        snap, status = client.fetch_pr(
            "My Project/My.Repo", 42, expected_provider="azure-devops",
        )
        assert snap.provider == "azure-devops"
        assert status["url"] == (
            "https://contoso.visualstudio.com/My%20Project/_git/My.Repo/pullrequest/42"
        )

        # Equivalent ADO endpoints (dev.azure.com/<org> vs <org>.visualstudio.com) match cleanly.
        assert _master_binding_matches(
            client,
            "My Project/My.Repo",
            "azure-devops",
            "https://dev.azure.com/contoso",
        ) is True
        assert _master_binding_matches(
            client,
            "My Project/My.Repo",
            "azure-devops",
            "https://dev.azure.com/otherorg",
        ) is False

        # DynamicSubscriptionStore accepts spaced ADO Project/repo and persists/reloads cleanly.
        sub_store = DynamicSubscriptionStore(state_root=tmp_path / "subs", persist=True)
        ensured = sub_store.ensure(
            scope="pr",
            repo="My Project/My.Repo",
            protocol="azure-devops",
            perspective="reviewer",
            number=42,
            api_base="https://contoso.visualstudio.com",
        )
        assert ensured["subscription"]["repo"] == "My Project/My.Repo"
        reloaded = DynamicSubscriptionStore(state_root=tmp_path / "subs", persist=True)
        assert len(reloaded.list_subscriptions(repo="My Project/My.Repo")) == 1

        # Best-effort post-write refresh-hint hits /v1/repositories/sample-repo/refresh-hint.
        ado_cfg = ResolvedRepoConfig(
            repo="My Project/My.Repo",
            protocol="azure-devops",
            api_base="https://dev.azure.com/contoso",
            perspective="reviewer",
            binding_concrete=True,
        )
        server.requests.clear()
        assert notify_master_refresh_hint(
            "My Project/My.Repo", 42, config=ado_cfg, master_client=client,
        ) is True
        assert any(
            m == "POST" and p == "/v1/repositories/sample-repo/refresh-hint"
            for m, p, _ in server.requests
        )

        # When master does not advertise refresh-hint, helper returns False without raising.
        server.refresh_hint_supported = False
        client_no_hint = MasterClient(
            discover_master_config(explicit=cfg_path),  # type: ignore[arg-type]
            clock=lambda: float(server.now),
        )
        assert notify_master_refresh_hint(
            "My Project/My.Repo", 42, config=ado_cfg, master_client=client_no_hint,
        ) is False

        # Stale explicit mapping pointing to a different repo must fail closed (never hint wrong repo).
        stale_cfg_path = _write_config(
            tmp_path / "stale-master.json",
            {
                "schema": SCHEMA,
                "version": 1,
                "url": server.url,
                "targets": {"My Project/Other.Repo": "sample-repo"},
            },
        )
        stale_client = MasterClient(
            discover_master_config(explicit=stale_cfg_path),  # type: ignore[arg-type]
            clock=lambda: float(server.now),
        )
        assert _master_binding_matches(
            stale_client, "My Project/Other.Repo", "azure-devops", "https://contoso.visualstudio.com",
        ) is False

        # Strict ADO alias equivalence rejects non-default ports and multi-label subdomains.
        assert _master_binding_matches(
            client, "My Project/My.Repo", "azure-devops", "https://dev.azure.com:8443/contoso",
        ) is False

        # Standalone repo_config and federated subscription wire validators accept spaced ADO repos
        # and reject spaced slugs for GitHub.
        from agent_pull_requests.dynamic_subscriptions_federation import (
            validate_ensure_request,
            validate_list_request,
            validate_observe_request,
            validate_retire_request,
        )
        from agent_pull_requests.repo_config import resolve_repo_config

        resolved_ado = resolve_repo_config(
            repo="My Project/My.Repo",
            protocol="azure-devops",
            api_base="https://contoso.visualstudio.com",
            cwd=tmp_path,
            home=tmp_path,
        )
        assert resolved_ado.repo == "My Project/My.Repo"
        with pytest.raises(ValueError, match="invalid repository slug"):
            resolve_repo_config(
                repo="My Project/My.Repo",
                protocol="github",
                cwd=tmp_path,
                home=tmp_path,
            )
        assert validate_ensure_request({
            "scope": "pr", "repo": "My Project/My.Repo",
            "protocol": "azure-devops", "number": 42,
        })["repo"] == "My Project/My.Repo"
        assert validate_retire_request({
            "repo": "My Project/My.Repo", "protocol": "azure-devops", "number": 42,
        })["repo"] == "My Project/My.Repo"
        assert validate_list_request({
            "repo": "My Project/My.Repo", "protocol": "azure-devops",
        })["repo"] == "My Project/My.Repo"
        assert validate_observe_request({
            "repo": "My Project/My.Repo", "protocol": "azure-devops",
            "number": 42, "snapshot": {"pr_state": "open", "merged": False},
        })["repo"] == "My Project/My.Repo"
        with pytest.raises(ValueError, match="invalid repository slug"):
            validate_ensure_request({
                "scope": "pr", "repo": "My Project/My.Repo",
                "protocol": "github", "number": 42,
            })
        # Dot-segment traversal slugs are rejected for all providers.
        from agent_pull_requests.repository_contract import validate_repo_slug
        for bad_slug in ("../b", "./b", "a/..", "a/."):
            assert validate_repo_slug(bad_slug, provider="github") is False
            assert validate_repo_slug(bad_slug, provider="azure-devops") is False
            assert validate_repo_slug(bad_slug, allow_ado_spaces=True) is False
    finally:
        server.close()


def test_filtered_native_pulls_views_forwarding_refusal_and_max_pages_v3_negotiation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    from agent_pull_requests import filtered_native
    from agent_pull_requests.population_inventory_observer import (
        default_repo_filter,
        effective_filter_revision,
    )
    from agent_pull_requests.repository_contract import RepositoryIdentity
    from agent_pull_requests.repository_native import RepositoryNativeUnsupported
    from agent_pull_requests.watch_observer import NativeObservationBinding

    identity = RepositoryIdentity(
        namespace="ns-1",
        provider="azure-devops",
        endpoint="https://contoso.visualstudio.com",
        account="observer",
        repo="My Project/My.Repo",
    )
    expr = default_repo_filter(identity.repo)
    assert effective_filter_revision(expr, ("viewA",)) != effective_filter_revision(expr, ("viewB",))
    assert effective_filter_revision(expr, ("viewA",)) != expr.revision

    src_cfg = tmp_path / "ado.yaml"
    src_cfg.write_text("repos: {}\n", encoding="utf-8")
    binding = NativeObservationBinding(
        identity.key,
        identity.repo,
        sys.executable,
        (sys.executable,),
        (sys.executable,),
        identity,
        str(src_cfg),
        population_filter=expr,
        pulls_views=("customQuery2", "AssignedToMe"),
    )
    assert binding.filter_revision == effective_filter_revision(expr, ("customQuery2", "AssignedToMe"))

    providers_v3 = {
        "azure-devops": {
            "protocol": "agent-pull-requests.filters/v1",
            "fields": ["repo", "from", "assigned", "age", "tags", "publication"],
            "groups": ["assigned"],
            "age_fields": ["created"],
            "assigned_groups_semantics": "native-container-ids/v1",
            "acquisition": {
                "protocol": "agent-pull-requests.filter-acquisition/v2",
                "user_ids": "uuid-lowercase",
                "group_ids": "uuid-lowercase",
                "query_fields": {"from": "creatorId", "assigned": "reviewerId"},
                "query_group_fields": {"assigned": "reviewerId"},
                "max_query_branches": 20,
            },
        }
    }
    base_contract: dict[str, Any] = {
        "protocol": "agent-worktrees.pr-population/v1",
        "filter_protocol": "agent-pull-requests.filters/v1",
        "result_versions": [1, 2, 3],
        "providers": {"azure-devops": providers_v3["azure-devops"]},
        "providers_v3": providers_v3,
        "credential": "observe/per-request",
        "effects": "read-only",
        "max_pages": 20,
        "max_pulls": 1000,
        "max_requests": 64,
        "max_seconds": 60,
        "max_capture_bytes": 1048584,
        "max_json_bytes": 1048576,
        "query_rotation": "offset/v1",
    }
    invoked: list[list[str]] = []
    contract_state: dict[str, Any] = dict(base_contract)

    def fake_invoke(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        invoked.append(list(argv))
        if "--contract" in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps(contract_state), "")
        req_pages = int(argv[argv.index("--max-pages") + 1])
        return subprocess.CompletedProcess(
            argv,
            0,
            json.dumps({
                "schema": "agent-worktrees.pr-population",
                "version": 3,
                "provider": "azure-devops",
                "api_base": "https://contoso.visualstudio.com",
                "repo": "My Project/My.Repo",
                "filter_revision": expr.revision,
                "outcome": "complete",
                "pages": 1,
                "max_pages": req_pages,
                "max_pulls": 200,
                "error": "",
                "retry_after_seconds": None,
                "pulls": [],
            }),
            "",
        )

    monkeypatch.setattr(filtered_native, "_invoke", fake_invoke)

    # 1. Legacy provider omitting pulls_views must refuse before invoking population with --pulls-view.
    with pytest.raises(RepositoryNativeUnsupported):
        filtered_native.population(
            binding, expr, root=tmp_path, checkpoint=lambda: None, native_groups=True,
        )
    assert len(invoked) == 1 and "--contract" in invoked[0]

    # 2. Provider advertising pulls_views WITHOUT max_pages_v3 falls back to legacy 20-page budget
    #    and forwards --pulls-view arguments.
    invoked.clear()
    contract_state["pulls_views"] = "ado-prs-list-data-provider/v1"
    res_legacy_pages = filtered_native.population(
        binding, expr, root=tmp_path, checkpoint=lambda: None, native_groups=True,
    )
    assert res_legacy_pages["max_pages"] == 20
    pop_argv = invoked[-1]
    assert pop_argv[pop_argv.index("--max-pages") + 1] == "20"
    view_pairs = [pop_argv[i + 1] for i, a in enumerate(pop_argv) if a == "--pulls-view"]
    assert view_pairs == ["customQuery2", "AssignedToMe"]

    # 3. Default repository-filtered/v2 calls stay at 20 pages; allow_extended_pages=True negotiates 48.
    invoked.clear()
    contract_state["max_pages_v3"] = 48
    res_filtered_cap = filtered_native.population(
        binding, expr, root=tmp_path, checkpoint=lambda: None, native_groups=True,
    )
    assert res_filtered_cap["max_pages"] == 20
    assert invoked[-1][invoked[-1].index("--max-pages") + 1] == "20"

    invoked.clear()
    res_48 = filtered_native.population(
        binding, expr, root=tmp_path, checkpoint=lambda: None, native_groups=True,
        allow_extended_pages=True,
    )
    assert res_48["max_pages"] == 48
    assert invoked[-1][invoked[-1].index("--max-pages") + 1] == "48"

