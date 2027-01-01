"""Regression tests for stranded handle-less RELEASING recovery and doctor checks."""

from __future__ import annotations

import json
import subprocess
from typing import Any, cast

import pytest

from agent_dispatch import doctor
from agent_dispatch.client import DispatchClient
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.queue_records import SpawnState
from agent_dispatch.spawn_releasing_recovery import STRANDED_RELEASING_TIMEOUT_SECONDS
from agent_dispatch.supervisor import Supervisor
from tests import test_pool_placement as placement_controls
from tests._helpers import RepoDefaultingQueue
from tests.test_pool_placement import place, pool, publish, task
from tests.test_supervisor import QueueBackedClient

q = placement_controls.q


@pytest.mark.parametrize("present,expected", [(True, 0), (None, 0), (False, 1)])
def test_pool_releasing_recovers_only_on_positive_creating_host_absence(
    q: TaskQueue, present: bool | None, expected: int,
) -> None:
    publish(q, pool())
    requested = task(q, exclusive_key="shared")
    reserved, _ = place(q, requested)
    q.record_spawn_worktree(
        reserved.key,
        "wt-missing",
        ownership="created",
        execution_machine="host-a",
        creating_host="host-a",
        driver="cli",
        allocation_project="repo-a",
    )
    q.request_spawn_release(reserved.key)
    client = cast(DispatchClient, QueueBackedClient(cast(RepoDefaultingQueue, q)))
    probed: list[tuple[str, str | None]] = []

    def probe(worktree: str, project: str | None) -> bool | None:
        probed.append((worktree, project))
        return present

    supervisor = Supervisor(
        client,
        machine="host-a",
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        worktree_directory_present_fn=probe,
    )
    assert supervisor.recover_stranded_releasing_reservations(now=701) == expected
    assert probed == [("wt-missing", "repo-a")]
    current = q.get_reservation(reserved.key)
    assert current is not None
    if expected:
        assert current.state == SpawnState.FAILED
        assert place(q, task(q, exclusive_key="shared"))[1]
    else:
        assert current.state == SpawnState.RELEASING


def test_pool_releasing_never_retires_across_different_creating_host(q: TaskQueue) -> None:
    publish(q, pool())
    requested = task(q)
    reserved, _ = place(q, requested)
    q.record_spawn_worktree(
        reserved.key,
        "wt-remote",
        ownership="created",
        execution_machine="host-a",
        creating_host="host-a",
        driver="cli",
        allocation_project="repo-a",
    )
    q.request_spawn_release(reserved.key)
    client = cast(DispatchClient, QueueBackedClient(cast(RepoDefaultingQueue, q)))
    supervisor = Supervisor(
        client,
        machine="host-b",
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        worktree_directory_present_fn=lambda _wt, _proj: False,
    )
    assert supervisor.recover_stranded_releasing_reservations(now=701) == 0
    current = q.get_reservation(reserved.key)
    assert current is not None and current.state == SpawnState.RELEASING


@pytest.mark.parametrize("concluded,expected", [(True, 1), (False, 0)])
def test_unbound_concluded_releasing_recovers_without_matching_pool_labels(
    q: TaskQueue, concluded: bool, expected: int,
) -> None:
    created = q.create("abandoned cli task", repo="example", labels=["unmatched-label"])
    assert isinstance(created, Task)
    reserved, _ = q.reserve_spawn(created.id, reserved_by="cli:deadbeef")
    q.request_spawn_release(reserved.key, detail="embody exited 1")
    if concluded:
        q.abandon(created.id, permitted=True, reason="no longer needed")
    client = cast(DispatchClient, QueueBackedClient(cast(RepoDefaultingQueue, q)))
    supervisor = Supervisor(
        client,
        labels=["pool-label"],
        spawn_fn=lambda _: pytest.fail("must not spawn"),
    )
    assert supervisor.recover_stranded_releasing_reservations(now=701) == expected
    current = q.get_reservation(reserved.key)
    assert current is not None
    assert current.state == (SpawnState.FAILED if expected else SpawnState.RELEASING)


def test_resolve_worktree_passes_allocation_project(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[list[str]] = []

    class _Proc:
        returncode = 0
        stdout = json.dumps({"worktrees": []})

    monkeypatch.setattr(doctor, "agent_worktrees_launch_prefix", lambda: ["agent-worktrees"])

    def _fake_run(argv: list[str], **_kw: object) -> _Proc:
        captured.append(list(argv))
        return _Proc()

    monkeypatch.setattr(subprocess, "run", _fake_run)
    sample: dict[str, Any] = {
        "id": "t-1",
        "status": "queued",
        "owner": None,
        "spawn_reservation": {
            "key": "k-1",
            "worktree": "wt-gone",
            "allocation_project": "repo-a",
        },
    }
    diag = doctor.diagnose(sample)
    assert diag.verdict == doctor.REPAIRABLE_VERDICT
    assert captured == [
        [
            "agent-worktrees",
            "--project",
            "repo-a",
            "list",
            "--json",
            "--all",
            "--worktree-id",
            "wt-gone",
        ]
    ]


def test_diagnose_aged_handleless_releasing_reports_stranded_when_worktree_unknown() -> None:
    sample: dict[str, Any] = {
        "id": "t-1",
        "status": "queued",
        "owner": None,
        "spawn_reservation": {
            "key": "k-1",
            "worktree": "wt-unknown",
            "state": "releasing",
            "session_handle": None,
            "updated_at": 100.0,
            "detail": "pool claim exhausted: startup_timeout",
        },
    }
    fresh = doctor.diagnose(sample, now=200.0, resolve=lambda _wt: None)
    assert fresh.verdict == "healthy"
    aged = doctor.diagnose(
        sample,
        now=100.0 + STRANDED_RELEASING_TIMEOUT_SECONDS,
        resolve=lambda _wt: None,
    )
    assert aged.verdict == doctor.STRANDED_RELEASING_VERDICT
    assert "startup_timeout" in aged.detail


def test_diagnose_many_repairs_queued_task_with_confirmed_absent_releasing_worktree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        doctor, "resolve_worktree", lambda _wt, **_k: {"status": "absent"},
    )
    queued_task: dict[str, Any] = {
        "id": "t-1",
        "status": "queued",
        "owner": None,
        "spawn_reservation": {
            "key": "k-1",
            "worktree": "wt-gone",
            "state": "releasing",
        },
    }

    class _Client:
        def __init__(self) -> None:
            self.fail_calls: list[tuple[str, bool, bool]] = []

        def fail_spawn(
            self,
            key: str,
            *,
            detail: str | None = None,
            force: bool = False,
            confirmed_absent: bool = False,
            **_kw: object,
        ) -> dict[str, Any]:
            self.fail_calls.append((key, force, confirmed_absent))
            return {"state": "failed"}

        def yield_task(self, *_a: object, **_k: object) -> dict[str, Any]:
            raise AssertionError("must not yield an already-queued task")

        def release(self, *_a: object, **_k: object) -> dict[str, Any]:
            raise AssertionError("must not release an already-queued task")

    client = _Client()
    payload = doctor.diagnose_many(
        cast(DispatchClient, client), [queued_task], repair_orphaned=True,
    )
    assert payload["diagnoses"][0]["verdict"] == doctor.REPAIRABLE_VERDICT
    assert client.fail_calls == [("k-1", True, True)]
    assert payload["repaired"][0]["reservation"] == {"state": "failed"}
    assert "skipped" in payload["repaired"][0]["task"]
