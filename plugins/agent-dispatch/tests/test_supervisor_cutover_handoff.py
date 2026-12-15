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


@pytest.mark.parametrize("ownership_path", ["prepared-record", "registry-fallback"])
@pytest.mark.parametrize(
    "case",
    ["matching", "reused-pid", "dead-pid", "unknown-identity", "changed-start-token", "missing-ownership"],
)
def test_retire_superseded_predecessor_enforces_pid_birth_and_token_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ownership_path: str, case: str,
) -> None:
    from agent_dispatch import companion, source_start, supervisor_source
    from agent_procutil import _daemon_instance_identity, daemon_instances

    stopped: list[tuple[int, str, bool]] = []
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(daemon_instances, "default_registry_root", lambda: tmp_path / "registry")

    if case == "missing-ownership":
        monkeypatch.setattr(supervisor_source, "read_prepared", lambda *_a, **_k: None)
        monkeypatch.setattr(daemon_instances, "inspect_instances", lambda _root: [])
    elif ownership_path == "prepared-record":
        monkeypatch.setattr(
            supervisor_source, "read_prepared",
            lambda *_a, **_k: {"birth": "old-birth", "registry_root": str(tmp_path / "registry")},
        )
        monkeypatch.setattr(daemon_instances, "inspect_instances", lambda _root: [])
    else:
        monkeypatch.setattr(supervisor_source, "read_prepared", lambda *_a, **_k: None)
        monkeypatch.setattr(daemon_instances, "inspect_instances", lambda _root: [{
            "service": "agent-dispatch",
            "state": "running",
            "pid": "700",
            "birth": "old-birth",
            "runtime_root": str(tmp_path),
        }])

    id_state = {
        "matching": "matching",
        "reused-pid": "reused",
        "dead-pid": "dead",
        "unknown-identity": "unknown",
        "changed-start-token": "matching",
        "missing-ownership": "matching",
    }[case]
    monkeypatch.setattr(_daemon_instance_identity, "identity_state", lambda _pid, _birth: id_state)
    monkeypatch.setattr(
        companion, "process_start_token",
        lambda _pid: "different-token" if case == "changed-start-token" else "old-token",
    )

    def fake_stop(pid: int, birth: str, timeout: float = 5.0, *, graceful: bool = False) -> bool:
        stopped.append((pid, birth, graceful))
        return True

    monkeypatch.setattr(_daemon_instance_identity, "stop_identity", fake_stop)
    result = supervisor_source.retire_superseded_predecessor(
        tmp_path, "supervisor:host:default", "0.1.0-old", 700, "old-token",
    )
    if case == "matching":
        assert result is True
        assert stopped == [(700, "old-birth", True)]
    else:
        assert result is False
        assert stopped == []


@pytest.mark.parametrize("child_state", ["running", "bound"])
@pytest.mark.parametrize("child_stop_ok", [True, False])
def test_retire_superseded_predecessor_retires_attributable_registration_children(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, child_state: str, child_stop_ok: bool,
) -> None:
    """Fallback retirement must stop the predecessor first and then retire its
    natively-attributed agent-dispatch-registration children (including cold-starting
    'bound' children, without touching children belonging to another launcher),
    failing closed if a child survives."""
    from agent_dispatch import companion, source_start, supervisor_source
    from agent_procutil import _daemon_instance_identity, daemon_instances

    registry = tmp_path / "registry"
    stopped: list[tuple[int, str, bool]] = []
    cleaned: list[str] = []
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(
        supervisor_source, "read_prepared",
        lambda *_a, **_k: {"birth": "old-birth", "registry_root": str(registry)},
    )
    owned_id = "a" * 32
    foreign_id = "b" * 32
    monkeypatch.setattr(daemon_instances, "inspect_instances", lambda _root: [
        {
            "instance_id": owned_id,
            "service": "agent-dispatch-registration",
            "state": child_state,
            "launcher_pid": "700",
            "launcher_birth": "old-birth",
            "pid": "801",
            "birth": "child-birth-1",
        },
        {
            "instance_id": foreign_id,
            "service": "agent-dispatch-registration",
            "state": "running",
            "launcher_pid": "999",
            "launcher_birth": "other-birth",
            "pid": "802",
            "birth": "child-birth-2",
        },
    ])
    monkeypatch.setattr(_daemon_instance_identity, "identity_state", lambda _pid, _birth: "matching")
    monkeypatch.setattr(companion, "process_start_token", lambda _pid: "old-token")

    def fake_stop(pid: int, birth: str, timeout: float = 5.0, *, graceful: bool = False) -> bool:
        stopped.append((pid, birth, graceful))
        if pid == 801:
            return child_stop_ok
        return True

    def fake_cleanup(receipt: Any, *, terminate: bool = False) -> Any:
        assert terminate is False
        cleaned.append(receipt.instance_id)
        return type("_R", (), {"status": "settled"})()

    monkeypatch.setattr(_daemon_instance_identity, "stop_identity", fake_stop)
    monkeypatch.setattr(daemon_instances, "cleanup_instance", fake_cleanup)

    result = supervisor_source.retire_superseded_predecessor(
        tmp_path, "supervisor:host:default", "0.1.0-old", 700, "old-token",
    )
    assert result is child_stop_ok
    if child_stop_ok:
        assert stopped == [(700, "old-birth", True), (801, "child-birth-1", True)]
        assert cleaned == [owned_id]
    else:
        # When graceful stop fails while child identity still matches, hard stop escalates once.
        assert stopped == [
            (700, "old-birth", True),
            (801, "child-birth-1", True),
            (801, "child-birth-1", False),
        ]
        assert cleaned == []


