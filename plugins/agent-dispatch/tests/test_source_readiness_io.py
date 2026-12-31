from __future__ import annotations

import argparse
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from agent_dispatch.source_start import SupervisorStartupPlan


def _configured_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> SupervisorStartupPlan:
    from agent_dispatch import pool_source_snapshot, remote_dispatch, source_start, supervisor_source

    def read_declarations(_root: Path) -> pool_source_snapshot.DeclarationRead:
        return pool_source_snapshot.DeclarationRead((), True, "")

    def is_peer_machine(_machine: str) -> bool:
        return False

    monkeypatch.setattr(pool_source_snapshot, "read_supervisor_declarations", read_declarations)
    monkeypatch.setattr(remote_dispatch, "is_peer_machine", is_peer_machine)
    (tmp_path / "supervisor.env").write_text(
        "AGENT_DISPATCH_SUPERVISE_MODE=serve\n", encoding="utf-8",
    )
    plan = source_start.supervisor_plan(tmp_path)
    assert isinstance(plan, source_start.SupervisorStartupPlan)
    settings: dict[str, Any] = {"fixture": "settings"}

    def effective_settings(_arguments: argparse.Namespace) -> dict[str, Any]:
        return settings

    def read_prepared(
        _root: Path, *_args: Any, **_kwargs: Any,
    ) -> dict[str, Any]:
        return {"generation": {"pid": 41}, "settings": settings}

    monkeypatch.setattr(supervisor_source, "effective_settings", effective_settings)
    monkeypatch.setattr(supervisor_source, "read_prepared", read_prepared)
    return plan


def test_completed_prefetch_is_recorded_as_fresh_source_read() -> None:
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    daemon = SupervisorDaemon(SimpleNamespace(), "fixture")
    daemon._reconcile_deadline = time.monotonic() + 5.0
    read_started = Event()
    release_read = Event()

    def read_overrides() -> dict[str, dict[str, Any]]:
        read_started.set()
        assert release_read.wait(2)
        return {"fixture": {"enabled": False}}

    try:
        daemon._prefetch_bounded_read("overrides", read_overrides)
        future = daemon._discovery_futures["overrides"]
        assert read_started.wait(1)
        assert not future.done()
        with ThreadPoolExecutor(max_workers=1) as calls:
            read = calls.submit(daemon._bounded_read, "overrides", read_overrides)
            release_read.set()
            assert read.result(timeout=2) == {"fixture": {"enabled": False}}
        assert daemon._source_observations["overrides"].state == "fresh"
    finally:
        release_read.set()
        daemon.shutdown()


def test_completed_prefetch_from_an_older_collection_stays_delayed() -> None:
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    daemon = SupervisorDaemon(SimpleNamespace(), "fixture")
    daemon._source_attempt = 1
    daemon._reconcile_deadline = time.monotonic() + 5.0
    read_started = Event()
    release_read = Event()

    def read_overrides() -> dict[str, dict[str, Any]]:
        read_started.set()
        assert release_read.wait(2)
        return {"fixture": {"enabled": False}}

    try:
        daemon._prefetch_bounded_read("overrides", read_overrides)
        future = daemon._discovery_futures["overrides"]
        assert read_started.wait(1)
        daemon._reconcile_deadline = time.monotonic()
        with pytest.raises(TimeoutError):
            daemon._bounded_read("overrides", read_overrides)

        release_read.set()
        future.result(timeout=2)
        daemon._source_attempt += 1
        daemon._reconcile_deadline = time.monotonic() + 5.0

        assert daemon._bounded_read("overrides", read_overrides) == {
            "fixture": {"enabled": False},
        }
        assert daemon._source_observations["overrides"].state == "delayed"
    finally:
        release_read.set()
        daemon.shutdown()


@pytest.mark.parametrize("observation", ["transient", "persistent", "corrupt"])
def test_readiness_retains_unavailable_observation_until_valid_or_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, observation: str,
) -> None:
    from agent_dispatch import companion, config, single_instance, source_start, supervisor_source
    from agent_dispatch import supervisor_status_io
    from agent_dispatch import __version__

    plan = _configured_plan(monkeypatch, tmp_path)
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)
    monkeypatch.setattr(single_instance, "read_holder_pid", lambda _: 41)
    monkeypatch.setattr(companion, "process_start_token", lambda _: "birth")
    monkeypatch.setattr(
        supervisor_source, "spawn_candidate",
        lambda *_args, **_kwargs: pytest.fail("unknown I/O is not absence"),
    )
    clock = [0.0]
    calls: list[bool] = []
    monkeypatch.setattr(source_start, "time", SimpleNamespace(
        monotonic=lambda: clock[0],
        sleep=lambda duration: clock.__setitem__(0, clock[0] + duration),
    ))

    def read_status(
        _path: Path,
    ) -> tuple[dict[str, Any] | None, str | None]:
        calls.append(True)
        if observation == "corrupt":
            return None, "status-json-invalid"
        if observation == "persistent" or len(calls) <= 2:
            return None, "status-read-unavailable"
        return {
            "generation": {"pid": 41, "start_token": "birth"},
            "runtime_version": __version__, "cycle_id": 1,
            "updated_at": 2, "cycle_started_at": 1,
        }, None

    monkeypatch.setattr(supervisor_status_io, "read_status", read_status)
    if observation == "transient":
        assert source_start.ensure_supervisor(tmp_path, plan=plan) == {
            "status": "ready", "pid": 41,
        }
        assert len(calls) == 3 and clock[0] > 0
    else:
        message = "status-json-invalid" if observation == "corrupt" else "status-read-unavailable"
        with pytest.raises(RuntimeError, match=message):
            source_start.ensure_supervisor(tmp_path, plan=plan)
        if observation == "persistent":
            assert 60 <= clock[0] < 61
        else:
            assert len(calls) == 1 and clock[0] == 0


@pytest.mark.parametrize(
    ("cycle_state", "first_cycle_failed", "allow_pending", "expected"),
    [
        ("running", False, True, "pending"),
        ("running", False, False, "strict"),
        ("failed", True, True, "failed"),
    ],
)
def test_source_start_pending_requires_a_current_running_first_cycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cycle_state: str,
    first_cycle_failed: bool,
    allow_pending: bool,
    expected: str,
) -> None:
    from agent_dispatch import companion, config, single_instance, source_start
    from agent_dispatch import supervisor_status_io
    from agent_dispatch import __version__

    plan = _configured_plan(monkeypatch, tmp_path)
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)
    monkeypatch.setattr(single_instance, "read_holder_pid", lambda _: 41)
    monkeypatch.setattr(companion, "process_start_token", lambda _: "birth")
    clock = [0.0]

    def sleep(_duration: float) -> None:
        clock[0] = 60.0

    monkeypatch.setattr(
        source_start, "time",
        SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep),
    )
    monkeypatch.setattr(supervisor_status_io, "read_status", lambda _path: ({
        "generation": {"pid": 41, "start_token": "birth"},
        "runtime_version": __version__,
        "cycle_id": 1,
        "cycle_started_at": 1.0,
        "updated_at": None,
        "cycle_state": cycle_state,
        "first_cycle_failed": first_cycle_failed,
    }, None))

    if expected == "pending":
        assert source_start.ensure_supervisor(
            tmp_path, plan=plan, pending_on_timeout=allow_pending,
        ) == {"status": "first-cycle-pending", "pid": 41}
        assert "first cycle is not complete yet" in capsys.readouterr().err
    else:
        message = (
            "first cycle failed before readiness was confirmed"
            if expected == "failed" else "native application readiness remains unconfirmed"
        )
        with pytest.raises(RuntimeError, match=message):
            source_start.ensure_supervisor(
                tmp_path, plan=plan, pending_on_timeout=allow_pending,
            )


@pytest.mark.parametrize("status_state", ["older-version", "recovered-after-io-error", "io-error"])
def test_ensure_supervisor_proactively_spawns_only_for_confirmed_older_lock_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status_state: str,
) -> None:
    from agent_dispatch import companion, config, single_instance, source_start, supervisor_source
    from agent_dispatch import supervisor_status_io

    plan = _configured_plan(monkeypatch, tmp_path)
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)
    monkeypatch.setattr(single_instance, "read_holder_pid", lambda _: 700)
    monkeypatch.setattr(companion, "process_start_token", lambda _: "old-birth")
    monkeypatch.setattr(supervisor_source, "read_prepared", lambda *_a, **_k: None)

    spawned: list[str] = []

    def fake_spawn(*_args: Any, **_kwargs: Any) -> Any:
        spawned.append("spawned")
        return SimpleNamespace(pid=701, poll=lambda: None)

    monkeypatch.setattr(supervisor_source, "spawn_candidate", fake_spawn)
    clock = [0.0]

    def sleep(duration: float) -> None:
        clock[0] += duration if clock[0] < 1.0 else 60.0

    monkeypatch.setattr(
        source_start, "time",
        SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep),
    )
    reads = [0]

    def read_status(_path: Path) -> tuple[dict[str, Any] | None, str | None]:
        reads[0] += 1
        if status_state == "io-error":
            return None, "status-read-unavailable"
        if status_state == "recovered-after-io-error" and reads[0] <= 2:
            return None, "status-read-unavailable"
        return {
            "generation": {"pid": 700, "start_token": "old-birth"},
            "runtime_version": "0.1.0-old",
            "cycle_state": "failed",
        }, None

    monkeypatch.setattr(supervisor_status_io, "read_status", read_status)
    if status_state == "io-error":
        with pytest.raises(RuntimeError, match="status-read-unavailable"):
            source_start.ensure_supervisor(tmp_path, plan=plan)
        assert spawned == []
    else:
        with pytest.raises(RuntimeError, match=r"native application readiness remains unconfirmed") as exc:
            source_start.ensure_supervisor(tmp_path, plan=plan)
        # Must spawn once even when initial status reads were unavailable, never duplicating.
        assert spawned == ["spawned"]
        text = str(exc.value)
        assert "holder_pid=700" in text
        assert "status_version=0.1.0-old" in text
        assert "candidate_pid=701" in text


def test_ensure_supervisor_fails_closed_with_diagnostics_when_predecessor_does_not_withdraw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a predecessor never withdraws (e.g. AGENT_DISPATCH_SUPERVISOR_SELF_UPDATE=0),
    ensure_supervisor fails closed at the readiness deadline with actionable diagnostics
    instead of forcibly killing the predecessor or claiming false success."""
    from agent_dispatch import companion, config, single_instance, source_start, supervisor_source
    from agent_dispatch import supervisor_status_io

    plan = _configured_plan(monkeypatch, tmp_path)
    settings: dict[str, Any] = {"fixture": "settings"}
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)
    monkeypatch.setattr(single_instance, "read_holder_pid", lambda _: 700)
    monkeypatch.setattr(companion, "process_start_token", lambda _: "old-birth")
    monkeypatch.setattr(
        supervisor_source, "read_prepared",
        lambda _root, *_a, **_k: {"generation": {"pid": 701}, "settings": settings},
    )
    clock = [0.0]

    def sleep(_duration: float) -> None:
        clock[0] = 60.0

    monkeypatch.setattr(
        source_start, "time",
        SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep),
    )
    monkeypatch.setattr(supervisor_status_io, "read_status", lambda _path: ({
        "generation": {"pid": 700, "start_token": "old-birth"},
        "runtime_version": "0.1.0-old",
        "cycle_state": "completed",
    }, None))

    with pytest.raises(RuntimeError, match="native application readiness remains unconfirmed") as exc:
        source_start.ensure_supervisor(tmp_path, plan=plan, pending_on_timeout=True)
    text = str(exc.value)
    assert "elapsed=60.0s" in text
    assert "holder_pid=700" in text
    assert "status_version=0.1.0-old" in text
    assert "prepared_pid=701" in text


def test_ensure_supervisor_bounds_prepared_rediscovery_during_readiness_polling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a candidate is already prepared, the 100ms readiness loop must not
    re-enumerate preparation files and the native registry on every tick."""
    from agent_dispatch import companion, config, single_instance, source_start, supervisor_source
    from agent_dispatch import supervisor_status_io
    from agent_dispatch import __version__

    plan = _configured_plan(monkeypatch, tmp_path)
    settings: dict[str, Any] = {"fixture": "settings"}
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)
    clock = [0.0]
    prepared_scans: list[float] = []

    def counting_read_prepared(_root: Path, *_a: Any, **_k: Any) -> dict[str, Any]:
        prepared_scans.append(clock[0])
        return {"generation": {"pid": 701}, "settings": settings}

    monkeypatch.setattr(supervisor_source, "read_prepared", counting_read_prepared)
    monkeypatch.setattr(
        supervisor_source, "spawn_candidate",
        lambda *_a, **_k: pytest.fail("already-prepared candidate must not respawn"),
    )
    monkeypatch.setattr(
        single_instance, "read_holder_pid",
        lambda _lock: 701 if clock[0] >= 20.0 else 700,
    )
    monkeypatch.setattr(
        companion, "process_start_token",
        lambda pid: "new-birth" if pid == 701 else "old-birth",
    )
    monkeypatch.setattr(
        source_start, "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda duration: clock.__setitem__(0, clock[0] + duration),
        ),
    )

    def read_status(_path: Path) -> tuple[dict[str, Any], None]:
        if clock[0] >= 20.0:
            return {
                "generation": {"pid": 701, "start_token": "new-birth"},
                "runtime_version": __version__,
                "cycle_id": 1,
                "cycle_started_at": 19.0,
                "updated_at": 20.0,
                "cycle_state": "completed",
            }, None
        return {
            "generation": {"pid": 700, "start_token": "old-birth"},
            "runtime_version": "0.1.0-old",
            "cycle_state": "completed",
        }, None

    monkeypatch.setattr(supervisor_status_io, "read_status", read_status)
    assert source_start.ensure_supervisor(tmp_path, plan=plan, pending_on_timeout=True) == {
        "status": "ready", "pid": 701,
    }
    # 200 status ticks at 0.1s must trigger only a small bounded number of prepared scans
    # (1 initial + <=4 periodic at 5s intervals + 1 fresh validation on readiness acceptance).
    assert len(prepared_scans) <= 8


