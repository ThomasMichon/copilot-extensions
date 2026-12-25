"""Exact creator reconciliation without weakening task or request ownership."""

from __future__ import annotations

import json
import threading
from dataclasses import asdict
from types import SimpleNamespace
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest

from agent_dispatch import handoff_claim_release as release, procutil
from agent_dispatch.handoff_claim_binding import CONTRACT, bind_claim
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.queue_records import Status, TaskError
from tests._helpers import required


def _task(**changes: Any) -> dict[str, Any]:
    task = {
        "id": "T1", "labels": ["handoff"], "source": "context-handoff",
        "target_worktree": "wt-9", "target_machine": "box-1",
        "status": "abandoned", "attempts": 0, "owner": None,
        "owner_session_id": None, "started_at": None, "claimed_at": None,
        "handoff_claim": {
            "contract": CONTRACT, "machine": "box-1", "project": "creator",
            "worktree_id": "wt-9", "creation_nonce": "record-one",
            "claim_nonce": "claim-one", "kind": "task", "ref": "T1",
        },
    }
    return {**task, **changes}


@pytest.mark.parametrize("task,expected", [
    ({"labels": ["handoff"]}, True),
    ({"labels": [], "source": "context-handoff"}, True),
    ({"labels": ["review"]}, False),
    ({"source": None}, False),
    (None, False),
    ("not-a-dict", False),
])
def test_handoff_classification_remains_shared(task: Any, expected: bool) -> None:
    assert release.is_handoff_task(task) is expected