@pytest.mark.parametrize("orphan_stop_attempts", [1, 2])
def test_acquire_candidate_recovers_orphan_child_without_live_predecessor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, orphan_stop_attempts: int,
) -> None:
    """Crash-recovery & interleaving regression: when the predecessor already exited
    (e.g. updater crashed after stopping predecessor), acquire_candidate retires the
    orphaned registration child itself via identity-pinned stop_identity() (even with
    SubprocessLauncher's default package-dir runtime_root), gating admitted() if a
    persistent child survives the first stop attempt and admitting once settled."""
    from agent_dispatch import supervisor_source
    from agent_dispatch.supervisor_daemon import SupervisorDaemon
    from agent_procutil import _daemon_instance_identity, daemon_instances

    version = "1.2.3+source." + "a" * 40 + "." + "b" * 16 + ".profile." + "c" * 16
    registry = tmp_path / "registry"
    lock = _Lock(granted=True)
    daemon = SupervisorDaemon(
        _StubClient(), "host", launcher=_NoopLauncher(), lock=lock, poll_interval=30.0,
    )
    sleeps: list[float] = []
    daemon.sleep = sleeps.append
    monkeypatch.setattr(daemon, "_recheck_governance", lambda _stage: {"status": "ready"})

    orphan_id = "c" * 32
    package_root = tmp_path / "versions" / "0.1.0-old" / ".venv" / "Lib" / "site-packages" / "agent_dispatch"
    child_alive = [True]
    stopped: list[tuple[int, str, bool]] = []
    cleaned: list[str] = []
    releases = [0]
    original_release = daemon.release_singleton

    def track_release() -> None:
        releases[0] += 1
        original_release()

    monkeypatch.setattr(daemon, "release_singleton", track_release)
    monkeypatch.setattr(daemon_instances, "inspect_instances", lambda _root: [
        {
            "instance_id": "d" * 32,
            "service": "agent-dispatch",
            "state": "exited",
            "runtime_root": str(tmp_path),
            "pid": "700",
            "birth": "old-birth",
        },
        {
            "instance_id": orphan_id,
            "service": "agent-dispatch-registration",
            "state": "bound",
            "runtime_root": str(package_root),
            "launcher_pid": "700",
            "launcher_birth": "old-birth",
            "pid": "801",
            "birth": "child-birth-1",
        },
    ])

    def fake_identity_state(pid: int, _birth: str) -> str:
        if pid == 700:
            return "dead"
        return "matching" if child_alive[0] else "dead"

    def fake_stop(pid: int, birth: str, timeout: float = 5.0, *, graceful: bool = False) -> bool:
        stopped.append((pid, birth, graceful))
        if len(stopped) >= orphan_stop_attempts:
            child_alive[0] = False
            return True
        return False

    def fake_cleanup(receipt: Any, *, terminate: bool = False) -> Any:
        assert terminate is False
        cleaned.append(receipt.instance_id)
        return type("_R", (), {"status": "settled"})()

    monkeypatch.setattr(_daemon_instance_identity, "identity_state", fake_identity_state)
    monkeypatch.setattr(_daemon_instance_identity, "stop_identity", fake_stop)
    monkeypatch.setattr(daemon_instances, "cleanup_instance", fake_cleanup)

    admitted_calls: list[bool] = []

    class _Admission:
        def __init__(self) -> None:
            self.root = tmp_path
            self.version = version
            self.record = {"registry_root": str(registry)}

        def prepare(self, _daemon: Any) -> None:
            pass

        def check_selection(self) -> None:
            pass

        def check(self) -> None:
            pass

        def probe(self) -> None:
            pass

        def admitted(self) -> None:
            assert child_alive[0] is False
            admitted_calls.append(True)

    assert supervisor_source.acquire_candidate(
        daemon, _Admission(), once=False, single_instance=True,
    ) is True
    if orphan_stop_attempts == 1:
        assert stopped == [(801, "child-birth-1", True)]
        assert releases[0] == 0
        assert sleeps == []
    else:
        # Attempt 1 (graceful) fails while identity still matches -> immediate hard-stop escalation
        # succeeds within the same admission pass without releasing the singleton lock.
        assert stopped == [(801, "child-birth-1", True), (801, "child-birth-1", False)]
        assert releases[0] == 0
        assert sleeps == []
    assert cleaned == [orphan_id]
    assert admitted_calls == [True]


