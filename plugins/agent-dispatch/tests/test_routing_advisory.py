"""Decision previews use bounded authority snapshots and never mutate a task."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import httpx
import pytest

from agent_dispatch import __main__ as cli
from agent_dispatch import queue_pool_placement, routing_advisory, routing_advisory_cli
from agent_dispatch.admission_holds import STATE_NAME, selector
from agent_dispatch.client import DispatchClient
from agent_dispatch.pool_instances import PoolInstanceDefinition
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.queue_pool_accountability import ReservationAccountability
from agent_dispatch.queue_records import TaskError
from agent_dispatch.registrar import Filters
from agent_dispatch.routing_advisory import read_candidates
from agent_dispatch.routing_advisory_cli import MODELS, recommend
from tests.test_standing_admission import accept, admission, materialization  # noqa: F401
from tests.test_standing_charter_exposure import CONTROL, DATA, app


def _response(value: float = 0.95) -> dict[str, Any]:
    return {"answers": [{
        "name": "dispatch_target",
        "kind": "choice",
        "probabilities": [
            {"value": "option-0", "probability": value},
            {"value": "defer", "probability": 1 - value},
        ],
    }]}


def _snapshot() -> dict[str, Any]:
    return {
        "mode": "next", "subject_id": "charter", "subject_revision": 0, "basis": 4,
        "label": "Triage", "tags": ["docs"], "candidates": [
            {"ref": ["original-task-id"], "revision": 123, "label": "Update help", "tags": []},
        ],
    }


def _next(
    read: Callable[[], object], ask: Callable[[dict[str, Any]], object],
) -> dict[str, object]:
    return recommend(read, ask, model=MODELS[0], mode="next", subject_id="charter")


def test_inference_is_single_pass_and_does_not_receive_real_ids() -> None:
    calls: list[dict[str, Any]] = []

    def ask(body: dict[str, Any]) -> object:
        calls.append(body)
        assert "original-task-id" not in str(body)
        assert body["model"] == MODELS[0]
        assert body["questions"][0]["options"][0]["value"] == "option-0"
        return _response()

    result = _next(_snapshot, ask)
    assert len(calls) == 1
    assert result["advisory"] is True and result["selected"] == ["original-task-id"]


@pytest.mark.parametrize(("response", "reason"), [
    (_response(0.62), "decision_uncertain"),
    ({"answers": [{"name": "dispatch_target", "kind": "refused"}]}, "invalid_or_refused_decision"),
    ({"answers": [{"name": "dispatch_target", "kind": "choice", "probabilities": [
        {"value": "unoffered", "probability": 0.95}, {"value": "defer", "probability": 0.05},
    ]}]}, "invalid_or_refused_decision"),
])
def test_uncertain_refused_or_unknown_choices_defer(
    response: object, reason: str,
) -> None:
    result = _next(_snapshot, lambda _: response)
    assert result["selected"] is None and result["reason"] == reason


def test_changed_candidate_scope_and_transport_failure_defer() -> None:
    snapshots = iter([_snapshot(), {**_snapshot(), "unavailable": "charter_held"}])
    result = _next(lambda: next(snapshots), lambda _: _response())
    assert result["selected"] is None and result["reason"] == "candidate_snapshot_changed"

    def offline(_: dict[str, Any]) -> object:
        raise httpx.ConnectError("fixture offline")

    result = _next(_snapshot, offline)
    assert result["selected"] is None and result["reason"] == "decision_bridge_unavailable"


def test_pool_candidates_reuse_queue_matching_without_placing_or_reserving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = TaskQueue(tmp_path / "routing.sqlite")
    task = queue.create("Review docs", repo="example/tools", target_machine="test-host")
    assert isinstance(task, Task)
    pools = (
        PoolInstanceDefinition("docs", "test-host", "linux", 0, 1, Filters()),
        *(
            PoolInstanceDefinition(
                f"elsewhere-{index}", "different-host", "linux", 0, 1, Filters(),
            )
            for index in range(100)
        ),
    )
    load_count = 0
    def load_accountability(conn: Any) -> Any:
        nonlocal load_count
        load_count += 1
        return ReservationAccountability(conn)

    monkeypatch.setattr(queue_pool_placement, "ReservationAccountability", load_accountability)
    monkeypatch.setattr(queue, "_pool_catalog_from_conn", lambda *_a, **_kw: SimpleNamespace(
        revision=7, ready=True, configured_ready=True, definitions=pools,
    ))
    snapshot = read_candidates(queue, "pool", task.id, "example/tools")
    assert [candidate.ref for candidate in snapshot.candidates] == [pools[0].identity]
    assert load_count == 1
    assert queue.get(task.id) == task
    with queue._connect() as conn:
        assert conn.execute("SELECT count(*) FROM spawn_reservations").fetchone()[0] == 0


def test_advisory_snapshot_api_requires_control_authority_and_exact_lane(tmp_path: Path) -> None:
    queue = TaskQueue(tmp_path / "routing.sqlite")
    task = queue.create("Private queue work", repo="example/tools")
    assert isinstance(task, Task)
    with app(queue) as api:
        path = "/routing-advisory/pool"
        params = {"subject_id": task.id, "repo": "example/tools"}
        assert api.get(path, params=params, headers=DATA).status_code == 403
        wrong = api.get(path, params={**params, "repo": "different/tools"}, headers=CONTROL)
        assert wrong.status_code == 409
        read = api.get(path, params=params, headers=CONTROL)
        assert read.status_code == 200
        assert read.json()["unavailable"] == "catalog_not_ready"
        assert queue.get(task.id) == task


def test_pool_preview_excludes_tasks_without_worker_allocation_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = TaskQueue(tmp_path / "routing.sqlite")
    task = queue.create(
        "Coordinate reviewers", repo="example/tools", execution_mode="coordination",
    )
    assert isinstance(task, Task)
    pool = PoolInstanceDefinition("docs", "test-host", "linux", 0, 1, Filters())
    monkeypatch.setattr(queue, "_pool_catalog_from_conn", lambda *_a, **_kw: SimpleNamespace(
        revision=7, ready=True, configured_ready=True, definitions=(pool,),
    ))
    with pytest.raises(TaskError, match="coordination task cannot allocate"):
        queue.reserve_spawn(task.id, reserved_by="docs", driver="cli", pool_catalog_revision=7)

    snapshot = read_candidates(queue, "pool", task.id, "example/tools")
    assert snapshot.unavailable == "task_not_available"
    assert snapshot.candidates == ()
    assert queue.get(task.id) == task


@pytest.mark.parametrize("mode", ["pool", "next"])
def test_preview_defers_before_selecting_a_body_covered_by_an_agent_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: Literal["pool", "next"],
) -> None:
    queue = TaskQueue(tmp_path / "routing.sqlite")
    task = queue.create("Review docs", repo="example/tools")
    assert isinstance(task, Task)
    monkeypatch.setattr(routing_advisory, "install_dir", lambda: tmp_path)
    holds = tmp_path / STATE_NAME
    holds.write_text(json.dumps({selector("agent", ["acp"]): {"reason": "maintenance"}}))
    assert read_candidates(queue, mode, task.id, "example/tools").unavailable == (
        "agent_hold_unqualified"
    )
    assert queue.get(task.id) == task


@pytest.mark.parametrize("malformed_read", [None, 1, 2])
def test_cli_carries_control_auth_and_defers_malformed_snapshots(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    malformed_read: int | None,
) -> None:
    reads = 0
    def resolve(args: argparse.Namespace, *, read_only: bool) -> tuple[str, str]:
        assert read_only
        return ("http://coordinator.example", "data")

    def open_client(url: str, **kwargs: Any) -> DispatchClient:
        def send(req: httpx.Request) -> httpx.Response:
            nonlocal reads
            assert req.method == "GET"
            assert req.headers["Authorization"] == CONTROL["Authorization"]
            reads += 1
            if reads == malformed_read:
                return httpx.Response(200, content=b"{broken")
            return httpx.Response(200, json=_snapshot())

        return DispatchClient(url, transport=httpx.MockTransport(send), **kwargs)

    monkeypatch.setattr(routing_advisory_cli, "_core", lambda: cli)
    monkeypatch.setattr(cli, "_resolve_client_target", resolve)
    monkeypatch.setattr(cli, "DispatchClient", open_client)
    failure = lambda _: pytest.fail("read-only advisory must not start or fail over")  # noqa: E731
    monkeypatch.setattr(cli, "_ensure_local_coordinator", failure)
    monkeypatch.setattr(cli, "_should_ssh_failover", failure)
    monkeypatch.setattr(routing_advisory_cli, "_bridge_ask", lambda _: _response())
    result = routing_advisory_cli.run_advisory(argparse.Namespace(
        routing_mode="next", subject_id="charter", model=MODELS[0],
        repo="example/tools", control_token="control",
    ))
    assert result == 0
    captured = capsys.readouterr()
    outcome = json.loads(captured.out)
    assert captured.err == ""
    if malformed_read is None:
        assert outcome["selected"] == ["original-task-id"]
    else:
        assert outcome["selected"] is None
        assert outcome["reason"] == (
            "candidate_read_unavailable"
            if malformed_read == 1 else "candidate_recheck_unavailable"
        )


def test_next_candidates_require_accepted_parent_and_exclude_held_work(
    admission: SimpleNamespace,  # noqa: F811 -- pytest fixture
) -> None:
    queue = admission.queue
    before = admission.task
    repo = before.repo
    assert read_candidates(queue, "next", before.id, repo).unavailable == (
        "standing_charter_not_available"
    )
    charter = accept(admission)  # type: ignore[no-untyped-call]
    ready = queue.create("Ready", repo=repo, standing_parent_id=charter.id)
    other = queue.create("Other exclusion", repo=repo, standing_parent_id=charter.id,
                         excludes=["worktree:other"])
    queue.create("Explicitly barred", repo=repo, standing_parent_id=charter.id,
                 excludes=[f"worktree:{admission.workspace.worktree}"])
    held = queue.create("Held", repo=repo, standing_parent_id=charter.id)
    queue.set_hold(held.id, reason="Review prerequisite", actor="operator")
    queue.create("Different worktree", repo=repo, standing_parent_id=charter.id,
                 target_worktree="not-assigned-worktree")
    reserved = queue.create("In flight on legacy worker", repo=repo, standing_parent_id=charter.id)
    reservation, created = queue.reserve_spawn(reserved.id, reserved_by="legacy")
    assert created and queue.get(reserved.id).status == "queued"
    incumbent = queue.create("Other exclusive work", repo=repo, exclusive_key="same-lane")
    blocked = queue.create(
        "Child with incumbent", repo=repo,
        standing_parent_id=charter.id, exclusive_key="same-lane",
    )
    occupied, created = queue.reserve_spawn(incumbent.id, reserved_by="legacy")
    assert created
    returned, created = queue.reserve_spawn(blocked.id, reserved_by="legacy")
    assert not created and returned.key == occupied.key
    queue.create(
        "Child with unknown exclusive custody", repo=repo,
        standing_parent_id=charter.id, exclusive_key="different-lane",
    )
    queue.create("Unrelated work", repo=repo)
    snapshot = read_candidates(queue, "next", charter.id, repo)
    assert {candidate.ref for candidate in snapshot.candidates} == {(ready.id,), (other.id,)}
    assert queue.get(ready.id) == ready
    assert queue.latest_reservation(reserved.id) == reservation
    changed = queue.reconcile_standing_charter(
        charter.title, replace(admission.declaration, materialization_ref="roles/other"),
        repo=repo, expected_revision=charter.standing_revision,
    )
    assert read_candidates(queue, "next", changed.id, repo).unavailable == (
        "standing_charter_not_available"
    )
