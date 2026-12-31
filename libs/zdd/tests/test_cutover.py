"""Tests for the active/passive cutover orchestrator (deploy.py)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn, cast

import pytest

from zdd import breadcrumb, routing
from zdd.conditional import ConditionalCutover
from zdd.cutover import CutoverOrchestrator


class FakeHandle:
    def __init__(self, pid: int = 4321) -> None:
        self.pid = pid
        self.terminated = False

    def terminate(self) -> None:
        self.terminated = True

    def poll(self) -> int | None:
        return None


class FakeClient:
    """Records calls; configurable drain outcome."""

    def __init__(self, base_url: str, registry: dict[str, FakeClient]) -> None:
        self.base_url = base_url
        self.registry = registry
        registry[base_url] = self
        self.calls: list[str] = []
        self.drain_result: dict[str, Any] = {
            "drained": True, "clean": True, "forced": False, "busy_sessions": [],
        }

    def health(self) -> dict[str, Any]:
        self.calls.append("health")
        return {"status": "ok"}

    def drain(self, *, timeout: float, poll: float, force: bool) -> dict[str, Any]:
        self.calls.append(f"drain(force={force})")
        return self.drain_result

    def undrain(self) -> dict[str, Any]:
        self.calls.append("undrain")
        return {"draining": False}

    def shutdown(self) -> dict[str, Any]:
        self.calls.append("shutdown")
        return {"shutting_down": True}

    def adopt_relay(self) -> dict[str, Any]:
        self.calls.append("adopt_relay")
        return {"adopted": True}


def _make(
    cfg_dir: Path, *, healthy_ports: set[int], registry: dict[str, FakeClient],
    spawned: list[int] | None = None, port: int = 9290,
    drain_result: dict[str, Any] | None = None, **options: Any,
) -> tuple[CutoverOrchestrator, FakeHandle]:
    """Build an orchestrator with controllable collaborators."""
    handle = FakeHandle()
    spawn_log = [] if spawned is None else spawned

    def spawn_passive(p: int) -> FakeHandle:
        spawn_log.append(p)
        # the new daemon "becomes healthy" only if its port is in healthy_ports
        return handle

    def health_check(host: str, p: int) -> bool:
        return p in healthy_ports

    def make_client(base_url: str) -> FakeClient:
        c = registry.get(base_url) or FakeClient(base_url, registry)
        if drain_result is not None and base_url.endswith(":9281"):
            c.drain_result = drain_result
        return c

    orch = CutoverOrchestrator(
        cfg_dir, bind="127.0.0.1", version="1.0.0",
        spawn_passive=spawn_passive,
        health_check=health_check,
        make_client=make_client,
        pick_free_port=lambda: port,
        sleep=lambda _s: None,
        clock=_fake_clock(),
        **options,
    )
    return orch, handle


def _fake_clock() -> Callable[[], float]:
    t = {"v": 0.0}

    def clock() -> float:
        t["v"] += 0.01
        return t["v"]

    return clock


def _read_table(cfg_dir: Path) -> dict[str, Any]:
    table = routing.read_table(cfg_dir)
    assert table is not None
    return table


def _read_breadcrumb(cfg_dir: Path) -> dict[str, Any]:
    record = breadcrumb.read_breadcrumb(cfg_dir)
    assert record is not None
    return record


# -- happy path: old daemon present, clean drain -----------------------------


@pytest.mark.parametrize("preserve", [False, True])
def test_raw_active_preservation_is_opt_in_and_keeps_legacy_healing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_birth: None, preserve: bool,
) -> None:
    import json

    previous = routing.Endpoint("127.0.0.1", 9281, 111, "old", 1, "1110")
    routing.routing_table_path(tmp_path).write_text(json.dumps({
        "version": 1, "active": None, "previous": previous.to_dict(),
    }))
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    monkeypatch.setattr(routing, "_pid_alive", lambda pid: True)
    selected: list[dict[str, Any] | None] = []

    def spawn(port: int) -> FakeHandle:
        selected.append(_read_table(tmp_path)["active"])
        return FakeHandle()
    orch, _handle = _make(
        tmp_path, healthy_ports={9290}, registry={}, preserve_raw_active=preserve,
        self_retirement=True, activate_successor=lambda endpoint: None,
        refuse_old=(lambda raw: None if raw is None else "raw active changed") if preserve else None,
    )
    orch.spawn_passive = spawn
    result = orch.run(health_timeout=1, drain_timeout=1)
    assert result.ok and result.committed
    if preserve:
        assert selected == [None]
    else:
        assert len(selected) == 1 and (active := selected[0]) is not None
        assert active["pid"] == previous.pid and active["port"] == previous.port
        assert active["process_start_time"] == previous.process_start_time


def test_raw_active_preservation_requires_cas_guard(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="publication refusal guard"):
        _make(tmp_path, healthy_ports={9290}, registry={}, preserve_raw_active=True)


@pytest.mark.parametrize("self_retirement", [False, True])
def test_committed_cleanup_failure_retains_witness_and_requires_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_birth: None, self_retirement: bool,
) -> None:
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    routing.publish_active(tmp_path, bind="127.0.0.1", port=9281, pid=111)
    unlink = Path.unlink
    path = breadcrumb.breadcrumb_path(tmp_path)

    def deny_cleanup(target: Path, *args: Any, **kwargs: Any) -> None:
        if target == path:
            raise PermissionError("fixture retained witness")
        return unlink(target, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny_cleanup)
    registry: dict[str, FakeClient] = {}
    orch, handle = _make(
        tmp_path, healthy_ports={9290, 9281}, registry=registry, self_retirement=self_retirement,
        activate_successor=(lambda endpoint: None) if self_retirement else None,
    )
    result = orch.run(health_timeout=1, drain_timeout=1)

    assert result.committed and not result.ok and not result.rolled_back
    assert result.error is not None and "retained; retry cleanup" in result.error
    assert not handle.terminated
    if not self_retirement:
        assert "shutdown" in registry["http://127.0.0.1:9281"].calls
    assert _read_table(tmp_path)["active"]["pid"] == handle.pid
    assert _read_breadcrumb(tmp_path)["state"] == "committed"
    monkeypatch.setattr(Path, "unlink", unlink)
    assert breadcrumb.clear_breadcrumb(tmp_path)


def test_cutover_happy_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    # An old active daemon exists on 9281.
    routing.publish_active(tmp_path, bind="127.0.0.1", port=9281, pid=111,
                           version="0.9")
    registry: dict[str, FakeClient] = {}
    orch, handle = _make(
        tmp_path, healthy_ports={9290, 9281}, registry=registry,
        port=9290,
    )
    res = orch.run(health_timeout=1, drain_timeout=1)
    assert res.ok is True
    assert res.committed is True
    assert res.rolled_back is False
    assert res.new_port == 9290
    assert res.old_endpoint is not None and res.old_endpoint.port == 9281
    # Old daemon was drained then shut down; new adopted the relay.
    old_client = registry["http://127.0.0.1:9281"]
    assert "drain(force=False)" in old_client.calls
    assert "shutdown" in old_client.calls
    new_client = registry["http://127.0.0.1:9290"]
    assert "adopt_relay" in new_client.calls
    # Routing table now points at the new port.
    table = _read_table(tmp_path)
    assert table["active"]["port"] == 9290
    assert table["previous"]["port"] == 9281


# -- new daemon never becomes healthy -> rollback ----------------------------

@pytest.fixture
def native_birth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda pid: str(pid * 10))


def test_self_retirement_commits_without_calling_the_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_birth: None,
) -> None:
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    routing.publish_active(tmp_path, bind="127.0.0.1", port=9281, pid=111)
    registry: dict[str, FakeClient] = {}
    promoted: list[int] = []

    def activate(endpoint: routing.Endpoint) -> None:
        assert _read_table(tmp_path)["active"]["port"] == endpoint.port
        promoted.append(endpoint.port)

    orch, handle = _make(
        tmp_path, healthy_ports={9290}, registry=registry,
        self_retirement=True, activate_successor=activate,
    )
    result = orch.run(health_timeout=1, drain_timeout=0)
    assert result.ok and result.committed and not result.rolled_back
    assert result.retirement_pending and not result.retirement_confirmed
    assert result.to_dict()["retirement_pending"] is True
    assert promoted == [9290] and registry == {}
    assert not handle.terminated
    assert breadcrumb.read_breadcrumb(tmp_path) is None

    following, next_handle = _make(
        tmp_path, healthy_ports={9291}, registry=registry, port=9291,
        self_retirement=True, activate_successor=activate,
    )
    next_handle.pid = 4322
    replaced = following.run(health_timeout=1, drain_timeout=0)
    assert replaced.ok and replaced.committed and replaced.retirement_pending
    assert promoted == [9290, 9291] and registry == {}
    assert _read_table(tmp_path)["active"]["pid"] == next_handle.pid
    assert not handle.terminated and not next_handle.terminated


@pytest.mark.parametrize("retired", [False, True])
def test_required_predecessor_retirement_preserves_committed_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_birth: None, retired: bool,
) -> None:
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    old = routing.publish_active(
        tmp_path, bind="127.0.0.1", port=9281, pid=111, version="0.9", process_start_time="1110",
    )
    calls: list[routing.Endpoint] = []

    def retire(endpoint: routing.Endpoint) -> dict[str, Any]:
        calls.append(endpoint)
        return {"exit_confirmed": retired}

    orch, handle = _make(
        tmp_path, healthy_ports={9290}, registry={}, expected_old=old, refuse_old=lambda _raw: None,
        self_retirement=True, activate_successor=lambda _endpoint: None,
        retire_failed_predecessor=retire, require_predecessor_retirement=True,
    )
    result = orch.run(health_timeout=1, drain_timeout=1)
    assert calls == [old]
    assert result.committed and not result.rolled_back and not handle.terminated
    assert result.ok is retired
    assert result.retirement_confirmed is retired
    assert _read_table(tmp_path)["active"]["pid"] == handle.pid
    pending = breadcrumb.read_breadcrumb(tmp_path)
    if retired:
        assert pending is None
    else:
        assert pending is not None and pending["state"] == "committed"


def test_self_retirement_activation_failure_never_disposes_a_promoted_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_birth: None,
) -> None:
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    routing.publish_active(tmp_path, bind="127.0.0.1", port=9281, pid=111)
    registry: dict[str, FakeClient] = {}

    def activate(_endpoint: routing.Endpoint) -> None:
        raise RuntimeError("successor refused promotion")

    orch, handle = _make(
        tmp_path, healthy_ports={9281, 9290}, registry=registry,
        self_retirement=True, activate_successor=activate,
    )
    result = orch.run(health_timeout=1)
    assert not result.ok and result.committed
    assert not result.rolled_back and not handle.terminated
    assert _read_table(tmp_path)["active"]["port"] == 9290
    assert registry.get("http://127.0.0.1:9281") is None
    record = _read_breadcrumb(tmp_path)
    assert record["state"] == "committed"
    assert record["old"]["pid"] == 111


def test_post_promotion_requires_serving_not_merely_passive_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_birth: None,
) -> None:
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    routing.publish_active(tmp_path, bind="127.0.0.1", port=9281, pid=111)
    orch, handle = _make(
        tmp_path, healthy_ports={9290}, registry={},
        self_retirement=True, activate_successor=lambda endpoint: None,
        serving_health_check=lambda host, port: False,
    )
    result = orch.run(health_timeout=0.1)
    assert result.committed and not result.ok and not handle.terminated
    assert _read_breadcrumb(tmp_path)["state"] == "committed"


def test_self_retirement_captures_native_birth_after_passive_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda pid: str(pid * 10))
    routing.publish_active(tmp_path, bind="127.0.0.1", port=9281, pid=111)
    phase = "before-health"
    observations: list[tuple[str, str | None]] = []
    promoted: list[routing.Endpoint] = []
    orch, handle = _make(
        tmp_path, healthy_ports={9290}, registry={},
        self_retirement=True, activate_successor=promoted.append,
    )

    def birth(pid: int) -> str | None:
        if pid != handle.pid:
            return str(pid * 10)
        token = None if phase == "before-health" else "43210"
        observations.append((phase, token))
        return token

    def health(host: str, port: int) -> bool:
        nonlocal phase
        phase = "after-health"
        return True

    publish = routing.publish_active

    def publish_with_baseline(*args: Any, **kwargs: Any) -> routing.Endpoint:
        nonlocal phase
        assert _read_breadcrumb(tmp_path)["new_process_start_time"] == "43210"
        assert kwargs["process_start_time"] == "43210"
        phase = "publication"
        return publish(*args, **kwargs)

    monkeypatch.setattr("zdd.diagnostics.process_start_time", birth)
    monkeypatch.setattr(routing, "publish_active", publish_with_baseline)
    orch.health_check = health
    result = orch.run(health_timeout=1, drain_timeout=0)

    assert result.ok and result.committed
    assert observations[:3] == [
        ("before-health", None), ("after-health", "43210"), ("publication", "43210"),
    ]
    active = routing.Endpoint.from_dict(_read_table(tmp_path)["active"])
    assert active is not None
    assert promoted == [active]
    assert active.pid == handle.pid and active.process_start_time == "43210"


def test_self_retirement_refuses_birth_changed_at_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda pid: str(pid * 10))
    routing.publish_active(tmp_path, bind="127.0.0.1", port=9281, pid=111)
    before = routing.routing_table_path(tmp_path).read_bytes()
    promoted: list[routing.Endpoint] = []
    orch, handle = _make(
        tmp_path, healthy_ports={9290}, registry={},
        self_retirement=True, activate_successor=promoted.append,
    )
    publish = routing.publish_active
    rechecked = []

    def changed_birth(pid: int) -> str:
        rechecked.append(pid)
        return "99999" if pid == handle.pid else str(pid * 10)

    def publish_after_birth_change(*args: Any, **kwargs: Any) -> routing.Endpoint:
        assert kwargs["process_start_time"] == "43210"
        monkeypatch.setattr("zdd.diagnostics.process_start_time", changed_birth)
        return publish(*args, **kwargs)

    monkeypatch.setattr(routing, "publish_active", publish_after_birth_change)
    result = orch.run(health_timeout=1, drain_timeout=0)

    assert not result.ok and not result.committed
    assert result.error is not None and "process identity changed before publication" in result.error
    assert handle.pid in rechecked and promoted == []
    assert routing.routing_table_path(tmp_path).read_bytes() == before


@pytest.mark.parametrize("self_retirement", [False, True])
@pytest.mark.parametrize(
    "state, marker",
    [
        ("started", True), ("flipped", True), ("committed", True),
        ("publication-uncertain", True), ("rolled_back", "true"),
    ],
)
def test_next_install_preserves_pending_self_retirement_witness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_birth: None,
    state: str, marker: bool | str, self_retirement: bool,
) -> None:
    import json

    routing.publish_active(tmp_path, bind="127.0.0.1", port=9281, pid=111)
    record = breadcrumb.write_breadcrumb(
        tmp_path, state=state, old={"bind": "127.0.0.1", "port": 9281, "pid": 111},
        new_port=9290, new_pid=4321, new_process_start_time="43210",
        self_retirement=True,
    )
    record["self_retirement"] = marker
    path = breadcrumb.breadcrumb_path(tmp_path)
    path.write_text(json.dumps(record), encoding="utf-8")
    before = path.read_bytes()
    route_before = routing.routing_table_path(tmp_path).read_bytes()
    spawned: list[int] = []
    registry: dict[str, FakeClient] = {}

    def forbidden(*args: Any, **kwargs: Any) -> NoReturn:
        pytest.fail("pending resident completion must not trigger recovery or overwrite")

    monkeypatch.setattr(breadcrumb, "recover_stale_cutover", forbidden)
    monkeypatch.setattr(breadcrumb, "reap_abandoned_passive", forbidden)
    monkeypatch.setattr(breadcrumb, "write_breadcrumb", forbidden)
    monkeypatch.setattr(routing, "reap_stale_active", forbidden)
    monkeypatch.setattr(routing, "publish_active", forbidden)
    orch, handle = _make(
        tmp_path, healthy_ports={9291}, registry=registry, spawned=spawned,
        port=9291, self_retirement=self_retirement,
        activate_successor=forbidden if self_retirement else None,
    )
    result = orch.run(health_timeout=1, drain_timeout=0)

    assert not result.ok and not result.committed and not result.rolled_back
    assert result.error is not None and "resident completion" in result.error
    assert spawned == [] and registry == {} and not handle.terminated
    assert path.read_bytes() == before
    assert routing.routing_table_path(tmp_path).read_bytes() == route_before


@pytest.mark.parametrize("recovery_write_fails", [False, True])
def test_self_retirement_publication_is_irreversible_before_flipped_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    recovery_write_fails: bool, native_birth: None,
) -> None:
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    routing.publish_active(tmp_path, bind="127.0.0.1", port=9281, pid=111)
    write = breadcrumb.write_breadcrumb

    def fail_after_publication(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if kwargs["state"] == "flipped" or recovery_write_fails and kwargs["state"] == "committed":
            raise OSError("post-publication record failure")
        return write(*args, **kwargs)

    monkeypatch.setattr(breadcrumb, "write_breadcrumb", fail_after_publication)
    orch, handle = _make(
        tmp_path, healthy_ports={9290}, registry={},
        self_retirement=True, activate_successor=lambda endpoint: None,
    )
    result = orch.run(health_timeout=1)
    assert result.committed and not result.ok and not result.rolled_back
    assert result.retirement_pending and not result.retirement_confirmed
    assert result.to_dict()["retirement_pending"] is True
    assert not handle.terminated
    assert _read_table(tmp_path)["active"]["pid"] == handle.pid
    assert result.error is not None and "record failure" in result.error


@pytest.mark.parametrize("visible", [False, True])
def test_self_retirement_uncertain_storage_reports_only_proven_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_birth: None, visible: bool,
) -> None:
    from zdd import routing_persistence

    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    routing.publish_active(tmp_path, bind="127.0.0.1", port=9281, pid=111)
    old = routing.read_active_endpoint(tmp_path)
    assert old is not None
    promoted: list[routing.Endpoint] = []
    orch, handle = _make(
        tmp_path, healthy_ports={9290}, registry={},
        expected_old=old, refuse_old=lambda raw: None,
        self_retirement=True, activate_successor=promoted.append,
    )
    write = routing_persistence.write

    def uncertain(path: Path, data: dict[str, Any], *, private: bool = False) -> None:
        if path == routing.routing_table_path(tmp_path) and (
            data.get("active", {}).get("pid") == handle.pid
            if visible else any(
                entry["pid"] == handle.pid
                for entry in data.get("publication_history", {}).get("entries", [])
            )
        ):
            write(path, data, private=private)
            raise routing_persistence.PublicationCommitUncertain("durability unconfirmed")
        write(path, data, private=private)

    monkeypatch.setattr(routing_persistence, "write", uncertain)
    result = orch.run(health_timeout=1)

    assert result.publication_uncertain and not result.ok and not result.rolled_back
    assert result.committed is visible
    assert result.retirement_pending is visible
    assert not result.retirement_confirmed and not handle.terminated and promoted == []
    active = _read_table(tmp_path)["active"]
    assert active["pid"] == (handle.pid if visible else old.pid)
    record = _read_breadcrumb(tmp_path)
    assert record["state"] == "publication-uncertain"
    assert record["old"] == old.to_dict() and record["new_pid"] == handle.pid


def test_expected_native_predecessor_exit_before_selection_preserves_caller_custody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_birth: None,
) -> None:
    from zdd.cutover_lock import CutoverLock
    import time

    routing.publish_active(tmp_path, bind="127.0.0.1", port=9281, pid=111)
    expected = routing.Endpoint.from_dict(_read_table(tmp_path)["active"])
    witness = routing.publication_witness(tmp_path, deadline=time.monotonic() + 5)
    before = routing.routing_table_path(tmp_path).read_bytes()
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: False)
    monkeypatch.setattr(routing, "_pid_alive", lambda pid: False)
    pending = {"reservation": "caller-owned"}
    promoted: list[routing.Endpoint] = []
    orch, handle = _make(
        tmp_path, healthy_ports={9290}, registry={},
        expected_old=expected, refuse_old=lambda raw: None,
        self_retirement=True, activate_successor=promoted.append,
    )

    def spawn(port: int) -> FakeHandle:
        pending.pop("reservation")
        return handle

    orch.spawn_passive = spawn
    lock = CutoverLock(tmp_path)
    with lock:
        result = orch.run(health_timeout=1, held_lock=lock)
        assert lock.held
    assert not result.ok and not result.committed and not result.retirement_pending
    assert not result.rolled_back and not handle.terminated and promoted == []
    assert result.error is not None and "selected predecessor differs" in result.error
    assert pending == {"reservation": "caller-owned"}
    assert routing.routing_table_path(tmp_path).read_bytes() == before
    assert routing.publication_witness(tmp_path, deadline=time.monotonic() + 5) == witness
    assert breadcrumb.read_breadcrumb(tmp_path) is None


def test_rollback_when_new_unhealthy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    routing.publish_active(tmp_path, bind="127.0.0.1", port=9281, pid=111)
    registry: dict[str, FakeClient] = {}
    # 9290 is NOT in healthy_ports -> health probe never passes.
    orch, handle = _make(
        tmp_path, healthy_ports={9281}, registry=registry,
        port=9290,
    )
    res = orch.run(health_timeout=0.1, drain_timeout=1, poll=0.01)
    assert res.ok is False
    assert res.rolled_back is True
    assert handle.terminated is True
    # Route never moved off the old daemon.
    assert _read_table(tmp_path)["active"]["port"] == 9281
    # We never drained the old daemon (only health/undrain during rollback).
    old_client = registry.get("http://127.0.0.1:9281")
    if old_client is not None:
        assert not any(c.startswith("drain(") for c in old_client.calls)
    # #5195: the rolled-back breadcrumb still names the passive's own pid, so
    # a caller that also wants reap_abandoned_passive's backstop can find it
    # even though _rollback already terminated it in-process here.
    record = breadcrumb.read_breadcrumb(tmp_path)
    assert record is not None
    assert record["new_pid"] == handle.pid


def test_breadcrumb_records_new_pid_immediately_after_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#5195: if the orchestrator process dies right after spawn_passive
    returns (before the health gate even starts), the breadcrumb must already
    carry the passive's pid -- not just the port -- so a later
    reap_abandoned_passive pass can find and retire it."""
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    registry: dict[str, FakeClient] = {}
    seen_mid_flight: dict[str, dict[str, Any] | None] = {}

    handle = FakeHandle(pid=9999)

    def spawn_passive(port: int) -> FakeHandle:
        return handle

    def health_check(host: str, port: int) -> bool:
        # Capture the breadcrumb the instant the health gate is consulted --
        # simulates a crash immediately after spawn, before health passes.
        seen_mid_flight["record"] = breadcrumb.read_breadcrumb(tmp_path)
        return False

    orch = CutoverOrchestrator(
        tmp_path, bind="127.0.0.1", version="1.0.0",
        spawn_passive=spawn_passive,
        health_check=health_check,
        make_client=lambda base_url: registry.setdefault(
            base_url, FakeClient(base_url, registry)
        ),
        pick_free_port=lambda: 9290,
        sleep=lambda _s: None,
        clock=_fake_clock(),
    )
    orch.run(health_timeout=0.05, drain_timeout=1, poll=0.01)
    record = seen_mid_flight["record"]
    assert record is not None
    assert record["new_pid"] == 9999
    assert record["state"] == "started"