@pytest.fixture
def native(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls = []

    def capture(*args: Any, timeout: float) -> SimpleNamespace:
        calls.append(list(args))
        if args[:4] == ("--project", "creator", "claims", "binding"):
            result = {"claim_binding": _task()["handoff_claim"]}
        elif args[:4] == ("--project", "creator", "claims", "settle"):
            result = {"worktree_id": "wt-9", "ref": "T1", "disposition": "released"}
        else:
            assert args[0] == "cancel-handoff"
            result = {"cancelled": True}
        return SimpleNamespace(returncode=0, stdout=json.dumps(result), stderr="")

    monkeypatch.setattr(procutil, "run_agent_worktrees_capture", capture)
    return calls


def test_release_targets_recorded_project_and_both_incarnations(native: list[list[str]]) -> None:
    result = release._release_task_claim("T1", worktree="wt-9", task=_task())
    assert result == {"taskTerminal": True, "claimSettled": True}
    assert native == [
        ["--project", "creator", "claims", "binding", "T1", "--owner-ref", "box-1/creator/wt-9", "--json"],
        [
            "--project", "creator", "claims", "settle", "T1",
            "--owner-ref", "box-1/creator/wt-9", "--released",
            "--expected-record-nonce", "record-one", "--expected-claim-nonce", "claim-one",
            "--expected-kind", "task", "--json",
        ],
    ]


@pytest.mark.parametrize("changes", [
    {"status": "queued"}, {"status": "claimed"}, {"status": "started"},
    {"status": "suspended"}, {"status": "dead_letter"}, {"status": None},
    {"owner": "worker"}, {"owner_session_id": "session"},
    {"attempts": 1}, {"attempts": None}, {"claimed_at": 1.0}, {"started_at": 1.0},
    {"id": "other-task"},
])
def test_unknown_live_or_execution_bearing_abandonment_never_releases(native: list[list[str]], changes: dict[str, Any]) -> None:
    result = release._release_task_claim("T1", worktree="wt-9", task=_task(**changes))
    assert not result["taskTerminal"] and not result["claimSettled"]
    assert native == []


@pytest.mark.parametrize("changes", [
    {"handoff_claim": None}, {"handoff_claim": {}},
    {"handoff_claim": {**_task()["handoff_claim"], "project": "../other"}},
    {"handoff_claim": {**_task()["handoff_claim"], "ref": "other"}},
    {"target_worktree": "other"}, {"target_machine": "other"},
])
def test_unbound_or_contradictory_selector_never_falls_back_to_cwd(native: list[list[str]], changes: dict[str, Any]) -> None:
    result = release._release_task_claim("T1", worktree="wt-9", task=_task(**changes))
    assert result["taskTerminal"] and not result["claimSettled"]
    assert native == []


def test_completed_consumption_and_detached_affinity_keep_existing_closeout(native: list[list[str]]) -> None:
    task = _task(status="completed", attempts=1, owner="worker", target_worktree=None, affinity={"worktree": "wt-9"})
    assert release._release_task_claim("T1", worktree="wt-9", task=task)["claimSettled"]


@pytest.mark.parametrize("process", [
    None,
    SimpleNamespace(returncode=2, stdout="{}", stderr="unknown command"),
    SimpleNamespace(returncode=0, stdout="not-json", stderr=""),
    SimpleNamespace(returncode=0, stdout='{"claim_binding": null}', stderr=""),
])
def test_unavailable_or_prior_native_owner_is_explicitly_pending_without_write(monkeypatch: pytest.MonkeyPatch, process: SimpleNamespace | None) -> None:
    calls: list[tuple[str, ...]] = []

    def capture(*args: str, timeout: float) -> SimpleNamespace | None:
        calls.append(args)
        return process

    monkeypatch.setattr(
        procutil, "run_agent_worktrees_capture",
        capture,
    )
    result = release._release_task_claim("T1", worktree="wt-9", task=_task())
    assert result["taskTerminal"] and not result["claimSettled"] and result["claimNote"]
    assert len(calls) == 1 and calls[0][:4] == ("--project", "creator", "claims", "binding")


def test_legacy_owner_reply_in_another_project_never_binds_or_settles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = queue.create(
        "handoff", repo="https://github.com/example/project", status=Status.PROPOSED,
        labels=["handoff"], target_worktree="wt-9", target_machine="box-1",
    )
    assert isinstance(task, Task)
    queue.abandon(task.id, permitted=True)
    calls: list[tuple[str, ...]] = []

    def capture(*args: str, timeout: float) -> SimpleNamespace:
        calls.append(args)
        binding = {**_task()["handoff_claim"], "project": "coordinator", "ref": task.id}
        return SimpleNamespace(returncode=0, stdout=json.dumps({"claim_binding": binding}), stderr="")

    monkeypatch.setattr(procutil, "run_agent_worktrees_capture", capture)
    with pytest.raises(TaskError, match="differs from the qualified owner"):
        release.reconcile_claim(queue, task.id, owner_ref="box-1/creator/wt-9")
    assert calls == [(
        "--project", "creator", "claims", "binding", task.id,
        "--owner-ref", "box-1/creator/wt-9", "--apply", "--json",
    )]
    assert required(queue.get(task.id)).handoff_claim is None


@pytest.mark.parametrize("target,here,cancels", [
    ("box-1", "box-1", True), ("BOX-1", "box-1", True),
    ("box-2", "box-1", False), ("box-2", None, False), (None, None, True),
])
def test_background_cancellation_is_local_and_owner_qualified(monkeypatch: pytest.MonkeyPatch, native: list[list[str]], target: str | None, here: str | None, cancels: bool) -> None:
    task = _task(target_machine=target)
    if target and target.casefold() == "box-2":
        task["handoff_claim"] = {**task["handoff_claim"], "machine": target}
    monkeypatch.setattr(release, "_this_machine", lambda: here)
    release._release_in_background(
        "T1", target, worktree="wt-9", timeout=1, cancel_pending=True, task=task,
    )
    cancellations = [args for args in native if args[0] == "cancel-handoff"]
    assert bool(cancellations) is cancels
    if cancels:
        assert cancellations == [[
            "cancel-handoff", "--owner-ref", "box-1/creator/wt-9",
            "--expected-record-nonce", "record-one", "--token", "T1",
        ]]


def test_release_is_nonblocking_and_rechecks_actual_queue_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = queue.create(
        "handoff", repo="https://github.com/example/project",
        labels=["handoff"], source="context-handoff", target_worktree="wt-9",
    )
    assert isinstance(task, Task)
    snapshot = asdict(queue.abandon(task.id, permitted=True))
    entered, finish, done = threading.Event(), threading.Event(), threading.Event()
    seen = []

    def capture(
        task_id: str, *, worktree: str | None, timeout: float, task: Any, queue: Any = None,
    ) -> dict[str, Any]:
        seen.append((task_id, task["status"], threading.current_thread() is threading.main_thread()))
        entered.set()
        finish.wait(2)
        done.set()
        return {"taskTerminal": False, "claimSettled": False}

    monkeypatch.setattr(release, "_release_task_claim", capture)
    release.release_if_handoff({**snapshot, "status": "queued"}, queue=queue)
    try:
        assert entered.wait(1)
        assert not done.is_set()
        assert seen == [(task.id, Status.ABANDONED, False)]
    finally:
        finish.set()
        assert done.wait(2)


def test_nonhandoffs_or_missing_ids_do_not_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        threading, "Thread", lambda *args, **kwargs: pytest.fail("unrelated task spawned a release"),
    )
    for task in (None, {"id": "ordinary", "labels": []}, {"labels": ["handoff"]}):
        release.release_if_handoff(task)