def test_ensure_supervisor_grants_bounded_settle_grace_after_late_predecessor_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a predecessor holds the lock until t=54s and the new supervisor's cycle 1
    fails transiently before cycle 4 succeeds at t=70.5s, ensure_supervisor must grant
    the bounded post-acquisition settle grace instead of aborting mid-retry at t=60s."""
    from agent_dispatch import __version__, companion, config, single_instance, source_start
    from agent_dispatch import supervisor_source, supervisor_status_io

    plan = _configured_plan(monkeypatch, tmp_path)
    settings: dict[str, Any] = {"fixture": "settings"}
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)
    monkeypatch.setattr(
        supervisor_source, "read_prepared",
        lambda _root, *_a, **_k: {"generation": {"pid": 701}, "settings": settings},
    )
    clock = [0.0]
    monkeypatch.setattr(
        single_instance, "read_holder_pid",
        lambda _lock: 701 if clock[0] >= 54.0 else 700,
    )
    monkeypatch.setattr(
        companion, "process_start_token",
        lambda pid: "new-birth" if pid == 701 else "old-birth",
    )
    monkeypatch.setattr(
        source_start, "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda duration: clock.__setitem__(0, round(clock[0] + duration, 6)),
        ),
    )

    def read_status(_path: Path) -> tuple[dict[str, Any], None]:
        if clock[0] < 54.0:
            return {
                "generation": {"pid": 700, "start_token": "old-birth"},
                "runtime_version": "0.1.0-old",
                "cycle_state": "completed",
            }, None
        if clock[0] < 70.5:
            return {
                "generation": {"pid": 701, "start_token": "new-birth"},
                "runtime_version": __version__,
                "cycle_id": 2,
                "cycle_started_at": 58.0,
                "updated_at": None,
                "cycle_state": "running",
                "first_cycle_failed": True,
            }, None
        return {
            "generation": {"pid": 701, "start_token": "new-birth"},
            "runtime_version": __version__,
            "cycle_id": 4,
            "cycle_started_at": 70.0,
            "updated_at": 70.5,
            "cycle_state": "completed",
            "first_cycle_failed": False,
            "completed_cycle": {
                "generation": {"pid": 701, "start_token": "new-birth"},
                "runtime_version": __version__,
                "cycle_id": 4,
                "started_at": 70.0,
                "completed_at": 70.5,
            },
        }, None

    monkeypatch.setattr(supervisor_status_io, "read_status", read_status)
    assert source_start.ensure_supervisor(tmp_path, plan=plan, pending_on_timeout=True) == {
        "status": "ready", "pid": 701,
    }
    assert 70.5 <= clock[0] < 84.0


def test_ensure_supervisor_fails_closed_after_post_handoff_settle_grace_expires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Post-acquisition settle grace is one-time and strictly bounded: a permanently
    failing new owner after a late handoff fails closed once the 60s grace expires."""
    from agent_dispatch import __version__, companion, config, single_instance, source_start
    from agent_dispatch import supervisor_source, supervisor_status_io

    plan = _configured_plan(monkeypatch, tmp_path)
    settings: dict[str, Any] = {"fixture": "settings"}
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)
    monkeypatch.setattr(
        supervisor_source, "read_prepared",
        lambda _root, *_a, **_k: {"generation": {"pid": 701}, "settings": settings},
    )
    clock = [0.0]
    monkeypatch.setattr(
        single_instance, "read_holder_pid",
        lambda _lock: 701 if clock[0] >= 54.0 else 700,
    )
    monkeypatch.setattr(
        companion, "process_start_token",
        lambda pid: "new-birth" if pid == 701 else "old-birth",
    )
    monkeypatch.setattr(
        source_start, "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda duration: clock.__setitem__(0, round(clock[0] + duration, 6)),
        ),
    )

    def read_status(_path: Path) -> tuple[dict[str, Any], None]:
        if clock[0] < 54.0:
            return {
                "generation": {"pid": 700, "start_token": "old-birth"},
                "runtime_version": "0.1.0-old",
                "cycle_state": "completed",
            }, None
        return {
            "generation": {"pid": 701, "start_token": "new-birth"},
            "runtime_version": __version__,
            "cycle_id": 1,
            "cycle_started_at": 54.0,
            "updated_at": None,
            "cycle_state": "failed",
            "first_cycle_failed": True,
        }, None

    monkeypatch.setattr(supervisor_status_io, "read_status", read_status)
    with pytest.raises(RuntimeError, match="first cycle failed before readiness was confirmed"):
        source_start.ensure_supervisor(tmp_path, plan=plan, pending_on_timeout=True)
    assert clock[0] == pytest.approx(114.0)


def test_ensure_supervisor_preserves_settle_grace_across_same_version_profile_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """During a same-version primary-profile handoff, the predecessor on the old
    profile must neither consume the settle grace nor trigger per-tick prepared
    scans; the requested successor gets the 30s grace once it acquires the lock."""
    import hashlib
    from agent_dispatch import __version__, companion, config, single_instance, source_start
    from agent_dispatch import supervisor_source, supervisor_status_io

    base_plan = _configured_plan(monkeypatch, tmp_path)
    profile = tmp_path / "custom-supervisor.env"
    profile_bytes = b"AGENT_DISPATCH_SUPERVISE_MODE=serve\n"
    profile.write_bytes(profile_bytes)
    profile_gen = hashlib.sha256(profile_bytes).hexdigest()

    plan = source_start.SupervisorStartupPlan(
        base_plan.root, base_plan.args, base_plan.machine, base_plan.env,
        base_plan.scope, base_plan.argv, profile, profile_gen, {},
    )
    settings: dict[str, Any] = {"fixture": "settings"}
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)

    from agent_dispatch.supervisor_profile import MasterProfile

    new_binding = MasterProfile(
        profile, profile_gen, list(plan.argv), source_primary=True, profile_values={},
    ).preparation()
    old_binding = {**new_binding, "generation": "0" * 64}

    prepared_scans: list[tuple[float, int | None]] = []

    def counting_read_prepared(
        _root: Path, *_a: Any, pid: int | None = None, **_k: Any,
    ) -> dict[str, Any] | None:
        prepared_scans.append((clock[0], pid))
        if pid == 700:
            return None
        return {"generation": {"pid": 702}, "settings": settings, "profile_binding": new_binding}

    monkeypatch.setattr(supervisor_source, "read_prepared", counting_read_prepared)
    clock = [0.0]
    monkeypatch.setattr(
        single_instance, "read_holder_pid",
        lambda _lock: 702 if clock[0] >= 54.0 else 700,
    )
    monkeypatch.setattr(
        companion, "process_start_token",
        lambda pid: "new-birth" if pid == 702 else "old-birth",
    )
    monkeypatch.setattr(
        source_start, "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda duration: clock.__setitem__(0, round(clock[0] + duration, 6)),
        ),
    )

    def read_status(_path: Path) -> tuple[dict[str, Any], None]:
        if clock[0] < 54.0:
            return {
                "generation": {"pid": 700, "start_token": "old-birth"},
                "runtime_version": __version__,
                "profile_binding": old_binding,
                "cycle_id": 1,
                "cycle_started_at": 1.0,
                "updated_at": None,
                "cycle_state": "running",
                "first_cycle_failed": False,
            }, None
        if clock[0] < 70.5:
            return {
                "generation": {"pid": 702, "start_token": "new-birth"},
                "runtime_version": __version__,
                "profile_binding": new_binding,
                "cycle_id": 2,
                "cycle_started_at": 58.0,
                "updated_at": None,
                "cycle_state": "running",
                "first_cycle_failed": True,
            }, None
        return {
            "generation": {"pid": 702, "start_token": "new-birth"},
            "runtime_version": __version__,
            "profile_binding": new_binding,
            "cycle_id": 4,
            "cycle_started_at": 70.0,
            "updated_at": 70.5,
            "cycle_state": "completed",
            "first_cycle_failed": False,
            "completed_cycle": {
                "generation": {"pid": 702, "start_token": "new-birth"},
                "runtime_version": __version__,
                "cycle_id": 4,
                "started_at": 70.0,
                "completed_at": 70.5,
            },
        }, None

    monkeypatch.setattr(supervisor_status_io, "read_status", read_status)
    assert source_start.ensure_supervisor(tmp_path, plan=plan, pending_on_timeout=True) == {
        "status": "ready", "pid": 702,
    }
    assert 70.5 <= clock[0] < 84.0
    # 700+ ticks must not trigger per-tick read_prepared scans (initial + final acceptance only).
    assert len(prepared_scans) <= 3


def test_ensure_supervisor_grants_settle_grace_when_peer_candidate_wins_lock_before_status_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When an earlier same-version peer candidate (holder_pid != candidate_pid)
    acquires the singleton lock late in the 60s window while status.json still
    shows the retiring predecessor, ensure_supervisor must verify the lock holder
    via read_prepared(holder_pid) and grant the one-time 30s settle grace."""
    from agent_dispatch import __version__, companion, config, single_instance, source_start
    from agent_dispatch import supervisor_source, supervisor_status_io

    plan = _configured_plan(monkeypatch, tmp_path)
    settings: dict[str, Any] = {"fixture": "settings"}
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)

    prepared_scans: list[tuple[float, int | None]] = []

    def peer_read_prepared(
        _root: Path, *_a: Any, pid: int | None = None, **_k: Any,
    ) -> dict[str, Any] | None:
        prepared_scans.append((clock[0], pid))
        if pid is None:
            # Simulates ensure_supervisor's own candidate sorting ahead of the peer.
            return {
                "generation": {"pid": 3596, "start_token": "cand-birth"},
                "settings": settings,
            } if clock[0] >= 1.0 else None
        if pid == 10920:
            return {
                "generation": {"pid": 10920, "start_token": "peer-birth"},
                "settings": settings,
            }
        if pid == 3596 and clock[0] >= 1.0:
            return {
                "generation": {"pid": 3596, "start_token": "cand-birth"},
                "settings": settings,
            }
        return None

    monkeypatch.setattr(supervisor_source, "read_prepared", peer_read_prepared)
    monkeypatch.setattr(
        supervisor_source, "spawn_candidate",
        lambda *_a, **_k: SimpleNamespace(pid=3596, poll=lambda: None),
    )
    clock = [0.0]
    monkeypatch.setattr(
        single_instance, "read_holder_pid",
        lambda _lock: 10920 if clock[0] >= 51.0 else 700,
    )
    monkeypatch.setattr(
        companion, "process_start_token",
        lambda pid: {700: "old-birth", 10920: "peer-birth", 3596: "cand-birth"}.get(pid),
    )
    monkeypatch.setattr(
        source_start, "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda duration: clock.__setitem__(0, round(clock[0] + duration, 6)),
        ),
    )

    def read_status(_path: Path) -> tuple[dict[str, Any], None]:
        # status.json stays on predecessor 0.29.27-dev1 past the 60s window until peer converges.
        if clock[0] < 78.0:
            return {
                "generation": {"pid": 700, "start_token": "old-birth"},
                "runtime_version": "0.29.27-dev1",
                "cycle_state": "completed",
            }, None
        return {
            "generation": {"pid": 10920, "start_token": "peer-birth"},
            "runtime_version": __version__,
            "cycle_id": 5,
            "cycle_started_at": 75.0,
            "updated_at": 78.0,
            "cycle_state": "completed",
            "first_cycle_failed": False,
            "completed_cycle": {
                "generation": {"pid": 10920, "start_token": "peer-birth"},
                "runtime_version": __version__,
                "cycle_id": 5,
                "started_at": 75.0,
                "completed_at": 78.0,
            },
        }, None

    monkeypatch.setattr(supervisor_status_io, "read_status", read_status)
    assert source_start.ensure_supervisor(tmp_path, plan=plan, pending_on_timeout=True) == {
        "status": "ready", "pid": 10920,
    }
    assert 78.0 <= clock[0] < 81.5
    # Must not poll read_prepared on every 100ms tick (once per holder + initial/spawn/ready).
    assert len(prepared_scans) <= 6


@pytest.mark.parametrize("stale_status", ["predecessor", "absent"])
def test_ensure_supervisor_fails_closed_when_peer_candidate_stalls_before_status_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale_status: str,
) -> None:
    """A verified peer candidate that holds the lock without ever updating status.json
    gets only the one-time bounded 60s settle grace and then fails closed."""
    from agent_dispatch import companion, config, single_instance, source_start
    from agent_dispatch import supervisor_source, supervisor_status_io

    plan = _configured_plan(monkeypatch, tmp_path)
    settings: dict[str, Any] = {"fixture": "settings"}
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)
    monkeypatch.setattr(
        supervisor_source, "read_prepared",
        lambda _root, *_a, pid=None, **_k: (
            {"generation": {"pid": 10920, "start_token": "peer-birth"}, "settings": settings}
            if pid in {None, 10920} else None
        ),
    )
    clock = [0.0]
    monkeypatch.setattr(
        single_instance, "read_holder_pid",
        lambda _lock: 10920 if clock[0] >= 51.0 else 700,
    )
    monkeypatch.setattr(
        companion, "process_start_token",
        lambda pid: "peer-birth" if pid == 10920 else "old-birth",
    )
    monkeypatch.setattr(
        source_start, "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda duration: clock.__setitem__(0, round(clock[0] + duration, 6)),
        ),
    )
    monkeypatch.setattr(
        supervisor_status_io, "read_status",
        lambda _path: (
            (None, None) if stale_status == "absent" else (
                {
                    "generation": {"pid": 700, "start_token": "old-birth"},
                    "runtime_version": "0.29.27-dev1",
                    "cycle_state": "completed",
                },
                None,
            )
        ),
    )
    with pytest.raises(RuntimeError, match="native application readiness remains unconfirmed"):
        source_start.ensure_supervisor(tmp_path, plan=plan, pending_on_timeout=True)
    assert clock[0] == pytest.approx(111.0)


def test_ensure_supervisor_denies_pre_status_settle_grace_for_mismatched_prepared_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lock holder whose prepared record does not match the requested profile
    must not receive pre-status settle grace and fails closed at the 60s deadline."""
    import hashlib
    from agent_dispatch import companion, config, single_instance, source_start
    from agent_dispatch import supervisor_source, supervisor_status_io
    from agent_dispatch.supervisor_profile import MasterProfile

    base_plan = _configured_plan(monkeypatch, tmp_path)
    profile = tmp_path / "custom-supervisor.env"
    profile_bytes = b"AGENT_DISPATCH_SUPERVISE_MODE=serve\n"
    profile.write_bytes(profile_bytes)
    profile_gen = hashlib.sha256(profile_bytes).hexdigest()
    plan = source_start.SupervisorStartupPlan(
        base_plan.root, base_plan.args, base_plan.machine, base_plan.env,
        base_plan.scope, base_plan.argv, profile, profile_gen, {},
    )
    settings: dict[str, Any] = {"fixture": "settings"}
    new_binding = MasterProfile(
        profile, profile_gen, list(plan.argv), source_primary=True, profile_values={},
    ).preparation()
    wrong_binding = {**new_binding, "generation": "0" * 64}

    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)
    monkeypatch.setattr(
        supervisor_source, "read_prepared",
        lambda _root, *_a, pid=None, **_k: (
            {
                "generation": {"pid": 10920, "start_token": "peer-birth"},
                "settings": settings,
                "profile_binding": wrong_binding,
            }
            if pid == 10920 else None
        ),
    )
    monkeypatch.setattr(
        supervisor_source, "spawn_candidate",
        lambda *_a, **_k: SimpleNamespace(pid=3596, poll=lambda: None),
    )
    clock = [0.0]
    monkeypatch.setattr(
        single_instance, "read_holder_pid",
        lambda _lock: 10920 if clock[0] >= 51.0 else 700,
    )
    monkeypatch.setattr(
        companion, "process_start_token",
        lambda pid: "peer-birth" if pid == 10920 else "old-birth",
    )
    monkeypatch.setattr(
        source_start, "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda duration: clock.__setitem__(0, round(clock[0] + duration, 6)),
        ),
    )
    monkeypatch.setattr(
        supervisor_status_io, "read_status",
        lambda _path: (
            {
                "generation": {"pid": 700, "start_token": "old-birth"},
                "runtime_version": "0.29.27-dev1",
                "cycle_state": "completed",
            },
            None,
        ),
    )
    with pytest.raises(RuntimeError, match="native application readiness remains unconfirmed"):
        source_start.ensure_supervisor(tmp_path, plan=plan, pending_on_timeout=True)
    assert clock[0] == pytest.approx(60.0)