# -- drain times out, no force -> rollback (route restored) ------------------


def test_rollback_when_drain_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    routing.publish_active(tmp_path, bind="127.0.0.1", port=9281, pid=111)
    registry: dict[str, FakeClient] = {}
    incomplete = {"drained": False, "clean": False, "forced": False,
                  "busy_sessions": ["s1"]}
    orch, handle = _make(
        tmp_path, healthy_ports={9290, 9281}, registry=registry,
        port=9290, drain_result=incomplete,
    )
    res = orch.run(health_timeout=1, drain_timeout=0.1)
    assert res.ok is False
    assert res.committed is False
    assert res.rolled_back is True
    assert handle.terminated is True
    old_client = registry["http://127.0.0.1:9281"]
    assert "shutdown" not in old_client.calls  # never retired the old daemon
    assert "undrain" in old_client.calls        # drain gate released on rollback
    # Route restored to the old daemon.
    assert _read_table(tmp_path)["active"]["port"] == 9281


# -- drain times out WITH force -> proceeds ----------------------------------


def test_force_proceeds_through_incomplete_drain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    routing.publish_active(tmp_path, bind="127.0.0.1", port=9281, pid=111)
    registry: dict[str, FakeClient] = {}
    forced = {"drained": True, "clean": False, "forced": True,
              "busy_sessions": ["s1"]}
    orch, handle = _make(
        tmp_path, healthy_ports={9290, 9281}, registry=registry,
        port=9290, drain_result=forced,
    )
    res = orch.run(health_timeout=1, drain_timeout=0.1, force=True)
    assert res.ok is True
    assert res.committed is True
    assert "shutdown" in registry["http://127.0.0.1:9281"].calls
    assert _read_table(tmp_path)["active"]["port"] == 9290


