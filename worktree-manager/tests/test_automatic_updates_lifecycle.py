"""Scheduling-custody and draining contracts, separate from native qualification."""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator, Literal

import pytest
from agent_procutil import DaemonSpawnError
from agent_procutil.daemon_instances import DaemonInstanceReceipt, InstanceCleanupResult
from zdd.cutover_lock import CutoverLock

from worktree_manager import automatic_updates_autostart as autostart
from worktree_manager import automatic_updates_policy as policy
from worktree_manager import automatic_updates_process as process
from worktree_manager import automatic_updates_runtime as runtime


@pytest.fixture
def initial_launch_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _enabled(tmp_path)
    monkeypatch.setattr(process, "_launches", {})
    monkeypatch.setattr(autostart, "inspect_autostart", lambda root: {"registered": False})
    monkeypatch.setattr(process, "worker_status", lambda root: {"running": False})
    monkeypatch.setattr(process, "selected_command", lambda root, args: ["fixture", *args])
    monkeypatch.setattr(process, "update_environment", lambda root: {})
    return tmp_path


@pytest.fixture
def pending_creation(
    initial_launch_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, list[SimpleNamespace], dict[str, Any]]:
    root = initial_launch_root
    children: list[SimpleNamespace] = []
    status: dict[str, Any] = {"running": False}

    def spawn(*args: object, **kwargs: object) -> SimpleNamespace:
        pid = 12345 + len(children)
        exited: list[int | None] = [None]
        child = SimpleNamespace(
            pid=pid, birth=f"fixture-birth-{pid}", exited=exited,
            poll=lambda: exited[0], returncode=0,
            instance_receipt=DaemonInstanceReceipt(f"{pid:032x}", root / "registry"),
        )
        children.append(child)
        return child

    monkeypatch.setattr(process, "spawn_daemon", spawn)
    monkeypatch.setattr(process, "created_process_identity", lambda child: (child.pid, child.birth))
    monkeypatch.setattr(process, "identity_state", lambda pid, birth: "matching")
    monkeypatch.setattr(process, "worker_status", lambda root: dict(status))
    return root, children, status


