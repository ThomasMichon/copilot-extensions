"""Regression tests for stranded handle-less RELEASING recovery and doctor checks."""

from __future__ import annotations

import builtins
from dataclasses import asdict
import json
import subprocess
from typing import Any, cast

from fastapi.testclient import TestClient
import pytest

from agent_dispatch import doctor
from agent_dispatch.__main__ import build_parser
from agent_dispatch.client import DispatchClient, DispatchError
from agent_dispatch.coordinator import create_app
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.queue_records import SpawnState, Status, TaskError
from agent_dispatch.spawn_releasing_recovery import STRANDED_RELEASING_TIMEOUT_SECONDS
from agent_dispatch.supervisor import Supervisor
from agent_dispatch.task_query_cli import _cmd_doctor
from tests import test_pool_placement as placement_controls
from tests._helpers import RepoDefaultingQueue
from tests.test_pool_placement import place, pool, publish, task
from tests.test_supervisor import QueueBackedClient

q = placement_controls.q


class _AtomicQueueClient(QueueBackedClient):
    """Queue-backed test client forwarding atomic retire_spawn and task_status filters."""

    def __init__(self, queue: TaskQueue) -> None:
        super().__init__(cast(RepoDefaultingQueue, queue))
        self.list_reservation_calls: list[dict[str, Any]] = []

    def get(self, task_id: str) -> dict[str, Any]:
        task_obj = self._q.get(task_id)
        if task_obj is None:
            raise DispatchError(404, f"no such task: {task_id}")
        data = asdict(task_obj)
        reservations = self._q.list_reservations(task_id=task_id, limit=1)
        data["spawn_reservation"] = asdict(reservations[0]) if reservations else None
        return data

    def list_reservations(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.list_reservation_calls.append(dict(kwargs))
        task_status = kwargs.get("task_status")
        if isinstance(task_status, str) and "," in task_status:
            kwargs = {
                **kwargs,
                "task_status": [s.strip() for s in task_status.split(",") if s.strip()],
            }
        return [asdict(r) for r in self._q.list_reservations(**kwargs)]

    def retire_spawn(
        self,
        key: str,
        *,
        exact_absence: bool,
        detail: str | None = None,
        conclusion_state: str | None = None,
        conclusion_detail: str | None = None,
        expected_worktree: str | None = None,
        expected_startup_revision: int | None = None,
        require_no_native: bool = False,
    ) -> dict[str, Any]:
        try:
            return asdict(
                self._q.retire_spawn(
                    key,
                    exact_absence=exact_absence,
                    detail=detail,
                    conclusion_state=conclusion_state,
                    conclusion_detail=conclusion_detail,
                    expected_worktree=expected_worktree,
                    expected_startup_revision=expected_startup_revision,
                    require_no_native=require_no_native,
                )
            )
        except TaskError as exc:
            raise DispatchError(409, str(exc)) from exc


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
    client = cast(DispatchClient, _AtomicQueueClient(q))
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


def test_late_startup_return_during_worktree_probe_blocks_handleless_retirement(
    q: TaskQueue,
) -> None:
    """A late record_spawn(startup_complete=True) publishing a live handle during the
    worktree probe must cause atomic retire_spawn(require_no_native=True) to fail
    closed rather than freeing capacity while the session remains live."""
    publish(q, pool())
    requested = task(q, exclusive_key="shared")
    reserved, _ = place(q, requested)
    q.record_spawn_worktree(
        reserved.key,
        "wt-raced",
        ownership="created",
        execution_machine="host-a",
        creating_host="host-a",
        driver="cli",
        allocation_project="repo-a",
    )
    q.request_spawn_release(reserved.key)

    def racing_probe(_worktree: str, _project: str | None) -> bool | None:
        q.record_spawn(
            reserved.key,
            session_handle="live-late-session",
            worktree="wt-raced",
            startup_complete=True,
            startup_revision=1,
        )
        return False

    client = cast(DispatchClient, _AtomicQueueClient(q))
    supervisor = Supervisor(
        client,
        machine="host-a",
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        worktree_directory_present_fn=racing_probe,
    )
    assert supervisor.recover_stranded_releasing_reservations(now=701) == 0
    current = q.get_reservation(reserved.key)
    assert current is not None
    assert current.state == SpawnState.RELEASING
    assert current.session_handle == "live-late-session"
    with pytest.raises(TaskError, match="capacity"):
        place(q, task(q))
    http = TestClient(create_app(q))
    resp = http.post(
        f"/spawn-reservations/{reserved.key}/retire",
        json={
            "exact_absence": True,
            "expected_worktree": "wt-raced",
            "expected_startup_revision": 1,
            "require_no_native": True,
        },
    )
    assert resp.status_code == 409
    assert "handle or native identity" in resp.json()["detail"]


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
    client = cast(DispatchClient, _AtomicQueueClient(q))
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
    atomic_client = _AtomicQueueClient(q)
    supervisor = Supervisor(
        cast(DispatchClient, atomic_client),
        labels=["pool-label"],
        spawn_fn=lambda _: pytest.fail("must not spawn"),
    )
    assert supervisor.recover_stranded_releasing_reservations(now=701) == expected
    concluded_scans = [
        call for call in atomic_client.list_reservation_calls
        if call.get("task_status") == ",".join(sorted(Status.CONCLUDED))
    ]
    assert len(concluded_scans) == 1
    assert concluded_scans[0]["limit"] == 200
    current = q.get_reservation(reserved.key)
    assert current is not None
    assert current.state == (SpawnState.FAILED if expected else SpawnState.RELEASING)


def test_resolve_worktree_passes_allocation_project_and_other_platforms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
            "creating_host": "host-a",
            "execution_machine": "host-a",
        },
    }
    diag = doctor.diagnose(sample, local_machine="host-a")
    assert diag.verdict == doctor.REPAIRABLE_VERDICT
    assert captured == [
        [
            "agent-worktrees",
            "--project",
            "repo-a",
            "list",
            "--json",
            "--all",
            "--include-other-platforms",
            "--worktree-id",
            "wt-gone",
        ]
    ]