# -- cold start: no prior active daemon --------------------------------------


def test_cold_start_no_old_daemon(tmp_path: Path) -> None:
    registry: dict[str, FakeClient] = {}
    orch, handle = _make(
        tmp_path, healthy_ports={9290}, registry=registry,
        port=9290,
    )
    res = orch.run(health_timeout=1, drain_timeout=1)
    assert res.ok is True
    assert res.committed is True
    assert res.old_endpoint is None
    assert _read_table(tmp_path)["active"]["port"] == 9290


def test_base_url_brackets_ipv6_bind(tmp_path: Path) -> None:
    """Regression test: an orchestrator bound to a wildcard IPv6 address
    (client_host "::1") must bracket it when forming the client base URL --
    unbracketed ("http://::1:1234") is not a valid URL and breaks
    make_client()/urlparse on the host's own colons."""
    orch = CutoverOrchestrator(
        tmp_path, bind="::", version="1.0.0",
        spawn_passive=lambda p: FakeHandle(),
        health_check=lambda host, p: True,
        make_client=lambda base_url: FakeClient(base_url, {}),
        pick_free_port=lambda: 9290,
        sleep=lambda _s: None,
        clock=_fake_clock(),
    )
    assert orch._base_url(9290) == "http://[::1]:9290"


# -- drain RAISES after the flip, old daemon now dead -> commit forward -------


