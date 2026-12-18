"""Use disposable queues and a fake native claim owner; never launch a waiter."""

from __future__ import annotations

import asyncio
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agent_dispatch import legacy_waiter_closeout as closeout
from agent_dispatch import remote_dispatch, waiter_claim_owner
from agent_dispatch.coordinator import create_app
from agent_dispatch.coordinator_loops import DrainGate
from agent_dispatch.queue_records import TaskError
from agent_dispatch.queue_task_recovery import _captured
from agent_dispatch.run_waiter_wake import (
    WaiterDrainers,
    drain_operator_waiter_closeouts,
    drain_run_waiter_wakes,
)
from agent_dispatch.waiter_claim_owner import ClaimEvidence, ClaimOwner, ClaimOwnerUnavailable
from agent_dispatch.waiter_claim_receipt import OriginalWaiterClaim
from tests._helpers import RepoDefaultingQueue as TaskQueue

OWNER = "host-a/project-a/wt-1"
ORIGINAL = ("record-1", "claim-1")
SCHEME = "Bear" + "er "
AUTH = {"Authorization": SCHEME + "fixture-control"}
DATA_AUTH = {"Authorization": SCHEME + "fixture-data"}


class FixtureClaims:
    def __init__(self) -> None:
        self.claim = ClaimEvidence(*ORIGINAL, "active")
        self.writes = 0
        self.observe_error = ""
        self.unknown = False
        self.unavailable = False

    def observe(self, host: str, owner: ClaimOwner, ref: str) -> ClaimEvidence:
        assert host == "host-a" and owner.ref == OWNER and ref.endswith(":1")
        if self.unavailable:
            raise ClaimOwnerUnavailable("owner transport unavailable")
        if self.observe_error:
            raise TaskError(self.observe_error)
        return self.claim

    def settle(self, host: str, owner: ClaimOwner, ref: str, expected: ClaimEvidence) -> None:
        assert expected == self.observe(host, owner, ref)
        self.writes += 1
        if self.unknown:
            raise TaskError("lost reply")
        self.claim = replace(self.claim, state="released")


History = tuple[TaskQueue, str, FixtureClaims]


@pytest.fixture
def history(tmp_path: Path) -> History:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = queue.create("fixture")
    worker = "host-a/wt-1"
    queue.claim_one(worker, task_id=task.id)
    queue.start(task.id, worker, owner_session_id="fixture-session")
    queue.suspend(task.id, worker, reason="fixture")
    waiter = queue.register_run_waiter(
        task.id, pid=101, host="host-a", start_token="fixture-start",
        resume_worktree=worker, command=["fixture-command"],
    )
    assert waiter["generation"] == 1
    queue.recover_dead_run_waiter(
        task.id, generation=1, reason="fixture retirement", message="original prompt",
        sender="fixture-wake",
    )
    queue.complete(task.id, worker, result_ref="fixture result")
    assert queue.claim_due_run_waiter_wake() is None
    assert queue.list_run_waiter_wakes(task.id)[0].status == "stale"
    return queue, task.id, FixtureClaims()


def _preview(
    history: History, *, owner: str = OWNER, generation: int = 1,
    with_receipt: bool = True,
) -> dict[str, Any]:
    queue, task, claims = history
    return closeout.inspect(
        queue, task, generation, owner, claims=claims,
        original=_original(task) if with_receipt else None,
    )


def _original(task: str) -> OriginalWaiterClaim:
    return OriginalWaiterClaim.from_launch({
        "detached": True, "pid": 101, "resume_worktree": "host-a/wt-1",
        "waiter": {
            "task_id": task, "generation": 1, "task_generation": 1,
            "owner": "host-a/wt-1", "owner_session_id": "fixture-session",
            "resume_worktree": "host-a/wt-1", "state": "preparing",
        },
        "suspended": {
            "generation": 1, "waiter_generation": 1, "owner_session_id": "fixture-session",
            "claim_key": f"{task}:1",
            "claim": {
                "kind": "task", "worktree_id": "wt-1", "ref": f"{task}:1", "state": "active",
                "claim_binding": {
                    "contract": "context-handoff-creator-claim/v1", "kind": "task",
                    "ref": f"{task}:1", "machine": "host-a", "project": "project-a",
                    "worktree_id": "wt-1", "creation_nonce": ORIGINAL[0],
                    "claim_nonce": ORIGINAL[1],
                },
            },
        },
    })