def test_binding_is_durable_immutable_and_does_not_change_task_custody(tmp_path: Path) -> None:
    path = tmp_path / "tasks.db"
    queue = TaskQueue(path)
    task = queue.create(
        "handoff", repo="https://github.com/example/project", status=Status.PROPOSED,
        labels=["handoff"], target_worktree="wt-9", target_machine="box-1",
    )
    assert isinstance(task, Task)
    binding = {**_task()["handoff_claim"], "ref": task.id}
    bound = bind_claim(queue, task.id, binding)
    assert bound.status == Status.PROPOSED and bound.owner is None and bound.attempts == 0
    assert required(TaskQueue(path).get(task.id)).handoff_claim == binding
    event_count = len(queue.events(task.id))
    assert bind_claim(queue, task.id, binding) == bound
    assert len(queue.events(task.id)) == event_count
    with pytest.raises(TaskError, match="another incarnation"):
        bind_claim(queue, task.id, {**binding, "claim_nonce": "replacement"})
    with pytest.raises(TaskError, match="does not match"):
        bind_claim(queue, task.id, {**binding, "worktree_id": "other"})
    assert required(queue.get(task.id)).handoff_claim == binding


def _historical_binding(task_id: str) -> dict[str, str]:
    return {
        "contract": CONTRACT, "machine": "example-host-wsl", "project": "creator",
        "worktree_id": "wt-9", "creation_nonce": "record-one", "claim_nonce": "claim-one",
        "kind": "task", "ref": task_id, "legacy_machine": "example-host",
    }


def _historical_task(queue: TaskQueue, state: str, target: str | None = "example-host") -> Task:
    task = queue.create(
        "handoff", repo="https://github.com/example/project", status=Status.PROPOSED,
        labels=["handoff"], target_worktree="wt-9", target_machine=target,
    )
    assert isinstance(task, Task)
    if state == "proposed":
        return task
    if state == "abandoned":
        return queue.abandon(task.id, permitted=True)
    task = queue.approve(task.id)
    if state == "queued":
        return task
    assert queue.claim_one("worker", machine=target, worktree="wt-9", task_id=task.id)
    task = queue.start(task.id, "worker")
    if state == "started":
        return task
    if state == "completed":
        return queue.complete(task.id, "worker")
    assert state == "executed"
    return queue.abandon(task.id, worker_id="worker", permitted=True)


def _historical_provider(
    monkeypatch: pytest.MonkeyPatch, task_id: str, binding: dict[str, str],
    *, refuses_binding: bool = False, defers_settlement: bool = False,
) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []

    def capture(*args: str, timeout: float) -> SimpleNamespace:
        calls.append(args)
        code = 0
        result: dict[str, Any]
        if args[0] == "cancel-handoff":
            result = {"cancelled": True}
        elif args[3] == "binding":
            if refuses_binding:
                code, result = 2, {"error": "unrecognized argument: --legacy-machine"}
            else:
                result = {"claim_binding": binding}
        else:
            assert args[3] == "settle"
            result = {
                "worktree_id": "wt-9", "ref": task_id, "disposition": "released",
                "deferred": defers_settlement,
            }
        return SimpleNamespace(returncode=code, stdout=json.dumps(result), stderr="")

    monkeypatch.setattr(procutil, "run_agent_worktrees_capture", capture)
    return calls


