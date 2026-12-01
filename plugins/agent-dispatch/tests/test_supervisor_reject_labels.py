"""Supervised lanes never claim queued tasks carrying a rejected label."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any, cast

from agent_dispatch.__main__ import build_parser
from agent_dispatch.client import DispatchClient
from agent_dispatch.queue_common import Task
from agent_dispatch.queue_records import Status
from agent_dispatch.registrar import load_declaration
from agent_dispatch.registrar_reconcile import declaration_to_registration, declaration_to_spec
from agent_dispatch.supervisor import Supervisor
from agent_dispatch.supervisor_registration import build_command
from tests._helpers import TEST_REPO
from tests.test_supervisor import OwnerResultQueue, QueueBackedClient


def _spawn(task: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    return True, {"session": "sess-1", "worktree": "wt-1"}


def _task(q: OwnerResultQueue, task_id: str) -> Task:
    task = q.get(task_id)
    assert task is not None
    return task


def _supervisor(q: OwnerResultQueue, reject: list[str] | None = None) -> Supervisor:
    client = cast(DispatchClient, QueueBackedClient(q))
    return Supervisor(client, spawn_fn=_spawn, repo=TEST_REPO, max_concurrent=5, reject_labels=reject)


def test_spec_and_command_carry_reject_labels() -> None:
    decl = load_declaration({"name": "general", "filters": {"reject": {"task-type": ["host-health"]}}})
    assert declaration_to_spec(decl)["reject_labels"] == ["host-health"]
    command = build_command(declaration_to_registration(decl, machine="host-a"), python="PY")
    assert command[command.index("--reject-label") + 1] == "host-health"
    assert build_parser().parse_args(decl.to_supervise_args()).reject_label == ["host-health"]


def test_reject_label_tasks_are_not_claimed(tmp_path: Path) -> None:
    q = OwnerResultQueue(tmp_path / "tasks.db")
    rejected = q.create("rejected", labels=["host-health"])
    mixed = q.create("rejected among others", labels=["general", "host-health"])
    plain = q.create("plain")
    other = q.create("other", labels=["general"])

    assert set(_supervisor(q, ["host-health"]).poll_once()) == {plain.id, other.id}
    assert _task(q, rejected.id).status == Status.QUEUED
    assert _task(q, mixed.id).status == Status.QUEUED


def test_reject_label_blocks_only_new_claims(tmp_path: Path) -> None:
    q = OwnerResultQueue(tmp_path / "tasks.db")
    held = q.create("already ours", labels=["host-health"])
    sup = _supervisor(q)
    assert sup.poll_once() == [held.id]
    sup.reject_labels = {"host-health"}  # the lane later gains the reject label
    fresh = q.create("fresh", labels=["host-health"])

    assert sup._matches_pool(asdict(_task(q, held.id)))
    assert sup.poll_once() == []
    assert _task(q, fresh.id).status == Status.QUEUED