def test_commit_forward_when_old_dies_during_drain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """If the old daemon becomes unreachable after the route flips, rollback must
    NOT kill the healthy new daemon (that would strand all clients). It commits
    forward to the new daemon instead."""
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    routing.publish_active(tmp_path, bind="127.0.0.1", port=9281, pid=111)
    registry: dict[str, FakeClient] = {}

    # old (9281) is healthy at spawn/flip time but DEAD by rollback time.
    state = {"old_alive": True}

    def health_check(host: str, p: int) -> bool:
        if p == 9281:
            return state["old_alive"]
        return p == 9290

    class RaisingClient(FakeClient):
        def drain(self, *, timeout: float, poll: float, force: bool) -> dict[str, Any]:
            self.calls.append("drain")
            state["old_alive"] = False  # old crashes mid-drain
            raise ConnectionError("old daemon gone")

    def make_client(base_url: str) -> FakeClient:
        if base_url.endswith(":9281"):
            return registry.get(base_url) or RaisingClient(base_url, registry)
        return registry.get(base_url) or FakeClient(base_url, registry)

    handle = FakeHandle()
    orch = CutoverOrchestrator(
        tmp_path, bind="127.0.0.1", version="1.0.0",
        spawn_passive=lambda p: handle,
        health_check=health_check, make_client=make_client,
        pick_free_port=lambda: 9290, sleep=lambda _s: None, clock=_fake_clock(),
    )
    res = orch.run(health_timeout=1, drain_timeout=1)
    assert res.ok is True
    assert res.committed is True
    assert res.rolled_back is False
    assert handle.terminated is False  # the healthy new daemon was NOT killed
    # Route stays on the new daemon.
    assert _read_table(tmp_path)["active"]["port"] == 9290