def _approve(
    history: History, view: dict[str, Any] | None = None, **changes: Any,
) -> dict[str, Any]:
    queue, task, claims = history
    view = _preview(history) if view is None else view
    request: dict[str, Any] = {
        "owner_ref": OWNER, "expected_revision": view["revision"],
        "queue_identity": view["queue_identity"], "actor": "operator",
        "reason": "verified exact retired waiter", "operator_attestation": True,
        "original": _original(task),
        **changes,
    }
    return closeout.attest(queue, task, 1, **request, claims=claims)


def _preserved(queue: TaskQueue, task_id: str) -> dict[str, Any]:
    with queue._connect() as conn:
        return _captured(queue, conn, task_id)


def test_preview_is_read_only_and_unapproved_claim_stays_held(history: History) -> None:
    queue, task, claims = history
    before = _preserved(queue, task)
    preview = _preview(history)
    assert preview["eligible"] and preview["missing_qualified_send_receipt"]
    assert preview["claim"]["state"] == "active"
    assert preview["wake_history"][0]["status"] == "stale"
    unqualified = _preview(history, with_receipt=False)
    assert not unqualified["eligible"] and unqualified["revision"] is None
    with pytest.raises(TaskError, match="explicit operator attestation"):
        _approve(history, preview, operator_attestation=False)
    assert not closeout.drain_one(queue, claims, check_current=lambda: True)
    assert _preserved(queue, task) == before
    assert claims.writes == 0


def test_exact_attestation_has_a_distinct_receipt_and_drains_at_most_once(
    history: History,
) -> None:
    queue, task, claims = history
    preview = _preview(history)
    before = _preserved(queue, task)
    assert _approve(history, preview)["dispatch"] == "pending"
    # Concurrent consumers cannot both inherit the same cleanup right.
    with ThreadPoolExecutor(max_workers=2) as workers:
        attempts = workers.map(
            lambda _: closeout.drain_one(queue, claims, check_current=lambda: True), range(2),
        )
        assert sum(attempts) >= 1
    assert _preview(history)["settled"]
    replay = _approve(history, preview)
    assert replay["dispatch"] == "settled" and replay["workspace_claim"] == "released"
    assert claims.writes == 1
    assert _preserved(queue, task) == before
    with queue._connect() as conn:
        [event] = conn.execute(
            "SELECT worker,note FROM task_events WHERE task_id=?"
            " AND note LIKE 'operator-attested%'",
            (task,),
        )
        assert event["worker"] == "operator"
        assert "verified exact retired waiter" in event["note"]


@pytest.mark.parametrize(("field", "value", "message"), [
    ("queue_identity", "0" * 32, "queue incarnation"),
    ("owner_ref", "host-a/project-a/wt-2", "original workspace owner"),
    ("expected_revision", "0" * 64, "preview revision"),
    ("reason", "   ", "explicit operator attestation"),
])
def test_wrong_queue_workspace_or_revision_refuses(
    history: History, field: str, value: str, message: str,
) -> None:
    queue, _task, claims = history
    preview = _preview(history)
    with pytest.raises(TaskError, match=message):
        _approve(history, preview, **{field: value})
    assert not closeout.drain_one(queue, claims, check_current=lambda: True)
    assert claims.writes == 0
    assert _preview(history)["revision"] == preview["revision"]