@pytest.mark.parametrize("child_identity", ["reused", "dead", "unknown"])
def test_settle_orphaned_registration_children_refuses_nonmatching_child_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, child_identity: str,
) -> None:
    """Direct child-identity safety test for orphan recovery: reused, dead, and
    unknown child identities must never be signalled via stop_identity()."""
    from agent_dispatch import supervisor_source
    from agent_procutil import _daemon_instance_identity, daemon_instances

    registry = tmp_path / "registry"
    orphan_id = "f" * 32
    stopped: list[tuple[int, str, bool]] = []
    cleaned: list[str] = []
    monkeypatch.setattr(daemon_instances, "inspect_instances", lambda _root: [{
        "instance_id": orphan_id,
        "service": "agent-dispatch-registration",
        "state": "bound",
        "runtime_root": str(tmp_path / "versions" / "0.1.0-old" / ".venv" / "Lib" / "site-packages" / "agent_dispatch"),
        "launcher_pid": "700",
        "launcher_birth": "old-birth",
        "pid": "801",
        "birth": "child-birth-1",
    }])
    monkeypatch.setattr(
        _daemon_instance_identity, "identity_state",
        lambda pid, _birth: "dead" if pid == 700 else child_identity,
    )
    def fake_stop(pid: int, birth: str, timeout: float = 5.0, *, graceful: bool = False) -> bool:
        stopped.append((pid, birth, graceful))
        return True

    def fake_cleanup(receipt: Any, *, terminate: bool = False) -> Any:
        assert terminate is False
        cleaned.append(receipt.instance_id)
        return type("_R", (), {"status": "settled"})()

    monkeypatch.setattr(_daemon_instance_identity, "stop_identity", fake_stop)
    monkeypatch.setattr(daemon_instances, "cleanup_instance", fake_cleanup)
    admission = type("_A", (), {"root": tmp_path, "record": {"registry_root": str(registry)}})()
    settled = supervisor_source._settle_orphaned_registration_children(admission)
    assert stopped == []
    if child_identity == "unknown":
        assert settled is False
        assert cleaned == []
    else:
        assert settled is True
        assert cleaned == [orphan_id]


@pytest.mark.parametrize("child_identity", ["reused", "dead", "unknown"])
def test_retire_superseded_predecessor_refuses_mismatched_or_unknown_child_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, child_identity: str,
) -> None:
    """Child-termination safety test: reused, dead, or unknown child identities
    must never be signalled via stop_identity(), and unknown identity must leave
    retirement unconfirmed (returning False)."""
    from agent_dispatch import companion, source_start, supervisor_source
    from agent_procutil import _daemon_instance_identity, daemon_instances

    registry = tmp_path / "registry"
    child_id = "e" * 32
    stopped: list[tuple[int, str, bool]] = []
    cleaned: list[str] = []
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(
        supervisor_source, "read_prepared",
        lambda *_a, **_k: {"birth": "old-birth", "registry_root": str(registry)},
    )
    monkeypatch.setattr(daemon_instances, "inspect_instances", lambda _root: [{
        "instance_id": child_id,
        "service": "agent-dispatch-registration",
        "state": "running",
        "launcher_pid": "700",
        "launcher_birth": "old-birth",
        "pid": "801",
        "birth": "child-birth-1",
    }])
    monkeypatch.setattr(
        _daemon_instance_identity, "identity_state",
        lambda pid, _birth: "matching" if pid == 700 else child_identity,
    )
    monkeypatch.setattr(companion, "process_start_token", lambda _pid: "old-token")

    def fake_stop(pid: int, birth: str, timeout: float = 5.0, *, graceful: bool = False) -> bool:
        stopped.append((pid, birth, graceful))
        return True

    def fake_cleanup(receipt: Any, *, terminate: bool = False) -> Any:
        assert terminate is False
        cleaned.append(receipt.instance_id)
        return type("_R", (), {"status": "settled"})()

    monkeypatch.setattr(_daemon_instance_identity, "stop_identity", fake_stop)
    monkeypatch.setattr(daemon_instances, "cleanup_instance", fake_cleanup)

    result = supervisor_source.retire_superseded_predecessor(
        tmp_path, "supervisor:host:default", "0.1.0-old", 700, "old-token",
    )
    # Child PID 801 must NEVER be signalled on reused, dead, or unknown identity.
    assert stopped == [(700, "old-birth", True)]
    if child_identity == "unknown":
        assert result is False
        assert cleaned == []
    else:
        assert result is True
        assert cleaned == [child_id]