# -- drain RAISES but old still alive -> rollback restores old ---------------


def test_rollback_to_old_when_old_alive_and_drain_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routing, "_listening", lambda *a, **k: True)
    routing.publish_active(tmp_path, bind="127.0.0.1", port=9281, pid=111)
    registry: dict[str, FakeClient] = {}

    class RaisingClient(FakeClient):
        def drain(self, *, timeout: float, poll: float, force: bool) -> dict[str, Any]:
            self.calls.append("drain")
            raise ConnectionError("transient blip")

    def health_check(host: str, p: int) -> bool:
        return p in (9281, 9290)  # old stays alive

    def make_client(base_url: str) -> FakeClient:
        if base_url.endswith(":9281"):
            return registry.get(base_url) or RaisingClient(base_url, registry)
        return registry.get(base_url) or FakeClient(base_url, registry)

    handle = FakeHandle()
    orch = CutoverOrchestrator(
        tmp_path, bind="127.0.0.1", version="1.0.0",
        spawn_passive=lambda p: handle,
        health_check=health_check, make_client=make_client,
        pick_free_port=lambda: 9290, sleep=lambda _s: None, clock=_fake_clock(),
    )
    res = orch.run(health_timeout=1, drain_timeout=1)
    assert res.ok is False
    assert res.rolled_back is True
    assert handle.terminated is True  # new daemon torn down
    # Route restored to the old (still-alive) daemon.
    assert _read_table(tmp_path)["active"]["port"] == 9281


