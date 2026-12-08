"""Scheduling-custody and draining contracts, separate from native qualification."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator, Literal

import pytest
from agent_procutil import DaemonSpawnError
from zdd.cutover_lock import CutoverLock

from worktree_manager import automatic_updates_autostart as autostart
from worktree_manager import automatic_updates_policy as policy
from worktree_manager import automatic_updates_process as process
from worktree_manager import automatic_updates_runtime as runtime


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


def test_failed_activation_reacquires_old_custody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        worker = runtime.Worker(tmp_path)
        worker.lease.acquire()
        monkeypatch.setattr(process, "selected_slot", lambda root: tmp_path / "new")
        monkeypatch.setattr(
            process, "spawn_worker", lambda *args, **kwargs: SimpleNamespace(poll=lambda: 1),
        )
        monkeypatch.setattr(process, "probe", lambda snapshot: {"runtime": str(tmp_path / "new")})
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