def test_settle_orphaned_registration_children_closes_prebind_reservation_against_late_admission(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A dead launcher leaving a PID-less pre-bind reservation must be atomically
    closed against late child admission before reporting settlement, and a child
    that bound its PID before the lock was acquired must be retired."""
    from agent_dispatch import supervisor_source
    from agent_procutil import _daemon_instance_identity, _daemon_instance_records, _daemon_instance_store
    from agent_procutil.daemon_instances import TEST_CONTEXT_ENV, DaemonInstanceSpec, reserve_instance

    monkeypatch.delenv(TEST_CONTEXT_ENV, raising=False)
    registry = tmp_path / "registry"
    spec = DaemonInstanceSpec(
        "agent-dispatch-registration", tmp_path, Path(__file__).resolve(),
        registry_root=registry,
    )
    receipt = reserve_instance(spec, environment={})
    # Rewrite launcher identity to a dead predecessor PID so orphan recovery selects it.
    with _daemon_instance_store._locked(receipt, wait_seconds=1) as path:
        record = _daemon_instance_store._read(path)
        record.update(launcher_pid="700", launcher_birth="old-birth")
        _daemon_instance_store._write(path, record)

    monkeypatch.setattr(_daemon_instance_identity, "identity_state", lambda _pid, _birth: "dead")
    admission = type("_A", (), {"root": tmp_path, "record": {"registry_root": str(registry)}})()
    assert supervisor_source._settle_orphaned_registration_children(admission) is True

    # A late child created before the predecessor died must now be refused admission.
    late_child = _daemon_instance_records.ProcessIdentity(pid=801, birth="late-child-birth")
    with pytest.raises(ValueError, match="admission refused"):
        _daemon_instance_records.admit_for_process(receipt, late_child)

    # Second scenario: child binds/admits its PID right before _close_prebind_reservation locks.
    receipt2 = reserve_instance(spec, environment={})
    with _daemon_instance_store._locked(receipt2, wait_seconds=1) as path:
        record2 = _daemon_instance_store._read(path)
        record2.update(launcher_pid="700", launcher_birth="old-birth", state="bound", pid="802", birth="bound-birth")
        _daemon_instance_store._write(path, record2)
    stopped: list[tuple[int, str, bool]] = []
    monkeypatch.setattr(
        _daemon_instance_identity, "identity_state",
        lambda pid, _birth: "matching" if pid == 802 else "dead",
    )

    def fake_stop(pid: int, birth: str, timeout: float = 5.0, *, graceful: bool = False) -> bool:
        stopped.append((pid, birth, graceful))
        return True

    monkeypatch.setattr(_daemon_instance_identity, "stop_identity", fake_stop)
    stale_snapshot = {
        "instance_id": receipt2.instance_id,
        "service": "agent-dispatch-registration",
        "state": "reserved",
        "pid": "",
        "birth": "",
    }
    assert supervisor_source._settle_registration_child_row(registry, stale_snapshot) is True
    assert stopped == [(802, "bound-birth", True)]


@pytest.mark.parametrize("after_stop", ["dead", "reused", "matching-escalates", "matching-fails", "unknown"])
def test_settle_registration_child_row_rechecks_identity_after_concurrent_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, after_stop: str,
) -> None:
    """When graceful stop fails: dead/reused settles without escalating; matching
    escalates once to identity-pinned hard stop (graceful=False); unknown refuses
    escalation and leaves retirement unconfirmed."""
    from agent_dispatch import supervisor_source
    from agent_procutil import _daemon_instance_identity, daemon_instances

    registry = tmp_path / "registry"
    child_id = "2" * 32
    post_graceful = "matching" if after_stop.startswith("matching") else after_stop
    states = iter(["matching", post_graceful, post_graceful])
    calls: list[bool] = []
    cleaned: list[str] = []
    monkeypatch.setattr(
        _daemon_instance_identity, "identity_state", lambda _pid, _birth: next(states),
    )

    def fake_stop(_pid: int, _birth: str, timeout: float = 5.0, *, graceful: bool = False) -> bool:
        calls.append(graceful)
        if not graceful and after_stop == "matching-escalates":
            return True
        return False

    monkeypatch.setattr(_daemon_instance_identity, "stop_identity", fake_stop)

    def fake_cleanup(receipt: Any, *, terminate: bool = False) -> Any:
        assert terminate is False
        cleaned.append(receipt.instance_id)
        return type("_R", (), {"status": "settled"})()

    monkeypatch.setattr(daemon_instances, "cleanup_instance", fake_cleanup)
    row = {
        "instance_id": child_id,
        "service": "agent-dispatch-registration",
        "state": "running",
        "pid": "801",
        "birth": "child-birth-1",
    }
    ok = supervisor_source._settle_registration_child_row(registry, row)
    if after_stop == "matching-escalates":
        assert ok is True
        assert calls == [True, False]
        assert cleaned == [child_id]
    elif after_stop == "matching-fails":
        assert ok is False
        assert calls == [True, False]
        assert cleaned == []
    elif after_stop in {"dead", "reused"}:
        assert ok is True
        assert calls == [True]
        assert cleaned == [child_id]
    else:
        assert ok is False
        assert calls == [True]
        assert cleaned == []


def test_stop_pinned_identity_handles_windows_timeout_expired_and_escalates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """On Windows, stop_identity() can raise subprocess.TimeoutExpired; both stop
    attempts must catch it so identity rechecking and hard-stop escalation still run."""
    import subprocess
    from agent_dispatch import supervisor_source_takeover as takeover
    from agent_procutil import _daemon_instance_identity

    calls: list[bool] = []
    monkeypatch.setattr(_daemon_instance_identity, "identity_state", lambda _pid, _birth: "matching")

    def fake_stop(_pid: int, _birth: str, timeout: float = 5.0, *, graceful: bool = False) -> bool:
        calls.append(graceful)
        if graceful:
            raise subprocess.TimeoutExpired(["python"], timeout)
        return True

    monkeypatch.setattr(_daemon_instance_identity, "stop_identity", fake_stop)
    assert takeover._stop_pinned_identity(801, "child-birth-1") is True
    assert calls == [True, False]


def test_child_retirement_respects_shared_takeover_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Child retirement must clamp waits to the shared takeover deadline and stop
    issuing new stop_identity() calls once the deadline expires."""
    import time
    from agent_dispatch import supervisor_source_takeover as takeover
    from agent_procutil import _daemon_instance_identity, daemon_instances

    registry = tmp_path / "registry"
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(daemon_instances, "inspect_instances", lambda _root: [
        {
            "instance_id": "3" * 32,
            "service": "agent-dispatch-registration",
            "state": "running",
            "launcher_pid": "700",
            "launcher_birth": "old-birth",
            "pid": "801",
            "birth": "child-birth-1",
        },
        {
            "instance_id": "4" * 32,
            "service": "agent-dispatch-registration",
            "state": "running",
            "launcher_pid": "700",
            "launcher_birth": "old-birth",
            "pid": "802",
            "birth": "child-birth-2",
        },
    ])
    monkeypatch.setattr(_daemon_instance_identity, "identity_state", lambda _pid, _birth: "matching")
    observed_calls: list[tuple[int, float, bool]] = []

    def slow_stop(pid: int, _birth: str, timeout: float = 5.0, *, graceful: bool = False) -> bool:
        observed_calls.append((pid, timeout, graceful))
        # Simulate consuming the entire remaining budget during the first child's stop.
        clock[0] += timeout
        return False

    monkeypatch.setattr(_daemon_instance_identity, "stop_identity", slow_stop)
    ok = takeover._retire_predecessor_registration_children(
        registry, 700, "old-birth", deadline=102.0,
    )
    assert ok is False
    # Only child 801's graceful stop ran, clamped to 2.0s (not 3.0s); once clock reached 102.0,
    # neither hard-stop escalation nor child 802 was signalled past the deadline.
    assert observed_calls == [(801, 2.0, True)]