@pytest.mark.parametrize("state", ["abandoned", "completed"])
@pytest.mark.parametrize("explicit_binding", [False, True])
def test_terminal_historical_binding_is_proved_and_audited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, explicit_binding: bool,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = _historical_task(queue, state)
    binding = _historical_binding(task.id)
    calls = _historical_provider(monkeypatch, task.id, binding)
    owner = "example-host-wsl/creator/wt-9"
    result = (
        release.reconcile_claim(queue, task.id, binding=binding) if explicit_binding
        else release.reconcile_claim(queue, task.id, owner_ref=owner)
    )
    assert result["claimSettled"] and result["claimBinding"] == binding
    bound = required(queue.get(task.id))
    assert bound.handoff_claim == binding and bound.target_machine == "example-host"
    assert bound.status == state and bound.owner == task.owner and bound.attempts == task.attempts
    assert queue.events(task.id)[-1]["note"] == (
        "provider-qualified historical creator claim binding recorded "
        "(legacy_machine=example-host, machine=example-host-wsl)"
    )
    read = (
        "--project", "creator", "claims", "binding", task.id, "--owner-ref", owner,
        "--legacy-machine", "example-host",
    )
    assert calls[:2] == [
        (*read, *(("--apply",) if not explicit_binding else ()), "--json"), (*read, "--json"),
    ]
    assert calls[2] == (
        "--project", "creator", "claims", "settle", task.id, "--owner-ref", owner, "--released",
        "--expected-record-nonce", "record-one", "--expected-claim-nonce", "claim-one",
        "--expected-kind", "task", "--json",
    )
    assert release.reconcile_claim(queue, task.id, owner_ref=owner)["claimSettled"]


@pytest.mark.parametrize("state", ["proposed", "queued", "started", "executed"])
@pytest.mark.parametrize("explicit_binding", [False, True])
def test_historical_qualification_requires_terminal_nonexecuting_abandonment_or_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, explicit_binding: bool,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = _historical_task(queue, state)
    binding = _historical_binding(task.id)
    calls = _historical_provider(monkeypatch, task.id, binding)
    with pytest.raises(TaskError, match="execution history" if state == "executed" else "not confirmed"):
        if explicit_binding:
            release.reconcile_claim(queue, task.id, binding=binding)
        else:
            release.reconcile_claim(queue, task.id, owner_ref="example-host-wsl/creator/wt-9")
    assert not calls and queue.get(task.id) == task


@pytest.mark.parametrize("change,explicit_binding", [
    (change, explicit) for change in ("missing-proof", "machine", "project", "refused")
    for explicit in (False, True)
] + [("claim_nonce", True)])
def test_historical_binding_fails_closed_without_matching_worktrees_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, explicit_binding: bool,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = _historical_task(queue, "abandoned")
    binding = _historical_binding(task.id)
    observed = dict(binding)
    if change == "missing-proof":
        observed.pop("legacy_machine")
        observed["machine"] = "example-host"
    elif change != "refused":
        observed[change] = "replacement"
    calls = _historical_provider(monkeypatch, task.id, observed, refuses_binding=change == "refused")
    with pytest.raises(TaskError):
        if explicit_binding:
            release.reconcile_claim(queue, task.id, binding=binding)
        else:
            release.reconcile_claim(queue, task.id, owner_ref="example-host-wsl/creator/wt-9")
    assert len(calls) == 1 and calls[0][3] == "binding"
    assert queue.get(task.id) == task