def test_ensure_supervisor_rate_limits_identity_probes_when_status_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When status.json is missing while a lock holder runs, process_start_token()
    must be rate-limited instead of running on every 100ms tick (which spawns ps on
    macOS), while still performing fresh verification once ready status appears."""
    from agent_dispatch import (
        __version__,
        companion,
        config,
        single_instance,
        source_start,
        supervisor_source,
        supervisor_status_io,
    )

    plan = _configured_plan(monkeypatch, tmp_path)
    settings: dict[str, Any] = {"fixture": "settings"}
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)
    monkeypatch.setattr(single_instance, "read_holder_pid", lambda _: 700)
    monkeypatch.setattr(supervisor_source, "read_prepared", lambda *_a, **_k: None)

    token_calls: list[tuple[float, int]] = []

    def counting_start_token(pid: int) -> str:
        token_calls.append((clock[0], pid))
        return "birth-700"

    monkeypatch.setattr(companion, "process_start_token", counting_start_token)
    clock = [0.0]
    monkeypatch.setattr(
        source_start, "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda duration: clock.__setitem__(0, round(clock[0] + duration, 6)),
        ),
    )
    monkeypatch.setattr(supervisor_status_io, "read_status", lambda _path: (None, None))
    with pytest.raises(RuntimeError, match="native application readiness remains unconfirmed"):
        source_start.ensure_supervisor(tmp_path, plan=plan, pending_on_timeout=True)
    # 600 ticks at 0.1s must not invoke process_start_token per tick (5s rate limit <= 14).
    assert len(token_calls) <= 15

    # Now verify fresh identity probing once status appears for a matching holder.
    token_calls.clear()
    clock[0] = 0.0
    monkeypatch.setattr(single_instance, "read_holder_pid", lambda _: 701)
    monkeypatch.setattr(
        supervisor_source, "read_prepared",
        lambda _root, *_a, pid=None, **_k: (
            {"generation": {"pid": 701, "start_token": "birth-701"}, "settings": settings}
            if pid in {None, 701} else None
        ),
    )
    def counting_start_token_701(pid: int) -> str:
        token_calls.append((clock[0], pid))
        return "birth-701"

    monkeypatch.setattr(companion, "process_start_token", counting_start_token_701)

    def appearing_status(_path: Path) -> tuple[dict[str, Any] | None, None]:
        if clock[0] < 20.0:
            return None, None
        return {
            "generation": {"pid": 701, "start_token": "birth-701"},
            "runtime_version": __version__,
            "cycle_id": 1,
            "cycle_started_at": 19.0,
            "updated_at": 20.0,
            "cycle_state": "completed",
            "first_cycle_failed": False,
            "completed_cycle": {
                "generation": {"pid": 701, "start_token": "birth-701"},
                "runtime_version": __version__,
                "cycle_id": 1,
                "started_at": 19.0,
                "completed_at": 20.0,
            },
        }, None

    monkeypatch.setattr(supervisor_status_io, "read_status", appearing_status)
    assert source_start.ensure_supervisor(tmp_path, plan=plan, pending_on_timeout=True) == {
        "status": "ready", "pid": 701,
    }
    # 1 initial pre-status probe + 1 fresh verification on the tick status appears.
    assert len(token_calls) == 2
    assert token_calls[-1] == (20.0, 701)


def test_ensure_supervisor_retries_status_owner_grace_after_failed_pre_status_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If pre-status read_prepared(holder_pid) temporarily returns None at t=51s,
    ensure_supervisor must still evaluate status-based settle grace when matching
    owner status appears at t=54s without scanning read_prepared on every tick."""
    from agent_dispatch import (
        __version__,
        companion,
        config,
        single_instance,
        source_start,
        supervisor_source,
        supervisor_status_io,
    )

    plan = _configured_plan(monkeypatch, tmp_path)
    settings: dict[str, Any] = {"fixture": "settings"}
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)
    prepared_scans: list[tuple[float, int | None]] = []

    def transient_read_prepared(
        _root: Path, *_a: Any, pid: int | None = None, **_k: Any,
    ) -> dict[str, Any] | None:
        prepared_scans.append((clock[0], pid))
        if pid == 10920:
            if clock[0] < 54.0:
                return None
            return {
                "generation": {"pid": 10920, "start_token": "peer-birth"},
                "settings": settings,
            }
        return {
            "generation": {"pid": 3596, "start_token": "cand-birth"},
            "settings": settings,
        } if clock[0] >= 1.0 else None

    monkeypatch.setattr(supervisor_source, "read_prepared", transient_read_prepared)
    monkeypatch.setattr(
        supervisor_source, "spawn_candidate",
        lambda *_a, **_k: SimpleNamespace(pid=3596, poll=lambda: None),
    )
    clock = [0.0]
    monkeypatch.setattr(
        single_instance, "read_holder_pid",
        lambda _lock: 10920 if clock[0] >= 51.0 else 700,
    )
    monkeypatch.setattr(
        companion, "process_start_token",
        lambda pid: {700: "old-birth", 10920: "peer-birth", 3596: "cand-birth"}.get(pid),
    )
    monkeypatch.setattr(
        source_start, "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda duration: clock.__setitem__(0, round(clock[0] + duration, 6)),
        ),
    )

    def read_status(_path: Path) -> tuple[dict[str, Any], None]:
        if clock[0] < 54.0:
            return {
                "generation": {"pid": 700, "start_token": "old-birth"},
                "runtime_version": "0.29.27-dev1",
                "cycle_state": "completed",
            }, None
        if clock[0] < 70.5:
            return {
                "generation": {"pid": 10920, "start_token": "peer-birth"},
                "runtime_version": __version__,
                "cycle_id": 2,
                "cycle_started_at": 58.0,
                "updated_at": None,
                "cycle_state": "running",
                "first_cycle_failed": True,
            }, None
        return {
            "generation": {"pid": 10920, "start_token": "peer-birth"},
            "runtime_version": __version__,
            "cycle_id": 4,
            "cycle_started_at": 70.0,
            "updated_at": 70.5,
            "cycle_state": "completed",
            "first_cycle_failed": False,
            "completed_cycle": {
                "generation": {"pid": 10920, "start_token": "peer-birth"},
                "runtime_version": __version__,
                "cycle_id": 4,
                "started_at": 70.0,
                "completed_at": 70.5,
            },
        }, None

    monkeypatch.setattr(supervisor_status_io, "read_status", read_status)
    assert source_start.ensure_supervisor(tmp_path, plan=plan, pending_on_timeout=True) == {
        "status": "ready", "pid": 10920,
    }
    assert 70.5 <= clock[0] < 84.0
    assert len(prepared_scans) <= 8


def test_ensure_supervisor_grants_settle_grace_across_transient_status_read_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a verified incoming candidate acquires the lock at t=51s while
    status-read-unavailable errors span t=51s..61s, ensure_supervisor must still
    grant settle grace before retrying I/O and succeed when status recovers."""
    from agent_dispatch import (
        __version__,
        companion,
        config,
        single_instance,
        source_start,
        supervisor_source,
        supervisor_status_io,
    )

    plan = _configured_plan(monkeypatch, tmp_path)
    settings: dict[str, Any] = {"fixture": "settings"}
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)
    monkeypatch.setattr(
        supervisor_source, "read_prepared",
        lambda _root, *_a, pid=None, **_k: (
            {"generation": {"pid": 10920, "start_token": "peer-birth"}, "settings": settings}
            if pid in {None, 10920} else None
        ),
    )
    clock = [0.0]
    monkeypatch.setattr(
        single_instance, "read_holder_pid",
        lambda _lock: 10920 if clock[0] >= 51.0 else 700,
    )
    monkeypatch.setattr(
        companion, "process_start_token",
        lambda pid: "peer-birth" if pid == 10920 else "old-birth",
    )
    monkeypatch.setattr(
        source_start, "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda duration: clock.__setitem__(0, round(clock[0] + duration, 6)),
        ),
    )

    def read_status(_path: Path) -> tuple[dict[str, Any] | None, str | None]:
        if clock[0] < 51.0:
            return {
                "generation": {"pid": 700, "start_token": "old-birth"},
                "runtime_version": "0.29.27-dev1",
                "cycle_state": "completed",
            }, None
        if clock[0] < 61.5:
            return None, "status-read-unavailable"
        return {
            "generation": {"pid": 10920, "start_token": "peer-birth"},
            "runtime_version": __version__,
            "cycle_id": 1,
            "cycle_started_at": 60.0,
            "updated_at": 61.5,
            "cycle_state": "completed",
            "first_cycle_failed": False,
            "completed_cycle": {
                "generation": {"pid": 10920, "start_token": "peer-birth"},
                "runtime_version": __version__,
                "cycle_id": 1,
                "started_at": 60.0,
                "completed_at": 61.5,
            },
        }, None

    monkeypatch.setattr(supervisor_status_io, "read_status", read_status)
    assert source_start.ensure_supervisor(tmp_path, plan=plan, pending_on_timeout=True) == {
        "status": "ready", "pid": 10920,
    }
    assert 61.5 <= clock[0] < 81.0


def test_ensure_supervisor_grants_settle_grace_when_same_version_status_has_reused_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a same-version restart reuses the PID recorded in stale status.json with
    a new start_token, OwnerSettleTracker must fall through to prepared-owner
    verification (reusing the identity probe) and grant the 30s settle grace."""
    from agent_dispatch import (
        __version__,
        companion,
        config,
        single_instance,
        source_start,
        supervisor_source,
        supervisor_status_io,
    )

    plan = _configured_plan(monkeypatch, tmp_path)
    settings: dict[str, Any] = {"fixture": "settings"}
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)
    monkeypatch.setattr(
        supervisor_source, "read_prepared",
        lambda _root, *_a, pid=None, **_k: (
            {"generation": {"pid": 701, "start_token": "reused-new-birth"}, "settings": settings}
            if pid in {None, 701} else None
        ),
    )
    clock = [0.0]
    monkeypatch.setattr(
        single_instance, "read_holder_pid",
        lambda _lock: 701 if clock[0] >= 51.0 else 700,
    )
    token_calls_at_handoff: list[float] = []

    def start_token(pid: int) -> str:
        if pid == 701:
            if clock[0] == 51.0:
                token_calls_at_handoff.append(clock[0])
            return "reused-new-birth"
        return "old-birth"

    monkeypatch.setattr(companion, "process_start_token", start_token)
    monkeypatch.setattr(
        source_start, "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda duration: clock.__setitem__(0, round(clock[0] + duration, 6)),
        ),
    )

    def read_status(_path: Path) -> tuple[dict[str, Any], None]:
        if clock[0] < 72.0:
            return {
                "generation": {"pid": 701, "start_token": "stale-old-birth"},
                "runtime_version": __version__,
                "cycle_state": "completed",
            }, None
        return {
            "generation": {"pid": 701, "start_token": "reused-new-birth"},
            "runtime_version": __version__,
            "cycle_id": 2,
            "cycle_started_at": 70.0,
            "updated_at": 72.0,
            "cycle_state": "completed",
            "first_cycle_failed": False,
            "completed_cycle": {
                "generation": {"pid": 701, "start_token": "reused-new-birth"},
                "runtime_version": __version__,
                "cycle_id": 2,
                "started_at": 70.0,
                "completed_at": 72.0,
            },
        }, None

    monkeypatch.setattr(supervisor_status_io, "read_status", read_status)
    assert source_start.ensure_supervisor(tmp_path, plan=plan, pending_on_timeout=True) == {
        "status": "ready", "pid": 701,
    }
    assert 72.0 <= clock[0] < 81.0
    # Reused the identity probe on the handoff tick instead of calling it twice.
    assert len(token_calls_at_handoff) == 1


def test_ensure_supervisor_converges_within_60s_settle_grace_after_late_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late-acquiring owner under heavy CPU contention that spends ~47s across
    5 exponential-backoff discovery retries before cycle 6 succeeds converges within
    the one-time 60s settle grace instead of aborting at the old 30s boundary."""
    from agent_dispatch import (
        __version__,
        companion,
        config,
        single_instance,
        source_start,
        supervisor_source,
        supervisor_status_io,
    )

    plan = _configured_plan(monkeypatch, tmp_path)
    settings: dict[str, Any] = {"fixture": "settings"}
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)
    monkeypatch.setattr(
        supervisor_source, "read_prepared",
        lambda _root, *_a, pid=None, **_k: (
            {"generation": {"pid": 10920, "start_token": "peer-birth"}, "settings": settings}
            if pid in {None, 10920} else None
        ),
    )
    clock = [0.0]
    monkeypatch.setattr(
        single_instance, "read_holder_pid",
        lambda _lock: 10920 if clock[0] >= 51.0 else 700,
    )
    monkeypatch.setattr(
        companion, "process_start_token",
        lambda pid: "peer-birth" if pid == 10920 else "old-birth",
    )
    monkeypatch.setattr(
        source_start, "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda duration: clock.__setitem__(0, round(clock[0] + duration, 6)),
        ),
    )

    def read_status(_path: Path) -> tuple[dict[str, Any], None]:
        if clock[0] < 51.0:
            return {
                "generation": {"pid": 700, "start_token": "old-birth"},
                "runtime_version": "0.29.27-dev1",
                "cycle_state": "completed",
            }, None
        if clock[0] < 98.2:
            return {
                "generation": {"pid": 10920, "start_token": "peer-birth"},
                "runtime_version": __version__,
                "cycle_id": 5,
                "cycle_started_at": 80.0,
                "updated_at": None,
                "cycle_state": "running",
                "first_cycle_failed": True,
            }, None
        return {
            "generation": {"pid": 10920, "start_token": "peer-birth"},
            "runtime_version": __version__,
            "cycle_id": 6,
            "cycle_started_at": 97.5,
            "updated_at": 98.2,
            "cycle_state": "completed",
            "first_cycle_failed": False,
            "completed_cycle": {
                "generation": {"pid": 10920, "start_token": "peer-birth"},
                "runtime_version": __version__,
                "cycle_id": 6,
                "started_at": 97.5,
                "completed_at": 98.2,
            },
        }, None

    monkeypatch.setattr(supervisor_status_io, "read_status", read_status)
    assert source_start.ensure_supervisor(tmp_path, plan=plan, pending_on_timeout=True) == {
        "status": "ready", "pid": 10920,
    }
    assert 98.2 <= clock[0] < 111.0


def test_ensure_supervisor_extends_deadline_for_withdrawing_predecessor_and_converges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a confirmed live predecessor publishes handoff_phase='withdrawing'
    and holds the lock for 83.8s draining delayed discovery futures + parallel
    shutdown before releasing to an incoming owner that converges 47.6s later
    (t=131.4s), ensure_supervisor() waits within the 150s withdrawing ceiling
    and succeeds without per-tick identity probe spam."""
    from agent_dispatch import (
        __version__,
        companion,
        config,
        single_instance,
        source_start,
        supervisor_source,
        supervisor_status_io,
    )

    plan = _configured_plan(monkeypatch, tmp_path)
    settings: dict[str, Any] = {"fixture": "settings"}
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)
    monkeypatch.setattr(
        supervisor_source, "read_prepared",
        lambda _root, *_a, pid=None, **_k: (
            {"generation": {"pid": 10028, "start_token": "new-birth"}, "settings": settings}
            if pid in {None, 10028} else None
        ),
    )
    clock = [0.0]
    monkeypatch.setattr(
        single_instance, "read_holder_pid",
        lambda _lock: 10028 if clock[0] >= 83.8 else 34116,
    )
    predecessor_probes: list[float] = []

    def start_token(pid: int) -> str:
        if pid == 34116:
            predecessor_probes.append(clock[0])
            return "old-birth"
        return "new-birth"

    monkeypatch.setattr(companion, "process_start_token", start_token)
    monkeypatch.setattr(
        source_start, "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda duration: clock.__setitem__(0, round(clock[0] + duration, 6)),
        ),
    )

    def read_status(_path: Path) -> tuple[dict[str, Any], None]:
        if clock[0] < 83.8:
            return {
                "generation": {"pid": 34116, "start_token": "old-birth"},
                "runtime_version": "0.29.31-dev1",
                "cycle_state": "completed",
                "handoff_phase": "withdrawing",
            }, None
        if clock[0] < 131.4:
            return {
                "generation": {"pid": 10028, "start_token": "new-birth"},
                "runtime_version": __version__,
                "cycle_id": 5,
                "cycle_started_at": 118.0,
                "updated_at": None,
                "cycle_state": "running",
                "first_cycle_failed": True,
            }, None
        return {
            "generation": {"pid": 10028, "start_token": "new-birth"},
            "runtime_version": __version__,
            "cycle_id": 6,
            "cycle_started_at": 130.5,
            "updated_at": 131.4,
            "cycle_state": "completed",
            "first_cycle_failed": False,
            "completed_cycle": {
                "generation": {"pid": 10028, "start_token": "new-birth"},
                "runtime_version": __version__,
                "cycle_id": 6,
                "started_at": 130.5,
                "completed_at": 131.4,
            },
        }, None

    monkeypatch.setattr(supervisor_status_io, "read_status", read_status)
    assert source_start.ensure_supervisor(tmp_path, plan=plan, pending_on_timeout=True) == {
        "status": "ready", "pid": 10028,
    }
    assert 131.4 <= clock[0] < 150.0
    # Cached per-(pid, start_token) check: no per-100ms-tick probe storm.
    assert len(predecessor_probes) <= 20


