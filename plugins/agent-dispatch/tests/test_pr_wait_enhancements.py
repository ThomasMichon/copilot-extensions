"""PR-wait opt-in release and native observation contract regressions."""

from __future__ import annotations

import asyncio
import argparse
import importlib
import json
import sys
import time
from collections.abc import Callable, Coroutine, Sequence
from contextlib import nullcontext, redirect_stdout
from dataclasses import asdict
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from agent_dispatch import delegated_waiter_cli as delegation, procutil, tracking
from agent_dispatch.client import DispatchClient
from agent_dispatch.delegated_waiter_contract import NOTIFICATIONS, PROTOCOL, TRANSITIONS, validate_delegation
from agent_dispatch.execution_cli import _cmd_run
from agent_dispatch.hibernation import RunSpec
from agent_dispatch.queue import TaskQueue as Queue
from agent_dispatch.queue_common import RunWaiterWakeOperation
from agent_dispatch.queue_execution_wakes import Wake
from agent_dispatch.queue_records import SpawnReservation, SpawnState, TaskError
from agent_dispatch.queue_pool_recovery import prepare_recovery_wake
from agent_dispatch.queue_run_waiter_records import run_waiter_summary
from agent_dispatch.queue_spawn_cooling import cool_gone_owner_bodies, probed_bodies
from agent_dispatch.supervisor import Supervisor
from tests import _delegation_helpers as helpers
from tests._helpers import RepoDefaultingQueue as TaskQueue
from tests.test_supervisor import QueueBackedClient


identity = cast(Callable[..., dict[str, Any]], helpers.identity)
task = cast(Callable[..., str], helpers.task)
prepare = cast(Callable[..., dict[str, Any]], helpers.prepare)
client_factory = cast(Callable[..., Any], helpers.client_factory)


def _args(repo: str = "example/project", until: list[str] | None = None,
          release: bool = False) -> SimpleNamespace:
    return SimpleNamespace(pr_watch_repo=repo, pr_watch_number=7, pr_watch_timeout=300.0,
                           pr_watch_until=until, release_exclusive=release, shared=False,
                           token=None, control_token=None, url=None)


def _command(tmp_path: Path) -> tuple[str, ...]:
    command = tmp_path / "worktrees"
    command.touch()
    return (str(command), "pr-watch", "wait", "example/project", "7")


def _owner(monkeypatch: pytest.MonkeyPatch, capabilities: dict[str, Any] | None = None,
           health: dict[str, Any] | None = None,
           probe: Callable[..., bool] | None = None) -> Callable[..., Any]:
    import os
    for key in tuple(os.environ):
        if key.startswith("AGENT_DISPATCH_") or key in {
            "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
            "GH_HOST", "GH_CONFIG_DIR", "AGENT_PULL_REQUESTS_HOME",
        }:
            monkeypatch.delenv(key)
    monkeypatch.setattr(delegation, "callback_prefix", lambda _: ["callback"])
    monkeypatch.setattr("agent_dispatch.delegated_waiter_context.capture", lambda: (None, {}))
    monkeypatch.setattr(procutil, "agent_pull_requests_launch_prefix", lambda: ["owner"])
    client = SimpleNamespace(health=lambda: {"delegated_run_waiters": {
        "protocol": PROTOCOL, "coordinator_id": "queue", **(capabilities or {}),
    }})
    monkeypatch.setattr(delegation, "owner_request", lambda *_: health or {
        "pid": 3, "capabilities": [NOTIFICATIONS, "native_snapshots/v1", "subscriber_cwd/v1"],
    })
    monkeypatch.setattr(delegation, "probe_native_ado_snapshot",
                        probe or (lambda *_: True))
    return lambda _: nullcontext(client)


def _started(queue: TaskQueue, session_handle: str = "local-body:bridge") -> tuple[str, SpawnReservation]:
    current = queue.create("wait", exclusive_key="shared")
    reservation, ok = queue.reserve_spawn(current.id)
    assert ok
    queue.record_spawn(reservation.key, session_handle=session_handle,
                       worktree="wt", startup_complete=True, startup_revision=1)
    queue.claim_one("worker", task_id=current.id)
    queue.start(current.id, "worker", owner_session_id="session")
    return current.id, reservation


