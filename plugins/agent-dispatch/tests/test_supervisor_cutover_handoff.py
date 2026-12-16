"""Strict-typed regressions for supervisor cutover handoff and polling."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest


class _Lock:
    def __init__(self, granted: bool = True) -> None:
        self.granted = granted
        self.released = False

    def acquire(self) -> bool:
        return self.granted

    def release(self) -> None:
        self.released = True


class _NoopLauncher:
    def launch(self, _reg: dict[str, Any], _cmd: list[str]) -> Any:
        raise AssertionError("no unit should be launched in this fixture")


class _StubClient:
    def __init__(self, *, error: Exception | None = None) -> None:
        self._error = error
        self.closed = False

    def list_registrations(self, **_kwargs: Any) -> list[dict[str, Any]]:
        if self._error is not None:
            raise self._error
        return []

    def list_pool_overrides(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return []

    def close(self) -> None:
        self.closed = True


def test_is_coordinator_demoted_matches_only_explicit_route_loss() -> None:
    from agent_dispatch.client import DispatchError
    from agent_dispatch.supervisor_registration import (
        _is_connection_error,
        _is_coordinator_demoted,
    )

    demoted = DispatchError(503, "coordinator does not own the active route")
    assert _is_coordinator_demoted(demoted) is True
    assert _is_connection_error(demoted) is False
    assert _is_coordinator_demoted(DispatchError(503, "unavailable")) is False
    assert _is_coordinator_demoted(DispatchError(409, "coordinator does not own the active route")) is False
    assert _is_coordinator_demoted(ConnectionRefusedError("refused")) is False


def test_serve_reconnects_and_runs_self_update_on_coordinator_demotion(tmp_path: Path) -> None:
    from agent_dispatch.client import DispatchError
    from agent_dispatch.supervisor_daemon import SupervisorDaemon
    from agent_dispatch.supervisor_registration import SELF_UPDATE_EXIT_CODE

    old_client = _StubClient(error=DispatchError(503, "coordinator does not own the active route"))
    new_client = _StubClient()
    lock = _Lock(granted=True)
    spawned: list[tuple[Any, list[str]]] = []
    clock_now = [100.0]

    daemon = SupervisorDaemon(
        old_client,
        "host",
        launcher=_NoopLauncher(),
        lock=lock,
        client_factory=lambda: new_client,
        clock=lambda: clock_now[0],
        sleep=lambda _s: None,
        self_update_enabled=True,
        self_update_poll_interval=60.0,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_stale_target=lambda *_a: tmp_path / "next-python",
        self_update_spawn=lambda target, argv: spawned.append((target, argv)),
    )
    daemon._self_update_last_check = 95.0

    rc = daemon.serve(once=True)
    assert rc == SELF_UPDATE_EXIT_CODE
    assert cast(Any, daemon.client) is new_client
    assert old_client.closed is True
    assert len(spawned) == 1
    assert lock.released is True


def test_acquire_candidate_backoff_and_scan_count_while_predecessor_holds_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import config, supervisor_source
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    version = "1.2.3+source." + "a" * 40 + "." + "b" * 16 + ".profile." + "c" * 16
    (tmp_path / "current-version").write_text(version, encoding="utf-8")
    monkeypatch.setattr(config, "run_dir", lambda: tmp_path / "run")

    daemon = SupervisorDaemon(
        _StubClient(), "host", launcher=_NoopLauncher(), lock=_Lock(granted=False),
        poll_interval=30.0,
    )
    sleeps: list[float] = []
    daemon.sleep = sleeps.append

    # 6 lock-contended retries while older predecessor holds lock, then governance held, then granted.
    verdicts = iter([
        {"status": "ready"},
        {"status": "ready"},
        {"status": "ready"},
        {"status": "ready"},
        {"status": "ready"},
        {"status": "held"},
        {"status": "ready"},
    ])
    granted = iter([False, False, False, False, False, True])
    monkeypatch.setattr(daemon, "_recheck_governance", lambda _stage: next(verdicts))
    monkeypatch.setattr(daemon, "acquire_singleton", lambda: next(granted))

    full_scans: list[str] = []
    selection_checks: list[str] = []
    probes: list[str] = []
    admitted: list[str] = []

    class _CountingAdmission:
        def __init__(self) -> None:
            self.root = tmp_path
            self.version = version
            self.record = None

        def prepare(self, _daemon: Any) -> None:
            pass

        def check_selection(self) -> None:
            selection_checks.append("selection")

        def check(self) -> None:
            full_scans.append("full")

        def probe(self) -> None:
            probes.append("probe")

        def admitted(self) -> None:
            admitted.append("admitted")

    read_prepared_calls: list[str] = []

    def _record_scan(*_args: Any, **_kwargs: Any) -> dict[str, Any] | None:
        read_prepared_calls.append("scan")
        return None

    monkeypatch.setattr(supervisor_source, "read_prepared", _record_scan)
    monkeypatch.setattr(
        supervisor_source, "read_status",
        lambda _path: ({"runtime_version": "0.1.0-old", "generation": {"pid": 700, "start_token": "old"}}, None),
    )

    assert supervisor_source.acquire_candidate(
        daemon, _CountingAdmission(), once=False, single_instance=True,
    ) is True

    # Exponential backoff 0.5 -> 1.0 -> 2.0 -> 4.0 -> 5.0, then governance backoff 30.0.
    assert sleeps == [0.5, 1.0, 2.0, 4.0, 5.0, 30.0]
    # Fast lock retries must NOT run full custody/inventory scans on every tick.
    # Full check runs on iteration 1, after >=poll_interval elapsed (post 30s sleep), and on final admission.
    assert len(full_scans) == 3
    assert len(selection_checks) == 5
    # Superseded-version status short-circuits before calling read_prepared().
    assert read_prepared_calls == []
    assert probes == ["probe"]
    assert admitted == ["admitted"]


def test_wait_or_handoff_polls_preparing_candidate_without_accelerating_reconcile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import supervisor_source
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    daemon = SupervisorDaemon(
        _StubClient(), "host", launcher=_NoopLauncher(), lock=_Lock(granted=True),
        poll_interval=30.0,
    )
    sleeps: list[float] = []
    daemon.sleep = sleeps.append

    # Ordinary cycle (no active handoff): single full sleep.
    assert supervisor_source.wait_or_handoff(daemon, 30.0) is False
    assert sleeps == [30.0]

    # Active preparing handoff with uncertain managed work: single full sleep so reconcile refreshes.
    sleeps.clear()
    setattr(daemon, "_source_handoff", {"phase": "preparing"})
    daemon._managed_uncertain.add("companion-a")
    assert supervisor_source.wait_or_handoff(daemon, 30.0) is False
    assert sleeps == [30.0]

    # Active preparing handoff with settled work: bounded slices, exits as soon as handoff commits.
    sleeps.clear()
    daemon._managed_uncertain.clear()
    checks = iter([False, False, True])
    monkeypatch.setattr(daemon, "_maybe_self_update", lambda: next(checks))
    assert supervisor_source.wait_or_handoff(daemon, 30.0) is True
    assert sleeps == [1.0, 1.0, 1.0]


def test_transient_self_update_exceptions_are_contained_in_serve_and_wait_or_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exception raised by _maybe_self_update() must never unwind serve() or
    wait_or_handoff() and kill the incumbent before a successor is committed."""
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    lock = _Lock(granted=True)
    sleeps: list[float] = []
    cycles = [0]

    def stop_on_second_sleep(duration: float) -> None:
        sleeps.append(duration)
        if len(sleeps) >= 2:
            raise KeyboardInterrupt()

    daemon = SupervisorDaemon(
        _StubClient(), "host", launcher=_NoopLauncher(), lock=lock,
        poll_interval=3.0, sleep=stop_on_second_sleep,
    )
    original_reconcile = daemon.reconcile_once

    def counting_reconcile() -> Any:
        cycles[0] += 1
        return original_reconcile()

    monkeypatch.setattr(daemon, "reconcile_once", counting_reconcile)
    handoff_state = {"phase": "preparing"}
    setattr(daemon, "_source_handoff", handoff_state)
    attempts = [0]

    def flaky_self_update() -> bool:
        attempts[0] += 1
        raise RuntimeError("transient handoff probe error")

    monkeypatch.setattr(daemon, "_maybe_self_update", flaky_self_update)
    rc = daemon.serve(once=False)
    assert rc == 0
    assert daemon.self_update_triggered is False
    # Incumbent survived the transient exception in serve(), preserved handoff state,
    # and continued into bounded wait_or_handoff() slices (which also contained errors).
    assert getattr(daemon, "_source_handoff") is handoff_state
    assert cycles[0] == 1
    assert attempts[0] >= 2
    assert sleeps == [1.0, 1.0]