def test_wrong_generation_active_or_changed_legacy_evidence_refuses(history: History) -> None:
    queue, task, claims = history
    preview = _preview(history)
    assert not _preview(history, generation=2)["eligible"]
    with pytest.raises(TaskError, match="retired legacy"):
        closeout.attest(
            queue, task, 2, owner_ref=OWNER, queue_identity=preview["queue_identity"],
            expected_revision=preview["revision"], operator_attestation=True,
            actor="operator", reason="fixture", claims=claims, original=_original(task),
        )
    with queue._connect() as conn:
        conn.execute("UPDATE run_waiters SET state='active' WHERE task_id=?", (task,))
    assert not _preview(history)["eligible"]
    with pytest.raises(TaskError, match="still active"):
        _approve(history, preview)
    assert claims.writes == 0


@pytest.mark.parametrize("reason", [
    "workspace owner is unavailable", "original claim owner is missing or ambiguous",
])
def test_missing_or_multiple_original_owners_refuse(history: History, reason: str) -> None:
    queue, _task, claims = history
    preview = _preview(history)
    claims.observe_error = reason
    assert not _preview(history)["eligible"]
    with pytest.raises(TaskError, match=reason):
        _approve(history, preview)
    assert not closeout.drain_one(queue, claims, check_current=lambda: True)
    assert claims.writes == 0


def test_new_claim_incarnation_after_attestation_is_not_released(history: History) -> None:
    queue, _task, claims = history
    _approve(history)
    claims.claim = replace(claims.claim, claim_nonce="replacement")
    assert closeout.drain_one(queue, claims, check_current=lambda: True)
    result = _preview(history)
    assert result["dispatch"] == "blocked" and not result["settled"]
    assert claims.writes == 0


def test_replacement_before_first_preview_has_no_revision(history: History) -> None:
    queue, _task, claims = history
    claims.claim = ClaimEvidence("replacement-record", "replacement-claim", "active")
    preview = _preview(history)
    assert not preview["eligible"] and preview["revision"] is None
    assert "current owner does not match the original claim receipt" in preview["reasons"]
    assert not closeout.drain_one(queue, claims, check_current=lambda: True)
    assert claims.writes == 0


@pytest.mark.parametrize(
    ("owner", "receipt_changes"),
    [
        ("host-a/other-project/wt-1", {}),
        (OWNER, {"owner_session_id": "replacement-session"}),
        (OWNER, {"waiter_pid": 102}),
    ],
)
def test_original_receipt_must_bind_the_retained_waiter_and_project(
    history: History, owner: str, receipt_changes: dict[str, Any],
) -> None:
    queue, task, claims = history
    receipt = _original(task).model_copy(update=receipt_changes)
    result = closeout.inspect(queue, task, 1, owner, claims=claims, original=receipt)
    assert not result["eligible"] and result["revision"] is None
    reason = "original launch receipt does not match the retained waiter and owner"
    assert reason in result["reasons"]
    assert not closeout.drain_one(queue, claims, check_current=lambda: True)
    assert claims.writes == 0


