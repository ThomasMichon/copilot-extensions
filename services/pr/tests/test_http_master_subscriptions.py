"""End-to-end tests for HttpMasterServer /v1/subscriptions dynamic subscription parity (M5.4)."""

from __future__ import annotations

import json
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from agent_pull_requests.dynamic_subscriptions import DynamicSubscriptionStore
from agent_pull_requests.dynamic_subscriptions_federation import (
    DYNAMIC_SUBSCRIPTIONS_PROTOCOL,
)
from agent_pull_requests.master_federation import (
    MasterClient,
    MasterConfig,
    MasterUnavailableError,
)

from agent_pull_requests_service.http_master import HttpMasterConfig, HttpMasterServer


class _StubReader:
    def __init__(self, target: str, now: int) -> None:
        self.target = target
        self.now = now
        self.deadline: float | None = None
        self.identity = {
            "namespace": "pr-master-ns",
            "provider": "gitea",
            "endpoint": "https://forge.example",
            "account": "observer",
            "repo": "owner/project",
        }

    def request(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        del payload
        if operation == "query":
            return {
                "identity": self.identity,
                "inventory": {"outcome": "complete", "observed_at": self.now},
                "cursor": "a" * 64,
                "now": self.now,
                "pulls": [],
            }
        return {}


def _make_client(url: str, token: str = "master-sub-token") -> MasterClient:
    return MasterClient(
        MasterConfig(
            url=url,
            credential_command=("/usr/bin/fake-vault", "get"),
            max_age_seconds=600,
        ),
        credential_runner=lambda cmd, _t: subprocess.CompletedProcess(
            args=list(cmd), returncode=0, stdout=f"{token}\n", stderr="",
        ),
    )


def test_http_master_dynamic_subscriptions_temp_pr_repo_and_restart_persistence(
    tmp_path: Path,
) -> None:
    now = int(time.time())
    state_root = tmp_path / "master-subs-state"
    events: list[tuple[str, dict[str, Any]]] = []

    def _start_server() -> tuple[HttpMasterServer, threading.Thread]:
        srv = HttpMasterServer(
            HttpMasterConfig(
                namespace="pr-master-ns",
                targets=("project",),
                host="127.0.0.1",
                port=0,
                capability="master-sub-token",
                require_capability=True,
                subscriptions_state_root=state_root,
            ),
            lambda t: _StubReader(t, now),
            on_subscription_change=lambda op, res: events.append((op, res)),
        )
        thr = threading.Thread(target=srv.serve_forever, daemon=True)
        thr.start()
        return srv, thr

    server, thread = _start_server()
    try:
        client = _make_client(server.url)
        assert client.supports_dynamic_subscriptions() is True

        # 1. Enroll temporary one-off subscription on an arbitrary uncovered repo:
        temp_res = client.ensure_subscription({
            "scope": "temp",
            "repo": "arbitrary/oneoff",
            "protocol": "github",
            "perspective": "author",
            "number": 9,
            "idle_ttl_seconds": 300,
        })
        assert temp_res["created"] is True
        temp_sub = temp_res["subscription"]
        assert temp_sub["scope"] == "temp" and temp_sub["repo"] == "arbitrary/oneoff"

        # 2. Enroll single-PR lifetime subscriptions (Author + Reviewer perspectives):
        pr_author = client.ensure_subscription({
            "scope": "pr",
            "repo": "owner/project",
            "protocol": "gitea",
            "api_base": "https://forge.example",
            "perspective": "author",
            "number": 42,
        })
        assert pr_author["created"] is True
        pr_reviewer = client.ensure_subscription({
            "scope": "pr",
            "repo": "owner/project",
            "protocol": "gitea",
            "api_base": "https://forge.example",
            "perspective": "reviewer",
            "number": 42,
        })
        assert pr_reviewer["created"] is True
        # Idempotent renewal returns created=False with the same subscription_id:
        pr_renew = client.ensure_subscription({
            "scope": "pr",
            "repo": "owner/project",
            "protocol": "gitea",
            "api_base": "https://forge.example",
            "perspective": "author",
            "number": 42,
        })
        assert pr_renew["created"] is False
        assert pr_renew["subscription"]["subscription_id"] == pr_author["subscription"]["subscription_id"]

        # 3. Enroll whole-repo filter-intent subscription via pr_filters expression:
        filter_expr = {
            "protocol": "agent-pull-requests.filters/v1",
            "where": {"from": {"users": ["alice", "bob"]}},
        }
        repo_res = client.ensure_subscription({
            "scope": "repo",
            "repo": "owner/project",
            "protocol": "gitea",
            "api_base": "https://forge.example",
            "perspective": "reviewer",
            "subscriber_id": "review-emitter-1",
            "filter_intent": filter_expr,
            "ttl_seconds": 1800,
        })
        assert repo_res["created"] is True
        assert repo_res["subscription"]["filter_intent"] == filter_expr
        assert repo_res["subscription"]["filter_revision"]

        # 4. List via POST /v1/subscriptions/list (filter-consistent targets) and GET /v1/subscriptions:
        listed = client.list_subscriptions({"scope": "repo"})
        assert len(listed["subscriptions"]) == 1
        assert len(listed["active_repo_targets"]) == 1
        assert listed["active_pr_targets"] == []
        listed_all = client.list_subscriptions()
        assert len(listed_all["active_pr_targets"]) == 2
        assert len(listed_all["active_repo_targets"]) == 1
        assert listed_all["total"] == 4 and listed_all["has_more"] is False

        scheme = "Bear" + "er "
        req = urllib.request.Request(
            server.url + "/v1/subscriptions",
            headers={"Authorization": scheme + "master-sub-token"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            body = json.loads(resp.read().decode("utf-8"))
            assert body["protocol"] == DYNAMIC_SUBSCRIPTIONS_PROTOCOL
            assert len(body["result"]["subscriptions"]) == 4

        # 5. Retire by subscription_id and by (repo, number, perspective):
        retired_temp = client.retire_subscription({"subscription_id": temp_sub["subscription_id"]})
        assert retired_temp["retired_count"] == 1
        retired_pr = client.retire_subscription({
            "repo": "owner/project",
            "number": 42,
            "protocol": "gitea",
            "api_base": "https://forge.example",
            "perspective": "reviewer",
        })
        assert retired_pr["retired_count"] == 1

        after_retire = client.list_subscriptions({"include_retired": False})
        assert len(after_retire["subscriptions"]) == 2
        with_retired = client.list_subscriptions({"include_retired": True})
        assert len(with_retired["subscriptions"]) == 4
        assert any(op == "ensure" for op, _ in events)
        assert any(op == "retire" for op, _ in events)
    finally:
        server.close()
        thread.join(timeout=5)

    # 6. Restart server on same state_root and verify active subscriptions persisted:
    server2, thread2 = _start_server()
    try:
        client2 = _make_client(server2.url)
        reloaded = client2.list_subscriptions()
        assert len(reloaded["subscriptions"]) == 2
        scopes = {s["scope"] for s in reloaded["subscriptions"]}
        assert scopes == {"pr", "repo"}
    finally:
        server2.close()
        thread2.join(timeout=5)


def test_http_master_dynamic_subscriptions_security_and_unsupported_boundaries(
    tmp_path: Path,
) -> None:
    now = int(time.time())
    scheme = "Bear" + "er "
    auth_hdr = scheme + "sec-token"

    # A. Master WITHOUT dynamic subscriptions enabled returns 404 and MasterClient fails closed:
    plain_server = HttpMasterServer(
        HttpMasterConfig(
            namespace="pr-master-ns",
            targets=("project",),
            host="127.0.0.1",
            port=0,
            capability="sec-token",
            require_capability=True,
        ),
        lambda t: _StubReader(t, now),
    )
    plain_thread = threading.Thread(target=plain_server.serve_forever, daemon=True)
    plain_thread.start()
    try:
        client = _make_client(plain_server.url, token="sec-token")
        assert client.supports_dynamic_subscriptions() is False
        with pytest.raises(MasterUnavailableError) as exc_info:
            client.list_subscriptions()
        assert exc_info.value.code == "master_dynamic_subscriptions_unsupported"
    finally:
        plain_server.close()
        plain_thread.join(timeout=5)

    # B. Master WITH dynamic subscriptions enforces auth, Origin, Content-Type, envelope, and validation:
    store = DynamicSubscriptionStore(state_root=tmp_path / "sec-subs", persist=True)
    server = HttpMasterServer(
        HttpMasterConfig(
            namespace="pr-master-ns",
            targets=("project",),
            host="127.0.0.1",
            port=0,
            capability="sec-token",
            require_capability=True,
        ),
        lambda t: _StubReader(t, now),
        subscription_store=store,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        def _raw_status(
            method: str, path: str, *, headers: dict[str, str], body: bytes | None = None,
        ) -> int:
            req = urllib.request.Request(server.url + path, data=body, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return int(resp.status)
            except urllib.error.HTTPError as err:
                return int(err.code)

        # Unauthenticated -> 403
        assert _raw_status("GET", "/v1/subscriptions", headers={}) == 403
        # Browser Origin header -> 403
        assert _raw_status(
            "GET", "/v1/subscriptions", headers={"Authorization": auth_hdr, "Origin": "https://evil.example"},
        ) == 403
        # Wrong Content-Type -> 415
        assert _raw_status(
            "POST", "/v1/subscriptions/list",
            headers={"Authorization": auth_hdr, "Content-Type": "text/plain"},
            body=b"{}",
        ) == 415
        # Unknown operation -> 405
        assert _raw_status(
            "POST", "/v1/subscriptions/purge",
            headers={"Authorization": auth_hdr, "Content-Type": "application/json"},
            body=json.dumps({
                "protocol": DYNAMIC_SUBSCRIPTIONS_PROTOCOL,
                "namespace": "pr-master-ns",
                "request": {},
            }).encode("utf-8"),
        ) == 405
        # Namespace mismatch -> 409
        assert _raw_status(
            "POST", "/v1/subscriptions/list",
            headers={"Authorization": auth_hdr, "Content-Type": "application/json"},
            body=json.dumps({
                "protocol": DYNAMIC_SUBSCRIPTIONS_PROTOCOL,
                "namespace": "wrong-ns",
                "request": {},
            }).encode("utf-8"),
        ) == 409
        # Invalid filter_intent on non-repo scope -> 400
        assert _raw_status(
            "POST", "/v1/subscriptions/ensure",
            headers={"Authorization": auth_hdr, "Content-Type": "application/json"},
            body=json.dumps({
                "protocol": DYNAMIC_SUBSCRIPTIONS_PROTOCOL,
                "namespace": "pr-master-ns",
                "request": {
                    "scope": "pr",
                    "repo": "org/app",
                    "protocol": "github",
                    "number": 5,
                    "filter_intent": {
                        "protocol": "agent-pull-requests.filters/v1",
                        "where": {"from": {"users": ["alice"]}},
                    },
                },
            }).encode("utf-8"),
        ) == 400
    finally:
        server.close()
        thread.join(timeout=5)


def test_http_master_dynamic_subscriptions_enforces_deadline_on_busy_ledger_and_slow_callback(
    tmp_path: Path,
) -> None:
    """Verify busy ledger lock returns 503 within read_deadline_seconds and slow callbacks do not hold slots."""
    now = int(time.time())
    scheme = "Bear" + "er "
    auth_hdr = scheme + "dl-token"
    cb_started = threading.Event()
    cb_release = threading.Event()

    def _slow_callback(_op: str, _res: dict[str, Any]) -> None:
        cb_started.set()
        cb_release.wait(timeout=5.0)

    store = DynamicSubscriptionStore(state_root=tmp_path / "dl-subs", persist=True)
    server = HttpMasterServer(
        HttpMasterConfig(
            namespace="pr-master-ns",
            targets=("project",),
            host="127.0.0.1",
            port=0,
            capability="dl-token",
            require_capability=True,
            read_deadline_seconds=0.3,
        ),
        lambda t: _StubReader(t, now),
        subscription_store=store,
        on_subscription_change=_slow_callback,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # 1. Slow callback runs asynchronously so ensure returns immediately without holding the slot:
        t0 = time.monotonic()
        body = json.dumps({
            "protocol": DYNAMIC_SUBSCRIPTIONS_PROTOCOL,
            "namespace": "pr-master-ns",
            "request": {"scope": "temp", "repo": "org/cb", "protocol": "github", "number": 1},
        }).encode("utf-8")
        req = urllib.request.Request(
            server.url + "/v1/subscriptions/ensure",
            data=body,
            headers={"Authorization": auth_hdr, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
        assert time.monotonic() - t0 < 1.0
        assert cb_started.wait(timeout=2.0)

        # 2. Busy ledger lock returns 503 well within the 0.3s deadline (not 5s default lock timeout):
        assert server._subscriptions is not None
        lock_acquired = server._subscriptions._lock.acquire(timeout=1.0)
        assert lock_acquired
        try:
            t1 = time.monotonic()
            get_req = urllib.request.Request(
                server.url + "/v1/subscriptions",
                headers={"Authorization": auth_hdr},
                method="GET",
            )
            with pytest.raises(urllib.error.HTTPError) as err_info:
                urllib.request.urlopen(get_req, timeout=5)
            elapsed = time.monotonic() - t1
            assert err_info.value.code == 503
            assert elapsed < 1.5
        finally:
            server._subscriptions._lock.release()

        # 3. Holding store._lock directly (read-lock contention) also returns 503 within read_deadline_seconds:
        assert store._lock.acquire(timeout=1.0)
        try:
            t2 = time.monotonic()
            get_req2 = urllib.request.Request(
                server.url + "/v1/subscriptions",
                headers={"Authorization": auth_hdr},
                method="GET",
            )
            with pytest.raises(urllib.error.HTTPError) as err_info2:
                urllib.request.urlopen(get_req2, timeout=5)
            elapsed2 = time.monotonic() - t2
            assert err_info2.value.code == 503
            assert elapsed2 < 1.5
        finally:
            store._lock.release()
    finally:
        cb_release.set()
        server.close()
        thread.join(timeout=5)


def test_http_master_dynamic_subscriptions_paginates_large_ledger_within_response_budget(
    tmp_path: Path,
) -> None:
    """Verify a large ledger with big filter payloads paginates cleanly under 1 MiB without 503."""
    now = int(time.time())
    store = DynamicSubscriptionStore(state_root=tmp_path / "large-subs", persist=True)
    big_users = [f"reviewer-user-{i:04d}" for i in range(64)]
    big_filter = {
        "protocol": "agent-pull-requests.filters/v1",
        "where": {"from": {"users": big_users}},
    }
    expected_ids: set[str] = set()
    for idx in range(120):
        res = store.ensure(
            scope="repo",
            repo=f"org/repo-{idx:03d}",
            protocol="github",
            perspective="reviewer",
            subscriber_id=f"emitter-{idx:03d}",
            filter_intent=big_filter,
            ttl_seconds=3600,
        )
        expected_ids.add(str(res["subscription"]["subscription_id"]))

    server = HttpMasterServer(
        HttpMasterConfig(
            namespace="pr-master-ns",
            targets=("project",),
            host="127.0.0.1",
            port=0,
            capability="page-token",
            require_capability=True,
        ),
        lambda t: _StubReader(t, now),
        subscription_store=store,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = _make_client(server.url, token="page-token")
        seen: set[str] = set()
        pages = 0
        offset = 0
        while True:
            page = client.list_subscriptions({"limit": 50, "offset": offset})
            pages += 1
            assert page["total"] == 120
            for sub in page["subscriptions"]:
                seen.add(str(sub["subscription_id"]))
            if not page["has_more"]:
                break
            assert isinstance(page["next_offset"], int) and page["next_offset"] > offset
            offset = page["next_offset"]
        assert seen == expected_ids
        assert pages >= 3

        # Exact subscription_id lookup returns one entry even on a large ledger:
        sample_id = next(iter(expected_ids))
        exact = client.list_subscriptions({"subscription_id": sample_id, "include_targets": False})
        assert len(exact["subscriptions"]) == 1
        assert exact["subscriptions"][0]["subscription_id"] == sample_id
        assert exact["active_repo_targets"] == []

        # Round 6: open-PR observation via /v1/subscriptions/observe refreshes last_activity_at
        # across the max_staleness_seconds boundary, keeping the same subscription_id active:
        pr_res = client.ensure_subscription({
            "scope": "pr",
            "repo": "owner/project",
            "protocol": "gitea",
            "api_base": "https://forge.example",
            "perspective": "author",
            "number": 99,
            "max_staleness_seconds": 300,
        })
        pr_id = pr_res["subscription"]["subscription_id"]
        # Age last_activity_at to near staleness, then push an open-PR activity observation:
        with store._lock:
            store._subscriptions[pr_id].last_activity_at = time.time() - 250.0
            store._save_locked()
        obs = client.observe_subscription({
            "repo": "owner/project",
            "number": 99,
            "protocol": "gitea",
            "api_base": "https://forge.example",
            "snapshot": {
                "pr_state": "open",
                "merged": False,
                "head_sha": "b" * 40,
                "mergeable": "MERGEABLE",
                "review_decision": "",
                "checks_state": "pending",
                "updated_at": "2026-12-17T07:35:00Z",
                "provider": "gitea",
            },
        })
        assert obs["observed"] is True and obs["retired_count"] == 0
        # Sweep past the original staleness boundary (+100s) -> subscription MUST remain active with same ID:
        store.sweep_expired(now=time.time() + 100.0)
        still_active = client.list_subscriptions({"subscription_id": pr_id, "include_retired": False})
        assert len(still_active["subscriptions"]) == 1
        assert still_active["subscriptions"][0]["subscription_id"] == pr_id
    finally:
        server.close()
        thread.join(timeout=5)
