"""Tests for opt-in upstream-master federation in agent-pull-requests."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli_main
from agent_pull_requests.master_federation import (
    SCHEMA,
    MasterClient,
    MasterConfig,
    MasterUnavailableError,
    discover_master_config,
    federated_fetch,
    load_master_config,
)
from agent_pull_requests.watch_contract import PRSnapshot
from agent_pull_requests.watch_daemon import WatchDaemon


class _FakeMasterServer:
    """In-process loopback master HTTP server implementing agent-pull-requests.master/v1."""

    def __init__(self, *, required_auth: str | None = None) -> None:
        self.required_auth = required_auth
        self.received_headers: list[dict[str, str]] = []
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []
        self.now = int(time.time())
        self.inventory_outcome = "complete"
        self.inventory_observed_at = self.now
        self.pr_observed_at = self.now
        self.pr_state = "open"
        self.merged = False
        self.head_sha = "a" * 40
        self.reviews: list[dict[str, Any]] = []
        self.redirect_next = False
        self.oversized_next = False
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
                body = (json.dumps(payload) + "\n").encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if not self._check_auth():
                    return
                if server_ref.redirect_next:
                    server_ref.redirect_next = False
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1/evil")
                    self.end_headers()
                    return
                server_ref.requests.append(("GET", self.path, None))
                if self.path == "/v1/master/health":
                    self._send_json(
                        {
                            "schema": "agent-pull-requests.master/v1",
                            "version": 1,
                            "state": "ready",
                            "now": server_ref.now,
                            "repositories": [
                                {
                                    "target": "sample-repo",
                                    "provider": "github",
                                    "endpoint": "https://api.github.com",
                                    "repo": "owner/sample",
                                    "account": "reviewer-a",
                                    "inventory": {
                                        "outcome": server_ref.inventory_outcome,
                                        "observed_at": server_ref.inventory_observed_at,
                                    },
                                }
                            ],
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
                if self.path == "/v1/master/query":
                    req = body.get("request") or {}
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
                                    "provider": "github",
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
                                    "updated_at": "2026-12-11T08:00:00Z",
                                },
                            }
                        )
                    self._send_json(
                        {
                            "identity": {
                                "namespace": "ns-test",
                                "provider": "github",
                                "endpoint": "https://api.github.com",
                                "account": "reviewer-a",
                                "repo": "owner/sample",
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
                        }
                    )
                    return
                if self.path == "/v1/master/worklists":
                    self._send_json(
                        {
                            "protocol": "agent-pull-requests.repository-worklists/v1",
                            "counts": {"actionable": 1, "waiting": 0, "unavailable": 0, "none": 0},
                            "total": 1,
                        }
                    )
                    return
                if self.path == "/v1/master/next-actions":
                    self._send_json(
                        {
                            "protocol": "agent-pull-requests.repository-next-actions/v1",
                            "actions": [{"pr": 42, "action": "initial_verdict"}],
                        }
                    )
                    return
                if self.path == "/v1/master/audit":
                    self._send_json({"pr": 42, "status": "actionable"})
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


def test_load_master_config_validation(tmp_path: Path) -> None:
    cfg_path = _write_config(
        tmp_path / "master.json",
        {
            "schema": SCHEMA,
            "version": 1,
            "url": "https://gateway.example.test/pr-master/",
            "credential_command": [sys.executable, "-c", "print('tok')"],
            "max_age_seconds": 900,
            "targets": {"Owner/Sample": "sample-repo"},
        },
    )
    cfg = load_master_config(cfg_path)
    assert cfg.url == "https://gateway.example.test/pr-master"
    assert cfg.targets == {"owner/sample": "sample-repo"}
    assert cfg.max_age_seconds == 900

    # HTTPS without credential_command must fail closed.
    bad_https = _write_config(
        tmp_path / "bad.json",
        {"schema": SCHEMA, "version": 1, "url": "https://gateway.example.test/pr-master"},
    )
    with pytest.raises(ValueError, match="credential_command"):
        load_master_config(bad_https)

    # Plain HTTP to non-loopback host must fail closed.
    bad_http = _write_config(
        tmp_path / "bad-http.json",
        {"schema": SCHEMA, "version": 1, "url": "http://gateway.example.test/pr-master"},
    )
    with pytest.raises(ValueError, match="https://"):
        load_master_config(bad_http)

    # Unknown fields must fail closed.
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


def test_authorization_header_constructed_without_masking(tmp_path: Path) -> None:
    """Verify the actual wire Authorization header sent over HTTP matches token bytes."""
    expected_value = "fed-fixture-9f31a7b2c4d8"
    expected_scheme = "Bear" + "er "
    expected_header = expected_scheme + expected_value
    server = _FakeMasterServer(required_auth=expected_header)
    try:
        cred_script = tmp_path / "emit_tok.py"
        cred_script.write_text(f"print({expected_value!r})\n", encoding="utf-8")
        client = MasterClient(
            MasterConfig(
                url=server.url,
                credential_command=(sys.executable, str(cred_script)),
                targets={"owner/sample": "sample-repo"},
            )
        )
        health = client.health()
        assert health["state"] == "ready"
        assert server.received_headers[-1]["authorization"] == expected_header
        assert "*" not in server.received_headers[-1]["authorization"]
    finally:
        server.close()


def test_fetch_pr_fail_closed_on_stale_incomplete_redirect_and_oversized() -> None:
    server = _FakeMasterServer()
    try:
        client = MasterClient(
            MasterConfig(
                url=server.url, max_age_seconds=600, targets={"owner/sample": "sample-repo"},
            ),
            clock=lambda: float(server.now),
        )
        server.reviews = [
            {
                "id": 1,
                "state": "APPROVED",
                "user": "reviewer-a",
                "commit_id": server.head_sha,
                "dismissed": False,
            }
        ]
        snap, status = client.fetch_pr("owner/sample", 42)
        assert snap.pr_state == "open"
        assert snap.merged is False
        assert snap.review_decision == "APPROVED"
        assert snap.mergeable == "MERGEABLE"
        assert snap.checks_state == "success"
        assert status["source"] == "master"
        assert status["state"] == "OPEN"
        assert status["url"] == "https://github.com/owner/sample/pull/42"

        # Incomplete inventory must fail closed.
        server.inventory_outcome = "unavailable"
        with pytest.raises(MasterUnavailableError) as exc:
            client.fetch_pr("owner/sample", 42)
        assert exc.value.code == "master_inventory_incomplete"
        server.inventory_outcome = "complete"

        # Stale inventory must fail closed.
        server.inventory_observed_at = server.now - 1200
        with pytest.raises(MasterUnavailableError) as exc:
            client.fetch_pr("owner/sample", 42)
        assert exc.value.code == "master_inventory_stale"
        server.inventory_observed_at = server.now

        # Redirects must fail closed.
        server.redirect_next = True
        with pytest.raises(MasterUnavailableError) as exc:
            client.health()
        assert exc.value.code == "master_redirect_refused"

        # Oversized responses must fail closed.
        server.oversized_next = True
        with pytest.raises(MasterUnavailableError) as exc:
            client.query("sample-repo", {"number": 42})
        assert exc.value.code == "master_response_too_large"
    finally:
        server.close()


def test_federated_fetch_zero_forge_polling_and_uncovered_passthrough() -> None:
    server = _FakeMasterServer()
    direct_calls: list[tuple[str, int]] = []

    def _direct(repo: str, number: int) -> PRSnapshot:
        direct_calls.append((repo, number))
        return PRSnapshot(pr_state="open", merged=False, head_sha="c" * 40, provider="github")

    try:
        client = MasterClient(
            MasterConfig(url=server.url, auto_discover=True),
            clock=lambda: float(server.now),
        )
        fetch = federated_fetch(client, _direct)

        # Covered repo syncs from master -> zero direct forge calls!
        snap = fetch("owner/sample", 42)
        assert snap.head_sha == server.head_sha
        assert direct_calls == []

        # If master goes stale for covered repo, fail closed — NEVER silently call forge!
        server.inventory_outcome = "unavailable"
        with pytest.raises(MasterUnavailableError):
            fetch("owner/sample", 42)
        assert direct_calls == []
        server.inventory_outcome = "complete"

        # Uncovered repo falls through cleanly to direct fetch.
        other = fetch("other/untracked", 7)
        assert other.head_sha == "c" * 40
        assert direct_calls == [("other/untracked", 7)]
    finally:
        server.close()


def test_watch_daemon_fires_from_master_without_direct_forge_calls() -> None:
    server = _FakeMasterServer()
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
                    "subscriber_id": "sub-1",
                    "until": ["merged"],
                    "notify": {"kind": "command", "argv": [sys.executable, "-c", "pass"]},
                },
            )
            assert reg.get("registered") is True
            time.sleep(0.15)
            assert not fired_signal.is_set()
            # Flip PR to merged in the master copy.
            server.pr_state = "closed"
            server.merged = True
            assert fired_signal.wait(timeout=3.0)
            assert len(fired_events) == 1
            assert "merged" in fired_events[0].transitions
            assert direct_calls == []
        finally:
            daemon.close()
    finally:
        server.close()


def test_cli_master_status_and_wait_commands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _FakeMasterServer()
    try:
        cfg_path = _write_config(
            tmp_path / "master.json",
            {
                "schema": SCHEMA,
                "version": 1,
                "url": server.url,
                "targets": {"owner/sample": "sample-repo"},
            },
        )
        assert discover_master_config(state_root=tmp_path) is not None

        # Prevent any accidental gh call during CLI status/wait tests.
        monkeypatch.setattr(
            cli_main,
            "_github_status",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected direct gh call")),
        )

        # `master health`
        rc = cli_main.main(["master", "health", "--master-config", str(cfg_path), "--json"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["state"] == "ready"

        # `master worklists` and `master next-actions`
        rc = cli_main.main(
            ["master", "worklists", "--target", "sample-repo", "--reviewer", "reviewer-a",
             "--master-config", str(cfg_path), "--json"]
        )
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["total"] == 1

        rc = cli_main.main(
            ["master", "next-actions", "--target", "sample-repo", "--reviewer", "reviewer-a",
             "--master-config", str(cfg_path), "--json"]
        )
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["actions"][0]["pr"] == 42

        # `status --repo owner/sample --number 42 --master-config ...`
        rc = cli_main.main(
            ["status", "--repo", "owner/sample", "--number", "42",
             "--master-config", str(cfg_path), "--json"]
        )
        assert rc == 0
        st = json.loads(capsys.readouterr().out)
        assert st["source"] == "master"
        assert st["state"] == "OPEN"

        # `wait` returns immediately with exit 0 when master reports MERGED.
        server.pr_state = "closed"
        server.merged = True
        rc = cli_main.main(
            ["wait", "--repo", "owner/sample", "--number", "42", "--interval", "0.1",
             "--timeout", "2", "--master-config", str(cfg_path), "--json"]
        )
        assert rc == 0
        wt = json.loads(capsys.readouterr().out)
        assert wt["state"] == "MERGED"
        assert wt["timedOut"] is False
    finally:
        server.close()
