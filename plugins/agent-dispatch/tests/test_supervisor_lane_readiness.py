from __future__ import annotations

import hashlib
import inspect
import json
import os
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


@pytest.fixture
def native(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Any, ...]:
    from agent_dispatch import __version__, companion, config, self_update, supervisor_lane_status as lane
    from agent_procutil import _daemon_instance_identity as identity, daemon_instances

    root = tmp_path
    monkeypatch.setattr(config, "run_dir", lambda: root / "run")
    monkeypatch.setattr(lane, "require_selected_runtime", lambda _: None)
    monkeypatch.setattr(self_update, "read_current_version", lambda _: __version__)
    monkeypatch.setattr(identity, "birth_identity", lambda _: "fixture-birth")
    monkeypatch.setattr(identity, "identity_state", lambda *_: "matching")
    monkeypatch.setattr(companion, "process_start_token", lambda _: "fixture-start")
    receipt = SimpleNamespace(instance_id="a" * 32, registry_root=root / "registry")
    records: list[dict[str, str]] = []
    calls: list[Path] = []

    def artifact(path: Path) -> None:
        device, inode = identity.path_identity(path)
        calls.append(path)
        records[:] = [{
            "instance_id": receipt.instance_id, "pid": str(os.getpid()),
            "birth": "fixture-birth", "state": "running", "runtime_root": str(root),
            "artifact_count": "1", "artifact_0_path": str(path),
            "artifact_0_device": device, "artifact_0_inode": inode,
        }]

    monkeypatch.setattr(daemon_instances, "inspect_instances", lambda _: records)
    monkeypatch.setattr(
        daemon_instances, "inspect_instance",
        lambda iid, _root=None: next((row for row in records if row.get("instance_id") == iid), None),
    )
    guard = SimpleNamespace(receipt=receipt, add_artifact=artifact)
    profile = root / "supervisor.env"
    profile.write_text("AGENT_DISPATCH_SUPERVISE_LABELS=fixture\n")
    arguments = ["supervise", "--all-repos", "--label", "fixture"]
    return lane, root, profile, arguments, guard, calls, records


def test_native_life_or_started_cycle_is_not_completed_readiness(native: Any) -> None:
    lane, root, profile, argv, guard, calls, _ = native
    with lane.LaneStatus(root, profile, argv, guard) as status:
        assert lane.observation(root, profile, argv)["status"] == "starting"
        status.start()
        observation = lane.observation(root, profile, argv)
        assert observation is not None
        assert observation["status"] == "starting"
        assert observation["first_cycle_pending"] is True
        status.complete()
        observation = lane.observation(root, profile, argv)
        assert observation is not None
        assert observation["status"] == "ready"
        assert observation["first_cycle_pending"] is False
        status.start()
        assert lane.observation(root, profile, argv)["status"] == "ready"
        for _ in range(40):
            status.start()
            status.complete()
        assert len(calls) == 1, "native artifact custody must not grow each cycle"


def test_repeated_clean_incarnations_reclaim_only_their_own_status(native: Any) -> None:
    lane, root, profile, argv, guard, _, _ = native
    for number in range(130):
        guard.receipt.instance_id = f"{number:032x}"
        with lane.LaneStatus(root, profile, argv, guard) as status:
            status.start()
            status.complete()
            assert lane.observation(root, profile, argv)["status"] == "ready"
        assert not status.path.exists()
    assert not list((root / "run").glob("lane-*.status.json"))


def test_clean_exit_refuses_replaced_status_artifact_but_releases_lease(native: Any) -> None:
    lane, _, profile, argv, guard, _, _ = native
    from agent_dispatch.single_instance import is_locked

    status = lane.LaneStatus(profile.parent, profile, argv, guard)
    status.__enter__()
    status.start()
    status.path.rename(status.path.with_suffix(".retained"))
    status.path.write_text("foreign replacement")
    with pytest.raises(OSError):
        status.__exit__()
    assert status.path.read_text() == "foreign replacement"
    assert not is_locked(status.lock.lock_path)


