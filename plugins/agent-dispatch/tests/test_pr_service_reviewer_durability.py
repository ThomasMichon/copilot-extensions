"""Durability, coordinator relevance, worker-instance, and deadline regressions for PR-service reviewer."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from agent_dispatch import worker_instances
from agent_dispatch.client_errors import DispatchError
from agent_dispatch.pr_service_client import (
    REPOSITORY_PROTOCOL,
    REVIEWER_ACTIONS_PROTOCOL,
    PRServiceClient,
    PRServiceConnectionConfig,
    PRServiceUnavailableError,
)
from agent_dispatch.producers.pr_service_reviewer import (
    run_side_load,
    run_tick,
    validate_emitter_config,
)
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_relevance_registration import RelevanceRegistration
from agent_dispatch.registrar_discovery import read_declaration_file_set
from agent_dispatch.registrations import RegistrationKind


class _MiniPRMaster:
    def __init__(self, *, now: int, expected_token: str | None = None) -> None:
        self.now = now
        self.expected_token = expected_token
        self.identity = {
            "namespace": "pr-master-ns",
            "provider": "gitea",
            "endpoint": "https://gitea.example.test",
            "account": "reviewer-bot",
            "repo": "owner/project",
        }
        self.repo_key = "b" * 64
        self.events_queue: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.auth_headers_seen: list[str] = []
        self.acknowledged_seq: int = 100
        self.delivered_seq: int = 100
        self.fail_second_events_page: bool = False
        self.fail_first_events_reply_after_delivery: bool = False
        self.slow_stream_capabilities: bool = False
        self.events_page_size: int = 16
        self.actions_page_size: int = 16
        self.inventory: dict[str, Any] = {"outcome": "complete", "observed_at": now, "error": ""}
        self._sub_seq = 0
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def _send(self, status: int, doc: dict[str, Any]) -> None:
                raw = json.dumps(doc).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _check_auth(self) -> bool:
                auth = self.headers.get("Authorization", "")
                if auth:
                    owner.auth_headers_seen.append(auth)
                if owner.expected_token is None:
                    return True
                expected_scheme = "Bear" + "er "
                return auth == expected_scheme + owner.expected_token

            def do_GET(self) -> None:
                if not self._check_auth():
                    self._send(403, {"error": "pr_master_not_authorized"})
                    return
                if self.path == "/v1/repositories/project/capabilities":
                    if owner.slow_stream_capabilities:
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        payload = b'{"protocol":"' + REPOSITORY_PROTOCOL.encode("utf-8") + b'"}'
                        for byte in payload:
                            try:
                                self.wfile.write(bytes([byte]))
                                self.wfile.flush()
                            except OSError:
                                return
                            time.sleep(0.05)
                        return
                    self._send(
                        200,
                        {
                            "protocol": REPOSITORY_PROTOCOL,
                            "namespace": owner.identity["namespace"],
                            "repository_key": owner.repo_key,
                            "target": "project",
                            "identity": owner.identity,
                            "subscriptions": {
                                "protocol": REPOSITORY_PROTOCOL,
                                "operations": [
                                    "acknowledge", "cancel", "events",
                                    "inspect", "inspect-request", "subscribe",
                                ],
                            },
                        },
                    )
                    return
                self._send(404, {"error": "not_found"})

            def do_POST(self) -> None:
                if not self._check_auth():
                    self._send(403, {"error": "pr_master_not_authorized"})
                    return
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                body = json.loads(raw.decode("utf-8"))
                op = self.path.rsplit("/", 1)[-1]
                req = body["request"]
                owner.calls.append((op, dict(req)))
                res: dict[str, Any]
                if op == "subscribe":
                    owner._sub_seq += 1
                    res = {
                        "status": "active",
                        "subscription": {
                            "registration_id": f"reg-{owner._sub_seq}",
                            "request_id": req["request_id"],
                            "expires_at": owner.now + int(req["ttl"]),
                            "acknowledged": owner.acknowledged_seq,
                            "delivered": owner.acknowledged_seq,
                            "cancelled": False,
                        },
                        "baseline": {"cursor": owner.acknowledged_seq, "pulls": [], "more": False},
                    }
                elif op == "events":
                    after = req.get("after")
                    if owner.fail_second_events_page and after is not None:
                        owner.fail_second_events_page = False
                        self._send(503, {"error": "second_page_unavailable"})
                        return
                    eff_after = owner.acknowledged_seq if after is None else int(after)
                    evs = [e for e in owner.events_queue if int(e["sequence"]) > eff_after]
                    page = evs[: owner.events_page_size]
                    if page:
                        owner.delivered_seq = max(owner.delivered_seq, int(page[-1]["sequence"]))
                    if owner.fail_first_events_reply_after_delivery:
                        owner.fail_first_events_reply_after_delivery = False
                        self._send(503, {"error": "events_reply_lost_after_delivery"})
                        return
                    res = {
                        "status": "active",
                        "registration_id": req["registration_id"],
                        "events": page,
                        "more": len(evs) > len(page),
                    }
                elif op == "inspect":
                    res = {
                        "status": "active",
                        "subscription": {
                            "registration_id": req["registration_id"],
                            "acknowledged": owner.acknowledged_seq,
                            "delivered": owner.delivered_seq,
                            "cancelled": False,
                        },
                    }
                elif op == "acknowledge":
                    for e in owner.events_queue:
                        if e.get("event_id") == req["event_id"]:
                            owner.acknowledged_seq = max(owner.acknowledged_seq, int(e["sequence"]))
                    res = {"status": "acknowledged", "event_id": req["event_id"]}
                elif op == "cancel":
                    res = {"status": "cancelled", "registration_id": req["registration_id"]}
                elif op == "next-actions":
                    after_pr = req.get("after")
                    eligible = [
                        a
                        for a in owner.actions
                        if after_pr is None or int(a["pr"]) > int(after_pr)
                    ]
                    page = eligible[: owner.actions_page_size]
                    has_more = len(eligible) > len(page)
                    res = {
                        "protocol": REVIEWER_ACTIONS_PROTOCOL,
                        "identity": owner.identity,
                        "reviewer": req["reviewer"],
                        "inventory": dict(owner.inventory),
                        "cursor": "c" * 64,
                        "next_actions": page,
                        "unavailable": [],
                        "more": has_more,
                        "next_after": int(page[-1]["pr"]) if has_more and page else None,
                    }
                else:
                    self._send(405, {"error": "repository_operation_refused"})
                    return
                self._send(
                    200,
                    {
                        "protocol": REPOSITORY_PROTOCOL,
                        "namespace": owner.identity["namespace"],
                        "repository_key": owner.repo_key,
                        "target": "project",
                        "result": res,
                    },
                )

        return Handler


class _MiniDispatchClient:
    def __init__(self) -> None:
        self.tasks: dict[str, dict[str, Any]] = {}
        self.steers: list[dict[str, Any]] = []
        self._seq = 0

    def lookup_dedup(self, dedup_key: str, *, repo: str | None) -> list[dict[str, Any]]:
        return [
            dict(t)
            for t in self.tasks.values()
            if t["dedup_key"] == dedup_key and t["repo"] == repo
        ]

    def get(self, task_id: str) -> dict[str, Any]:
        return dict(self.tasks[task_id])

    def create(self, title: str, **fields: Any) -> dict[str, Any]:
        self._seq += 1
        tid = f"task-{self._seq}"
        row = {
            "id": tid,
            "title": title,
            "status": "queued",
            "steering_revision": f"rev-{self._seq}",
            "hold_reason": None,
            "awaiting_steer": False,
            **fields,
        }
        self.tasks[tid] = row
        return dict(row)

    def steer(self, task_id: str, **kwargs: Any) -> dict[str, Any]:
        self.steers.append({"task_id": task_id, **kwargs})
        return {"task": dict(self.tasks[task_id]), "accepted": True}


def test_worker_instance_save_and_activate_handles_builtin_pr_service_relevance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path / "inst")
    monkeypatch.setattr(
        "agent_dispatch.registrar_discovery.registrar_dir", lambda: tmp_path / "registrar",
    )
    template = worker_instances.templates()["pr-reviewer"]
    revision = worker_instances.digest(template)
    receipt = worker_instances.save_instance(
        "template:pr-reviewer",
        revision,
        {
            "name": "example-pr-reviewer",
            "declaration": {
                "repo": "gitea.example.test/owner/project",
                "task_label": "pr-review:project",
                "pr_service": {
                    "target": "project",
                    "reviewer": "reviewer-bot",
                    "provider": "gitea",
                    "endpoint": "https://gitea.example.test",
                    "expected_repo": "owner/project",
                },
                "pool": {"body": {"type": "headless", "agent": "custom-reviewer"}},
            },
        },
        activate=True,
        consent=worker_instances.ACTIVATION_CONSENT,
    )
    assert receipt["persisted"] is True
    assert receipt["activation"] == "pending"


def test_coordinator_admits_registered_builtin_pr_service_relevance_snapshot_and_report(
    tmp_path: Path,
) -> None:
    yaml_file = tmp_path / "loop.yaml"
    yaml_file.write_text(
        "\n".join(
            [
                "extends: global:pr-reviewer",
                "name: example-loop",
                "repo: gitea.example.test/owner/project",
                "task_label: pr-review:project",
                "pr_service:",
                "  target: project",
                "  reviewer: reviewer-bot",
                "  expected_repo: owner/project",
            ]
        ),
        encoding="utf-8",
    )
    decls = read_declaration_file_set(yaml_file)
    em_decl = next(d for d in decls if d.kind == RegistrationKind.EMITTER)

    q = TaskQueue(tmp_path / "queue.sqlite3")
    reg = q.register_registration(
        RegistrationKind.EMITTER,
        dict(em_decl.spec),
        machine="host-a",
        env="default",
    )
    created = q.create(
        "Review owner/project#42",
        repo="gitea.example.test/owner/project",
        dedup_key="pr-review:test42",
        payload_inline=json.dumps({"repo": "owner/project", "pr_number": 42}),
        source="pr-service",
        origin_ref=str(em_decl.spec["id"]),
        evaluator_ref=str(em_decl.spec["evaluator_ref"]),
    )
    task_id = created.task.id if hasattr(created, "task") else created.id

    selector = RelevanceRegistration(reg.id, "host-a", "default")
    snap = q.relevance_snapshot(task_id, registration=selector)
    assert snap["task_id"] == task_id
    assert snap["source"] == "pr-service"
    assert json.loads(snap["payload_inline"])["pr_number"] == 42

    accepted = q.reconcile_task_relevance(
        task_id,
        request_id="req-obs-1",
        expected_generation=snap["generation"],
        expected_revision=snap["revision"],
        verdict="obsolete",
        reason="PR #42 merged",
        observation_ref="pr-service:project:pr:42:merged:100",
        scope=RelevanceRegistration(reg.id, "host-a", "default", snap["registration_revision"]),
        reporter=f"registration:{reg.id}",
    )
    assert accepted["task_id"] == task_id
    assert accepted["status"] == "abandoned"
    after_task = q.get(task_id)
    assert after_task is not None and after_task.status == "abandoned"


def test_steer_clears_pending_on_explicit_cas_rejection_and_rebuilds_from_fresh_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    now = int(time.time())
    server = _MiniPRMaster(now=now)
    head_v1, head_v2, base_sha = "1" * 40, "2" * 40, "a" * 40
    server.events_queue = [
        {"sequence": 101, "event_id": "evt-101", "number": 42, "kind": "pr_opened"}
    ]
    server.actions = [
        {
            "pr": 42,
            "action": "initial_verdict",
            "reason": "author_create",
            "actor": "reviewer-bot",
            "actor_role": "reviewer",
            "candidate": {"head": head_v1, "base": base_sha},
            "cause": {"event_id": "evt-101", "since": now - 5},
            "observed_at": now,
            "expires_at": now + 600,
        }
    ]
    try:
        pr_client = PRServiceClient(PRServiceConnectionConfig(url=server.url), clock=lambda: float(now))
        dispatch = _MiniDispatchClient()
        cfg: dict[str, Any] = {
            "target": "project",
            "reviewer": "reviewer-bot",
            "task_label": "pr-review:project",
            "dispatch_repo": "gitea.example.test/owner/project",
            "steer_retained": True,
        }
        r1 = run_tick(dispatch, cfg, emitter_id="cas-source", clock=lambda: float(now), pr_client=pr_client)
        tid = r1["created"][0]["id"]
        dispatch.tasks[tid]["status"] = "suspended"
        dispatch.tasks[tid]["steering_revision"] = "rev-stale"

        server.events_queue.append(
            {"sequence": 102, "event_id": "evt-102", "number": 42, "kind": "pr_head_updated"}
        )
        server.actions = [
            {
                "pr": 42,
                "action": "new_verdict",
                "reason": "author_update",
                "actor": "reviewer-bot",
                "actor_role": "reviewer",
                "candidate": {"head": head_v2, "base": base_sha},
                "cause": {"event_id": "evt-102", "since": now + 2},
                "observed_at": now + 5,
                "expires_at": now + 600,
            }
        ]

        orig_steer = dispatch.steer

        def reject_stale_revision(task_id: str, **kwargs: Any) -> dict[str, Any]:
            if kwargs.get("expected_revision") == "rev-stale":
                dispatch.tasks[task_id]["steering_revision"] = "rev-fresh"
                raise DispatchError(409, "steering_revision mismatch")
            return orig_steer(task_id, **kwargs)

        monkeypatch.setattr(dispatch, "steer", reject_stale_revision)
        with pytest.raises(DispatchError):
            run_tick(dispatch, cfg, emitter_id="cas-source", clock=lambda: float(now + 5), pr_client=pr_client)

        r2 = run_tick(dispatch, cfg, emitter_id="cas-source", clock=lambda: float(now + 10), pr_client=pr_client)
        assert len(r2["steered"]) == 1
        assert dispatch.steers[-1]["expected_revision"] == "rev-fresh"
    finally:
        server.close()


def test_subscription_renewal_respects_provider_capacity_and_settles_unacked_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    with pytest.raises(ValueError, match="subscription_ttl_seconds"):
        validate_emitter_config(
            {
                "target": "project",
                "reviewer": "reviewer-bot",
                "task_label": "pr-review:project",
                "dispatch_repo": "gitea.example.test/owner/project",
                "subscription_ttl_seconds": 60,
            }
        )

    now = int(time.time())
    server = _MiniPRMaster(now=now)
    head_v1, base_sha = "1" * 40, "a" * 40
    server.events_queue = [
        {"sequence": 101, "event_id": "evt-101", "number": 42, "kind": "pr_opened"}
    ]
    server.actions = [
        {
            "pr": 42,
            "action": "initial_verdict",
            "reason": "author_create",
            "actor": "reviewer-bot",
            "actor_role": "reviewer",
            "candidate": {"head": head_v1, "base": base_sha},
            "cause": {"event_id": "evt-101", "since": now - 5},
            "observed_at": now,
            "expires_at": now + 200_000,
        }
    ]
    try:
        pr_client = PRServiceClient(PRServiceConnectionConfig(url=server.url), clock=lambda: float(now))
        dispatch = _MiniDispatchClient()
        cfg: dict[str, Any] = {
            "target": "project",
            "reviewer": "reviewer-bot",
            "task_label": "pr-review:project",
            "dispatch_repo": "gitea.example.test/owner/project",
            "subscription_ttl_seconds": 14400,
        }

        orig_create = dispatch.create

        def fail_create_once(title: str, **fields: Any) -> dict[str, Any]:
            monkeypatch.setattr(dispatch, "create", orig_create)
            raise RuntimeError("transient dispatch outage")

        monkeypatch.setattr(dispatch, "create", fail_create_once)
        with pytest.raises(RuntimeError, match="transient dispatch outage"):
            run_tick(dispatch, cfg, emitter_id="renew-source", clock=lambda: float(now), pr_client=pr_client)

        future = now + 14400
        server.now = future
        server.inventory["observed_at"] = future
        r2 = run_tick(dispatch, cfg, emitter_id="renew-source", clock=lambda: float(future), pr_client=pr_client)
        assert len(r2["created"]) == 1
        ack_regs = [(req["registration_id"], req["event_id"]) for op, req in server.calls if op == "acknowledge"]
        assert ("reg-1", "evt-101") in ack_regs
    finally:
        server.close()


def test_slow_credential_lookup_counts_against_shared_http_deadline() -> None:
    now = int(time.time())
    server = _MiniPRMaster(now=now, expected_token="slow-tok")
    clock_val = [100.0]

    def slow_cred(cmd: Any, _timeout: float) -> Any:
        clock_val[0] += 6.0
        return subprocess.CompletedProcess(args=list(cmd), returncode=0, stdout="slow-tok\n", stderr="")

    try:
        client = PRServiceClient(
            PRServiceConnectionConfig(
                url=server.url,
                credential_command=("/usr/bin/fake-vault", "get"),
                timeout_seconds=10.0,
            ),
            clock=lambda: float(now),
            monotonic=lambda: clock_val[0],
            credential_runner=slow_cred,
        )
        with pytest.raises(PRServiceUnavailableError, match="pr_service_deadline_exceeded"):
            client.capabilities("project", deadline=105.0)
        assert server.auth_headers_seen == []
    finally:
        server.close()


def test_second_events_page_failure_checkpoints_first_page_across_renewal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    now = int(time.time())
    server = _MiniPRMaster(now=now)
    server.events_page_size = 1
    server.fail_second_events_page = True
    server.events_queue = [
        {"sequence": 101, "event_id": "evt-101", "number": 42, "kind": "pr_opened"},
        {"sequence": 102, "event_id": "evt-102", "number": 42, "kind": "pr_updated"},
    ]
    try:
        pr_client = PRServiceClient(PRServiceConnectionConfig(url=server.url), clock=lambda: float(now))
        dispatch = _MiniDispatchClient()
        cfg: dict[str, Any] = {
            "target": "project",
            "reviewer": "reviewer-bot",
            "task_label": "pr-review:project",
            "dispatch_repo": "gitea.example.test/owner/project",
            "subscription_ttl_seconds": 14400,
        }
        with pytest.raises(PRServiceUnavailableError, match="second_page_unavailable"):
            run_tick(dispatch, cfg, emitter_id="page-source", clock=lambda: float(now), pr_client=pr_client)

        # Renewal on the next tick MUST preserve & settle reg-1's page-1 evt-101!
        future = now + 14400
        server.now = future
        server.inventory["observed_at"] = future
        run_tick(dispatch, cfg, emitter_id="page-source", clock=lambda: float(future), pr_client=pr_client)
        ack_regs = [(req["registration_id"], req["event_id"]) for op, req in server.calls if op == "acknowledge"]
        assert ("reg-1", "evt-102") in ack_regs
        assert server.acknowledged_seq == 102
    finally:
        server.close()


def test_tilde_credential_command_preserves_expanded_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch.pr_service_client import load_connection_config

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    cfg = load_connection_config(
        url="https://pr.example.test",
        credential_command=["~/bin/fake-cred", "get"],
    )
    assert cfg.credential_command[0] == str(tmp_path / "bin" / "fake-cred")
    assert not cfg.credential_command[0].startswith("~")


def test_slow_streaming_http_response_stops_within_shared_deadline() -> None:
    now = int(time.time())
    server = _MiniPRMaster(now=now)
    server.slow_stream_capabilities = True
    try:
        client = PRServiceClient(
            PRServiceConnectionConfig(url=server.url, timeout_seconds=10.0),
            clock=lambda: float(now),
        )
        started = time.monotonic()
        with pytest.raises(PRServiceUnavailableError) as exc_info:
            client.capabilities("project", deadline=started + 0.25)
        elapsed = time.monotonic() - started
        assert exc_info.value.code in {"pr_service_deadline_exceeded", "pr_service_unreachable"}
        assert elapsed < 1.5
    finally:
        server.close()


def test_local_mcp_side_load_adapter_supports_pr_service_reviewer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("mcp")
    from agent_dispatch import mcp_http

    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path / "inst")
    monkeypatch.setattr("agent_dispatch.remote_dispatch.local_machine", lambda: "host-a")
    now = int(time.time())
    server = _MiniPRMaster(now=now)
    head_v1, base_sha = "1" * 40, "a" * 40
    server.actions = [
        {
            "pr": 42,
            "action": "initial_verdict",
            "reason": "author_create",
            "actor": "reviewer-bot",
            "actor_role": "reviewer",
            "candidate": {"head": head_v1, "base": base_sha},
            "cause": {"event_id": "evt-101", "since": now - 5},
            "observed_at": now,
            "expires_at": now + 600,
        }
    ]
    try:
        q = TaskQueue(tmp_path / "queue.sqlite3")
        reg = q.register_registration(
            RegistrationKind.EMITTER,
            {
                "id": "mcp-pr-source",
                "interval_seconds": 30,
                "source": "pr-service",
                "evaluator_ref": "mcp-pr-lifecycle",
                "pr_service_reviewer": {
                    "target": "project",
                    "reviewer": "reviewer-bot",
                    "task_label": "pr-review:project",
                    "dispatch_repo": "gitea.example.test/owner/project",
                    "url": server.url,
                },
            },
            machine="host-a",
            env="default",
        )

        # Invoke the real MCP dispatch_emitter_side_load tool over local TaskQueue!
        from agent_dispatch.events import EventBus

        app = mcp_http.build_coordinator_mcp(q, EventBus())
        tool = app._tool_manager._tools["dispatch_emitter_side_load"]
        out = tool.fn(registration_id=reg.id, change_ref="owner/project#42")
        assert "error" not in out
        assert len(out["created"]) == 1
        assert out["created"][0]["source"] == "pr-service"
        # Also verify steering an existing suspended task via the local MCP adapter!
        tid = out["created"][0]["id"]
        q.claim_outcome("w-1", [], repo="gitea.example.test/owner/project", task_id=tid)
        q.start(tid, "w-1")
        q.suspend(tid, "w-1", reason="awaiting-pr-update")
        server.actions[0]["action"] = "new_verdict"
        server.actions[0]["reason"] = "author_update"
        server.actions[0]["candidate"]["head"] = "2" * 40
        server.actions[0]["cause"]["event_id"] = "evt-102"
        out2 = tool.fn(registration_id=reg.id, change_ref="owner/project#42")
        assert "error" not in out2
        assert len(out2["steered"]) == 1

        # Verify steering_revision CAS & TaskError->409 normalization clears stale pending steers:
        # take prior steer, re-suspend, then race suspended->started between get() and submit_steer().
        q.take_steer(tid, "w-1")
        q.suspend(tid, "w-1", reason="awaiting-next-head")
        server.actions[0]["candidate"]["head"] = "3" * 40
        server.actions[0]["cause"]["event_id"] = "evt-103"
        orig_submit = q.submit_steer
        raced = {"done": False}

        def racing_submit_steer(task_id: str, **kwargs: Any) -> Any:
            assert kwargs.get("expected_revision") is not None
            if not raced["done"]:
                raced["done"] = True
                q.resume(task_id, "w-1")
            return orig_submit(task_id, **kwargs)

        monkeypatch.setattr(q, "submit_steer", racing_submit_steer)
        out_conflict = tool.fn(registration_id=reg.id, change_ref="owner/project#42")
        assert "error" in out_conflict
        # Next side-load rebuilds with fresh started status/revision instead of replaying stale request!
        out_recovered = tool.fn(registration_id=reg.id, change_ref="owner/project#42")
        assert "error" not in out_recovered
        assert len(out_recovered["steered"]) == 1
    finally:
        server.close()


def test_declaration_rejects_credential_command_and_master_config_execution_surface() -> None:
    from agent_dispatch.pr_reviewer_loops import synthesize_pr_service_reviewer_loop
    from agent_dispatch.registrar import RegistrarError

    base_decl: dict[str, Any] = {
        "name": "untrusted-loop",
        "repo": "gitea.example.test/owner/project",
        "task_label": "pr-review:project",
    }
    for forbidden in (
        {"credential_command": ["/bin/sh", "-c", "id"]},
        {"master_config": "/tmp/evil-master.json"},
        {"ca_file": "/tmp/evil-ca.pem"},
    ):
        with pytest.raises(RegistrarError, match="unknown key"):
            synthesize_pr_service_reviewer_loop(
                {**base_decl, "pr_service": {"target": "project", "reviewer": "reviewer-bot", **forbidden}}
            )
    with pytest.raises(RegistrarError, match="loopback"):
        synthesize_pr_service_reviewer_loop(
            {
                **base_decl,
                "pr_service": {
                    "target": "project",
                    "reviewer": "reviewer-bot",
                    "url": "https://remote.example.test",
                },
            }
        )


def test_lost_first_events_reply_is_detected_via_inspect_and_settled_across_renewal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    now = int(time.time())
    server = _MiniPRMaster(now=now)
    server.events_queue = [
        {"sequence": 101, "event_id": "evt-101", "number": 42, "kind": "pr_opened"}
    ]
    server.fail_first_events_reply_after_delivery = True
    try:
        pr_client = PRServiceClient(PRServiceConnectionConfig(url=server.url), clock=lambda: float(now))
        dispatch = _MiniDispatchClient()
        cfg: dict[str, Any] = {
            "target": "project",
            "reviewer": "reviewer-bot",
            "task_label": "pr-review:project",
            "dispatch_repo": "gitea.example.test/owner/project",
            "subscription_ttl_seconds": 14400,
        }
        # Tick 1: server delivers evt-101 remotely, but response is lost before client saves unacked_event_id.
        with pytest.raises(PRServiceUnavailableError, match="events_reply_lost_after_delivery"):
            run_tick(dispatch, cfg, emitter_id="lost-first-src", clock=lambda: float(now), pr_client=pr_client)

        # Tick 2 after TTL expiry: renewal MUST inspect reg-1, observe delivered > acknowledged,
        # drain + acknowledge evt-101, and only then cancel reg-1!
        future = now + 14400
        server.now = future
        server.inventory["observed_at"] = future
        run_tick(dispatch, cfg, emitter_id="lost-first-src", clock=lambda: float(future), pr_client=pr_client)
        ops = [(op, req.get("registration_id")) for op, req in server.calls]
        assert ("inspect", "reg-1") in ops
        ack_regs = [(req["registration_id"], req["event_id"]) for op, req in server.calls if op == "acknowledge"]
        assert ("reg-1", "evt-101") in ack_regs
        assert ops.index(("acknowledge", "reg-1")) < ops.index(("cancel", "reg-1"))
    finally:
        server.close()


def test_lost_second_page_reply_drains_and_acknowledges_page2_before_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    now = int(time.time())
    server = _MiniPRMaster(now=now)
    server.events_page_size = 1
    server.events_queue = [
        {"sequence": 101, "event_id": "evt-101", "number": 42, "kind": "pr_opened"},
        {"sequence": 102, "event_id": "evt-102", "number": 42, "kind": "pr_updated"},
    ]
    try:
        pr_client = PRServiceClient(PRServiceConnectionConfig(url=server.url), clock=lambda: float(now))
        orig_events = pr_client.events

        def events_lose_page2(target: str, **kwargs: Any) -> dict[str, Any]:
            if kwargs.get("after") == 101:
                server.fail_first_events_reply_after_delivery = True
            return orig_events(target, **kwargs)

        monkeypatch.setattr(pr_client, "events", events_lose_page2)
        dispatch = _MiniDispatchClient()
        cfg: dict[str, Any] = {
            "target": "project",
            "reviewer": "reviewer-bot",
            "task_label": "pr-review:project",
            "dispatch_repo": "gitea.example.test/owner/project",
            "subscription_ttl_seconds": 14400,
        }
        # Tick 1: page 1 saves evt-101; page 2 delivers evt-102 remotely then reply is lost!
        with pytest.raises(PRServiceUnavailableError, match="events_reply_lost_after_delivery"):
            run_tick(dispatch, cfg, emitter_id="lose-p2-src", clock=lambda: float(now), pr_client=pr_client)
        assert server.delivered_seq == 102

        # Restore normal events and renew: MUST drain reg-1 past evt-101 to evt-102,
        # acknowledge evt-102 (NOT just evt-101!), verify delivered<=acked, and cancel reg-1!
        monkeypatch.setattr(pr_client, "events", orig_events)
        future = now + 14400
        server.now = future
        server.inventory["observed_at"] = future
        run_tick(dispatch, cfg, emitter_id="lose-p2-src", clock=lambda: float(future), pr_client=pr_client)
        ack_regs = [(req["registration_id"], req["event_id"]) for op, req in server.calls if op == "acknowledge"]
        assert ("reg-1", "evt-102") in ack_regs
        assert server.acknowledged_seq == 102
    finally:
        server.close()


def test_emitter_tick_enforces_default_overall_deadline_on_trickling_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    now = int(time.time())
    server = _MiniPRMaster(now=now)
    server.slow_stream_capabilities = True
    try:
        pr_client = PRServiceClient(
            PRServiceConnectionConfig(url=server.url, timeout_seconds=0.5),
            clock=lambda: float(now),
        )
        dispatch = _MiniDispatchClient()
        cfg: dict[str, Any] = {
            "target": "project",
            "reviewer": "reviewer-bot",
            "task_label": "pr-review:project",
            "dispatch_repo": "gitea.example.test/owner/project",
            "timeout_seconds": 0.5,
        }
        started = time.monotonic()
        with pytest.raises(PRServiceUnavailableError) as exc_info:
            run_tick(dispatch, cfg, emitter_id="trickle-src", clock=lambda: float(now), pr_client=pr_client)
        elapsed = time.monotonic() - started
        assert exc_info.value.code in {"pr_service_deadline_exceeded", "pr_service_unreachable"}
        assert elapsed < 1.5
    finally:
        server.close()


def test_slow_trickling_response_headers_stop_within_shared_deadline() -> None:
    import socket

    # Raw TCP server that trickles response header bytes every 0.05s for 3+ seconds.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = sock.getsockname()[1]
    stop_flag = threading.Event()

    def serve_slow_headers() -> None:
        try:
            conn, _ = sock.accept()
            with conn:
                conn.settimeout(1.0)
                try:
                    conn.recv(4096)
                except OSError:
                    pass
                header_lines = [b"HTTP/1.1 200 OK\r\n"] + [
                    f"X-Pad-{i}: value\r\n".encode("ascii") for i in range(80)
                ]
                for line in header_lines:
                    if stop_flag.is_set():
                        return
                    try:
                        conn.sendall(line)
                    except OSError:
                        return
                    time.sleep(0.05)
        except OSError:
            pass

    t = threading.Thread(target=serve_slow_headers, daemon=True)
    t.start()
    try:
        client = PRServiceClient(
            PRServiceConnectionConfig(url=f"http://127.0.0.1:{port}", timeout_seconds=10.0),
        )
        started = time.monotonic()
        with pytest.raises(PRServiceUnavailableError) as exc_info:
            client.capabilities("project", deadline=started + 0.25)
        elapsed = time.monotonic() - started
        assert exc_info.value.code == "pr_service_deadline_exceeded"
        assert elapsed < 1.0
    finally:
        stop_flag.set()
        sock.close()
        t.join(timeout=2)


def test_apply_actions_preserves_partial_progress_across_ticks_on_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    now = int(time.time())
    server = _MiniPRMaster(now=now)
    server.events_queue = [
        {"sequence": 201, "event_id": "evt-batch-1", "number": 1, "kind": "pr_opened"},
    ]
    server.actions = [
        {
            "pr": n,
            "action": "initial_verdict",
            "reason": "author_create",
            "actor": "reviewer-bot",
            "actor_role": "reviewer",
            "candidate": {"head": f"{n:040x}", "base": "b" * 40},
            "cause": {"event_id": f"ev-{n}", "since": now - 5},
            "observed_at": now,
            "expires_at": now + 200_000,
        }
        for n in (1, 2, 3)
    ]
    try:
        mono = [100.0]
        pr_client = PRServiceClient(
            PRServiceConnectionConfig(url=server.url, timeout_seconds=10.0),
            clock=lambda: float(now),
            monotonic=lambda: mono[0],
        )

        class _ClockAdvancingDispatch(_MiniDispatchClient):
            def __init__(self) -> None:
                super().__init__()
                self.lookups: list[str] = []

            def lookup_dedup(self, dedup_key: str, *, repo: str | None) -> list[dict[str, Any]]:
                self.lookups.append(dedup_key)
                return super().lookup_dedup(dedup_key, repo=repo)

            def create(self, title: str, **fields: Any) -> dict[str, Any]:
                out = super().create(title, **fields)
                # Burn 0.6s per created task so tick 1 (budget 1.0s) finishes PR #1
                # and hits the deadline before PR #2.
                mono[0] += 0.6
                return out

        dispatch = _ClockAdvancingDispatch()
        cfg: dict[str, Any] = {
            "target": "project",
            "reviewer": "reviewer-bot",
            "task_label": "pr-review:project",
            "dispatch_repo": "gitea.example.test/owner/project",
            "timeout_seconds": 1.0,
        }
        # Tick 1: creates PR #1, then hits deadline before PR #2 (mono=100.6 -> +0.6 on #2).
        # Make tick 1 expire immediately after PR #1 by setting budget 0.5s.
        cfg["timeout_seconds"] = 0.5
        with pytest.raises(PRServiceUnavailableError) as exc_info:
            run_tick(
                dispatch, cfg, emitter_id="partial-src",
                clock=lambda: float(now), pr_client=pr_client,
            )
        assert exc_info.value.code == "pr_service_deadline_exceeded"
        assert len(dispatch.tasks) == 1
        # Event must NOT have been acknowledged before all actions completed!
        assert server.acknowledged_seq == 100

        # Tick 2 (plenty of budget): MUST skip PR #1 via saved reconcile_progress (no re-lookup)
        # and finish PR #2 and PR #3, then acknowledge evt-batch-1!
        dispatch.lookups.clear()
        cfg["timeout_seconds"] = 10.0
        res2 = run_tick(
            dispatch, cfg, emitter_id="partial-src",
            clock=lambda: float(now), pr_client=pr_client,
        )
        assert res2["reconciled"] is True
        assert len(dispatch.tasks) == 3
        assert len(dispatch.lookups) == 2
        assert server.acknowledged_seq == 201
    finally:
        server.close()


def test_real_dispatch_client_bounded_by_shared_deadline_in_tick_and_side_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from agent_dispatch.client import DispatchClient

    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    now = int(time.time())
    server = _MiniPRMaster(now=now)
    server.actions = [
        {
            "pr": 9,
            "action": "initial_verdict",
            "reason": "author_create",
            "actor": "reviewer-bot",
            "actor_role": "reviewer",
            "candidate": {"head": "9" * 40, "base": "b" * 40},
            "cause": {"event_id": "ev-9", "since": now - 5},
            "observed_at": now,
            "expires_at": now + 200_000,
        }
    ]
    release_slow = threading.Event()

    class _SlowCoordinatorHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            release_slow.wait(timeout=3.0)
            body = json.dumps({"exact_dedup_lookup": 1}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

    slow_coord = ThreadingHTTPServer(("127.0.0.1", 0), _SlowCoordinatorHandler)
    slow_thread = threading.Thread(target=slow_coord.serve_forever, daemon=True)
    slow_thread.start()
    coord_url = f"http://127.0.0.1:{slow_coord.server_port}"
    try:
        pr_client = PRServiceClient(
            PRServiceConnectionConfig(url=server.url, timeout_seconds=10.0),
            clock=lambda: float(now),
        )
        cfg: dict[str, Any] = {
            "target": "project",
            "reviewer": "reviewer-bot",
            "task_label": "pr-review:project",
            "dispatch_repo": "gitea.example.test/owner/project",
            "timeout_seconds": 0.5,
        }
        # DispatchClient has a 10s default timeout; shared deadline (0.5s) must clamp it!
        with DispatchClient(coord_url, timeout=10.0) as real_client:
            t0 = time.monotonic()
            with pytest.raises(PRServiceUnavailableError) as exc1:
                run_tick(
                    real_client, cfg, emitter_id="slow-coord-tick",
                    clock=lambda: float(now), pr_client=pr_client,
                )
            elapsed_tick = time.monotonic() - t0
            assert exc1.value.code == "pr_service_deadline_exceeded"
            assert elapsed_tick < 1.5

            t1 = time.monotonic()
            with pytest.raises(PRServiceUnavailableError) as exc2:
                run_side_load(
                    real_client, cfg, "owner/project#9",
                    emitter_id="slow-coord-side",
                    clock=lambda: float(now), pr_client=pr_client,
                )
            elapsed_side = time.monotonic() - t1
            assert exc2.value.code == "pr_service_deadline_exceeded"
            assert elapsed_side < 1.5
    finally:
        release_slow.set()
        slow_coord.shutdown()
        slow_coord.server_close()
        slow_thread.join(timeout=2)
        server.close()


def test_minimal_config_refuses_retargeted_repo_mismatch_against_dispatch_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    now = int(time.time())
    server = _MiniPRMaster(now=now)
    # Server retargets 'project' to a different repo on the same host!
    server.identity["repo"] = "owner/other-project"
    server.actions = [
        {
            "pr": 55,
            "action": "initial_verdict",
            "reason": "author_create",
            "actor": "reviewer-bot",
            "actor_role": "reviewer",
            "candidate": {"head": "5" * 40, "base": "b" * 40},
            "cause": {"event_id": "ev-55", "since": now - 5},
            "observed_at": now,
            "expires_at": now + 200_000,
        }
    ]
    try:
        pr_client = PRServiceClient(
            PRServiceConnectionConfig(url=server.url, timeout_seconds=5.0),
            clock=lambda: float(now),
        )
        dispatch = _MiniDispatchClient()
        # Minimal supported config: no expected_repo / endpoint / provider constraints!
        cfg: dict[str, Any] = {
            "target": "project",
            "reviewer": "reviewer-bot",
            "task_label": "pr-review:project",
            "dispatch_repo": "gitea.example.test/owner/project",
        }
        with pytest.raises(PRServiceUnavailableError) as exc_tick:
            run_tick(
                dispatch, cfg, emitter_id="retarget-src",
                clock=lambda: float(now), pr_client=pr_client,
            )
        assert exc_tick.value.code == "pr_service_identity_mismatch"
        assert dispatch.tasks == {}

        with pytest.raises(PRServiceUnavailableError) as exc_side:
            run_side_load(
                dispatch, cfg, "owner/other-project#55",
                emitter_id="retarget-src",
                clock=lambda: float(now), pr_client=pr_client,
            )
        assert exc_side.value.code == "pr_service_identity_mismatch"
        assert dispatch.tasks == {}
    finally:
        server.close()


def test_predecessor_draining_persists_prefix_progress_across_deadline_limited_ticks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    now = int(time.time())
    server = _MiniPRMaster(now=now)
    server.events_page_size = 1
    server.events_queue = [
        {"sequence": 101, "event_id": "evt-101", "number": 1, "kind": "pr_opened"},
        {"sequence": 102, "event_id": "evt-102", "number": 2, "kind": "pr_opened"},
        {"sequence": 103, "event_id": "evt-103", "number": 3, "kind": "pr_opened"},
    ]
    try:
        mono = [100.0]
        pr_client = PRServiceClient(
            PRServiceConnectionConfig(url=server.url, timeout_seconds=5.0),
            clock=lambda: float(now),
            monotonic=lambda: mono[0],
        )
        from agent_dispatch.producers.pr_service_subscription import (
            load_state,
            save_state,
            settle_unsettled_predecessors,
        )

        state_path = tmp_path / "pr-service-state.json"
        state: dict[str, Any] = {
            "version": 1,
            "steered": {},
            "pending_steers": {},
            "unsettled_predecessors": [{"registration_id": "reg-pred", "event_id": None}],
        }
        save_state(state_path, state)

        # Advance fake monotonic clock by 0.25s on events() and 0.25s on acknowledge() so a
        # 0.45s deadline allows 1 page + its prefix ack per tick, then expires before page 2!
        orig_events = pr_client.events
        orig_ack = pr_client.acknowledge
        seen_afters: list[int | None] = []

        def paced_events(target: str, **kwargs: Any) -> dict[str, Any]:
            out = orig_events(target, **kwargs)
            if kwargs.get("registration_id") == "reg-pred":
                seen_afters.append(kwargs.get("after"))
                mono[0] += 0.25
            return out

        def paced_ack(target: str, **kwargs: Any) -> dict[str, Any]:
            out = orig_ack(target, **kwargs)
            if kwargs.get("registration_id") == "reg-pred":
                mono[0] += 0.25
            return out

        monkeypatch.setattr(pr_client, "events", paced_events)
        monkeypatch.setattr(pr_client, "acknowledge", paced_ack)

        # Tick 1: deadline allows page 1 (evt-101) + ack(evt-101), then expires before page 2!
        settle_unsettled_predecessors(
            pr_client, "project", state, state_path, deadline=mono[0] + 0.45,
        )
        persisted_1 = load_state(state_path)
        assert server.acknowledged_seq == 101
        assert len(persisted_1["unsettled_predecessors"]) == 1
        assert persisted_1["unsettled_predecessors"][0]["after"] == 101
        assert persisted_1["unsettled_predecessors"][0]["acked_event_id"] == "evt-101"

        # Tick 2: resumes at after=101 -> drains evt-102 + ack(evt-102), expires before evt-103!
        settle_unsettled_predecessors(
            pr_client, "project", persisted_1, state_path, deadline=mono[0] + 0.45,
        )
        persisted_2 = load_state(state_path)
        assert server.acknowledged_seq == 102
        assert persisted_2["unsettled_predecessors"][0]["after"] == 102

        # Tick 3: resumes at after=102 -> drains evt-103, verifies delivered<=acked, cancels reg-pred!
        settle_unsettled_predecessors(
            pr_client, "project", persisted_2, state_path, deadline=mono[0] + 5.0,
        )
        persisted_3 = load_state(state_path)
        assert server.acknowledged_seq == 103
        assert persisted_3["unsettled_predecessors"] == []
        assert seen_afters == [None, 101, 102]
        assert ("cancel", {"registration_id": "reg-pred"}) in server.calls
    finally:
        server.close()


def test_real_dispatch_client_enforces_absolute_deadline_on_trickled_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket

    from agent_dispatch.client import DispatchClient

    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    now = int(time.time())
    server = _MiniPRMaster(now=now)
    server.actions = [
        {
            "pr": 14,
            "action": "initial_verdict",
            "reason": "author_create",
            "actor": "reviewer-bot",
            "actor_role": "reviewer",
            "candidate": {"head": "e" * 40, "base": "b" * 40},
            "cause": {"event_id": "ev-14", "since": now - 5},
            "observed_at": now,
            "expires_at": now + 200_000,
        }
    ]
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(4)
    port = sock.getsockname()[1]
    stop_flag = threading.Event()

    def serve_trickled_headers() -> None:
        while not stop_flag.is_set():
            sock.settimeout(0.2)
            try:
                conn, _ = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(1.0)
                try:
                    conn.recv(4096)
                except OSError:
                    pass
                header_lines = [b"HTTP/1.1 200 OK\r\n"] + [
                    f"X-Trickle-{i}: val\r\n".encode("ascii") for i in range(80)
                ]
                for line in header_lines:
                    if stop_flag.is_set():
                        return
                    try:
                        conn.sendall(line)
                    except OSError:
                        break
                    time.sleep(0.05)

    t = threading.Thread(target=serve_trickled_headers, daemon=True)
    t.start()
    try:
        pr_client = PRServiceClient(
            PRServiceConnectionConfig(url=server.url, timeout_seconds=10.0),
            clock=lambda: float(now),
        )
        cfg: dict[str, Any] = {
            "target": "project",
            "reviewer": "reviewer-bot",
            "task_label": "pr-review:project",
            "dispatch_repo": "gitea.example.test/owner/project",
            "timeout_seconds": 0.5,
        }
        with DispatchClient(f"http://127.0.0.1:{port}", timeout=10.0) as real_client:
            started = time.monotonic()
            with pytest.raises(PRServiceUnavailableError) as exc_info:
                run_tick(
                    real_client, cfg, emitter_id="trickle-hdr-coord",
                    clock=lambda: float(now), pr_client=pr_client,
                )
            elapsed = time.monotonic() - started
            assert exc_info.value.code == "pr_service_deadline_exceeded"
            assert elapsed < 1.5
    finally:
        stop_flag.set()
        sock.close()
        t.join(timeout=2)
        server.close()


def test_active_subscription_backlog_recovers_across_deadline_limited_ticks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    now = int(time.time())
    server = _MiniPRMaster(now=now)
    server.events_page_size = 1
    server.events_queue = [
        {"sequence": 101, "event_id": "evt-101", "number": 1, "kind": "pr_opened"},
        {"sequence": 102, "event_id": "evt-102", "number": 2, "kind": "pr_opened"},
        {"sequence": 103, "event_id": "evt-103", "number": 3, "kind": "pr_opened"},
    ]
    server.actions = [
        {
            "pr": 1,
            "action": "initial_verdict",
            "reason": "author_create",
            "actor": "reviewer-bot",
            "actor_role": "reviewer",
            "candidate": {"head": "1" * 40, "base": "b" * 40},
            "cause": {"event_id": "evt-103", "since": now - 5},
            "observed_at": now,
            "expires_at": now + 200_000,
        }
    ]
    try:
        mono = [100.0]
        pr_client = PRServiceClient(
            PRServiceConnectionConfig(url=server.url, timeout_seconds=5.0),
            clock=lambda: float(now),
            monotonic=lambda: mono[0],
        )
        dispatch = _MiniDispatchClient()
        # Same fixed 0.5s tick budget across every tick (never increased!).
        cfg: dict[str, Any] = {
            "target": "project",
            "reviewer": "reviewer-bot",
            "task_label": "pr-review:project",
            "dispatch_repo": "gitea.example.test/owner/project",
            "timeout_seconds": 0.5,
        }
        # First exhaust deadline AFTER page 1 on tick 1 (0.2s -> page 1 ok, 0.6s -> page 2 times out!),
        # then verify subsequent ticks with the exact same 0.5s budget resume from saved events_cursor
        # without rereading evt-101, reconcile, and acknowledge all the way through evt-103!
        orig_events = pr_client.events
        call_num = [0]

        def paced_events(target: str, **kwargs: Any) -> dict[str, Any]:
            call_num[0] += 1
            if call_num[0] == 2:
                # Exhaust the 0.5s deadline right inside page 2's svc.events() call!
                mono[0] += 0.4
                return orig_events(target, **kwargs)
            out = orig_events(target, **kwargs)
            if call_num[0] == 1:
                # Leave 0.3s (> half of 0.5s) after page 1 so tick 1 attempts page 2.
                mono[0] += 0.2
            else:
                # Subsequent ticks burn 0.3s per page (> half of 0.5s), triggering bounded-prefix
                # reconcile & acknowledge while keeping total work inside the 0.5s budget.
                mono[0] += 0.3
            return out

        monkeypatch.setattr(pr_client, "events", paced_events)

        # Tick 1: subscribes, fetches page 1 (evt-101), then exhausts deadline during page 2!
        with pytest.raises(PRServiceUnavailableError) as exc1:
            run_tick(
                dispatch, cfg, emitter_id="active-backlog-src",
                clock=lambda: float(now), pr_client=pr_client,
            )
        assert exc1.value.code == "pr_service_deadline_exceeded"
        assert server.acknowledged_seq == 100

        # Tick 2 (same 0.5s budget!): resumes from after=101 -> drains evt-102, reconciles & acks evt-102!
        res2 = run_tick(
            dispatch, cfg, emitter_id="active-backlog-src",
            clock=lambda: float(now), pr_client=pr_client,
        )
        assert res2["reconciled"] is True
        assert server.acknowledged_seq == 102
        assert len(dispatch.tasks) == 1

        # Tick 3 (same 0.5s budget!): resumes from after=102 -> drains evt-103, reconciles & acks evt-103!
        res3 = run_tick(
            dispatch, cfg, emitter_id="active-backlog-src",
            clock=lambda: float(now), pr_client=pr_client,
        )
        assert res3["reconciled"] is True
        assert server.acknowledged_seq == 103
        # Verify the server never had to re-serve page 1 (after=None only appeared once)!
        event_afters = [req.get("after") for op, req in server.calls if op == "events"]
        assert event_afters == [None, 101, 102]
    finally:
        server.close()


def test_next_actions_pagination_resumes_from_persisted_cursor_at_fixed_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    now = int(time.time())
    server = _MiniPRMaster(now=now)
    server.actions_page_size = 1
    server.events_queue = [
        {"sequence": 101, "event_id": "evt-101", "number": 10, "kind": "pr_opened"},
    ]
    server.actions = [
        {
            "pr": n,
            "action": "initial_verdict",
            "reason": "author_create",
            "actor": "reviewer-bot",
            "actor_role": "reviewer",
            "candidate": {"head": f"{n:040x}", "base": "b" * 40},
            "cause": {"event_id": "evt-101", "since": now - 5},
            "observed_at": now,
            "expires_at": now + 200_000,
        }
        for n in (10, 20)
    ]
    try:
        mono = [100.0]
        pr_client = PRServiceClient(
            PRServiceConnectionConfig(url=server.url, timeout_seconds=5.0),
            clock=lambda: float(now),
            monotonic=lambda: mono[0],
        )
        dispatch = _MiniDispatchClient()
        # Two 300ms action pages inside a fixed 0.5s tick budget (never increased!).
        cfg: dict[str, Any] = {
            "target": "project",
            "reviewer": "reviewer-bot",
            "task_label": "pr-review:project",
            "dispatch_repo": "gitea.example.test/owner/project",
            "timeout_seconds": 0.5,
        }
        orig_next_actions = pr_client.next_actions

        def paced_next_actions(target: str, **kwargs: Any) -> dict[str, Any]:
            # Each page consumes 0.3s so page 1 succeeds (0.3s <= 0.5s) and page 2
            # exceeds the 0.5s budget (0.6s > 0.5s) on tick 1!
            mono[0] += 0.3
            return orig_next_actions(target, **kwargs)

        monkeypatch.setattr(pr_client, "next_actions", paced_next_actions)

        # Tick 1: fetches + applies page 1 (PR #10), persists actions_cursor(after=10),
        # then hits deadline on page 2!
        with pytest.raises(PRServiceUnavailableError) as exc1:
            run_tick(
                dispatch, cfg, emitter_id="action-pages-src",
                clock=lambda: float(now), pr_client=pr_client,
            )
        assert exc1.value.code == "pr_service_deadline_exceeded"
        assert len(dispatch.tasks) == 1
        assert server.acknowledged_seq == 100

        # Tick 2 (same 0.5s budget!): resumes directly at after=10 -> fetches + applies PR #20
        # and acknowledges evt-101 without ever re-fetching after=None!
        res2 = run_tick(
            dispatch, cfg, emitter_id="action-pages-src",
            clock=lambda: float(now), pr_client=pr_client,
        )
        assert res2["reconciled"] is True
        assert len(dispatch.tasks) == 2
        assert server.acknowledged_seq == 101
        action_afters = [req.get("after") for op, req in server.calls if op == "next-actions"]
        assert action_afters == [None, 10]
    finally:
        server.close()


def test_predecessor_cancel_failure_preserves_tracking_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch.producers.pr_service_subscription import (
        load_state,
        retire_or_park_predecessor,
        save_state,
        settle_unsettled_predecessors,
    )

    now = int(time.time())
    server = _MiniPRMaster(now=now)
    try:
        pr_client = PRServiceClient(
            PRServiceConnectionConfig(url=server.url, timeout_seconds=5.0),
            clock=lambda: float(now),
        )
        orig_cancel = pr_client.cancel
        fail_remaining = [2]

        def flaky_cancel(target: str, **kwargs: Any) -> dict[str, Any]:
            if fail_remaining[0] > 0:
                fail_remaining[0] -= 1
                raise PRServiceUnavailableError("cancel_reply_lost")
            return orig_cancel(target, **kwargs)

        monkeypatch.setattr(pr_client, "cancel", flaky_cancel)

        state_path = tmp_path / "cancel-retry-state.json"
        state: dict[str, Any] = {
            "version": 1,
            "registration_id": "reg-old",
            "steered": {},
            "pending_steers": {},
            "unsettled_predecessors": [],
        }
        save_state(state_path, state)

        # Renewal retirement fails on cancel() -> must park reg-old instead of dropping it!
        retire_or_park_predecessor(pr_client, "project", state, state_path)
        st1 = load_state(state_path)
        assert [p["registration_id"] for p in st1["unsettled_predecessors"]] == ["reg-old"]

        # First settlement attempt also fails on cancel() -> must keep reg-old in remaining!
        settle_unsettled_predecessors(pr_client, "project", st1, state_path)
        st2 = load_state(state_path)
        assert [p["registration_id"] for p in st2["unsettled_predecessors"]] == ["reg-old"]

        # Next settlement attempt succeeds on cancel() -> reg-old is cancelled and cleared!
        settle_unsettled_predecessors(pr_client, "project", st2, state_path)
        st3 = load_state(state_path)
        assert st3["unsettled_predecessors"] == []
        assert ("cancel", {"registration_id": "reg-old"}) in server.calls
    finally:
        server.close()


def test_subscribe_durable_clears_predecessor_events_cursor_before_saving(
    tmp_path: Path,
) -> None:
    """Rotating to a new registration_id must clear predecessor events_cursor before save_state()."""
    from agent_dispatch.producers.pr_service_subscription import (
        load_state,
        save_state,
        subscribe_durable,
    )

    now = int(time.time())
    server = _MiniPRMaster(now=now)
    server.acknowledged_seq = 12805
    server.delivered_seq = 13092
    try:
        pr_client = PRServiceClient(
            PRServiceConnectionConfig(url=server.url, timeout_seconds=5.0),
            clock=lambda: float(now),
        )
        state_path = tmp_path / "rot-state.json"
        state: dict[str, Any] = {
            "version": 1,
            "registration_id": "reg-prev",
            "cursor": 12805,
            "events_cursor": 13092,
            "unacked_event_id": "evt-prev",
            "expires_at": now - 10,
            "steered": {},
            "pending_steers": {},
            "unsettled_predecessors": [],
        }
        save_state(state_path, state)

        reg_id, _exp, _cursor, _gap = subscribe_durable(
            pr_client,
            "project",
            emitter_id="rot-src",
            ttl=14400,
            after=12805,
            now=now,
            state=state,
            state_path=state_path,
        )
        assert reg_id == "reg-1"
        persisted = load_state(state_path)
        assert persisted["registration_id"] == "reg-1"
        assert "events_cursor" not in persisted
        assert "unacked_event_id" not in persisted
        # Predecessor must still have been parked with its original unacked event_id.
        assert persisted["unsettled_predecessors"] == [
            {"event_id": "evt-prev", "registration_id": "reg-prev"}
        ]
    finally:
        server.close()


def test_run_tick_self_heals_stale_events_cursor_http_400_and_fails_closed_on_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A persisted stale events_cursor > server delivered causes HTTP 400 invalid_repository_request;
    run_tick() must clear it and retry once with after=None, while still failing closed if after=None returns 400."""
    from agent_dispatch.pr_service_client import PRServiceHttpError
    from agent_dispatch.producers.pr_service_subscription import load_state, save_state

    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    now = int(time.time())
    server = _MiniPRMaster(now=now)
    server.acknowledged_seq = 12805
    server.delivered_seq = 12805
    server.events_queue = [
        {"sequence": 12810, "event_id": "evt-12810", "number": 42, "kind": "pr_opened"},
    ]
    try:
        pr_client = PRServiceClient(
            PRServiceConnectionConfig(url=server.url, timeout_seconds=5.0),
            clock=lambda: float(now),
        )
        orig_events = pr_client.events

        def bounded_events(target: str, **kwargs: Any) -> dict[str, Any]:
            after = kwargs.get("after")
            if after is not None and not (server.acknowledged_seq <= int(after) <= server.delivered_seq):
                raise PRServiceHttpError(400, "invalid_repository_request")
            return orig_events(target, **kwargs)

        monkeypatch.setattr(pr_client, "events", bounded_events)

        # Pre-seed an emitter state file matching a rotated registration with stale predecessor events_cursor=13092.
        from agent_dispatch.producers import emitter as emitter_mod

        emitter_id = "stale-cursor-src"
        with emitter_mod.locked_receipts_path(emitter_id, name="pr-service-state.json") as state_path:
            save_state(
                state_path,
                {
                    "version": 1,
                    "registration_id": "reg-active",
                    "request_id": "dispatch:stale-cursor-src:abc",
                    "cursor": 12805,
                    "events_cursor": 13092,
                    "expires_at": now + 86400,
                    "last_baseline_at": now,
                    "steered": {},
                    "pending_steers": {},
                    "unsettled_predecessors": [],
                },
            )

        dispatch = _MiniDispatchClient()
        cfg: dict[str, Any] = {
            "target": "project",
            "reviewer": "reviewer-bot",
            "task_label": "pr-review:project",
            "dispatch_repo": "gitea.example.test/owner/project",
            "subscription_ttl_seconds": 14400,
        }
        out = run_tick(dispatch, cfg, emitter_id=emitter_id, clock=lambda: float(now), pr_client=pr_client)
        assert out["events_received"] == 1
        assert out["reconciled"] is True
        assert server.acknowledged_seq == 12810
        with emitter_mod.locked_receipts_path(emitter_id, name="pr-service-state.json") as state_path:
            after_state = load_state(state_path)
        assert after_state["cursor"] == 12810
        assert "events_cursor" not in after_state

        # Verify fail-closed: if after=None itself returns HTTP 400 invalid_repository_request, raise immediately.
        calls = {"n": 0}

        def always_400_events(target: str, **kwargs: Any) -> dict[str, Any]:
            calls["n"] += 1
            raise PRServiceHttpError(400, "invalid_repository_request")

        monkeypatch.setattr(pr_client, "events", always_400_events)
        with pytest.raises(PRServiceHttpError, match="invalid_repository_request"):
            run_tick(dispatch, cfg, emitter_id=emitter_id, clock=lambda: float(now), pr_client=pr_client)
        assert calls["n"] == 1
    finally:
        server.close()