@pytest.mark.parametrize("restart", [False, True])
def test_pending_successful_creation_is_retained_until_its_readiness(
    pending_creation: tuple[Path, list[SimpleNamespace], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch, restart: bool,
) -> None:
    root, children, status = pending_creation
    assert process.ensure_worker(root, timeout=0)["state"] == "activation-pending"
    if restart:
        monkeypatch.setattr(process, "_launches", {}, raising=False)
    assert process.ensure_worker(root, timeout=0)["state"] == "activation-pending"
    assert len(children) == 1
    pending = json.loads((policy.state_dir(root) / "launch-custody.json").read_text())
    assert pending["state"] == "pending" and pending["pid"] == children[0].pid
    status.update(
        running=True, pid=children[0].pid, birth=children[0].birth,
        worker_id="ready-worker", runtime=str(root / "versions/0.1.0"),
    )
    assert process.ensure_worker(root)["running"] is True
    assert len(children) == 1
    assert not (policy.state_dir(root) / "launch-custody.json").exists()


def test_pending_creation_is_not_adopted_from_another_workers_readiness(
    pending_creation: tuple[Path, list[SimpleNamespace], dict[str, Any]],
) -> None:
    root, children, status = pending_creation
    process.ensure_worker(root, timeout=0)
    status.update(running=True, pid=99999, birth="other-birth", worker_id="other-worker")
    result = process.ensure_worker(root)
    assert result["running"] is True and result["activation"] == "blocked"
    assert len(children) == 1
    assert (policy.state_dir(root) / "launch-custody.json").is_file()


@pytest.mark.parametrize("outcome", ["ready", "settled"])
def test_another_observers_acknowledgment_releases_the_original_holder(
    pending_creation: tuple[Path, list[SimpleNamespace], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    root, children, status = pending_creation
    assert process.ensure_worker(root, timeout=0)["state"] == "activation-pending"
    original = process._launches
    child: Any = children[0]
    with monkeypatch.context() as observer:
        observer.setattr(process, "_launches", {})
        if outcome == "ready":
            status.update(running=True, pid=child.pid, birth=child.birth)
            assert process.ensure_worker(root)["running"] is True
        else:
            child.exited[0] = 0
            observer.setattr(process, "identity_state", lambda pid, birth: "dead")
            observer.setattr(
                process, "cleanup_instance",
                lambda receipt, **kwargs: InstanceCleanupResult(receipt.instance_id, "settled", "fixture"),
            )
            assert process.pending_worker(root) == (False, None)
    assert str(root.absolute()) in original
    assert not (policy.state_dir(root) / "launch-custody.json").exists()
    if outcome == "ready":
        assert process.confirm_launch_ready(root, status, child)
        assert process.ensure_worker(root)["running"] is True
    assert process.pending_worker(root) == (False, None)
    assert str(root.absolute()) not in original
    child.exited[0] = 0
    status["running"] = False
    assert process.ensure_worker(root, timeout=0)["state"] == "activation-pending"
    assert len(children) == 2
    assert not process.confirm_launch_ready(root, status, child)


def test_original_holder_can_observe_a_new_attempt_after_shared_acknowledgment(
    pending_creation: tuple[Path, list[SimpleNamespace], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, children, status = pending_creation
    process.ensure_worker(root, timeout=0)
    original_child: Any = children[0]
    with monkeypatch.context() as observer:
        observer.setattr(process, "_launches", {})
        status.update(running=True, pid=original_child.pid, birth=original_child.birth)
        assert process.ensure_worker(root)["running"] is True
        original_child.exited[0] = 0
        status["running"] = False
        process.ensure_worker(root, timeout=0)
    assert len(children) == 2
    assert process.ensure_worker(root, timeout=0)["state"] == "activation-pending"
    assert len(children) == 2
    status.update(running=True, pid=children[1].pid, birth=children[1].birth)
    assert not process.confirm_launch_ready(root, status, original_child)
    assert process.ensure_worker(root)["running"] is True


@pytest.mark.parametrize("corruption", ["missing", "outcome", "attempt", "root"])
def test_unexplained_or_invalid_acknowledgment_retains_original_custody(
    pending_creation: tuple[Path, list[SimpleNamespace], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch, corruption: str,
) -> None:
    root, children, status = pending_creation
    process.ensure_worker(root, timeout=0)
    child: Any = children[0]
    with monkeypatch.context() as observer:
        observer.setattr(process, "_launches", {})
        status.update(running=True, pid=child.pid, birth=child.birth)
        process.ensure_worker(root)
    path = policy.state_dir(root) / "launch-acknowledgments" / f"{child._maintenance_launch_attempt}.json"
    if corruption == "missing":
        path.unlink()
    else:
        record = json.loads(path.read_text())
        record[corruption] = [] if corruption == "outcome" else "wrong"
        policy.atomic_json(path, record)
    assert process.ensure_worker(root)["activation"] == "blocked"
    assert str(root.absolute()) in process._launches
    assert len(children) == 1


def test_missing_shared_record_is_not_a_launch_acknowledgment(
    pending_creation: tuple[Path, list[SimpleNamespace], dict[str, Any]],
) -> None:
    root, children, status = pending_creation
    process.ensure_worker(root, timeout=0)
    (policy.state_dir(root) / "launch-custody.json").unlink()
    child: Any = children[0]
    status.update(running=True, pid=child.pid, birth=child.birth)
    assert not process.confirm_launch_ready(root, status, child)
    assert process.ensure_worker(root)["activation"] == "blocked"
    with pytest.raises(policy.PolicyError, match="unsettled"):
        process.pending_worker(root)
    assert len(children) == 1


@pytest.mark.parametrize("outcome", ["ready", "settled"])
def test_acknowledged_reservation_unlink_failure_resumes_without_repeating_cleanup(
    pending_creation: tuple[Path, list[SimpleNamespace], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    root, children, status = pending_creation
    process.ensure_worker(root, timeout=0)
    child = children[0]
    custody = policy.state_dir(root) / "launch-custody.json"
    unlink = Path.unlink
    cleanups = []

    def remove(path: Path, *args: Any, **kwargs: Any) -> None:
        if path == custody:
            raise PermissionError("fixture custody unlink denied")
        unlink(path, *args, **kwargs)

    def cleanup(receipt: DaemonInstanceReceipt, **kwargs: Any) -> InstanceCleanupResult:
        cleanups.append(receipt)
        return InstanceCleanupResult(
            receipt.instance_id, "settled" if len(cleanups) == 1 else "missing", "fixture",
        )

    monkeypatch.setattr(process, "cleanup_instance", cleanup)
    with monkeypatch.context() as denied:
        denied.setattr(Path, "unlink", remove)
        if outcome == "ready":
            status.update(running=True, pid=child.pid, birth=child.birth)
            assert process.ensure_worker(root)["activation"] == "blocked"
        else:
            child.exited[0] = 0
            monkeypatch.setattr(process, "identity_state", lambda pid, birth: "dead")
            assert not process.settle_launch_custody(root, None, None)
    assert custody.is_file()
    assert process.pending_worker(root) == (False, None)
    assert len(cleanups) == (1 if outcome == "settled" else 0)
    assert not custody.exists()


@pytest.mark.parametrize("process_created", [True, None])
def test_confirmed_native_exit_does_not_discard_created_instance_custody(
    initial_launch_root: Path, monkeypatch: pytest.MonkeyPatch,
    process_created: bool | None,
) -> None:
    root = initial_launch_root
    failure = _uncertain_initial_launch(root)
    failure.cleanup_confirmed = True
    failure.process_created = process_created
    delattr(failure, "process")
    calls = []
    settlement: list[Literal["held", "missing", "settled"]] = ["held"]

    def spawn(*args: object, **kwargs: object) -> None:
        calls.append(True)
        raise failure

    monkeypatch.setattr(process, "spawn_daemon", spawn)
    monkeypatch.setattr(process, "identity_state", lambda pid, birth: "dead")
    monkeypatch.setattr(
        process, "cleanup_instance",
        lambda receipt, **kwargs: InstanceCleanupResult(receipt.instance_id, settlement[0], "fixture"),
    )
    with pytest.raises(DaemonSpawnError):
        process.ensure_worker(root, timeout=0)
    for state in ("held", "missing"):
        settlement[0] = state
        with pytest.raises(policy.PolicyError, match="unsettled"):
            process.pending_worker(root)
        assert len(calls) == 1
        assert (policy.state_dir(root) / "launch-custody.json").is_file()
    settlement[0] = "settled"
    assert process.pending_worker(root) == (False, None)


def test_confirmed_noncreation_unlink_failure_resumes_from_its_acknowledgment(
    initial_launch_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = initial_launch_root
    custody = policy.state_dir(root) / "launch-custody.json"
    unlink = Path.unlink

    def remove(path: Path, *args: Any, **kwargs: Any) -> None:
        if path == custody:
            raise PermissionError("fixture custody unlink denied")
        unlink(path, *args, **kwargs)

    def spawn(*args: object, **kwargs: object) -> None:
        raise DaemonSpawnError("fixture refused", cleanup_confirmed=True, process_created=False)

    monkeypatch.setattr(process, "spawn_daemon", spawn)
    with monkeypatch.context() as denied:
        denied.setattr(Path, "unlink", remove)
        with pytest.raises(PermissionError, match="unlink denied"):
            process.ensure_worker(root, timeout=0)
    assert custody.is_file()
    assert process.pending_worker(root) == (False, None)
    assert not custody.exists()


def test_acknowledgment_cannot_settle_a_changed_reservation(
    pending_creation: tuple[Path, list[SimpleNamespace], dict[str, Any]],
) -> None:
    root, _children, _status = pending_creation
    process.ensure_worker(root, timeout=0)
    path = policy.state_dir(root) / "launch-custody.json"
    record = json.loads(path.read_text())
    process._acknowledge_launch(root, record, "settled")
    record["birth"] = "changed"
    policy.atomic_json(path, record)
    assert not process.settle_launch_custody(root, None, None)
    assert path.is_file()
    assert str(root.absolute()) in process._launches


def test_pending_creation_requires_exit_and_settlement_before_retry(
    pending_creation: tuple[Path, list[SimpleNamespace], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, children, _status = pending_creation
    process.ensure_worker(root, timeout=0)
    children[0].exited[0] = 0
    settlement: list[Literal["held", "missing", "settled"]] = ["held"]
    monkeypatch.setattr(
        process, "identity_state",
        lambda pid, birth: "dead" if pid == children[0].pid else "matching",
    )
    monkeypatch.setattr(
        process, "cleanup_instance",
        lambda receipt, **kwargs: InstanceCleanupResult(receipt.instance_id, settlement[0], "fixture"),
    )
    assert process.ensure_worker(root, timeout=0)["state"] == "activation-pending"
    assert len(children) == 1
    settlement[0] = "missing"
    assert process.ensure_worker(root, timeout=0)["state"] == "activation-pending"
    assert len(children) == 1
    settlement[0] = "settled"
    assert process.ensure_worker(root, timeout=0)["state"] == "activation-pending"
    assert len(children) == 2
    record = json.loads((policy.state_dir(root) / "launch-custody.json").read_text())
    assert record["pid"] == children[1].pid


def test_pending_creation_publication_failure_retains_the_actual_child(
    pending_creation: tuple[Path, list[SimpleNamespace], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, children, _status = pending_creation
    writer = policy.atomic_json
    writes = []

    def publish(path: Path, value: dict[str, object]) -> None:
        writes.append(path)
        if len(writes) == 2:
            raise OSError("fixture pending publication denied")
        writer(path, value)

    monkeypatch.setattr(process, "atomic_json", publish)
    with pytest.raises(DaemonSpawnError) as raised:
        process.ensure_worker(root, timeout=0)
    assert getattr(raised.value, "process", None) is children[0]
    with pytest.raises(policy.PolicyError, match="unsettled"):
        process.ensure_worker(root, timeout=0)
    assert len(children) == 1
    assert (policy.state_dir(root) / "launch-custody.json").is_file()


def test_pending_creation_without_native_identity_never_loses_custody(
    pending_creation: tuple[Path, list[SimpleNamespace], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, children, _status = pending_creation
    monkeypatch.setattr(process, "created_process_identity", lambda child: None)
    with pytest.raises(DaemonSpawnError):
        process.ensure_worker(root, timeout=0)
    with pytest.raises(policy.PolicyError, match="unsettled"):
        process.ensure_worker(root, timeout=0)
    assert len(children) == 1


def test_ready_worker_can_adopt_its_initial_launch_after_parent_exit(
    pending_creation: tuple[Path, list[SimpleNamespace], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, _children, _status = pending_creation

    async def exercise() -> None:
        worker = runtime.Worker(root)
        calls = []

        def spawn(*args: object, **kwargs: object) -> SimpleNamespace:
            calls.append(True)
            if len(calls) > 1:
                raise DaemonSpawnError(
                    "fixture confirmed refusal", cleanup_confirmed=True, process_created=False,
                )
            return SimpleNamespace(
                pid=worker.snapshot["pid"], birth=worker.snapshot["birth"], poll=lambda: None,
                instance_receipt=DaemonInstanceReceipt("a" * 32, root / "registry"),
            )

        async def replace() -> bool:
            assert not await worker.handover()
            worker.request_stop()
            return False

        monkeypatch.setattr(process, "spawn_daemon", spawn)
        assert process.ensure_worker(root, timeout=0)["state"] == "activation-pending"
        monkeypatch.setattr(process, "_launches", {})
        monkeypatch.setattr(worker, "replace_if_stale", replace)
        assert await worker._run() == 0
        assert len(calls) == 2
        assert not worker.lease.held
        assert not (policy.state_dir(root) / "launch-custody.json").exists()

    asyncio.run(exercise())


def test_factory_settlement_is_not_replayed_from_a_worker_snapshot(
    initial_launch_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = initial_launch_root

    async def exercise() -> None:
        worker = runtime.Worker(root)
        worker.lease.acquire()
        calls = []
        settlements = []
        failure = _uncertain_initial_launch(root)

        def spawn(*args: object, **kwargs: object) -> None:
            calls.append(True)
            if len(calls) == 1:
                raise failure
            raise DaemonSpawnError(
                "fixture confirmed refusal", cleanup_confirmed=True, process_created=False,
            )

        def settle(receipt: DaemonInstanceReceipt, **kwargs: object) -> InstanceCleanupResult:
            settlements.append(receipt)
            return InstanceCleanupResult(
                receipt.instance_id, "settled" if len(settlements) == 1 else "missing", "fixture",
            )

        monkeypatch.setattr(process, "spawn_daemon", spawn)
        assert not await worker.handover()
        assert "unsettled_launch" not in worker.snapshot
        getattr(failure, "process").poll = lambda: 0
        monkeypatch.setattr(process, "identity_state", lambda pid, birth: "dead")
        monkeypatch.setattr(process, "cleanup_instance", settle)
        assert process.pending_worker(root) == (False, None)
        assert not await worker.handover()
        assert len(calls) == 2 and len(settlements) == 1
        worker.lease.release()

    asyncio.run(exercise())


def _uncertain_initial_launch(root: Path) -> DaemonSpawnError:
    failure = DaemonSpawnError(
        "fixture initial launch unsettled", cleanup_confirmed=False,
        process_created=True, process_identity=(12345, "fixture-birth"),
    )
    setattr(failure, "process", SimpleNamespace(poll=lambda: None))
    setattr(failure, "instance_receipt", DaemonInstanceReceipt("a" * 32, root / "registry"))
    return failure


def test_initial_ensure_retains_unconfirmed_launch_between_calls(
    initial_launch_root: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from worktree_manager import automatic_updates_cli as cli

    root = initial_launch_root
    failure = _uncertain_initial_launch(root)
    calls = []

    def spawn(*args: object, **kwargs: object) -> None:
        calls.append(True)
        raise failure

    monkeypatch.setattr(process, "spawn_daemon", spawn)
    arguments = ["ensure", "--root", str(root), "--json"]
    assert cli.main(arguments) == 1
    capsys.readouterr()
    assert cli.main(arguments) == 1
    result = json.loads(capsys.readouterr().out)
    assert len(calls) == 1
    assert "unsettled" in result["reason"]
    pending = json.loads((policy.state_dir(root) / "launch-custody.json").read_text())
    assert pending["pid"] == 12345
    assert pending["instance_id"] == "a" * 32


def test_initial_ensure_resumption_requires_exact_settlement(
    initial_launch_root: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from worktree_manager import automatic_updates_cli as cli

    root = initial_launch_root
    calls = []
    native = ["matching"]
    settlement: list[Literal["held", "missing", "settled"]] = ["held"]

    def spawn(*args: object, **kwargs: object) -> None:
        calls.append(True)
        if len(calls) == 1:
            raise _uncertain_initial_launch(root)
        raise DaemonSpawnError(
            "fixture confirmed refusal", cleanup_confirmed=True, process_created=False,
        )

    def settle(receipt: DaemonInstanceReceipt, **kwargs: object) -> InstanceCleanupResult:
        assert kwargs["terminate"] is False
        assert kwargs["runtime_root"] == root
        return InstanceCleanupResult(receipt.instance_id, settlement[0], "fixture")

    monkeypatch.setattr(process, "spawn_daemon", spawn)
    arguments = ["ensure", "--root", str(root), "--json"]
    assert cli.main(arguments) == 1
    capsys.readouterr()
    monkeypatch.setattr(process, "_launches", {})
    monkeypatch.setattr(process, "identity_state", lambda pid, birth: native[0], raising=False)
    monkeypatch.setattr(process, "cleanup_instance", settle, raising=False)
    assert cli.main(arguments) == 1
    assert len(calls) == 1
    native[0] = "dead"
    assert cli.main(arguments) == 1
    assert len(calls) == 1
    settlement[0] = "missing"
    assert cli.main(arguments) == 1
    assert len(calls) == 1
    settlement[0] = "settled"
    assert cli.main(arguments) == 1
    assert len(calls) == 2
    assert not (policy.state_dir(root) / "launch-custody.json").exists()


def test_initial_ensure_keeps_prelaunch_reservation_if_failure_record_write_fails(
    initial_launch_root: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from worktree_manager import automatic_updates_cli as cli

    root = initial_launch_root
    calls = []
    writes = []
    writer = policy.atomic_json

    def record(path: Path, value: dict[str, object]) -> None:
        writes.append(path)
        if len(writes) == 2:
            raise OSError("fixture failure-metadata write denied")
        writer(path, value)

    def spawn(*args: object, **kwargs: object) -> None:
        calls.append(True)
        raise _uncertain_initial_launch(root)

    monkeypatch.setattr(process, "atomic_json", record, raising=False)
    monkeypatch.setattr(process, "spawn_daemon", spawn)
    arguments = ["ensure", "--root", str(root), "--json"]
    assert cli.main(arguments) == 1
    capsys.readouterr()
    assert cli.main(arguments) == 1
    assert len(calls) == 1
    assert (policy.state_dir(root) / "launch-custody.json").is_file()


def test_initial_ensure_invalid_custody_stays_blocked(
    initial_launch_root: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from worktree_manager import automatic_updates_cli as cli

    root = initial_launch_root
    calls = []

    def spawn(*args: object, **kwargs: object) -> None:
        calls.append(True)
        raise _uncertain_initial_launch(root)

    monkeypatch.setattr(process, "spawn_daemon", spawn)
    arguments = ["ensure", "--root", str(root), "--json"]
    assert cli.main(arguments) == 1
    capsys.readouterr()
    path = policy.state_dir(root) / "launch-custody.json"
    record = json.loads(path.read_text())
    record["state"] = []
    path.write_text(json.dumps(record), encoding="utf-8")
    assert cli.main(arguments) == 1
    assert "invalid maintenance launch custody" in json.loads(capsys.readouterr().out)["reason"]
    assert len(calls) == 1


def test_initial_ensure_never_spawns_without_a_launch_reservation(
    initial_launch_root: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from worktree_manager import automatic_updates_cli as cli

    def denied(*args: object, **kwargs: object) -> None:
        raise OSError("fixture reservation write denied")

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("native launch preceded its durable reservation")

    monkeypatch.setattr(process, "atomic_json", denied)
    monkeypatch.setattr(process, "spawn_daemon", forbidden)
    assert cli.main(["ensure", "--root", str(initial_launch_root), "--json"]) == 1
    assert "reservation write denied" in json.loads(capsys.readouterr().out)["reason"]


@pytest.mark.parametrize("error_type", [OSError, ValueError, TypeError])
def test_confirmed_raw_noncreation_allows_later_ensure(
    initial_launch_root: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], error_type: type[Exception],
) -> None:
    from worktree_manager import automatic_updates_cli as cli

    root = initial_launch_root
    calls = []
    live = [False]
    failure = error_type("fixture creation refused")
    setattr(failure, "process_created", False)
    setattr(failure, "cleanup_confirmed", True)

    def spawn(*args: object, **kwargs: object) -> SimpleNamespace:
        calls.append(True)
        if len(calls) == 1:
            raise failure
        live[0] = True
        return SimpleNamespace(
            pid=12345, poll=lambda: None,
            instance_receipt=DaemonInstanceReceipt("a" * 32, root / "registry"),
        )

    monkeypatch.setattr(process, "spawn_daemon", spawn)
    monkeypatch.setattr(process, "created_process_identity", lambda child: (child.pid, "fixture-birth"))
    monkeypatch.setattr(
        process, "worker_status",
        lambda root: {"running": live[0], "pid": 12345, "birth": "fixture-birth"},
    )
    with pytest.raises(error_type):
        process.spawn_worker(root)
    assert cli.main(["ensure", "--root", str(root), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["worker"]["running"] is True
    assert len(calls) == 2
    assert not (policy.state_dir(root) / "launch-custody.json").exists()


def _enabled(root: Path) -> None:
    policy.configure(root, owner="manager", provenance="user", project="example")
    (root / "current-version").write_text("0.1.0\n", encoding="utf-8")


@pytest.mark.parametrize("owner", ["disabled", "external"])
@pytest.mark.parametrize("entry", ["run", "_run"])
def test_startup_non_manager_policy_exits_without_starting_a_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    owner: Literal["disabled", "external"], entry: str,
) -> None:
    policy.configure(
        tmp_path, owner=owner, provenance="user",
        external_controller="example-controller" if owner == "external" else None,
    )

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("inactive startup opened a server")

    admissions = []

    @contextmanager
    def admission(*args: object, **kwargs: object) -> Iterator[None]:
        admissions.append("entered")
        try:
            yield
        finally:
            admissions.append("closed")

    monkeypatch.setattr(runtime, "admit_daemon_instance", admission)
    monkeypatch.setattr(asyncio, "start_server", forbidden)
    worker = runtime.Worker(tmp_path)
    assert asyncio.run(getattr(worker, entry)()) == 0
    assert not worker.lease.held
    assert not (policy.state_dir(tmp_path) / process.STATUS_NAME).exists()
    assert admissions == (["entered", "closed"] if entry == "run" else [])


@pytest.mark.parametrize("owner", ["disabled", "external"])
def test_ensure_non_manager_policy_is_successful_and_effect_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    owner: Literal["disabled", "external"],
) -> None:
    from worktree_manager import automatic_updates_cli as cli

    policy.configure(
        tmp_path, owner=owner, provenance="user",
        external_controller="example-controller" if owner == "external" else None,
    )

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("inactive ensure reached startup or worker observation")

    monkeypatch.setattr(autostart, "inspect_autostart", forbidden)
    monkeypatch.setattr(process, "worker_status", forbidden)
    assert process.ensure_worker(tmp_path)["state"] == owner
    assert cli.main(["ensure", "--root", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["worker"]["state"] == owner


@pytest.mark.parametrize("entry", ["run", "_run"])
def test_invalid_startup_policy_still_fails_without_starting_a_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str,
) -> None:
    (tmp_path / policy.POLICY_NAME).write_text("{", encoding="utf-8")

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("invalid startup opened a server")

    monkeypatch.setattr(asyncio, "start_server", forbidden)
    with pytest.raises(policy.PolicyError, match="invalid automatic update policy"):
        asyncio.run(getattr(runtime.Worker(tmp_path), entry)())


@pytest.mark.parametrize("change", ["disable", "stop"])
def test_owner_change_during_lease_acquisition_prevents_startup_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    async def exercise() -> None:
        _enabled(tmp_path)
        worker = runtime.Worker(tmp_path)

        async def acquire() -> bool:
            worker.lease.acquire()
            if change == "disable":
                policy.configure(tmp_path, owner="disabled", provenance="user")
            else:
                worker.request_stop()
            return True

        def forbidden(*args: object, **kwargs: object) -> None:
            pytest.fail("disabled owner reached startup refresh")

        monkeypatch.setattr(worker, "acquire", acquire)
        monkeypatch.setattr(autostart, "inspect_autostart", forbidden)
        assert await worker._run() == 0
        assert not worker.lease.held
        assert not (policy.state_dir(tmp_path) / process.STATUS_NAME).exists()

    asyncio.run(exercise())


def test_stop_during_replacement_observation_never_admits_a_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        _enabled(tmp_path)
        worker = runtime.Worker(tmp_path)

        async def observe() -> bool:
            worker.request_stop()
            return False

        def forbidden(*args: object, **kwargs: object) -> None:
            pytest.fail("shutdown admitted new worker or installer work")

        monkeypatch.setattr(autostart, "inspect_autostart", lambda root: {"registered": False})
        monkeypatch.setattr(worker, "replace_if_stale", observe)
        monkeypatch.setattr(process, "spawn_worker", forbidden)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
        assert await worker._run() == 0
        assert worker.snapshot["state"] == "drained"
        assert not worker.lease.held
        assert not await worker.handover()

    asyncio.run(exercise())


def test_stop_during_cycle_command_preparation_never_creates_installer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enabled(tmp_path)
    worker = runtime.Worker(tmp_path)

    def prepare(root: Path, args: list[str]) -> list[str]:
        worker.request_stop()
        return ["fixture", *args]

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("shutdown admitted an installer after preparation")

    monkeypatch.setattr(process, "selected_command", prepare)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    asyncio.run(worker.cycle())
    assert not (policy.state_dir(tmp_path) / process.STATUS_NAME).exists()


def test_worker_stays_responsive_and_drains_overdue_update_before_disable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        _enabled(tmp_path)
        worker = runtime.Worker(tmp_path)
        released, started = asyncio.Event(), asyncio.Event()

        async def spawn(*args: Any, **kwargs: Any) -> SimpleNamespace:
            async def wait() -> int:
                started.set()
                await released.wait()
                return 0

            return SimpleNamespace(wait=wait)

        monkeypatch.setattr(process, "selected_slot", lambda root: Path(worker.snapshot["runtime"]))
        monkeypatch.setattr(process, "selected_command", lambda root, args: ["canonical", *args])
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        monkeypatch.setattr(runtime, "POLL_SECONDS", 0.01)
        monkeypatch.setattr(runtime, "CYCLE_BUDGET_SECONDS", 0.02)
        task = asyncio.create_task(worker.run())
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.sleep(0.04)
        observed = await asyncio.to_thread(process.worker_status, tmp_path)
        assert observed["running"]
        assert observed["state"] == "draining-overdue-update"
        policy.atomic_json(tmp_path / policy.POLICY_NAME, asdict(policy.Policy(
            provenance="user", user_disabled=True,
        )))
        await asyncio.sleep(0.02)
        assert not task.done()
        released.set()
        assert await asyncio.wait_for(task, timeout=2) == 0
        assert worker.snapshot["state"] == "disabled"
        assert not worker.lease.held
        assert process.worker_status(tmp_path)["running"] is False

    asyncio.run(exercise())


def test_native_supervisor_restarts_only_after_nonowning_worker_qualification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        _enabled(tmp_path)
        worker = runtime.Worker(tmp_path)
        worker.lease.acquire()
        monkeypatch.setattr(process, "selected_slot", lambda root: tmp_path / "new")
        monkeypatch.setattr(autostart, "native_supervisor_state", lambda root: "systemd")
        monkeypatch.setattr(process, "probe", lambda snapshot: {"runtime": str(tmp_path / "new")})
        calls = []

        def qualify(*, timeout: float) -> int:
            assert worker.lease.held
            calls.append(timeout)
            return 0

        monkeypatch.setattr(process, "spawn_worker", lambda *a, **k: SimpleNamespace(
            poll=lambda: 0, wait=qualify,
        ))
        assert await worker.replace_if_stale()
        assert calls == [25]
        assert worker.snapshot["state"] == "native-restart-requested"
        assert not worker.lease.held
        with CutoverLock(policy.state_dir(tmp_path) / "worker-lease"):
            pass

    asyncio.run(exercise())


def test_native_failed_successor_preserves_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        _enabled(tmp_path)
        worker = runtime.Worker(tmp_path)
        worker.lease.acquire()
        monkeypatch.setattr(process, "selected_slot", lambda root: tmp_path / "new")
        monkeypatch.setattr(autostart, "native_supervisor_state", lambda root: "systemd")
        monkeypatch.setattr(process, "spawn_worker", lambda *a, **k: SimpleNamespace(poll=lambda: 23))
        assert not await worker.replace_if_stale()
        assert worker.lease.held and worker.snapshot["state"] == "replacement-deferred"
        worker.lease.release()

    asyncio.run(exercise())


def test_native_qualification_timeout_does_not_spawn_another_live_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        _enabled(tmp_path)
        worker = runtime.Worker(tmp_path)
        worker.lease.acquire()
        monkeypatch.setattr(process, "selected_slot", lambda root: tmp_path / "new")
        monkeypatch.setattr(autostart, "native_supervisor_state", lambda root: "systemd")
        monkeypatch.setattr(process, "probe", lambda snapshot: {"runtime": str(tmp_path / "new")})
        calls = []

        def waiting(*, timeout: float) -> int:
            assert worker.lease.held
            raise subprocess.TimeoutExpired("native candidate", timeout)

        def spawn(*args: Any, **kwargs: Any) -> SimpleNamespace:
            calls.append(True)
            return SimpleNamespace(poll=lambda: None, wait=waiting)

        monkeypatch.setattr(process, "spawn_worker", spawn)
        assert not await worker.replace_if_stale()
        worker.restart_after = 0
        assert not await worker.replace_if_stale()
        assert not await worker.handover(native_restart=False)
        assert len(calls) == 1 and worker.lease.held
        assert "unsettled" in worker.snapshot["reason"]
        worker.lease.release()

    asyncio.run(exercise())


def test_native_selection_change_during_qualification_keeps_original_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        _enabled(tmp_path)
        worker = runtime.Worker(tmp_path)
        worker.lease.acquire()
        selection = [tmp_path / "new"]
        monkeypatch.setattr(process, "selected_slot", lambda root: selection[0])
        monkeypatch.setattr(autostart, "native_supervisor_state", lambda root: "systemd")
        monkeypatch.setattr(process, "probe", lambda snapshot: {"runtime": str(tmp_path / "new")})

        def qualify(*, timeout: float) -> int:
            selection[0] = tmp_path / "newer"
            return 0

        monkeypatch.setattr(process, "spawn_worker", lambda *a, **k: SimpleNamespace(poll=lambda: 0, wait=qualify))
        assert not await worker.replace_if_stale()
        assert worker.lease.held and "selection changed" in worker.snapshot["reason"]
        worker.lease.release()

    asyncio.run(exercise())


def test_native_changed_bootstrap_interpreter_preserves_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        _enabled(tmp_path)
        old = runtime.Worker(tmp_path)
        old.lease.acquire()
        loop = asyncio.get_running_loop()
        candidates: list[tuple[runtime.Worker, asyncio.Task[int]]] = []
        monkeypatch.setattr(process, "selected_slot", lambda root: tmp_path / "new")
        monkeypatch.setattr(process, "runtime_identity", lambda: str(tmp_path / "new"))
        monkeypatch.setattr(autostart, "native_supervisor_state", lambda root: "systemd")
        monkeypatch.setattr(autostart, "inspect_autostart_refresh", lambda root: {
            "registered": True, "activation": "blocked",
            "blockers": ["active service replacement requires separate stop/handover approval"],
        })

        async def launch(standby: str) -> SimpleNamespace:
            candidate = runtime.Worker(tmp_path, standby=standby)
            task = asyncio.create_task(candidate.run())
            candidates.append((candidate, task))

            async def outcome() -> int:
                try:
                    return await task
                except policy.PolicyError:
                    return 1

            return SimpleNamespace(
                poll=lambda: None if not task.done() else (1 if task.exception() else task.result()),
                wait=lambda timeout: asyncio.run_coroutine_threadsafe(outcome(), loop).result(timeout),
            )

        def spawn(root: Path, *, standby: str) -> SimpleNamespace:
            return asyncio.run_coroutine_threadsafe(launch(standby), loop).result(timeout=2)

        monkeypatch.setattr(process, "spawn_worker", spawn)
        assert not await asyncio.wait_for(old.replace_if_stale(), timeout=3)
        assert old.lease.held and old.snapshot["state"] == "replacement-deferred"
        for candidate, task in candidates:
            assert isinstance(task.exception(), policy.PolicyError)
            assert candidate.snapshot["state"] == "starting"
            assert not candidate.lease.held
        assert not list(policy.state_dir(tmp_path).glob("candidate-*.json"))
        old.lease.release()

    asyncio.run(exercise())


def test_standby_validates_saved_schedule_before_publishing_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        monkeypatch.delenv(autostart.UNIT_ENV, raising=False)
        _enabled(tmp_path)
        old = CutoverLock(policy.state_dir(tmp_path) / "worker-lease")
        old.acquire()
        candidate = runtime.Worker(tmp_path, standby="a" * 32)
        monkeypatch.setattr(autostart, "inspect_autostart_refresh", lambda root: {"registered": False})
        monkeypatch.setattr(process, "read_snapshot", lambda path: {"next_due": float("nan")})
        with pytest.raises(policy.PolicyError, match="saved maintenance schedule"):
            await candidate.run()
        assert old.held and not candidate.lease.held
        assert not list(policy.state_dir(tmp_path).glob("candidate-*.json"))
        old.release()

    asyncio.run(exercise())


def test_failed_successor_preparation_keeps_current_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        worker = runtime.Worker(tmp_path)
        worker.lease.acquire()
        monkeypatch.setattr(
            process, "spawn_worker", lambda *args, **kwargs: SimpleNamespace(poll=lambda: 1),
        )
        assert not await worker.handover()
        assert worker.lease.held
        assert worker.snapshot["state"] == "replacement-deferred"
        assert worker.restart_after > time.time()
        worker.lease.release()

    asyncio.run(exercise())


def test_daemon_broker_failure_does_not_retire_a_healthy_controller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        worker = runtime.Worker(tmp_path)
        worker.lease.acquire()
        due = worker.snapshot["next_due"]

        def denied(*args: object, **kwargs: object) -> None:
            raise DaemonSpawnError("fixture lifetime broker denied launch", cleanup_confirmed=True)

        monkeypatch.setattr(process, "spawn_worker", denied)
        assert not await worker.handover()
        assert worker.lease.held
        assert worker.snapshot["state"] == "replacement-deferred"
        assert worker.snapshot["next_due"] == due
        assert "lifetime broker denied" in worker.snapshot["reason"]
        worker.lease.release()

    asyncio.run(exercise())


@pytest.mark.parametrize("native_restart", [False, True])
def test_unconfirmed_failed_launch_keeps_custody_and_prevents_another_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_restart: bool,
) -> None:
    async def exercise() -> None:
        worker = runtime.Worker(tmp_path)
        worker.lease.acquire()
        receipt = DaemonInstanceReceipt("a" * 32, tmp_path / "registry")
        failure = DaemonSpawnError(
            "fixture launch custody uncertain", cleanup_confirmed=False,
            process_created=True, process_identity=(12345, "fixture-birth"),
        )
        child = SimpleNamespace(poll=lambda: None)
        setattr(failure, "process", child)
        setattr(failure, "instance_receipt", receipt)
        calls = []

        def spawn(*args: object, **kwargs: object) -> None:
            calls.append(True)
            raise failure

        monkeypatch.setattr(process, "spawn_worker", spawn)
        monkeypatch.setattr(process, "selected_slot", lambda root: tmp_path / "new")
        assert not await worker.handover(native_restart=native_restart)
        worker.restart_after = 0
        assert not await worker.handover(native_restart=native_restart)
        assert len(calls) == 1
        assert worker._failed_launch is failure
        assert worker.snapshot["unsettled_launch"]["instance_id"] == receipt.instance_id
        assert worker.lease.held
        worker.lease.release()

    asyncio.run(exercise())


def test_resumed_failed_launch_fence_requires_native_and_receipt_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        worker = runtime.Worker(tmp_path)
        owner_thread = threading.get_ident()

        class LoopSnapshot(dict[str, Any]):
            def pop(self, key: str, default: Any = None) -> Any:
                assert threading.get_ident() == owner_thread
                return super().pop(key, default)

        worker.snapshot = LoopSnapshot(worker.snapshot)
        worker.resume_schedule({"unsettled_launch": {
            "instance_id": "a" * 32, "registry_root": str(tmp_path / "registry"),
            "pid": 12345, "birth": "fixture-birth",
        }})
        worker.lease.acquire()
        spawned = []
        observed = ["matching"]
        cleanup: list[Literal["held", "missing", "settled"]] = ["held"]

        def spawn(*args: object, **kwargs: object) -> None:
            spawned.append(True)
            raise DaemonSpawnError("fixture confirmed refusal", cleanup_confirmed=True)

        def settle(receipt: DaemonInstanceReceipt, **kwargs: object) -> InstanceCleanupResult:
            assert receipt.instance_id == "a" * 32
            assert kwargs["terminate"] is False
            assert kwargs["runtime_root"] == tmp_path
            deadline = kwargs["deadline"]
            assert isinstance(deadline, float) and 0 < deadline - time.monotonic() <= 1
            return InstanceCleanupResult(receipt.instance_id, cleanup[0], "fixture")

        monkeypatch.setattr(process, "identity_state", lambda pid, birth: observed[0])
        monkeypatch.setattr(process, "cleanup_instance", settle)
        monkeypatch.setattr(process, "spawn_worker", spawn)
        assert not await worker.handover()
        assert not spawned
        observed[0] = "dead"
        assert not await worker.handover()
        assert not spawned
        cleanup[0] = "missing"
        assert not await worker.handover()
        assert not spawned
        cleanup[0] = "settled"
        assert not await worker.handover()
        assert len(spawned) == 1
        assert "unsettled_launch" not in worker.snapshot
        assert worker.lease.held
        worker.lease.release()

    asyncio.run(exercise())


def test_failed_launch_without_native_identity_never_guesses_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        worker = runtime.Worker(tmp_path)
        worker.lease.acquire()
        calls = []

        def spawn(*args: object, **kwargs: object) -> None:
            calls.append(True)
            raise DaemonSpawnError("fixture identity unavailable", cleanup_confirmed=False)

        def forbidden(*args: object, **kwargs: object) -> None:
            pytest.fail("unknown launch custody reached cleanup")

        monkeypatch.setattr(process, "spawn_worker", spawn)
        monkeypatch.setattr(process, "cleanup_instance", forbidden)
        assert not await worker.handover()
        worker.restart_after = 0
        assert not await worker.handover()
        assert len(calls) == 1
        assert worker.snapshot["unsettled_launch"]["pid"] is None
        assert worker.lease.held
        worker.lease.release()

    asyncio.run(exercise())


def test_failed_activation_reacquires_old_custody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        _enabled(tmp_path)
        worker = runtime.Worker(tmp_path)
        worker.lease.acquire()
        monkeypatch.setattr(process, "selected_slot", lambda root: tmp_path / "new")
        monkeypatch.setattr(
            process, "spawn_worker", lambda *args, **kwargs: SimpleNamespace(poll=lambda: 1),
        )
        monkeypatch.setattr(
            process, "probe",
            lambda snapshot: {"runtime": str(tmp_path / "new"), "worker_id": "successor"},
        )
        monkeypatch.setattr(process, "worker_status", lambda root: {"running": False})
        assert not await worker.handover()
        assert worker.lease.held
        assert worker.snapshot["state"] == "replacement-recovered"
        worker.lease.release()

    asyncio.run(exercise())


def test_real_standby_activation_preserves_due_time_and_single_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        monkeypatch.delenv(autostart.UNIT_ENV, raising=False)
        _enabled(tmp_path)
        old = runtime.Worker(tmp_path)
        old.lease.acquire()
        old.snapshot["next_due"] = time.time() + 3600
        old.snapshot["state"] = "waiting"
        old.snapshot["port"] = 1
        old.publish()
        loop = asyncio.get_running_loop()
        spawned: list[tuple[runtime.Worker, asyncio.Task[int]]] = []
        monkeypatch.setattr(process, "selected_slot", lambda root: tmp_path / "new")
        monkeypatch.setattr(process, "runtime_identity", lambda: str(tmp_path / "new"))
        monkeypatch.setattr(runtime, "POLL_SECONDS", 0.01)

        async def launch(standby: str) -> SimpleNamespace:
            successor = runtime.Worker(tmp_path, standby=standby)
            task = asyncio.create_task(successor.run())
            spawned.append((successor, task))
            return SimpleNamespace(poll=lambda: task.result() if task.done() else None)

        def spawn(root: Path, *, standby: str) -> SimpleNamespace:
            return asyncio.run_coroutine_threadsafe(launch(standby), loop).result(timeout=2)

        monkeypatch.setattr(process, "spawn_worker", spawn)
        assert await asyncio.wait_for(old.handover(), timeout=3)
        successor, task = spawned[0]
        assert not old.lease.held
        assert successor.lease.held
        assert successor.snapshot["next_due"] == old.snapshot["next_due"]
        snapshot = process.read_snapshot(
            policy.state_dir(tmp_path) / process.STATUS_NAME,
        )
        assert snapshot is not None and snapshot["worker_id"] == successor.snapshot["worker_id"]
        policy.configure(tmp_path, owner="disabled", provenance="user")
        assert await asyncio.wait_for(task, timeout=2) == 0
        assert not successor.lease.held

    asyncio.run(exercise())


def test_stop_during_successor_preparation_never_promotes_standby(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        _enabled(tmp_path)
        old = runtime.Worker(tmp_path)
        old.lease.acquire()
        old.publish()
        loop = asyncio.get_running_loop()
        candidates: list[tuple[runtime.Worker, asyncio.Task[int]]] = []
        monkeypatch.setattr(process, "selected_slot", lambda root: tmp_path / "new")
        monkeypatch.setattr(process, "runtime_identity", lambda: str(tmp_path / "new"))
        monkeypatch.setattr(autostart, "inspect_autostart_refresh", lambda root: {"registered": False})
        monkeypatch.setattr(autostart, "inspect_autostart", lambda root: {"registered": False})

        def forbidden(*args: object, **kwargs: object) -> None:
            pytest.fail("uncommitted standby started new work after shutdown")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)

        async def launch(standby: str) -> SimpleNamespace:
            candidate = runtime.Worker(tmp_path, standby=standby)
            task = asyncio.create_task(candidate.run())
            candidates.append((candidate, task))
            old.request_stop()
            return SimpleNamespace(poll=lambda: task.result() if task.done() else None)

        def spawn(root: Path, *, standby: str) -> SimpleNamespace:
            return asyncio.run_coroutine_threadsafe(launch(standby), loop).result(timeout=2)

        monkeypatch.setattr(process, "spawn_worker", spawn)
        assert not await asyncio.wait_for(old.handover(), timeout=3)
        assert old.lease.held
        old.lease.release()
        candidate, task = candidates[0]
        assert await asyncio.wait_for(task, timeout=2) == 0
        assert not candidate.lease.held
        assert candidate.snapshot["state"] == "standby"
        observed = process.read_snapshot(policy.state_dir(tmp_path) / process.STATUS_NAME)
        assert observed is not None and observed["worker_id"] == old.snapshot["worker_id"]

    asyncio.run(exercise())