@pytest.mark.parametrize("target,legacy,verified", [
    ("example-host", "example-host", False), ("example-host", "other-host", True),
    ("EXAMPLE-HOST-WSL", "example-host-wsl", True), (None, "example-host", True),
    ("example-host", "../example-host", True), ("example-host", 1, True),
])
def test_bind_claim_rejects_unverified_or_contradictory_historical_selectors(
    tmp_path: Path, target: str | None, legacy: object, verified: bool,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = _historical_task(queue, "abandoned", target)
    binding = {**_historical_binding(task.id), "legacy_machine": legacy}
    with pytest.raises(TaskError, match="does not match|invalid creator claim binding"):
        bind_claim(queue, task.id, binding, legacy_machine_verified=verified)
    assert queue.get(task.id) == task


@pytest.mark.parametrize("machine,deferred,cancels", [
    ("EXAMPLE-HOST-WSL", False, True), ("example-host", False, False),
    ("example-host-wsl", True, False),
])
def test_background_historical_cancellation_requires_local_settled_qualified_owner(
    monkeypatch: pytest.MonkeyPatch, machine: str, deferred: bool, cancels: bool,
) -> None:
    binding = _historical_binding("T1")
    calls = _historical_provider(monkeypatch, "T1", binding, defers_settlement=deferred)
    monkeypatch.setattr(release, "_this_machine", lambda: machine)
    release._release_in_background(
        "T1", "example-host", worktree="wt-9", timeout=1, cancel_pending=True,
        task=_task(target_machine="example-host", handoff_claim=binding),
    )
    assert len(calls) == (3 if cancels else 2)
    if cancels:
        assert calls[-1] == (
            "cancel-handoff", "--owner-ref", "example-host-wsl/creator/wt-9",
            "--expected-record-nonce", "record-one", "--token", "T1",
        )


@pytest.mark.parametrize("control_token", [None, "", "fixture-control"])
def test_health_only_advertises_reconciliation_with_control_authority(
    tmp_path: Path, control_token: str | None,
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from agent_dispatch.coordinator_handoff_claim import register_routes
    from agent_dispatch.coordinator_loops import DrainGate
    from agent_dispatch.coordinator_status import register_status_routes
    from agent_dispatch.events import EventBus

    app = FastAPI()
    app.state.drain_gate = DrainGate()
    queue, bus = TaskQueue(tmp_path / "tasks.db"), EventBus()
    register_status_routes(app, queue, bus, control_token=control_token)
    register_routes(app, queue, bus, control_token=control_token)
    with TestClient(app) as api:
        health = api.get("/health")
        assert health.status_code == 200
        assert (health.json().get("handoff_claim_contract") == CONTRACT) == bool(control_token)
        assert api.post("/tasks/T1/handoff-claim", json={}).status_code == (
            403 if control_token else 503
        )


@pytest.mark.parametrize("read_timeout", [10.0, 90.0, None])
def test_reconciliation_read_timeout_covers_native_budgets_without_shortening(
    read_timeout: float | None,
) -> None:
    from agent_dispatch.client import DispatchClient

    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"taskTerminal": True, "claimSettled": False})

    with DispatchClient("http://testserver", transport=httpx.MockTransport(handle)) as owner:
        owner._http.timeout = httpx.Timeout(read_timeout)
        assert owner.reconcile_handoff_claim("T1")["taskTerminal"]
        assert owner._http.timeout.read == read_timeout
    assert len(requests) == 1
    timeout = requests[0].extensions["timeout"]
    assert timeout["read"] == (max(read_timeout, 60.0) if read_timeout is not None else None)
    assert timeout["connect"] == timeout["write"] == timeout["pool"] == read_timeout


@pytest.mark.parametrize("historical", [False, True])
def test_actual_client_and_route_preserve_control_auth_and_partial_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, historical: bool,
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from agent_dispatch.client import DispatchClient, DispatchError
    from agent_dispatch.coordinator_handoff_claim import register_routes
    from agent_dispatch.events import EventBus

    queue = TaskQueue(tmp_path / "tasks.db")
    task = _historical_task(
        queue, "abandoned" if historical else "proposed", "example-host" if historical else "box-1",
    )
    binding = _historical_binding(task.id) if historical else {**_task()["handoff_claim"], "ref": task.id}
    calls = _historical_provider(monkeypatch, task.id, binding, defers_settlement=True)
    app = FastAPI()
    register_routes(app, queue, EventBus(), control_token="fixture-control")
    with TestClient(app) as api:
        def handle(request: httpx.Request) -> httpx.Response:
            response = api.request(
                request.method, str(request.url), headers=dict(request.headers),
                content=request.content,
            )
            return httpx.Response(
                response.status_code, headers=dict(response.headers), content=response.content,
            )

        with DispatchClient("http://testserver", transport=httpx.MockTransport(handle)) as owner:
            with pytest.raises(DispatchError) as error:
                owner.reconcile_handoff_claim(task.id, binding=binding)
            assert error.value.status_code == 403
            assert required(queue.get(task.id)).handoff_claim is None
            assert not calls
        with DispatchClient(
            "http://testserver", control_token="fixture-control",
            transport=httpx.MockTransport(handle),
        ) as owner:
            result = owner.reconcile_handoff_claim(task.id, binding=binding)
            assert result["claimBinding"] == binding
            assert result["taskTerminal"] is historical and not result["claimSettled"]
            assert required(queue.get(task.id)).status == task.status