def test_dead_crash_records_are_pruned_before_profile_and_installation_bounds(
    native: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane, root, profile, argv, guard, _, records = native
    from agent_dispatch import supervisor_processes
    from agent_procutil import _daemon_instance_identity as identity
    from agent_dispatch.supervisor_status_io import runtime_status_path

    monkeypatch.setattr(identity, "identity_state", lambda pid, _: "matching" if pid == os.getpid() else "dead")
    with lane.LaneStatus(root, profile, argv, guard) as current:
        current.start()
        current.complete()
        original = json.loads(current.path.read_text())
        foreign = None
        for number in range(270):
            payload = json.loads(json.dumps(original))
            incarnation = f"{number:032x}"
            other = root / "other.env" if number >= 135 else profile
            path = runtime_status_path(
                lane.profile_scope(other) + ":instance:" + incarnation, directory=root / "run",
            )
            payload["generation"]["pid"] = os.getpid() + 100000 + number
            payload["lane_readiness"].update(instance_id=incarnation, profile=str(other))
            path.write_text(json.dumps(payload))
            device, inode = identity.path_identity(path)
            records.append({
                "instance_id": incarnation, "state": "running", "runtime_root": str(root),
                "pid": str(payload["generation"]["pid"]), "birth": "fixture-birth",
                "artifact_count": "1", "artifact_0_path": str(path),
                "artifact_0_device": device, "artifact_0_inode": inode,
            })
            if number == 0:
                # OS death permits filtering, not deleting a foreign owner's artifact.
                records[-1]["runtime_root"] = str(root.parent)
                foreign = path
        assert lane.observation(root, profile, argv)["status"] == "ready"
        monkeypatch.setattr(lane, "os", SimpleNamespace(name="nt"))
        monkeypatch.setattr(supervisor_processes, "iter_windows_processes", lambda: [SimpleNamespace(pid=os.getpid())])
        monkeypatch.setattr(supervisor_processes, "_is_supervisor_runtime", lambda *_: True)
        lane.require_observed_incumbents(root)
        remaining = set((root / "run").glob("lane-*.status.json"))
        assert {current.path, foreign} <= remaining
        assert len(remaining) < 270
        monkeypatch.setattr(supervisor_processes, "iter_windows_processes", lambda: [
            SimpleNamespace(pid=os.getpid()), SimpleNamespace(pid=os.getpid() + 1),
        ])
        with pytest.raises(RuntimeError, match="no duplicate was started"):
            lane.require_observed_incumbents(root)


@pytest.mark.parametrize("change", ["settings", "version", "profile-generation", "birth", "custody", "nonfinite", "no-cycle"])
def test_readiness_binds_profile_settings_cycle_and_native_generation(
    native: Any, change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane, root, profile, argv, guard, _, records = native
    with lane.LaneStatus(root, profile, argv, guard) as status:
        status.start()
        status.complete()
        payload = json.loads(status.path.read_text())
        if change == "settings":
            payload["lane_readiness"]["settings_identity"] = "other"
        elif change == "version":
            payload["runtime_version"] = "old-runtime"
        elif change == "profile-generation":
            profile.write_text("AGENT_DISPATCH_SUPERVISE_LABELS=changed\n")
        elif change == "birth":
            from agent_procutil import _daemon_instance_identity as identity
            monkeypatch.setattr(identity, "identity_state", lambda *_: "unknown")
        elif change == "custody":
            records[0]["pid"] = "123"
        elif change == "nonfinite":
            payload["updated_at"] = float("nan")
        else:
            payload["cycle_id"] = 0
        status.path.write_text(json.dumps(payload))
        if change in {"birth", "custody"}:
            with pytest.raises(RuntimeError, match="native"):
                lane.observation(root, profile, argv)
        else:
            assert lane.observation(root, profile, argv)["status"] != "ready"


def test_supersession_leaves_classic_loop_at_boundary_without_worker_retirement(
    native: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane, root, profile, argv, guard, _, _ = native
    from agent_dispatch import self_update
    monkeypatch.setattr(self_update, "stale_target", lambda *_: root / "incoming-python")
    with lane.LaneStatus(root, profile, argv, guard) as status:
        with pytest.raises(lane.LaneSuperseded):
            status.start()
        assert not status.path.exists()


def test_failed_classic_cycle_never_publishes_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import diagnostic_logs
    from agent_dispatch.supervisor import Supervisor

    def clear_governance(
        _self: Supervisor, _checkpoint: str,
    ) -> dict[str, Any] | None:
        return None

    def fail_poll(_self: Supervisor, *, now: float | None = None) -> list[str]:
        del now
        raise RuntimeError("fixture failed cycle")

    def interrupt_wait(
        _self: Supervisor, timeout: float, *, sleep: Callable[[float], None] | None = None,
    ) -> bool:
        del timeout, sleep
        raise KeyboardInterrupt

    monkeypatch.setattr(diagnostic_logs, "maintain_file_logging", lambda: None)
    supervisor = Supervisor.__new__(Supervisor)
    supervisor.event_wake = None
    supervisor.placement_audit = None
    monkeypatch.setattr(Supervisor, "_recheck_governance", clear_governance)
    monkeypatch.setattr(Supervisor, "poll_once", fail_poll)
    monkeypatch.setattr(Supervisor, "wait_for_turn_end", interrupt_wait)
    starts, completions, failures = [], [], []

    def fail_status_publication() -> None:
        failures.append(1)
        raise OSError("fixture status write failed")

    supervisor.serve(
        interval=0, on_cycle_start=lambda: starts.append(1),
        on_cycle=lambda _: completions.append(1),
        on_cycle_failure=fail_status_publication,
    )
    assert starts == [1]
    assert completions == []
    assert failures == [1]


def test_classic_failure_flag_survives_an_unavailable_status_write(
    native: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane, root, profile, arguments, guard, _, _ = native
    with lane.LaneStatus(root, profile, arguments, guard) as status:
        status.start()

        def fail_write(_completed: float | None) -> None:
            raise OSError("fixture status path unavailable")

        monkeypatch.setattr(status, "_write", fail_write)
        with pytest.raises(OSError, match="status path unavailable"):
            status.fail()

        assert status.cycle_state == "failed"
        assert status.first_cycle_failed is True


def test_unavailable_cycle_observation_never_clears_a_hold_to_spawn(
    native: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane, root, profile, argv, _, _, _ = native
    from agent_dispatch import action_controls, procutil

    monkeypatch.setattr(action_controls, "action_decision", lambda *_, **__: (
        SimpleNamespace(inhibited=False, error=None)
    ))
    monkeypatch.setattr(lane, "observation", lambda *_, **__: (
        (_ for _ in ()).throw(RuntimeError("classic lane status is unavailable: status-json-invalid"))
    ))
    monkeypatch.setattr(procutil, "spawn_dispatch_daemon", lambda *_, **__: (
        pytest.fail("unavailable observation is not permission to spawn")
    ))
    with pytest.raises(RuntimeError, match="readiness remains unconfirmed"):
        lane.ensure(root, profile, argv, timeout=0)


def test_installer_accepts_native_supervisor_with_first_cycle_pending(
    native: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane, root, profile, argv, _, _, _ = native
    from agent_dispatch import action_controls, procutil

    monkeypatch.setattr(action_controls, "action_decision", lambda *_, **__: (
        SimpleNamespace(inhibited=False, error=None)
    ))
    monkeypatch.setattr(lane, "observation", lambda *_, **__: (
        {
            "status": "starting", "pid": 123, "native_observed": True,
            "first_cycle_pending": True,
        }
    ))
    monkeypatch.setattr(procutil, "spawn_dispatch_daemon", lambda *_, **__: (
        pytest.fail("an observed successor must not be started again")
    ))

    assert lane.ensure(root, profile, argv, timeout=0, pending_on_timeout=True) == {
        "status": "first-cycle-pending", "pid": 123,
    }


def test_failed_classic_cycle_is_not_reported_as_pending(native: Any) -> None:
    lane, root, profile, argv, guard, _, _ = native

    with lane.LaneStatus(root, profile, argv, guard) as status:
        status.start()
        status.fail()
        observed = lane.observation(root, profile, argv)

    assert observed is not None
    assert observed["status"] == "starting"
    assert observed["first_cycle_pending"] is False
    assert observed["first_cycle_failed"] is True


def test_failed_classic_cycle_write_retries_before_pending_readiness(
    native: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane, root, profile, arguments, guard, _, _ = native
    status = lane.LaneStatus(root, profile, arguments, guard)
    original_open = Path.open
    write_attempts = 0

    def fail_first_status_open(
        path: Path, mode: str = "r", *args: Any, **kwargs: Any,
    ) -> Any:
        nonlocal write_attempts
        if path == status.path and mode == "w":
            write_attempts += 1
            if write_attempts == 1:
                raise OSError("transient status open failure")
        return original_open(path, mode, *args, **kwargs)

    with status:
        status.start()
        monkeypatch.setattr(Path, "open", fail_first_status_open)
        status.fail()

        observed = lane.observation(root, profile, arguments)
        assert write_attempts == 2
        assert observed is not None
        assert observed["first_cycle_pending"] is False
        assert observed["first_cycle_failed"] is True
        with pytest.raises(RuntimeError, match="first cycle failed before readiness"):
            lane.ensure(root, profile, arguments, timeout=0, pending_on_timeout=True)


def test_classic_source_start_reports_pending_first_cycle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import installation_policy, source_start, supervisor_lane_status

    profiles = tuple(
        (tmp_path / f"{name}.env", ["supervise"], "fixture-generation")
        for name in ("first", "second")
    )
    plan = source_start.ClassicStartupPlan(
        tmp_path, profiles,
    )

    def allow_start(
        _root: Path, *, supervisor_profile: str | None = None,
    ) -> dict[str, bool]:
        return {"start_supervisor": True}

    def pending(
        _root: Path, _profile: Path, _arguments: list[str], *,
        generation: str | None = None, pending_on_timeout: bool = False,
    ) -> dict[str, object]:
        assert generation == "fixture-generation"
        assert pending_on_timeout
        return {"status": "first-cycle-pending"}

    monkeypatch.setattr(installation_policy, "windows_policy", allow_start)
    monkeypatch.setattr(supervisor_lane_status, "ensure", pending)

    assert source_start.ensure_supervisor(
        tmp_path, plan=plan, pending_on_timeout=True,
    ) == {
        "status": "first-cycle-pending", "profiles": 2,
    }
    assert capsys.readouterr().err.count("first cycle is not complete yet") == 1


def test_classic_source_start_checks_pending_readiness_support_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import installation_policy, source_start, supervisor_lane_status

    profiles = tuple(
        (tmp_path / f"{name}.env", ["supervise"], "fixture-generation")
        for name in ("first", "second")
    )
    plan = source_start.ClassicStartupPlan(tmp_path, profiles)
    signature_calls: list[Any] = []
    original_signature = inspect.signature
    ensure_calls: list[dict[str, Any]] = []

    def signature(value: Any) -> Any:
        signature_calls.append(value)
        return original_signature(value)

    def ensure(
        _root: Path, _profile: Path, _arguments: list[str], *,
        generation: str | None = None, pending_on_timeout: bool = False,
    ) -> dict[str, object]:
        ensure_calls.append({
            "generation": generation, "pending_on_timeout": pending_on_timeout,
        })
        return {"status": "ready"}

    monkeypatch.setattr(source_start, "inspect", SimpleNamespace(signature=signature))
    monkeypatch.setattr(
        installation_policy, "windows_policy",
        lambda *_args, **_kwargs: {"start_supervisor": True},
    )
    monkeypatch.setattr(supervisor_lane_status, "ensure", ensure)

    assert source_start.ensure_supervisor(
        tmp_path, plan=plan, pending_on_timeout=True,
    ) == {
        "status": "ready", "profiles": 2,
    }
    assert len(signature_calls) == 1
    assert [call.get("pending_on_timeout") for call in ensure_calls] == [True, True]


def test_classic_source_start_keeps_legacy_readiness_call_strict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import installation_policy, source_start, supervisor_lane_status

    profile = tmp_path / "supervisor.env"
    plan = source_start.ClassicStartupPlan(
        tmp_path, ((profile, ["supervise", "--all-repos"], "fixture-generation"),),
    )
    calls: list[str | None] = []

    def allow_start(
        _root: Path, *, supervisor_profile: str | None = None,
    ) -> dict[str, bool]:
        return {"start_supervisor": True}

    def legacy_ensure(
        _root: Path, _profile: Path, _arguments: list[str], *,
        generation: str | None = None,
    ) -> dict[str, object]:
        calls.append(generation)
        return {"status": "ready"}

    monkeypatch.setattr(installation_policy, "windows_policy", allow_start)
    monkeypatch.setattr(supervisor_lane_status, "ensure", legacy_ensure)

    assert source_start.ensure_supervisor(tmp_path, plan=plan) == {
        "status": "ready", "profiles": 1,
    }
    assert calls == ["fixture-generation"]


def test_classic_source_start_is_strict_without_installer_opt_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import installation_policy, source_start, supervisor_lane_status

    profile = tmp_path / "supervisor.env"
    plan = source_start.ClassicStartupPlan(
        tmp_path, ((profile, ["supervise"], "fixture-generation"),),
    )
    pending_options: list[bool] = []

    def allow_start(
        _root: Path, *, supervisor_profile: str | None = None,
    ) -> dict[str, bool]:
        return {"start_supervisor": True}

    def ensure(
        _root: Path, _profile: Path, _arguments: list[str], *,
        generation: str | None = None, pending_on_timeout: bool = False,
    ) -> dict[str, object]:
        pending_options.append(pending_on_timeout)
        return {"status": "ready"}

    monkeypatch.setattr(installation_policy, "windows_policy", allow_start)
    monkeypatch.setattr(supervisor_lane_status, "ensure", ensure)

    assert source_start.ensure_supervisor(tmp_path, plan=plan) == {
        "status": "ready", "profiles": 1,
    }
    assert pending_options == [False]


def test_classic_source_start_rejects_pending_without_installer_opt_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import installation_policy, source_start, supervisor_lane_status

    profile = tmp_path / "supervisor.env"
    plan = source_start.ClassicStartupPlan(
        tmp_path, ((profile, ["supervise"], "fixture-generation"),),
    )
    monkeypatch.setattr(
        installation_policy, "windows_policy",
        lambda *_args, **_kwargs: {"start_supervisor": True},
    )
    monkeypatch.setattr(
        supervisor_lane_status, "ensure",
        lambda *_args, **_kwargs: {"status": "first-cycle-pending"},
    )

    with pytest.raises(RuntimeError, match="cannot accept a pending first cycle"):
        source_start.ensure_supervisor(tmp_path, plan=plan)


def test_installer_does_not_accept_malformed_completed_cycle_as_pending(
    native: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane, root, profile, argv, guard, _, _ = native
    from agent_dispatch import action_controls, procutil

    monkeypatch.setattr(action_controls, "action_decision", lambda *_, **__: (
        SimpleNamespace(inhibited=False, error=None)
    ))
    monkeypatch.setattr(procutil, "spawn_dispatch_daemon", lambda *_, **__: (
        pytest.fail("an observed successor must not be started again")
    ))

    with lane.LaneStatus(root, profile, argv, guard) as status:
        status.start()
        status.complete()
        payload = json.loads(status.path.read_text())
        payload["updated_at"] = float("nan")
        status.path.write_text(json.dumps(payload))
        observed = lane.observation(root, profile, argv)
        assert observed is not None
        assert observed["status"] == "starting"
        assert observed["first_cycle_pending"] is False
        from agent_dispatch.supervisor_status_io import first_cycle_pending
        assert first_cycle_pending({
            "cycle_id": 1, "cycle_started_at": 1.0, "cycle_state": "running",
            "first_cycle_failed": False,
        }) is False
        with pytest.raises(RuntimeError, match="readiness remains unconfirmed"):
            lane.ensure(root, profile, argv, timeout=0, pending_on_timeout=True)


def test_failed_master_cycle_is_not_reported_as_pending(native: Any) -> None:
    from agent_dispatch import supervise_cli, supervisor_status_io

    scope = "failed-cycle-fixture"
    supervise_cli._write_supervisor_cycle_start(scope, 1, 1.0)
    supervise_cli._write_supervisor_cycle_failure(scope, 1)

    payload, error = supervise_cli._read_supervisor_runtime_status(scope)
    assert error is None and payload is not None
    assert payload["cycle_state"] == "failed"
    assert payload["first_cycle_failed"] is True
    assert not supervisor_status_io.completed_cycle_ready(payload)
    assert not supervisor_status_io.first_cycle_pending(payload)


def test_failed_cycle_progress_invalidates_pending_after_failure_replace_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import config, supervise_cli, supervisor_status_io

    monkeypatch.setattr(config, "run_dir", lambda: tmp_path)
    scope = "failed-progress-write-fixture"
    supervise_cli._write_supervisor_cycle_start(scope, 1, 1.0, readiness_identity="selected")
    path = supervisor_status_io.runtime_status_path(scope)
    payload, error = supervisor_status_io.read_status(path)
    assert error is None and payload is not None
    assert supervisor_status_io.first_cycle_pending(payload)

    original_replace = os.replace
    replace_calls = 0

    def fail_first_replace(*args: Any, **kwargs: Any) -> None:
        nonlocal replace_calls
        replace_calls += 1
        if replace_calls == 1:
            raise OSError("transient status replacement failure")
        original_replace(*args, **kwargs)

    monkeypatch.setattr(os, "replace", fail_first_replace)
    with pytest.raises(OSError, match="transient status replacement failure"):
        supervise_cli._write_supervisor_cycle_failure(scope, 1)

    payload, error = supervisor_status_io.read_status(path)
    assert error is None and payload is not None
    assert payload["first_cycle_failed"] is False
    assert supervisor_status_io.first_cycle_pending(payload)
    generation = payload["generation"]
    assert isinstance(generation, dict)
    pid = generation.get("pid")
    start_token = generation.get("start_token")
    assert type(pid) is int and isinstance(start_token, str)
    supervisor_status_io.write_progress(
        path, {"phase": "failed", "observed_at": 2.0, "cycle_id": 1},
        pid=pid, start_token=start_token,
    )

    payload, error = supervisor_status_io.read_status(path)
    assert error is None and payload is not None
    assert payload["progress"]["phase"] == "failed"
    assert payload["first_cycle_failed"] is False
    assert not supervisor_status_io.first_cycle_pending(payload)


def test_failure_transition_cannot_be_overwritten_by_progress_publication(
    native: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from threading import Event, Thread, current_thread

    from agent_dispatch import supervise_cli, supervisor_status_io

    scope = "failed-cycle-progress-fixture"
    supervise_cli._write_supervisor_cycle_start(scope, 1, 1.0)
    path = supervisor_status_io.runtime_status_path(scope)
    original_read = supervisor_status_io.read_status
    progress_read = Event()
    release_progress = Event()
    failure_read = Event()
    failure_started = Event()
    errors: list[Exception] = []

    def paused_read(status_path: Path) -> tuple[dict[str, Any] | None, str | None]:
        result = original_read(status_path)
        name = current_thread().name
        if name == "progress-writer":
            progress_read.set()
            if not release_progress.wait(5):
                raise RuntimeError("progress writer fixture timed out")
        elif name == "failure-writer":
            failure_read.set()
        return result

    monkeypatch.setattr(supervisor_status_io, "read_status", paused_read)

    def write_progress() -> None:
        try:
            supervisor_status_io.write_progress(
                path, {"phase": "starting", "cycle_id": 1},
                pid=os.getpid(), start_token="fixture-start",
            )
        except Exception as error:
            errors.append(error)

    def write_failure() -> None:
        failure_started.set()
        try:
            supervisor_status_io.write_cycle_failure(scope, 1)
        except Exception as error:
            errors.append(error)

    progress_thread = Thread(target=write_progress, name="progress-writer")
    failure_thread = Thread(target=write_failure, name="failure-writer")
    progress_thread.start()
    assert progress_read.wait(5)
    failure_thread.start()
    assert failure_started.wait(5)
    failure_read_before_release = failure_read.wait(1)
    release_progress.set()
    progress_thread.join(5)
    failure_thread.join(5)

    assert not failure_read_before_release
    assert not progress_thread.is_alive()
    assert not failure_thread.is_alive()
    assert errors == []
    payload, error = original_read(path)
    assert error is None and payload is not None
    assert payload["cycle_state"] == "failed"
    assert payload["first_cycle_failed"] is True


@pytest.mark.parametrize("identity", [None, "fixture-settings"])
def test_optional_readiness_extension_preserves_existing_master_status(
    native: Any, identity: str | None,
) -> None:
    from agent_dispatch import supervise_cli

    supervise_cli._write_supervisor_cycle_start(
        "master-fixture", 1, 1.0, authority_target="local",
        readiness_identity=identity,
    )
    supervise_cli._write_supervisor_runtime_status(
        "master-fixture", SimpleNamespace(completed_at=2.0, running=[], backing_off=[]),
    )
    payload, error = supervise_cli._read_supervisor_runtime_status("master-fixture")
    assert error is None and payload is not None
    assert payload["cycle_id"] == 1
    assert payload["cycle_started_at"] == 1.0
    assert payload["updated_at"] == 2.0
    assert payload["generation"]["start_token"] == "fixture-start"
    assert payload["owner"]["authority_target"] == "local"
    from agent_dispatch.supervisor_health import supervisor_progress_observation
    observation = supervisor_progress_observation(
        payload, token_source=lambda _: "fixture-start", now=2.1,
    )
    assert observation["state"] == "progressing"
    assert observation["recovery_permitted"] is False
    if identity is None:
        assert "lane_readiness" not in payload
    else:
        assert payload["lane_readiness"]["settings_identity"] == identity


def test_downlevel_master_status_is_not_claimed_as_new_readiness(
    native: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane, root, profile, _, _, _, records = native
    from agent_dispatch import config, supervisor_registration
    from agent_dispatch.single_instance import SingleInstance, lock_path_for
    from agent_dispatch.supervisor_status_io import runtime_status_path
    from agent_procutil import daemon_instances

    monkeypatch.setattr(supervisor_registration, "registration_scope", lambda _: ("fixture", "default"))
    monkeypatch.setattr(daemon_instances, "inspect_instances", lambda *args: records)
    records[:] = [{
        "state": "running", "pid": str(os.getpid()), "birth": "fixture-birth",
        "runtime_root": str(root),
    }]
    scope = "supervisor:fixture:default"
    lock = SingleInstance(lock_path_for(config.run_dir(), scope))
    assert lock.acquire()
    try:
        runtime_status_path(scope).write_text(json.dumps({
            "runtime_version": lane.__version__,
            "generation": {"pid": os.getpid(), "start_token": "fixture-start"},
            "cycle_id": 1, "cycle_started_at": 1.0, "updated_at": 2.0,
        }))
        with pytest.raises(RuntimeError, match="support is unavailable"):
            lane.master_observation(
                root, ["supervise", "serve"], profile,
                hashlib.sha256(profile.read_bytes()).hexdigest(),
            )
    finally:
        lock.release()


@pytest.mark.parametrize("stale_lock", [False, True])
def test_master_observation_does_not_refuse_a_starting_native_owner(
    native: Any, monkeypatch: pytest.MonkeyPatch, stale_lock: bool,
) -> None:
    lane, root, profile, _, _, _, _ = native
    from agent_dispatch import config, single_instance, supervisor_registration

    monkeypatch.setattr(supervisor_registration, "registration_scope", lambda _: ("fixture", "default"))
    lock = single_instance.SingleInstance(single_instance.lock_path_for(
        config.run_dir(), "supervisor:fixture:default",
    ))
    owner = lock.lock_path.with_suffix(".lock.owner")
    if stale_lock:
        # A dead pre-reboot holder left both files behind, unlocked.
        lock.lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock.lock_path.write_bytes(b"999999")
        owner.write_text("999999", encoding="ascii")
    refusals = []
    original_sync = os.fsync

    def competing_start(fd: int) -> None:
        # A slow observer write must not hold the daemon's startup singleton.
        original_sync(fd)
        admitted = lock.acquire()
        refusals.append(not admitted)
        lock.release()

    monkeypatch.setattr(os, "fsync", competing_start)
    assert lane.master_observation(
        root, ["supervise", "serve"], profile,
        hashlib.sha256(profile.read_bytes()).hexdigest(),
    ) is None
    assert not any(refusals), "the readiness observer refused the real singleton acquisition"
    if stale_lock:
        assert lock.lock_path.read_bytes() == b"999999", "the observer rewrote the stale lock"
        assert owner.read_text(encoding="ascii") == "999999"
    else:
        assert not lock.lock_path.exists(), "an absent owner requires no singleton mutation"


def test_lane_startup_waits_out_a_momentary_lock_holder(native: Any) -> None:
    import threading
    from agent_dispatch.single_instance import SingleInstance

    lane, root, profile, argv, guard, _, _ = native
    status = lane.LaneStatus(root, profile, argv, guard)
    holder = SingleInstance(status.lock.lock_path)
    assert holder.acquire()
    timer = threading.Timer(0.15, holder.release)
    timer.start()
    try:
        with status:
            assert status.lock.acquisition is not None
    finally:
        timer.join()


def test_lane_startup_is_superseded_by_a_persistent_holder(
    native: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import single_instance
    from agent_dispatch.single_instance import SingleInstance

    lane, root, profile, argv, guard, _, _ = native
    monkeypatch.setattr(single_instance, "_STARTUP_LOCK_WAIT_SECONDS", 0.1)
    status = lane.LaneStatus(root, profile, argv, guard)
    holder = SingleInstance(status.lock.lock_path)
    assert holder.acquire()
    try:
        with pytest.raises(lane.LaneSuperseded):
            status.__enter__()
    finally:
        holder.release()


def test_master_observation_reports_pending_and_failed_serve_cycles(
    native: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane, root, profile, _, _, _, _ = native
    records: list[dict[str, str]] = []
    from agent_dispatch import config, supervise_cli, supervisor_registration
    from agent_dispatch.single_instance import SingleInstance, lock_path_for
    from agent_procutil import daemon_instances

    def registration_scope(_arguments: Any) -> tuple[str, str]:
        return "fixture", "default"

    def inspect_instances(*_args: Any) -> list[dict[str, str]]:
        return records

    monkeypatch.setattr(supervisor_registration, "registration_scope", registration_scope)
    monkeypatch.setattr(daemon_instances, "inspect_instances", inspect_instances)
    records[:] = [{
        "state": "running", "pid": str(os.getpid()), "birth": "fixture-birth",
        "runtime_root": str(root),
    }]
    scope = "supervisor:fixture:default"
    lock = SingleInstance(lock_path_for(config.run_dir(), scope))
    assert lock.acquire()
    try:
        arguments = ["supervise", "serve"]
        profile_generation = hashlib.sha256(profile.read_bytes()).hexdigest()
        supervise_cli._write_supervisor_cycle_start(
            scope, 1, 1.0, readiness_identity=lane.settings_identity(arguments),
            profile_binding={"path": str(profile), "generation": profile_generation},
        )
        observed = lane.master_observation(root, arguments, profile, profile_generation)
        assert observed is not None
        assert observed["status"] == "starting"
        assert observed["native_observed"] is True
        assert observed["first_cycle_pending"] is True
        assert "first_cycle_failed" not in observed

        supervise_cli._write_supervisor_cycle_failure(scope, 1)
        observed = lane.master_observation(root, arguments, profile, profile_generation)
        assert observed is not None
        assert observed["status"] == "starting"
        assert observed["first_cycle_pending"] is False
        assert observed["first_cycle_failed"] is True
    finally:
        lock.release()


@pytest.mark.parametrize("change", ["path", "generation"])
def test_master_pending_is_bound_to_the_requested_profile(
    native: Any, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    lane, root, profile, _, _, _, records = native
    from agent_dispatch import config, procutil, supervise_cli, supervisor_registration
    from agent_dispatch.single_instance import SingleInstance, lock_path_for
    from agent_procutil import daemon_instances

    monkeypatch.setattr(supervisor_registration, "registration_scope", lambda _: ("fixture", "default"))
    monkeypatch.setattr(daemon_instances, "inspect_instances", lambda *args: records)
    records[:] = [{
        "state": "running", "pid": str(os.getpid()), "birth": "fixture-birth",
        "runtime_root": str(root),
    }]
    scope = "supervisor:fixture:default"
    lock = SingleInstance(lock_path_for(config.run_dir(), scope))
    assert lock.acquire()
    try:
        arguments = ["supervise", "serve"]
        current_generation = hashlib.sha256(profile.read_bytes()).hexdigest()
        supervise_cli._write_supervisor_cycle_start(
            scope, 1, 1.0, readiness_identity=lane.settings_identity(arguments),
            profile_binding={"path": str(profile), "generation": current_generation},
        )
        if change == "path":
            requested_profile = root / "replacement-supervisor.env"
            requested_profile.write_bytes(profile.read_bytes())
        else:
            requested_profile = profile
            requested_profile.write_text(
                "AGENT_DISPATCH_SUPERVISE_LABELS=changed\n", encoding="utf-8",
            )
        requested_generation = hashlib.sha256(requested_profile.read_bytes()).hexdigest()
        monkeypatch.setattr(
            procutil, "spawn_dispatch_daemon",
            lambda *_args, **_kwargs: pytest.fail("stale master must not start a successor"),
        )

        with pytest.raises(RuntimeError, match="readiness remains unconfirmed"):
            lane.ensure(
                root, requested_profile, arguments, timeout=0,
                generation=requested_generation, pending_on_timeout=True,
            )
    finally:
        lock.release()


def test_master_completion_survives_next_cycle_but_not_generation_or_settings_change() -> None:
    from agent_dispatch import supervise_cli, supervisor_status_io

    scope = "completed-fixture"
    first_binding = {"path": "fixture/first.env", "generation": "a" * 64}
    next_binding = {"path": "fixture/next.env", "generation": "b" * 64}
    supervise_cli._write_supervisor_cycle_start(
        scope, 1, 1.0, readiness_identity="first", profile_binding=first_binding,
    )
    supervise_cli._write_supervisor_runtime_status(
        scope, SimpleNamespace(completed_at=2.0, running=[], backing_off=[]),
    )
    supervise_cli._write_supervisor_cycle_start(
        scope, 2, 3.0, readiness_identity="first", profile_binding=first_binding,
    )
    path = supervisor_status_io.runtime_status_path(scope)
    payload, error = supervisor_status_io.read_status(path)
    assert error is None and payload is not None
    assert payload["updated_at"] == 2.0
    assert payload["cycle_state"] == "running"
    assert supervisor_status_io.completed_cycle_ready(payload)
    assert payload["completed_cycle"]["cycle_id"] == 1
    assert payload["profile_binding"] == first_binding
    supervise_cli._write_supervisor_cycle_start(
        scope, 3, 4.0, readiness_identity="changed", profile_binding=next_binding,
    )
    payload, _ = supervisor_status_io.read_status(path)
    assert payload is not None
    assert payload["profile_binding"] == next_binding
    assert "completed_cycle" not in payload
    assert not supervisor_status_io.completed_cycle_ready(payload)
    supervise_cli._write_supervisor_runtime_status(
        scope, SimpleNamespace(completed_at=5.0, running=[], backing_off=[]),
    )
    payload, _ = supervisor_status_io.read_status(path)
    assert payload is not None
    payload["generation"]["start_token"] = "previous-incarnation"
    path.write_text(json.dumps(payload))
    supervise_cli._write_supervisor_cycle_start(scope, 1, 6.0, readiness_identity="changed")
    payload, _ = supervisor_status_io.read_status(path)
    assert payload is not None
    assert "completed_cycle" not in payload
    assert not supervisor_status_io.completed_cycle_ready(payload)


def test_new_generation_preserves_first_cycle_failure_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import supervise_cli, supervisor_status_io

    scope = "failed-first-cycle-initialization"
    path = tmp_path / "supervisor.status.json"
    monkeypatch.setattr(supervise_cli, "_supervisor_runtime_status_path", lambda _scope: path)

    supervise_cli._write_supervisor_cycle_start(
        scope, 1, 1.0, readiness_identity="selected", first_cycle_failed=True,
    )

    payload, error = supervisor_status_io.read_status(path)
    assert error is None and payload is not None
    assert payload["updated_at"] is None
    assert payload["first_cycle_failed"] is True
    assert not supervisor_status_io.first_cycle_pending(payload)
    assert not supervisor_status_io.completed_cycle_ready(payload)


def test_unmarked_master_restart_does_not_inherit_predecessor_settings(
    native: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane, root, profile, _, _, _, records = native
    from agent_dispatch import config, supervise_cli, supervisor_registration
    from agent_dispatch.single_instance import SingleInstance, lock_path_for
    from agent_dispatch.supervisor_status_io import runtime_status_path
    from agent_procutil import daemon_instances

    monkeypatch.setattr(supervisor_registration, "registration_scope", lambda _: ("fixture", "default"))
    monkeypatch.setattr(daemon_instances, "inspect_instances", lambda *args: records)
    records[:] = [{
        "state": "running", "pid": str(os.getpid()), "birth": "fixture-birth",
        "runtime_root": str(root),
    }]
    scope = "supervisor:fixture:default"
    lock = SingleInstance(lock_path_for(config.run_dir(), scope))
    assert lock.acquire()
    try:
        path = runtime_status_path(scope)
        path.write_text(json.dumps({
            "generation": {"pid": os.getpid() + 100000, "start_token": "predecessor"},
            "lane_readiness": {"capability": lane.CAPABILITY, "settings_identity": "old-settings"},
            "cycle_id": 99, "cycle_started_at": 1.0, "updated_at": 2.0,
        }))
        supervise_cli._write_supervisor_cycle_start(scope, 1, 3.0)
        supervise_cli._write_supervisor_runtime_status(
            scope, SimpleNamespace(completed_at=4.0, running=[], backing_off=[]),
        )
        current = json.loads(path.read_text())
        assert current["generation"]["pid"] == os.getpid()
        assert "lane_readiness" not in current
        with pytest.raises(RuntimeError, match="support is unavailable"):
            lane.master_observation(
                root, ["supervise", "serve", "--interval", "17"], profile,
                hashlib.sha256(profile.read_bytes()).hexdigest(),
            )
    finally:
        lock.release()


def test_corrupt_predecessor_does_not_poison_valid_current_discovery(
    native: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane, root, profile, argv, guard, _, _ = native
    from agent_dispatch import supervisor_processes

    with lane.LaneStatus(root, profile, argv, guard) as status:
        status.start()
        status.complete()
        status.path.with_name(status.path.name.replace("a" * 32, "b" * 32)).write_text("{")
        assert lane.observation(root, profile, argv)["status"] == "ready"
        monkeypatch.setattr("agent_dispatch.supervisor_lane_status.os", SimpleNamespace(name="nt"))
        monkeypatch.setattr(supervisor_processes, "iter_windows_processes", lambda: [
            SimpleNamespace(pid=os.getpid()),
        ])
        monkeypatch.setattr(supervisor_processes, "_is_supervisor_runtime", lambda *_: True)
        lane.require_observed_incumbents(root)
        monkeypatch.setattr(supervisor_processes, "iter_windows_processes", lambda: [
            SimpleNamespace(pid=os.getpid()), SimpleNamespace(pid=os.getpid() + 100000),
        ])
        with pytest.raises(RuntimeError, match="no supported profile readiness"):
            lane.require_observed_incumbents(root)


def test_corrupt_current_record_keeps_held_lease_unknown_not_absent(
    native: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane, root, profile, argv, guard, _, _ = native
    from agent_dispatch import supervisor_processes

    with lane.LaneStatus(root, profile, argv, guard) as status:
        status.start()
        historical = json.loads(status.path.read_text())
        historical["generation"] = {"pid": os.getpid() + 100000, "start_token": "old"}
        status.path.with_name(status.path.name.replace("a" * 32, "b" * 32)).write_text(json.dumps(historical))
        status.path.write_text("{")
        result = lane.observation(root, profile, argv)
        assert result["status"] == "starting"
        assert not result.get("native_observed")
        monkeypatch.setattr("agent_dispatch.supervisor_lane_status.os", SimpleNamespace(name="nt"))
        monkeypatch.setattr(supervisor_processes, "iter_windows_processes", lambda: [
            SimpleNamespace(pid=os.getpid()),
        ])
        monkeypatch.setattr(supervisor_processes, "_is_supervisor_runtime", lambda *_: True)
        with pytest.raises(RuntimeError, match="no supported profile readiness"):
            lane.require_observed_incumbents(root)


@pytest.mark.parametrize("ready", [False, True])
def test_nonwindows_classic_refuses_unprovable_absence_but_reuses_observed_owner(
    native: Any, monkeypatch: pytest.MonkeyPatch, ready: bool,
) -> None:
    lane, root, profile, argv, _, _, _ = native
    from agent_dispatch import action_controls, procutil

    monkeypatch.setattr("agent_dispatch.supervisor_lane_status.os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(action_controls, "action_decision", lambda *_, **__: (
        SimpleNamespace(inhibited=False, error=None)
    ))
    monkeypatch.setattr(lane, "observation", lambda *_: (
        {"status": "ready", "pid": 123} if ready else None
    ))
    monkeypatch.setattr(procutil, "spawn_dispatch_daemon", lambda *_, **__: (
        pytest.fail("unobserved POSIX classic absence must not start a duplicate")
    ))
    if ready:
        assert lane.ensure(root, profile, argv, timeout=0)["pid"] == 123
    else:
        with pytest.raises(RuntimeError, match="discovery is unavailable"):
            lane.ensure(root, profile, argv, timeout=0)


def test_unobserved_classic_incumbent_prevents_duplicate_without_retirement(
    native: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane, root, _, _, _, _, _ = native
    from agent_dispatch import supervisor_processes

    monkeypatch.setattr(lane, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(supervisor_processes, "iter_windows_processes", lambda: [SimpleNamespace(pid=123)])
    monkeypatch.setattr(supervisor_processes, "_is_supervisor_runtime", lambda *_: True)
    with pytest.raises(RuntimeError, match="no duplicate was started"):
        lane.require_observed_incumbents(root)


@pytest.mark.skipif(os.name != "nt", reason="Windows startup policy")
@pytest.mark.parametrize("automatic,allowed,expected", [(True, True, False), (False, True, True), (False, False, False)])
def test_automatic_inhibition_is_separate_from_explicit_start_and_disabled_intent(
    native: Any, monkeypatch: pytest.MonkeyPatch, automatic: bool, allowed: bool, expected: bool,
) -> None:
    from agent_dispatch import __main__ as cli, action_controls, config, installation_policy

    alive: list[bool] = []
    monkeypatch.setattr(config, "has_live_local_coordinator", lambda: bool(alive))
    monkeypatch.setattr(action_controls, "action_decision", lambda *_, **options: (
        SimpleNamespace(inhibited=options["automatic"], error=None)
    ))
    monkeypatch.setattr(installation_policy, "windows_policy", lambda *_, **__: {
        "start_coordinator": allowed,
    })
    monkeypatch.setattr(cli, "_spawn_coordinator_process", lambda: alive.append(True))
    assert cli._lazy_start_coordinator(timeout=1, automatic=automatic) is expected
    assert bool(alive) is expected