def test_read_outage_before_any_write_can_recover(
    history: History, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue, _task, claims = history
    _approve(history)
    claims.unavailable = True
    assert closeout.drain_one(queue, claims, check_current=lambda: True)
    assert _preview(history)["dispatch"] == "pending"
    assert claims.writes == 0
    claims.unavailable = False
    assert not closeout.drain_one(queue, claims, check_current=lambda: True)
    ts = queue._now(None)
    monkeypatch.setattr(queue, "_now", lambda _now: ts + 61)
    assert closeout.drain_one(queue, claims, check_current=lambda: True)
    assert _preview(history)["settled"] and claims.writes == 1


def test_route_changes_before_provider_write_leave_pending_closeout(history: History) -> None:
    queue, _task, claims = history
    _approve(history)
    active = iter([True, True, False])
    assert closeout.drain_one(queue, claims, check_current=lambda: next(active))
    assert _preview(history)["dispatch"] == "pending"
    assert claims.writes == 0


def test_changed_dispatch_history_during_cleanup_is_fenced(history: History) -> None:
    queue, task, claims = history
    _approve(history)
    with queue._connect() as conn:
        conn.execute(
            "UPDATE run_waiter_wakes SET execution_send_state='unknown' WHERE task_id=?", (task,),
        )
    assert closeout.drain_one(queue, claims, check_current=lambda: True)
    result = _preview(history)
    assert result["dispatch"] == "blocked" and not result["settled"]
    assert claims.writes == 0


def test_inactive_drainer_does_not_consume_admitted_cleanup(history: History) -> None:
    queue, _task, claims = history
    _approve(history)
    assert not closeout.drain_one(queue, claims, check_current=lambda: False)
    assert _preview(history)["dispatch"] == "pending"
    assert claims.writes == 0


def test_lost_reply_keeps_exact_receipt_and_never_resends_on_restart(
    history: History, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue, task, claims = history
    preview = _preview(history)
    _approve(history, preview)
    claims.unknown = True
    assert closeout.drain_one(queue, claims, check_current=lambda: True)
    history = TaskQueue(queue.db_path), task, claims
    observed = _approve(history, preview)
    assert observed["dispatch"] == "attempted" and not observed["settled"]
    assert not closeout.drain_one(history[0], claims, check_current=lambda: True)
    original = claims.claim
    claims.claim = replace(original, claim_nonce="replacement", state="released")
    assert not _preview(history)["settled"]
    claims.claim = replace(original, state="released")
    assert not _preview(history)["settled"]
    ts = history[0]._now(None)
    monkeypatch.setattr(history[0], "_now", lambda _now: ts + 61)
    assert closeout.drain_one(history[0], claims, check_current=lambda: True)
    assert _preview(history)["settled"] and _approve(history, preview)["settled"]
    assert claims.writes == 1


def test_real_drainer_uses_only_cleanup_owner_and_preserves_wake_history(
    history: History, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue, task, claims = history
    _approve(history)
    before = _preserved(queue, task)
    monkeypatch.setattr(waiter_claim_owner, "WorktreesWaiterClaims", lambda: claims)

    def forbidden(*_args: object) -> Any:
        pytest.fail("cleanup attempted a wake or the unqualified legacy release")

    async def wait_for_settlement() -> None:
        while not _preview(history)["settled"]:
            await asyncio.sleep(0.01)

    async def run() -> None:
        drainer = asyncio.gather(
            drain_run_waiter_wakes(
                queue, interval=0.01, deliver=forbidden, release_claim=forbidden,
            ),
            drain_operator_waiter_closeouts(queue, DrainGate(), None),
        )
        try:
            await asyncio.wait_for(wait_for_settlement(), timeout=3)
        finally:
            drainer.cancel()
            await asyncio.gather(drainer, return_exceptions=True)

    asyncio.run(run())
    assert _preserved(queue, task) == before
    assert claims.writes == 1


def test_http_requires_control_authority_and_explicit_operator_attestation(
    history: History, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue, task, claims = history
    monkeypatch.setattr(waiter_claim_owner, "WorktreesWaiterClaims", lambda: claims)
    app = create_app(queue, token="fixture-data", control_token="fixture-control")
    app.state.legacy_waiter_closeout_enabled = True
    route = f"/tasks/{task}/legacy-waiter-closeout/1"
    with TestClient(app) as client:
        assert client.get(route, params={"owner_ref": OWNER}, headers=DATA_AUTH).status_code == 403
        selectors = {"owner_ref": OWNER, "original": _original(task).model_dump()}
        denied = client.post(f"{route}/preview", json=selectors, headers=DATA_AUTH)
        assert denied.status_code == 403
        preview = client.post(f"{route}/preview", json=selectors, headers=AUTH).json()
        request = {
            **selectors, "queue_identity": preview["queue_identity"],
            "expected_revision": preview["revision"], "actor": "operator", "reason": "fixture",
        }
        assert client.post(route, json=request, headers=AUTH).status_code == 422
        body = {**request, "operator_attestation": True}
        assert client.post(route, json=body, headers=DATA_AUTH).status_code == 403
        response = client.post(route, json=body, headers=AUTH)
        assert response.status_code == 200 and not response.json()["settled"]
        assert claims.writes == 0


def test_shutdown_waits_for_the_original_owner_call(
    history: History, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue, _task, claims = history
    _approve(history)
    entered, finish = Event(), Event()
    original = claims.settle

    def blocked_settle(
        host: str, owner: ClaimOwner, ref: str, expected: ClaimEvidence,
    ) -> None:
        entered.set()
        assert finish.wait(3)
        original(host, owner, ref, expected)

    monkeypatch.setattr(claims, "settle", blocked_settle)
    monkeypatch.setattr(waiter_claim_owner, "WorktreesWaiterClaims", lambda: claims)

    async def run() -> None:
        drainers = WaiterDrainers(
            queue, DrainGate(), interval=0.01, is_active=None, release_claim=lambda *_: None,
            execution_incarnation="fixture",
        )
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            shutdown = asyncio.create_task(drainers.close())
            await asyncio.sleep(0)
            assert not shutdown.done()
        finally:
            finish.set()
        await asyncio.wait_for(shutdown, timeout=3)

    asyncio.run(run())
    assert claims.writes == 1
    outcome = _preview(history)
    assert outcome["dispatch"] in {"attempted", "settled"}
    assert outcome["workspace_claim"] == "released"


@pytest.mark.parametrize("mode", ["complete", "legacy", "unavailable"])
def test_worktrees_adapter_requires_complete_owner_inventory(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    calls: list[tuple[str, ...]] = []
    binding = {
        "contract": "context-handoff-creator-claim/v1", "machine": "host-a",
        "project": "project-a", "worktree_id": "wt-1", "creation_nonce": "workspace-nonce",
        "claim_nonce": "claim-nonce", "kind": "task", "ref": "fixture:1",
    }

    def capture(*args: str, timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        verb = args[3]
        payload: dict[str, Any]
        if verb == "binding":
            payload = {"claim_binding": binding}
        elif verb == "owner":
            if mode == "unavailable":
                return subprocess.CompletedProcess(args, 1, json.dumps({
                    "protocol": "complete-local-task-claim-owners/v1", "complete": False,
                    "error": "inventory_unavailable",
                }))
            payload = {
                "kind": "task", "ref": "fixture:1",
                "owners": [{"owner_ref": OWNER, "state": "active"}],
            }
            if mode == "complete":
                payload.update(protocol="complete-local-task-claim-owners/v1", complete=True)
        else:
            payload = {
                "worktree_id": "wt-1", "ref": "fixture:1",
                "disposition": "released", "already_released": False,
            }
        return subprocess.CompletedProcess(args, 0, json.dumps(payload))

    monkeypatch.setattr(remote_dispatch, "local_machine", lambda: "host-a")
    monkeypatch.setattr(waiter_claim_owner, "run_agent_worktrees_capture", capture)
    adapter = waiter_claim_owner.WorktreesWaiterClaims()
    owner = ClaimOwner.parse(OWNER)
    if mode == "unavailable":
        with pytest.raises(ClaimOwnerUnavailable, match="inventory is unavailable"):
            adapter.observe("host-a", owner, "fixture:1")
        return
    if mode == "legacy":
        with pytest.raises(TaskError, match="missing or ambiguous"):
            adapter.observe("host-a", owner, "fixture:1")
        return
    evidence = adapter.observe("host-a", owner, "fixture:1")
    assert evidence == ClaimEvidence("workspace-nonce", "claim-nonce", "active")
    adapter.settle("host-a", owner, "fixture:1", evidence)
    assert calls[-1] == (
        "--project", "project-a", "claims", "settle", "fixture:1", "--owner-ref", OWNER,
        "--released", "--release-if-held", "--expected-record-nonce", "workspace-nonce",
        "--expected-claim-nonce", "claim-nonce", "--expected-kind", "task", "--json",
    )