# -- cutover-wide serialization (effort agent-bridge-unified-zdd-cutover,
# Phase 2: two concurrent invocations must never race the same breadcrumb/
# routing state) -------------------------------------------------------------


def test_run_refuses_once_the_wait_budget_is_exhausted(tmp_path: Path) -> None:
    from zdd.cutover_lock import CutoverLock

    registry: dict[str, FakeClient] = {}
    orch, _handle = _make(tmp_path, healthy_ports={9290}, registry=registry)

    held = CutoverLock(tmp_path)
    held.acquire()
    try:
        # A small explicit lock_timeout keeps this test fast; run() still
        # *waits* (does not refuse instantly) -- see
        # test_run_waits_for_a_contended_lock_then_succeeds for the case
        # where the holder releases before the budget is exhausted.
        res = orch.run(health_timeout=1, drain_timeout=1, lock_timeout=0.3)
    finally:
        held.release()

    assert res.ok is False
    assert res.rolled_back is False
    assert res.committed is False
    assert "already in progress" in (res.error or "")
    # Refused before ever touching the routing table.
    assert routing.read_active_endpoint(tmp_path) is None


@pytest.mark.parametrize("stage", ["reap", "witness", "breadcrumb", "publication", "unguarded-publication"])
def test_run_bounds_routing_authority_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    import threading
    import time

    held, release = threading.Event(), threading.Event()
    holder: threading.Thread | None = None

    def hold() -> None:
        with routing.routing_lock(tmp_path, deadline=time.monotonic() + 2):
            held.set()
            release.wait(10)

    def contend() -> None:
        nonlocal holder
        if holder is None:
            holder = threading.Thread(target=hold)
            holder.start()
            assert held.wait(2)

    if stage == "reap":
        original_reap = routing.reap_stale_active

        def reap(*args: Any, **kwargs: Any) -> dict[str, Any]:
            contend()
            return original_reap(*args, **kwargs)

        monkeypatch.setattr(routing, "reap_stale_active", reap)
    elif stage == "witness":
        original_witness = routing.publication_witness

        def witness(*args: Any, **kwargs: Any) -> str:
            contend()
            return original_witness(*args, **kwargs)

        monkeypatch.setattr(routing, "publication_witness", witness)
    elif stage == "breadcrumb":
        original_write = breadcrumb.write_breadcrumb

        def write(*args: Any, **kwargs: Any) -> dict[str, Any]:
            contend()
            return original_write(*args, **kwargs)

        monkeypatch.setattr(breadcrumb, "write_breadcrumb", write)
    elif stage == "publication":
        original_guarded = routing.publish_active_with_previous_guarded

        def publish_guarded(*args: Any, **kwargs: Any) -> tuple[routing.Endpoint, routing.Endpoint | None]:
            contend()
            return original_guarded(*args, **kwargs)

        monkeypatch.setattr(routing, "publish_active_with_previous_guarded", publish_guarded)
    else:
        original_publish = routing.publish_active

        def publish(*args: Any, **kwargs: Any) -> routing.Endpoint:
            contend()
            return original_publish(*args, **kwargs)

        monkeypatch.setattr(routing, "publish_active", publish)

    orch, handle = _make(
        tmp_path, healthy_ports={9290}, registry={}, routing_lock_timeout=0.15,
        refuse_old=None if stage in ("reap", "unguarded-publication") else lambda _raw: None,
    )
    monkeypatch.setattr(handle, "poll", lambda: 0 if handle.terminated else None)
    started = time.monotonic()
    try:
        result = orch.run(health_timeout=1, drain_timeout=1, lock_timeout=1)
        elapsed = time.monotonic() - started
    finally:
        release.set()
        if holder is not None:
            holder.join(timeout=2)
    assert holder is not None and not holder.is_alive()
    assert result.ok is False
    assert elapsed < 2


