"""Receipt-independent command-emitter source checks through the registered receiver."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from agent_dispatch.client import DispatchClient
from agent_dispatch.producers import emitter, emitter_relevance
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.queue_records import Status
from tests.test_emitter_relevance import spec as spec
from tests.test_task_relevance_effective_scope import venue as venue
from tests.test_task_relevance_registration import q as q
from tests.test_task_relevance_transport import api as api, transport

_REPO = "example/project"
_EVALUATOR = "object-verifier"


def _scope(q: TaskQueue, spec: dict[str, Any]) -> None:
    spec["relevance"].update(task_repo=_REPO, batch_size=1)
    spec["evaluator_ref"] = _EVALUATOR
    q.register_registration("emitter", spec, reg_id="source-a", machine="host-a")


def _emit(q: TaskQueue, spec: dict[str, Any], **overrides: str) -> Task:
    return q.create_outcome("Review backing object", **{
        "repo": _REPO, "source": "emitter", "origin_ref": spec["id"],
        "evaluator_ref": _EVALUATOR, **overrides,
    }).task


def _current(q: TaskQueue, task_id: str) -> Task:
    task = q.get(task_id)
    assert task is not None
    return task


def test_source_pages_reach_suspended_task_outside_receipt_window(
    q: TaskQueue, api: TestClient, spec: dict[str, Any],
) -> None:
    _scope(q, spec)
    old = _emit(q, spec, dedup_key="old-episode")
    emitter._append_receipts(spec["id"], [{"id": old.id, "dedup_key": "old-episode"}])
    q.claim_one("worker-a", task_id=old.id)
    q.start(old.id, "worker-a")
    q.suspend(old.id, "worker-a", reason="idle_turn", cooldown_seconds=None)
    new = _emit(q, spec)
    emitter._append_receipts(spec["id"], [
        {"id": new.id, "dedup_key": "new-episode"},
        {"id": new.id, "dedup_key": "new-episode"},
    ], max_receipts=2)
    receipts = emitter.read_receipts(spec["id"])["receipts"]
    assert {row["task_id"] for row in receipts} == {new.id}

    held = _emit(q, spec)
    q.set_hold(held.id, reason="maintenance", actor="operator")
    foreign = _emit(q, spec, repo="example/foreign")
    wrong_evaluator = _emit(q, spec, evaluator_ref="foreign-verifier")
    terminal = _emit(q, spec)
    q.abandon(terminal.id, permitted=True, reason="fixture")
    checked: list[str] = []

    def run(_command: list[str], *, input: str, **_kwargs: Any) -> SimpleNamespace:
        body = json.loads(input)
        assert body["version"] == 2
        [entry] = body["tasks"]
        assert set(entry) == {"snapshot"}
        task_id = entry["snapshot"]["task_id"]
        if task_id == old.id:
            assert entry["snapshot"]["dedup_key"] == "old-episode"
        checked.append(task_id)
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            "version": 1, "observations": [{
                "task_id": task_id, "verdict": "obsolete",
                "reason": "Backing object is closed", "observation_ref": "provider:closed",
            }],
        }))

    for _ in range(5):
        with DispatchClient(
            "http://testserver", token="data", control_token="control",
            transport=transport(api, []),
        ) as client:
            assert emitter_relevance.reconcile_receipts(
                client, spec, registration_id="source-a", runner=run,
            )["errors"] == []
    assert checked == sorted([old.id, new.id])
    assert len(q.steer_log(old.id)) == 1
    assert _current(q, new.id).status == Status.ABANDONED
    assert _current(q, held.id).hold_reason == "maintenance"
    assert _current(q, foreign.id).status == _current(q, wrong_evaluator.id).status == Status.QUEUED


def test_source_pages_refuse_a_receiver_without_the_capability(
    q: TaskQueue, api: TestClient, spec: dict[str, Any],
) -> None:
    _scope(q, spec)
    task = _emit(q, spec)
    delegate = transport(api, [])

    def send(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/health"
        response = delegate.handle_request(request)
        value = json.loads(response.content)
        value["task_relevance"].pop("source_candidate_pages")
        return httpx.Response(200, json=value)

    def forbidden(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        pytest.fail("version-2 source command ran without candidate-page capability")

    with DispatchClient(
        "http://testserver", token="data", control_token="control",
        transport=httpx.MockTransport(send),
    ) as client:
        result = emitter_relevance.reconcile_receipts(
            client, spec, registration_id="source-a", runner=forbidden,
        )
    assert result["errors"] and not result["accepted"]
    assert _current(q, task.id).status == Status.QUEUED


@pytest.mark.parametrize("repo", [
    "https://github.com/example/project.git",
    "git@github.com:example/project.git",
])
def test_source_pages_reject_noncanonical_repositories(
    spec: dict[str, Any], repo: str,
) -> None:
    spec["relevance"]["task_repo"] = repo
    with pytest.raises(emitter.EmitterError, match="canonical task repository"):
        emitter_relevance.validate_config(spec)
