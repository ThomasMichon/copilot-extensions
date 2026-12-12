from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any

import pytest
from agent_pull_requests.master_emitter import (
    REVIEWER_ACTIONS_PROTOCOL,
    ReviewerEmitterConfig,
    collect_reviewer_tasks,
)
from agent_pull_requests.master_federation import MasterClient, MasterConfig

from agent_pull_requests_service.http_master import (
    HttpMasterConfig,
    HttpMasterServer,
    LocalSocketReader,
)
from agent_pull_requests_service.local_client import PROTOCOL as REPOSITORY_PROTOCOL


class _StubReader:
    def __init__(self, target: str, now: int) -> None:
        self.target = target
        self.now = now
        self.deadline: float | None = None
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.identity = {
            "namespace": "pr-master-ns",
            "provider": "gitea",
            "endpoint": "https://forge.example",
            "account": "observer",
            "repo": "owner/project",
        }

    def request(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((operation, dict(payload)))
        if operation == "query":
            return {
                "identity": self.identity,
                "inventory": {"outcome": "complete", "observed_at": self.now},
                "cursor": "a" * 64,
                "now": self.now,
                "pulls": [
                    {
                        "number": 7,
                        "observed_at": self.now,
                        "error": "",
                        "facts": {
                            "provider": "gitea",
                            "pr_state": "open",
                            "merged": False,
                            "head_sha": "1" * 40,
                            "base_sha": "2" * 40,
                            "base_ref": "main",
                            "mergeable": True,
                            "checks_state": "success",
                            "title": "Add federation server",
                            "draft": False,
                            "reviews": [],
                            "reviews_complete": True,
                            "updated_at": "2026-12-12T00:00:00Z",
                        },
                    }
                ],
            }
        if operation == "next-actions":
            return {
                "protocol": REVIEWER_ACTIONS_PROTOCOL,
                "identity": self.identity,
                "reviewer": "reviewer",
                "inventory": {"outcome": "complete", "observed_at": self.now},
                "cursor": "c" * 64,
                "next_actions": [
                    {
                        "pr": 7,
                        "action": "initial_verdict",
                        "reason": "author_create",
                        "actor": "reviewer",
                        "actor_role": "reviewer",
                        "candidate": {"head": "1" * 40, "base": "2" * 40},
                        "cause": {"event_id": "evt-7", "since": self.now - 10},
                        "observed_at": self.now,
                        "expires_at": self.now + 600,
                    }
                ],
                "unavailable": [],
                "more": False,
                "next_after": None,
            }
        return {"operation": operation, "payload": payload}


def test_http_master_end_to_end_authenticated_bearer_and_single_reader_reuse() -> None:
    import subprocess

    now = int(time.time())
    reader = _StubReader("project", now)
    factory_calls: list[str] = []

    def factory(target: str) -> _StubReader:
        factory_calls.append(target)
        return reader

    server = HttpMasterServer(
        HttpMasterConfig(
            namespace="pr-master-ns",
            targets=("project",),
            host="127.0.0.1",
            port=0,
            capability="bearer-master-token",
            require_capability=True,
        ),
        factory,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Authenticated MasterClient sending `Authorization: Bearer <token>` interoperates cleanly.
        client = MasterClient(
            MasterConfig(
                url=server.url,
                credential_command=("/usr/bin/fake-vault", "get"),
                max_age_seconds=600,
            ),
            credential_runner=lambda cmd, _t: subprocess.CompletedProcess(
                args=list(cmd), returncode=0, stdout="bearer-master-token\n", stderr="",
            ),
        )
        health = client.health()
        assert health["namespace"] == "pr-master-ns"
        assert [r["target"] for r in health["repositories"]] == ["project"]

        snap, status = client.fetch_pr("owner/project", 7, expected_provider="gitea")
        assert snap.head_sha == "1" * 40
        assert status["source"] == "master"

        # Single POST reuses exactly ONE reader for both capability verification and operation.
        before_post = len(factory_calls)
        _ = client.query("project", {"number": 7})
        assert len(factory_calls) - before_post == 1

        emitter_cfg = ReviewerEmitterConfig(
            target="project",
            reviewer="reviewer",
            task_label="review-worker",
            dispatch_repo="harness-lane",
            max_age_seconds=600,
        )
        tasks, unavailable = collect_reviewer_tasks(client, emitter_cfg)
        assert len(tasks) == 1 and unavailable == 0
        assert tasks[0]["repo"] == "harness-lane"
        assert json.loads(tasks[0]["payload_inline"])["pr_number"] == 7
    finally:
        server.close()
        thread.join(timeout=5)


def test_http_master_security_boundaries_and_local_socket_reader() -> None:
    now = int(time.time())
    reader = _StubReader("project", now)
    custom_header = "X-PR-Master-Capability"
    server = HttpMasterServer(
        HttpMasterConfig(
            namespace="pr-master-ns",
            targets=("project",),
            host="127.0.0.1",
            port=0,
            capability="secret-cap-value",
            require_capability=True,
            auth_header=custom_header,
        ),
        lambda _t: reader,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Missing capability -> 403.
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(server.url + "/v1/repositories")
        assert exc.value.code == 403
        exc.value.close()

        # Origin header rejected even with valid capability -> 403.
        req_origin = urllib.request.Request(
            server.url + "/v1/repositories",
            headers={
                custom_header: "secret-cap-value",
                "Origin": "https://browser.example",
            },
        )
        with pytest.raises(urllib.error.HTTPError) as exc2:
            urllib.request.urlopen(req_origin)
        assert exc2.value.code == 403
        exc2.value.close()

        # Non-read operation -> 405.
        req_write = urllib.request.Request(
            server.url + "/v1/repositories/project/subscribe",
            data=b"{}",
            headers={
                custom_header: "secret-cap-value",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc3:
            urllib.request.urlopen(req_write)
        assert exc3.value.code == 405
        exc3.value.close()

        # Malformed JSON -> 400.
        req_bad = urllib.request.Request(
            server.url + "/v1/repositories/project/query",
            data=b"{broken",
            headers={
                custom_header: "secret-cap-value",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc4:
            urllib.request.urlopen(req_bad)
        assert exc4.value.code == 400
        exc4.value.close()

        # Non-loopback without capability must refuse at config construction.
        with pytest.raises(ValueError, match="127.0.0.1"):
            HttpMasterConfig(
                namespace="pr-master-ns",
                targets=("project",),
                host="0.0.0.0",
                port=8080,
                require_capability=False,
            )

        # require_capability=True with capability=None must refuse before binding.
        with pytest.raises(ValueError, match="--capability-file"):
            HttpMasterConfig(
                namespace="pr-master-ns",
                targets=("project",),
                host="127.0.0.1",
                port=8080,
                capability=None,
                require_capability=True,
            )
    finally:
        server.close()
        thread.join(timeout=5)

    # Direct LocalSocketReader unit check: authoritative list_repositories & capabilities.
    class _FakeClient:
        namespace = "pr-master-ns"
        target = "project"
        deadline: float | None = None
        binding: dict[str, str] | None = None

        def list_repositories(self) -> dict[str, Any]:
            return {
                "protocol": REPOSITORY_PROTOCOL,
                "namespace": self.namespace,
                "repositories": [
                    {
                        "target": "project",
                        "identity": reader.identity,
                        "inventory": {"outcome": "complete"},
                        "known_members": 42,
                    }
                ],
            }

        def capabilities(self) -> dict[str, Any]:
            self.binding = {
                "protocol": REPOSITORY_PROTOCOL,
                "namespace": self.namespace,
                "repository_key": "f" * 64,
            }
            return {
                **self.binding,
                "target": self.target,
                "identity": reader.identity,
            }

    sock_reader = LocalSocketReader(_FakeClient())  # type: ignore[arg-type]
    caps = sock_reader.capabilities()
    assert caps["repository_key"] == "f" * 64
    assert caps["target"] == "project"
    listed = sock_reader.list_repositories()
    assert listed["repositories"][0]["known_members"] == 42
