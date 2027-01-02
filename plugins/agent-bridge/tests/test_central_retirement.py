"""Bounded predecessor retirement must never become a session-tree kill."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from dataclasses import replace
import json
from pathlib import Path
import os
import sys
import textwrap
import time
from types import ModuleType, SimpleNamespace
from typing import Any, Protocol
from unittest.mock import AsyncMock, Mock
import urllib.request

import pytest
from fastapi import FastAPI

from zdd import diagnostics, process_exit, routing
from zdd.routing import Endpoint


class FixtureClient(Protocol):
    def __init__(self, endpoint: Endpoint) -> None: ...
    def health(self) -> dict[str, Any]: ...
    def shutdown(self) -> dict[str, Any]: ...


Generations = tuple[
    Path, Endpoint, Endpoint, type[FixtureClient], list[str | tuple[str, float]],
]


@pytest.fixture
def generations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generations:
    from agent_bridge import __main__ as core, service_process_cli
    from agent_procutil import _daemon_instance_identity, process_retirement

    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_: False)
    old = routing.publish_active(
        tmp_path, bind="127.0.0.1", port=41001, pid=101, version="old",
        process_start_time="101",
    )
    new, _ = routing.publish_active_with_previous(
        tmp_path, bind="127.0.0.1", port=41002, pid=202, version="new",
        process_start_time="202", demote_existing=True,
    )
    calls: list[str | tuple[str, float]] = []

    def open_successor(pid: int, start_time: str) -> process_exit.ProcessExitReference:
        assert pid in (202, 303) and start_time == str(pid)
        return process_exit.ProcessExitReference(pid, start_time, lambda _: False, lambda: None)

    monkeypatch.setattr(process_exit, "open_process", open_successor)

    class Pin:
        def __init__(self, pid: int, birth: str) -> None:
            assert pid in (101, 202) and birth == f"native:{pid}"
            self.signaled = False

        def __enter__(self) -> Pin:
            calls.append("pin")
            return self

        def __exit__(self, *_: object) -> None:
            calls.append("close")

        def exited(self, timeout: float = 0) -> bool:
            calls.append(("wait", timeout))
            return self.signaled

        def request_termination(self) -> None:
            calls.append("request-central")
            self.signaled = True

        def terminate(self, timeout: float = 5) -> None:
            calls.append(("terminate-central", timeout))

    monkeypatch.setattr(process_retirement, "PinnedProcess", Pin)
    monkeypatch.setattr(_daemon_instance_identity, "birth_identity", lambda pid: f"native:{pid}")
    monkeypatch.setattr(service_process_cli, "_pid_is_agent_bridge", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        core, "_force_kill_agent_bridge_tree",
        lambda *_: pytest.fail("session/transport trees are not retirement targets"),
    )

    class Client:
        def __init__(self, endpoint: Endpoint) -> None:
            self.endpoint = endpoint

        def health(self) -> dict[str, Any]:
            assert self.endpoint == new
            return {
                "status": "ok", "ready": True, "service": "agent-bridge",
                "slot": {"pid": new.pid, "role": "active", "active": new.to_dict()},
            }

        def shutdown(self) -> dict[str, Any]:
            pytest.fail("unfenced predecessor HTTP shutdown is not permitted")

    return tmp_path, old, new, Client, calls


def test_unresponsive_predecessor_is_forced_through_native_central_pin(generations: Generations) -> None:
    from agent_bridge.central_retirement import retire_predecessor

    root, old, new, client, calls = generations
    outcome = retire_predecessor(root, old, new, make_client=client)
    assert outcome == {"exit_confirmed": True, "forced": True}
    assert calls == [
        "pin", ("wait", 0), ("wait", 5.0),
        ("terminate-central", 5.0), "close",
    ]


@pytest.mark.parametrize("retained", [False, True])
def test_ordinary_deploy_does_not_promote_older_route_over_crashed_writer_custody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retained: bool,
) -> None:
    from agent_bridge import retirement_store
    from agent_bridge.db import Database
    from agent_bridge.routing_state import RetirementPublicationRouting, repair_retirement_safe_route
    from test_retirement_store import retain_fixture_deletion

    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
    path = tmp_path / "bridge.db"
    older = routing.publish_active(tmp_path, bind="127.0.0.1", port=31000, pid=300, process_start_time="300")
    crashed, _ = routing.publish_active_with_previous(
        tmp_path, bind="127.0.0.1", port=31001, pid=301, process_start_time="301", demote_existing=True,
    )
    monkeypatch.setattr(routing, "_listening", lambda _host, port: port == older.port)
    monkeypatch.setattr(process_exit, "open_process", lambda pid, birth: process_exit.ProcessExitReference(
        pid, birth, lambda _timeout: False, lambda: None,
    ))
    observe = Mock(side_effect=lambda pid, birth: (pid, birth) == (crashed.pid, crashed.process_start_time))
    monkeypatch.setattr(process_exit, "observe_original_exit", observe)
    db = Database(path)
    try:
        monkeypatch.setattr(retirement_store, "birth_identity", lambda pid: f"fixture:{pid}")
        db.create_session("held", "held", None, str(tmp_path), "local", "idle", time.time())
        operations = retain_fixture_deletion(db, "held") if retained else None
        for endpoint in (older, crashed):
            with monkeypatch.context() as native_owner:
                native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: endpoint.pid)
                retirement_store.bind_retirement_store(db, endpoint.port, operations=operations)
        observed = repair_retirement_safe_route(tmp_path, path).table
        if not retained:
            assert observed["active"]["pid"] == older.pid
            return
        assert observed["active"] == crashed.to_dict()
        assert observed["previous"] == older.to_dict()
        with monkeypatch.context() as native_owner:
            native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: 302)
            retirement_store.bind_retirement_store(db, 31002, operations=operations)
        active, prior = RetirementPublicationRouting(routing, tmp_path, path).publish_active_with_previous_guarded(
            tmp_path, bind="127.0.0.1", port=31002, pid=302, process_start_time="302",
            expected_active=crashed, demote_existing=True,
        )
        assert observe.call_count == 2
        observe.assert_called_with(crashed.pid, crashed.process_start_time)
        assert prior == crashed
        assert (routing.read_table(tmp_path) or {})["active"] == active.to_dict()
        assert db.exact_end_worktree_held("held")
    finally:
        db.close()


@pytest.mark.parametrize("operation", ["publish", "source", "retire"])
def test_busy_routing_lock_does_not_hold_retirement_writer(
    generations: Generations, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor

    from agent_bridge import central_retirement, source_start
    from agent_bridge.db import Database
    from agent_bridge.routing_state import RetirementPublicationRouting

    root, old, new, client, calls = generations
    path = root / "bridge.db"
    monkeypatch.setattr(source_start, "_publication_lease_for", lambda _: contextlib.nullcontext())
    monkeypatch.setattr(source_start, "_check_selection", lambda *_: None)

    def try_effect() -> None:
        if operation == "retire":
            result = central_retirement.retire_predecessor(root, old, new, make_client=client, source_retirement_db=path)
            assert result == {"exit_confirmed": False, "reason": "RoutingLockTimeout"}
        else:
            with pytest.raises(routing.RoutingLockTimeout):
                if operation == "source":
                    source_start._publish_selected_route(
                        root, root, bind="127.0.0.1", port=41003, pid=303, version="fixture",
                        source_retirement_db=path,
                    )
                else:
                    RetirementPublicationRouting(routing, root, path).publish_active_with_previous_guarded(
                        root, bind="127.0.0.1", port=41003, pid=303, expected_active=new,
                    )

    db = Database(path)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with routing.routing_lock(root, deadline=time.monotonic() + 1):
                pool.submit(try_effect).result(timeout=1)
                with contextlib.closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as writer:
                    writer.execute("BEGIN IMMEDIATE")
        assert (routing.read_table(root) or {})["active"] == new.to_dict()
        assert "request-central" not in calls
    finally:
        db.close()


@pytest.mark.parametrize("race", ["steady", "route-changed", "lock-contended", "previous-exited", "previous-reused"])
def test_stale_route_repair_probes_before_writer_lock_and_compares_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, race: str,
) -> None:
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor

    from agent_bridge import retirement_store
    from agent_bridge.db import Database
    from agent_bridge.routing_state import repair_retirement_safe_route

    path = tmp_path / "bridge.db"
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
    older = routing.publish_active(tmp_path, bind="127.0.0.1", port=31000, pid=300, process_start_time="300")
    crashed, _ = routing.publish_active_with_previous(
        tmp_path, bind="127.0.0.1", port=31001, pid=301, process_start_time="301", demote_existing=True,
    )
    monkeypatch.setattr(process_exit, "observe_original_exit", Mock(return_value=True))
    def open_previous(pid: int, birth: str) -> process_exit.ProcessExitReference:
        assert (pid, birth) == (older.pid, older.process_start_time)
        if race == "previous-reused":
            raise ProcessLookupError("fixture: different native birth")
        return process_exit.ProcessExitReference(pid, birth, lambda _timeout: race == "previous-exited", lambda: None)

    monkeypatch.setattr(process_exit, "open_process", open_previous)
    probes: list[int] = []

    def listening(_host: str, port: int) -> bool:
        probes.append(port)
        with contextlib.closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as writer:
            writer.execute("BEGIN IMMEDIATE")
        if race == "route-changed" and port == crashed.port:
            routing.publish_active(tmp_path, bind="127.0.0.1", port=31002, pid=302, process_start_time="302")
        return port == older.port

    monkeypatch.setattr(routing, "_listening", listening)
    db = Database(path)
    try:
        monkeypatch.setattr(retirement_store, "birth_identity", lambda pid: f"fixture:{pid}")
        for endpoint in (older, crashed):
            with monkeypatch.context() as native_owner:
                native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: endpoint.pid)
                retirement_store.bind_retirement_store(db, endpoint.port, operations=None)
        if race == "lock-contended":
            with ThreadPoolExecutor(max_workers=1) as pool:
                with routing.routing_lock(tmp_path, deadline=time.monotonic() + 1):
                    contended = pool.submit(repair_retirement_safe_route, tmp_path, path).result(timeout=1)
                    with contextlib.closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as writer:
                        writer.execute("BEGIN IMMEDIATE")
            assert contended.table["active"] == crashed.to_dict()
        else:
            result = repair_retirement_safe_route(tmp_path, path)
            if race in ("previous-exited", "previous-reused"):
                assert result.promoted is None and result.table["active"] == crashed.to_dict()
            else:
                assert result.table["active"]["pid"] == (302 if race == "route-changed" else older.pid)
        assert probes == [crashed.port, older.port]
    finally:
        db.close()


def test_source_fallback_refuses_retirement_hold_committed_during_native_wait(
    generations: Generations, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.central_retirement import retire_predecessor
    from agent_bridge.db import Database
    from agent_bridge import retirement_store
    from agent_procutil import process_retirement

    root, old, new, client, calls = generations
    path = root / "bridge.db"
    db = Database(path)
    try:
        monkeypatch.setattr(retirement_store, "birth_identity", lambda pid: f"fixture:{pid}")
        with monkeypatch.context() as native_owner:
            native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: old.pid)
            retirement_store.bind_retirement_store(db, old.port, operations=None)
        db.create_session("held", "held", None, str(root), "local", "idle", time.time())

        def claim_at_wait(_process: Any, timeout: float = 0) -> bool:
            if timeout:
                assert db.retain_worktree_for_exact_end("held")
            return False

        monkeypatch.setattr(process_retirement.PinnedProcess, "exited", claim_at_wait)
        outcome = retire_predecessor(root, old, new, make_client=client, source_retirement_db=path)
        assert outcome["exit_confirmed"] is False
        assert outcome["detail"] == "exact retirement keeps predecessor active"
        assert ("terminate-central", 5.0) not in calls
        assert "request-central" not in calls
        assert db.exact_end_worktree_held("held")
    finally:
        db.close()


@pytest.mark.parametrize("matching_store", [False, True])
def test_source_fallback_keeps_the_writer_slot_only_during_the_central_signal(
    generations: Generations, monkeypatch: pytest.MonkeyPatch, matching_store: bool,
) -> None:
    import sqlite3

    from agent_bridge.central_retirement import retire_predecessor
    from agent_bridge.db import Database
    from agent_bridge import retirement_store
    from agent_procutil import process_retirement

    root, old, new, client, calls = generations
    path = root / "bridge.db"
    db = Database(path)
    try:
        monkeypatch.setattr(retirement_store, "birth_identity", lambda pid: f"fixture:{pid}")
        with monkeypatch.context() as native_owner:
            native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: old.pid)
            retirement_store.bind_retirement_store(db, old.port, operations=None)
    finally:
        db.close()
    normal_health = client.health

    def try_writer_slot() -> None:
        conn = sqlite3.connect(path, timeout=.05)
        try:
            conn.execute("BEGIN IMMEDIATE")
        finally:
            conn.close()

    def health(instance: FixtureClient) -> dict[str, Any]:
        try_writer_slot()
        return normal_health(instance)

    def signal(_pin: Any) -> None:
        assert calls[-1] == ("wait", 5.0)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            try_writer_slot()
        calls.append("source-central-signal")

    def exited(_pin: Any, timeout: float = 0) -> bool:
        if calls[-1] == "source-central-signal":
            assert timeout == 5.0
            try_writer_slot()
            return True
        calls.append(("wait", timeout))
        return False

    monkeypatch.setattr(client, "health", health)
    monkeypatch.setattr(process_retirement.PinnedProcess, "request_termination", signal, raising=False)
    monkeypatch.setattr(process_retirement.PinnedProcess, "exited", exited)
    requested = path
    if not matching_store:
        requested = root / "incoming" / "bridge.db"
        Database(requested).close()
    outcome = retire_predecessor(root, old, new, make_client=client, source_retirement_db=requested)
    if matching_store:
        assert outcome == {"exit_confirmed": True, "forced": True}
        assert "source-central-signal" in calls
    else:
        assert outcome["exit_confirmed"] is False
        assert outcome["detail"] == retirement_store.STORE_UNCONFIRMED
        assert "source-central-signal" not in calls


@pytest.mark.parametrize("old_exited", [False, True])
def test_missing_previous_row_only_allows_already_confirmed_native_exit(
    generations: Generations, monkeypatch: pytest.MonkeyPatch, old_exited: bool,
) -> None:
    from agent_bridge.central_retirement import retire_predecessor

    root, old, new, client, calls = generations
    monkeypatch.setattr(
        routing, "read_table", lambda *_a, **_kw: {"active": new.to_dict(), "previous": None},
    )
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_: old_exited)
    result = retire_predecessor(root, old, new, make_client=client)
    assert result["exit_confirmed"] is old_exited
    assert ("terminate-central", 5.0) not in calls


@pytest.mark.parametrize("change", ["route", "birth", "role", "unhealthy"])
def test_changed_authority_never_terminates_predecessor(
    generations: Generations, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    from agent_bridge.central_retirement import retire_predecessor

    root, old, new, client, calls = generations
    if change == "route":
        new = replace(new, generation=new.generation + 1)
    elif change == "birth":
        monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: "reused")
    elif change == "role":
        from agent_bridge import service_process_cli
        monkeypatch.setattr(service_process_cli, "_pid_is_agent_bridge", lambda *_a, **_kw: False)
    else:
        monkeypatch.setattr(client, "health", lambda _: {"status": "ok", "ready": False})
    outcome = retire_predecessor(root, old, new, make_client=client)
    assert outcome["exit_confirmed"] is False
    assert not any(isinstance(c, tuple) and c[0] == "terminate-central" for c in calls)
    assert outcome["detail"] == {
        "route": "central retirement ownership changed",
        "birth": "central retirement ownership changed",
        "role": "central predecessor identity is unavailable",
        "unhealthy": "central successor is not ready",
    }[change]


def test_command_identity_tolerates_slow_queries_outside_routing_lock(
    generations: Generations, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import central_retirement, service_process_cli

    root, old, new, client, calls = generations
    real_lock = routing.routing_lock

    @contextlib.contextmanager
    def lock(*args: Any, **kwargs: Any) -> Iterator[None]:
        with real_lock(*args, **kwargs):
            calls.append("lock")
            yield
            calls.append("unlock")

    def identity(pid: int, timeout: float = 15.0) -> bool:
        assert pid == old.pid
        calls.append(("command", timeout))
        return True

    monkeypatch.setattr(routing, "routing_lock", lock)
    monkeypatch.setattr(service_process_cli, "_pid_is_agent_bridge", identity)
    outcome = central_retirement.retire_predecessor(root, old, new, make_client=client)
    assert outcome == {"exit_confirmed": True, "forced": True}
    commands = [c for c in calls if isinstance(c, tuple) and c[0] == "command"]
    assert commands and all(c[1] >= 10.0 for c in commands)
    start = calls.index("lock")
    locked = calls[start:calls.index("unlock", start)]
    assert not any(isinstance(c, tuple) and c[0] == "command" for c in locked)
    assert ("terminate-central", 5.0) in locked


def test_unexpected_failure_reason_omits_exception_text(
    generations: Generations, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.central_retirement import retire_predecessor

    root, old, new, client, _calls = generations

    def broken(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise RuntimeError("private detail")

    monkeypatch.setattr(routing, "read_table", broken)
    outcome = retire_predecessor(root, old, new, make_client=client)
    assert outcome == {"exit_confirmed": False, "reason": "RuntimeError"}


def test_reselection_during_native_exit_observation_preserves_predecessor(
    generations: Generations, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.central_retirement import retire_predecessor
    from agent_procutil import process_retirement

    root, old, new, client, calls = generations

    def restore(_: Any, timeout: float = 0) -> bool:
        if timeout:
            assert new.pid is not None
            assert routing.restore_previous_if_owner(root, pid=new.pid, generation=new.generation)
            calls.append("restored")
        return False

    monkeypatch.setattr(process_retirement.PinnedProcess, "exited", restore)
    outcome = retire_predecessor(root, old, new, make_client=client)
    assert outcome["exit_confirmed"] is False
    assert "restored" in calls and calls[-1] == "close"
    assert ("terminate-central", 5.0) not in calls


def test_reselection_after_pin_cannot_send_shutdown_to_active_owner(
    generations: Generations, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.central_retirement import retire_predecessor
    from agent_procutil import process_retirement

    root, old, new, client, calls = generations
    assert new.pid is not None
    restored = False

    def wait(_self: Any, timeout: float = 0) -> bool:
        nonlocal restored
        if not restored:
            assert new.pid is not None
            assert routing.restore_previous_if_owner(root, pid=new.pid, generation=new.generation)
            restored = True
        return False

    def shutdown(_self: FixtureClient) -> dict[str, bool]:
        calls.append("wrong-owner-shutdown")
        return {"shutting_down": True}

    monkeypatch.setattr(process_retirement.PinnedProcess, "exited", wait)
    monkeypatch.setattr(client, "shutdown", shutdown)
    result = retire_predecessor(root, old, new, make_client=client)
    assert result["exit_confirmed"] is False
    assert "wrong-owner-shutdown" not in calls
    assert ("terminate-central", 5.0) not in calls


@pytest.mark.parametrize("settles", [True, False])
def test_native_exit_result_is_not_inferred_from_shutdown_reply(
    generations: Generations, monkeypatch: pytest.MonkeyPatch, settles: bool,
) -> None:
    from agent_bridge.central_retirement import retire_predecessor
    from agent_procutil import process_retirement

    root, old, new, client, calls = generations
    pin = process_retirement.PinnedProcess
    monkeypatch.setattr(pin, "exited", lambda _self, timeout=0: settles and timeout > 0)

    def failed_exit(_self: Any, **_: Any) -> None:
        raise process_retirement.RetirementRefused("native exit unconfirmed")

    monkeypatch.setattr(pin, "terminate", failed_exit)
    outcome = retire_predecessor(root, old, new, make_client=client)
    assert outcome["exit_confirmed"] is settles
    if settles:
        assert outcome["forced"] is False
    else:
        assert outcome["reason"] == "RetirementRefused"
    table = routing.read_table(root)
    assert table is not None and table["active"] == new.to_dict()
    assert calls[-1] == "close"


@pytest.mark.parametrize("failure", ["unready", "draining", "unreachable"])
def test_successor_health_lost_during_exit_wait_preserves_predecessor(
    generations: Generations, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    from agent_bridge.central_retirement import retire_predecessor
    from agent_procutil import process_retirement

    root, old, new, client, calls = generations
    healthy = True
    original_health = client.health

    def wait(_self: Any, timeout: float = 0) -> bool:
        nonlocal healthy
        if timeout:
            healthy = False
        return False

    def health(self: FixtureClient) -> dict[str, Any]:
        body = original_health(self)
        if not healthy:
            if failure == "unreachable":
                raise OSError("successor stopped responding during predecessor wait")
            body["ready" if failure == "unready" else "draining"] = failure != "unready"
        return body

    monkeypatch.setattr(process_retirement.PinnedProcess, "exited", wait)
    monkeypatch.setattr(client, "health", health)
    result = retire_predecessor(root, old, new, make_client=client)
    assert result["exit_confirmed"] is False
    assert ("terminate-central", 5.0) not in calls


@pytest.mark.parametrize("shared_database", [False, True])
def test_exited_successor_with_unchanged_birth_cannot_retire_predecessor(
    generations: Generations, monkeypatch: pytest.MonkeyPatch, shared_database: bool,
) -> None:
    from agent_bridge import retirement_store
    from agent_bridge.central_retirement import retire_predecessor
    from agent_bridge.db import Database

    root, old, new, client, calls = generations
    path = root / "bridge.db" if shared_database else None
    if path is not None:
        db = Database(path)
        try:
            monkeypatch.setattr(retirement_store, "birth_identity", lambda pid: f"native:{pid}")
            with monkeypatch.context() as native_owner:
                native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: old.pid)
                retirement_store.bind_retirement_store(db, old.port, operations=None)
        finally:
            db.close()
    live = True
    released = Mock()
    observed: list[float] = []
    real_lock = routing.routing_lock

    def open_successor(pid: int, start_time: str) -> process_exit.ProcessExitReference:
        assert (pid, start_time) == (new.pid, new.process_start_time)
        assert live

        def wait(timeout: float) -> bool:
            observed.append(timeout)
            return not live

        return process_exit.ProcessExitReference(pid, start_time, wait, released)

    @contextlib.contextmanager
    def lock(*args: Any, **kwargs: Any) -> Iterator[None]:
        nonlocal live
        with real_lock(*args, **kwargs):
            live = False
            yield

    original_health = client.health

    def health(self: FixtureClient) -> dict[str, Any]:
        assert live
        return original_health(self)

    monkeypatch.setattr(process_exit, "open_process", open_successor)
    monkeypatch.setattr(routing, "routing_lock", lock)
    monkeypatch.setattr(client, "health", health)
    outcome = retire_predecessor(root, old, new, make_client=client, source_retirement_db=path)
    assert outcome == {"exit_confirmed": False, "reason": "RuntimeError", "detail": "central successor is not ready"}
    assert "request-central" not in calls and ("terminate-central", 5.0) not in calls
    assert observed == [0.0]
    released.assert_called_once_with()
    assert (routing.read_table(root) or {})["active"] == new.to_dict()


@pytest.mark.parametrize("case", [
    "normal",
    "stale-active",
    "slow-reattach",
    "unknown-previous",
    "retirement-held",
    "held-unknown-previous",
    "held-exited-previous",
    pytest.param(
        "interrupted",
        marks=[pytest.mark.portfolio_tier("T2"), pytest.mark.effect("filesystem"), pytest.mark.effect("process")],
    ),
])
def test_ordinary_deploy_bounds_retirement_before_relay_and_host_adoption(
    generations: Generations, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    from agent_bridge import __main__ as core, config, retirement_store, venue_cli
    from agent_bridge import client as client_module
    from agent_bridge.db import Database

    root, _, current, _, calls = generations
    path = root / "bridge.db"
    known_writers = [current]
    monkeypatch.setattr(routing, "_listening", lambda _host, port: port != 41003)
    monkeypatch.setattr(routing, "_pid_alive", lambda pid: pid in (101, 202, 303))
    if case == "stale-active":
        crashed, _ = routing.publish_active_with_previous(
            root, bind="127.0.0.1", port=41003, pid=404, version="dead",
            process_start_time="404", demote_existing=True,
        )
        known_writers.append(crashed)
        monkeypatch.setattr(process_exit, "observe_original_exit", lambda pid, _birth: pid == 404)
        monkeypatch.setattr(process_exit, "open_process", lambda pid, birth: process_exit.ProcessExitReference(
            pid, birth, lambda _timeout: False, lambda: None,
        ))
    if case in ("unknown-previous", "held-unknown-previous", "held-exited-previous"):
        table = routing.read_table(root)
        assert table is not None
        active = routing.Endpoint.from_dict(table["active"])
        assert active is not None
        previous = active if case == "held-exited-previous" else replace(active, pid=None, process_start_time=None)
        routing._atomic_write(routing.routing_table_path(root), {"previous": previous.to_dict()})
        if case == "held-exited-previous":
            monkeypatch.setattr(process_exit, "observe_original_exit", lambda pid, birth: (pid, birth) == (202, "202"))
    database = Database(path)
    try:
        from test_retirement_store import retain_fixture_deletion

        monkeypatch.setattr(retirement_store, "birth_identity", lambda pid: f"native:{pid}")
        operations = None
        if case in ("retirement-held", "held-unknown-previous", "held-exited-previous"):
            database.create_session("held", "held", None, str(root), "local", "idle", time.time())
            if case == "held-exited-previous":
                operations = retain_fixture_deletion(database, "held")
            else:
                assert database.retain_worktree_for_exact_end("held")
        for writer in known_writers:
            with monkeypatch.context() as native_owner:
                native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: writer.pid)
                retirement_store.bind_retirement_store(database, writer.port, operations=operations)
    finally:
        database.close()
    monkeypatch.setattr(config, "config_dir", lambda: root)
    monkeypatch.setattr(config, "load_config", lambda: SimpleNamespace(bind="127.0.0.1", db_path=path))
    monkeypatch.setattr(config, "load_or_create_auth_token", lambda: "fixture-token")
    monkeypatch.setattr(core, "_active_endpoint_is_forward", lambda: False)
    monkeypatch.setattr(core, "_reap_abandoned_passive", lambda *_: {})
    monkeypatch.setattr(core, "_reconcile_service_marker", lambda *_: None)
    monkeypatch.setattr(
        core, "_ensure_retired_daemon_exited",
        lambda *_: pytest.fail("ordinary deploy cannot use legacy tree retirement"),
    )
    class Candidate:
        pid = 303
        terminated = False

        def terminate(self) -> None:
            self.terminated = True
            calls.append("candidate-refused")

        def poll(self) -> int | None:
            return 0 if self.terminated else None

        def wait(self, timeout: float | None = None) -> int:
            assert self.terminated
            return 0

    def launch_fixture(argv: list[str], **_kwargs: Any) -> Candidate:
        candidate = Candidate()
        if case == "held-exited-previous":
            incoming_db = Database(path)
            try:
                with monkeypatch.context() as native_owner:
                    native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: candidate.pid)
                    retirement_store.bind_retirement_store(incoming_db, int(argv[argv.index("--port") + 1]), operations=operations)
            finally:
                incoming_db.close()
        return candidate

    monkeypatch.setattr(core, "_launch_bridge_daemon", launch_fixture)

    class Response:
        status = 200

        def __enter__(self) -> Response:
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def read(self) -> bytes:
            return b'{"status": "ok", "ready": true}'

    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_kw: Response())

    class Client:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def health(self) -> dict[str, Any]:
            table = routing.read_table(root)
            assert table is not None
            active = table["active"]
            return {
                "status": "ok", "ready": True, "service": "agent-bridge",
                "slot": {"pid": 303, "role": "active", "active": active},
                "credential_relay_ready": True,
            }

        def shutdown(self) -> dict[str, Any]:
            pytest.fail("ordinary deploy cannot issue an unfenced shutdown request")

        def drain(self, **_: Any) -> None:
            pytest.fail("an unreliable predecessor cannot gate incoming readiness")

        def undrain(self) -> None:
            pytest.fail("an interrupted no-drain deploy cannot release another drain gate")

        def adopt_relay(self) -> dict[str, bool]:
            if case == "held-exited-previous":
                calls.append("relay-unconfirmed")
                return {"adopted": False}
            assert "request-central" in calls
            calls.append("relay")
            return {"adopted": True}

        def _request(
            self, method: str, path: str, *, request_timeout: float | None = None,
            allow_retry: bool = True,
        ) -> dict[str, int]:
            assert "relay" in calls
            assert (method, path) == ("POST", "/api/v1/session-hosts/reattach")
            assert request_timeout is not None and 0 < request_timeout <= 5
            assert allow_retry is False
            calls.append("reattach")
            if case == "slow-reattach":
                raise TimeoutError("Host reattachment may still complete after client timeout")
            return {"reattached": 1}

    monkeypatch.setattr(client_module, "BridgeClient", Client)
    monkeypatch.setattr(core, "_service_health_on_port", lambda *_a, **_kw: Client().health())
    args = core.build_parser().parse_args(["--json", "deploy"])
    if case == "interrupted":
        from agent_procutil import spawn_sync_in_kill_on_close_job
        from zdd import breadcrumb

        script = textwrap.dedent("""
            import os, sys
            from pathlib import Path
            from types import SimpleNamespace
            from agent_bridge import __main__ as core, config, venue_cli
            from zdd import diagnostics, routing
            root = Path(sys.argv[1])
            original_start = diagnostics.process_start_time
            diagnostics.process_start_time = lambda pid: (
                original_start(pid) if pid == os.getpid() else str(pid)
            )
            config.config_dir = lambda: root
            config.load_config = lambda: SimpleNamespace(bind="127.0.0.1", db_path=root / "bridge.db")
            config.load_or_create_auth_token = lambda: "fixture-token"
            routing._listening = lambda *_: True
            routing._pid_alive = lambda *_: True
            core._active_endpoint_is_forward = lambda: False
            core._reap_abandoned_passive = lambda *_: {}
            core._launch_bridge_daemon = lambda *_a, **_kw: os._exit(73)
            venue_cli._cmd_deploy(core.build_parser().parse_args(["--json", "deploy"]))
        """)
        process, job = spawn_sync_in_kill_on_close_job(
            [sys.executable, "-c", script, str(root)],
            require_job=os.name == "nt", allow_breakaway=False,
        )
        try:
            assert process.wait(timeout=20) == 73
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            if job is not None:
                job.terminate_and_wait(5)
        record = breadcrumb.read_breadcrumb(root)
        assert record is not None and record["state"] == "started"
        assert record.get("requires_writer_reconciliation") is not True
        assert record.get("old") is None
        assert record["observed_predecessor"]["port"] == 41002
        prior_path = (
            Path(__file__).parent / "fixtures" / "zdd-prior-independent-recovery" / "breadcrumb.py.txt"
        )
        prior = ModuleType("prior_zdd_breadcrumb")
        prior.__package__ = "zdd"
        exec(compile(prior_path.read_bytes(), str(prior_path), "exec"), prior.__dict__)
        recovered_by_prior = prior.recover_stale_cutover(
            root, lambda _: Client(), health_check=lambda *_: True,
        )
        assert not recovered_by_prior.get("refused")
        assert recovered_by_prior["recovered"] is False
        with pytest.raises(SystemExit) as recovered:
            venue_cli._cmd_deploy(core.build_parser().parse_args(["--json", "deploy", "--recover"]))
        assert recovered.value.code == 0
        assert not json.loads(capsys.readouterr().out).get("refused")
    with pytest.raises(SystemExit) as result:
        venue_cli._cmd_deploy(args)
    outcome = json.loads(capsys.readouterr().out)
    if case in ("retirement-held", "unknown-previous", "held-unknown-previous"):
        assert result.value.code != 0 and not outcome["ok"]
        route = routing.read_table(root) or {}
        if case == "retirement-held":
            assert "retirement keeps the current predecessor active" in outcome["error"]
            assert route["active"]["pid"] == 202
        else:
            assert retirement_store.STORE_UNCONFIRMED in outcome["error"]
            assert route.get("active") is None and route["previous"]["pid"] is None
        assert "request-central" not in calls and "relay" not in calls
        return
    assert result.value.code == 0
    assert outcome["ok"]
    if case == "held-exited-previous":
        assert (routing.read_table(root) or {})["active"]["pid"] == 303
        assert "request-central" not in calls
        retained = Database(path)
        try:
            assert retained.exact_end_worktree_held("held")
        finally:
            retained.close()
        return
    assert outcome["old_port"] == 41002
    assert outcome["predecessor_cleanup"] == {"exit_confirmed": True, "forced": True}
    assert calls[-2:] == ["relay", "reattach"]
    assert calls.count("reattach") == 1
    if case == "slow-reattach":
        assert any("post-cutover reattach failed (non-fatal)" in step for step in outcome["steps"])
    table = routing.read_table(root)
    assert table is not None and table["active"]["pid"] == 303


@pytest.mark.parametrize("independent", [False, True])
def test_exact_no_drain_cutover_preserves_writer_recovery_by_default(
    generations: Generations, independent: bool,
) -> None:
    from zdd import breadcrumb
    from zdd.cutover import CutoverOrchestrator

    root, _, predecessor, _, _ = generations

    def interrupted(_port: int) -> Any:
        raise RuntimeError("interrupted before passive creation")

    orchestrator = CutoverOrchestrator(
        root, bind="127.0.0.1", version="new", spawn_passive=interrupted,
        health_check=lambda *_: True, make_client=lambda _: pytest.fail("no control before spawn"),
        pick_free_port=lambda: 41008, expected_old=predecessor, refuse_old=lambda _: None,
        retire_failed_predecessor=lambda _: {}, drain_predecessor=False,
        writer_reconciliation=False if independent else None,
    )
    with pytest.raises(RuntimeError, match="interrupted before passive"):
        orchestrator.run()
    record = breadcrumb.read_breadcrumb(root)
    assert record is not None
    refusal = breadcrumb.recovery_refusal(root, record)
    assert (refusal is None) is independent


@pytest.mark.parametrize("invalid", [0, "false"])
def test_invalid_no_drain_marker_cannot_change_recovery_admission(
    generations: Generations, invalid: Any,
) -> None:
    from zdd import breadcrumb

    root, _, predecessor, _, _ = generations
    with pytest.raises(ValueError, match="drain marker"):
        breadcrumb.write_breadcrumb(
            root, state="started", old=predecessor.to_dict(),
            predecessor_drain_requested=invalid,
        )
    assert not breadcrumb.breadcrumb_path(root).exists()
    record = breadcrumb.write_breadcrumb(root, state="started", predecessor_drain_requested=False)
    record["predecessor_drain_requested"] = invalid
    assert breadcrumb.recovery_refusal(root, record) is not None


def test_incoming_readiness_failure_is_not_reported_as_successful_cleanup(
    generations: Generations,
) -> None:
    from zdd.cutover import CutoverOrchestrator

    root, _, predecessor, _, _ = generations
    healthy = True

    class Client:
        def health(self) -> dict[str, Any]:
            return {"status": "ok"}

        def drain(self, *, timeout: float, poll: float, force: bool) -> dict[str, Any]:
            pytest.fail("no drain requested")

        def undrain(self) -> dict[str, Any]:
            pytest.fail("committed attempt cannot undrain")

        def shutdown(self) -> dict[str, Any]:
            pytest.fail("no unfenced shutdown")

        def adopt_relay(self) -> dict[str, Any]:
            pytest.fail("unready successor cannot adopt resources")

    def cleanup(_endpoint: Endpoint) -> dict[str, bool]:
        nonlocal healthy
        healthy = False
        return {"exit_confirmed": False}

    orchestrator = CutoverOrchestrator(
        root, bind="127.0.0.1", version="new",
        spawn_passive=lambda _: SimpleNamespace(pid=303, poll=lambda: None),
        health_check=lambda *_: healthy, make_client=lambda _: Client(),
        pick_free_port=lambda: 41008, expected_old=predecessor, refuse_old=lambda _: None,
        retire_failed_predecessor=cleanup, drain_predecessor=False, writer_reconciliation=False,
    )
    result = orchestrator.run()
    assert not result.ok and result.committed
    assert result.error and "lost readiness" in result.error
    assert result.predecessor_cleanup == {"exit_confirmed": False}


@pytest.mark.parametrize("confirmed", [True, False])
def test_designed_native_retirement_is_not_reported_as_recovery_failure(
    generations: Generations, confirmed: bool,
) -> None:
    from zdd.cutover import CutoverOrchestrator

    root, _, predecessor, _, _ = generations

    class Client:
        def health(self) -> dict[str, Any]:
            return {"status": "ok"}

        def drain(self, *, timeout: float, poll: float, force: bool) -> dict[str, Any]:
            pytest.fail("no drain requested")

        def undrain(self) -> dict[str, Any]:
            pytest.fail("committed attempt cannot undrain")

        def shutdown(self) -> dict[str, Any]:
            pytest.fail("no unfenced shutdown")

        def adopt_relay(self) -> dict[str, Any]:
            return {"adopted": True}

    orchestrator = CutoverOrchestrator(
        root, bind="127.0.0.1", version="new",
        spawn_passive=lambda _: SimpleNamespace(pid=303, poll=lambda: None),
        health_check=lambda *_: True, make_client=lambda _: Client(),
        pick_free_port=lambda: 41008, expected_old=predecessor, refuse_old=lambda _: None,
        retire_failed_predecessor=lambda _: {"exit_confirmed": confirmed},
        drain_predecessor=False, writer_reconciliation=False,
    )
    result = orchestrator.run()
    outcome = "confirmed" if confirmed else "unconfirmed"
    assert result.committed
    assert f"predecessor retired by bounded native owner; retirement {outcome}" in result.steps
    assert not any("recovery failed" in step for step in result.steps)


@pytest.mark.asyncio
async def test_selected_start_does_not_wait_forever_for_predecessor(
    generations: Generations, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import app as app_module, central_retirement

    root, old, new, _, calls = generations
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(root))

    class Reference:
        def wait(self, timeout: float) -> bool:
            calls.append(("self-retire-wait", timeout))
            return False

        def close(self) -> None:
            calls.append("close-reference")

    monkeypatch.setattr(process_exit, "open_process", lambda *_a, **_kw: Reference())

    def retire(*args: Any, **kwargs: Any) -> dict[str, bool]:
        assert args == (root, old, new)
        calls.append("bounded-retirement")
        return {"exit_confirmed": True, "forced": True}

    async def recover(_app: FastAPI, owner: Endpoint, **kwargs: Any) -> int:
        assert owner == new and kwargs["predecessor_exited"] is True
        calls.append("recover")
        return 0

    monkeypatch.setattr(central_retirement, "retire_predecessor", retire)
    monkeypatch.setattr(app_module, "_recover_owned_cold", recover)
    app = FastAPI()
    app.state.independent_runtime_start = True
    app.state.auth_token = "fixture-token"
    app.state.config = SimpleNamespace(db_path=root / "bridge.db")
    await asyncio.wait_for(app_module._retire_previous_daemon(app, old, new), 2)
    assert calls == [
        ("self-retire-wait", 1.0), "bounded-retirement", "recover", "close-reference",
    ]


@pytest.mark.asyncio
async def test_selected_start_does_not_replace_marker_after_route_changes(
    generations: Generations, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import runtime_version, source_start

    root, old, new, _, _ = generations
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(root))
    monkeypatch.setattr(source_start, "_check_selection", lambda *_: None)
    marker = root / runtime_version.RUNNING_VERSION_FILE
    expected: list[bytes] = []

    def publish_then_replace(*_args: Any, **_kwargs: Any) -> tuple[routing.Endpoint, routing.Endpoint]:
        routing.publish_active(root, bind=new.bind, port=new.port + 1, pid=404, process_start_time="404")
        runtime_version.write_running_version(root, pid=404, version="new-owner", generation_id="newer-generation")
        expected.append(marker.read_bytes())
        return new, old

    monkeypatch.setattr(source_start, "_publish_selected_route", publish_then_replace)
    monkeypatch.setattr("agent_bridge.app._retire_previous_daemon", AsyncMock())
    app = FastAPI()
    app.state.uvicorn_server = SimpleNamespace(started=True, should_exit=False)
    app.state.config = SimpleNamespace(bind=new.bind, enable_credential_relay=False, db_path=root / "bridge.db")
    app.state.bound_port = new.port
    app.state.ready = True
    app.state.session_manager = SimpleNamespace(_generation_id="stale-generation")
    await source_start.complete_source_start(app, asyncio.Event(), None)
    assert len(expected) == 1 and marker.read_bytes() == expected[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("reselected", [False, True])
async def test_selected_start_adopts_relay_before_slow_host_reattach(
    generations: Generations, monkeypatch: pytest.MonkeyPatch, reselected: bool,
) -> None:
    from agent_bridge import app as app_module, lifecycle_hooks, routing_state
    from agent_bridge import runtime_version, source_start

    root, old, new, _, calls = generations
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(root))
    monkeypatch.setattr(source_start, "_check_selection", lambda *_: None)
    monkeypatch.setattr(
        routing_state, "publish_daemon_route_unless_forwarded", lambda *_a, **_kw: (new, old),
    )
    monkeypatch.setattr(lifecycle_hooks, "record_start", lambda *_: True)
    monkeypatch.setattr(runtime_version, "write_running_version", lambda **_: None)

    async def retired(app: FastAPI, *_a: Any, **_kw: Any) -> None:
        app.state.cold_recovery_ready = True
        if reselected:
            assert new.pid is not None
            assert routing.restore_previous_if_owner(root, pid=new.pid, generation=new.generation)

    async def relay() -> None:
        calls.append("relay")

    async def reattach(**_: Any) -> int:
        assert calls == ["relay"]
        calls.append("reattach")
        raise TimeoutError("slow remote host must not hold relay adoption")

    monkeypatch.setattr(app_module, "_retire_previous_daemon", retired)
    from agent_bridge.db import Database

    path = root / "bridge.db"
    Database(path).close()
    state = SimpleNamespace(
        config=SimpleNamespace(bind="127.0.0.1", enable_credential_relay=True, db_path=path),
        ready=True, shutting_down=False, bound_port=new.port,
        uvicorn_server=SimpleNamespace(started=True, should_exit=False),
        session_manager=SimpleNamespace(reattach_session_hosts=reattach),
        adopt_relay=relay,
    )
    published = asyncio.Event()
    app = FastAPI()
    for key, value in vars(state).items():
        setattr(app.state, key, value)
    await source_start.complete_source_start(app, published, None)
    assert published.is_set()
    assert calls == ([] if reselected else ["relay", "reattach"])
    assert not state.uvicorn_server.should_exit
