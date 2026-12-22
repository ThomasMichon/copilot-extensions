"""PR-wait opt-in release and native observation contract regressions."""

from __future__ import annotations

import asyncio
import argparse
import base64
import hashlib
import importlib
import json
import logging
import os
import shutil
import subprocess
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

from agent_procutil.owned_process import OwnedCleanupError
from agent_dispatch import delegated_waiter_cli as delegation, execution_cli, procutil, tracking
from agent_dispatch.client import DispatchClient
from agent_dispatch.delegated_waiter_contract import (
    LEGACY_TRANSITIONS, NOTIFICATIONS, PROTOCOL, TRANSITIONS, validate_delegation, validate_event,
)
from agent_dispatch.execution_cli import _cmd_run, _wait_command_argv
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


def _clear_caller_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in tuple(os.environ):
        if key.startswith("AGENT_DISPATCH_") or key in {
            "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
            "GH_HOST", "GH_CONFIG_DIR", "AGENT_PULL_REQUESTS_HOME", "AZURE_DEVOPS_EXT_PAT",
            "AGENT_WORKTREES_BIND_PROJECT",
        }:
            monkeypatch.delenv(key)


def _watch_daemon(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                  native_fetch: Callable[..., Any] | None = None,
                  supports_cwd: bool = True) -> SimpleNamespace:
    """Route owner CLI calls to an in-process WatchDaemon; every other capture runs for real."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "agent-pull-requests" / "src"))
    subscription = importlib.import_module("agent_pull_requests.watch_subscription")
    daemon_module = importlib.import_module("agent_pull_requests.watch_daemon")
    contract = importlib.import_module("agent_pull_requests.watch_contract")
    provider = importlib.import_module("agent_pull_requests.watch_provider")
    _clear_caller_environment(monkeypatch)
    monkeypatch.setattr("agent_dispatch.delegated_waiter_context.capture", lambda: (None, {}))
    monkeypatch.setattr(delegation, "callback_prefix", lambda _: ["callback"])
    monkeypatch.setattr(procutil, "agent_pull_requests_launch_prefix", lambda: ["owner"])
    daemon = daemon_module.WatchDaemon(
        fetch=lambda *_: contract.PRSnapshot(), native_fetch=native_fetch or provider.fetch_snapshot,
        notify=lambda _: 0, state_root=tmp_path, persist=True, poll_interval=60,
    )
    daemon.set_state_storage(read_state=lambda: [], write_state=lambda *_: None,
                             timeout=3, supports_callback_cwd=supports_cwd)
    parser = argparse.ArgumentParser()
    actions = parser.add_subparsers(dest="action", required=True)
    subscription.add_subscribe_parser(actions, repo_type=lambda value: value, handler=lambda _: 0)
    subscription.add_qualify_parser(actions, repo_type=lambda value: value, handler=lambda _: 0)
    requests: list[str] = []
    registrations: list[dict[str, Any]] = []

    def request(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        requests.append(kind)
        if kind == "register":
            registrations.append(payload)
        return cast(dict[str, Any], daemon.compute(kind, payload))

    real_capture = procutil.run_background_capture

    def run(argv: list[str], **kwargs: Any) -> Any:
        if argv[:2] != ["owner", "watch"]:
            return real_capture(argv, **kwargs)
        if argv[2] == "health":
            return SimpleNamespace(returncode=0, stdout=json.dumps(request("health", {})))
        assert argv[2] in ("subscribe", "qualify-target")
        args = parser.parse_args(argv[2:])
        handler = subscription.subscribe if argv[2] == "subscribe" else subscription.qualify
        output = StringIO()
        with redirect_stdout(output):
            result = handler(args, request)
        return SimpleNamespace(returncode=result, stdout=output.getvalue())

    monkeypatch.setattr(procutil, "run_background_capture", run)
    return SimpleNamespace(daemon=daemon, subscription=subscription, parser=parser, request=request,
                           requests=requests, registrations=registrations)


def _owner(monkeypatch: pytest.MonkeyPatch, capabilities: dict[str, Any] | None = None,
           health: dict[str, Any] | None = None,
           probe: Callable[..., str | None] | None = None) -> Callable[..., Any]:
    _clear_caller_environment(monkeypatch)
    monkeypatch.setattr(delegation, "callback_prefix", lambda _: ["callback"])
    monkeypatch.setattr("agent_dispatch.delegated_waiter_context.capture", lambda: (None, {}))
    monkeypatch.setattr(procutil, "agent_pull_requests_launch_prefix", lambda: ["owner"])
    client = SimpleNamespace(health=lambda: {"delegated_run_waiters": {
        "protocol": PROTOCOL, "coordinator_id": "queue", **(capabilities or {}),
    }})

    def owner_request(_prefix: list[str], *args: str, timeout: float = 30.0) -> dict[str, Any]:
        if args[0] == "qualify-target":
            return {"matched": True, "protocol": "native_target_match/v1",
                    "target_id": args[args.index("--expected-target-id") + 1]}
        return health or {"pid": 3, "capabilities": [
            NOTIFICATIONS, "native_snapshots/v1", "subscriber_cwd/v1", "native_target_match/v1",
        ]}

    monkeypatch.setattr(delegation, "owner_request", owner_request)
    monkeypatch.setattr(delegation, "probe_native_ado_target",
                        probe or (lambda *_, **__: "a" * 64))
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


def test_windows_wait_ps1_prefers_pwsh_and_preserves_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(execution_cli, "os", SimpleNamespace(name="nt", environ=os.environ))
    monkeypatch.setattr(shutil, "which", lambda name: "pwsh" if name == "pwsh" else None)
    script = r"C:\wait scripts\worktrees.ps1"
    args = ("pr-watch", "wait", "Project Name/RepoName", "7",
            "--until", "threads_changed", "--until", "policies_changed")
    assert _wait_command_argv((script, *args)) == [
        "pwsh", "-NoProfile", "-NonInteractive", "-File", script, *args,
    ]


def test_windows_wait_ps1_uses_system_powershell_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fallback = tmp_path / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    fallback.parent.mkdir(parents=True)
    fallback.touch()
    monkeypatch.setattr(execution_cli, "os", SimpleNamespace(
        name="nt", environ={**os.environ, "SystemRoot": str(tmp_path)},
    ))
    monkeypatch.setattr(shutil, "which", lambda _: None)
    assert _wait_command_argv(("wait.ps1", "argument")) == [
        str(fallback), "-NoProfile", "-NonInteractive", "-File", "wait.ps1", "argument",
    ]


def test_windows_wait_without_powershell_reports_127(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import __main__ as cli
    monkeypatch.setattr(execution_cli, "os", SimpleNamespace(
        name="nt", environ={**os.environ, "SystemRoot": str(tmp_path)},
    ))
    monkeypatch.setattr(shutil, "which", lambda _: None)
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_kw: pytest.fail("no subprocess"))
    with pytest.raises(FileNotFoundError, match="PowerShell is required"):
        _wait_command_argv(("wait.ps1",))
    args = cli.build_parser().parse_args(["run", "--", "wait.ps1", "argument"])
    assert _cmd_run(args) == 0
    output = capsys.readouterr()
    assert json.loads(output.out)["returncode"] == 127
    assert "PowerShell is required to execute '.ps1' wait commands on Windows" in output.err


@pytest.mark.parametrize("platform,command", [
    ("nt", ("worktrees.exe", "argument")), ("nt", ("worktrees.cmd", "argument")),
    ("nt", ()), ("posix", ("worktrees.ps1", "argument")),
])
def test_wait_commands_without_windows_ps1_pass_through(
    monkeypatch: pytest.MonkeyPatch, platform: str, command: tuple[str, ...],
) -> None:
    monkeypatch.setattr(execution_cli, "os", SimpleNamespace(name=platform, environ=os.environ))
    monkeypatch.setattr(shutil, "which", lambda *_: pytest.fail("no PowerShell lookup"))
    assert _wait_command_argv(command) == list(command)


@pytest.mark.skipif(os.name != "nt", reason="Windows .ps1 execution")
def test_real_windows_ps1_blocking_wait_preserves_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import __main__ as cli
    directory = tmp_path / "wait scripts"
    directory.mkdir()
    script = directory / "wait.ps1"
    script.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "[IO.File]::WriteAllText($env:WAIT_ARGUMENTS_FILE, "
        "(ConvertTo-Json -InputObject @($args) -Compress))\n"
        "exit 23\n",
        encoding="utf-8",
    )
    captured = tmp_path / "arguments.json"
    monkeypatch.setenv("WAIT_ARGUMENTS_FILE", str(captured))
    arguments = ["pr-watch", "wait", "Project Name/RepoName", "7",
                 "--until", "threads_changed", "--until", "policies_changed"]
    args = cli.build_parser().parse_args(["run", "--", str(script), *arguments])
    assert _cmd_run(args) == 0
    output = capsys.readouterr()
    assert json.loads(output.out)["returncode"] == 23
    assert "WinError 193" not in output.err
    assert json.loads(captured.read_text(encoding="utf-8")) == arguments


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


@pytest.mark.parametrize("supersede", [False, True])
def test_supervisor_cooling_leaves_waiter_release_to_record_cold(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, supersede: bool,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task_id, reservation = _suspended(queue, release=True)
    passed: list[bool] = []

    class Client(QueueBackedClient):
        def get(self, task_id: str) -> dict[str, Any]:
            task_obj = self._q.get(task_id)
            assert task_obj is not None
            return {**asdict(task_obj), "run_waiter": run_waiter_summary(_active(self._q, task_id))}

        def record_cold(self, key: str, *, release_exclusive: bool = False,
                        startup_revision: int | None = None,
                        cooling_token: str | None = None) -> dict[str, Any]:
            passed.append(release_exclusive)
            if supersede:  # An opt-out waiter replaces the snapshotted opt-in one.
                newer = queue.prepare_run_waiter(
                    task_id, worker_id="worker", resume_worktree="host/wt", host="host",
                    command=["wait"], reason="waiting", release_exclusive=False,
                )
                assert queue.arm_run_waiter(task_id, generation=newer["generation"], pid=12,
                                            host="host", start_token="newer") is not None
            return asdict(queue.record_cold(key, release_exclusive=release_exclusive,
                                            startup_revision=startup_revision,
                                            cooling_token=cooling_token))

    supervisor = Supervisor(cast(DispatchClient, Client(queue)), spawn_fn=_no_spawn,
                            dormant_grace_seconds=0, local_cold_fn=lambda _: True,
                            local_body_verdict_fn=lambda _: tracking.LIVE)
    caplog.set_level(logging.INFO, logger="agent-dispatch.supervisor")
    assert supervisor.cool_dormant_bodies() == 1
    assert passed == [False]
    current = _reservation(queue, reservation.key)
    assert current.state == SpawnState.COLD
    assert current.exclusive_released is (not supersede)
    assert ("released exclusive_key: run_waiter" in caplog.text) is (not supersede)
    sibling = queue.create("sibling", exclusive_key="shared")
    assert queue.reserve_spawn(sibling.id)[1] is (not supersede)


@pytest.mark.parametrize("repo,valid", [
    ("Project Name/RepoName", True), ("My Org Project/my.repo-1", True),
    ("a/b", True), (" A/b", False), ("A /b", False), ("A  B/c", False),
    ("A\tB/c", False), ("A\nB/c", False), ("A\x00B/c", False),
    ("A#B/c", False), ("A?B/c", False), ("A%B/c", False), ("A\\B/c", False),
    ("A&B/c", False), ("A|B/c", False), ("A<B/c", False), ("A>B/c", False),
    ("A^B/c", False), ("A!B/c", False), ("owner/build..tools", True), ("Project..One/build..tools", True),
    ("./b", False), ("../b", False), ("a/.", False), ("a/..", False), ("/b", False), ("a/", False),
])
def test_repo_validation(repo: str, valid: bool) -> None:
    from agent_dispatch.delegated_waiter_contract import validate_pr_repo
    assert validate_pr_repo(repo) is valid
    if valid:
        spec = {**identity(SimpleNamespace(run_waiter_coordinator_id=lambda: "queue")), "repo": repo}
        assert validate_delegation(spec)["repo"] == repo
        assert validate_event(_event_for(spec, ["merged"]), spec)["repo"] == repo


def _replay_spec(repo: str, until: list[str]) -> dict[str, Any]:
    return {
        "coordinator_id": "queue", "preparation_id": "replay", "subscriber_id": "dispatch:replay",
        "repo": repo, "number": 7, "timeout": 300.0, "until": until, "shared": False,
        "replay": {
            "binding": {"gateway": "https://gateway.example", "route_prefix": "/services/pr",
                        "target": "sample", "repo": repo, "caller_scope": "principal:one"},
            "request_id": "request:replay", "issued_at": 100.0, "deadline_at": 400.0,
        },
    }


@pytest.mark.parametrize("repo,until,accepted", [
    ("owner/repo", sorted(LEGACY_TRANSITIONS), True),
    ("Project Name/RepoName", ["merged"], False),
    ("owner/repo", ["threads_changed"], False),
    ("owner/repo", ["policies_changed"], False),
    ("owner/repo", ["merged", "threads_changed"], False),
    ("owner/repo", ["closed", "policies_changed"], False),
])
def test_service_replay_keeps_legacy_targets_and_transitions(
    tmp_path: Path, repo: str, until: list[str], accepted: bool,
) -> None:
    from agent_dispatch.queue_records import Status
    queue = TaskQueue(tmp_path / "tasks.db")
    task_id = task(queue)
    spec = _replay_spec(repo, until)
    spec["coordinator_id"] = queue.run_waiter_coordinator_id()
    if accepted:
        assert validate_delegation(spec) == spec
        assert prepare(queue, task_id, spec)["delegation"] == spec
    else:
        with pytest.raises(ValueError, match="service replay"):
            validate_delegation(spec)
        with pytest.raises(ValueError, match="service replay"):
            prepare(queue, task_id, spec)
        current = queue.get(task_id)
        assert current is not None and current.status == Status.STARTED
        assert queue.list_pending_run_waiters() == []
    local = {key: value for key, value in spec.items() if key != "replay"}
    assert validate_delegation(local) == local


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
    ("example/project", ["threads_changed"], "valid",
     {"pid": 3, "capabilities": [NOTIFICATIONS, "native_snapshots/v1", "subscriber_cwd/v1"]},
     True, "watch_protocol_unavailable"),
    ("example/project", ["threads_changed"], "valid", None, False, "native_observation_unavailable"),
    ("Project Name/repo", None, "valid", None, True, "negotiated"),
    ("example/project", ["policies_changed"], "valid", None, True, "negotiated"),
])
def test_native_negotiation_pre_prepare(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: str,
                                        until: list[str] | None, command_kind: str,
                                        health: dict[str, Any] | None, probe: bool | None,
                                        reason: str) -> None:
    factory = _owner(monkeypatch, {"repo_spaces": 1, "transitions": sorted(TRANSITIONS)},
                     health, lambda *_, **__: "a" * 64 if probe else None)
    command = _command(tmp_path)
    if command_kind == "missing":
        command = ("wait",)
    elif command_kind == "relative":
        command = ("worktrees", "pr-watch", "wait")
    assert delegation.negotiate(_args(repo, until), command, factory)[2] == reason


@pytest.mark.parametrize("repo", ["Project Name/repo", "example/project"])
@pytest.mark.parametrize("override", [
    ("--host", "https://example.test"), ("--host=https://example.test",), ("--ho", "x"), ("--hos=x",),
    ("--config", "other.yaml"), ("--config=other.yaml",), ("--c", "x"), ("--co", "x"),
    ("--to", "x"), ("--project", "other"), ("-p", "other"),
])
def test_wait_scope_override_falls_back_before_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repo: str, override: tuple[str, ...],
) -> None:
    factory = _owner(monkeypatch, {"repo_spaces": 1, "transitions": sorted(TRANSITIONS)})
    monkeypatch.setattr(procutil, "agent_pull_requests_launch_prefix", lambda: pytest.fail("no owner probe"))
    command = (_command(tmp_path)[0], "pr-watch", "wait", repo, "7", *override)
    assert delegation.native_worktrees_command(command) is None
    assert delegation.negotiate(_args(repo), command, factory) == (
        None, None, "caller_context_requires_process",
    )


@pytest.mark.parametrize("repo", ["Project Name/repo", "example/project"])
def test_wait_non_scope_options_still_delegate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repo: str,
) -> None:
    factory = _owner(monkeypatch, {"repo_spaces": 1, "transitions": sorted(TRANSITIONS)})
    command = (_command(tmp_path)[0], "pr-watch", "wait", repo, "7", "--until", "merged",
               "--since", "cursor", "--timeout", "60", "--interval=5", "--foreground-only",
               "--json", "--", "--host", "x")
    assert delegation.native_worktrees_command(command) == command[0]
    assert delegation.negotiate(_args(repo), command, factory)[2] == "negotiated"


@pytest.mark.parametrize("settles", [True, False])
def test_probe_unconfirmed_cleanup_gates_process_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    settles: bool,
) -> None:
    from contextlib import contextmanager
    from collections.abc import Iterator
    from agent_dispatch import __main__ as cli, hibernation_claims, remote_dispatch
    from agent_dispatch.queue_records import Status

    _owner(monkeypatch, probe=delegation.probe_native_ado_target)
    queue = TaskQueue(tmp_path / "tasks.db")
    task_id = task(queue)
    real_factory = client_factory(queue)
    spawned: list[object] = []
    deadlines: list[float] = []
    error = OwnedCleanupError(None, cleanup_retry=deadlines.append if settles else None)

    @contextmanager
    def capable(args: Any) -> Iterator[DispatchClient]:
        with real_factory(args) as client:
            monkeypatch.setattr(client, "health", lambda: {"delegated_run_waiters": {
                "protocol": PROTOCOL, "coordinator_id": "queue", "repo_spaces": 1,
            }})
            yield client

    def capture(*_args: Any, **_kwargs: Any) -> None:
        raise error

    def spawn(spec: RunSpec) -> dict[str, int]:
        spawned.append(spec)
        return {"pid": 11}

    monkeypatch.setattr(procutil, "agent_worktrees_environment", lambda: {})
    monkeypatch.setattr(procutil, "run_background_capture", capture)
    monkeypatch.setattr(cli, "_client", capable)
    monkeypatch.setattr(cli, "_spawn_detached_waiter", spawn)
    monkeypatch.setattr(remote_dispatch, "local_machine", lambda: "host")
    monkeypatch.setattr(hibernation_claims, "add_hibernation_claim", lambda *_a, **_kw: {})
    repo = "Project Name/repo"
    command = (_command(tmp_path)[0], "pr-watch", "wait", repo, "7")
    supplied = cli.build_parser().parse_args([
        "run", "--detach", "--task", task_id, "--resume", "host/wt",
        "--pr-watch-repo", repo, "--pr-watch-number", "7", "--", *command,
    ])
    if settles:
        assert delegation.probe_native_ado_target(command[0], repo, 7) is None
        assert delegation.negotiate(_args(repo), command, capable) == (
            None, None, "native_observation_unavailable",
        )
        assert _cmd_run(supplied) == 0
        assert "native_observation_unavailable" in capsys.readouterr().out
        assert deadlines and len(spawned) == 1
        return
    with pytest.raises(OwnedCleanupError) as caught:
        delegation.negotiate(_args(repo), command, capable)
    assert caught.value is error
    with pytest.raises(OwnedCleanupError) as caught:
        _cmd_run(supplied)
    assert caught.value is error
    current = queue.get(task_id)
    assert current is not None and current.status == Status.STARTED
    assert queue.list_pending_run_waiters() == [] and spawned == []


@pytest.mark.parametrize("suffix", [".cmd", ".bat"])
def test_windows_batch_shims_fall_back_before_owner_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str,
) -> None:
    factory = _owner(monkeypatch, {"repo_spaces": 1, "transitions": sorted(TRANSITIONS)})
    monkeypatch.setattr(delegation, "os", SimpleNamespace(name="nt", environ=os.environ))
    monkeypatch.setattr(delegation, "owner_request", lambda *_: pytest.fail("no owner probe"))
    command = tmp_path / ("worktrees" + suffix)
    command.touch()
    argv = (str(command), "pr-watch", "wait", "Project Name/repo", "7")
    assert delegation.native_worktrees_command(argv) is None
    assert delegation.negotiate(_args("Project Name/repo"), argv, factory) == (
        None, None, "worktrees_command_unavailable",
    )


@pytest.mark.parametrize("name", ["AZURE_DEVOPS_EXT_PAT", "AGENT_WORKTREES_BIND_PROJECT"])
def test_caller_only_environment_falls_back_before_owner_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    factory = _owner(monkeypatch)
    monkeypatch.setenv(name, "synthetic-value")
    monkeypatch.setattr(procutil, "agent_pull_requests_launch_prefix", lambda: pytest.fail("no owner probe"))
    assert delegation.negotiate(_args("Project Name/repo"), _command(tmp_path), factory) == (
        None, None, "caller_context_requires_process",
    )


@pytest.mark.parametrize("available", [False, True])
def test_windows_ps1_snapshot_uses_attributed_powershell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, available: bool,
) -> None:
    command = tmp_path / "worktrees.ps1"
    command.touch()
    monkeypatch.setattr(delegation, "os", SimpleNamespace(name="nt", environ=os.environ))
    monkeypatch.setattr(shutil, "which", lambda name: "pwsh" if available and name == "pwsh" else None)
    monkeypatch.setattr(procutil, "agent_worktrees_environment", lambda: {"safe": "value"})
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            "schema": "agent-worktrees.pr-snapshot", "version": 1,
            "provider": "azure-devops", "repo": "Project Name/repo", "pr": 7, "observation": {},
            "api_base": "https://dev.azure.com/example",
        }))

    monkeypatch.setattr(procutil, "run_background_capture", run)
    assert delegation.native_worktrees_command((str(command), "pr-watch", "wait")) == str(command)
    target = delegation.probe_native_ado_target(str(command), "Project Name/repo", 7)
    assert (target is not None) is available
    if not available:
        assert calls == []
        return
    [(argv, kwargs)] = calls
    assert argv[:4] == ["pwsh", "-NoProfile", "-NonInteractive", "-EncodedCommand"]
    assert base64.b64decode(argv[4]).decode("utf-16-le") == (
        "$ErrorActionPreference = 'Stop'; "
        "if ($PSVersionTable.PSVersion -lt [version]'7.3') { "
        "[Console]::Error.WriteLine('native PR commands require PowerShell 7.3 or newer'); "
        "exit 126 }; "
        "$PSNativeCommandArgumentPassing = 'Standard'; "
        "[Console]::InputEncoding = New-Object Text.UTF8Encoding($false); "
        "[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false); "
        "$v = [Console]::In.ReadToEnd() | ConvertFrom-Json; "
        "$nativeArguments = @($v.arguments); "
        "& $v.command @nativeArguments; exit $LASTEXITCODE"
    )
    assert kwargs == {
        "timeout": 30, "env": {"safe": "value"}, "encoding": "utf-8",
        "input_text": json.dumps({"command": str(command), "arguments": [
            "pr-watch", "snapshot", "Project Name/repo", "7", "--json",
        ]}),
    }


@pytest.mark.parametrize("supports_cwd", [False, True])
def test_real_native_watch_subscription_and_cwd_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    supports_cwd: bool,
) -> None:
    repo = "Project Name/repo"

    def native(repo: str, number: int, command: str) -> Any:
        assert command and repo and number == 7
        return importlib.import_module("agent_pull_requests.watch_contract").PRSnapshot(
            provider="azure-devops",
            observation={"fingerprints": {"votes": "v", "approvals": "a", "discussions": "d",
                                          "policies": "p", "gates": "g"}},
            native_snapshot={"repo": repo, "pr": number, "api_base": "https://example.test"},
        )

    owner = _watch_daemon(monkeypatch, tmp_path, native, supports_cwd)
    daemon, requests, registrations = owner.daemon, owner.requests, owner.registrations
    monkeypatch.chdir(tmp_path)
    provider = importlib.import_module("agent_pull_requests.watch_provider")
    target = provider.target_id(native(repo, 7, "worktrees"))
    monkeypatch.setattr(delegation, "probe_native_ado_target", lambda *_, **__: target)
    command = _command(tmp_path)[0]
    native_command = (command, "pr-watch", "wait", repo, "7")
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
            assert registrations[0]["expected_target_id"] == target
            assert daemon.compute("health", {})["capabilities"] == [
                NOTIFICATIONS, "subscriber_cwd/v1", "native_snapshots/v1", "continuous_notifications/v1",
                "native_target_match/v1",
            ]
        else:
            assert (spec, prefix, reason) == (None, None, "watch_protocol_unavailable")
            assert queue.list_pending_run_waiters() == []
            assert "register" not in requests
            args = owner.parser.parse_args([
                "subscribe", "--repo", repo, "--number", "7", "--subscriber-id", "direct",
                "--worktrees-command", command, "--acknowledged-notifications",
                "--until", "threads_changed", "--until", "policies_changed",
                "--notify-argv", "callback", "--json",
            ])
            assert owner.subscription.subscribe(args, owner.request) == 1
            assert "subscriber_cwd/v1" in json.loads(capsys.readouterr().out)["error"]
            assert "register" not in requests
        assert "health" in requests
    finally:
        daemon.close()


def test_legacy_negotiation_does_not_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = _owner(monkeypatch, probe=lambda *_: pytest.fail("no extra probe"))
    assert delegation.negotiate(_args(), ("real-wait",), factory)[2] == "negotiated"


@pytest.mark.parametrize("change,matched", [
    ({}, True),
    ({"provider": "github"}, False),
    ({"repo": "other/repo"}, False),
    ({"pr": 8}, False),
    ({"observation": None}, False),
    ({"api_base": ""}, False),
    ({"api_base": "", "observation": {"api_base": "https://dev.azure.com/example"}}, False),
    ({"schema": "other"}, False),
    ({"version": 2}, False),
])
def test_native_snapshot_probe_matches_provider_identity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                         change: dict[str, Any], matched: bool) -> None:
    factory = _owner(monkeypatch, {"repo_spaces": 1}, probe=delegation.probe_native_ado_target)
    command = _command(tmp_path)
    monkeypatch.setattr(procutil, "agent_worktrees_environment", lambda: {"safe": "value"})

    def run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        assert argv == [command[0], "pr-watch", "snapshot", "Project Name/repo", "7", "--json"]
        assert 0 < kwargs.pop("timeout") <= 30
        assert kwargs == {"env": {"safe": "value"}}
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            "schema": "agent-worktrees.pr-snapshot", "version": 1, "provider": "azure-devops",
            "repo": "Project Name/repo", "pr": 7, "observation": {},
            "api_base": "https://dev.azure.com/example/", **change,
        }))

    monkeypatch.setattr(procutil, "run_background_capture", run)
    expected = hashlib.sha256(json.dumps(
        ["azure-devops", "https://dev.azure.com/example", "Project Name/repo", 7]).encode()).hexdigest()
    assert delegation.probe_native_ado_target(command[0], "Project Name/repo", 7) == (
        expected if matched else None)
    assert delegation.negotiate(_args("Project Name/repo"), command, factory)[2] == (
        "negotiated" if matched else "native_observation_unavailable")


def test_native_probe_binds_the_observation_endpoint_like_the_watch_owner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "agent-pull-requests" / "src"))
    provider = importlib.import_module("agent_pull_requests.watch_provider")
    contract = importlib.import_module("agent_pull_requests.watch_contract")
    observation = {"api_base": "https://dev.azure.com/example/"}
    data = {
        "schema": "agent-worktrees.pr-snapshot", "version": 1, "provider": "azure-devops",
        "repo": "Project Name/repo", "pr": 7, "observation": observation,
    }
    monkeypatch.setattr(procutil, "agent_worktrees_environment", lambda: {})
    monkeypatch.setattr(procutil, "run_background_capture", lambda *_a, **_kw: SimpleNamespace(
        returncode=0, stdout=json.dumps(data)))
    owner_target = provider.target_id(contract.PRSnapshot(
        provider="azure-devops", observation=observation, native_snapshot=data))
    command = _command(tmp_path)[0]
    assert delegation.probe_native_ado_target(command, "Project Name/repo", 7) == owner_target


@pytest.mark.parametrize("read_seconds,remaining", [(18.0, 12.0), (30.0, None)])
def test_native_reads_share_one_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read_seconds: float, remaining: float | None,
) -> None:
    clock = [1000.0]

    def slow_probe(*_: Any, timeout: float) -> str:
        assert timeout == pytest.approx(30.0)
        clock[0] += read_seconds
        return "a" * 64

    factory = _owner(monkeypatch, {"repo_spaces": 1}, probe=slow_probe)
    monkeypatch.setattr(delegation, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    fake_owner = delegation.owner_request
    qualify_timeouts: list[float] = []

    def owner_request(prefix: list[str], *args: str, timeout: float = 30.0) -> dict[str, Any]:
        if args[0] == "qualify-target":
            qualify_timeouts.append(timeout)
        return fake_owner(prefix, *args, timeout=timeout)

    monkeypatch.setattr(delegation, "owner_request", owner_request)
    reason = delegation.negotiate(_args("Project Name/repo"), _command(tmp_path), factory)[2]
    if remaining is None:
        assert reason == "native_observation_unavailable" and qualify_timeouts == []
    else:
        assert reason == "negotiated" and len(qualify_timeouts) == 1
        assert qualify_timeouts[0] == pytest.approx(remaining)


# Emits a real native envelope whose endpoint depends on the reading process environment.
_SNAPSHOT_BODY = """\
import json, os, sys
api_base = os.environ.get("TEST_ADO_API_BASE", "https://dev.azure.com/org-a")
repo, number = sys.argv[3], int(sys.argv[4])
observation = {
    "schema": "agent-worktrees.pr-observation", "version": 1, "provider": "azure-devops",
    "repo": repo, "number": number, "head_sha": "head", "complete": True,
    "fingerprints": dict.fromkeys(("votes", "approvals", "discussions", "policies", "gates"), "f"),
    "votes": [], "approval_events": [], "discussions": [], "policies": [], "gates": [], "errors": [],
}
print(json.dumps({
    "schema": "agent-worktrees.pr-snapshot", "version": 1, "provider": "azure-devops",
    "repo": repo, "pr": number, "api_base": api_base, "pr_state": "open", "merged": False,
    "mergeable": None, "head_sha": "head", "base_ref": "main", "checks_state": "",
    "title": "title", "draft": False, "observation": observation,
}))
"""


@pytest.mark.skipif(os.name == "nt" and not shutil.which("pwsh"), reason="native .ps1 needs pwsh")
@pytest.mark.parametrize("scenario", ["match", "other_owner_environment", "drift_before_register"])
def test_real_watch_owner_qualifies_native_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    body = tmp_path / "snapshot.py"
    body.write_text(_SNAPSHOT_BODY, encoding="utf-8")
    if os.name == "nt":
        script = tmp_path / "worktrees.ps1"
        script.write_text(f"& '{sys.executable}' '{body}' @args\nexit $LASTEXITCODE\n", encoding="utf-8")
    else:
        script = tmp_path / "worktrees"
        script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{body}" "$@"\n', encoding="utf-8")
        script.chmod(0o755)
    monkeypatch.delenv("TEST_ADO_API_BASE", raising=False)
    owner = _watch_daemon(monkeypatch, tmp_path)
    if scenario == "other_owner_environment":
        # Only the caller resolves org-b; the resident owner keeps resolving org-a.
        monkeypatch.setattr(procutil, "agent_worktrees_environment",
                            lambda: {**os.environ, "TEST_ADO_API_BASE": "https://dev.azure.com/org-b"})
    repo = "Project Name/repo"
    native_command = (str(script), "pr-watch", "wait", repo, "7")
    queue = TaskQueue(tmp_path / "tasks.db")
    task_id = task(queue)
    try:
        spec, prefix, reason = delegation.negotiate(_args(repo), native_command, client_factory(queue))
        assert "qualify_target" in owner.requests
        if scenario == "other_owner_environment":
            assert (spec, prefix, reason) == (None, None, "native_observation_unavailable")
            assert queue.list_pending_run_waiters() == [] and owner.registrations == []
            assert owner.daemon._registry.snapshot_state() == []
            return
        assert spec is not None and prefix is not None and reason == "negotiated"
        prepared = prepare(queue, task_id, spec)
        if scenario == "drift_before_register":
            monkeypatch.setenv("TEST_ADO_API_BASE", "https://dev.azure.com/org-c")
        result = delegation.activate(_args(), RunSpec(command=native_command, task_id=task_id),
                                     prepared, prefix, client_factory(queue))
        targets = [entry["target_id"] for entry in owner.daemon._registry.snapshot_state()]
        if scenario == "drift_before_register":
            assert result["detached"] is False and targets == []
            return
        assert result["detached"] is True
        provider = importlib.import_module("agent_pull_requests.watch_provider")
        contract = importlib.import_module("agent_pull_requests.watch_contract")
        assert targets == [provider.target_id(contract.PRSnapshot(
            provider="azure-devops",
            native_snapshot={"api_base": "https://dev.azure.com/org-a", "repo": repo, "pr": 7},
        ))]
    finally:
        owner.daemon.close()


def test_activate_native_and_callback_strip_large_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch import delegated_waiter_callback as callback
    queue = TaskQueue(tmp_path / "tasks.db")
    task_id = task(queue)
    spec = {**identity(queue), "repo": "Project Name/repo", "until": ["threads_changed", "merged"]}
    prepared = prepare(queue, task_id, spec)
    command = _command(tmp_path)
    monkeypatch.setitem(delegation._QUALIFIED_TARGETS, spec["preparation_id"], "a" * 64)
    captured: list[list[str]] = []
    def subscribe(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        captured.append(argv)
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            "registered": True, "registration_id": "registration", "target_id": "a" * 64,
            "notification_protocol": NOTIFICATIONS, "snapshot_protocol": "agent-worktrees.pr-snapshot/v1",
        }))
    monkeypatch.setattr(procutil, "run_background_capture", subscribe)
    monkeypatch.setattr(delegation, "callback_prefix", lambda _: ["callback"])
    result = delegation.activate(_args(), RunSpec(command=command, task_id=task_id), prepared, ["owner"], client_factory(queue))
    assert result["detached"] is True
    assert captured[0][captured[0].index("--worktrees-command") + 1] == command[0]
    assert captured[0][captured[0].index("--expected-target-id") + 1] == "a" * 64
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


@pytest.mark.parametrize("echo", [{"snapshot_protocol": "wrong"}, {"target_id": "b" * 64}])
def test_activate_rejects_wrong_native_registration_echo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, echo: dict[str, str],
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task_id = task(queue)
    spec = {**identity(queue), "repo": "Project Name/repo"}
    prepared = prepare(queue, task_id, spec)
    monkeypatch.setattr(delegation, "callback_prefix", lambda _: ["callback"])
    monkeypatch.setattr(delegation, "probe_native_ado_target", lambda *_: "a" * 64)
    monkeypatch.setattr(procutil, "run_background_capture", lambda *_a, **_kw: SimpleNamespace(
        returncode=0, stdout=json.dumps({
            "registered": True, "registration_id": "registration", "target_id": "a" * 64,
            "notification_protocol": NOTIFICATIONS,
            "snapshot_protocol": "agent-worktrees.pr-snapshot/v1", **echo,
        })))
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


@pytest.mark.parametrize("order", ["cool-before-arm", "arm-before-stale-cold", "never-arm", "abort"])
def test_waiter_arm_and_cooling_orders_release_only_active_opt_in(tmp_path: Path, order: str) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task_id, reservation = _suspended(queue, release=True, state="preparing")
    preparing = queue.list_pending_run_waiters()[0]
    if order in ("cool-before-arm", "never-arm", "abort"):
        cold = queue.record_cold(reservation.key, release_exclusive=False)
        assert cold.state == SpawnState.COLD and cold.exclusive_released is False
    if order in ("cool-before-arm", "arm-before-stale-cold"):
        armed = queue.arm_run_waiter(task_id, generation=preparing["generation"], pid=11,
                                     host="host", start_token="token")
        assert armed is not None and armed["state"] == "active"
    if order == "arm-before-stale-cold":
        assert _reservation(queue, reservation.key).exclusive_released is False
        cold = queue.record_cold(reservation.key, release_exclusive=False)
        assert cold.state == SpawnState.COLD and cold.exclusive_released is True
    if order == "abort":
        cancelled = queue.cancel_preparing_run_waiter(task_id, generation=preparing["generation"],
                                                      reason="cancelled before arm")
        assert cancelled is not None and cancelled["state"] == "retired"
        queue.record_cold(reservation.key, release_exclusive=False)
    current = _reservation(queue, reservation.key)
    released = order in ("cool-before-arm", "arm-before-stale-cold")
    assert current.exclusive_released is released
    sibling = queue.create("sibling", exclusive_key="shared")
    sibling_reservation, ok = queue.reserve_spawn(sibling.id)
    assert ok is released
    if released:
        assert sibling_reservation.task_id == sibling.id
        assert queue.record_spawn(sibling_reservation.key, session_handle="local-body:sibling",
                                  startup_complete=True, startup_revision=1).state == SpawnState.SPAWNED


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