def test_ensure_supervisor_fails_closed_at_150s_when_withdrawing_predecessor_stalls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Withdrawing-predecessor grace is strictly bounded at 150s and fails closed
    with handoff_phase=withdrawing in diagnostics if the predecessor never releases."""
    from agent_dispatch import (
        companion,
        config,
        single_instance,
        source_start,
        supervisor_source,
        supervisor_status_io,
    )

    plan = _configured_plan(monkeypatch, tmp_path)
    settings: dict[str, Any] = {"fixture": "settings"}
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)
    monkeypatch.setattr(single_instance, "read_holder_pid", lambda _: 34116)
    monkeypatch.setattr(companion, "process_start_token", lambda _: "old-birth")
    monkeypatch.setattr(
        supervisor_source, "read_prepared",
        lambda _root, *_a, **_k: {"generation": {"pid": 10028}, "settings": settings},
    )
    clock = [0.0]
    monkeypatch.setattr(
        source_start, "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda duration: clock.__setitem__(0, round(clock[0] + duration, 6)),
        ),
    )
    monkeypatch.setattr(supervisor_status_io, "read_status", lambda _path: ({
        "generation": {"pid": 34116, "start_token": "old-birth"},
        "runtime_version": "0.29.31-dev1",
        "cycle_state": "completed",
        "handoff_phase": "withdrawing",
    }, None))

    with pytest.raises(RuntimeError, match="native application readiness remains unconfirmed") as exc:
        source_start.ensure_supervisor(tmp_path, plan=plan, pending_on_timeout=True)
    assert clock[0] == pytest.approx(150.0)
    assert "handoff_phase=withdrawing" in str(exc.value)


def test_ensure_supervisor_denies_withdrawing_grace_for_mismatched_holder_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stale or mismatched status claiming handoff_phase='withdrawing' must not
    extend the 60s readiness deadline when the live lock holder's identity differs."""
    from agent_dispatch import (
        companion,
        config,
        single_instance,
        source_start,
        supervisor_source,
        supervisor_status_io,
    )

    plan = _configured_plan(monkeypatch, tmp_path)
    settings: dict[str, Any] = {"fixture": "settings"}
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "control")
    monkeypatch.setattr(single_instance, "is_locked", lambda _: True)
    monkeypatch.setattr(single_instance, "read_holder_pid", lambda _: 34116)
    monkeypatch.setattr(companion, "process_start_token", lambda _: "different-live-birth")
    monkeypatch.setattr(
        supervisor_source, "read_prepared",
        lambda _root, *_a, **_k: {"generation": {"pid": 10028}, "settings": settings},
    )
    clock = [0.0]
    monkeypatch.setattr(
        source_start, "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda duration: clock.__setitem__(0, round(clock[0] + duration, 6)),
        ),
    )
    monkeypatch.setattr(supervisor_status_io, "read_status", lambda _path: ({
        "generation": {"pid": 34116, "start_token": "stale-old-birth"},
        "runtime_version": "0.29.31-dev1",
        "cycle_state": "completed",
        "handoff_phase": "withdrawing",
    }, None))

    with pytest.raises(RuntimeError, match="native application readiness remains unconfirmed"):
        source_start.ensure_supervisor(tmp_path, plan=plan, pending_on_timeout=True)
    assert clock[0] == pytest.approx(60.0)


def test_write_handoff_phase_fences_to_live_owner_and_clears_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """write_handoff_phase() tags and clears handoff_phase only on this process's
    own live generation and refuses to mutate a foreign owner's status record."""
    import json
    import os
    from agent_dispatch import supervisor_status_io

    status_path = tmp_path / "supervisor-status.json"
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(supervisor_status_io, "status_process_start_token", lambda _pid: "own-token")

    # Foreign PID record must remain untouched.
    foreign = {"generation": {"pid": os.getpid() + 1, "start_token": "foreign-token"}, "cycle_state": "completed"}
    status_path.write_text(json.dumps(foreign), encoding="utf-8")
    supervisor_status_io.write_handoff_phase("scope", "withdrawing")
    assert json.loads(status_path.read_text(encoding="utf-8")) == foreign

    # Own live generation is tagged and then cleared cleanly.
    own = {"generation": {"pid": os.getpid(), "start_token": "own-token"}, "cycle_state": "completed"}
    status_path.write_text(json.dumps(own), encoding="utf-8")
    supervisor_status_io.write_handoff_phase("scope", "withdrawing")
    tagged = json.loads(status_path.read_text(encoding="utf-8"))
    assert tagged["handoff_phase"] == "withdrawing"
    supervisor_status_io.write_handoff_phase("scope", None)
    cleared = json.loads(status_path.read_text(encoding="utf-8"))
    assert "handoff_phase" not in cleared


def test_publish_handoff_phase_queues_off_master_loop_without_blocking_on_status_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """publish_handoff_phase() queues through the daemon's tracked status worker
    instead of waiting synchronously on _STATUS_WRITE_LOCK on the master loop."""
    import json
    import os
    from agent_dispatch import supervisor_status_io
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    status_path = tmp_path / "supervisor-status.json"
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(supervisor_status_io, "status_process_start_token", lambda _pid: "own-token")
    status_path.write_text(
        json.dumps({"generation": {"pid": os.getpid(), "start_token": "own-token"}, "cycle_state": "completed"}),
        encoding="utf-8",
    )

    daemon = SupervisorDaemon(SimpleNamespace(), "fixture")
    lock_acquired = Event()
    release_lock = Event()

    def hold_status_lock() -> None:
        with supervisor_status_io.serialized_status_write():
            lock_acquired.set()
            assert release_lock.wait(5.0)

    try:
        with ThreadPoolExecutor(max_workers=1) as holder:
            lock_future = holder.submit(hold_status_lock)
            assert lock_acquired.wait(2.0)

            started = time.monotonic()
            supervisor_status_io.publish_handoff_phase(daemon, "withdrawing")
            elapsed = time.monotonic() - started
            assert elapsed < 0.25
            assert daemon._cycle_status_future is not None
            assert daemon._cycle_status_future in daemon._probe_inflight

            release_lock.set()
            lock_future.result(timeout=2.0)
            daemon._cycle_status_future.result(timeout=2.0)

        written = json.loads(status_path.read_text(encoding="utf-8"))
        assert written["handoff_phase"] == "withdrawing"
    finally:
        release_lock.set()
        daemon.shutdown()


def test_write_runtime_status_preserves_same_generation_handoff_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A same-generation completion write executing after handoff_phase='withdrawing'
    was published must preserve the withdrawal marker instead of erasing it."""
    import json
    import os
    from agent_dispatch import supervisor_status_io

    status_path = tmp_path / "supervisor-status.json"
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(supervisor_status_io, "status_process_start_token", lambda _pid: "own-token")
    status_path.write_text(
        json.dumps({
            "generation": {"pid": os.getpid(), "start_token": "own-token"},
            "cycle_id": 4,
            "cycle_started_at": 10.0,
            "cycle_state": "running",
            "handoff_phase": "withdrawing",
        }),
        encoding="utf-8",
    )

    summary = SimpleNamespace(completed_at=12.0, progress={"phase": "complete"}, running=[], backing_off=[], dead=[])
    supervisor_status_io.write_runtime_status("scope", summary, cycle_id=4, started_at=10.0)
    written = json.loads(status_path.read_text(encoding="utf-8"))
    assert written["cycle_state"] == "completed"
    assert written["handoff_phase"] == "withdrawing"


def test_write_cycle_start_clears_inherited_handoff_phase_on_new_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a successor starts cycle 1, write_cycle_start() clears the retiring
    predecessor's handoff_phase='withdrawing' so a stalled/failing successor
    does not inherit 150s withdrawing-predecessor grace."""
    import json
    from agent_dispatch import __version__, supervisor_status_io

    status_path = tmp_path / "supervisor-status.json"
    status_path.write_text(
        json.dumps({
            "generation": {"pid": 34116, "start_token": "old-birth"},
            "runtime_version": "0.29.31-dev1",
            "cycle_id": 536,
            "cycle_started_at": 10.0,
            "updated_at": 12.0,
            "cycle_state": "completed",
            "handoff_phase": "withdrawing",
        }),
        encoding="utf-8",
    )

    supervisor_status_io.write_cycle_start(
        status_path, 1, 20.0,
        runtime_version=__version__,
        pid=10028,
        start_token="new-birth",
    )
    written = json.loads(status_path.read_text(encoding="utf-8"))
    assert written["generation"] == {"pid": 10028, "start_token": "new-birth"}
    assert "handoff_phase" not in written
    tracker = supervisor_status_io.OwnerSettleTracker(pre_status_probe_interval_s=5.0)
    assert not tracker.observe_withdrawing_predecessor(
        holder_pid=10028, status=written, get_start_token=lambda _pid: "new-birth",
    )