@pytest.mark.parametrize("timeout", [-1, float("nan"), True])
def test_run_rejects_invalid_routing_wait_budget(tmp_path: Path, timeout: float) -> None:
    with pytest.raises(ValueError, match="routing.*timeout"):
        _make(tmp_path, healthy_ports={9290}, registry={}, routing_lock_timeout=timeout)


def test_run_bounds_routing_wait_during_guarded_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import threading
    import time
    from zdd import diagnostics

    monkeypatch.setattr(routing, "_listening", lambda *_args, **_kwargs: True)
    birth = diagnostics.process_start_time(os.getpid())
    old = routing.publish_active(
        tmp_path, bind="127.0.0.1", port=9281, pid=os.getpid(),
        version="0.9", process_start_time=birth,
    )
    held, release = threading.Event(), threading.Event()
    holder: threading.Thread | None = None
    original = routing.publish_active_with_previous_guarded
    calls = 0

    def hold() -> None:
        with routing.routing_lock(tmp_path, deadline=time.monotonic() + 2):
            held.set()
            release.wait(10)

    def publish(*args: Any, **kwargs: Any) -> tuple[routing.Endpoint, routing.Endpoint | None]:
        nonlocal calls, holder
        calls += 1
        if calls == 2:
            holder = threading.Thread(target=hold)
            holder.start()
            assert held.wait(2)
        return original(*args, **kwargs)

    monkeypatch.setattr(routing, "publish_active_with_previous_guarded", publish)
    orch, handle = _make(
        tmp_path, healthy_ports={9281, 9290}, registry={},
        expected_old=old, refuse_old=lambda _raw: None, routing_lock_timeout=0.15,
        drain_result={"drained": False, "clean": False, "forced": False, "busy_sessions": []},
    )
    handle.pid = os.getpid()
    monkeypatch.setattr(handle, "poll", lambda: 0 if handle.terminated else None)
    started = time.monotonic()
    try:
        result = orch.run(health_timeout=1, drain_timeout=1, lock_timeout=1)
        elapsed = time.monotonic() - started
    finally:
        release.set()
        if holder is not None:
            holder.join(timeout=2)
    assert holder is not None and not holder.is_alive()
    assert not result.ok and not result.rolled_back
    assert elapsed < 2