def _suspended(queue: TaskQueue, release: bool = False, state: str = "active") -> tuple[str, SpawnReservation]:
    task_id, reservation = _started(queue)
    prepared = queue.prepare_run_waiter(
        task_id, worker_id="worker", resume_worktree="host/wt", host="host",
        command=["wait"], reason="waiting", release_exclusive=release,
    )
    if state == "active":
        queue.arm_run_waiter(task_id, generation=prepared["generation"], pid=11,
                             host="host", start_token="token")
    if state != "preparing" and state != "active":
        with queue._connect() as conn:
            conn.execute("UPDATE run_waiters SET state=? WHERE task_id=?", (state, task_id))
    return task_id, _reservation(queue, reservation.key)


def _reservation(queue: Queue, key: str) -> SpawnReservation:
    reservation = queue.get_reservation(key)
    assert reservation is not None
    return reservation


def _active(queue: Queue, task_id: str) -> dict[str, Any]:
    waiter = queue.get_active_run_waiter(task_id)
    assert waiter is not None
    return waiter


def _no_spawn(_task: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    pytest.fail("no spawn")


def _event_for(spec: dict[str, Any], transitions: list[str]) -> dict[str, Any]:
    return {
        "event_id": "event", "registration_id": "registration",
        "notification_protocol": NOTIFICATIONS, "repo": spec["repo"], "number": spec["number"],
        "subscriber_id": spec["subscriber_id"], "transitions": transitions, "timed_out": False,
        "pr_state": "open", "merged": False, "review_decision": "", "mergeable": "", "checks_state": "",
    }


@pytest.mark.parametrize("detach,task_id", [(False, "task"), (True, None)])
def test_release_cli_rejects_wrong_shape(detach: bool, task_id: str | None,
                                         capsys: pytest.CaptureFixture[str]) -> None:
    from agent_dispatch import __main__ as cli
    argv = ["run", "--release-exclusive"]
    if detach:
        argv.append("--detach")
    if task_id:
        argv.extend(["--task", task_id])
    supplied = cli.build_parser().parse_args([*argv, "--", "wait"])
    assert _cmd_run(supplied) == 2
    assert capsys.readouterr().err.strip() == "agent-dispatch: --release-exclusive requires --detach --task"


def test_release_cli_forwards_and_wire_is_additive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import __main__ as cli, hibernation_claims, remote_dispatch
    queue = TaskQueue(tmp_path / "tasks.db")
    task_id = task(queue)
    monkeypatch.setattr(cli, "_client", client_factory(queue))
    monkeypatch.setattr(remote_dispatch, "local_machine", lambda: "host")
    monkeypatch.setattr(hibernation_claims, "add_hibernation_claim", lambda *_a, **_kw: {})
    monkeypatch.setattr(cli, "_spawn_detached_waiter", lambda _: {"pid": 11})
    supplied = cli.build_parser().parse_args([
        "run", "--detach", "--task", task_id, "--resume", "host/wt",
        "--release-exclusive", "--", "wait",
    ])
    assert _cmd_run(supplied) == 0
    assert queue.list_pending_run_waiters()[0]["release_exclusive"] is True
    for release in (False, True):
        def wire(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert ("release_exclusive" in body) is release
            if release:
                assert body["release_exclusive"] is True
            return httpx.Response(200, json={})
        with DispatchClient("http://isolated", transport=httpx.MockTransport(wire)) as client:
            client.prepare_run_waiter(task_id, worker_id="worker", host="host", reason="wait",
                                      resume_worktree="host/wt", command=["wait"],
                                      release_exclusive=release)


def test_release_migration_persistence_and_delegation_idempotency(tmp_path: Path) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task_id = task(queue)
    with queue._connect() as conn:
        conn.execute(
            "INSERT INTO run_waiters(task_id,generation,task_generation,owner,owner_session_id,"
            "pid,host,start_token,resume_worktree,command_json,state,created_at,updated_at)"
            " VALUES(?,1,1,'worker','session',0,'host','','host/wt','[]','retired',1,1)", (task_id,),
        )
        conn.execute("ALTER TABLE run_waiters DROP COLUMN release_exclusive")
    queue = TaskQueue(tmp_path / "tasks.db")
    with queue._connect() as conn:
        column = conn.execute("SELECT dflt_value FROM pragma_table_info('run_waiters') "
                              "WHERE name='release_exclusive'").fetchone()
        legacy = conn.execute("SELECT release_exclusive FROM run_waiters").fetchone()
        assert column is not None and column[0] == "0"
        assert legacy is not None and legacy[0] == 0
    spec = identity(queue)
    prepared = prepare(queue, task_id, spec, release_exclusive=True)
    assert prepared["release_exclusive"] is True
    assert prepare(queue, task_id, spec, release_exclusive=True)["release_exclusive"] is True
    with pytest.raises(TaskError, match="identity conflict"):
        prepare(queue, task_id, spec)
    assert "release_exclusive" not in run_waiter_summary(queue.list_pending_run_waiters()[0] | {"release_exclusive": False})
    armed = queue.arm_run_waiter(task_id, generation=prepared["generation"], kind="delegated",
                                 delegation={**spec, "registration_id": "registration"})
    assert armed is not None
    assert run_waiter_summary(armed)["release_exclusive"] is True
    assert _active(queue, task_id)["release_exclusive"] is True


@pytest.mark.parametrize("release,state", [(True, "active"), (False, "active"), (True, "preparing"),
                                          (True, "retired"), (True, "cancelled")])
@pytest.mark.parametrize("path", ["supervisor", "gone"])
def test_both_cooling_paths_release_only_active_opt_in(tmp_path: Path, release: bool,
                                                       state: str, path: str) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task_id, reservation = _suspended(queue, release, state)
    if path == "supervisor":
        class Client(QueueBackedClient):
            def get(self, task_id: str) -> dict[str, Any]:
                task_obj = self._q.get(task_id)
                assert task_obj is not None
                value = asdict(task_obj)
                waiter = self._q.get_active_run_waiter(task_id)
                if waiter:
                    value["run_waiter"] = run_waiter_summary(waiter)
                return value
        supervisor = Supervisor(cast(DispatchClient, Client(queue)), spawn_fn=_no_spawn,
                                dormant_grace_seconds=0, local_cold_fn=lambda _: True,
                                local_body_verdict_fn=lambda _: tracking.LIVE)
        assert supervisor.cool_dormant_bodies() == 1
    else:
        with queue._connect() as conn:
            probed = probed_bodies(conn, task_id)
            assert cool_gone_owner_bodies(queue, conn, task_id, 100, probed_handle=True, probed=probed) == 1
    current = _reservation(queue, reservation.key)
    assert current.state == SpawnState.COLD
    expected = release and state == "active"
    assert current.exclusive_released is expected
    sibling = queue.create("sibling", exclusive_key="shared")
    sibling_reservation, ok = queue.reserve_spawn(sibling.id)
    assert ok is expected
    if ok:
        assert sibling_reservation.task_id == sibling.id
        assert queue.record_spawn(sibling_reservation.key, session_handle="local-body:sibling",
                                  startup_complete=True, startup_revision=1).state == SpawnState.SPAWNED


@pytest.mark.parametrize("repo,valid", [
    ("Project Name/RepoName", True), ("My Org Project/my.repo-1", True),
    ("a/b", True), (" A/b", False), ("A /b", False), ("A  B/c", False),
    ("A\tB/c", False), ("A\nB/c", False), ("A\x00B/c", False),
    ("A#B/c", False), ("A?B/c", False), ("A%B/c", False), ("A\\B/c", False),
    ("A&B/c", False), ("A|B/c", False), ("A<B/c", False), ("A>B/c", False),
    ("A^B/c", False), ("A!B/c", False), ("A..B/c", False), ("A/b..c", False),
    ("./b", False), ("a/..", False), ("/b", False), ("a/", False),
])
def test_repo_validation(repo: str, valid: bool) -> None:
    from agent_dispatch.delegated_waiter_contract import validate_pr_repo
    assert validate_pr_repo(repo) is valid
    if valid:
        assert validate_delegation({**identity(SimpleNamespace(run_waiter_coordinator_id=lambda: "queue")),
                                    "repo": repo})["repo"] == repo


def test_cli_accepts_all_native_transitions() -> None:
    from agent_dispatch import __main__ as cli
    assert {"threads_changed", "policies_changed"} <= TRANSITIONS
    args = cli.build_parser().parse_args(["run", "--pr-watch-until", "threads_changed",
                                         "--pr-watch-until", "policies_changed", "--", "wait"])
    assert args.pr_watch_until == ["threads_changed", "policies_changed"]


@pytest.mark.parametrize("repo,until,capability,reason", [
    ("Project Name/repo", None, {}, "coordinator_protocol_unavailable"),
    ("example/project", ["threads_changed"], {}, "coordinator_protocol_unavailable"),
    ("example/project", ["policies_changed"], {"transitions": ["merged"]}, "coordinator_protocol_unavailable"),
    ("example/project", None, {}, "coordinator_protocol_unavailable"),
])
def test_coordinator_additive_capabilities_before_owner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                        repo: str, until: list[str] | None,
                                                        capability: dict[str, Any], reason: str) -> None:
    factory = _owner(monkeypatch, capability, probe=lambda *_: pytest.fail("no snapshot probe"))
    supplied = _args(repo, until, release=repo == "example/project" and until is None)
    assert delegation.negotiate(supplied, _command(tmp_path), factory) == (None, None, reason)


@pytest.mark.parametrize("repo,until,command_kind,health,probe,reason", [
    ("Project Name/repo", None, "missing", None, None, "worktrees_command_unavailable"),
    ("example/project", ["threads_changed"], "relative", None, None, "worktrees_command_unavailable"),
    ("example/project", ["policies_changed"], "valid", {"pid": 3, "capabilities": [NOTIFICATIONS]}, None, "watch_protocol_unavailable"),
    ("example/project", ["threads_changed"], "valid",
     {"pid": 3, "capabilities": [NOTIFICATIONS, "native_snapshots/v1"]}, None, "watch_protocol_unavailable"),
    ("example/project", ["threads_changed"], "valid", None, False, "native_observation_unavailable"),
    ("Project Name/repo", None, "valid", None, True, "negotiated"),
    ("example/project", ["policies_changed"], "valid", None, True, "negotiated"),
])
def test_native_negotiation_pre_prepare(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: str,
                                        until: list[str] | None, command_kind: str,
                                        health: dict[str, Any] | None, probe: bool | None,
                                        reason: str) -> None:
    factory = _owner(monkeypatch, {"repo_spaces": 1, "transitions": sorted(TRANSITIONS)},
                     health, lambda *_: bool(probe))
    command = _command(tmp_path)
    if command_kind == "missing":
        command = ("wait",)
    elif command_kind == "relative":
        command = ("worktrees", "pr-watch", "wait")
    assert delegation.negotiate(_args(repo, until), command, factory)[2] == reason


@pytest.mark.parametrize("supports_cwd", [False, True])
def test_real_native_watch_subscription_and_cwd_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    supports_cwd: bool,
) -> None:
    import os
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "agent-pull-requests" / "src"))
    subscription = importlib.import_module("agent_pull_requests.watch_subscription")
    daemon_module = importlib.import_module("agent_pull_requests.watch_daemon")
    contract = importlib.import_module("agent_pull_requests.watch_contract")
    monkeypatch.chdir(tmp_path)
    for key in tuple(os.environ):
        if key.startswith("AGENT_DISPATCH_"):
            monkeypatch.delenv(key)
    monkeypatch.setattr("agent_dispatch.delegated_waiter_context.capture", lambda: (None, {}))
    monkeypatch.setattr(delegation, "callback_prefix", lambda _: ["callback"])
    monkeypatch.setattr(procutil, "agent_pull_requests_launch_prefix", lambda: ["owner"])
    monkeypatch.setattr(delegation, "probe_native_ado_snapshot", lambda *_: True)
    repo = "Project Name/repo"
    command = _command(tmp_path)[0]
    native_command = (command, "pr-watch", "wait", repo, "7")

    def native(repo: str, number: int, command: str) -> Any:
        assert command and repo and number == 7
        return contract.PRSnapshot(
            provider="azure-devops",
            observation={"fingerprints": {"votes": "v", "approvals": "a", "discussions": "d",
                                          "policies": "p", "gates": "g"}},
            native_snapshot={"repo": repo, "pr": number, "api_base": "https://example.test"},
        )

    daemon = daemon_module.WatchDaemon(
        fetch=lambda *_: contract.PRSnapshot(), native_fetch=native, notify=lambda _: 0,
        state_root=tmp_path, persist=True, poll_interval=60,
    )
    daemon.set_state_storage(read_state=lambda: [], write_state=lambda *_: None,
                             timeout=3, supports_callback_cwd=supports_cwd)
    parser = argparse.ArgumentParser()
    subscription.add_subscribe_parser(parser.add_subparsers(dest="action", required=True),
                                      repo_type=lambda value: value, handler=lambda _: 0)
    requests: list[str] = []
    registrations: list[dict[str, Any]] = []

    def request(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        requests.append(kind)
        if kind == "register":
            registrations.append(payload)
        return cast(dict[str, Any], daemon.compute(kind, payload))

    def run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        assert argv[:2] == ["owner", "watch"]
        if argv[2] == "health":
            return SimpleNamespace(returncode=0, stdout=json.dumps(request("health", {})))
        assert argv[2] == "subscribe"
        args = parser.parse_args(argv[2:])
        output = StringIO()
        with redirect_stdout(output):
            result = subscription.subscribe(args, request)
        return SimpleNamespace(returncode=result, stdout=output.getvalue())

    monkeypatch.setattr(procutil, "run_background_capture", run)
    queue = TaskQueue(tmp_path / "tasks.db")
    task_id = task(queue)
    try:
        spec, prefix, reason = delegation.negotiate(
            _args(repo, ["threads_changed", "policies_changed"]), native_command, client_factory(queue),
        )
        if supports_cwd:
            assert spec is not None and prefix is not None and reason == "negotiated"
            prepared = prepare(queue, task_id, spec)
            result = delegation.activate(_args(), RunSpec(command=native_command, task_id=task_id),
                                         prepared, prefix, client_factory(queue))
            assert result["detached"] is True
            registration = result["waiter"]["delegation"]
            assert registration["subscriber_id"] == spec["subscriber_id"]
            assert daemon.status()["subscribers"] == {
                f"native:{command}:{repo}#7": [spec["subscriber_id"]],
            }
            assert len(registrations) == 1
            assert registrations[0]["notify"]["cwd"] == str(tmp_path)
            assert registrations[0]["until"] == ["threads_changed", "policies_changed"]
            assert registrations[0]["worktrees_command"] == command
            assert daemon.compute("health", {})["capabilities"] == [
                NOTIFICATIONS, "subscriber_cwd/v1", "native_snapshots/v1", "continuous_notifications/v1",
            ]
        else:
            assert (spec, prefix, reason) == (None, None, "watch_protocol_unavailable")
            assert queue.list_pending_run_waiters() == []
            assert "register" not in requests
            args = parser.parse_args([
                "subscribe", "--repo", repo, "--number", "7", "--subscriber-id", "direct",
                "--worktrees-command", command, "--acknowledged-notifications",
                "--until", "threads_changed", "--until", "policies_changed",
                "--notify-argv", "callback", "--json",
            ])
            assert subscription.subscribe(args, request) == 1
            assert "subscriber_cwd/v1" in json.loads(capsys.readouterr().out)["error"]
            assert "register" not in requests
        assert "health" in requests
    finally:
        daemon.close()


def test_legacy_negotiation_does_not_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = _owner(monkeypatch, probe=lambda *_: pytest.fail("no extra probe"))
    assert delegation.negotiate(_args(), ("real-wait",), factory)[2] == "negotiated"


@pytest.mark.parametrize("provider,repo,number,observation,expected", [
    ("azure-devops", "Project Name/repo", 7, {}, True),
    ("github", "Project Name/repo", 7, {}, False),
    ("azure-devops", "other/repo", 7, {}, False),
    ("azure-devops", "Project Name/repo", 8, {}, False),
    ("azure-devops", "Project Name/repo", 7, None, False),
])
def test_native_snapshot_probe_matches_provider_identity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                         provider: str, repo: str, number: int,
                                                         observation: object, expected: bool) -> None:
    command = _command(tmp_path)[0]
    monkeypatch.setattr(procutil, "agent_worktrees_environment", lambda: {"safe": "value"})
    def run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        assert argv == [command, "pr-watch", "snapshot", "Project Name/repo", "7", "--json"]
        assert kwargs == {"timeout": 30, "env": {"safe": "value"}}
        return SimpleNamespace(returncode=0, stdout=json.dumps({"provider": provider, "repo": repo,
                                  "pr": number, "observation": observation}))
    monkeypatch.setattr(procutil, "run_background_capture", run)
    assert delegation.probe_native_ado_snapshot(command, "Project Name/repo", 7) is expected


