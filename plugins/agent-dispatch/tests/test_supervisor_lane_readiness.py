from __future__ import annotations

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
    starts, completions = [], []
    supervisor.serve(
        interval=0, on_cycle_start=lambda: starts.append(1),
        on_cycle=lambda _: completions.append(1),
    )
    assert starts == [1]
    assert completions == []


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


def test_classic_source_start_reports_pending_first_cycle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_dispatch import installation_policy, source_start, supervisor_lane_status

    profile = tmp_path / "supervisor.env"
    plan = source_start.ClassicStartupPlan(
        tmp_path, ((profile, ["supervise", "--all-repos"], "fixture-generation"),),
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

    assert source_start.ensure_supervisor(tmp_path, plan=plan) == {
        "status": "first-cycle-pending", "profiles": 1,
    }
    assert "first cycle is not complete yet" in capsys.readouterr().err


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
    original_signature = source_start.inspect.signature
    ensure_calls: list[dict[str, Any]] = []

    def signature(value: Any) -> Any:
        signature_calls.append(value)
        return original_signature(value)

    def ensure(*_args: Any, **kwargs: Any) -> dict[str, object]:
        ensure_calls.append(kwargs)
        return {"status": "ready"}

    monkeypatch.setattr(source_start, "inspect", SimpleNamespace(signature=signature))
    monkeypatch.setattr(
        installation_policy, "windows_policy",
        lambda *_args, **_kwargs: {"start_supervisor": True},
    )
    monkeypatch.setattr(supervisor_lane_status, "ensure", ensure)

    assert source_start.ensure_supervisor(tmp_path, plan=plan) == {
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
        with pytest.raises(RuntimeError, match="readiness remains unconfirmed"):
            lane.ensure(root, profile, argv, timeout=0, pending_on_timeout=True)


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
    lane, root, _, _, _, _, records = native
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
            lane.master_observation(root, ["supervise", "serve"])
    finally:
        lock.release()


def test_master_observation_does_not_refuse_a_starting_native_owner(
    native: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane, root, _, _, _, _, _ = native
    from agent_dispatch import config, single_instance, supervisor_registration

    monkeypatch.setattr(supervisor_registration, "registration_scope", lambda _: ("fixture", "default"))
    lock = single_instance.SingleInstance(single_instance.lock_path_for(
        config.run_dir(), "supervisor:fixture:default",
    ))
    refusals = []
    original_sync = os.fsync

    def competing_start(fd: int) -> None:
        # A slow observer write must not hold the daemon's startup singleton.
        original_sync(fd)
        admitted = lock.acquire()
        refusals.append(not admitted)
        lock.release()

    monkeypatch.setattr(os, "fsync", competing_start)
    assert lane.master_observation(root, ["supervise", "serve"]) is None
    assert not any(refusals), "the readiness observer refused the real singleton acquisition"
    assert not lock.lock_path.exists(), "an absent owner requires no singleton mutation"


def test_master_completion_survives_next_cycle_but_not_generation_or_settings_change() -> None:
    from agent_dispatch import supervise_cli, supervisor_status_io

    scope = "completed-fixture"
    supervise_cli._write_supervisor_cycle_start(scope, 1, 1.0, readiness_identity="first")
    supervise_cli._write_supervisor_runtime_status(
        scope, SimpleNamespace(completed_at=2.0, running=[], backing_off=[]),
    )
    supervise_cli._write_supervisor_cycle_start(scope, 2, 3.0, readiness_identity="first")
    path = supervisor_status_io.runtime_status_path(scope)
    payload, error = supervisor_status_io.read_status(path)
    assert error is None and payload is not None
    assert payload["updated_at"] < payload["cycle_started_at"]
    assert supervisor_status_io.completed_cycle_ready(payload)
    assert payload["completed_cycle"]["cycle_id"] == 1
    supervise_cli._write_supervisor_cycle_start(scope, 3, 4.0, readiness_identity="changed")
    payload, _ = supervisor_status_io.read_status(path)
    assert payload is not None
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


def test_unmarked_master_restart_does_not_inherit_predecessor_settings(
    native: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane, root, _, _, _, _, records = native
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
            lane.master_observation(root, ["supervise", "serve", "--interval", "17"])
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