def test_diagnose_refuses_local_absence_for_cross_host_reservation() -> None:
    sample: dict[str, Any] = {
        "id": "t-1",
        "status": "queued",
        "owner": None,
        "spawn_reservation": {
            "key": "k-remote",
            "worktree": "wt-remote",
            "state": "releasing",
            "session_handle": None,
            "updated_at": 100.0,
            "creating_host": "host-remote",
            "execution_machine": "host-remote",
            "detail": "pool claim exhausted: startup_timeout",
        },
    }
    probed: list[str] = []

    def _local_probe(wt: str) -> dict[str, Any] | None:
        probed.append(wt)
        return {"status": "absent"}

    diag = doctor.diagnose(
        sample,
        now=100.0 + STRANDED_RELEASING_TIMEOUT_SECONDS,
        resolve=_local_probe,
        local_machine="host-local",
    )
    assert probed == []
    assert diag.verdict == doctor.STRANDED_RELEASING_VERDICT
    assert diag.verdict != doctor.REPAIRABLE_VERDICT


def test_cli_doctor_sweep_finds_and_repairs_queued_releasing_reservation(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    queued_task: dict[str, Any] = {
        "id": "t-queued",
        "status": "queued",
        "owner": None,
        "spawn_reservation": {
            "key": "k-rel",
            "worktree": "wt-gone",
            "state": "releasing",
            "creating_host": "host-a",
            "execution_machine": "host-a",
        },
    }

    class _SweepClient:
        def __init__(self) -> None:
            self.fail_calls: list[tuple[str, bool, bool]] = []

        def __enter__(self) -> _SweepClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def list(self, **_kw: object) -> builtins.list[dict[str, Any]]:
            return []

        def list_reservations(self, **kw: Any) -> builtins.list[dict[str, Any]]:
            if kw.get("state") == SpawnState.RELEASING:
                return [{"key": "k-rel", "task_id": "t-queued", "state": "releasing"}]
            return []

        def get(self, task_id: str) -> dict[str, Any]:
            assert task_id == "t-queued"
            return queued_task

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

        def health(self) -> dict[str, Any]:
            return {}

    fake = _SweepClient()
    monkeypatch.setattr("agent_dispatch.__main__._client", lambda _args: fake)
    monkeypatch.setattr("agent_dispatch.__main__._scope_repo", lambda _args: "example")
    monkeypatch.setattr(doctor, "_default_local_machine", lambda: "host-a")
    monkeypatch.setattr(doctor, "resolve_worktree", lambda _wt, **_k: {"status": "absent"})

    rc = _cmd_doctor(build_parser().parse_args(["doctor", "--repair"]))
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["examined"] == 1
    assert out["diagnoses"][0]["verdict"] == doctor.REPAIRABLE_VERDICT
    assert out["repaired"][0]["reservation"] == {"state": "failed"}
    assert fake.fail_calls == [("k-rel", True, True)]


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


@pytest.mark.parametrize("raw_worktrees", ["not-a-list", {"id": "wt-1"}, 42])
def test_resolve_worktree_returns_none_for_malformed_non_list_payload(
    monkeypatch: pytest.MonkeyPatch, raw_worktrees: object,
) -> None:
    class _Proc:
        returncode = 0
        stdout = json.dumps({"worktrees": raw_worktrees})

    monkeypatch.setattr(doctor, "agent_worktrees_launch_prefix", lambda: ["agent-worktrees"])
    monkeypatch.setattr(subprocess, "run", lambda _argv, **_kw: _Proc())
    assert doctor.resolve_worktree("wt-1", project="repo-a") is None


def test_doctor_repair_queued_pool_releasing_closes_startup_and_frees_capacity(
    q: TaskQueue, monkeypatch: pytest.MonkeyPatch,
) -> None:
    publish(q, pool())
    requested = task(q, exclusive_key="shared")
    reserved, _ = place(q, requested)
    q.record_spawn_worktree(
        reserved.key,
        "wt-gone",
        ownership="created",
        execution_machine="host-a",
        creating_host="host-a",
        driver="cli",
        allocation_project="repo-a",
    )
    q.request_spawn_release(reserved.key)
    with q._connect() as conn:
        conn.execute("UPDATE tasks SET status = 'queued' WHERE id = ?", (requested.id,))
        conn.commit()
    atomic_client = _AtomicQueueClient(q)
    queued_task = atomic_client.get(requested.id)
    assert queued_task["status"] == "queued"
    monkeypatch.setattr(doctor, "_default_local_machine", lambda: "host-a")
    monkeypatch.setattr(doctor, "_default_worktree_directory_present", lambda _wt, **_k: False)
    monkeypatch.setattr(doctor, "resolve_worktree", lambda _wt, **_k: {"status": "absent"})

    payload = doctor.diagnose_many(
        cast(DispatchClient, atomic_client), [queued_task], repair_orphaned=True,
    )
    assert payload["diagnoses"][0]["verdict"] == doctor.REPAIRABLE_VERDICT
    assert payload["repaired"][0]["reservation"] == {"state": "failed"}
    after = q.get_reservation(reserved.key)
    assert after is not None and after.state == SpawnState.FAILED and after.startup_fenced
    assert place(q, task(q, exclusive_key="shared"))[1]


def test_client_refuses_guarded_handleless_retire_against_old_coordinator() -> None:
    """New client against an older coordinator lacking guarded_handleless_retire_versions
    must fail closed with HTTP 426 before ever posting to /retire."""
    import httpx
    from agent_dispatch.queue_pool_placement import pool_placement_contract

    older_contract = {
        k: v for k, v in pool_placement_contract().items()
        if k != "guarded_handleless_retire_versions"
    }
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path == "/pool-placements/contract":
            return httpx.Response(200, json=older_contract)
        raise AssertionError(f"must not call {request.url.path} on unsupported coordinator")

    client = DispatchClient("http://127.0.0.1:9999", token="tok")
    client._http = httpx.Client(base_url="http://127.0.0.1:9999", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(DispatchError) as exc_info:
            client.retire_spawn(
                "dispatch-task:t-1:1",
                exact_absence=True,
                expected_worktree="wt-1",
                expected_startup_revision=1,
                require_no_native=True,
            )
        assert exc_info.value.status_code == 426
        assert "guarded_handleless_retire_versions" in str(exc_info.value)
        assert seen_paths == ["/pool-placements/contract"]
    finally:
        client.close()


def test_concluded_releasing_cursor_reaches_row_behind_200_retained_rows(
    q: TaskQueue,
) -> None:
    """Cursor progression guarantees an older recoverable unbound concluded row
    behind 200 newer retained handle-carrying rows is reached and recovered."""
    older = q.create("older abandoned task", repo="example", labels=["unmatched"])
    assert isinstance(older, Task)
    older_res, _ = q.reserve_spawn(older.id, reserved_by="cli:older", now=10.0)
    q.request_spawn_release(older_res.key, detail="embody exited 1", now=11.0)
    q.abandon(older.id, permitted=True, reason="obsolete", now=12.0)

    for idx in range(200):
        newer = q.create(f"retained {idx}", repo="example", labels=["unmatched"])
        assert isinstance(newer, Task)
        res, _ = q.reserve_spawn(newer.id, reserved_by="cli:newer", now=100.0 + idx)
        q.record_spawn(res.key, session_handle=f"live-{idx}", now=100.0 + idx)
        q.request_spawn_release(res.key, now=100.0 + idx)
        q.abandon(newer.id, permitted=True, reason="done", now=100.0 + idx)

    atomic_client = _AtomicQueueClient(q)
    supervisor = Supervisor(
        cast(DispatchClient, atomic_client),
        labels=["pool-label"],
        spawn_fn=lambda _: pytest.fail("must not spawn"),
    )
    # Cycle 1 inspects the 200 newest retained rows and advances the cursor.
    assert supervisor.recover_stranded_releasing_reservations(now=1000.0) == 0
    still = q.get_reservation(older_res.key)
    assert still is not None and still.state == SpawnState.RELEASING
    # Cycle 2 continues from the cursor, reaches row #201, and recovers it.
    assert supervisor.recover_stranded_releasing_reservations(now=1000.0) == 1
    recovered = q.get_reservation(older_res.key)
    assert recovered is not None and recovered.state == SpawnState.FAILED


def test_doctor_repair_terminal_task_with_dead_handle_clears_releasing_with_full_client(
    q: TaskQueue, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concluded task whose RELEASING reservation carries a dead session_handle
    and confirmed-gone worktree must still clear via fail_spawn(force=True,
    confirmed_absent=True) even when the client exposes get_reservation/retire_spawn."""
    created = q.create("done task", repo="example", exclusive_key="done-key")
    assert isinstance(created, Task)
    reserved, _ = q.reserve_spawn(created.id, reserved_by="cli:done")
    q.record_spawn(
        reserved.key,
        session_handle="dead-native-handle",
        worktree="wt-dead",
        startup_complete=True,
        startup_revision=1,
    )
    q.request_spawn_release(reserved.key, detail="worker exited")
    q.abandon(created.id, permitted=True, reason="finished")

    atomic_client = _AtomicQueueClient(q)
    terminal_task = atomic_client.get(created.id)
    assert terminal_task["status"] == Status.ABANDONED
    monkeypatch.setattr(doctor, "_default_local_machine", lambda: "host-a")
    monkeypatch.setattr(doctor, "resolve_worktree", lambda _wt, **_k: {"status": "absent"})

    payload = doctor.diagnose_many(
        cast(DispatchClient, atomic_client), [terminal_task], repair_orphaned=True,
    )
    assert payload["diagnoses"][0]["verdict"] == doctor.REPAIRABLE_VERDICT
    assert payload["repaired"][0]["reservation"] == {"state": "failed"}
    after = q.get_reservation(reserved.key)
    assert after is not None and after.state == SpawnState.FAILED


def test_pool_releasing_refuses_conflicting_execution_machine(q: TaskQueue) -> None:
    publish(q, pool(machine="host-b"))
    requested = task(q)
    reserved, _ = place(q, requested)
    q.record_spawn_worktree(
        reserved.key,
        "wt-remote-exec",
        ownership="created",
        execution_machine="host-b",
        creating_host="host-a",
        driver="cli",
        allocation_project="repo-a",
    )
    q.request_spawn_release(reserved.key)
    client = cast(DispatchClient, _AtomicQueueClient(q))
    probed: list[tuple[str, str | None]] = []

    def probe(wt: str, proj: str | None) -> bool:
        probed.append((wt, proj))
        return False

    supervisor = Supervisor(
        client,
        machine="host-a",
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        worktree_directory_present_fn=probe,
    )
    assert supervisor.recover_stranded_releasing_reservations(now=701) == 0
    assert probed == []
    current = q.get_reservation(reserved.key)
    assert current is not None and current.state == SpawnState.RELEASING


def test_doctor_repair_refuses_queued_task_whose_reservation_is_reserving(
    q: TaskQueue, monkeypatch: pytest.MonkeyPatch,
) -> None:
    publish(q, pool())
    requested = task(q, exclusive_key="shared")
    reserved, _ = place(q, requested)
    q.record_spawn_worktree(
        reserved.key,
        "wt-launching",
        ownership="created",
        execution_machine="host-a",
        creating_host="host-a",
        driver="cli",
        allocation_project="repo-a",
    )
    with q._connect() as conn:
        conn.execute("UPDATE tasks SET status = 'queued' WHERE id = ?", (requested.id,))
        conn.commit()
    atomic_client = _AtomicQueueClient(q)
    queued_task = atomic_client.get(requested.id)
    monkeypatch.setattr(doctor, "_default_local_machine", lambda: "host-a")
    monkeypatch.setattr(doctor, "resolve_worktree", lambda _wt, **_k: {"status": "absent"})

    payload = doctor.diagnose_many(
        cast(DispatchClient, atomic_client), [queued_task], repair_orphaned=True,
    )
    assert payload["diagnoses"][0]["verdict"] == doctor.REPAIRABLE_VERDICT
    assert "error" in payload["repaired"][0]["reservation"]
    still = q.get_reservation(reserved.key)
    assert still is not None and still.state == SpawnState.RESERVING


def test_unbound_concluded_releasing_refuses_cross_host_reservation(q: TaskQueue) -> None:
    created = q.create(
        "remote abandoned cli task", repo="example", labels=["unmatched"], exclusive_key="rem-key",
    )
    assert isinstance(created, Task)
    reserved, _ = q.reserve_spawn(created.id, reserved_by="cli:remote")
    q.record_spawn_worktree(
        reserved.key,
        "wt-remote-cli",
        ownership="created",
        creating_host="host-remote",
        execution_machine="host-remote",
        driver="cli",
    )
    q.request_spawn_release(reserved.key, detail="embody exited 1")
    q.abandon(created.id, permitted=True, reason="obsolete")

    atomic_client = _AtomicQueueClient(q)
    supervisor = Supervisor(
        cast(DispatchClient, atomic_client),
        machine="host-local",
        labels=["pool-label"],
        spawn_fn=lambda _: pytest.fail("must not spawn"),
    )
    assert supervisor.recover_stranded_releasing_reservations(now=701) == 0
    still = q.get_reservation(reserved.key)
    assert still is not None and still.state == SpawnState.RELEASING


@pytest.mark.parametrize("avail_status", ["advisory", "stale"])
def test_supervisor_recovery_retains_pool_releasing_on_advisory_or_stale_envelope(
    q: TaskQueue, monkeypatch: pytest.MonkeyPatch, avail_status: str,
) -> None:
    from agent_dispatch import tracking

    publish(q, pool())
    requested = task(q, exclusive_key="shared")
    reserved, _ = place(q, requested)
    q.record_spawn_worktree(
        reserved.key,
        "wt-maybe-live",
        ownership="created",
        execution_machine="host-a",
        creating_host="host-a",
        driver="cli",
        allocation_project="repo-a",
    )
    q.request_spawn_release(reserved.key)

    class _Proc:
        returncode = 0
        stdout = json.dumps({"availability": {"status": avail_status}, "worktrees": []})

    monkeypatch.setattr(tracking, "run_agent_worktrees_capture", lambda *_a, **_k: _Proc())
    client = cast(DispatchClient, _AtomicQueueClient(q))
    supervisor = Supervisor(
        client,
        machine="host-a",
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        worktree_directory_present_fn=lambda wt, proj: tracking.worktree_directory_present(
            wt, project=proj,
        ),
    )
    assert supervisor.recover_stranded_releasing_reservations(now=701) == 0
    still = q.get_reservation(reserved.key)
    assert still is not None and still.state == SpawnState.RELEASING


@pytest.mark.parametrize("avail_status", ["advisory", "stale"])
def test_doctor_repair_retains_queued_releasing_on_advisory_or_stale_envelope(
    q: TaskQueue, monkeypatch: pytest.MonkeyPatch, avail_status: str,
) -> None:
    publish(q, pool())
    requested = task(q, exclusive_key="shared")
    reserved, _ = place(q, requested)
    q.record_spawn_worktree(
        reserved.key,
        "wt-maybe-live",
        ownership="created",
        execution_machine="host-a",
        creating_host="host-a",
        driver="cli",
        allocation_project="repo-a",
    )
    q.request_spawn_release(reserved.key)
    with q._connect() as conn:
        conn.execute("UPDATE tasks SET status = 'queued' WHERE id = ?", (requested.id,))
        conn.commit()

    class _Proc:
        returncode = 0
        stdout = json.dumps({"availability": {"status": avail_status}, "worktrees": []})

    monkeypatch.setattr(doctor, "_default_local_machine", lambda: "host-a")
    monkeypatch.setattr(doctor, "agent_worktrees_launch_prefix", lambda: ["agent-worktrees"])
    monkeypatch.setattr(subprocess, "run", lambda _argv, **_kw: _Proc())

    atomic_client = _AtomicQueueClient(q)
    queued_task = atomic_client.get(requested.id)
    payload = doctor.diagnose_many(
        cast(DispatchClient, atomic_client), [queued_task], repair_orphaned=True,
    )
    assert payload["diagnoses"][0]["verdict"] != doctor.REPAIRABLE_VERDICT
    assert payload["repaired"] == []
    still = q.get_reservation(reserved.key)
    assert still is not None and still.state == SpawnState.RELEASING


@pytest.mark.parametrize("wt_status", ["finalized", "orphaned"])
def test_doctor_repair_refuses_queued_pool_releasing_when_directory_still_present(
    q: TaskQueue, monkeypatch: pytest.MonkeyPatch, wt_status: str,
) -> None:
    publish(q, pool())
    requested = task(q, exclusive_key="shared")
    reserved, _ = place(q, requested)
    q.record_spawn_worktree(
        reserved.key,
        "wt-still-on-disk",
        ownership="created",
        execution_machine="host-a",
        creating_host="host-a",
        driver="cli",
        allocation_project="repo-a",
    )
    q.request_spawn_release(reserved.key)
    with q._connect() as conn:
        conn.execute("UPDATE tasks SET status = 'queued' WHERE id = ?", (requested.id,))
        conn.commit()
    atomic_client = _AtomicQueueClient(q)
    queued_task = atomic_client.get(requested.id)
    monkeypatch.setattr(doctor, "_default_local_machine", lambda: "host-a")
    monkeypatch.setattr(doctor, "resolve_worktree", lambda _wt, **_k: {"status": wt_status})
    monkeypatch.setattr(doctor, "_default_worktree_directory_present", lambda _wt, **_k: True)

    payload = doctor.diagnose_many(
        cast(DispatchClient, atomic_client), [queued_task], repair_orphaned=True,
    )
    assert payload["diagnoses"][0]["verdict"] == doctor.REPAIRABLE_VERDICT
    assert "error" in payload["repaired"][0]["reservation"]
    still = q.get_reservation(reserved.key)
    assert still is not None and still.state == SpawnState.RELEASING and not still.startup_fenced


def test_supervisor_recovery_catches_transport_error_on_retire_spawn(q: TaskQueue) -> None:
    import httpx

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

    class _FlakyClient(_AtomicQueueClient):
        def retire_spawn(self, *_a: Any, **_k: Any) -> dict[str, Any]:
            raise httpx.ConnectTimeout("transient timeout")

    supervisor = Supervisor(
        cast(DispatchClient, _FlakyClient(q)),
        machine="host-a",
        spawn_fn=lambda _: pytest.fail("must not spawn"),
        worktree_directory_present_fn=lambda _wt, _proj: False,
    )
    assert supervisor.recover_stranded_releasing_reservations(now=701) == 0
    still = q.get_reservation(reserved.key)
    assert still is not None and still.state == SpawnState.RELEASING