def test_activate_native_and_callback_strip_large_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import delegated_waiter_callback as callback
    queue = TaskQueue(tmp_path / "tasks.db")
    task_id = task(queue)
    spec = {**identity(queue), "repo": "Project Name/repo", "until": ["threads_changed", "merged"]}
    prepared = prepare(queue, task_id, spec)
    command = _command(tmp_path)
    captured: list[list[str]] = []
    def subscribe(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        captured.append(argv)
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            "registered": True, "registration_id": "registration",
            "notification_protocol": NOTIFICATIONS, "snapshot_protocol": "agent-worktrees.pr-snapshot/v1",
        }))
    monkeypatch.setattr(procutil, "run_background_capture", subscribe)
    monkeypatch.setattr(delegation, "callback_prefix", lambda _: ["callback"])
    result = delegation.activate(_args(), RunSpec(command=command, task_id=task_id), prepared, ["owner"], client_factory(queue))
    assert result["detached"] is True
    assert captured[0][captured[0].index("--worktrees-command") + 1] == command[0]
    armed = {**spec, "registration_id": "registration"}
    assert result["waiter"]["delegation"] == armed
    payload = {**_event_for(spec, ["threads_changed"]), "snapshot": {"text": "x" * 200_000},
               "snapshot_protocol": "agent-worktrees.pr-snapshot/v1"}
    envelope: dict[str, Any] = {"task_id": task_id, "generation": prepared["generation"], "delegation": spec}
    class Client:
        def __init__(self) -> None:
            self.events: list[dict[str, Any]] = []
        def health(self) -> dict[str, Any]:
            return {"delegated_run_waiters": {"protocol": PROTOCOL, "coordinator_id": queue.run_waiter_coordinator_id()}}
        def finish_delegated_waiter(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            self.events.append(kwargs["event"])
            return {"accepted": True}
    client = Client()
    monkeypatch.setattr(callback, "callback_client", lambda *_a, **_kw: nullcontext(client))
    monkeypatch.setattr("agent_dispatch.delegated_waiter_context.restore_legacy", lambda _: None)
    monkeypatch.setattr(sys, "stdin", StringIO(json.dumps(payload)))
    envelope["legacy_root"] = str(tmp_path)
    assert callback.main(["hex:" + json.dumps(envelope).encode().hex()]) == 0
    assert client.events == [_event_for(spec, ["threads_changed"])]
    del envelope["legacy_root"]
    for corrupt in ({**payload, "snapshot_protocol": "bad"}, {**payload, "unknown": True},
                    {"snapshot": {}, **_event_for(spec, ["threads_changed"])}):
        with pytest.raises(ValueError, match="invalid watch callback"):
            callback.complete(envelope, corrupt, lambda *_a, **_kw: nullcontext(client))


@pytest.mark.parametrize("transitions", [
    ["threads_changed"], ["policies_changed"], ["threads_changed", "policies_changed"],
])
def test_native_callbacks_finish_real_coordinator_waiter(tmp_path: Path, transitions: list[str]) -> None:
    from agent_dispatch import delegated_waiter_callback as callback
    queue = TaskQueue(tmp_path / "tasks.db")
    task_id = task(queue)
    spec = {**identity(queue), "until": transitions}
    prepared = prepare(queue, task_id, spec)
    armed = queue.arm_run_waiter(task_id, generation=prepared["generation"], kind="delegated",
                                 delegation={**spec, "registration_id": "registration"})
    assert armed is not None
    envelope = {"task_id": task_id, "generation": prepared["generation"], "delegation": spec}
    payload = {**_event_for(spec, transitions), "snapshot": {"native": True},
               "snapshot_protocol": "agent-worktrees.pr-snapshot/v1"}
    assert callback.complete(envelope, payload, client_factory(queue)) == 0
    waiter = queue.find_delegated_preparation(task_id, spec["preparation_id"])
    assert waiter is not None and waiter["state"] == "retired" and waiter["event_id"] == "event"
    assert queue.get_active_run_waiter(task_id) is None
    wakes = queue.list_run_waiter_wakes(task_id)
    assert len(wakes) == 1
    assert wakes[0].message == f"PR watch observed: {', '.join(transitions)}. Re-check current PR state."


@pytest.mark.parametrize("requested", [False, True])
@pytest.mark.parametrize("health_mode", ["old", "failure"])
def test_release_exclusive_refuses_old_coordinator_without_suspending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    requested: bool, health_mode: str,
) -> None:
    from contextlib import contextmanager
    from collections.abc import Iterator
    from agent_dispatch import __main__ as cli, remote_dispatch
    from agent_dispatch.queue_records import Status
    queue = TaskQueue(tmp_path / "tasks.db")
    task_id = task(queue)
    factory = client_factory(queue)
    calls: list[str] = []

    @contextmanager
    def older(args: Any) -> Iterator[DispatchClient]:
        with factory(args) as client:
            def health() -> dict[str, Any]:
                calls.append("health")
                if health_mode == "failure":
                    raise OSError("health unavailable")
                return {"delegated_run_waiters": {"protocol": PROTOCOL, "coordinator_id": queue.run_waiter_coordinator_id()}}
            monkeypatch.setattr(client, "health", health)
            monkeypatch.setattr(client, "prepare_run_waiter", lambda *_a, **_kw: pytest.fail("no preparation"))
            yield client

    monkeypatch.setattr(cli, "_client", older)
    monkeypatch.setattr(remote_dispatch, "local_machine", lambda: "host")
    monkeypatch.setattr(delegation, "callback_prefix", lambda _: ["callback"])
    monkeypatch.setattr(procutil, "agent_pull_requests_launch_prefix", lambda: ["owner"])
    argv = ["run", "--detach", "--task", task_id, "--resume", "host/wt", "--release-exclusive"]
    if requested:
        argv.extend(["--pr-watch-repo", "example/project", "--pr-watch-number", "7"])
    supplied = cli.build_parser().parse_args([*argv, "--", "wait"])
    assert _cmd_run(supplied) != 0
    assert "--release-exclusive" in capsys.readouterr().err
    assert "health" in calls
    current = queue.get(task_id)
    assert current is not None and current.status == Status.STARTED
    assert queue.list_pending_run_waiters() == []
    assert queue.get_active_run_waiter(task_id) is None