def test_advance_handoff_publishes_withdrawing_before_slow_successful_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no initially pending tracked futures, advance_handoff() must queue
    handoff_phase='withdrawing' before potentially blocking daemon.shutdown()
    so concurrent ensure_supervisor() sees the marker during slow companion
    teardown, and must retain the status worker pool in drain accounting."""
    import json
    import os
    from agent_dispatch import (
        supervisor_daemon,
        supervisor_retirement,
        supervisor_source,
        supervisor_status_io,
    )
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    version = "1.2.3+source." + "a" * 40 + "." + "b" * 16 + ".profile." + "c" * 16
    (tmp_path / "current-version").write_text(version, encoding="utf-8")

    status_path = tmp_path / "supervisor-status.json"
    pid = os.getpid()
    status_path.write_text(
        json.dumps({
            "generation": {"pid": pid, "start_token": "live-birth"},
            "runtime_version": "0.29.31-dev1",
            "cycle_state": "completed",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(
        supervisor_status_io, "status_process_start_token", lambda _pid: "live-birth",
    )

    class _Lock:
        def __init__(self) -> None:
            self.released = False

        def acquire(self) -> bool:
            return True

        def release(self) -> None:
            self.released = True

    lock = _Lock()
    daemon = SupervisorDaemon(
        SimpleNamespace(),
        "host",
        lock=lock,
        poll_interval=30.0,
        clock=lambda: 100.0,
        self_update_enabled=True,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_stale_target=lambda *_a: tmp_path / "incoming-python",
        self_update_running_version="0.29.31-dev1",
    )
    monkeypatch.setattr(daemon, "_recheck_governance", lambda _stage: None)
    monkeypatch.setattr(supervisor_source, "is_profiled_application", lambda *_a: True)
    monkeypatch.setattr(
        supervisor_source, "read_prepared", lambda *_a, **_k: {"instance_id": "e" * 32},
    )

    assert supervisor_retirement._tracked_work(daemon) == set()

    observed_during_shutdown: dict[str, Any] = {}
    captured_status_pool: list[Any] = []

    def slow_stop_all_units(*_args: Any, **_kwargs: Any) -> None:
        state = daemon._source_handoff
        assert state is not None
        status_pool = daemon._cycle_status_executor
        assert status_pool is not None
        assert status_pool in state["pools"]
        captured_status_pool.append(status_pool)
        assert daemon._cycle_status_future is not None
        assert daemon._cycle_status_future in daemon._probe_inflight
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            data = json.loads(status_path.read_text(encoding="utf-8"))
            if data.get("handoff_phase") == "withdrawing":
                observed_during_shutdown["status"] = data
                break
            time.sleep(0.01)

    monkeypatch.setattr(supervisor_daemon, "stop_all_units", slow_stop_all_units)

    assert (
        supervisor_source.advance_handoff(
            daemon, tmp_path, version, tmp_path / "incoming-python",
        )
        is True
    )
    assert lock.released is True
    assert "status" in observed_during_shutdown
    tracker = supervisor_status_io.OwnerSettleTracker(pre_status_probe_interval_s=5.0)
    assert tracker.observe_withdrawing_predecessor(
        holder_pid=pid,
        status=observed_during_shutdown["status"],
        get_start_token=lambda _pid: "live-birth",
    ) is True
    assert all(future.done() for future in supervisor_retirement._tracked_work(daemon))
    assert len(captured_status_pool) == 1
    for worker in tuple(getattr(captured_status_pool[0], "_threads", ())):
        assert not worker.is_alive()


def test_non_profiled_self_update_publishes_withdrawing_before_slow_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Published new-footprint versions (e.g. '0.29.32-dev1@ce92b51efa') take
    SupervisorDaemon._maybe_self_update()'s non-profiled branch rather than
    advance_handoff(); they must still publish handoff_phase='withdrawing'
    before self.shutdown() so concurrent ensure_supervisor() grants the 150s
    withdrawing-predecessor grace window."""
    import json
    import os
    from agent_dispatch import (
        supervisor_daemon,
        supervisor_retirement,
        supervisor_source,
        supervisor_status_io,
    )
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    version = "0.29.32-dev1@ce92b51efa"
    (tmp_path / "current-version").write_text(version, encoding="utf-8")
    target = tmp_path / "versions" / version / ".venv" / "Scripts" / "python.exe"
    assert supervisor_source.is_profiled_application(tmp_path, version, target) is False

    status_path = tmp_path / "supervisor-status.json"
    pid = os.getpid()
    status_path.write_text(
        json.dumps({
            "generation": {"pid": pid, "start_token": "live-birth"},
            "runtime_version": "0.29.32-dev1@8595b89ec9",
            "cycle_state": "completed",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(
        supervisor_status_io, "status_process_start_token", lambda _pid: "live-birth",
    )

    class _Lock:
        def __init__(self) -> None:
            self.released = False

        def acquire(self) -> bool:
            return True

        def release(self) -> None:
            self.released = True

    spawned: list[tuple[Any, list[str]]] = []
    lock = _Lock()
    daemon = SupervisorDaemon(
        SimpleNamespace(),
        "host",
        lock=lock,
        poll_interval=30.0,
        clock=lambda: 100.0,
        self_update_enabled=True,
        self_update_poll_interval=0.0,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_running_version="0.29.32-dev1@8595b89ec9",
        self_update_stale_target=lambda *_a: target,
        self_update_spawn=lambda exe, argv: spawned.append((exe, argv)),
    )
    monkeypatch.setattr(daemon, "_recheck_governance", lambda _stage: None)
    monkeypatch.setattr(supervisor_daemon, "native_restart_unit", lambda: None)

    observed_during_shutdown: dict[str, Any] = {}

    def slow_stop_all_units(*_args: Any, **_kwargs: Any) -> None:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            data, error = supervisor_status_io.read_status(status_path)
            if error is None and isinstance(data, dict) and data.get("handoff_phase") == "withdrawing":
                observed_during_shutdown["status"] = data
                break
            time.sleep(0.01)

    monkeypatch.setattr(supervisor_daemon, "stop_all_units", slow_stop_all_units)

    assert daemon._maybe_self_update() is True
    assert lock.released is True
    assert len(spawned) == 1
    assert "status" in observed_during_shutdown
    tracker = supervisor_status_io.OwnerSettleTracker(pre_status_probe_interval_s=5.0)
    assert tracker.observe_withdrawing_predecessor(
        holder_pid=pid,
        status=observed_during_shutdown["status"],
        get_start_token=lambda _pid: "live-birth",
    ) is True
    assert all(future.done() for future in supervisor_retirement._tracked_work(daemon))


def test_non_profiled_self_update_clears_withdrawing_on_spawn_failure_reclaim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When non-profiled self-update spawn fails and the incumbent reclaims the
    singleton lock, handoff_phase='withdrawing' must be cleared from status.json."""
    import json
    import os
    from agent_dispatch import supervisor_daemon, supervisor_status_io
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    version = "0.29.32-dev1@ce92b51efa"
    (tmp_path / "current-version").write_text(version, encoding="utf-8")
    target = tmp_path / "versions" / version / ".venv" / "Scripts" / "python.exe"

    status_path = tmp_path / "supervisor-status.json"
    pid = os.getpid()
    status_path.write_text(
        json.dumps({
            "generation": {"pid": pid, "start_token": "live-birth"},
            "runtime_version": "0.29.32-dev1@8595b89ec9",
            "cycle_state": "completed",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(
        supervisor_status_io, "status_process_start_token", lambda _pid: "live-birth",
    )

    class _Lock:
        def __init__(self) -> None:
            self.reclaimed = 0

        def acquire(self) -> bool:
            self.reclaimed += 1
            return True

        def release(self) -> None:
            pass

    def fail_spawn(_exe: Any, _argv: list[str]) -> None:
        raise RuntimeError("spawn failed")

    lock = _Lock()
    daemon = SupervisorDaemon(
        SimpleNamespace(),
        "host",
        lock=lock,
        poll_interval=30.0,
        clock=lambda: 100.0,
        self_update_enabled=True,
        self_update_poll_interval=0.0,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_running_version="0.29.32-dev1@8595b89ec9",
        self_update_stale_target=lambda *_a: target,
        self_update_spawn=fail_spawn,
    )
    monkeypatch.setattr(daemon, "_recheck_governance", lambda _stage: None)
    monkeypatch.setattr(supervisor_daemon, "native_restart_unit", lambda: None)

    try:
        assert daemon._maybe_self_update() is False
        assert lock.reclaimed == 1
        assert daemon._cycle_status_future is not None
        daemon._cycle_status_future.result(timeout=2.0)
        written = json.loads(status_path.read_text(encoding="utf-8"))
        assert "handoff_phase" not in written
    finally:
        daemon.shutdown()


def test_write_handoff_phase_retries_transient_status_read_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient Windows status-read-unavailable error must be retried before
    giving up on tagging handoff_phase='withdrawing'."""
    import json
    import os
    from agent_dispatch import supervisor_status_io

    status_path = tmp_path / "supervisor-status.json"
    status_path.write_text(
        json.dumps({
            "generation": {"pid": os.getpid(), "start_token": "live-birth"},
            "cycle_state": "completed",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(
        supervisor_status_io, "status_process_start_token", lambda _pid: "live-birth",
    )
    real_read = supervisor_status_io.read_status
    calls = [0]

    def flaky_read(path: Path) -> tuple[dict[str, Any] | None, str | None]:
        calls[0] += 1
        if calls[0] == 1:
            return None, "status-read-unavailable"
        return real_read(path)

    monkeypatch.setattr(supervisor_status_io, "read_status", flaky_read)
    supervisor_status_io.write_handoff_phase("scope", "withdrawing")
    assert calls[0] == 2
    assert json.loads(status_path.read_text(encoding="utf-8"))["handoff_phase"] == "withdrawing"


def test_non_profiled_self_update_defers_when_withdrawing_write_stalls_before_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the withdrawing status write stalls after reading the old daemon's
    record and before atomic replacement, _maybe_self_update() must defer and
    retain the singleton lock instead of transferring ownership while the
    writer can still overwrite the successor's status."""
    import json
    import os
    from threading import Event
    from agent_dispatch import supervisor_daemon, supervisor_status_io
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    version = "0.29.32-dev1@ce92b51efa"
    (tmp_path / "current-version").write_text(version, encoding="utf-8")
    target = tmp_path / "versions" / version / ".venv" / "Scripts" / "python.exe"

    status_path = tmp_path / "supervisor-status.json"
    pid = os.getpid()
    status_path.write_text(
        json.dumps({
            "generation": {"pid": pid, "start_token": "live-birth"},
            "runtime_version": "0.29.32-dev1@8595b89ec9",
            "cycle_state": "completed",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(
        supervisor_status_io, "status_process_start_token", lambda _pid: "live-birth",
    )
    monkeypatch.setattr(supervisor_daemon, "_SHUTDOWN_GRACE_SECONDS", 0.05)

    replace_reached = Event()
    release_replace = Event()
    real_atomic_write = supervisor_status_io._atomic_write_text

    def paused_atomic_write(path: Path, text: str, *, pid: int) -> None:
        if not replace_reached.is_set():
            replace_reached.set()
            assert release_replace.wait(5.0)
        real_atomic_write(path, text, pid=pid)

    monkeypatch.setattr(supervisor_status_io, "_atomic_write_text", paused_atomic_write)

    class _Lock:
        def __init__(self) -> None:
            self.released = False

        def acquire(self) -> bool:
            return True

        def release(self) -> None:
            self.released = True

    spawned: list[tuple[Any, list[str]]] = []
    units_stopped = [False]
    lock = _Lock()
    now = [100.0]
    active_target: list[Path | None] = [target]
    daemon = SupervisorDaemon(
        SimpleNamespace(),
        "host",
        lock=lock,
        poll_interval=30.0,
        clock=lambda: now[0],
        self_update_enabled=True,
        self_update_poll_interval=1.0,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_running_version="0.29.32-dev1@8595b89ec9",
        self_update_stale_target=lambda *_a: active_target[0],
        self_update_spawn=lambda exe, argv: spawned.append((exe, argv)),
    )
    monkeypatch.setattr(daemon, "_recheck_governance", lambda _stage: None)
    monkeypatch.setattr(supervisor_daemon, "native_restart_unit", lambda: None)
    monkeypatch.setattr(
        supervisor_daemon, "stop_all_units",
        lambda *_a, **_k: units_stopped.__setitem__(0, True),
    )

    real_queue = daemon.queue_handoff_phase

    def wait_until_replace_paused(
        phase_value: str | None, callback: Any,
    ) -> None:
        real_queue(phase_value, callback)
        if phase_value == "withdrawing" and not release_replace.is_set():
            assert replace_reached.wait(2.0)

    monkeypatch.setattr(daemon, "queue_handoff_phase", wait_until_replace_paused)

    try:
        assert daemon._maybe_self_update() is False
        assert replace_reached.is_set()
        assert not release_replace.is_set()
        assert lock.released is False
        assert units_stopped[0] is False
        assert spawned == []

        # Cancel the update before unblocking the stalled writer: the queued
        # clear must remove the late withdrawing marker so later writes stay clear.
        active_target[0] = None
        release_replace.set()
        first_future = daemon._cycle_status_future
        assert first_future is not None
        first_future.result(timeout=2.0)
        if daemon._cycle_status_future is not None and daemon._cycle_status_future is not first_future:
            daemon._cycle_status_future.result(timeout=2.0)

        after_cancel, err = supervisor_status_io.read_status(status_path)
        assert err is None and after_cancel is not None
        assert "handoff_phase" not in after_cancel

        summary = SimpleNamespace(
            completed_at=102.0, progress={"phase": "complete"},
            running=[], backing_off=[], dead=[],
        )
        supervisor_status_io.write_runtime_status("scope", summary, cycle_id=2, started_at=101.0)
        after_cycle, err = supervisor_status_io.read_status(status_path)
        assert err is None and after_cycle is not None
        assert "handoff_phase" not in after_cycle

        # When a new update later arrives, the daemon hands off cleanly.
        active_target[0] = target
        now[0] = 105.0
        assert daemon._maybe_self_update() is True
        assert lock.released is True
        assert units_stopped[0] is True
        assert len(spawned) == 1
        final_status, err = supervisor_status_io.read_status(status_path)
        assert err is None and final_status is not None
        assert final_status.get("handoff_phase") == "withdrawing"
    finally:
        release_replace.set()
        daemon.shutdown()


@pytest.mark.parametrize("failure_mode", ["read-unavailable", "replace-error"])
@pytest.mark.parametrize("recovery_writer", ["cycle-start", "runtime-status"])
def test_failed_reclaim_clear_carries_intent_into_next_same_generation_status_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
    recovery_writer: str,
) -> None:
    """If clearing handoff_phase='withdrawing' after reclaim fails due to
    exhausted read contention or replace failure, the next successful
    same-generation cycle-start or completion write must drop the stale
    withdrawing marker and then consume the pending clear intent."""
    import json
    import os
    from agent_dispatch import __version__, supervisor_status_io

    status_path = tmp_path / "supervisor-status.json"
    pid = os.getpid()
    status_path.write_text(
        json.dumps({
            "generation": {"pid": pid, "start_token": "live-birth"},
            "runtime_version": __version__,
            "cycle_id": 4,
            "cycle_started_at": 10.0,
            "updated_at": 12.0,
            "cycle_state": "completed",
            "handoff_phase": "withdrawing",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(
        supervisor_status_io, "status_process_start_token", lambda _pid: "live-birth",
    )
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    real_read = supervisor_status_io.read_status
    real_atomic = supervisor_status_io._atomic_write_text

    if failure_mode == "read-unavailable":
        monkeypatch.setattr(
            supervisor_status_io, "read_status",
            lambda _path: (None, "status-read-unavailable"),
        )
        supervisor_status_io.write_handoff_phase("scope", None)
    else:
        def failing_atomic(_path: Path, _text: str, *, pid: int) -> None:
            raise PermissionError("replace blocked")

        monkeypatch.setattr(supervisor_status_io, "_atomic_write_text", failing_atomic)
        with pytest.raises(PermissionError, match="replace blocked"):
            supervisor_status_io.write_handoff_phase("scope", None)

    monkeypatch.setattr(supervisor_status_io, "read_status", real_read)
    monkeypatch.setattr(supervisor_status_io, "_atomic_write_text", real_atomic)

    still_stale, err = supervisor_status_io.read_status(status_path)
    assert err is None and still_stale is not None
    assert still_stale.get("handoff_phase") == "withdrawing"

    if recovery_writer == "cycle-start":
        supervisor_status_io.write_cycle_start(
            status_path, 5, 20.0,
            runtime_version=__version__,
            pid=pid,
            start_token="live-birth",
        )
    else:
        summary = SimpleNamespace(
            completed_at=22.0, progress={"phase": "complete"},
            running=[], backing_off=[], dead=[],
        )
        supervisor_status_io.write_runtime_status("scope", summary, cycle_id=5, started_at=20.0)

    recovered, err = supervisor_status_io.read_status(status_path)
    assert err is None and recovered is not None
    assert "handoff_phase" not in recovered

    # Once consumed, a later legitimate withdrawal marker is preserved normally.
    supervisor_status_io.write_handoff_phase("scope", "withdrawing")
    summary = SimpleNamespace(
        completed_at=25.0, progress={"phase": "complete"},
        running=[], backing_off=[], dead=[],
    )
    supervisor_status_io.write_runtime_status("scope", summary, cycle_id=6, started_at=23.0)
    preserved, err = supervisor_status_io.read_status(status_path)
    assert err is None and preserved is not None
    assert preserved.get("handoff_phase") == "withdrawing"


def test_write_runtime_status_retries_read_contention_and_preserves_prior_snapshot_on_exhaustion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient status-read-unavailable during cycle completion must be retried
    to keep generation intact; if all attempts fail, the prior valid snapshot
    must remain intact so subsequent write_handoff_phase('withdrawing') succeeds."""
    import json
    import os
    from agent_dispatch import supervisor_status_io

    status_path = tmp_path / "supervisor-status.json"
    pid = os.getpid()
    initial = {
        "generation": {"pid": pid, "start_token": "live-birth"},
        "cycle_id": 4,
        "cycle_started_at": 10.0,
        "cycle_state": "running",
    }
    status_path.write_text(json.dumps(initial), encoding="utf-8")
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(
        supervisor_status_io, "status_process_start_token", lambda _pid: "live-birth",
    )
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    real_read = supervisor_status_io.read_status
    summary = SimpleNamespace(
        completed_at=12.0, progress={"phase": "complete"},
        running=[], backing_off=[], dead=[],
    )

    # 1. Exhausted contention leaves prior snapshot intact (never writes generation: None).
    exhausted_calls = [0]

    def always_unavailable(_path: Path) -> tuple[dict[str, Any] | None, str | None]:
        exhausted_calls[0] += 1
        return None, "status-read-unavailable"

    monkeypatch.setattr(supervisor_status_io, "read_status", always_unavailable)
    with pytest.raises(RuntimeError, match="supervisor completion status is unavailable"):
        supervisor_status_io.write_runtime_status("scope", summary, cycle_id=4, started_at=10.0)
    assert exhausted_calls[0] == supervisor_status_io._STATUS_READ_ATTEMPTS

    monkeypatch.setattr(supervisor_status_io, "read_status", real_read)
    intact, err = supervisor_status_io.read_status(status_path)
    assert err is None and intact == initial

    # 2. Transient contention recovers on retry and keeps generation for withdrawing tag.
    transient_calls = [0]

    def flaky_once(path: Path) -> tuple[dict[str, Any] | None, str | None]:
        transient_calls[0] += 1
        if transient_calls[0] == 1:
            return None, "status-read-unavailable"
        return real_read(path)

    monkeypatch.setattr(supervisor_status_io, "read_status", flaky_once)
    supervisor_status_io.write_runtime_status("scope", summary, cycle_id=4, started_at=10.0)
    assert transient_calls[0] == 2

    monkeypatch.setattr(supervisor_status_io, "read_status", real_read)
    completed, err = supervisor_status_io.read_status(status_path)
    assert err is None and completed is not None
    assert completed["cycle_state"] == "completed"
    assert completed["generation"] == {"pid": pid, "start_token": "live-birth"}

    supervisor_status_io.write_handoff_phase("scope", "withdrawing")
    tagged, err = supervisor_status_io.read_status(status_path)
    assert err is None and tagged is not None
    assert tagged.get("handoff_phase") == "withdrawing"


def test_native_restart_preserves_bounded_exit_when_progress_holds_status_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Linux systemd (native_unit is not None), a stalled optional progress
    write holding the status lock must not cause _maybe_self_update() to defer
    repeatedly instead of returning the bounded exit that triggers systemd."""
    import json
    import os
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from agent_dispatch import supervisor_daemon, supervisor_status_io
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    version = "0.29.32-dev1@ce92b51efa"
    (tmp_path / "current-version").write_text(version, encoding="utf-8")
    target = tmp_path / "versions" / version / ".venv" / "bin" / "python"

    status_path = tmp_path / "supervisor-status.json"
    pid = os.getpid()
    status_path.write_text(
        json.dumps({
            "generation": {"pid": pid, "start_token": "live-birth"},
            "runtime_version": "0.29.32-dev1@8595b89ec9",
            "cycle_state": "completed",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(
        supervisor_status_io, "status_process_start_token", lambda _pid: "live-birth",
    )
    monkeypatch.setattr(supervisor_daemon, "_SHUTDOWN_GRACE_SECONDS", 0.05)

    restarted: list[str] = []
    monkeypatch.setattr(
        supervisor_daemon, "native_restart_unit", lambda: "agent-dispatch-supervisor.service",
    )
    monkeypatch.setattr(
        supervisor_daemon, "request_native_restart",
        lambda _daemon, unit: restarted.append(unit),
    )

    class _Lock:
        def __init__(self) -> None:
            self.released = False

        def acquire(self) -> bool:
            return True

        def release(self) -> None:
            self.released = True

    lock = _Lock()
    daemon = SupervisorDaemon(
        SimpleNamespace(),
        "host",
        lock=lock,
        poll_interval=30.0,
        clock=lambda: 100.0,
        self_update_enabled=True,
        self_update_poll_interval=0.0,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_running_version="0.29.32-dev1@8595b89ec9",
        self_update_stale_target=lambda *_a: target,
    )
    monkeypatch.setattr(daemon, "_recheck_governance", lambda _stage: None)

    lock_acquired = Event()
    release_lock = Event()

    def hold_status_lock() -> None:
        with supervisor_status_io.serialized_status_write():
            lock_acquired.set()
            assert release_lock.wait(5.0)

    try:
        from agent_dispatch import supervisor_retirement
        from agent_dispatch.supervisor_registration import SELF_UPDATE_EXIT_CODE

        forced_exit: list[tuple[int, bool]] = []

        def fake_force_exit(code: int) -> None:
            forced_exit.append((code, lock.released))
            release_lock.set()

        monkeypatch.setattr(os, "_exit", fake_force_exit)

        with ThreadPoolExecutor(max_workers=1) as holder:
            lock_future = holder.submit(hold_status_lock)
            assert lock_acquired.wait(2.0)

            started = time.monotonic()
            assert daemon._maybe_self_update() is True
            elapsed = time.monotonic() - started
            assert elapsed < 1.0
            assert restarted == ["agent-dispatch-supervisor.service"]
            # Status writer is still blocked behind the lock: singleton lock
            # must stay held until the writer stops or os._exit terminates.
            assert lock.released is False

            daemon.self_update_triggered = True
            supervisor_retirement.finish_serving(daemon, single_instance=True)
            assert forced_exit == [(SELF_UPDATE_EXIT_CODE, False)]
            assert lock.released is True
            assert daemon._cycle_status_future is not None
            assert daemon._cycle_status_future.done()
            lock_future.result(timeout=2.0)
    finally:
        release_lock.set()
        daemon.shutdown()


@pytest.mark.parametrize("mode", ["recovers-on-retry", "falls-back-after-exhaustion"])
def test_non_profiled_self_update_retries_withdrawing_write_failure_and_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """settle_withdrawing_phase() must confirm publication outcomes, retrying
    boundedly on read/replace failure and warning/falling back without wedging
    if status I/O stays unavailable."""
    import json
    import logging
    import os
    from agent_dispatch import supervisor_daemon, supervisor_status_io
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    version = "0.29.32-dev1@ce92b51efa"
    (tmp_path / "current-version").write_text(version, encoding="utf-8")
    target = tmp_path / "versions" / version / ".venv" / "Scripts" / "python.exe"

    status_path = tmp_path / "supervisor-status.json"
    pid = os.getpid()
    status_path.write_text(
        json.dumps({
            "generation": {"pid": pid, "start_token": "live-birth"},
            "runtime_version": "0.29.32-dev1@8595b89ec9",
            "cycle_state": "completed",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(
        supervisor_status_io, "status_process_start_token", lambda _pid: "live-birth",
    )
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    real_write = supervisor_status_io.write_handoff_phase
    attempts = [0]

    def flaky_write(scope: str, phase: str | None) -> bool:
        attempts[0] += 1
        if mode == "recovers-on-retry" and attempts[0] == 1:
            return False
        if mode == "falls-back-after-exhaustion":
            raise PermissionError("persistent replace failure")
        return real_write(scope, phase)

    monkeypatch.setattr(supervisor_status_io, "write_handoff_phase", flaky_write)

    class _Lock:
        def __init__(self) -> None:
            self.released = False

        def acquire(self) -> bool:
            return True

        def release(self) -> None:
            self.released = True

    spawned: list[tuple[Any, list[str]]] = []
    lock = _Lock()
    daemon = SupervisorDaemon(
        SimpleNamespace(),
        "host",
        lock=lock,
        poll_interval=30.0,
        clock=lambda: 100.0,
        self_update_enabled=True,
        self_update_poll_interval=0.0,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_running_version="0.29.32-dev1@8595b89ec9",
        self_update_stale_target=lambda *_a: target,
        self_update_spawn=lambda exe, argv: spawned.append((exe, argv)),
    )
    monkeypatch.setattr(daemon, "_recheck_governance", lambda _stage: None)
    monkeypatch.setattr(supervisor_daemon, "native_restart_unit", lambda: None)

    try:
        with caplog.at_level(logging.WARNING, logger="agent-dispatch.supervisor-daemon"):
            assert daemon._maybe_self_update() is True
        assert lock.released is True
        assert len(spawned) == 1
        written, err = supervisor_status_io.read_status(status_path)
        assert err is None and written is not None
        if mode == "recovers-on-retry":
            assert attempts[0] == 2
            assert written.get("handoff_phase") == "withdrawing"
        else:
            assert attempts[0] == supervisor_status_io._WITHDRAWING_PUBLISH_ATTEMPTS
            assert "handoff_phase" not in written
            assert any("withdrawing handoff_phase publication unconfirmed" in rec.message for rec in caplog.records)
    finally:
        daemon.shutdown()


def test_write_cycle_start_preserves_existing_snapshot_on_read_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exhausted status-read-unavailable during write_cycle_start() must leave
    an existing ready snapshot (and its completed_cycle) intact rather than
    resetting readiness to pending, while a genuinely missing file still initializes."""
    import json
    import os
    from agent_dispatch import __version__, supervisor_status_io

    status_path = tmp_path / "supervisor-status.json"
    pid = os.getpid()
    existing = {
        "generation": {"pid": pid, "start_token": "live-birth"},
        "runtime_version": __version__,
        "cycle_id": 4,
        "cycle_started_at": 10.0,
        "updated_at": 12.0,
        "cycle_state": "completed",
        "first_cycle_failed": False,
        "completed_cycle": {
            "cycle_id": 4,
            "started_at": 10.0,
            "completed_at": 12.0,
            "generation": {"pid": pid, "start_token": "live-birth"},
            "runtime_version": __version__,
        },
    }
    status_path.write_text(json.dumps(existing), encoding="utf-8")
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    real_read = supervisor_status_io.read_status

    calls = [0]

    def always_unavailable(_path: Path) -> tuple[dict[str, Any] | None, str | None]:
        calls[0] += 1
        return None, "status-read-unavailable"

    monkeypatch.setattr(supervisor_status_io, "read_status", always_unavailable)
    with pytest.raises(RuntimeError, match="supervisor cycle-start status is unavailable"):
        supervisor_status_io.write_cycle_start(
            status_path, 5, 20.0,
            runtime_version=__version__,
            pid=pid,
            start_token="live-birth",
        )
    assert calls[0] == supervisor_status_io._STATUS_READ_ATTEMPTS

    monkeypatch.setattr(supervisor_status_io, "read_status", real_read)
    intact, err = supervisor_status_io.read_status(status_path)
    assert err is None and intact == existing

    # Transient contention recovers and preserves completed_cycle.
    transient_calls = [0]

    def flaky_once(path: Path) -> tuple[dict[str, Any] | None, str | None]:
        transient_calls[0] += 1
        if transient_calls[0] == 1:
            return None, "status-read-unavailable"
        return real_read(path)

    monkeypatch.setattr(supervisor_status_io, "read_status", flaky_once)
    supervisor_status_io.write_cycle_start(
        status_path, 5, 20.0,
        runtime_version=__version__,
        pid=pid,
        start_token="live-birth",
    )
    assert transient_calls[0] == 2

    monkeypatch.setattr(supervisor_status_io, "read_status", real_read)
    updated, err = supervisor_status_io.read_status(status_path)
    assert err is None and updated is not None
    assert updated["cycle_id"] == 5
    assert updated["completed_cycle"] == existing["completed_cycle"]

    # Genuinely missing file still initializes normally.
    fresh_path = tmp_path / "fresh-status.json"
    supervisor_status_io.write_cycle_start(
        fresh_path, 1, 30.0,
        runtime_version=__version__,
        pid=pid,
        start_token="live-birth",
    )
    fresh, err = supervisor_status_io.read_status(fresh_path)
    assert err is None and fresh is not None
    assert fresh["cycle_id"] == 1
    assert fresh["generation"] == {"pid": pid, "start_token": "live-birth"}


def test_non_profiled_self_update_rechecks_current_version_after_withdrawing_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If current-version changes during the withdrawing status write wait,
    detached _maybe_self_update() must not stop the incumbent or launch the
    previously selected interpreter, and must clear withdrawing."""
    import json
    import os
    from agent_dispatch import supervisor_daemon, supervisor_status_io
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    v1 = "0.29.32-dev1@ce92b51efa"
    v2 = "0.29.33-dev1@abcdef1234"
    (tmp_path / "current-version").write_text(v1, encoding="utf-8")
    target_v1 = tmp_path / "versions" / v1 / ".venv" / "Scripts" / "python.exe"

    status_path = tmp_path / "supervisor-status.json"
    pid = os.getpid()
    status_path.write_text(
        json.dumps({
            "generation": {"pid": pid, "start_token": "live-birth"},
            "runtime_version": "0.29.32-dev1@8595b89ec9",
            "cycle_state": "completed",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(
        supervisor_status_io, "status_process_start_token", lambda _pid: "live-birth",
    )

    real_atomic = supervisor_status_io._atomic_write_text
    flipped = [False]

    def flip_version_during_write(path: Path, text: str, *, pid: int) -> None:
        real_atomic(path, text, pid=pid)
        if not flipped[0] and '"handoff_phase": "withdrawing"' in text:
            flipped[0] = True
            (tmp_path / "current-version").write_text(v2, encoding="utf-8")

    monkeypatch.setattr(supervisor_status_io, "_atomic_write_text", flip_version_during_write)

    class _Lock:
        def __init__(self) -> None:
            self.released = False

        def acquire(self) -> bool:
            return True

        def release(self) -> None:
            self.released = True

    spawned: list[tuple[Any, list[str]]] = []
    units_stopped = [False]
    lock = _Lock()
    daemon = SupervisorDaemon(
        SimpleNamespace(),
        "host",
        lock=lock,
        poll_interval=30.0,
        clock=lambda: 100.0,
        self_update_enabled=True,
        self_update_poll_interval=0.0,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_running_version="0.29.32-dev1@8595b89ec9",
        self_update_stale_target=lambda *_a: target_v1,
        self_update_spawn=lambda exe, argv: spawned.append((exe, argv)),
    )
    monkeypatch.setattr(daemon, "_recheck_governance", lambda _stage: None)
    monkeypatch.setattr(supervisor_daemon, "native_restart_unit", lambda: None)
    monkeypatch.setattr(
        supervisor_daemon, "stop_all_units",
        lambda *_a, **_k: units_stopped.__setitem__(0, True),
    )

    try:
        assert daemon._maybe_self_update() is False
        assert flipped[0] is True
        assert lock.released is False
        assert units_stopped[0] is False
        assert spawned == []
        assert daemon._cycle_status_future is not None
        daemon._cycle_status_future.result(timeout=2.0)
        written, err = supervisor_status_io.read_status(status_path)
        assert err is None and written is not None
        assert "handoff_phase" not in written
    finally:
        daemon.shutdown()


def test_write_handoff_phase_returns_false_for_missing_or_foreign_record_when_tagging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing or foreign status records must report False when publishing
    handoff_phase='withdrawing', and True only when clearing."""
    import json
    from agent_dispatch import supervisor_status_io

    status_path = tmp_path / "missing-status.json"
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(
        supervisor_status_io, "status_process_start_token", lambda _pid: "live-birth",
    )

    assert supervisor_status_io.write_handoff_phase("scope", "withdrawing") is False
    assert supervisor_status_io.write_handoff_phase("scope", None) is True

    status_path.write_text(
        json.dumps({
            "generation": {"pid": 999999, "start_token": "other-birth"},
            "cycle_state": "completed",
        }),
        encoding="utf-8",
    )
    assert supervisor_status_io.write_handoff_phase("scope", "withdrawing") is False
    assert supervisor_status_io.write_handoff_phase("scope", None) is True


def test_settle_withdrawing_phase_never_writes_on_master_loop_when_worker_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """When queue_handoff_phase cannot submit a worker, settle_withdrawing_phase()
    must not fall back to a synchronous write on the supervisor loop."""
    import logging
    from agent_dispatch import supervisor_status_io
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    monkeypatch.setattr(time, "sleep", lambda _s: None)
    daemon = SupervisorDaemon(SimpleNamespace(), "host")
    queued = [0]

    def unavailable_queue(_phase: str | None, _cb: Any) -> None:
        queued[0] += 1

    monkeypatch.setattr(daemon, "queue_handoff_phase", unavailable_queue)
    monkeypatch.setattr(
        supervisor_status_io, "write_handoff_phase",
        lambda *_a, **_k: pytest.fail("must not write status.json on supervisor loop"),
    )

    with caplog.at_level(logging.WARNING, logger="agent-dispatch.supervisor-daemon"):
        assert supervisor_status_io.settle_withdrawing_phase(
            daemon, timeout=1.0, native_restart=False,
        ) is True
    assert queued[0] == supervisor_status_io._WITHDRAWING_PUBLISH_ATTEMPTS
    assert any("withdrawing handoff_phase publication unconfirmed" in rec.message for rec in caplog.records)


def test_failed_cycle_start_replays_before_completion_on_successor_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a successor's cycle-start write exhausts read retries (leaving the
    predecessor's status.json intact) and reads recover before completion, the
    status worker must replay cycle-start before write_runtime_status() so
    completion is published under the successor's own process identity."""
    import json
    import os
    from agent_dispatch import __version__, supervisor_status_io
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    status_path = tmp_path / "supervisor-status.json"
    own_pid = os.getpid()
    predecessor_pid = own_pid + 12345
    status_path.write_text(
        json.dumps({
            "generation": {"pid": predecessor_pid, "start_token": "old-birth"},
            "runtime_version": "0.29.31-dev1",
            "cycle_id": 99,
            "cycle_started_at": 1.0,
            "updated_at": 2.0,
            "cycle_state": "completed",
            "handoff_phase": "withdrawing",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(
        supervisor_status_io, "status_process_start_token", lambda _pid: "new-birth",
    )
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    real_read = supervisor_status_io.read_status
    fail_reads = [True]

    def gated_read(path: Path) -> tuple[dict[str, Any] | None, str | None]:
        if fail_reads[0]:
            return None, "status-read-unavailable"
        return real_read(path)

    monkeypatch.setattr(supervisor_status_io, "read_status", gated_read)

    daemon = SupervisorDaemon(SimpleNamespace(), "host", clock=lambda: 25.0)
    daemon._cycle_count = 1
    try:
        daemon.queue_cycle_start(
            1, 20.0,
            lambda cycle_id, started_at: supervisor_status_io.write_cycle_start(
                status_path, cycle_id, started_at,
                runtime_version=__version__, pid=own_pid, start_token="new-birth",
            ),
        )
        assert daemon._cycle_status_future is not None
        daemon._cycle_status_future.result(timeout=2.0)

        # Predecessor snapshot stayed intact while reads were unavailable.
        fail_reads[0] = False
        pre_complete, err = supervisor_status_io.read_status(status_path)
        assert err is None and pre_complete is not None
        assert pre_complete["generation"]["pid"] == predecessor_pid

        # Reads recover before completion: cycle-start replays before completion.
        summary = SimpleNamespace(
            completed_at=25.0, progress={"phase": "complete"},
            running=[], backing_off=[], dead=[],
        )
        daemon.queue_final_runtime_status(
            summary,
            lambda completed, cycle_id, started_at: supervisor_status_io.write_runtime_status(
                "scope", completed, cycle_id=cycle_id, started_at=started_at,
            ),
        )
        assert daemon._cycle_status_future is not None
        daemon._cycle_status_future.result(timeout=2.0)

        final, err = supervisor_status_io.read_status(status_path)
        assert err is None and final is not None
        assert final["generation"] == {"pid": own_pid, "start_token": "new-birth"}
        assert final["cycle_state"] == "completed"
        assert final["completed_cycle"]["generation"] == {"pid": own_pid, "start_token": "new-birth"}
        assert "handoff_phase" not in final
    finally:
        daemon.shutdown()


def test_non_profiled_self_update_rejects_target_when_current_version_flips_before_selected_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If current-version flips from A to B between stale_target() resolving A's
    interpreter and the separate read_current_version() read, _maybe_self_update()
    must recognize that target belongs to A (not B) and refuse to shut down."""
    import json
    import os
    from agent_dispatch import supervisor_daemon, supervisor_status_io
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    v_a = "0.29.32-dev1@aaaa111111"
    v_b = "0.29.33-dev1@bbbb222222"
    (tmp_path / "current-version").write_text(v_a, encoding="utf-8")
    target_a = tmp_path / "versions" / v_a / ".venv" / "Scripts" / "python.exe"

    status_path = tmp_path / "supervisor-status.json"
    pid = os.getpid()
    status_path.write_text(
        json.dumps({
            "generation": {"pid": pid, "start_token": "live-birth"},
            "runtime_version": "0.29.32-dev1@8595b89ec9",
            "cycle_state": "completed",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(
        supervisor_status_io, "status_process_start_token", lambda _pid: "live-birth",
    )

    def stale_target_then_flip(_root: Path, _running: str) -> Path:
        (tmp_path / "current-version").write_text(v_b, encoding="utf-8")
        return target_a

    class _Lock:
        def __init__(self) -> None:
            self.released = False

        def acquire(self) -> bool:
            return True

        def release(self) -> None:
            self.released = True

    spawned: list[tuple[Any, list[str]]] = []
    units_stopped = [False]
    lock = _Lock()
    daemon = SupervisorDaemon(
        SimpleNamespace(),
        "host",
        lock=lock,
        poll_interval=30.0,
        clock=lambda: 100.0,
        self_update_enabled=True,
        self_update_poll_interval=0.0,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_running_version="0.29.32-dev1@8595b89ec9",
        self_update_stale_target=stale_target_then_flip,
        self_update_spawn=lambda exe, argv: spawned.append((exe, argv)),
    )
    monkeypatch.setattr(daemon, "_recheck_governance", lambda _stage: None)
    monkeypatch.setattr(supervisor_daemon, "native_restart_unit", lambda: None)
    monkeypatch.setattr(
        supervisor_daemon, "stop_all_units",
        lambda *_a, **_k: units_stopped.__setitem__(0, True),
    )

    try:
        assert daemon._maybe_self_update() is False
        assert lock.released is False
        assert units_stopped[0] is False
        assert spawned == []
        written, err = supervisor_status_io.read_status(status_path)
        assert err is None and written is not None
        assert "handoff_phase" not in written
    finally:
        daemon.shutdown()


def test_non_profiled_self_update_rechecks_master_profile_after_withdrawing_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a bound master profile changes on disk during the withdrawing wait
    while current-version stays unchanged, detached _maybe_self_update() must
    clear withdrawing and refuse to shut down the incumbent."""
    import json
    import os
    from agent_dispatch import supervisor_daemon, supervisor_profile, supervisor_status_io
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    version = "0.29.32-dev1@ce92b51efa"
    (tmp_path / "current-version").write_text(version, encoding="utf-8")
    target = tmp_path / "versions" / version / ".venv" / "Scripts" / "python.exe"
    profile_path = tmp_path / "supervisor.env"
    profile_path.write_text("AGENT_DISPATCH_SUPERVISOR_INTERVAL=5\n", encoding="utf-8")

    status_path = tmp_path / "supervisor-status.json"
    pid = os.getpid()
    status_path.write_text(
        json.dumps({
            "generation": {"pid": pid, "start_token": "live-birth"},
            "runtime_version": "0.29.32-dev1@8595b89ec9",
            "cycle_state": "completed",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(
        supervisor_status_io, "status_process_start_token", lambda _pid: "live-birth",
    )

    real_atomic = supervisor_status_io._atomic_write_text
    mutated = [False]

    def mutate_profile_during_withdrawing_write(path: Path, text: str, *, pid: int) -> None:
        real_atomic(path, text, pid=pid)
        if not mutated[0] and '"handoff_phase": "withdrawing"' in text:
            mutated[0] = True
            profile_path.write_text("AGENT_DISPATCH_SUPERVISOR_INTERVAL=15\n", encoding="utf-8")

    monkeypatch.setattr(
        supervisor_status_io, "_atomic_write_text", mutate_profile_during_withdrawing_write,
    )

    class _Lock:
        def __init__(self) -> None:
            self.released = False

        def acquire(self) -> bool:
            return True

        def release(self) -> None:
            self.released = True

    spawned: list[tuple[Any, list[str]]] = []
    units_stopped = [False]
    lock = _Lock()
    daemon = SupervisorDaemon(
        SimpleNamespace(),
        "host",
        lock=lock,
        poll_interval=30.0,
        clock=lambda: 100.0,
        self_update_enabled=True,
        self_update_poll_interval=0.0,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_running_version="0.29.32-dev1@8595b89ec9",
        self_update_stale_target=lambda *_a: target,
        self_update_spawn=lambda exe, argv: spawned.append((exe, argv)),
    )
    setattr(
        daemon,
        "_master_profile",
        supervisor_profile.MasterProfile(profile_path, None, ["supervise", "serve"]),
    )
    monkeypatch.setattr(daemon, "_recheck_governance", lambda _stage: None)
    monkeypatch.setattr(supervisor_daemon, "native_restart_unit", lambda: None)
    monkeypatch.setattr(
        supervisor_daemon, "stop_all_units",
        lambda *_a, **_k: units_stopped.__setitem__(0, True),
    )

    try:
        assert daemon._maybe_self_update() is False
        assert mutated[0] is True
        assert lock.released is False
        assert units_stopped[0] is False
        assert spawned == []
        assert daemon._cycle_status_future is not None
        daemon._cycle_status_future.result(timeout=2.0)
        written, err = supervisor_status_io.read_status(status_path)
        assert err is None and written is not None
        assert "handoff_phase" not in written
    finally:
        daemon.shutdown()


def test_queued_completion_preserves_start_replay_when_next_cycle_queues_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When cycle 1's start write fails and cycle 2's start is queued before the
    worker dequeues cycle 1's completion, cycle 1's completion must still carry
    its own start replay callback so cycle 1's completed_cycle is not dropped."""
    import json
    import os
    from threading import Event
    from agent_dispatch import __version__, supervisor_status_io
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    status_path = tmp_path / "supervisor-status.json"
    own_pid = os.getpid()
    predecessor_pid = own_pid + 54321
    status_path.write_text(
        json.dumps({
            "generation": {"pid": predecessor_pid, "start_token": "old-birth"},
            "runtime_version": "0.29.31-dev1",
            "cycle_id": 99,
            "cycle_started_at": 1.0,
            "updated_at": 2.0,
            "cycle_state": "completed",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(
        supervisor_status_io, "status_process_start_token", lambda _pid: "new-birth",
    )
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    real_read = supervisor_status_io.read_status
    fail_reads = [True]

    def gated_read(path: Path) -> tuple[dict[str, Any] | None, str | None]:
        if fail_reads[0]:
            return None, "status-read-unavailable"
        return real_read(path)

    monkeypatch.setattr(supervisor_status_io, "read_status", gated_read)

    now = [25.0]
    daemon = SupervisorDaemon(SimpleNamespace(), "host", clock=lambda: now[0])
    start_calls: list[int] = []

    def write_start(cycle_id: int, started_at: float) -> None:
        start_calls.append(cycle_id)
        supervisor_status_io.write_cycle_start(
            status_path, cycle_id, started_at,
            runtime_version=__version__, pid=own_pid, start_token="new-birth",
        )

    def write_completion(completed: Any, cycle_id: int, started_at: float | None) -> None:
        supervisor_status_io.write_runtime_status(
            "scope", completed, cycle_id=cycle_id, started_at=started_at,
        )

    worker_paused = Event()
    release_worker = Event()

    def pause_worker(_phase: str | None) -> None:
        worker_paused.set()
        assert release_worker.wait(5.0)

    try:
        # Cycle 1 start fails while reads are unavailable.
        daemon._cycle_count = 1
        daemon.queue_cycle_start(1, 20.0, write_start)
        assert daemon._cycle_status_future is not None
        daemon._cycle_status_future.result(timeout=2.0)
        assert start_calls == [1]

        # Pause the status worker so cycle 1 completion and cycle 2 start are
        # deterministically queued before the worker dequeues either one.
        daemon.queue_handoff_phase(None, pause_worker)
        assert worker_paused.wait(2.0)

        fail_reads[0] = False
        summary = SimpleNamespace(
            completed_at=25.0, progress={"phase": "complete"},
            running=[], backing_off=[], dead=[],
        )
        daemon.queue_final_runtime_status(summary, write_completion)
        daemon._cycle_count = 2
        daemon.queue_cycle_start(2, 30.0, write_start)

        release_worker.set()
        assert daemon._cycle_status_future is not None
        daemon._cycle_status_future.result(timeout=2.0)

        final, err = supervisor_status_io.read_status(status_path)
        assert err is None and final is not None
        assert final["generation"] == {"pid": own_pid, "start_token": "new-birth"}
        assert final["cycle_id"] == 2
        assert final["completed_cycle"]["cycle_id"] == 1
        assert final["completed_cycle"]["generation"] == {"pid": own_pid, "start_token": "new-birth"}
        assert start_calls == [1, 1, 2]
    finally:
        release_worker.set()
        daemon.shutdown()


def test_read_prepared_uses_o1_inspect_instance_instead_of_full_registry_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """read_prepared() already knows the candidate's instance_id (path.stem) and
    must read that single native record in O(1) rather than scanning every file
    in the daemon-instances registry."""
    import json
    import os
    from agent_dispatch import companion, supervisor_source
    from agent_procutil import _daemon_instance_identity, _daemon_instance_store, daemon_instances

    version = "1.2.3+source." + "a" * 40 + "." + "b" * 16 + ".profile." + "c" * 16
    identity = "f" * 32
    directory = tmp_path / "run" / "supervisor-candidates"
    directory.mkdir(parents=True)
    path = directory / f"{identity}.json"
    registry = tmp_path / "registry"
    document = {
        "runtime_version": version, "scope": "fixture",
        "generation": {"pid": os.getpid(), "start_token": "live-birth"},
        "progress": {"phase": "prepared"}, "instance_id": identity,
        "registry_root": str(registry), "birth": "birth",
    }
    path.write_text(json.dumps(document), encoding="utf-8")
    device, inode = _daemon_instance_identity.path_identity(path)
    seen: list[tuple[str, Path | None]] = []

    def fail_full_scan(*_args: Any, **_kwargs: Any) -> list[Path]:
        raise AssertionError("read_prepared() must not scan the whole registry")

    def single_lookup(iid: str, reg: Path | None = None) -> dict[str, str] | None:
        seen.append((iid, reg))
        if iid != identity:
            return None
        return {
            "instance_id": identity, "state": "running", "runtime_root": str(tmp_path),
            "pid": str(os.getpid()), "birth": "birth", "artifact_count": "1",
            "artifact_0_path": str(path), "artifact_0_device": device, "artifact_0_inode": inode,
        }

    monkeypatch.setattr(_daemon_instance_store, "_inventory_paths", fail_full_scan)
    monkeypatch.setattr(daemon_instances, "inspect_instance", single_lookup)
    monkeypatch.setattr(companion, "process_start_token", lambda _: "live-birth")
    monkeypatch.setattr(_daemon_instance_identity, "identity_state", lambda *_: "matching")

    assert supervisor_source.read_prepared(tmp_path, version, "fixture") == document
    assert seen == [(identity, registry)]


def test_profiled_advance_handoff_retries_transient_withdrawing_failure_while_tracked_work_drains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When profiled advance_handoff() enters withdrawing while tracked futures
    remain pending and the initial write_handoff_phase() fails transiently,
    subsequent 1s ticks must retry without rescanning read_prepared() until
    handoff_phase='withdrawing' is durably published."""
    from concurrent.futures import Future
    import json
    import os
    from agent_dispatch import supervisor_retirement, supervisor_source, supervisor_status_io
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    version = "1.2.3+source." + "a" * 40 + "." + "b" * 16 + ".profile." + "c" * 16
    (tmp_path / "current-version").write_text(version, encoding="utf-8")
    status_path = tmp_path / "supervisor-status.json"
    pid = os.getpid()
    status_path.write_text(
        json.dumps({
            "generation": {"pid": pid, "start_token": "live-birth"},
            "runtime_version": "0.29.36-dev1",
            "cycle_state": "completed",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(
        supervisor_status_io, "status_process_start_token", lambda _pid: "live-birth",
    )

    real_write = supervisor_status_io.write_handoff_phase
    write_attempts: list[str | None] = []

    def flaky_write(scope: str, phase: str | None) -> bool:
        write_attempts.append(phase)
        if phase == "withdrawing" and len(write_attempts) == 1:
            return False
        return real_write(scope, phase)

    monkeypatch.setattr(supervisor_status_io, "write_handoff_phase", flaky_write)

    class _Lock:
        def __init__(self) -> None:
            self.released = False

        def acquire(self) -> bool:
            return True

        def release(self) -> None:
            self.released = True

    clock = [100.0]
    lock = _Lock()
    daemon = SupervisorDaemon(
        SimpleNamespace(), "host", lock=lock, poll_interval=30.0,
        clock=lambda: clock[0], self_update_enabled=True,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_stale_target=lambda *_a: tmp_path / "incoming-python",
        self_update_running_version="0.29.36-dev1",
    )
    monkeypatch.setattr(daemon, "_recheck_governance", lambda _stage: None)
    monkeypatch.setattr(supervisor_source, "is_profiled_application", lambda *_a: True)
    monkeypatch.setattr(supervisor_retirement, "_retire_owned_workers", lambda *_a: True)

    scans: list[float] = []

    def counting_read_prepared(*_a: Any, **_k: Any) -> dict[str, Any]:
        scans.append(clock[0])
        return {"instance_id": "e" * 32}

    monkeypatch.setattr(supervisor_source, "read_prepared", counting_read_prepared)

    pending: Future[None] = Future()
    daemon._probe_inflight.add(pending)
    try:
        # Tick 1: enters withdrawing, queues attempt 1 which returns False.
        assert supervisor_source.advance_handoff(daemon, tmp_path, version, tmp_path / "incoming-python") is False
        assert daemon._cycle_status_future is not None
        daemon._cycle_status_future.result(timeout=2.0)
        assert "handoff_phase" not in json.loads(status_path.read_text(encoding="utf-8"))
        assert len(scans) == 1

        # Tick 2: fast-path still avoids rescanning read_prepared(), retries write_handoff_phase -> succeeds.
        clock[0] += 1.0
        assert supervisor_source.advance_handoff(daemon, tmp_path, version, tmp_path / "incoming-python") is False
        assert daemon._cycle_status_future is not None
        daemon._cycle_status_future.result(timeout=2.0)
        assert json.loads(status_path.read_text(encoding="utf-8")).get("handoff_phase") == "withdrawing"
        assert len(scans) == 1

        # Tick 3+: observes confirmation and stops queuing further writes.
        for _ in range(3):
            clock[0] += 1.0
            assert supervisor_source.advance_handoff(daemon, tmp_path, version, tmp_path / "incoming-python") is False
        assert len(scans) == 1
        assert write_attempts == ["withdrawing", "withdrawing"]
    finally:
        pending.set_result(None)
        daemon.shutdown()


def test_profiled_advance_handoff_settles_withdrawing_before_shutdown_and_defers_on_stall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When no tracked work is pending, profiled advance_handoff() must settle
    handoff_phase='withdrawing' before daemon.shutdown() can tear down status
    pools, and must defer without calling daemon.shutdown() if the status worker
    stalls past timeout."""
    import json
    import os
    from agent_dispatch import supervisor_source, supervisor_status_io
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    version = "1.2.3+source." + "a" * 40 + "." + "b" * 16 + ".profile." + "c" * 16
    (tmp_path / "current-version").write_text(version, encoding="utf-8")
    status_path = tmp_path / "supervisor-status.json"
    pid = os.getpid()
    status_path.write_text(
        json.dumps({
            "generation": {"pid": pid, "start_token": "live-birth"},
            "runtime_version": "0.29.36-dev1",
            "cycle_state": "completed",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(
        supervisor_status_io, "status_process_start_token", lambda _pid: "live-birth",
    )

    class _Lock:
        def __init__(self) -> None:
            self.released = False

        def acquire(self) -> bool:
            return True

        def release(self) -> None:
            self.released = True

    lock = _Lock()
    daemon = SupervisorDaemon(
        SimpleNamespace(), "host", lock=lock, poll_interval=30.0,
        clock=lambda: 100.0, self_update_enabled=True,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_stale_target=lambda *_a: tmp_path / "incoming-python",
        self_update_running_version="0.29.36-dev1",
    )
    monkeypatch.setattr(daemon, "_recheck_governance", lambda _stage: None)
    monkeypatch.setattr(supervisor_source, "is_profiled_application", lambda *_a: True)
    monkeypatch.setattr(
        supervisor_source, "read_prepared", lambda *_a, **_k: {"instance_id": "e" * 32},
    )

    shutdown_called: list[bool] = []

    def record_shutdown() -> bool:
        shutdown_called.append(True)
        return True

    monkeypatch.setattr(daemon, "shutdown", record_shutdown)
    monkeypatch.setattr(
        supervisor_status_io, "settle_withdrawing_phase", lambda *_a, **_k: False,
    )
    assert supervisor_source.advance_handoff(daemon, tmp_path, version, tmp_path / "incoming-python") is False
    assert shutdown_called == []
    assert lock.released is False


@pytest.mark.parametrize("trigger", ["version", "profile", "inhibited"])
def test_profiled_advance_handoff_rechecks_selection_profile_and_inhibition_after_withdrawing_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trigger: str,
) -> None:
    """If current-version, master profile, or update inhibition changes during
    settle_profiled_withdrawing_phase(), advance_handoff() must pause or retarget
    before daemon.shutdown() stops any units, and clear handoff_phase."""
    import hashlib
    import json
    import os
    from agent_dispatch import action_controls, supervisor_source, supervisor_status_io
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    version = "1.2.3+source." + "a" * 40 + "." + "b" * 16 + ".profile." + "c" * 16
    next_version = "1.2.4+source." + "d" * 40 + "." + "e" * 16 + ".profile." + "f" * 16
    marker = tmp_path / "current-version"
    marker.write_text(version, encoding="utf-8")
    profile_path = tmp_path / "supervisor.env"
    profile_path.write_text("AGENT_DISPATCH_SUPERVISE_MODE=serve\n", encoding="utf-8")
    profile_gen = hashlib.sha256(profile_path.read_bytes()).hexdigest()

    status_path = tmp_path / "supervisor-status.json"
    pid = os.getpid()
    status_path.write_text(
        json.dumps({
            "generation": {"pid": pid, "start_token": "live-birth"},
            "runtime_version": "0.29.36-dev1",
            "cycle_state": "completed",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(supervisor_status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(
        supervisor_status_io, "status_process_start_token", lambda _pid: "live-birth",
    )

    class _Lock:
        def __init__(self) -> None:
            self.released = False

        def acquire(self) -> bool:
            return True

        def release(self) -> None:
            self.released = True

    lock = _Lock()
    daemon = SupervisorDaemon(
        SimpleNamespace(), "host", lock=lock, poll_interval=30.0,
        clock=lambda: 100.0, self_update_enabled=True,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_stale_target=lambda *_a: tmp_path / "incoming-python",
        self_update_running_version="0.29.36-dev1",
    )
    if trigger == "profile":
        setattr(
            daemon, "_master_profile",
            SimpleNamespace(
                preparation=lambda *, incoming=False: {
                    "path": str(profile_path), "generation": profile_gen,
                },
            ),
        )
    monkeypatch.setattr(daemon, "_recheck_governance", lambda _stage: None)
    monkeypatch.setattr(supervisor_source, "is_profiled_application", lambda *_a: True)
    monkeypatch.setattr(
        supervisor_source, "read_prepared",
        lambda *_a, **_k: {
            "instance_id": "e" * 32,
            "generation": {"pid": pid + 100000},
            "birth": "dead-birth",
        },
    )
    from agent_procutil import _daemon_instance_identity

    monkeypatch.setattr(_daemon_instance_identity, "identity_state", lambda *_a: "dead")

    inhibited = [False]
    monkeypatch.setattr(action_controls, "action_inhibited", lambda *_a, **_k: inhibited[0])

    real_settle = supervisor_status_io.settle_profiled_withdrawing_phase

    def mutate_during_settle(d: Any, state: dict[str, Any], *, timeout: float) -> bool:
        ok = real_settle(d, state, timeout=timeout)
        assert ok is True
        if trigger == "version":
            marker.write_text(next_version, encoding="utf-8")
        elif trigger == "profile":
            profile_path.write_text(
                "AGENT_DISPATCH_SUPERVISE_MODE=serve\nAGENT_DISPATCH_SUPERVISE_INTERVAL=15\n",
                encoding="utf-8",
            )
        else:
            inhibited[0] = True
        return ok

    monkeypatch.setattr(supervisor_source, "settle_profiled_withdrawing_phase", mutate_during_settle)

    shutdown_called: list[bool] = []

    def record_shutdown() -> bool:
        shutdown_called.append(True)
        return True

    monkeypatch.setattr(daemon, "shutdown", record_shutdown)
    try:
        assert supervisor_source.advance_handoff(daemon, tmp_path, version, tmp_path / "incoming-python") is False
        assert shutdown_called == []
        assert lock.released is False
        assert daemon._source_handoff is None
        if daemon._cycle_status_future is not None:
            daemon._cycle_status_future.result(timeout=2.0)
        assert "handoff_phase" not in json.loads(status_path.read_text(encoding="utf-8"))
    finally:
        daemon._shutdown_bounded_pools(True)


def test_adopt_declared_primary_skips_supervisor_plan_when_supervisor_env_not_serve_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When supervisor.env exists without AGENT_DISPATCH_SUPERVISE_MODE=serve,
    _adopt_declared_primary() must return immediately without invoking
    supervisor_plan() (which would run a redundant full declaration scan)."""
    from agent_dispatch import source_start, supervisor_source

    (tmp_path / "supervisor.env").write_text(
        "AGENT_DISPATCH_SUPERVISE_INTERVAL=30\n", encoding="utf-8",
    )
    plan_calls: list[Path] = []

    def fail_plan(root: Path, **_kwargs: Any) -> Any:
        plan_calls.append(root)
        raise AssertionError("supervisor_plan() must not run when mode != serve")

    monkeypatch.setattr(source_start, "supervisor_plan", fail_plan)
    daemon = SimpleNamespace(machine="host", env="default", _self_update_argv=["supervise", "serve"])
    supervisor_source._adopt_declared_primary(daemon, SimpleNamespace(), tmp_path)
    assert plan_calls == []


def test_candidate_prepare_passes_include_revision_false_and_logs_stage_timings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """CandidateAdmission.prepare() must pass include_revision=False when
    declared_source supports it (avoiding git revision-proof subprocesses during
    passive bootstrap) and log per-stage timings."""
    import functools
    import logging
    from agent_dispatch import __version__, action_controls, source_start, supervisor_source
    from agent_dispatch.pool_source_snapshot import DeclarationRead

    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(action_controls, "action_inhibited", lambda *_a, **_k: False)

    seen_include_revision: list[bool] = []

    def fake_read(_sources: Any, *, legacy: bool = False, include_revision: bool = True) -> DeclarationRead:
        del legacy
        seen_include_revision.append(include_revision)
        return DeclarationRead((), True)

    daemon = SimpleNamespace(
        _recheck_governance=lambda _stage: {"status": "ready"},
        declared_source=functools.partial(fake_read, object(), legacy=False),
    )
    published: list[bool] = []
    admission = supervisor_source.CandidateAdmission(
        tmp_path, __version__, SimpleNamespace(), lambda: None, probe=lambda: None,
    )
    monkeypatch.setattr(admission, "_publish", lambda _daemon: published.append(True))

    with caplog.at_level(logging.INFO, logger="agent-dispatch.supervisor-source"):
        admission.prepare(daemon)

    assert seen_include_revision == [False]
    assert published == [True]
    assert any(
        "source candidate prepared in" in rec.message
        and "governance=" in rec.message
        and "declarations=" in rec.message
        and "probe=" in rec.message
        and "publish=" in rec.message
        for rec in caplog.records
    )


def test_observe_trusted_include_revision_false_skips_git_and_shares_repo_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """observe_trusted(..., include_revision=False) must return complete
    declarations without spawning git revision-proof subprocesses, reuse cached
    repo roots across pointers, and never charge earlier pointers' parsing time
    against a later uncached repository lookup's 25s deadline."""
    import json
    from agent_dispatch import configuration_layers_adapter as adapter
    from agent_dispatch import registrar_discovery, registrar_observations, registrar_source_revision
    from agent_dispatch import repository_resources

    root_a = tmp_path / "repo-a"
    reg_a = root_a / ".copilot-extensions" / "agent-dispatch" / "registrar"
    reg_a.mkdir(parents=True)
    (root_a / ".git").mkdir()
    (reg_a / "worker-a.json").write_text(json.dumps({"name": "worker-a"}), encoding="utf-8")

    root_b = tmp_path / "repo-b"
    reg_b = root_b / ".copilot-extensions" / "agent-dispatch" / "registrar"
    reg_b.mkdir(parents=True)
    (root_b / ".git").mkdir()
    (reg_b / "worker-b.json").write_text(json.dumps({"name": "worker-b"}), encoding="utf-8")

    monkeypatch.setattr(adapter, "configuration_report", lambda _root: None)
    monkeypatch.setattr(
        registrar_source_revision, "run_background_capture",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("git must not run when include_revision=False")),
    )

    now = [100.0]
    monkeypatch.setattr(repository_resources, "monotonic", lambda: now[0])
    real_read_layers = registrar_discovery.read_repo_location_layers

    def slow_read_layers(*args: Any, **kwargs: Any) -> Any:
        result = real_read_layers(*args, **kwargs)
        # Simulate >25s spent parsing/proving pointer 1 before pointer 2 resolves.
        now[0] += 30.0
        return result

    monkeypatch.setattr(registrar_discovery, "read_repo_location_layers", slow_read_layers)
    lookups: list[str] = []
    roots = {"repo-a": (root_a, "worktree"), "repo-b": (root_b, "worktree")}

    def fake_registered_repository(name: str, *, timeout: float) -> tuple[Path, str]:
        del timeout
        lookups.append(name)
        return roots[name]

    monkeypatch.setattr(repository_resources, "_registered_repository", fake_registered_repository)

    Pointer = getattr(registrar_discovery, "Pointer")
    result = registrar_observations.observe_trusted(
        [
            Pointer("repo-a", str(root_a), kind="repo", repository="repo-a"),
            Pointer("repo-b", str(root_b), kind="repo", repository="repo-b"),
        ],
        base=None,
        include_revision=False,
    )
    assert [decl.name for decl in result.declarations] == ["worker-a", "worker-b"]
    assert all(obs.status == "complete" for obs in result.source_observations)
    assert all(obs.revision_state == "unavailable" and obs.revision is None for obs in result.source_observations)
    assert lookups == ["repo-a", "repo-b"]