def test_conditional_cutover_keeps_its_own_routing_budget(tmp_path: Path) -> None:
    orch, _handle = _make(tmp_path, healthy_ports={9290}, registry={}, routing_lock_timeout=0.1)
    result = orch.run(conditional=cast(ConditionalCutover, object()))
    assert not result.ok
    assert result.error is not None and "conditional cutover owns its routing timeout" in result.error


def test_run_waits_for_a_contended_lock_then_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A legitimate back-to-back trigger (a fast second update superseding a
    first still in flight) must succeed once the first releases the lock --
    not be flatly refused. This is the exact shape of
    worktree-manager's mux-daemon-cutover convergence flow."""
    import threading
    from zdd.cutover_lock import CutoverLock, CutoverLockedError

    registry: dict[str, FakeClient] = {}
    orch, _handle = _make(tmp_path, healthy_ports={9290}, registry=registry)

    held = CutoverLock(tmp_path)
    acquired = threading.Event()
    release = threading.Event()

    def hold_until_contention() -> None:
        with held:
            acquired.set()
            assert release.wait(timeout=5)

    holder = threading.Thread(target=hold_until_contention)
    holder.start()
    acquire = CutoverLock._try_acquire

    def observe_contention(lease: CutoverLock) -> None:
        try:
            acquire(lease)
        except CutoverLockedError:
            release.set()
            raise

    monkeypatch.setattr(CutoverLock, "_try_acquire", observe_contention)
    try:
        assert acquired.wait(timeout=2)
        res = orch.run(health_timeout=1, drain_timeout=1, lock_timeout=5.0)
        assert res.ok is True
    finally:
        release.set()
        holder.join(timeout=2)
    assert not holder.is_alive()


def test_run_releases_lock_after_completion(tmp_path: Path) -> None:
    from zdd.cutover_lock import CutoverLock, lock_path

    registry: dict[str, FakeClient] = {}
    orch, _handle = _make(tmp_path, healthy_ports={9290}, registry=registry)
    res = orch.run(health_timeout=1, drain_timeout=1)
    assert res.ok is True

    # The lock is free again -- a second cutover attempt can proceed.
    contender = CutoverLock(tmp_path)
    contender.acquire()
    try:
        assert contender.held
        assert lock_path(tmp_path).exists()
    finally:
        contender.release()