def test_activate_rejects_wrong_native_snapshot_protocol(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task_id = task(queue)
    spec = {**identity(queue), "repo": "Project Name/repo"}
    prepared = prepare(queue, task_id, spec)
    monkeypatch.setattr(delegation, "callback_prefix", lambda _: ["callback"])
    monkeypatch.setattr(procutil, "run_background_capture", lambda *_a, **_kw: SimpleNamespace(
        returncode=0, stdout=json.dumps({"registered": True, "registration_id": "registration",
                                         "notification_protocol": NOTIFICATIONS,
                                         "snapshot_protocol": "wrong"})))
    result = delegation.activate(_args(), RunSpec(command=_command(tmp_path), task_id=task_id),
                                 prepared, ["owner"], client_factory(queue))
    assert result["detached"] is False and result["error"] == "ambiguous_delegation_setup"


def test_recovery_recognizes_native_subscriber(tmp_path: Path) -> None:
    from agent_dispatch.delegated_waiter_recovery import recovery_reason
    queue = TaskQueue(tmp_path / "tasks.db")
    spec = {**identity(queue), "repo": "Project Name/repo", "registration_id": "registration"}
    waiter = {"delegation": spec, "created_at": 0, "updated_at": 0, "host": "host"}
    assert recovery_reason(waiter, now=150, current_machine="host",
                           owner_status={"native:/path/worktrees:Project Name/repo#7": [spec["subscriber_id"]]}) is None
    assert recovery_reason(waiter, now=150, current_machine="host",
                           owner_status={"native:/path/worktrees:other/repo#7": [spec["subscriber_id"]]}) == "PR watch subscription missing"


def _wake_for_waiter(queue: Queue, task_id: str) -> RunWaiterWakeOperation | None:
    active = _active(queue, task_id)
    queue.retire_run_waiter_with_wake(
        task_id, generation=active["generation"], pid=active["pid"], host=active["host"],
        start_token=active["start_token"], reason="done", message="wake", sender="waiter",
    )
    return queue.claim_due_run_waiter_wake()


@pytest.mark.parametrize("mode", ["waiter", "steer"])
def test_nonpool_wake_defers_without_attempts_then_reacquires(tmp_path: Path, mode: str) -> None:
    from agent_dispatch.queue_execution_custody import ExclusiveKeyUnavailable
    from agent_dispatch.run_waiter_wake import drain_run_waiter_wakes
    from agent_dispatch.wake import drain_wake_outbox
    queue = TaskQueue(tmp_path / "tasks.db")
    if mode == "steer":
        task_id, reservation = _started(queue, session_handle="native-one")
        queue.set_card(task_id, "worker", card={"request_input": {"question": "continue?"}})
    else:
        task_id, reservation = _suspended(queue, release=True)
    queue.record_cold(reservation.key, release_exclusive=True)
    sibling = queue.create("sibling", exclusive_key="shared")
    sibling_res, ok = queue.reserve_spawn(sibling.id)
    assert ok
    queue.record_spawn(sibling_res.key, session_handle="local-body:sibling",
                       startup_complete=True, startup_revision=1)
    wake: Wake | None
    if mode == "waiter":
        wake = _wake_for_waiter(queue, task_id)
    else:
        queue.submit_steer(task_id, fields={"answer": "continue"}, wake_requested=True)
        wake = queue.claim_due_wake()
    assert wake is not None
    with pytest.raises(ExclusiveKeyUnavailable):
        prepare_recovery_wake(queue, wake)
    assert _reservation(queue, reservation.key).state == SpawnState.COLD
    assert _reservation(queue, sibling_res.key).state == SpawnState.SPAWNED
    drain: Callable[[], Coroutine[Any, Any, None]]
    if mode == "waiter":
        drain = lambda: drain_run_waiter_wakes(queue, interval=.01, retry_base=.01,
                                               deliver=lambda *_: pytest.fail("busy delivery"))
    else:
        from agent_dispatch.events import EventBus
        drain = lambda: drain_wake_outbox(queue, EventBus(), interval=.01, retry_base=.01,
                                          deliver=lambda *_: pytest.fail("busy delivery"))
    async def defer() -> None:
        loop = asyncio.create_task(drain())
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                current_wakes: Sequence[Wake] = (
                    await asyncio.to_thread(queue.list_run_waiter_wakes, task_id)
                    if mode == "waiter" else await asyncio.to_thread(queue.list_wakes, task_id)
                )
                if (current_wakes and current_wakes[0].status == "pending"
                        and current_wakes[0].not_before > current_wakes[0].updated_at + 14):
                    break
                await asyncio.sleep(.02)
            else:
                pytest.fail("wake was not deferred")
        finally:
            loop.cancel()
            with pytest.raises(asyncio.CancelledError):
                await loop
    queue.defer_execution_wake(wake, detail="reset", retry_after=0)
    asyncio.run(defer())
    wakes = queue.list_run_waiter_wakes(task_id) if mode == "waiter" else queue.list_wakes(task_id)
    assert wakes[0].attempts == 0 and wakes[0].status == "pending"
    assert wakes[0].not_before > wakes[0].updated_at + 14
    queue.settle_spawn(sibling_res.key)
    if mode == "waiter":
        wake = queue.claim_due_run_waiter_wake(now=wakes[0].not_before + 1)
    else:
        wake = queue.claim_due_wake(now=wakes[0].not_before + 1)
    assert wake is not None
    prepare_recovery_wake(queue, wake)
    current = _reservation(queue, reservation.key)
    assert current.state == SpawnState.SPAWNED and current.exclusive_released is False


def test_pool_bound_wake_defers_busy_exclusive_key_then_reacquires(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch.queue_execution_custody import ExclusiveKeyUnavailable
    from tests import test_pool_placement as controls
    place = cast(Callable[..., Any], controls.place)
    pool = cast(Callable[..., Any], controls.pool)
    publish = cast(Callable[..., Any], controls.publish)
    record_native = cast(Callable[..., Any], controls.record_native)
    pool_task = cast(Callable[..., Any], controls.task)
    queue = Queue(tmp_path / "tasks.db")
    monkeypatch.setattr(queue, "_now", lambda now: 100.0 if now is None else now)
    publish(queue, pool(capacity=2))
    first = pool_task(queue, exclusive_key="shared")
    reservation, _ = place(queue, first)
    assert reservation is not None
    record_native(queue, reservation)
    queue.record_spawn(reservation.key, session_handle="native", startup_complete=True, startup_revision=1)
    placed = queue.get(first.id)
    assert placed is not None
    queue.start(first.id, "host-a/worktree", owner_session_id="native",
                expected_generation=placed.generation, now=101)
    queue.suspend(first.id, "host-a/worktree", reason="wait", cooldown_seconds=None, now=102)
    prepared = queue.prepare_run_waiter(first.id, worker_id="host-a/worktree", host="host-a",
                                       resume_worktree="host-a/worktree", command=["wait"],
                                       reason="wait", release_exclusive=True, now=102)
    queue.arm_run_waiter(first.id, generation=prepared["generation"], pid=11, host="host-a",
                         start_token="token", now=102)
    queue.record_cold(reservation.key, release_exclusive=True, now=102)
    sibling = pool_task(queue, exclusive_key="shared")
    sibling_res, ok = place(queue, sibling, now=103)
    assert ok and sibling_res.key != reservation.key
    record_native(queue, sibling_res, worktree="sibling", native="sibling")
    queue.record_spawn(sibling_res.key, session_handle="sibling", startup_complete=True,
                       startup_revision=1, now=103)
    wake = _wake_for_waiter(queue, first.id)
    assert wake is not None
    with pytest.raises(ExclusiveKeyUnavailable):
        prepare_recovery_wake(queue, wake)
    deferred = queue.defer_execution_wake(wake, detail="busy", retry_after=15)
    assert deferred.attempts == 0 and deferred.not_before >= 115
    queue.settle_spawn(sibling_res.key, now=104)
    wake = queue.claim_due_run_waiter_wake(now=116)
    assert wake is not None
    prepare_recovery_wake(queue, wake)
    current = _reservation(queue, reservation.key)
    assert current.state == SpawnState.SPAWNED and current.exclusive_released is False
