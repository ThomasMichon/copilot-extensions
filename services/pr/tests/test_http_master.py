from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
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
            dispatch_repo="forge.example/owner/harness-lane",
            max_age_seconds=600,
        )
        tasks, unavailable = collect_reviewer_tasks(client, emitter_cfg)
        assert len(tasks) == 1 and unavailable == 0
        assert tasks[0]["repo"] == "forge.example/owner/harness-lane"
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

        # Unsupported operation -> 405.
        req_write = urllib.request.Request(
            server.url + "/v1/repositories/project/delete",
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


def test_http_master_concurrency_saturation_deadlines_and_slot_recovery() -> None:
    import io
    import socket

    from agent_pull_requests_service.http_master import _DeadlineReader

    # 1. Deterministic _DeadlineReader expiry on header and body reads.
    class _FakeSock:
        def __init__(self) -> None:
            self.timeouts: list[float] = []

        def settimeout(self, t: float) -> None:
            self.timeouts.append(t)

    expired = _DeadlineReader(io.BytesIO(b"GET / HTTP/1.1\r\n"), _FakeSock(), time.monotonic() - 1)
    with pytest.raises(TimeoutError):
        expired.readline()
    with pytest.raises(TimeoutError):
        expired.read(4)

    # 2. Live max_concurrency=1 saturation rejects excess connection with 503 BEFORE handler
    #    thread creation, then recovers the slot cleanly after handler error/completion.
    now = int(time.time())
    entered = threading.Event()
    release = threading.Event()
    fail_first = {"fail": True}

    class _BlockingReader(_StubReader):
        def request(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
            entered.set()
            release.wait(timeout=5)
            if fail_first["fail"]:
                fail_first["fail"] = False
                raise OSError("transient_reader_error")
            return super().request(operation, payload)

    reader = _BlockingReader("project", now)
    server = HttpMasterServer(
        HttpMasterConfig(
            namespace="pr-master-ns",
            targets=("project",),
            host="127.0.0.1",
            port=0,
            require_capability=False,
            max_concurrency=1,
            read_deadline_seconds=5.0,
        ),
        lambda _t: reader,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Hold the single slot inside the blocking reader.
        first_status: list[int] = []

        def run_first() -> None:
            try:
                urllib.request.urlopen(server.url + "/v1/repositories")
            except urllib.error.HTTPError as err:
                first_status.append(err.code)
                err.close()

        t1 = threading.Thread(target=run_first, daemon=True)
        t1.start()
        assert entered.wait(timeout=5)

        # Second concurrent client hits bounded connection admission -> immediate 503.
        with socket.create_connection(("127.0.0.1", server.port), timeout=5) as s2:
            s2.sendall(b"GET /v1/repositories HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            banner = s2.recv(4096)
        assert b"503 Service Unavailable" in banner

        # Release first request (which raises OSError -> 503), verify slot recovers for request 3!
        release.set()
        t1.join(timeout=5)
        assert first_status == [503]

        with urllib.request.urlopen(server.url + "/v1/repositories", timeout=5) as resp:
            assert resp.status == 200
            listing = json.loads(resp.read().decode("utf-8"))
            assert listing["namespace"] == "pr-master-ns"
    finally:
        release.set()
        server.close()
        thread.join(timeout=5)


def test_serve_master_sanitizes_capability_command_timeout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import subprocess

    from agent_pull_requests_service import __main__ as service_main
    from agent_pull_requests_service.http_master import read_capability_command

    secret_arg = "--secret-marker-do-not-log"

    def raise_timeout(argv: list[str], **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(argv, 10.0)

    monkeypatch.setattr(subprocess, "run", raise_timeout)
    with pytest.raises(ValueError, match="capability command timed out or failed") as exc_info:
        read_capability_command(["/usr/bin/fake-vault", secret_arg])
    assert secret_arg not in str(exc_info.value)

    rc = service_main.main(
        [
            "serve-master",
            "--namespace",
            "ns-test",
            "--target",
            "project",
            "--socket",
            "/tmp/nonexistent-pr-service.sock",
            "--capability-command-arg",
            "/usr/bin/fake-vault",
            f"--capability-command-arg={secret_arg}",
        ]
    )
    assert rc == 1
    captured = capsys.readouterr()
    assert "serve-master unavailable (ValueError)" in captured.err
    assert secret_arg not in captured.err and secret_arg not in captured.out


def test_http_master_exposes_subscriptions_and_structured_protocol_errors() -> None:
    now = int(time.time())

    class _SubReader(_StubReader):
        def request(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
            self.calls.append((operation, dict(payload)))
            if operation == "subscribe":
                return {
                    "registration_id": "reg-sub-1",
                    "expires_at": self.now + int(payload["ttl"]),
                    "cursor": 10,
                }
            if operation == "events":
                if payload.get("after") == 1:
                    raise ValueError("repository_history_gap")
                if payload.get("registration_id") == "reg-missing":
                    raise ValueError("repository_registration_not_found")
                return {
                    "events": [
                        {"sequence": 11, "event_id": "evt-11", "number": 7, "kind": "pr_updated"}
                    ],
                    "more": False,
                }
            if operation == "acknowledge":
                return {"acknowledged": 11}
            if operation == "cancel":
                return {"cancelled": True}
            return super().request(operation, payload)

    reader = _SubReader("project", now)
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
        with urllib.request.urlopen(
            server.url + "/v1/repositories/project/capabilities", timeout=5,
        ) as resp:
            caps = json.loads(resp.read().decode("utf-8"))
        assert caps["subscriptions"]["protocol"] == REPOSITORY_PROTOCOL
        assert set(caps["subscriptions"]["operations"]) == {
            "subscribe", "inspect-request", "inspect", "events", "acknowledge", "cancel",
        }

        def post(op: str, req_body: dict[str, Any]) -> dict[str, Any]:
            envelope = {
                "protocol": caps["protocol"],
                "namespace": caps["namespace"],
                "repository_key": caps["repository_key"],
                "request": req_body,
            }
            req = urllib.request.Request(
                f"{server.url}/v1/repositories/project/{op}",
                data=json.dumps(envelope).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                loaded: dict[str, Any] = json.loads(r.read().decode("utf-8"))
                return loaded

        sub_out = post("subscribe", {"request_id": "req-1", "ttl": 600})
        assert sub_out["result"]["registration_id"] == "reg-sub-1"

        ev_out = post("events", {"registration_id": "reg-sub-1", "after": 10, "limit": 20})
        assert ev_out["result"]["events"][0]["event_id"] == "evt-11"

        ack_out = post("acknowledge", {"registration_id": "reg-sub-1", "event_id": "evt-11"})
        assert ack_out["result"]["acknowledged"] == 11

        # Structured 410 history gap and 404 registration not found propagate cleanly.
        with pytest.raises(urllib.error.HTTPError) as gap_exc:
            post("events", {"registration_id": "reg-sub-1", "after": 1, "limit": 20})
        assert gap_exc.value.code == 410
        assert json.loads(gap_exc.value.read().decode("utf-8"))["error"] == "repository_history_gap"

        with pytest.raises(urllib.error.HTTPError) as miss_exc:
            post("events", {"registration_id": "reg-missing", "after": 10, "limit": 20})
        assert miss_exc.value.code == 404
        assert (
            json.loads(miss_exc.value.read().decode("utf-8"))["error"]
            == "repository_registration_not_found"
        )

        cancel_out = post("cancel", {"registration_id": "reg-sub-1"})
        assert cancel_out["result"]["cancelled"] is True
    finally:
        server.close()
        thread.join(timeout=5)


def test_local_host_config_parses_and_validates_http_master(tmp_path: Path) -> None:
    from agent_pull_requests_service.local_config import HttpMasterHostConfig, LocalHostConfig

    cap_file = tmp_path / "master-cap.txt"
    cap_file.write_text("secret-cap-token-value\n", encoding="ascii")
    if os.name == "posix":
        os.chmod(cap_file, 0o600)

    parsed = HttpMasterHostConfig.parse(
        {
            "host": "0.0.0.0",
            "port": 8789,
            "capability_file": str(cap_file),
            "subscriptions_state_root": str(tmp_path / "subs"),
        },
        available_targets=("ado-sample-a", "ado-sample-b"),
        bound_targets=frozenset({"ado-sample-a", "ado-sample-b"}),
    )
    assert parsed.targets == ("ado-sample-a", "ado-sample-b")
    assert parsed.port == 8789
    built = parsed.build(namespace="fleet-pr")
    assert built.namespace == "fleet-pr"
    assert built.capability == "secret-cap-token-value"
    assert built.require_capability is True

    # Non-loopback without capability fails closed.
    with pytest.raises(ValueError, match="unauthenticated http_master is permitted only on 127.0.0.1"):
        HttpMasterHostConfig.parse(
            {"host": "0.0.0.0", "port": 8789, "allow_loopback_unauthenticated": True},
            available_targets=("ado-sample-a",),
            bound_targets=frozenset({"ado-sample-a"}),
        )

    # Unknown or unbound target fails closed.
    with pytest.raises(ValueError, match="configured repository_cache targets"):
        HttpMasterHostConfig.parse(
            {"host": "127.0.0.1", "targets": ["missing-target"], "allow_loopback_unauthenticated": True},
            available_targets=("ado-sample-a",),
            bound_targets=frozenset({"ado-sample-a"}),
        )
    with pytest.raises(ValueError, match="bound repository_cache targets"):
        HttpMasterHostConfig.parse(
            {"host": "127.0.0.1", "targets": ["ado-sample-a"], "allow_loopback_unauthenticated": True},
            available_targets=("ado-sample-a",),
            bound_targets=frozenset(),
        )

    # Filtered profile rejects http_master.
    if sys.platform == "linux":
        root = tmp_path / "filtered-root"
        root.mkdir(mode=0o700)
        with pytest.raises(ValueError, match="http_master requires repository-local/v1"):
            LocalHostConfig.parse(
                {
                    "schema": "agent-pull-requests.service",
                    "version": 4,
                    "profile": "repository-filtered/v2",
                    "root": str(root),
                    "namespace": "ns-1",
                    "repository_cache": {
                        "protocol": "agent-pull-requests.filtered-population/v1",
                        "socket": str(root / "local.sock"),
                        "peers": [{"uid": os.getuid(), "principal": "local-master"}],
                        "repositories": [
                            {
                                "target": "ado-sample-a",
                                "identity": {
                                    "namespace": "ns-1",
                                    "provider": "azure-devops",
                                    "endpoint": "https://contoso.visualstudio.com",
                                    "account": "observer",
                                    "repo": "My Project/My.Repo",
                                },
                                "prefix": [sys.executable],
                                "credential_command": [sys.executable],
                                "source_config": str(tmp_path / "src.yaml"),
                            }
                        ],
                        "bindings": [
                            {"principal": "local-master", "target": "ado-sample-a", "consumer": "pr-master"}
                        ],
                        "definitions": {"protocol": "agent-pull-requests.filters/v1", "sets": {}},
                        "sponsors": [],
                    },
                    "http_master": {
                        "host": "127.0.0.1",
                        "port": 8789,
                        "allow_loopback_unauthenticated": True,
                    },
                }
            )


@pytest.mark.skipif(sys.platform != "linux", reason="local repository socket requires Linux SO_PEERCRED")
def test_integrated_http_master_lifecycle_in_local_host_config(tmp_path: Path) -> None:
    import asyncio
    import socket as sock_mod
    from agent_pull_requests_service import hosting
    from agent_pull_requests_service.local_config import LocalHostConfig

    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    cap_file = tmp_path / "master-cap.txt"
    cap_file.write_text("integrated-master-secret\n", encoding="ascii")
    os.chmod(cap_file, 0o600)
    filter_file = tmp_path / "filter.json"
    filter_file.write_text(
        json.dumps({
            "protocol": "agent-pull-requests.filters/v1",
            "where": {
                "all": [
                    {"repo": ["My Project/My.Repo"]},
                    {"assigned": {"users": ["00000000-0000-4000-8000-000000000001"]}},
                ]
            },
        }),
        encoding="utf-8",
    )
    os.chmod(filter_file, 0o600)
    src_cfg = tmp_path / "ado.yaml"
    src_cfg.write_text("repos: {}\n", encoding="utf-8")

    with sock_mod.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    cfg = LocalHostConfig.parse(
        {
            "schema": "agent-pull-requests.service",
            "version": 2,
            "profile": "repository-local/v1",
            "root": str(root),
            "namespace": "fleet-test",
            "interval": 60,
            "reviewer_actions": True,
            "repository_cache": {
                "protocol": "agent-pull-requests.repository-cache/v1",
                "socket": str(root / "local.sock"),
                "peers": [{"uid": int(getattr(os, "getuid", lambda: 0)()), "principal": "local-master"}],
                "repositories": [
                    {
                        "target": "ado-sample",
                        "identity": {
                            "namespace": "fleet-test",
                            "provider": "azure-devops",
                            "endpoint": "https://contoso.visualstudio.com",
                            "account": "observer",
                            "repo": "My Project/My.Repo",
                        },
                        "prefix": [
                            sys.executable, "-c",
                            "from agent_worktrees.current_roster_entry import console_entry; console_entry()",
                        ],
                        "credential_command": [sys.executable],
                        "source_config": str(src_cfg),
                        "population_filter": str(filter_file),
                    }
                ],
                "bindings": [
                    {"principal": "local-master", "target": "ado-sample", "consumer": "pr-master"}
                ],
            },
            "http_master": {
                "host": "127.0.0.1",
                "port": port,
                "capability_file": str(cap_file),
            },
        }
    )
    cfg.store().provision()

    async def _exercise() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(hosting.run(cfg, stop=stop))

        def _probe() -> dict[str, Any]:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/repositories/ado-sample/capabilities",
                headers={"Authorization": "Bearer integrated-master-secret"},
            )
            with urllib.request.urlopen(req, timeout=2) as resp:
                raw_doc = json.loads(resp.read().decode("utf-8"))
            assert isinstance(raw_doc, dict)
            with pytest.raises(urllib.error.HTTPError) as unauth:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/v1/repositories", timeout=2,
                )
            assert unauth.value.code == 403
            return raw_doc

        try:
            deadline = time.monotonic() + 10.0
            last_err: Exception | None = None
            while time.monotonic() < deadline:
                try:
                    doc = await asyncio.to_thread(_probe)
                    assert doc["identity"]["repo"] == "My Project/My.Repo"
                    assert doc["identity"]["provider"] == "azure-devops"
                    last_err = None
                    break
                except Exception as exc:
                    last_err = exc
                    await asyncio.sleep(0.1)
            assert last_err is None, f"integrated http_master failed: {last_err}"
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=10.0)

    asyncio.run(_exercise())


@pytest.mark.skipif(sys.platform != "linux", reason="local repository socket requires Linux SO_PEERCRED")
def test_integrated_http_master_propagates_unsettled_close_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import socket as sock_mod
    from agent_pull_requests_service import hosting
    from agent_pull_requests_service.http_master import HttpMasterServer
    from agent_pull_requests_service.local_config import LocalHostConfig

    root = tmp_path / "state-unsettle"
    root.mkdir(mode=0o700)
    cap_file = tmp_path / "master-cap.txt"
    cap_file.write_text("integrated-master-secret\n", encoding="ascii")
    os.chmod(cap_file, 0o600)
    filter_file = tmp_path / "filter.json"
    filter_file.write_text(
        json.dumps({
            "protocol": "agent-pull-requests.filters/v1",
            "where": {
                "all": [
                    {"repo": ["My Project/My.Repo"]},
                    {"assigned": {"users": ["00000000-0000-4000-8000-000000000001"]}},
                ]
            },
        }),
        encoding="utf-8",
    )
    os.chmod(filter_file, 0o600)
    src_cfg = tmp_path / "ado.yaml"
    src_cfg.write_text("repos: {}\n", encoding="utf-8")

    with sock_mod.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    cfg = LocalHostConfig.parse(
        {
            "schema": "agent-pull-requests.service",
            "version": 2,
            "profile": "repository-local/v1",
            "root": str(root),
            "namespace": "fleet-test",
            "interval": 60,
            "reviewer_actions": True,
            "repository_cache": {
                "protocol": "agent-pull-requests.repository-cache/v1",
                "socket": str(root / "local.sock"),
                "peers": [{"uid": int(getattr(os, "getuid", lambda: 0)()), "principal": "local-master"}],
                "repositories": [
                    {
                        "target": "ado-sample",
                        "identity": {
                            "namespace": "fleet-test",
                            "provider": "azure-devops",
                            "endpoint": "https://contoso.visualstudio.com",
                            "account": "observer",
                            "repo": "My Project/My.Repo",
                        },
                        "prefix": [
                            sys.executable, "-c",
                            "from agent_worktrees.current_roster_entry import console_entry; console_entry()",
                        ],
                        "credential_command": [sys.executable],
                        "source_config": str(src_cfg),
                        "population_filter": str(filter_file),
                    }
                ],
                "bindings": [
                    {"principal": "local-master", "target": "ado-sample", "consumer": "pr-master"}
                ],
            },
            "http_master": {
                "host": "127.0.0.1",
                "port": port,
                "capability_file": str(cap_file),
            },
        }
    )
    cfg.store().provision()
    orig_close = HttpMasterServer.close

    def _close_unsettled(self: HttpMasterServer, *, relay_timeout: float | None = None) -> bool:
        orig_close(self, relay_timeout=relay_timeout)
        return False

    monkeypatch.setattr(HttpMasterServer, "close", _close_unsettled)

    async def _exercise() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(hosting.run(cfg, stop=stop))
        await asyncio.sleep(0.3)
        stop.set()
        with pytest.raises(RuntimeError, match="http_master failed to settle cleanly"):
            await asyncio.wait_for(task, timeout=10.0)

    asyncio.run(_exercise())


