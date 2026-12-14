"""Tests for decoupled PR-service reviewer emitter, evaluator, and global:pr-reviewer core."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from agent_dispatch.pr_service_client import (
    MASTER_CONFIG_SCHEMA,
    REPOSITORY_PROTOCOL,
    REVIEWER_ACTIONS_PROTOCOL,
    PRServiceClient,
    PRServiceConnectionConfig,
    PRServiceUnavailableError,
    load_connection_config,
)
from agent_dispatch.producers import emitter as emitter_mod
from agent_dispatch.producers.evaluator import (
    Abandon,
    Confirm,
    NoOp,
    Reject,
    load_evaluator,
)
from agent_dispatch.producers.pr_service_reviewer import (
    run_side_load,
    run_tick,
)
from agent_dispatch.producers.pr_service_reviewer_evaluator import (
    PRServiceReviewerEvaluator,
    check_retained_tasks,
)
from agent_dispatch.queue import TaskQueue
from agent_dispatch.registrar import RegistrarError
from agent_dispatch.registrar_discovery import read_declaration_file_set
from agent_dispatch.registrar_recipes import GLOBAL_RECIPES
from agent_dispatch.registrations import RegistrationKind, validate_registration
from agent_dispatch.relevance_evaluation import RelevanceJudgment
from agent_dispatch.supervisor_registration import build_command


class _FakePRMaster:
    """In-process HTTP server speaking ``agent-pull-requests.repository-cache/v1``."""

    def __init__(
        self,
        *,
        now: int,
        advertise_subscriptions: bool = True,
        expected_token: str | None = None,
    ) -> None:
        self.now = now
        self.advertise_subscriptions = advertise_subscriptions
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
        self.audit_prs: dict[int, dict[str, Any]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.auth_headers_seen: list[str] = []
        self.fail_events_once_with: tuple[int, str] | None = None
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
                    doc: dict[str, Any] = {
                        "protocol": REPOSITORY_PROTOCOL,
                        "namespace": owner.identity["namespace"],
                        "repository_key": owner.repo_key,
                        "target": "project",
                        "identity": owner.identity,
                    }
                    if owner.advertise_subscriptions:
                        doc["subscriptions"] = {
                            "protocol": REPOSITORY_PROTOCOL,
                            "operations": [
                                "acknowledge",
                                "cancel",
                                "events",
                                "inspect",
                                "inspect-request",
                                "subscribe",
                            ],
                        }
                    self._send(200, doc)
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
                            "acknowledged": 100,
                            "delivered": 100,
                            "cancelled": False,
                        },
                        "baseline": {"cursor": 100, "pulls": [], "more": False},
                    }
                elif op == "events":
                    assert 1 <= int(req.get("limit", 16)) <= 16
                    if owner.fail_events_once_with is not None:
                        code, err = owner.fail_events_once_with
                        owner.fail_events_once_with = None
                        self._send(code, {"error": err})
                        return
                    after = req.get("after")
                    evs = [
                        e for e in owner.events_queue
                        if after is None or int(e["sequence"]) > int(after)
                    ]
                    res = {"status": "active", "registration_id": req["registration_id"], "events": evs, "more": False}
                elif op == "acknowledge":
                    res = {"status": "acknowledged", "event_id": req["event_id"]}
                elif op == "next-actions":
                    res = {
                        "protocol": REVIEWER_ACTIONS_PROTOCOL,
                        "identity": owner.identity,
                        "reviewer": req["reviewer"],
                        "inventory": dict(owner.inventory),
                        "cursor": "c" * 64,
                        "next_actions": list(owner.actions),
                        "unavailable": [],
                        "more": False,
                        "next_after": None,
                    }
                elif op == "audit":
                    num = int(req["number"])
                    res = {
                        "protocol": "agent-pull-requests.repository-audit/v1",
                        "identity": owner.identity,
                        "inventory": dict(owner.inventory),
                        "pull": owner.audit_prs.get(num),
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


class _FakeDispatchClient:
    """In-memory DispatchClient double verifying emitter-owned create & steer."""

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

    def acquire_schedule_lease(
        self, scope: str, holder: str, **_kwargs: Any,
    ) -> dict[str, Any]:
        return {"granted": True, "lease": {"scope": scope, "holder": holder}}


def test_global_pr_reviewer_recipe_expands_gitea_charter_declaration(
    tmp_path: Path,
) -> None:
    assert "pr-reviewer" in GLOBAL_RECIPES
    yaml_file = tmp_path / "gitea-reviewer.yaml"
    yaml_file.write_text(
        "\n".join(
            [
                "extends: global:pr-reviewer",
                "name: example-gitea-reviewer",
                "repo: gitea.example.test/owner/project",
                "task_label: pr-review:project",
                "pr_service:",
                "  target: project",
                "  reviewer: reviewer-bot",
                "  provider: gitea",
                "  endpoint: https://gitea.example.test",
                "  expected_repo: owner/project",
                "  account: reviewer-bot",
                "  max_age_seconds: 1800",
                "  interval_seconds: 30",
                "  steer_retained: true",
                "pool:",
                "  body:",
                "    type: headless",
                "    agent: custom-dispatch-reviewer",
                "    charter: example-review-plugin:custom-dispatch-reviewer",
                "  concurrency: 2",
            ]
        ),
        encoding="utf-8",
    )

    decls = read_declaration_file_set(yaml_file)
    by_kind = {d.kind: d for d in decls}
    assert set(by_kind) == {
        RegistrationKind.EMITTER,
        RegistrationKind.EVALUATOR,
        RegistrationKind.SUPERVISED_LANE,
    }

    em = by_kind[RegistrationKind.EMITTER]
    ev = by_kind[RegistrationKind.EVALUATOR]
    lane = by_kind[RegistrationKind.SUPERVISED_LANE]
    em_spec: dict[str, Any] = dict(em.spec)
    ev_spec: dict[str, Any] = dict(ev.spec)

    # Built-in emitter + built-in evaluator — zero CLI shelling-out to agent-pull-requests!
    assert "command" not in em_spec
    assert em_spec["source"] == "pr-service"
    assert em_spec["evaluator_ref"] == "example-gitea-reviewer-lifecycle"
    assert ev_spec["evaluator_ref"] == em_spec["evaluator_ref"]
    assert em_spec["pr_service_reviewer"]["target"] == "project"
    assert em_spec["pr_service_reviewer"]["reviewer"] == "reviewer-bot"
    assert em_spec["relevance"]["builtin"] == "pr_service_reviewer"
    assert "pr_service_reviewer" in ev_spec["evaluator_spec"]
    assert lane.body.agent == "custom-dispatch-reviewer"
    assert lane.body.charter == "example-review-plugin:custom-dispatch-reviewer"
    assert lane.concurrency == 2

    # Validated cleanly by supervisor registration + unit command builder.
    validate_registration(RegistrationKind.EMITTER, em_spec)
    validate_registration(RegistrationKind.EVALUATOR, ev_spec)
    cmd = build_command(
        {"id": "declared:local:example-gitea-reviewer-source", "kind": "emitter", "spec": em_spec},
        target_args=(),
        materialize=lambda _k, _s: str(tmp_path / "em.json"),
    )
    assert "emitter" in cmd and "serve" in cmd and "--registration-id" in cmd
    loaded = load_evaluator(ev_spec["evaluator_spec"])
    assert isinstance(loaded, PRServiceReviewerEvaluator)


def test_pr_service_emitter_subscribes_creates_steers_and_recovers_history_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    now = int(time.time())
    server = _FakePRMaster(now=now, advertise_subscriptions=True, expected_token="cap-secret-123")
    head_v1 = "1" * 40
    head_v2 = "2" * 40
    base_sha = "a" * 40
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
    server.events_queue = [
        {"sequence": 101, "event_id": "evt-101", "number": 42, "kind": "pr_opened"}
    ]

    try:
        pr_client = PRServiceClient(
            PRServiceConnectionConfig(
                url=server.url,
                credential_command=("/usr/bin/fake-vault", "get"),
            ),
            clock=lambda: float(now),
            credential_runner=lambda cmd, _t: subprocess.CompletedProcess(
                args=list(cmd), returncode=0, stdout="cap-secret-123\n", stderr="",
            ),
        )
        dispatch = _FakeDispatchClient()
        cfg: dict[str, Any] = {
            "target": "project",
            "reviewer": "reviewer-bot",
            "task_label": "pr-review:project",
            "dispatch_repo": "gitea.example.test/owner/project",
            "provider": "gitea",
            "endpoint": "https://gitea.example.test",
            "expected_repo": "owner/project",
            "account": "reviewer-bot",
            "steer_retained": True,
        }

        # Tick 1: subscribes, receives evt-101, creates task, acknowledges evt-101.
        r1 = run_tick(
            dispatch,
            cfg,
            emitter_id="project-source",
            evaluator_ref="project-lifecycle",
            clock=lambda: float(now),
            pr_client=pr_client,
        )
        assert r1["subscription_mode"] == "subscription"
        assert r1["events_received"] == 1
        assert len(r1["created"]) == 1
        assert r1["steered"] == []
        task = r1["created"][0]
        assert task["evaluator_ref"] == "project-lifecycle"
        assert task["source"] == "pr-service"
        assert task["require_verification"] is True
        assert json.loads(task["payload_inline"])["pr_number"] == 42
        ops = [op for op, _ in server.calls]
        assert ops == ["subscribe", "events", "next-actions", "acknowledge"]
        # Split Bearer header verified intact (never masked).
        expected_auth = "Bear" + "er cap-secret-123"
        assert server.auth_headers_seen and all(h == expected_auth for h in server.auth_headers_seen)

        # Simulate worker claiming & suspending the retained task, then new commit arrives.
        dispatch.tasks[task["id"]]["status"] = "suspended"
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
                "cause": {"event_id": "evt-102", "since": now - 1},
                "observed_at": now,
                "expires_at": now + 600,
            }
        ]

        # Tick 2: no duplicate task created; retained task steered directly via DispatchClient!
        r2 = run_tick(
            dispatch,
            cfg,
            emitter_id="project-source",
            evaluator_ref="project-lifecycle",
            clock=lambda: float(now + 10),
            pr_client=pr_client,
        )
        assert r2["created"] == []
        assert len(r2["steered"]) == 1
        assert dispatch.steers[0]["task_id"] == task["id"]
        assert dispatch.steers[0]["fields"]["candidate_head"] == head_v2
        assert dispatch.steers[0]["expected_status"] == "suspended"
        assert dispatch.steers[0]["idempotency_key"].startswith("pr-steer:")

        # Tick 3 (unchanged state, no new events): skips reconcile & never double-steers.
        r3 = run_tick(
            dispatch,
            cfg,
            emitter_id="project-source",
            evaluator_ref="project-lifecycle",
            clock=lambda: float(now + 20),
            pr_client=pr_client,
        )
        assert r3["reconciled"] is False
        assert len(dispatch.steers) == 1

        # Tick 4: 410 repository_history_gap triggers clean re-subscribe + baseline reconcile,
        # and an A->B->A revert with a new event_id still steers!
        server.fail_events_once_with = (410, "repository_history_gap")
        server.actions = [
            {
                "pr": 42,
                "action": "new_verdict",
                "reason": "author_update",
                "actor": "reviewer-bot",
                "actor_role": "reviewer",
                "candidate": {"head": head_v1, "base": base_sha},
                "cause": {"event_id": "evt-103", "since": now + 25},
                "observed_at": now + 30,
                "expires_at": now + 600,
            }
        ]
        r4 = run_tick(
            dispatch,
            cfg,
            emitter_id="project-source",
            evaluator_ref="project-lifecycle",
            clock=lambda: float(now + 30),
            pr_client=pr_client,
        )
        assert r4["reconciled"] is True
        assert len(dispatch.steers) == 2
        assert dispatch.steers[1]["fields"]["candidate_head"] == head_v1
        assert dispatch.steers[1]["fields"]["event_id"] == "evt-103"

        # Side-load rejects out-of-scope change_ref and reconciles in-scope PR.
        with pytest.raises(PRServiceUnavailableError, match="change_ref_outside_emitter_scope"):
            run_side_load(
                dispatch, cfg, "other/repo#42", emitter_id="project-source", pr_client=pr_client,
            )
        sl = run_side_load(
            dispatch, cfg, "owner/project#42", emitter_id="project-source", pr_client=pr_client,
        )
        assert sl["created"] == [] and sl["steered"] == []
    finally:
        server.close()


def test_pr_service_emitter_poll_fallback_and_require_subscription(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    now = int(time.time())
    server = _FakePRMaster(now=now, advertise_subscriptions=False)
    try:
        pr_client = PRServiceClient(
            PRServiceConnectionConfig(url=server.url), clock=lambda: float(now),
        )
        dispatch = _FakeDispatchClient()
        cfg: dict[str, Any] = {
            "target": "project",
            "reviewer": "reviewer-bot",
            "task_label": "pr-review:project",
            "dispatch_repo": "gitea.example.test/owner/project",
        }
        res = run_tick(
            dispatch, cfg, emitter_id="legacy-source", clock=lambda: float(now), pr_client=pr_client,
        )
        assert res["subscription_mode"] == "poll-fallback"
        assert res["reconciled"] is True

        with pytest.raises(PRServiceUnavailableError, match="pr_service_subscriptions_unsupported"):
            run_tick(
                dispatch,
                {**cfg, "require_subscription": True},
                emitter_id="strict-source",
                clock=lambda: float(now),
                pr_client=pr_client,
            )
    finally:
        server.close()


def test_pr_service_evaluator_and_retained_relevance_fail_closed() -> None:
    now = int(time.time())
    server = _FakePRMaster(now=now, advertise_subscriptions=True)
    server.audit_prs = {
        10: {
            "number": 10,
            "observed_at": now,
            "error": "",
            "facts": {"pr_state": "open", "merged": False, "head_sha": "1" * 40, "base_sha": "2" * 40},
        },
        11: {
            "number": 11,
            "observed_at": now - 7200,  # merged is terminal even if older than max_age
            "error": "",
            "facts": {"pr_state": "merged", "merged": True, "head_sha": "3" * 40, "base_sha": "2" * 40},
        },
        12: {
            "number": 12,
            "observed_at": now,
            "error": "",
            "facts": {"pr_state": "closed", "merged": False, "head_sha": "4" * 40, "base_sha": "2" * 40},
        },
        13: {
            "number": 13,
            "observed_at": now - 3600,  # closed-unmerged stale -> fail closed!
            "error": "",
            "facts": {"pr_state": "closed", "merged": False, "head_sha": "5" * 40, "base_sha": "2" * 40},
        },
        14: {
            "number": 14,
            "observed_at": now,
            "error": "upstream_rate_limited",
            "facts": {"pr_state": "closed", "merged": False, "head_sha": "6" * 40, "base_sha": "2" * 40},
        },
    }
    try:
        pr_client = PRServiceClient(
            PRServiceConnectionConfig(url=server.url), clock=lambda: float(now),
        )
        cfg: dict[str, Any] = {
            "target": "project",
            "reviewer": "reviewer-bot",
            "expected_repo": "owner/project",
            "max_age_seconds": 600,
        }
        ev = PRServiceReviewerEvaluator(cfg, clock=lambda: float(now), pr_client=pr_client)

        def _task(num: int) -> dict[str, Any]:
            return {
                "id": f"t-{num}",
                "payload_inline": json.dumps({"repo": "owner/project", "pr_number": num}),
            }

        assert isinstance(ev.evaluate({"type": "task.submitted", "task": _task(10)})[0], Reject)
        assert isinstance(ev.evaluate({"type": "task.submitted", "task": _task(11)})[0], Confirm)
        assert isinstance(ev.evaluate({"type": "task.submitted", "task": _task(12)})[0], Abandon)
        assert isinstance(ev.evaluate({"type": "task.submitted", "task": _task(13)})[0], NoOp)
        assert isinstance(ev.evaluate({"type": "task.submitted", "task": _task(14)})[0], NoOp)

        # Periodic relevance reconsideration (`task.reconsider`) returns RelevanceJudgment.
        j10 = ev.evaluate({"type": "task.reconsider", "task": _task(10)})[0]
        j11 = ev.evaluate({"type": "task.reconsider", "task": _task(11)})[0]
        j13 = ev.evaluate({"type": "task.reconsider", "task": _task(13)})[0]
        assert isinstance(j10, RelevanceJudgment) and j10.verdict == "needed"
        assert isinstance(j11, RelevanceJudgment) and j11.verdict == "obsolete"
        assert isinstance(j13, RelevanceJudgment) and j13.verdict == "unknown"

        # Retained relevance batch checker (`emitter_relevance` built-in path).
        obs = check_retained_tasks(
            cfg,
            [{"snapshot": {"task_id": f"t-{n}", **_task(n)}} for n in (10, 11, 12, 13, 14)],
            clock=lambda: float(now),
            pr_client=pr_client,
        )
        assert obs["t-10"]["verdict"] == "needed"
        assert obs["t-11"]["verdict"] == "obsolete"
        assert obs["t-12"]["verdict"] == "obsolete"
        assert obs["t-13"]["verdict"] == "unknown"
        assert obs["t-14"]["verdict"] == "unknown"
    finally:
        server.close()


def test_emitter_run_tick_integration_and_master_config_loader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_dispatch.install_paths.install_dir", lambda: tmp_path)
    now = int(time.time())
    server = _FakePRMaster(now=now, advertise_subscriptions=True)
    master_json = tmp_path / "master.json"
    master_json.write_text(
        json.dumps({"schema": MASTER_CONFIG_SCHEMA, "version": 1, "url": server.url}),
        encoding="utf-8",
    )
    master_json.chmod(0o600)
    loaded = load_connection_config(master_config=str(master_json))
    assert loaded.url == server.url

    try:
        spec: dict[str, Any] = {
            "id": "project-source",
            "interval_seconds": 30,
            "source": "pr-service",
            "evaluator_ref": "project-lifecycle",
            "pr_service_reviewer": {
                "target": "project",
                "reviewer": "reviewer-bot",
                "task_label": "pr-review:project",
                "dispatch_repo": "gitea.example.test/owner/project",
                "master_config": str(master_json),
            },
        }
        dispatch = _FakeDispatchClient()
        res = emitter_mod.run_tick(
            dispatch, spec, holder="test-host", clock=lambda: float(now),  # type: ignore[arg-type]
        )
        assert res["held"] is True
        assert res["returncode"] == 0
        assert res["result"]["subscription_mode"] == "subscription"

        # Queue relevance snapshot carries payload_inline + dedup_key for retained tasks.
        q = TaskQueue(tmp_path / "queue.sqlite3")
        created = q.create(
            "Review owner/project#42",
            repo="gitea.example.test/owner/project",
            dedup_key="pr-review:abc",
            payload_inline=json.dumps({"repo": "owner/project", "pr_number": 42}),
            source="pr-service",
            origin_ref="project-source",
        )
        created_id = created.task.id if hasattr(created, "task") else created.id
        snap = q.relevance_snapshot(created_id)
        assert snap["dedup_key"] == "pr-review:abc"
        assert json.loads(snap["payload_inline"])["pr_number"] == 42
    finally:
        server.close()


def test_pr_service_rejects_unknown_keys() -> None:
    with pytest.raises(RegistrarError, match="unknown key"):
        from agent_dispatch.pr_reviewer_loops import synthesize_pr_service_reviewer_loop

        synthesize_pr_service_reviewer_loop(
            {
                "name": "bad-loop",
                "repo": "gitea.example.test/owner/project",
                "task_label": "pr-review:project",
                "pr_service": {"target": "project", "reviewer": "reviewer-bot", "bogus": 1},
            }
        )
