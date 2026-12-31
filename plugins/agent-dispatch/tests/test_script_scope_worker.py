"""Verify script scope custody with a synthetic systemd receiver, never a native unit."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from agent_procutil import linux_daemon_scope

from agent_dispatch import (
    install_paths,
    script_scope_runner,
    script_scope_settlement,
    script_scope_worker,
    spawn_script_body,
    supervisor_lane_status,
    supervisor_native_lifecycle,
)
from agent_dispatch.client import DispatchClient, DispatchError
from agent_dispatch.queue_records import SpawnState, Status, TaskError
from agent_dispatch.supervisor import Supervisor
from tests._helpers import TEST_REPO
from tests._helpers import RepoDefaultingQueue as TaskQueue
from tests.test_supervisor import QueueBackedClient

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux cgroup receipts")


def test_lane_runner_requalifies_after_environment_and_executable_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = tmp_path / "systemd-run"
    runner.write_text("first", encoding="ascii")
    runner.chmod(0o700)
    calls: list[str] = []
    monkeypatch.setattr(linux_daemon_scope, "caller_unit", lambda: "fixture.service")

    def version(path: str, env: dict[str, str], *, cwd: str) -> int:
        assert path == str(runner) and cwd == str(tmp_path)
        calls.append(env.get("LANG", ""))
        return 254 if runner.read_text(encoding="ascii") == "first" else 253

    monkeypatch.setattr(linux_daemon_scope, "runner_version", version)
    qualification = script_scope_runner.RunnerQualification()
    env = {"PATH": str(tmp_path)}

    def argv(instance: str) -> list[str]:
        return qualification.command(["fixture-worker"], instance, env, cwd=str(tmp_path))

    assert "--unit=agent-daemon-first.scope" in argv("first")
    assert "--unit=agent-daemon-second.scope" in argv("second")
    assert calls == [""]
    env["LANG"] = "C"
    assert "--expand-environment=no" in argv("third")
    replacement = tmp_path / "new-runner"
    replacement.write_text("second", encoding="ascii")
    replacement.chmod(0o700)
    replacement.replace(runner)
    assert "--expand-environment=no" not in argv("fourth")
    assert calls == ["", "C", "C"]


def test_scoped_launcher_rejects_nonunified_cgroup_before_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    is_file = Path.is_file
    monkeypatch.setattr(
        Path, "is_file",
        lambda path: path != Path("/sys/fs/cgroup/cgroup.controllers") and is_file(path),
    )
    monkeypatch.setattr(install_paths, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("unqualified launch"))
    client = SimpleNamespace(record_spawn=lambda *a, **k: pytest.fail("unqualified publication"))
    token = supervisor_lane_status.RESTART_NATIVE_LANE.set(True)
    try:
        ok, result = spawn_script_body.make_script_spawn()({
            "id": "fixture", "payload_inline": json.dumps({"argv": ["fixture-body"]}),
            "_script_scope_startup": {"key": "fixture", "revision": 1, "client": client},
        })
    finally:
        supervisor_lane_status.RESTART_NATIVE_LANE.reset(token)
    assert not ok and "unified cgroup v2" in result["error"]
    assert not (tmp_path / "run").exists()


@pytest.mark.parametrize("view", ["foreign-host", "foreign-pid", "foreign-cgroup", "reboot"])
def test_started_receipt_requires_local_origin_before_probing_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, view: str,
) -> None:
    folder = tmp_path / ("c" * 32)
    folder.mkdir(mode=0o700)
    path = folder / "task.json"
    receipt = folder / "started.json"
    origin_boot = "11111111-1111-1111-1111-111111111111"
    reboot = "22222222-2222-2222-2222-222222222222"
    pid_ns = script_scope_worker._INITIAL_PID_NS
    unit = f"agent-daemon-{folder.name}.scope"
    scope = {"scope": unit}
    receipt.write_text(json.dumps({
        "binding": scope, "pid": 42, "birth": f"linux:{origin_boot}:{pid_ns}:17",
        "cgroup": f"/disposable-fixture.slice/{unit}", "host": "origin", "cgroup_ns": 10,
    }), encoding="utf-8")
    receipt.chmod(0o600)
    monkeypatch.setattr(
        script_scope_worker, "_failure_domain", lambda: (
            f"linux:{reboot if view == 'reboot' else origin_boot}:"
            f"{pid_ns + int(view == 'foreign-pid')}"
        ),
    )
    monkeypatch.setattr(
        script_scope_worker, "_failure_host",
        lambda: "foreign" if view == "foreign-host" else "origin",
    )
    monkeypatch.setattr(
        script_scope_worker, "_cgroup_namespace", lambda: 11 if view == "foreign-cgroup" else 10,
    )

    def process(pid: int, birth: str) -> str:
        pytest.fail("origin proof must decide before probing local PID state")

    monkeypatch.setattr(script_scope_worker, "identity_state", process)
    assert script_scope_worker.verdict(path, scope) == ("gone" if view == "reboot" else "unknown")


@pytest.mark.parametrize(("mount_root", "observed"), [
    ("/", "gone"), ("/restricted", "unknown"), ("/overmounted", "unknown"),
])
def test_missing_scope_is_not_absence_from_a_restricted_cgroup_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mount_root: str, observed: str,
) -> None:
    mount = tmp_path / "cgroups"
    mount.mkdir()
    (mount / "cgroup.controllers").touch()
    folder = tmp_path / ("c" * 32)
    folder.mkdir(mode=0o700)
    unit = f"agent-daemon-{folder.name}.scope"
    scope = {"scope": unit}
    domain = "linux:11111111-1111-1111-1111-111111111111:4026531836"
    receipt = folder / "started.json"
    info = mount.stat()
    receipt.write_text(json.dumps({
        "binding": scope, "pid": 42, "birth": f"{domain}:17", "cgroup": f"/test.slice/{unit}",
        "host": "origin", "cgroup_ns": 10, "cgroup_view": [info.st_dev, info.st_ino],
    }), encoding="utf-8")
    receipt.chmod(0o600)
    monkeypatch.setattr(script_scope_worker, "_CGROUP_ROOT", mount)
    monkeypatch.setattr(script_scope_worker, "_failure_domain", lambda: domain)
    monkeypatch.setattr(script_scope_worker, "_failure_host", lambda: "origin")
    monkeypatch.setattr(script_scope_worker, "_cgroup_namespace", lambda: 10)
    monkeypatch.setattr(script_scope_worker, "identity_state", lambda *_: "dead")
    root = "/" if mount_root == "/overmounted" else mount_root
    lines = f"24 2 0:27 {root} {mount} ro - cgroup2 cgroup rw\n"
    if mount_root == "/overmounted":
        lines += f"25 24 0:32 / {mount}/test.slice rw - tmpfs tmpfs rw\n"
    read_text = Path.read_text

    def mountinfo(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == Path("/proc/self/mountinfo"):
            return lines
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", mountinfo)
    assert script_scope_worker.verdict(folder / "task.json", scope) == observed


def test_unpublished_sweep_reuses_inventory_and_backs_off_until_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(install_paths, "install_dir", lambda: tmp_path)
    clock = [100.0]
    path = tmp_path / "fixture"
    scans, probes = [], []
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def inventory(roots: tuple[Path, ...]) -> list[Path]:
        scans.append(clock[0])
        return [path]

    monkeypatch.setattr(script_scope_settlement, "_failure_inventory", inventory)
    monkeypatch.setattr(
        script_scope_settlement, "_sweep_unpublished_failure",
        lambda _, path: probes.append((clock[0], path)),
    )
    owner = cast(Supervisor, SimpleNamespace(
        _scope_failure_inventory=None, _scope_failure_scan_after=None,
        _scope_failure_probe_after=0,
    ))
    for now in (100.0, 100.5, 102.0, 103.0, 115.0):
        clock[0] = now
        script_scope_settlement.sweep_unpublished(owner)
    assert scans == [100.0, 115.0]
    assert probes == [(100.0, path), (102.0, path), (115.0, path)]


@pytest.mark.parametrize("admitted", [True, False])
def test_native_script_scope_is_reserved_before_launch_and_not_replayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admitted: bool,
) -> None:
    events: list[str] = []
    current: dict[str, Any] = {
        "key": "reservation:fixture", "task_id": "task-fixture",
        "state": SpawnState.SPAWNED, "startup_complete": False,
    }
    cgroup = ""
    birth = "linux:boot:123:456"
    synced: list[Path] = []
    sync = script_scope_worker.sync_scope_dir

    def sync_directory(path: Path) -> None:
        sync(path)
        synced.append(path)

    monkeypatch.setattr(script_scope_worker, "sync_scope_dir", sync_directory)

    def publish(key: str, **kwargs: Any) -> dict[str, Any]:
        assert key == current["key"]
        events.append("complete" if kwargs.get("startup_complete") else "reserve")
        if not kwargs.get("startup_complete"):
            handle = spawn_script_body._parse_script_body_handle(kwargs["session_handle"])
            assert handle is not None and handle[3] is not None
            payload = Path(handle[3])
            parent = tmp_path / "run" / "script-worker-scopes"
            assert synced == [tmp_path, parent.parent, parent, payload.parent, parent]
            assert script_scope_worker.preparation_path(payload).is_file()
        current.update(kwargs)
        return current

    client = SimpleNamespace(record_spawn=publish)
    monkeypatch.setattr(install_paths, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(
        supervisor_native_lifecycle, "native_restart_unit",
        lambda: "agent-dispatch-supervisor-fixture.service",
    )
    monkeypatch.setattr(script_scope_worker, "birth_identity", lambda pid: birth)
    monkeypatch.setattr(script_scope_worker, "_cgroup", lambda pid: cgroup)
    monkeypatch.setattr(
        script_scope_worker, "identity_state",
        lambda pid, witness: "matching" if pid == os.getpid() and witness == birth else "reused",
    )
    monkeypatch.setattr(
        script_scope_runner.RunnerQualification, "command",
        lambda _self, command, instance, *_args, **_kw: [
            "fixture-systemd-run", f"--unit=agent-daemon-{instance}.scope", "--", *command,
        ],
    )

    def start(command: list[str], *, env: dict[str, str], **_: Any) -> SimpleNamespace:
        nonlocal cgroup
        assert events == ["reserve"]
        events.append("launch")
        original = Path(env["AGENT_DISPATCH_SCRIPT_TASK_FILE"])
        assert not script_scope_worker.preparation_path(original).exists()
        assert env["DBUS_SESSION_BUS_ADDRESS"] == "fixture-supervisor-bus"
        binding = json.loads(env["AGENT_DISPATCH_SCRIPT_SCOPE_BINDING"])
        assert command[1] == f"--unit={binding['scope']}"
        cgroup = f"/user.slice/{binding['scope']}"
        with monkeypatch.context() as child:
            for name in (
                "AGENT_DISPATCH_SCRIPT_SCOPE_BINDING", "AGENT_DISPATCH_SCRIPT_TASK_FILE",
                "AGENT_DISPATCH_SCRIPT_TASK_ID", "AGENT_DISPATCH_SCRIPT_WORKER_ID",
            ):
                child.setenv(name, env[name])
            if admitted:
                def execute(exe: str, argv: list[str], child_env: dict[str, str]) -> None:
                    assert child_env["DBUS_SESSION_BUS_ADDRESS"] == "fixture-worker-bus"
                    events.append(f"exec:{exe}")

                child.setattr(os, "execvpe", execute)
                script_scope_worker.enter_worker(command[7:])
                return SimpleNamespace(pid=os.getpid(), poll=lambda: None)
            cgroup = "/user.slice/wrong.scope"
            with pytest.raises(ValueError, match="reservation-owned scope"):
                script_scope_worker.enter_worker(command[7:])
        return SimpleNamespace(pid=os.getpid(), poll=lambda: 78)

    monkeypatch.setattr(subprocess, "Popen", start)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "fixture-supervisor-bus")
    task = {
        "id": "task-fixture", "payload_inline": json.dumps({
            "argv": ["fixture-body"], "env": {"DBUS_SESSION_BUS_ADDRESS": "fixture-worker-bus"},
        }),
        "_script_scope_startup": {"key": current["key"], "revision": 1, "client": client},
    }
    token = supervisor_lane_status.RESTART_NATIVE_LANE.set(True)
    try:
        ok, result = spawn_script_body.make_script_spawn()(task)
        assert ok is admitted
        expected = ["reserve", "launch"] + (["exec:fixture-body"] if admitted else [])
        assert events == expected
        assert spawn_script_body.make_script_spawn()(task)[1]["retained"] is True
    finally:
        supervisor_lane_status.RESTART_NATIVE_LANE.reset(token)

    replacement = cast(Supervisor, SimpleNamespace(client=client))
    script_scope_settlement.complete_proved_script_startup(replacement, current)
    assert ("complete" in events) is admitted
    if admitted:
        assert result["session"] == current["session_handle"]
        cgroup = "/user.slice/foreign.scope"
        assert spawn_script_body.script_body_verdict(
            result["session"], 0, None, lambda *_: pytest.fail("lost native receipt"),
        ) == "unknown"


def test_closed_preparation_is_recovered_after_interruption_in_mkdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = queue.create("controlled script worker")
    reservation, _ = queue.reserve_spawn(task.id)
    monkeypatch.setattr(install_paths, "install_dir", lambda: tmp_path)
    parent = tmp_path / "run" / "script-worker-scopes"
    client = cast(DispatchClient, QueueBackedClient(queue))
    owner = Supervisor(
        client, spawn_fn=spawn_script_body.make_script_spawn(), repo=TEST_REPO, machine="fixture",
    )
    mkdir = Path.mkdir

    class Interrupted(BaseException):
        pass

    def interrupt(path: Path, *args: Any, **kwargs: Any) -> None:
        mkdir(path, *args, **kwargs)
        if path.parent == parent:
            assert script_scope_worker.preparation_path(path / "task.json").is_file()
            raise Interrupted()

    token = supervisor_lane_status.RESTART_NATIVE_LANE.set(True)
    try:
        prepared = owner._prepare_spawn_task(
            {**asdict(task), "payload_inline": json.dumps({"argv": ["fixture"]})},
            asdict(reservation),
        )
        with monkeypatch.context() as interrupted, pytest.raises(Interrupted):
            interrupted.setattr(Path, "mkdir", interrupt)
            owner.spawn_fn(prepared)
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("unconfirmed launch"))
        assert owner.spawn_fn(prepared)[1]["retained"]
    finally:
        supervisor_lane_status.RESTART_NATIVE_LANE.reset(token)
    assert queue.get_reservation(reservation.key) == reservation
    monkeypatch.setattr(script_scope_worker, "identity_state", lambda *_: "dead")
    assert owner.release_requested_bodies() == 0
    assert len(list(parent.iterdir())) == 2  # The active row still fences the attempt.
    closed = queue.fail_spawn(reservation.key, detail="independently closed")
    replacement = Supervisor(
        client, spawn_fn=lambda _: pytest.fail("unexpected launch"), repo=TEST_REPO,
        machine="fixture",
    )
    assert replacement.release_requested_bodies() == 0
    assert not list(parent.iterdir()) and queue.get_reservation(reservation.key) == closed


def test_published_preparation_is_recovered_only_after_creator_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = queue.create("controlled script worker")
    reservation, _ = queue.reserve_spawn(task.id)
    monkeypatch.setattr(install_paths, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(
        supervisor_native_lifecycle, "native_restart_unit", lambda: "fixture.service",
    )
    monkeypatch.setattr(script_scope_runner.RunnerQualification, "command", lambda *a, **k: ["x"])
    client = cast(DispatchClient, QueueBackedClient(queue))
    owner = Supervisor(
        client, spawn_fn=spawn_script_body.make_script_spawn(), repo=TEST_REPO, machine="fixture",
    )
    publish = client.record_spawn

    class Interrupted(BaseException):
        pass

    def interrupt(*args: Any, **kwargs: Any) -> None:
        publish(*args, **kwargs)
        raise Interrupted()

    token = supervisor_lane_status.RESTART_NATIVE_LANE.set(True)
    try:
        prepared = owner._prepare_spawn_task(
            {**asdict(task), "payload_inline": json.dumps({"argv": ["fixture"]})},
            asdict(reservation),
        )
        with monkeypatch.context() as interrupted, pytest.raises(Interrupted):
            interrupted.setattr(client, "record_spawn", interrupt)
            interrupted.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("launch"))
            owner.spawn_fn(prepared)
    finally:
        supervisor_lane_status.RESTART_NATIVE_LANE.reset(token)
    assert owner.reconcile() == 0
    assert owner.release_requested_bodies() == 0
    row = queue.get_reservation(reservation.key)
    assert row is not None and row.state == SpawnState.SPAWNED and not row.startup_complete
    monkeypatch.setattr(script_scope_worker, "identity_state", lambda *_: "dead")
    assert owner.reconcile() == 0
    assert owner.release_requested_bodies() == 1
    row = queue.get_reservation(reservation.key)
    assert row is not None and row.state == SpawnState.FAILED and row.startup_fenced
    assert row.conclusion_state == "complete"
    assert not list((tmp_path / "run" / "script-worker-scopes").iterdir())


def test_scoped_startup_with_carried_handle_completes_at_published_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = queue.create("controlled script worker")
    prior, _ = queue.reserve_spawn(task.id)
    queue.record_spawn(prior.key, session_handle="carried-session", worktree="wt-fixture")
    queue.fail_spawn(prior.key)
    monkeypatch.setattr(install_paths, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(
        supervisor_native_lifecycle, "native_restart_unit", lambda: "fixture.service",
    )
    monkeypatch.setattr(script_scope_runner.RunnerQualification, "command", lambda *a, **k: ["x"])
    birth = "linux:boot:123:456"
    monkeypatch.setattr(script_scope_worker, "birth_identity", lambda pid: birth)
    monkeypatch.setattr(script_scope_worker, "identity_state", lambda *_: "matching")
    task_data = asdict(task)
    task_data["payload_inline"] = json.dumps({"argv": ["fixture-body"]})

    def start(_: list[str], *, env: dict[str, str], **kwargs: Any) -> SimpleNamespace:
        bound = json.loads(env["AGENT_DISPATCH_SCRIPT_SCOPE_BINDING"])
        current = queue.latest_reservation(task.id)
        assert current is not None and current.key != prior.key
        assert not current.startup_complete and current.startup_revision == 2 == bound["revision"]
        cgroup = f"/user.slice/{bound['scope']}"
        monkeypatch.setattr(script_scope_worker, "_cgroup", lambda pid: cgroup)
        with monkeypatch.context() as child:
            for name in (
                "AGENT_DISPATCH_SCRIPT_SCOPE_BINDING", "AGENT_DISPATCH_SCRIPT_TASK_FILE",
                "AGENT_DISPATCH_SCRIPT_TASK_ID", "AGENT_DISPATCH_SCRIPT_WORKER_ID",
            ):
                child.setenv(name, env[name])
            child.setattr(os, "execvpe", lambda *_: None)
            script_scope_worker.enter_worker(["--", "fixture-body"])
        return SimpleNamespace(pid=os.getpid(), poll=lambda: None)

    monkeypatch.setattr(subprocess, "Popen", start)
    client = cast(DispatchClient, QueueBackedClient(queue))
    sup = Supervisor(
        client, spawn_fn=spawn_script_body.make_script_spawn(), repo=TEST_REPO, machine="fixture",
    )
    monkeypatch.setattr(sup, "_eligible", lambda now: [task_data])
    token = supervisor_lane_status.RESTART_NATIVE_LANE.set(True)
    try:
        assert sup.poll_once() == [task.id]
    finally:
        supervisor_lane_status.RESTART_NATIVE_LANE.reset(token)
    current = queue.latest_reservation(task.id)
    assert current is not None and current.startup_revision == 2 and current.startup_complete


def test_queue_rejects_scope_bound_to_prepublication_revision_when_replacing_handle(
    tmp_path: Path,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = queue.create("controlled script worker")
    prior, _ = queue.reserve_spawn(task.id)
    queue.record_spawn(prior.key, session_handle="carried-session", worktree="wt-fixture")
    queue.fail_spawn(prior.key)
    reservation, _ = queue.reserve_spawn(task.id)
    assert reservation.session_handle == "carried-session" and reservation.startup_revision == 1
    handle = spawn_script_body._encode_script_body_handle(
        "script-fixture", 0, None, scope={
            "worker": "script-fixture", "task": task.id, "reservation": reservation.key,
            "revision": 1,
        },
    )
    with pytest.raises(TaskError, match="exact unpublished startup revision"):
        queue.record_spawn(reservation.key, session_handle=handle, startup_revision=1)
    assert queue.get_reservation(reservation.key) == reservation


@pytest.mark.parametrize("explicit_handle", [False, True])
def test_queue_cannot_reopen_scoped_startup_with_the_prior_revision(
    tmp_path: Path, explicit_handle: bool,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = queue.create("controlled script worker")
    reservation, _ = queue.reserve_spawn(task.id)
    revision = reservation.startup_revision
    handle = spawn_script_body._encode_script_body_handle(
        "script-fixture", 0, None, scope={
            "worker": "script-fixture", "task": task.id, "reservation": reservation.key,
            "revision": revision,
        },
    )
    queue.record_spawn(reservation.key, session_handle=handle, startup_revision=revision)
    completed = queue.record_spawn(
        reservation.key, session_handle=handle, startup_revision=revision, startup_complete=True,
    )
    with pytest.raises(TaskError, match="exact unpublished startup revision"):
        queue.record_spawn(
            reservation.key, startup_revision=revision, startup_complete=False,
            session_handle=handle if explicit_handle else None,
        )
    assert queue.get_reservation(reservation.key) == completed


@pytest.mark.parametrize(("publication", "interruption"), [
    ("committed", None), ("readback-unavailable", None), ("uncommitted", "payload"),
    ("uncommitted", "directory"), ("uncommitted", "parent-sync"),
])
def test_ambiguous_scoped_publication_proves_nonlaunch_without_releasing_another_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, publication: str, interruption: str | None,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = queue.create("controlled script worker", exclusive_key="fixture:exclusive")
    prior, _ = queue.reserve_spawn(task.id)
    queue.record_spawn(prior.key, session_handle="carried-session", worktree="wt-fixture")
    queue.fail_spawn(prior.key)
    reservation, _ = queue.reserve_spawn(task.id)
    monkeypatch.setattr(install_paths, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(
        supervisor_native_lifecycle, "native_restart_unit", lambda: "fixture.service",
    )
    monkeypatch.setattr(script_scope_runner.RunnerQualification, "command", lambda *a, **k: ["x"])
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("unconfirmed launch"))
    client = cast(DispatchClient, QueueBackedClient(queue))
    publish = client.record_spawn
    contender = queue.create("another task", exclusive_key="fixture:exclusive")

    def lost_reply(key: str, **kwargs: Any) -> None:
        if publication != "uncommitted":
            publish(key, **kwargs)
        raise DispatchError(503, "scope publication reply lost")

    sup = Supervisor(
        client, spawn_fn=spawn_script_body.make_script_spawn(), repo=TEST_REPO, machine="fixture",
    )
    token = supervisor_lane_status.RESTART_NATIVE_LANE.set(True)
    try:
        prepared = sup._prepare_spawn_task(
            {**asdict(task), "payload_inline": json.dumps({"argv": ["fixture"]})},
            asdict(reservation),
        )
        with monkeypatch.context() as interrupted:
            interrupted.setattr(client, "record_spawn", lost_reply)
            if publication == "readback-unavailable":
                def unavailable(_: str) -> None:
                    raise DispatchError(503, "publication readback unavailable")

                interrupted.setattr(client, "get_reservation", unavailable)
            ok, result = sup.spawn_fn(prepared)
        assert not ok and result["retained"]
        assert not sup.spawn_fn(prepared)[0]
    finally:
        supervisor_lane_status.RESTART_NATIVE_LANE.reset(token)
    assert not queue.reserve_spawn(contender.id)[1]
    current = queue.get_reservation(reservation.key)
    assert current is not None and not current.startup_complete
    if publication == "uncommitted":
        assert current == reservation
        staged = list((tmp_path / "run" / "script-worker-scopes").glob("*/launch-failed.json"))
        assert len(staged) == 1
        receipt = staged[0]
        payload = receipt.with_name("task.json")
        folder = receipt.parent
        marker = folder.parent / f".retiring-{folder.name}.json"
        assert sup.release_requested_bodies() == 0
        assert receipt.exists() and payload.exists()
        assert queue.get_reservation(reservation.key) == reservation
        independently_closed = queue.fail_spawn(reservation.key, detail="carried handle resolved")
        replacement = Supervisor(
            client, spawn_fn=lambda _: pytest.fail("unexpected launch"), repo=TEST_REPO,
            machine="fixture",
        )
        original_unlink = Path.unlink
        original_rmdir = Path.rmdir
        original_sync = script_scope_worker.sync_scope_dir

        def interrupt_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
            if path == payload:
                assert marker.exists()
                raise OSError("payload unlink interrupted")
            original_unlink(path, *args, **kwargs)

        def interrupt_rmdir(path: Path) -> None:
            if path == folder:
                assert marker.exists() and not receipt.exists()
                raise OSError("rmdir interrupted after receipt unlink")
            original_rmdir(path)

        def interrupt_sync(path: Path) -> None:
            if path == folder.parent and not folder.exists():
                assert marker.exists()
                raise OSError("final scope-parent sync interrupted")
            original_sync(path)

        with monkeypatch.context() as interrupted:
            if interruption == "payload":
                interrupted.setattr(Path, "unlink", interrupt_unlink)
            elif interruption == "directory":
                interrupted.setattr(Path, "rmdir", interrupt_rmdir)
            else:
                interrupted.setattr(script_scope_worker, "sync_scope_dir", interrupt_sync)
            assert replacement.release_requested_bodies() == 0
        assert marker.exists()
        assert receipt.exists() == payload.exists() == (interruption == "payload")
        assert folder.exists() == (interruption != "parent-sync")
        resumed = Supervisor(
            client, spawn_fn=lambda _: pytest.fail("unexpected launch"), repo=TEST_REPO,
            machine="fixture",
        )
        assert resumed.release_requested_bodies() == 0
        assert not folder.exists() and not marker.exists()
        assert queue.get_reservation(reservation.key) == independently_closed
        return
    assert current.startup_revision == 2
    if publication == "readback-unavailable":
        assert current.state == SpawnState.SPAWNED and not current.startup_fenced
        assert sup.reconcile() == 0
    else:
        assert current.state == SpawnState.RELEASING and current.startup_fenced
    assert sup.release_requested_bodies() == 1
    final = queue.get_reservation(reservation.key)
    assert final is not None and final.state == SpawnState.FAILED
    assert final.startup_fenced and final.conclusion_state == "complete"
    assert not list((tmp_path / "run" / "script-worker-scopes").iterdir())
    assert queue.reserve_spawn(contender.id)[1]


@pytest.mark.parametrize("proved", [False, True])
def test_replacement_completes_only_proved_startup_during_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, proved: bool,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = queue.create("controlled script worker")
    reservation, _ = queue.reserve_spawn(task.id)
    monkeypatch.setattr(install_paths, "install_dir", lambda: tmp_path)
    scope = {
        "reservation": reservation.key, "task": task.id, "worker": "script-fixture",
        "revision": reservation.startup_revision,
    }
    handle = spawn_script_body._encode_script_body_handle(
        "script-fixture", 0, None,
        task_file=str(tmp_path / "run" / "script-worker-scopes" / ("a" * 32) / "task.json"),
        scope=scope,
    )
    queue.record_spawn(
        reservation.key, session_handle=handle, startup_revision=reservation.startup_revision,
    )
    released = queue.request_spawn_release(reservation.key, detail="concurrent release")
    assert released.state == SpawnState.RELEASING and not released.startup_complete
    monkeypatch.setattr(script_scope_worker, "verdict", lambda *_: "live" if proved else "unknown")
    replacement = Supervisor(
        cast(DispatchClient, QueueBackedClient(queue)),
        spawn_fn=lambda _: pytest.fail("unexpected launch"), repo=TEST_REPO,
    )
    assert replacement.release_requested_bodies() == 0
    current = queue.get_reservation(reservation.key)
    assert current is not None
    assert current.state == SpawnState.RELEASING and current.release_requested
    assert current.startup_complete is proved and current.session_handle == handle


def test_scoped_script_keeps_gone_receipt_until_settlement_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = queue.create("controlled script worker")
    reservation, _ = queue.reserve_spawn(task.id)
    monkeypatch.setattr(install_paths, "install_dir", lambda: tmp_path)
    directory = tmp_path / "run" / "script-worker-scopes" / ("a" * 32)
    directory.mkdir(mode=0o700, parents=True)
    task_file = directory / "task.json"
    task_file.write_text("{}", encoding="utf-8")
    receipt = directory / "started.json"
    scope = {
        "worker": "script-1", "task": task.id, "reservation": reservation.key, "revision": 1,
    }
    receipt.write_text(json.dumps({"binding": scope}), encoding="utf-8")
    receipt.chmod(0o600)
    handle = spawn_script_body._encode_script_body_handle(
        "script-1", 0, None, task_file=str(task_file), scope=scope,
    )
    queue.record_spawn(reservation.key, startup_revision=1, session_handle=handle)
    queue.record_spawn(
        reservation.key, startup_complete=True, startup_revision=1, session_handle=handle,
    )
    queue.claim_one("script-1", repo=TEST_REPO, task_id=task.id)
    queue.start(task.id, "script-1")
    monkeypatch.setattr(
        script_scope_worker, "verdict", lambda *_: "gone" if receipt.exists() else "unknown",
    )
    client = cast(DispatchClient, QueueBackedClient(queue))
    settle = client.settle_spawn
    attempts = 0

    def interrupted(*args: Any, **kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        assert receipt.is_file()
        if attempts == 1:
            raise DispatchError(503, "settlement not observed")
        return settle(*args, **kwargs)

    monkeypatch.setattr(client, "settle_spawn", interrupted)
    sup = Supervisor(client, spawn_fn=lambda _: pytest.fail("unexpected launch"), repo=TEST_REPO)
    assert sup.recover_gone() == 0 and receipt.is_file()
    current = queue.get(task.id)
    assert current is not None and current.status == Status.ABANDONED
    assert sup.reconcile() == 1
    retained = queue.latest_reservation(task.id)
    assert retained is not None and retained.state == SpawnState.SETTLED
    assert attempts == 2 and not directory.exists()


@pytest.mark.parametrize("release_first", [False, True])
@pytest.mark.parametrize("foreign_stage", [False, True])
def test_scoped_receipt_survives_live_completion_or_release_until_native_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release_first: bool, foreign_stage: bool,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = queue.create("controlled script worker", exclusive_key="fixture:exclusive")
    reservation, _ = queue.reserve_spawn(task.id)
    monkeypatch.setattr(install_paths, "install_dir", lambda: tmp_path)
    folder = tmp_path / "run" / "script-worker-scopes" / ("b" * 32)
    folder.mkdir(mode=0o700, parents=True)
    task_file = folder / "task.json"
    task_file.write_text("{}", encoding="utf-8")
    receipt = folder / "started.json"
    scope = {
        "worker": "script-1", "task": task.id, "reservation": reservation.key, "revision": 1,
    }
    receipt.write_text(json.dumps({"binding": scope}), encoding="utf-8")
    receipt.chmod(0o600)
    if release_first:
        # A crash can leave the staging hardlink after started.json is visible.
        os.link(receipt, folder / ".started-interrupted")
    foreign = folder / ".started-unrelated"
    if foreign_stage:
        foreign.write_text("not the started receipt", encoding="utf-8")
    handle = spawn_script_body._encode_script_body_handle(
        "script-1", 0, None, task_file=str(task_file), scope=scope,
    )
    queue.record_spawn(reservation.key, startup_revision=1, session_handle=handle)
    if release_first:
        releasing = queue.request_spawn_release(reservation.key, disposition="settled")
        assert not releasing.startup_complete
    else:
        queue.record_spawn(
            reservation.key, startup_complete=True, startup_revision=1, session_handle=handle,
        )
        queue.claim_one("script-1", repo=TEST_REPO, task_id=task.id)
        queue.start(task.id, "script-1")
        queue.complete(task.id, "script-1")
    status = "live"
    monkeypatch.setattr(script_scope_worker, "verdict", lambda *_: status)
    client = cast(DispatchClient, QueueBackedClient(queue))

    def replacement() -> Supervisor:
        return Supervisor(
            client, spawn_fn=lambda _: pytest.fail("unexpected launch"), repo=TEST_REPO,
        )

    sup = replacement()
    if release_first:
        assert sup.release_requested_bodies() == 0
    else:
        assert sup.reconcile() == 0
    current = queue.get_reservation(reservation.key)
    assert current is not None
    assert current.startup_complete
    assert current.state == (SpawnState.RELEASING if release_first else SpawnState.SPAWNED)
    assert receipt.exists() and task_file.exists()

    sup = replacement()
    status = "unknown"
    sup.reconcile()
    assert sup.release_requested_bodies() == 0
    assert receipt.exists()
    contender = queue.create("another task", exclusive_key="fixture:exclusive")
    incumbent, reserved = queue.reserve_spawn(contender.id)
    assert not reserved and incumbent.key == reservation.key
    status = "gone"
    if release_first:
        assert sup.release_requested_bodies() == 1
    else:
        sup.reconcile()
    current = queue.get_reservation(reservation.key)
    assert current is not None and current.state == SpawnState.SETTLED
    if foreign_stage:
        assert current.conclusion_state == "pending"
        assert foreign.read_text(encoding="utf-8") == "not the started receipt"
        assert receipt.is_file() and task_file.is_file()
    else:
        assert current.conclusion_state == "complete" and not folder.exists()
    _, reserved = queue.reserve_spawn(contender.id)
    assert reserved


def test_scoped_cleanup_rotates_past_newer_unknown_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    monkeypatch.setattr(install_paths, "install_dir", lambda: tmp_path)
    receipts: list[Path] = []
    pending = script_scope_settlement._DETAIL
    for index in range(12):
        task = queue.create(f"controlled script worker {index}")
        reservation, _ = queue.reserve_spawn(task.id, now=1000 + index)
        directory = tmp_path / "run" / "script-worker-scopes" / f"{index:032x}"
        directory.mkdir(mode=0o700, parents=True)
        task_file = directory / "task.json"
        task_file.write_text("{}", encoding="utf-8")
        receipt = directory / "started.json"
        receipt.write_text("{}", encoding="utf-8")
        receipt.chmod(0o600)
        receipts.append(receipt)
        handle = spawn_script_body._encode_script_body_handle(
            "script-1", 0, None, task_file=str(task_file), scope={
                "worker": "script-1", "task": task.id, "reservation": reservation.key,
                "revision": 1,
            },
        )
        queue.record_spawn(reservation.key, startup_revision=1, session_handle=handle)
        queue.record_spawn(
            reservation.key, startup_complete=True, startup_revision=1, session_handle=handle,
        )
        queue.claim_one("script-1", repo=TEST_REPO, task_id=task.id)
        queue.start(task.id, "script-1")
        queue.complete(task.id, "script-1")
        # Retained rows from interrupted cleanup after settlement.
        queue.settle_spawn(
            reservation.key, conclusion_state="pending", conclusion_detail=pending,
        )
    gone = False

    def verdict(path: Path, _: object) -> str:
        return "gone" if gone and path.parent == receipts[0].parent else "unknown"

    monkeypatch.setattr(script_scope_worker, "verdict", verdict)
    sup = Supervisor(
        cast(DispatchClient, QueueBackedClient(queue)),
        spawn_fn=lambda _: pytest.fail("unexpected launch"), repo=TEST_REPO,
    )
    gone = True
    assert sup.reconcile() == 0 and all(path.exists() for path in receipts)
    assert sup.reconcile() == 0 and not receipts[0].exists()
    assert all(path.exists() for path in receipts[1:])


@pytest.mark.parametrize("already_empty", [False, True])
def test_scoped_receipt_retries_final_parent_fsync_after_rmdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, already_empty: bool,
) -> None:
    parent = tmp_path / "script-worker-scopes"
    folder = parent / ("c" * 32)
    folder.mkdir(mode=0o700, parents=True)
    task_file = folder / "task.json"
    receipt = folder / "started.json"
    if not already_empty:
        task_file.write_text("{}", encoding="utf-8")
        receipt.write_text("{}", encoding="utf-8")
    sync = script_scope_worker.sync_scope_dir
    parent_calls = 0

    def fail_final(path: Path) -> None:
        nonlocal parent_calls
        if path == parent:
            assert not folder.exists()
            parent_calls += 1
            if parent_calls == 1:
                raise OSError("first parent fsync was interrupted")
        sync(path)

    monkeypatch.setattr(script_scope_worker, "verdict", lambda *_: "gone")
    monkeypatch.setattr(script_scope_worker, "sync_scope_dir", fail_final)
    assert not script_scope_settlement._retire_receipt(task_file, {})
    assert not folder.exists() and parent_calls == 1
    assert script_scope_settlement._retire_receipt(task_file, {}) and parent_calls == 2


@pytest.mark.parametrize("restart", ["same-boot", "new-boot", "foreign-host", "foreign-namespace"])
def test_scoped_process_creation_failure_releases_exact_startup_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restart: str,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = queue.create("controlled script worker")
    reservation, _ = queue.reserve_spawn(task.id)
    monkeypatch.setattr(install_paths, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(
        supervisor_native_lifecycle, "native_restart_unit", lambda: "fixture.service",
    )
    monkeypatch.setattr(script_scope_runner.RunnerQualification, "command", lambda *a, **k: ["x"])
    boot = "11111111-1111-1111-1111-111111111111"
    namespace = script_scope_worker._INITIAL_PID_NS
    host = "origin"
    monkeypatch.setattr(
        script_scope_worker, "_failure_domain", lambda: f"linux:{boot}:{namespace}",
    )
    monkeypatch.setattr(script_scope_worker, "_failure_host", lambda: host)

    def failed(*_: Any, **__: Any) -> Any:
        raise FileNotFoundError("missing task working directory")

    monkeypatch.setattr(subprocess, "Popen", failed)
    client = cast(DispatchClient, QueueBackedClient(queue))
    payload = {
        "id": task.id, "payload_inline": json.dumps({"argv": ["fixture"]}),
        "_script_scope_startup": {
            "key": reservation.key, "revision": reservation.startup_revision, "client": client,
        },
    }
    token = supervisor_lane_status.RESTART_NATIVE_LANE.set(True)
    try:
        ok, result = spawn_script_body.make_script_spawn()(payload)
    finally:
        supervisor_lane_status.RESTART_NATIVE_LANE.reset(token)
    assert not ok and result["retained"]
    current = queue.get_reservation(reservation.key)
    assert current is not None and current.state == SpawnState.RELEASING and current.startup_fenced
    if restart != "same-boot":
        boot = "22222222-2222-2222-2222-222222222222"
    if restart == "foreign-host":
        host = "elsewhere"
    if restart == "foreign-namespace":
        namespace += 100
    sup = Supervisor(client, spawn_fn=lambda _: pytest.fail("unexpected launch"), repo=TEST_REPO)
    if restart.startswith("foreign-"):
        assert sup.release_requested_bodies() == 0
        assert list((tmp_path / "run" / "script-worker-scopes").glob("*/launch-failed.json"))
        current = queue.get_reservation(reservation.key)
        assert current is not None and current.state == SpawnState.RELEASING
        return
    assert sup.release_requested_bodies() == 1
    current = queue.get_reservation(reservation.key)
    assert current is not None and current.state == SpawnState.FAILED
    assert current.conclusion_state == "complete"
    assert not list((tmp_path / "run" / "script-worker-scopes").iterdir())


@pytest.mark.parametrize("release_first", [False, True])
def test_legacy_after_rollback_recovers_incomplete_application_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release_first: bool,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = queue.create("controlled script worker", exclusive_key="fixture:exclusive")
    reservation, _ = queue.reserve_spawn(task.id)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(install_paths, "install_dir", install_paths.legacy_install_dir)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    suite = tmp_path / ".copilot-extensions"
    nonce = hashlib.sha256(json.dumps([task.id, reservation.key, 1]).encode()).hexdigest()[:32]
    parent = suite / "apps" / "agent-dispatch" / "run" / "script-worker-scopes" / nonce
    parent.mkdir(mode=0o700, parents=True)
    path = parent / "task.json"
    path.write_text("{}", encoding="utf-8")
    (parent / "started.json").write_text("{}", encoding="utf-8")
    scope = {
        "worker": "script-1", "task": task.id, "reservation": reservation.key, "revision": 1,
    }
    handle = spawn_script_body._encode_script_body_handle(
        "script-1", 0, None, task_file=str(path), scope=scope,
    )
    queue.record_spawn(reservation.key, startup_revision=1, session_handle=handle)
    if release_first:
        queue.request_spawn_release(reservation.key, disposition="settled")
    else:
        queue.claim_one("script-1", repo=TEST_REPO, task_id=task.id)
        queue.start(task.id, "script-1")
        queue.complete(task.id, "script-1")
    verdict = "live"
    monkeypatch.setattr(script_scope_worker, "verdict", lambda *_: verdict)
    sup = Supervisor(
        cast(DispatchClient, QueueBackedClient(queue)),
        spawn_fn=lambda _: pytest.fail("unexpected launch"), repo=TEST_REPO,
    )
    (suite / "install-footprint").write_text("new\n", encoding="ascii")
    sweep = sup.release_requested_bodies if release_first else sup.reconcile
    assert sweep() == 0 and path.exists()
    current = queue.get_reservation(reservation.key)
    assert current is not None and not current.startup_complete
    (suite / "install-footprint").write_text("legacy\n", encoding="ascii")
    assert sweep() == 0 and path.exists()
    current = queue.get_reservation(reservation.key)
    assert current is not None and current.startup_complete
    contender = queue.create("another task", exclusive_key="fixture:exclusive")
    assert not queue.reserve_spawn(contender.id)[1]
    verdict = "gone"
    assert sweep() == 1
    current = queue.get_reservation(reservation.key)
    assert current is not None and current.state == SpawnState.SETTLED
    assert current.conclusion_state == "complete" and not parent.exists()
    assert queue.reserve_spawn(contender.id)[1]


def test_unclaimed_scoped_worker_preserves_cleanup_across_payload_unlink_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = queue.create("controlled script worker")
    reservation, _ = queue.reserve_spawn(task.id)
    monkeypatch.setattr(install_paths, "install_dir", lambda: tmp_path)
    folder = tmp_path / "run" / "script-worker-scopes" / ("c" * 32)
    folder.mkdir(mode=0o700, parents=True)
    payload = folder / "task.json"
    payload.write_text("{}", encoding="utf-8")
    receipt = folder / "started.json"
    receipt.write_text("{}", encoding="utf-8")
    handle = spawn_script_body._encode_script_body_handle(
        "script-1", 0, None, task_file=str(payload), scope={
            "worker": "script-1", "task": task.id, "reservation": reservation.key, "revision": 1,
        },
    )
    queue.record_spawn(reservation.key, startup_revision=1, session_handle=handle)
    queue.record_spawn(
        reservation.key, startup_complete=True, startup_revision=1, session_handle=handle,
    )
    probes = 0

    def verdict(path: Path, scope: dict[str, Any]) -> str:
        nonlocal probes
        probes += 1
        return "gone" if receipt.exists() else "unknown"

    monkeypatch.setattr(script_scope_worker, "verdict", verdict)
    sup = Supervisor(
        cast(DispatchClient, QueueBackedClient(queue)),
        spawn_fn=lambda _: pytest.fail("unexpected launch"), repo=TEST_REPO,
    )
    original_unlink = Path.unlink

    def interrupt_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if path == payload:
            assert receipt.exists()
            failed = queue.get_reservation(reservation.key)
            assert failed is not None and failed.state == SpawnState.FAILED
            assert failed.release_requested and failed.conclusion_state == "pending"
            raise OSError("payload unlink interrupted")
        original_unlink(path, *args, **kwargs)

    with monkeypatch.context() as transient:
        transient.setattr(Path, "unlink", interrupt_unlink)
        assert sup.recover_gone() == 1
    assert probes == 2 and receipt.exists() and payload.exists()
    replacement = Supervisor(
        cast(DispatchClient, QueueBackedClient(queue)),
        spawn_fn=lambda _: pytest.fail("unexpected launch"), repo=TEST_REPO,
    )
    assert replacement.release_requested_bodies() == 0
    assert probes == 2 and receipt.exists() and payload.exists()
    failed = queue.get_reservation(reservation.key)
    assert failed is not None and failed.cleanup_claim_expires_at is not None
    after_expiry = failed.cleanup_claim_expires_at + 1
    monkeypatch.setattr(queue, "_now", lambda now: now if now is not None else after_expiry)
    assert replacement.release_requested_bodies() == 0
    failed = queue.get_reservation(reservation.key)
    assert failed is not None and failed.conclusion_state == "complete"
    assert probes == 3 and not folder.exists()