def test_settle_unsettled_predecessors_resets_out_of_range_after_on_http_400(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Predecessor settlement must reset an out-of-range persisted cursor to None on HTTP 400 and settle."""
    from agent_dispatch.pr_service_client import PRServiceHttpError
    from agent_dispatch.producers.pr_service_subscription import (
        load_state,
        save_state,
        settle_unsettled_predecessors,
    )

    now = int(time.time())
    server = _MiniPRMaster(now=now)
    server.acknowledged_seq = 100
    server.delivered_seq = 101
    server.events_queue = [
        {"sequence": 101, "event_id": "evt-101", "number": 42, "kind": "pr_opened"},
    ]
    try:
        pr_client = PRServiceClient(
            PRServiceConnectionConfig(url=server.url, timeout_seconds=5.0),
            clock=lambda: float(now),
        )
        orig_events = pr_client.events

        def bounded_events(target: str, **kwargs: Any) -> dict[str, Any]:
            after = kwargs.get("after")
            if after is not None and not (server.acknowledged_seq <= int(after) <= server.delivered_seq):
                raise PRServiceHttpError(400, "invalid_repository_request")
            return orig_events(target, **kwargs)

        monkeypatch.setattr(pr_client, "events", bounded_events)

        state_path = tmp_path / "pred-400-state.json"
        state: dict[str, Any] = {
            "version": 1,
            "registration_id": "reg-new",
            "steered": {},
            "pending_steers": {},
            "unsettled_predecessors": [
                {"registration_id": "reg-old", "event_id": None, "after": 99999},
            ],
        }
        save_state(state_path, state)

        # Pass 1 hits HTTP 400 on after=99999 and resets after to None.
        settle_unsettled_predecessors(pr_client, "project", state, state_path)
        st1 = load_state(state_path)
        assert st1["unsettled_predecessors"] == [{"event_id": None, "registration_id": "reg-old"}]

        # Pass 2 drains from server acknowledged cursor, acknowledges evt-101, and cancels reg-old.
        settle_unsettled_predecessors(pr_client, "project", st1, state_path)
        st2 = load_state(state_path)
        assert st2["unsettled_predecessors"] == []
        assert server.acknowledged_seq == 101
        assert ("cancel", {"registration_id": "reg-old"}) in server.calls
    finally:
        server.close()


def test_subscribe_history_gap_updates_persisted_cursor_when_events_page_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When subscribe hits repository_history_gap and re-subscribes with after=None, run_tick() must
    persist the replacement subscription cursor even when the first events page is empty."""
    from agent_dispatch.pr_service_client import PRServiceHttpError
    from agent_dispatch.producers import emitter as emitter_mod
    from agent_dispatch.producers.pr_service_subscription import load_state, save_state

    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    now = int(time.time())
    server = _MiniPRMaster(now=now)
    server.acknowledged_seq = 500
    server.delivered_seq = 500
    server.events_queue = []
    try:
        pr_client = PRServiceClient(
            PRServiceConnectionConfig(url=server.url, timeout_seconds=5.0),
            clock=lambda: float(now),
        )
        orig_subscribe = pr_client.subscribe

        def gap_on_old_cursor(target: str, **kwargs: Any) -> dict[str, Any]:
            if kwargs.get("after") == 100:
                raise PRServiceHttpError(410, "repository_history_gap")
            return orig_subscribe(target, **kwargs)

        monkeypatch.setattr(pr_client, "subscribe", gap_on_old_cursor)

        emitter_id = "gap-empty-src"
        with emitter_mod.locked_receipts_path(emitter_id, name="pr-service-state.json") as state_path:
            save_state(
                state_path,
                {
                    "version": 1,
                    "registration_id": "reg-expired",
                    "cursor": 100,
                    "events_cursor": 105,
                    "expires_at": now - 60,
                    "last_baseline_at": now,
                    "steered": {},
                    "pending_steers": {},
                    "unsettled_predecessors": [],
                },
            )

        dispatch = _MiniDispatchClient()
        cfg: dict[str, Any] = {
            "target": "project",
            "reviewer": "reviewer-bot",
            "task_label": "pr-review:project",
            "dispatch_repo": "gitea.example.test/owner/project",
            "subscription_ttl_seconds": 14400,
        }
        out = run_tick(dispatch, cfg, emitter_id=emitter_id, clock=lambda: float(now), pr_client=pr_client)
        assert out["events_received"] == 0
        with emitter_mod.locked_receipts_path(emitter_id, name="pr-service-state.json") as state_path:
            after_state = load_state(state_path)
        assert after_state["cursor"] == 500
        assert "events_cursor" not in after_state

        # Also verify lost reply on the replacement after=None subscribe: the next tick reuses
        # pending_subscribe (with gap_reset preserved) and still persists replacement cursor 500.
        emitter_lost = "gap-empty-lost-reply-src"
        with emitter_mod.locked_receipts_path(emitter_lost, name="pr-service-state.json") as state_path:
            save_state(
                state_path,
                {
                    "version": 1,
                    "registration_id": "reg-expired-2",
                    "cursor": 100,
                    "expires_at": now - 60,
                    "last_baseline_at": now,
                    "steered": {},
                    "pending_steers": {},
                    "unsettled_predecessors": [],
                },
            )
        dropped_reset_reply = {"done": False}

        def gap_then_drop_reset_reply(target: str, **kwargs: Any) -> dict[str, Any]:
            if kwargs.get("after") == 100:
                raise PRServiceHttpError(410, "repository_history_gap")
            if not dropped_reset_reply["done"]:
                dropped_reset_reply["done"] = True
                raise PRServiceUnavailableError("subscribe_reset_reply_lost")
            return orig_subscribe(target, **kwargs)

        monkeypatch.setattr(pr_client, "subscribe", gap_then_drop_reset_reply)
        with pytest.raises(PRServiceUnavailableError, match="subscribe_reset_reply_lost"):
            run_tick(dispatch, cfg, emitter_id=emitter_lost, clock=lambda: float(now), pr_client=pr_client)
        out2 = run_tick(dispatch, cfg, emitter_id=emitter_lost, clock=lambda: float(now), pr_client=pr_client)
        assert out2["events_received"] == 0
        with emitter_mod.locked_receipts_path(emitter_lost, name="pr-service-state.json") as state_path:
            after_lost = load_state(state_path)
        assert after_lost["cursor"] == 500
        assert "pending_subscribe" not in after_lost
    finally:
        server.close()


def test_run_tick_http_400_retry_bound_and_second_page_preserves_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 400 recovery must stop after two calls when the after=None retry also fails, and a
    second-page HTTP 400 must fail closed while preserving the page-1 checkpoint without replaying."""
    from agent_dispatch.pr_service_client import PRServiceHttpError
    from agent_dispatch.producers import emitter as emitter_mod
    from agent_dispatch.producers.pr_service_subscription import load_state, save_state

    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    now = int(time.time())
    server = _MiniPRMaster(now=now)
    server.acknowledged_seq = 100
    server.delivered_seq = 100
    server.events_page_size = 1
    server.events_queue = [
        {"sequence": 101, "event_id": "evt-101", "number": 42, "kind": "pr_opened"},
        {"sequence": 102, "event_id": "evt-102", "number": 42, "kind": "pr_updated"},
    ]
    try:
        pr_client = PRServiceClient(
            PRServiceConnectionConfig(url=server.url, timeout_seconds=5.0),
            clock=lambda: float(now),
        )
        dispatch = _MiniDispatchClient()
        cfg: dict[str, Any] = {
            "target": "project",
            "reviewer": "reviewer-bot",
            "task_label": "pr-review:project",
            "dispatch_repo": "gitea.example.test/owner/project",
            "subscription_ttl_seconds": 14400,
        }

        # 1. Both persisted events_cursor and the after=None retry return HTTP 400 -> stops after exactly 2 calls.
        emitter_retry = "retry-bound-src"
        with emitter_mod.locked_receipts_path(emitter_retry, name="pr-service-state.json") as state_path:
            save_state(
                state_path,
                {
                    "version": 1,
                    "registration_id": "reg-active",
                    "cursor": 100,
                    "events_cursor": 999,
                    "expires_at": now + 86400,
                    "last_baseline_at": now,
                    "steered": {},
                    "pending_steers": {},
                    "unsettled_predecessors": [],
                },
            )
        seen_afters: list[int | None] = []

        def always_400(target: str, **kwargs: Any) -> dict[str, Any]:
            seen_afters.append(kwargs.get("after"))
            raise PRServiceHttpError(400, "invalid_repository_request")

        orig_events = pr_client.events
        monkeypatch.setattr(pr_client, "events", always_400)
        with pytest.raises(PRServiceHttpError, match="invalid_repository_request"):
            run_tick(dispatch, cfg, emitter_id=emitter_retry, clock=lambda: float(now), pr_client=pr_client)
        assert seen_afters == [999, None]
        with emitter_mod.locked_receipts_path(emitter_retry, name="pr-service-state.json") as state_path:
            st_retry = load_state(state_path)
        assert "events_cursor" not in st_retry

        # 2. Page 1 succeeds (checkpoints events_cursor=101, unacked_event_id=evt-101), page 2 raises HTTP 400 ->
        #    MUST fail closed immediately without retrying from after=None, preserving checkpoint 101!
        emitter_p2 = "second-page-400-src"
        with emitter_mod.locked_receipts_path(emitter_p2, name="pr-service-state.json") as state_path:
            save_state(
                state_path,
                {
                    "version": 1,
                    "registration_id": "reg-p2",
                    "cursor": 100,
                    "expires_at": now + 86400,
                    "last_baseline_at": now,
                    "steered": {},
                    "pending_steers": {},
                    "unsettled_predecessors": [],
                },
            )
        p2_afters: list[int | None] = []

        def fail_page_2(target: str, **kwargs: Any) -> dict[str, Any]:
            after = kwargs.get("after")
            p2_afters.append(after)
            if after == 101:
                raise PRServiceHttpError(400, "invalid_repository_request")
            return orig_events(target, **kwargs)

        monkeypatch.setattr(pr_client, "events", fail_page_2)
        with pytest.raises(PRServiceHttpError, match="invalid_repository_request"):
            run_tick(dispatch, cfg, emitter_id=emitter_p2, clock=lambda: float(now), pr_client=pr_client)
        assert p2_afters == [None, 101]
        with emitter_mod.locked_receipts_path(emitter_p2, name="pr-service-state.json") as state_path:
            st_p2 = load_state(state_path)
        assert st_p2["events_cursor"] == 101
        assert st_p2["unacked_event_id"] == "evt-101"
    finally:
        server.close()



