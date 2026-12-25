"""Regression tests for classic --legacy-env master supervisor readiness (#2420)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any

import pytest

from agent_dispatch import __version__, supervisor_lane_status as lane
from agent_dispatch import supervisor_processes
from agent_dispatch.single_instance import SingleInstance, lock_path_for
from agent_dispatch.supervisor_status_io import runtime_status_path


def _write_master_status(
    run_directory: Path,
    scope: str,
    *,
    pid: int,
    start_token: str,
    capability: str | None = lane.CAPABILITY,
) -> tuple[Path, SingleInstance]:
    status_path = runtime_status_path(scope, directory=run_directory)
    status_path.parent.mkdir(parents=True, exist_ok=True)
    lock = SingleInstance(lock_path_for(run_directory, scope))
    assert lock.acquire()
    payload: dict[str, Any] = {
        "runtime_version": __version__,
        "cycle_state": "completed",
        "generation": {"pid": pid, "start_token": start_token},
    }
    if capability is not None:
        payload["lane_readiness"] = {
            "capability": capability,
            "settings_identity": "test-identity",
        }
    status_path.write_text(json.dumps(payload), encoding="utf-8")
    return status_path, lock


def test_require_observed_incumbents_recognizes_verified_master_supervisor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "dispatch"
    run_directory = root / "run"
    run_directory.mkdir(parents=True)
    pid = os.getpid()
    token = "master-start-token"
    _, lock = _write_master_status(
        run_directory, "supervisor:cloud-test:default", pid=pid, start_token=token,
    )
    try:
        monkeypatch.setattr(lane, "os", SimpleNamespace(name="nt", path=os.path))
        monkeypatch.setattr("agent_dispatch.config.run_dir", lambda: run_directory)
        monkeypatch.setattr(
            "agent_dispatch.companion.process_start_token",
            lambda candidate: token if candidate == pid else None,
        )
        monkeypatch.setattr(
            "agent_procutil.daemon_instances.inspect_instances",
            lambda *_args, **_kwargs: [
                {
                    "pid": str(pid),
                    "state": "running",
                    "birth": "birth-1",
                    "runtime_root": str(root),
                }
            ],
        )
        monkeypatch.setattr(
            "agent_procutil._daemon_instance_identity.identity_state",
            lambda candidate, birth: "matching" if candidate == pid and birth == "birth-1" else "dead",
        )
        monkeypatch.setattr(
            supervisor_processes,
            "iter_windows_processes",
            lambda: [SimpleNamespace(pid=pid)],
        )
        monkeypatch.setattr(supervisor_processes, "_is_supervisor_runtime", lambda *_: True)

        # Verified master supervisor with no lane-*.status.json must be recognized.
        lane.require_observed_incumbents(root)

        # Adding an unrecognized supervisor process must still fail closed.
        monkeypatch.setattr(
            supervisor_processes,
            "iter_windows_processes",
            lambda: [SimpleNamespace(pid=pid), SimpleNamespace(pid=pid + 99999)],
        )
        with pytest.raises(RuntimeError, match="no supported profile readiness"):
            lane.require_observed_incumbents(root)
    finally:
        lock.release()


def test_require_observed_incumbents_rejects_master_without_capability_or_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "dispatch"
    run_directory = root / "run"
    run_directory.mkdir(parents=True)
    pid = os.getpid()
    token = "master-start-token"
    _, lock = _write_master_status(
        run_directory,
        "supervisor:cloud-test:default",
        pid=pid,
        start_token=token,
        capability=None,
    )
    try:
        monkeypatch.setattr(lane, "os", SimpleNamespace(name="nt", path=os.path))
        monkeypatch.setattr("agent_dispatch.config.run_dir", lambda: run_directory)
        monkeypatch.setattr(
            "agent_dispatch.companion.process_start_token",
            lambda candidate: token if candidate == pid else None,
        )
        monkeypatch.setattr(
            "agent_procutil.daemon_instances.inspect_instances",
            lambda *_args, **_kwargs: [
                {
                    "pid": str(pid),
                    "state": "running",
                    "birth": "birth-1",
                    "runtime_root": str(root),
                }
            ],
        )
        monkeypatch.setattr(
            "agent_procutil._daemon_instance_identity.identity_state",
            lambda candidate, birth: "matching" if candidate == pid and birth == "birth-1" else "dead",
        )
        monkeypatch.setattr(
            supervisor_processes,
            "iter_windows_processes",
            lambda: [SimpleNamespace(pid=pid)],
        )
        monkeypatch.setattr(supervisor_processes, "_is_supervisor_runtime", lambda *_: True)

        with pytest.raises(RuntimeError, match="no supported profile readiness"):
            lane.require_observed_incumbents(root)
    finally:
        lock.release()


def test_ensure_serve_waits_through_master_handoff_without_spawning_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "dispatch"
    run_directory = root / "run"
    run_directory.mkdir(parents=True)
    profile = root / "supervisor.env"
    profile.write_text("AGENT_DISPATCH_SUPERVISE_MODE=serve\n", encoding="utf-8")
    generation = hashlib.sha256(profile.read_bytes()).hexdigest()

    observations: list[dict[str, Any] | None] = [
        None,
        None,
        {"status": "starting", "pid": 4242, "native_observed": True},
        {"status": "ready", "pid": 4242, "native_observed": True},
    ]
    spawned: list[Any] = []
    census_calls: list[Path] = []

    monkeypatch.setattr(lane, "os", SimpleNamespace(name="nt", environ=os.environ, path=os.path))
    monkeypatch.setattr(lane, "require_selected_runtime", lambda _root: None)
    monkeypatch.setattr(lane, "HANDOFF_GRACE_SECONDS", 5.0)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    monkeypatch.setattr("agent_dispatch.config.run_dir", lambda: run_directory)
    monkeypatch.setattr(
        "agent_dispatch.action_controls.action_decision",
        lambda *_args, **_kwargs: SimpleNamespace(inhibited=False, error=None),
    )
    monkeypatch.setattr(
        lane,
        "master_observation",
        lambda *_args, **_kwargs: observations.pop(0) if observations else {"status": "ready", "pid": 4242},
    )

    def _unobserved(_root: Path, **_kwargs: Any) -> None:
        census_calls.append(_root)
        raise RuntimeError(
            "incumbent supervisor has no supported profile readiness; "
            "no duplicate was started and no incumbent or worker was stopped"
        )

    monkeypatch.setattr(lane, "require_observed_incumbents", _unobserved)
    monkeypatch.setattr(
        "agent_dispatch.procutil.spawn_dispatch_daemon",
        lambda *args, **kwargs: spawned.append((args, kwargs)),
    )

    result = lane.ensure(
        root,
        profile,
        ["supervise", "serve", "--legacy-env", "--interval", "30", "--machine", "test-host"],
        timeout=5.0,
        generation=generation,
    )
    assert result["status"] == "ready"
    assert result["pid"] == 4242
    assert spawned == []
    assert len(census_calls) == 1


def test_ensure_serve_fails_closed_after_handoff_grace_expires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "dispatch"
    run_directory = root / "run"
    run_directory.mkdir(parents=True)
    profile = root / "supervisor.env"
    profile.write_text("AGENT_DISPATCH_SUPERVISE_MODE=serve\n", encoding="utf-8")
    generation = hashlib.sha256(profile.read_bytes()).hexdigest()

    spawned: list[Any] = []
    monkeypatch.setattr(lane, "os", SimpleNamespace(name="nt", environ=os.environ, path=os.path))
    monkeypatch.setattr(lane, "require_selected_runtime", lambda _root: None)
    monkeypatch.setattr(lane, "HANDOFF_GRACE_SECONDS", 0.02)
    monkeypatch.setattr("agent_dispatch.config.run_dir", lambda: run_directory)
    monkeypatch.setattr(
        "agent_dispatch.action_controls.action_decision",
        lambda *_args, **_kwargs: SimpleNamespace(inhibited=False, error=None),
    )
    monkeypatch.setattr(lane, "master_observation", lambda *_args, **_kwargs: None)

    def _unobserved(_root: Path, **_kwargs: Any) -> None:
        raise RuntimeError(
            "incumbent supervisor has no supported profile readiness; "
            "no duplicate was started and no incumbent or worker was stopped"
        )

    monkeypatch.setattr(lane, "require_observed_incumbents", _unobserved)
    monkeypatch.setattr(
        "agent_dispatch.procutil.spawn_dispatch_daemon",
        lambda *args, **kwargs: spawned.append((args, kwargs)),
    )

    with pytest.raises(RuntimeError, match="no supported profile readiness"):
        lane.ensure(
            root,
            profile,
            ["supervise", "serve", "--legacy-env", "--interval", "30", "--machine", "test-host"],
            timeout=5.0,
            generation=generation,
        )
    assert spawned == []


def test_ensure_serve_refuses_duplicate_when_profile_changes_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "dispatch"
    run_directory = root / "run"
    run_directory.mkdir(parents=True)
    profile = root / "supervisor.env"
    profile.write_text("AGENT_DISPATCH_SUPERVISE_MODE=serve\nAGENT_DISPATCH_SUPERVISE_MACHINE=new-host\n", encoding="utf-8")
    generation = hashlib.sha256(profile.read_bytes()).hexdigest()

    pid = os.getpid()
    token = "old-scope-token"
    status_path, lock = _write_master_status(
        run_directory, "supervisor:old-host:default", pid=pid, start_token=token,
    )
    payload = json.loads(status_path.read_text(encoding="utf-8"))
    payload["profile_binding"] = {"path": str(profile), "generation": "older-generation"}
    status_path.write_text(json.dumps(payload), encoding="utf-8")

    spawned: list[Any] = []
    try:
        monkeypatch.setattr(lane, "os", SimpleNamespace(name="nt", environ=os.environ, path=os.path))
        monkeypatch.setattr(lane, "require_selected_runtime", lambda _root: None)
        monkeypatch.setattr("agent_dispatch.config.run_dir", lambda: run_directory)
        monkeypatch.setattr(
            "agent_dispatch.action_controls.action_decision",
            lambda *_args, **_kwargs: SimpleNamespace(inhibited=False, error=None),
        )
        monkeypatch.setattr(
            "agent_dispatch.companion.process_start_token",
            lambda candidate: token if candidate == pid else None,
        )
        monkeypatch.setattr(
            "agent_procutil.daemon_instances.inspect_instances",
            lambda *_args, **_kwargs: [
                {
                    "pid": str(pid),
                    "state": "running",
                    "birth": "birth-1",
                    "runtime_root": str(root),
                }
            ],
        )
        monkeypatch.setattr(
            "agent_procutil._daemon_instance_identity.identity_state",
            lambda candidate, birth: "matching" if candidate == pid and birth == "birth-1" else "dead",
        )
        monkeypatch.setattr(
            supervisor_processes,
            "iter_windows_processes",
            lambda **_kwargs: [SimpleNamespace(pid=pid)],
        )
        monkeypatch.setattr(supervisor_processes, "_is_supervisor_runtime", lambda *_: True)
        monkeypatch.setattr(
            "agent_dispatch.procutil.spawn_dispatch_daemon",
            lambda *args, **kwargs: spawned.append((args, kwargs)),
        )

        with pytest.raises(RuntimeError, match="already owns this profile on another scope"):
            lane.ensure(
                root,
                profile,
                ["supervise", "serve", "--legacy-env", "--interval", "30", "--machine", "new-host"],
                timeout=5.0,
                generation=generation,
            )
        assert spawned == []
    finally:
        lock.release()


def test_ensure_serve_does_not_spawn_duplicate_when_successor_acquires_lease_during_census(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "dispatch"
    run_directory = root / "run"
    run_directory.mkdir(parents=True)
    profile = root / "supervisor.env"
    profile.write_text("AGENT_DISPATCH_SUPERVISE_MODE=serve\n", encoding="utf-8")
    generation = hashlib.sha256(profile.read_bytes()).hexdigest()

    observations: list[dict[str, Any] | None] = [
        None,
        {"status": "starting", "pid": 5151, "native_observed": True},
        {"status": "ready", "pid": 5151, "native_observed": True},
    ]
    spawned: list[Any] = []
    census_timeouts: list[float | None] = []

    monkeypatch.setattr(lane, "os", SimpleNamespace(name="nt", environ=os.environ, path=os.path))
    monkeypatch.setattr(lane, "require_selected_runtime", lambda _root: None)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    monkeypatch.setattr("agent_dispatch.config.run_dir", lambda: run_directory)
    monkeypatch.setattr(
        "agent_dispatch.action_controls.action_decision",
        lambda *_args, **_kwargs: SimpleNamespace(inhibited=False, error=None),
    )
    monkeypatch.setattr(
        lane,
        "master_observation",
        lambda *_args, **_kwargs: observations.pop(0) if observations else {"status": "ready", "pid": 5151},
    )

    def _census_passes(_root: Path, *, timeout: float | None = None, **_kwargs: Any) -> None:
        census_timeouts.append(timeout)

    monkeypatch.setattr(lane, "require_observed_incumbents", _census_passes)
    monkeypatch.setattr(
        "agent_dispatch.procutil.spawn_dispatch_daemon",
        lambda *args, **kwargs: spawned.append((args, kwargs)),
    )

    result = lane.ensure(
        root,
        profile,
        ["supervise", "serve", "--legacy-env", "--interval", "30", "--machine", "test-host"],
        timeout=5.0,
        generation=generation,
    )
    assert result["status"] == "ready"
    assert result["pid"] == 5151
    assert spawned == []
    assert len(census_timeouts) == 1
    assert census_timeouts[0] is not None and census_timeouts[0] <= 5.0