@pytest.mark.parametrize("supported", [False, True])
def test_real_cli_parser_preserves_peer_capability_and_explicit_owner(monkeypatch: pytest.MonkeyPatch, supported: bool) -> None:
    from contextlib import contextmanager

    from agent_dispatch import __main__ as cli

    calls = []

    class Client:
        def get(self, task_id: str) -> dict[str, Any]:
            return {
                "id": "T1",
                **({"handoff_claim_contract": CONTRACT} if supported else {}),
            }

        def reconcile_handoff_claim(self, task_id: str, **kwargs: Any) -> dict[str, Any]:
            calls.append((task_id, kwargs))
            return {"id": task_id, "taskTerminal": True, "claimSettled": False}

    @contextmanager
    def selected_client(*args: Any, **kwargs: Any) -> Iterator[Client]:
        assert kwargs == {"ensure": False, "allow_ssh_failover": False}
        yield Client()

    monkeypatch.setattr(cli, "_client", selected_client)
    monkeypatch.setattr(cli, "_emit", lambda result: 0)
    args = cli.build_parser().parse_args([
        "handoff-claim", "T1", "--owner-ref", "box-1/creator/wt-9",
    ])
    if supported:
        assert args.func(args) == 0
        assert calls == [("T1", {"binding": None, "owner_ref": "box-1/creator/wt-9"})]
    else:
        with pytest.raises(ValueError, match="does not support"):
            args.func(args)
        assert calls == []


@pytest.mark.parametrize("mode", ["plain", "owner_ref", "binding"])
def test_already_bound_legacy_task_canonicalizes_same_incarnation_across_retry_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = _historical_task(queue, "abandoned", "example-host")
    legacy_binding = {**_task()["handoff_claim"], "machine": "example-host", "ref": task.id}
    bind_claim(queue, task.id, legacy_binding)
    canonical = _historical_binding(task.id)
    calls: list[list[str]] = []

    def capture(*args: str, timeout: float) -> SimpleNamespace:
        calls.append(list(args))
        if args[:4] == ("--project", "creator", "claims", "binding"):
            result: dict[str, Any] = {"claim_binding": canonical}
        else:
            assert args[:4] == ("--project", "creator", "claims", "settle")
            assert "--owner-ref" in args and args[args.index("--owner-ref") + 1] == "example-host-wsl/creator/wt-9"
            result = {"worktree_id": "wt-9", "ref": task.id, "disposition": "released"}
        return SimpleNamespace(returncode=0, stdout=json.dumps(result), stderr="")

    monkeypatch.setattr(procutil, "run_agent_worktrees_capture", capture)
    if mode == "plain":
        result = release.reconcile_claim(queue, task.id)
    elif mode == "owner_ref":
        result = release.reconcile_claim(queue, task.id, owner_ref="example-host-wsl/creator/wt-9")
    else:
        result = release.reconcile_claim(queue, task.id, binding=canonical)
    assert result["taskTerminal"] and result["claimSettled"]
    assert result["claimBinding"] == canonical
    updated = required(queue.get(task.id))
    assert updated.target_machine == "example-host"
    assert updated.handoff_claim == canonical
    assert any("canonicalized" in str(ev.get("note") or "") for ev in queue.events(task.id))
    assert any(call[:4] == ["--project", "creator", "claims", "settle"] for call in calls)


@pytest.mark.parametrize("tamper", ["claim_nonce", "creation_nonce", "project"])
def test_already_bound_legacy_task_refuses_canonicalization_with_changed_incarnation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: str,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = _historical_task(queue, "abandoned", "example-host")
    legacy_binding = {**_task()["handoff_claim"], "machine": "example-host", "ref": task.id}
    bind_claim(queue, task.id, legacy_binding)
    tampered = {**_historical_binding(task.id), tamper: "changed-value"}

    with pytest.raises(TaskError, match="does not match|another incarnation"):
        bind_claim(queue, task.id, _historical_binding(task.id))
    with pytest.raises(TaskError, match="another incarnation"):
        bind_claim(queue, task.id, tampered, legacy_machine_verified=True)

    calls: list[list[str]] = []

    def capture(*args: str, timeout: float) -> SimpleNamespace:
        calls.append(list(args))
        return SimpleNamespace(returncode=0, stdout=json.dumps({"claim_binding": tampered}), stderr="")

    monkeypatch.setattr(procutil, "run_agent_worktrees_capture", capture)
    plain = release.reconcile_claim(queue, task.id)
    assert plain["taskTerminal"] and not plain["claimSettled"]
    with pytest.raises(TaskError, match="differs from the recorded creator binding"):
        release.reconcile_claim(queue, task.id, owner_ref="example-host-wsl/creator/wt-9")
    with pytest.raises(TaskError, match="another incarnation"):
        release.reconcile_claim(queue, task.id, binding=tampered)
    assert required(queue.get(task.id)).handoff_claim == legacy_binding
    assert all(call[2:4] == ["claims", "binding"] for call in calls)