def test_withdrawing_handoff_bounds_prepared_scans_while_tracked_work_drains(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """During withdrawal with unfinished tracked work, fast 1s drain checks must
    not rescan the native registry on every tick, while still running fresh
    read_prepared() validation once work completes before releasing the lock."""
    from concurrent.futures import Future
    from agent_dispatch import supervisor_retirement, supervisor_source
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    version = "1.2.3+source." + "a" * 40 + "." + "b" * 16 + ".profile." + "c" * 16
    (tmp_path / "current-version").write_text(version, encoding="utf-8")
    clock = [100.0]
    lock = _Lock(granted=True)
    daemon = SupervisorDaemon(
        _StubClient(),
        "host",
        launcher=_NoopLauncher(),
        lock=lock,
        poll_interval=30.0,
        clock=lambda: clock[0],
        self_update_enabled=True,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_stale_target=lambda *_a: tmp_path / "incoming-python",
        self_update_running_version="old",
    )
    monkeypatch.setattr(daemon, "_recheck_governance", lambda _stage: None)
    monkeypatch.setattr(supervisor_source, "is_profiled_application", lambda *_a: True)
    monkeypatch.setattr(supervisor_retirement, "_retire_owned_workers", lambda *_a: True)

    scans: list[float] = []

    def counting_read_prepared(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        scans.append(clock[0])
        return {"instance_id": "d" * 32}

    monkeypatch.setattr(supervisor_source, "read_prepared", counting_read_prepared)

    pending: Future[None] = Future()
    daemon._probe_inflight.add(pending)

    # First check enters withdrawing (1 scan); next 10 one-second ticks must NOT rescan.
    for _ in range(11):
        assert daemon._maybe_self_update() is False
        clock[0] += 1.0
    assert len(scans) == 1
    assert lock.released is False

    # Once tracked work finishes, fresh validation + pre-release confirmation run and lock releases.
    pending.set_result(None)
    assert daemon._maybe_self_update() is True
    assert len(scans) == 3  # 1 initial + 1 pre-shutdown + 1 pre-release confirmation
    assert lock.released is True


def test_wait_or_handoff_wakes_on_current_version_flip_despite_60s_poll_interval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """An idle predecessor sleeping its 30s poll_interval within a 60s
    self_update_poll_interval window must wake within one watch slice when
    current-version flips and hand off to an already-prepared candidate."""
    from agent_dispatch import supervisor_retirement, supervisor_source
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    old_version = "0.28.12-dev1+source." + "a" * 40 + "." + "b" * 16 + ".profile." + "c" * 16
    new_version = "0.28.14-dev1+source." + "d" * 40 + "." + "e" * 16 + ".profile." + "f" * 16
    marker = tmp_path / "current-version"
    marker.write_text(old_version, encoding="utf-8")

    clock = [100.0]
    lock = _Lock(granted=True)
    stale_calls: list[float] = []

    def fake_stale_target(root: Path, running: str) -> Path | None:
        stale_calls.append(clock[0])
        selected = marker.read_text(encoding="utf-8").strip()
        if selected == running:
            return None
        return root / "versions" / selected / ".venv" / "Scripts" / "python.exe"

    daemon = SupervisorDaemon(
        _StubClient(),
        "host",
        launcher=_NoopLauncher(),
        lock=lock,
        poll_interval=30.0,
        clock=lambda: clock[0],
        self_update_enabled=True,
        self_update_poll_interval=60.0,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_running_version=old_version,
        self_update_stale_target=fake_stale_target,
    )
    daemon._self_update_last_check = 99.0  # checked 1s ago; 59s left in steady-state poll window
    monkeypatch.setattr(daemon, "_recheck_governance", lambda _stage: None)
    monkeypatch.setattr(supervisor_source, "is_profiled_application", lambda *_a: True)
    monkeypatch.setattr(supervisor_retirement, "_retire_owned_workers", lambda *_a: True)
    monkeypatch.setattr(
        supervisor_source, "read_prepared", lambda *_a, **_k: {"instance_id": "1" * 32},
    )

    sleeps: list[float] = []

    def advance_sleep(duration: float) -> None:
        sleeps.append(duration)
        clock[0] += duration
        if len(sleeps) == 2:
            marker.write_text(new_version, encoding="utf-8")

    daemon.sleep = advance_sleep
    assert supervisor_source.wait_or_handoff(daemon, 30.0) is True
    assert sleeps == [2.0, 2.0]
    assert stale_calls == [104.0]  # zero probes before marker flipped
    assert lock.released is True


def test_wait_or_handoff_steady_state_skips_self_update_probes_and_keeps_cadence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """When current-version matches running_version, idle supersession watching
    must preserve the full reconcile interval without calling _maybe_self_update."""
    from agent_dispatch import supervisor_source
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    version = "0.28.14-dev1+source." + "a" * 40 + "." + "b" * 16 + ".profile." + "c" * 16
    (tmp_path / "current-version").write_text(version, encoding="utf-8")

    daemon = SupervisorDaemon(
        _StubClient(),
        "host",
        launcher=_NoopLauncher(),
        lock=_Lock(granted=True),
        poll_interval=30.0,
        self_update_enabled=True,
        self_update_poll_interval=60.0,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_running_version=version,
    )
    sleeps: list[float] = []
    daemon.sleep = sleeps.append
    monkeypatch.setattr(
        daemon, "_maybe_self_update",
        lambda: pytest.fail("steady-state watch must not invoke _maybe_self_update"),
    )

    assert supervisor_source.wait_or_handoff(daemon, 30.0) is False
    assert sum(sleeps) == pytest.approx(30.0)
    assert all(s == 2.0 for s in sleeps)


def test_wait_or_handoff_polls_withdrawing_phase_in_1s_slices_not_full_interval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """When try_self_update() enters phase='withdrawing' right after a cycle
    (e.g. while async status publication finishes), wait_or_handoff must poll
    in 1s slices instead of sleeping the full 30s poll_interval."""
    from concurrent.futures import Future
    from agent_dispatch import supervisor_retirement, supervisor_source
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    version = "0.28.14-dev1+source." + "a" * 40 + "." + "b" * 16 + ".profile." + "c" * 16
    (tmp_path / "current-version").write_text(version, encoding="utf-8")
    clock = [100.0]
    lock = _Lock(granted=True)
    daemon = SupervisorDaemon(
        _StubClient(),
        "host",
        launcher=_NoopLauncher(),
        lock=lock,
        poll_interval=30.0,
        clock=lambda: clock[0],
        self_update_enabled=True,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_stale_target=lambda *_a: tmp_path / "incoming-python",
        self_update_running_version="old",
    )
    monkeypatch.setattr(daemon, "_recheck_governance", lambda _stage: None)
    monkeypatch.setattr(supervisor_source, "is_profiled_application", lambda *_a: True)
    monkeypatch.setattr(supervisor_retirement, "_retire_owned_workers", lambda *_a: True)
    monkeypatch.setattr(
        supervisor_source, "read_prepared", lambda *_a, **_k: {"instance_id": "2" * 32},
    )

    pending_status: Future[None] = Future()
    daemon._probe_inflight.add(pending_status)
    assert daemon._maybe_self_update() is False
    handoff = cast(dict[str, Any], daemon._source_handoff)
    assert handoff["phase"] == "withdrawing"

    sleeps: list[float] = []

    def advance_and_complete(duration: float) -> None:
        sleeps.append(duration)
        clock[0] += duration
        pending_status.set_result(None)

    daemon.sleep = advance_and_complete
    assert supervisor_source.wait_or_handoff(daemon, 30.0) is True
    assert sleeps == [1.0]
    assert lock.released is True


def test_self_update_cooldown_still_accepts_externally_prepared_candidate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """self_update_cooldown (900s) gates spawning new candidates, never
    discovering and handing off to an already-prepared candidate spawned by
    ensure_supervisor."""
    from agent_dispatch import supervisor_retirement, supervisor_source
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    version = "0.28.14-dev1+source." + "a" * 40 + "." + "b" * 16 + ".profile." + "c" * 16
    (tmp_path / "current-version").write_text(version, encoding="utf-8")
    clock = [105.0]
    lock = _Lock(granted=True)
    daemon = SupervisorDaemon(
        _StubClient(),
        "host",
        launcher=_NoopLauncher(),
        lock=lock,
        poll_interval=30.0,
        clock=lambda: clock[0],
        self_update_enabled=True,
        self_update_poll_interval=1.0,
        self_update_cooldown=900.0,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_stale_target=lambda *_a: tmp_path / "incoming-python",
        self_update_running_version="old",
    )
    daemon._self_update_last_spawn = 100.0  # inside 900s cooldown
    monkeypatch.setattr(daemon, "_recheck_governance", lambda _stage: None)
    monkeypatch.setattr(supervisor_source, "is_profiled_application", lambda *_a: True)
    monkeypatch.setattr(supervisor_retirement, "_retire_owned_workers", lambda *_a: True)

    spawned: list[str] = []
    monkeypatch.setattr(
        supervisor_source, "spawn_candidate",
        lambda *_a, **_k: spawned.append("spawned"),
    )
    prepared: list[dict[str, Any] | None] = [None]
    monkeypatch.setattr(supervisor_source, "read_prepared", lambda *_a, **_k: prepared[0])

    # While no external candidate is prepared, cooldown prevents spawning another one.
    assert daemon._maybe_self_update() is False
    assert spawned == []
    assert lock.released is False

    # Once ensure_supervisor's candidate is prepared, handoff succeeds despite cooldown.
    clock[0] = 110.0
    prepared[0] = {"instance_id": "3" * 32}
    assert daemon._maybe_self_update() is True
    assert spawned == []
    assert lock.released is True


def test_wait_or_handoff_supersession_watch_avoids_repeated_probes_when_inhibited(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """When supervisor-self-update is disabled via action-controls.json,
    wait_or_handoff must not repeatedly probe/log on every watch slice."""
    from agent_dispatch import supervisor_source
    from agent_dispatch.supervisor_daemon import SupervisorDaemon

    old_version = "0.28.12-dev1+source." + "a" * 40 + "." + "b" * 16 + ".profile." + "c" * 16
    new_version = "0.28.14-dev1+source." + "d" * 40 + "." + "e" * 16 + ".profile." + "f" * 16
    (tmp_path / "current-version").write_text(new_version, encoding="utf-8")
    (tmp_path / "action-controls.json").write_text(
        '{"supervisor-self-update": {"disabled": true}}', encoding="utf-8",
    )

    daemon = SupervisorDaemon(
        _StubClient(),
        "host",
        launcher=_NoopLauncher(),
        lock=_Lock(granted=True),
        poll_interval=30.0,
        self_update_enabled=True,
        self_update_poll_interval=60.0,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_running_version=old_version,
    )
    sleeps: list[float] = []
    daemon.sleep = sleeps.append
    probes: list[int] = []

    def counting_self_update() -> bool:
        probes.append(1)
        return False

    monkeypatch.setattr(daemon, "_maybe_self_update", counting_self_update)
    assert supervisor_source.wait_or_handoff(daemon, 30.0) is False
    assert sum(sleeps) == pytest.approx(30.0)
    assert len(probes) == 1



