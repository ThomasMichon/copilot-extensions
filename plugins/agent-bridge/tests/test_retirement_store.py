"""Verify retirement preflight against the predecessor's store, not incoming config."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, cast

import pytest
from test_runtime_controls import CapturedFixture, configure, listener, publish as publish_fixture
from test_runtime_restore import captured as captured
from zdd import process_exit, routing

from agent_bridge.core_v2.store_identity import StoreIdentity
from agent_bridge.db import Database
from agent_bridge.retirement_store import (
    STORE_UNCONFIRMED,
    bind_retirement_store,
    conditional_retirement_admission,
    same_retirement_store,
)
from agent_bridge.routing_state import RetirementPublicationRouting, publish_daemon_route_unless_forwarded


def retain_fixture_deletion(legacy: Database, sid: str) -> StoreIdentity:
    from agent_bridge.core_v2.actor import SessionState
    from agent_bridge.core_v2.end_retirement import persist_fence
    from agent_bridge.core_v2.operations import OperationStore
    from agent_bridge.core_v2.session_view import SessionRegistryStore
    from agent_bridge.db_end_retirement import exact_end_operation_db

    path = exact_end_operation_db(legacy.db_path)
    registry = SessionRegistryStore(path)
    try:
        with OperationStore(path) as operations:
            registry.upsert(
                session_id=sid, venue_id="local", cwd=str(path.parent), secret_hex="00" * 32,
                state=SessionState.STOPPED,
            )
            revision = persist_fence(registry, sid, "deleting")
            assert legacy.retain_worktree_for_exact_end(sid, revision=revision)
            identity = operations.owner_store_identity
            assert identity is not None
            return identity
    finally:
        registry.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("core_enabled", [True, False])
async def test_passive_open_store_is_bound_before_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, core_enabled: bool,
) -> None:
    from unittest.mock import AsyncMock

    from agent_bridge import app as bridge_app
    from agent_bridge.agent_registry_resolver import AgentResolver
    from agent_bridge.core_v2.session_view import SessionRegistryStore
    from agent_bridge.db_end_retirement import exact_end_operation_db
    from agent_bridge.models import ServiceConfig
    from agent_bridge.retirement_store import operation_owner_identity

    path = tmp_path / "bridge.db"
    if not core_enabled:
        SessionRegistryStore(exact_end_operation_db(path)).close()
    monkeypatch.setenv("AGENT_BRIDGE_CORE_V2", "1" if core_enabled else "0")
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(tmp_path / "absent-projects.yaml"))
    monkeypatch.setattr(bridge_app, "daemon_resolver", lambda _: AgentResolver({}, {}))
    monkeypatch.setattr(bridge_app, "_start_credential_relay", AsyncMock())
    app = bridge_app.create_app(config=ServiceConfig(db_path=str(path), enable_credential_relay=False), token="fixture")
    app.state.passive = True
    app.state.bound_port = 41002
    async with app.router.lifespan_context(app):
        assert app.state.ready is True
        assert app.state.session_manager.core_v2_enabled is core_enabled
        bind_retirement_store(app.state.db, 41001, operations=operation_owner_identity(app.state.session_manager))
        endpoint = routing.publish_active(tmp_path, bind="127.0.0.1", port=41001, pid=os.getpid())
        successor, previous = RetirementPublicationRouting(routing, tmp_path, path).publish_active_with_previous_guarded(
            tmp_path, bind="127.0.0.1", port=41002, pid=os.getpid(), demote_existing=True, expected_active=endpoint,
        )
        assert previous == endpoint
        assert (routing.read_table(tmp_path, strict=True) or {})["active"] == successor.to_dict()


@pytest.mark.asyncio
@pytest.mark.parametrize(("exited", "retirement"), [(False, None), (True, None), (False, "receipt"), (True, "fence")])
async def test_core_enable_restart_after_enrolled_legacy_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exited: bool, retirement: str | None,
) -> None:
    from unittest.mock import AsyncMock

    from agent_bridge import app as bridge_app
    from agent_bridge.agent_registry_resolver import AgentResolver
    from agent_bridge.core_v2.actor import SessionState
    from agent_bridge.core_v2.end_retirement import persist_fence
    from agent_bridge.core_v2.facade import CoreV2SessionFacade
    from agent_bridge.core_v2.operations import OperationStore
    from agent_bridge.db_end_retirement import exact_end_operation_db
    from agent_bridge.models import ServiceConfig

    path = tmp_path / "bridge.db"
    predecessor = routing.publish_active(tmp_path, bind="127.0.0.1", port=41002, pid=os.getpid())
    legacy = Database(path)
    try:
        bind_retirement_store(legacy, predecessor.port, operations=None)
        assert not exact_end_operation_db(path).exists() and same_retirement_store(path, predecessor)
    finally:
        legacy.close()
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_: exited)
    monkeypatch.setenv("AGENT_BRIDGE_CORE_V2", "1")
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(tmp_path / "absent-projects.yaml"))
    monkeypatch.setattr(bridge_app, "daemon_resolver", lambda _: AgentResolver({}, {}))
    monkeypatch.setattr(bridge_app, "_start_credential_relay", AsyncMock())
    app = bridge_app.create_app(config=ServiceConfig(db_path=str(path), enable_credential_relay=False), token="fixture")
    app.state.passive = True
    app.state.bound_port = 41003
    async with app.router.lifespan_context(app):
        manager = app.state.session_manager
        assert isinstance(manager, CoreV2SessionFacade) and manager.core_v2_enabled
        assert app.state.ready is True and exact_end_operation_db(path).exists()
        if retirement == "fence":
            manager._registry.upsert(
                session_id="held", venue_id="local", cwd=str(tmp_path), secret_hex="00" * 32,
                state=SessionState.STOPPED,
            )
            persist_fence(manager._registry, "held", "stopping")
        if retirement == "receipt":
            with OperationStore(exact_end_operation_db(path)) as operations:
                operations.acquire(scope="session:held", dedup_key="key", kind="end-stop")
                assert operations.reserve_end_preparation(
                    scope="session:held", alternate="unkeyed-end:held", dedup_key="key", owner="fixture",
                )

        def publish() -> tuple[routing.Endpoint, routing.Endpoint | None]:
            result = RetirementPublicationRouting(routing, tmp_path, path).publish_active_with_previous_guarded(
                tmp_path, bind="127.0.0.1", port=41003, pid=os.getpid(), demote_existing=True,
                expected_active=predecessor,
            )
            return cast(tuple[routing.Endpoint, routing.Endpoint | None], result)

        if retirement:
            with pytest.raises(routing.ActivePublicationRefused, match=STORE_UNCONFIRMED):
                publish()
            assert routing.read_active_endpoint(tmp_path, verify_listener=False) == predecessor
        else:
            successor, previous = publish()
            assert previous == predecessor
            assert routing.read_active_endpoint(tmp_path, verify_listener=False) == successor


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["bound", "held", "missing", "foreign", "predecessor-only"])
async def test_conditional_restart_uses_captured_store_not_caller_config(
    captured: CapturedFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str,
) -> None:
    import argparse
    import json
    import time
    from contextlib import closing, nullcontext
    from dataclasses import replace
    from types import SimpleNamespace

    from agent_bridge import retirement_store, service_process_cli
    from agent_bridge.runtime_controls import RuntimeControls
    from zdd import diagnostics, storage_binding
    from zdd.conditional import ConditionalCutover, RuntimeAttestation, RuntimeSnapshot

    app, origins = configure(captured, monkeypatch)
    db = cast(Database, app.state.db)
    with listener() as sock:
        pid = os.getpid()
        monkeypatch.setattr(diagnostics, "process_start_time", lambda who: str(who))
        monkeypatch.setattr(retirement_store, "birth_identity", lambda who: f"fixture:{who}")
        monkeypatch.setattr("agent_bridge.runtime_controls.__version__", "0.0.1")
        controls = RuntimeControls(app, sock, origins)
        old = replace(controls.endpoint(), generation=1)
        publish_fixture(origins.config_root, old)
        bind_retirement_store(db, old.port, operations=None)
        if case == "held":
            db.create_session("held", "held", None, str(origins.config_root), "local", "stopped", time.time())
            assert db.retain_worktree_for_exact_end("held")
        calls: list[str] = []

        def terminate_candidate(candidate_pid: int, _start: str | None, **_kwargs: Any) -> dict[str, bool]:
            assert candidate_pid == pid + 1
            return {"killed": True, "identity_verified": True, "exit_confirmed": True}

        def drain(*_args: Any) -> dict[str, bool]:
            calls.append("drain")
            return {"drained": True, "clean": True, "forced": False}

        def spawn(port: int) -> Any:
            if case in ("bound", "held", "foreign"):
                store = (
                    closing(Database(origins.config_root / "other.db")) if case == "foreign" else nullcontext(db)
                )
                with store as incoming, monkeypatch.context() as native_owner:
                    native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: pid + 1)
                    bind_retirement_store(incoming, port, operations=None)
            return SimpleNamespace(pid=pid + 1, poll=lambda: None)

        admission = controls.capture_retirement_admission()
        if case == "predecessor-only":
            admission = lambda _: nullcontext(lambda: None)
        monkeypatch.setattr(diagnostics, "terminate_pid_if_identity", terminate_candidate)
        monkeypatch.setattr("agent_bridge.config.load_config", lambda: pytest.fail("ambient config"))
        snapshot = RuntimeSnapshot(
            "fixture",
            spawn_passive=spawn,
            attest=lambda endpoint: RuntimeAttestation(
                endpoint.pid, endpoint.process_start_time, endpoint.version, "fixture", True,
            ),
            make_client=lambda _: pytest.fail("uncaptured client"),
            retire=lambda *_: calls.append("retire"),
            confirm_retired=lambda *_: True,
            drain_predecessor=drain,
            undrain_predecessor=lambda _: None,
            adopt_successor=lambda _: {"adopted": True},
            publication_admission=admission,
        )
        request = ConditionalCutover(old, selected_is_newer=lambda *_: True, capture_runtime=lambda _: snapshot)
        args = argparse.Namespace(
            json=True, force=False, recover=False, health_timeout=1, drain_timeout=1, service_action="restart",
        )
        with pytest.raises(SystemExit) as exc:
            service_process_cli._cmd_service(args, conditional=request, routing_dir=origins.config_root)
        succeeded = case == "bound"
        assert exc.value.code == (0 if succeeded else 1)
        outcome = json.loads(capsys.readouterr().out)
        assert outcome["ok"] is succeeded
        table = routing.read_table(origins.config_root, strict=True)
        assert table is not None
        if succeeded:
            selected = table["active"]
            boundary = retirement_store.storage_boundary(origins.config_root, db.db_path)
            assert selected["pid"] == pid + 1
            assert storage_binding.storage_boundary(table, selected) == boundary
            assert routing.clear_if_owner(origins.config_root, pid + 1)
            retired = routing.read_table(origins.config_root, strict=True)
            assert retired is not None and "active" not in retired and "previous" not in retired
            assert storage_binding.predecessor_evidence(retired) == selected
            assert storage_binding.storage_boundary(retired, selected) == boundary
            assert routing.read_active_endpoint(origins.config_root, verify_listener=False) is None
        else:
            assert {
                "held": "Exact retirement keeps the current predecessor active",
                "missing": "incoming retirement store could not be verified",
                "foreign": "incoming retirement store could not be verified",
                "predecessor-only": "captured successor storage attestation unavailable",
            }[case] in outcome["error"]
            assert table["active"] == old.to_dict()
        assert calls == (["drain", "retire"] if succeeded else [])


def test_publication_refuses_an_empty_replacement_store_without_changing_the_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = tmp_path / "original" / "bridge.db"
    incoming = tmp_path / "incoming" / "bridge.db"
    incumbent, successor_db = Database(original), Database(incoming)
    try:
        old = routing.publish_active(tmp_path, bind="127.0.0.1", port=40231, pid=os.getpid(), version="old")
        bind_retirement_store(incumbent, old.port, operations=None)
        assert same_retirement_store(original, old)
        assert not same_retirement_store(incoming, old)
        monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_: False)
        table = routing.read_table(tmp_path, strict=True)

        def publish(path: Path) -> None:
            RetirementPublicationRouting(routing, tmp_path, path).publish_active_with_previous_guarded(
                tmp_path, bind="127.0.0.1", port=40232, pid=os.getpid(), version="new",
                demote_existing=True, expected_active=old,
            )

        with pytest.raises(routing.ActivePublicationRefused, match=STORE_UNCONFIRMED):
            publish(incoming)
        assert routing.read_table(tmp_path, strict=True) == table
        with pytest.raises(routing.ActivePublicationRefused, match="incoming retirement store"):
            publish(original)
        assert routing.read_table(tmp_path, strict=True) == table
        bind_retirement_store(successor_db, 40232, operations=None)
        with pytest.raises(routing.ActivePublicationRefused, match="incoming retirement store"):
            publish(original)
        assert routing.read_table(tmp_path, strict=True) == table
        bind_retirement_store(incumbent, 40232, operations=None)
        publish(original)
        assert (routing.read_table(tmp_path, strict=True) or {})["active"]["version"] == "new"
    finally:
        incumbent.close()
        successor_db.close()


def test_watchdog_retains_original_store_proof_without_a_routable_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.retirement_store import storage_boundary
    from agent_bridge.routing_state import repair_retirement_safe_route
    from zdd import storage_binding

    path = tmp_path / "bridge.db"
    legacy = Database(path)
    try:
        bind_retirement_store(legacy, 40231, operations=None)
        old, _ = routing.publish_active_with_previous_guarded(
            tmp_path, bind="127.0.0.1", port=40231, pid=os.getpid(), attest_storage=lambda _: storage_boundary(tmp_path, path),
        )
        monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_: True)
        monkeypatch.setattr(routing, "_listening", lambda *_args, **_kwargs: False)
        table = repair_retirement_safe_route(tmp_path, path).table
        assert routing.read_active_endpoint(tmp_path, verify_listener=False) is None
        assert storage_binding.predecessor_evidence(table) == old.to_dict()
        assert storage_binding.storage_boundary(table, old.to_dict()) == storage_boundary(tmp_path, path)
        bind_retirement_store(legacy, 40232, operations=None)
        successor, _ = RetirementPublicationRouting(routing, tmp_path, path).publish_active_with_previous_guarded(
            tmp_path, bind="127.0.0.1", port=40232, pid=os.getpid(), demote_existing=True, expected_active=None,
        )
        assert routing.read_active_endpoint(tmp_path, verify_listener=False) == successor
        assert successor.generation > old.generation
    finally:
        legacy.close()


@pytest.mark.parametrize(("exited", "incoming_opened"), [(False, True), (True, False), (True, True)])
def test_core_deleting_fence_preserves_live_writer_but_allows_verified_exit_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exited: bool, incoming_opened: bool,
) -> None:
    import time

    from agent_bridge.core_v2.actor import SessionState
    from agent_bridge.core_v2.end_retirement import persist_fence, read_fence
    from agent_bridge.core_v2.operations import OperationStore
    from agent_bridge.core_v2.session_view import SessionRegistryStore

    path, core_path = tmp_path / "bridge.db", tmp_path / "core_v2.db"
    legacy, registry = Database(path), SessionRegistryStore(core_path)
    try:
        with OperationStore(core_path) as store:
            owner = routing.publish_active(tmp_path, bind="127.0.0.1", port=40231, pid=os.getpid(), version="old")
            bind_retirement_store(legacy, owner.port, operations=store.owner_store_identity)
            if incoming_opened:
                bind_retirement_store(legacy, 40232, operations=store.owner_store_identity)
            registry.upsert(
                session_id="split", venue_id="local", cwd=str(tmp_path), secret_hex="00" * 32,
                state=SessionState.STOPPED,
            )
            legacy.create_session("split", "split", None, str(tmp_path), "local", "stopped", time.time())
            persist_fence(registry, "split", "deleting")
            legacy.delete_session("split", release_ownership=True)
            assert legacy.get_session("split") is None and not store.has_retirement_witness()
            monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_: exited)

            def publish() -> None:
                RetirementPublicationRouting(routing, tmp_path, path).publish_active_with_previous_guarded(
                    tmp_path, bind="127.0.0.1", port=40232, pid=os.getpid(), version="new",
                    demote_existing=True, expected_active=owner,
                )

            if exited and incoming_opened:
                publish()
                assert (routing.read_table(tmp_path, strict=True) or {})["active"]["version"] == "new"
            else:
                message = "incoming retirement store" if exited else "Exact retirement"
                with pytest.raises(routing.ActivePublicationRefused, match=message):
                    publish()
                assert routing.read_active_endpoint(tmp_path, verify_listener=False) == owner
            fence = read_fence(registry, "split")
            assert fence is not None and fence.phase == "deleting"
    finally:
        registry.close()
        legacy.close()


def test_crashed_writer_store_is_required_before_route_repair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from agent_bridge import retirement_store
    from agent_bridge.routing_state import repair_retirement_safe_route
    from zdd import diagnostics

    original, incoming = tmp_path / "old" / "bridge.db", tmp_path / "new" / "bridge.db"
    old_db, incoming_db = Database(original), Database(incoming)
    try:
        monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
        monkeypatch.setattr(retirement_store, "birth_identity", lambda pid: f"fixture:{pid}")
        previous = routing.publish_active(tmp_path, bind="127.0.0.1", port=40231, pid=301, version="previous")
        crashed, _ = routing.publish_active_with_previous(
            tmp_path, bind="127.0.0.1", port=40232, pid=302, version="crashed", demote_existing=True,
        )
        old_db.create_session("held", "held", None, str(tmp_path), "local", "stopped", time.time())
        operations = retain_fixture_deletion(old_db, "held")
        with monkeypatch.context() as native_owner:
            native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: crashed.pid)
            bind_retirement_store(old_db, crashed.port, operations=operations)
        with monkeypatch.context() as native_owner:
            native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: previous.pid)
            bind_retirement_store(incoming_db, previous.port, operations=None)
        monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_: True)
        monkeypatch.setattr(process_exit, "open_process", lambda pid, birth: process_exit.ProcessExitReference(
            pid, birth, lambda _: False, lambda: None,
        ))
        monkeypatch.setattr(routing, "_listening", lambda _host, port: port == previous.port)
        table = routing.read_table(tmp_path, strict=True)
        assert repair_retirement_safe_route(tmp_path, incoming).promoted is None
        assert routing.read_table(tmp_path, strict=True) == table

        def publish(path: Path) -> None:
            RetirementPublicationRouting(routing, tmp_path, path).publish_active_with_previous_guarded(
                tmp_path, bind="127.0.0.1", port=40233, pid=303, demote_existing=True, expected_active=crashed,
            )

        with pytest.raises(routing.ActivePublicationRefused, match=STORE_UNCONFIRMED):
            publish(incoming)
        assert routing.read_table(tmp_path, strict=True) == table
        with monkeypatch.context() as native_owner:
            native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: 303)
            bind_retirement_store(old_db, 40233, operations=operations)
        publish(original)
        assert (routing.read_table(tmp_path, strict=True) or {})["active"]["port"] == 40233
        assert old_db.exact_end_worktree_held("held")
    finally:
        old_db.close()
        incoming_db.close()


def test_same_port_recovery_can_verify_the_crashed_writer_after_successor_enrollment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from agent_bridge import retirement_store
    from zdd import diagnostics

    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
    monkeypatch.setattr(retirement_store, "birth_identity", lambda pid: f"fixture:{pid}")
    path = tmp_path / "bridge.db"
    db = Database(path)
    try:
        crashed = routing.publish_active(tmp_path, bind="127.0.0.1", port=40232, pid=301, version="old")
        db.create_session("held", "held", None, str(tmp_path), "local", "stopped", time.time())
        operations = retain_fixture_deletion(db, "held")
        with monkeypatch.context() as native_owner:
            native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: crashed.pid)
            bind_retirement_store(db, crashed.port, operations=operations)

        with monkeypatch.context() as native_owner:
            native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: 302)
            bind_retirement_store(db, crashed.port, operations=operations)
        monkeypatch.setattr(process_exit, "observe_original_exit", lambda pid, start: (pid, start) == (301, "301"))

        successor, _ = RetirementPublicationRouting(routing, tmp_path, path).publish_active_with_previous_guarded(
            tmp_path, bind="127.0.0.1", port=crashed.port, pid=302, demote_existing=True, expected_active=crashed,
        )
        assert routing.read_active_endpoint(tmp_path, verify_listener=False) == successor
        assert same_retirement_store(path, successor)
        assert same_retirement_store(path, crashed, original_exited=True)
        assert db.exact_end_worktree_held("held")
    finally:
        db.close()


@pytest.mark.parametrize("case", [
    "missing-boundary", "missing-after-clean-exit", "wrong-store", "pidless", "pidless-held", "inconsistent", "verified-live",
])
def test_publication_uses_recorded_storage_not_the_missing_predecessor_enrollment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    import errno
    import time

    from agent_bridge import retirement_store
    from agent_bridge.retirement_recovery import recoverable_retirement_state
    from zdd import diagnostics

    root = tmp_path / "route"
    root.mkdir()
    original, incoming = tmp_path / "original" / "bridge.db", tmp_path / "incoming" / "bridge.db"
    initial, alternate = Database(original), Database(incoming)
    missing = case in {"missing-boundary", "missing-after-clean-exit"}
    chosen = alternate if missing or case == "wrong-store" else initial
    try:
        monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
        monkeypatch.setattr(retirement_store, "birth_identity", lambda pid: f"fixture:{pid}")
        operations = None
        if case == "pidless-held":
            initial.create_session("held", "held", None, str(tmp_path), "local", "stopped", time.time())
            operations = retain_fixture_deletion(initial, "held")
            assert recoverable_retirement_state(original, predecessor_exited=True)
            assert not recoverable_retirement_state(original, predecessor_exited=False)
        old, _ = routing.publish_active_with_previous_guarded(
            root, bind="127.0.0.1", port=40231, pid=None if case.startswith("pidless") else 301,
            attest_storage=None if missing else lambda _: retirement_store.storage_boundary(root, original),
        )
        clean_exit = case == "missing-after-clean-exit"
        if clean_exit:
            assert routing.clear_if_owner(root, 301)
        if missing or case == "inconsistent":
            initial.create_session("held", "held", None, str(tmp_path), "local", "stopped", time.time())
            assert initial.retain_worktree_for_exact_end("held")

        def closed_port(*_args: Any, **_kwargs: Any) -> Any:
            assert case.startswith("pidless")
            raise ConnectionRefusedError(errno.ECONNREFUSED, "fixture: no listener")

        monkeypatch.setattr("socket.create_connection", closed_port)
        monkeypatch.setattr(
            process_exit, "observe_original_exit", lambda pid, start: case != "verified-live" and (pid, start) == (301, "301"),
        )
        with monkeypatch.context() as native_owner:
            native_owner.setattr("agent_bridge.retirement_store.os.getpid", lambda: 302)
            bind_retirement_store(chosen, 40232, operations=operations)

        def publish() -> None:
            RetirementPublicationRouting(routing, root, chosen.db_path).publish_active_with_previous_guarded(
                root, bind="127.0.0.1", port=40232, pid=302, demote_existing=True, expected_active=None if clean_exit else old,
            )

        if case in {"pidless", "verified-live"}:
            publish()
            assert (routing.read_table(root, strict=True) or {})["active"]["pid"] == 302
        else:
            with pytest.raises(routing.ActivePublicationRefused, match=STORE_UNCONFIRMED):
                publish()
            if clean_exit:
                table = routing.read_table(root, strict=True)
                assert table is not None and table.get("active") is None and table["previous"] == old.to_dict()
            else:
                assert routing.read_active_endpoint(root, verify_listener=False) == old
        if missing or case in {"inconsistent", "pidless-held"}:
            assert initial.exact_end_worktree_held("held")
    finally:
        initial.close()
        alternate.close()


@pytest.mark.parametrize("when", ["before-enrollment", "after-enrollment"])
def test_record_is_ineligible_after_operation_store_replacement(tmp_path: Path, when: str) -> None:
    from dataclasses import replace

    from agent_bridge.core_v2.operations import OperationStore

    original, core_path = tmp_path / "bridge.db", tmp_path / "core_v2.db"
    with OperationStore(core_path) as store:
        opened_operations = store.owner_store_identity
        assert opened_operations is not None
    db = Database(original)
    try:
        old = routing.publish_active(tmp_path, bind="127.0.0.1", port=40231, pid=os.getpid(), version="old")
        if when == "after-enrollment":
            bind_retirement_store(db, old.port, operations=opened_operations)
            assert same_retirement_store(original, old)
            assert not same_retirement_store(original, replace(old, process_start_time="1"))
        core_path.rename(tmp_path / "old-core.db")
        with OperationStore(core_path):
            if when == "before-enrollment":
                bind_retirement_store(db, old.port, operations=opened_operations)
            assert not same_retirement_store(original, old)
    finally:
        db.close()


@pytest.mark.parametrize("phase", [
    "stopping", "stopping-exited", "deleting", "deleting-exited", "malformed-attempt", "malformed-exited",
    "absence-only", "absence-only-exited", "wrong-absence-hash", "wrong-absence-hash-exited", "unsent", "unsent-exited",
])
def test_held_live_writer_remains_selected_and_verified_exit_can_recover_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    import time

    from agent_bridge import retirement_store
    from agent_bridge.core_v2.actor import SessionState
    from agent_bridge.core_v2.end_retirement import persist_fence, read_fence
    from agent_bridge.core_v2.operations import OperationStore, end_binding_scope
    from agent_bridge.core_v2.session_view import SessionRegistryStore
    from agent_bridge.core_v2.transports import TransportUnavailableError
    from zdd import diagnostics

    root = tmp_path / "route"
    root.mkdir()
    path, core_path = tmp_path / "bridge.db", tmp_path / "core_v2.db"
    legacy, registry = Database(path), SessionRegistryStore(core_path)
    sid, scope, key = "retained", "session:retained", "stop-key"
    try:
        monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
        monkeypatch.setattr(retirement_store, "birth_identity", lambda pid: f"fixture:{pid}")
        monkeypatch.setattr(process_exit, "observe_original_exit", lambda pid, _: phase.endswith("-exited") and pid == os.getpid())
        with OperationStore(core_path) as old, OperationStore(core_path) as successor:
            owner, _ = routing.publish_active_with_previous_guarded(
                root, bind="127.0.0.1", port=40231, pid=os.getpid(),
                attest_storage=lambda _: retirement_store.storage_boundary(root, path),
            )
            bind_retirement_store(legacy, owner.port, operations=old.owner_store_identity)
            bind_retirement_store(legacy, 40232, operations=successor.owner_store_identity)
            old.end_writer_route = successor.end_writer_route = root
            old.end_writer_port, successor.end_writer_port = owner.port, 40232
            absence = phase.startswith(("absence-only", "wrong-absence-hash"))
            record = registry.upsert(
                session_id=sid, venue_id="local", cwd=str(tmp_path), secret_hex="00" * 32,
                state=SessionState.STOPPED, launch_id="initial" if absence else None,
            )
            if absence:
                old.bind_end_target(
                    scope=end_binding_scope(scope), dedup_key=key,
                    target={"launch_id": "initial", "lineage": "initial", "created_at": record.created_at},
                )
                registry.update_runtime(
                    sid, state=SessionState.STOPPED, launch_id=None, last_acked=0, background_recovery_enabled=False,
                )
            legacy.create_session(sid, sid, None, str(tmp_path), "local", "stopped", time.time())
            assert legacy.reserve_worktree_ownership("held-worktree", sid, now=time.time())
            old.acquire(
                scope=scope, dedup_key=key, kind="end-stop",
                payload={"launch_id": "unrelated" if phase.startswith("wrong-absence-hash") else "initial"},
            )
            assert old.reserve_end_preparation(scope=scope, alternate=f"unkeyed-end:{sid}", dedup_key=key, owner="old")
            revision = persist_fence(registry, sid, "deleting" if phase.startswith("deleting") else "stopping", receipt=(scope, key))
            assert legacy.retain_worktree_for_exact_end(sid, revision=revision)
            attempt = {} if phase.startswith("malformed-") else {
                "session_id": sid, "launch_id": "initial", "remote_port": 51000, "host_pid": 201,
            }
            if absence:
                assert old.mark_end_local_teardown(
                    scope=scope, dedup_key=key, owner="old", marker={"local_teardown": None},
                )
            elif phase not in {"unsent", "unsent-exited"}:
                old.set_end_stop_attempted(scope=scope, dedup_key=key, registration=attempt, owner="old")
            receipt = old.get(scope=scope, dedup_key=key)
            fence = read_fence(registry, sid)

            def publish() -> None:
                RetirementPublicationRouting(routing, root, path).publish_active_with_previous_guarded(
                    root, bind="127.0.0.1", port=40232, pid=os.getpid(), demote_existing=True, expected_active=owner,
                )

            if not phase.endswith("-exited") or phase in {"malformed-exited", "wrong-absence-hash-exited"}:
                with pytest.raises(routing.ActivePublicationRefused, match="Exact retirement"):
                    publish()
                assert routing.read_active_endpoint(root, verify_listener=False) == owner
                if not phase.endswith("-exited"):
                    with old.end_writer_admission():
                        assert read_fence(registry, sid) == fence
            else:
                publish()
                assert (routing.read_table(root, strict=True) or {})["active"]["port"] == 40232
                with pytest.raises(TransportUnavailableError, match="session-end-writer-demoted"):
                    old.complete_end_stop(scope=scope, dedup_key=key, result={}, owner="old")
                successor.acquire(scope=scope, dedup_key="competing", kind="end-stop")
                assert not successor.reserve_end_preparation(
                    scope=scope, alternate=f"unkeyed-end:{sid}", dedup_key="competing", owner="next",
                )
            assert receipt is not None and receipt == successor.get(scope=scope, dedup_key=key)
            assert fence is not None and read_fence(registry, sid) == fence
            assert legacy.exact_end_worktree_held(sid)
            assert legacy.get_worktree_ownership("held-worktree") is not None
    finally:
        registry.close()
        legacy.close()


def test_conditional_check_revisits_retirement_at_publication_under_the_writer_slot(tmp_path: Path) -> None:
    import sqlite3
    import time
    from contextlib import closing

    path = tmp_path / "bridge.db"
    db = Database(path)
    try:
        old = routing.publish_active(tmp_path, bind="127.0.0.1", port=40231, pid=os.getpid(), version="old")
        bind_retirement_store(db, old.port, operations=None)
        with conditional_retirement_admission(db, old, operations=None, root=tmp_path) as refuse:
            with closing(sqlite3.connect(path, timeout=0)) as writer:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    writer.execute("BEGIN IMMEDIATE")
            assert refuse() is None
        db.create_session("held", "held", None, str(tmp_path), "local", "idle", time.time())
        assert db.retain_worktree_for_exact_end("held")
        with conditional_retirement_admission(db, old, operations=None, root=tmp_path) as refuse:
            assert refuse() == "Exact retirement keeps the current predecessor active"
    finally:
        db.close()


def test_conditional_attestation_requires_the_successors_opened_core_store(tmp_path: Path) -> None:
    from agent_bridge.core_v2.operations import OperationStore
    from agent_bridge.core_v2.session_view import SessionRegistryStore
    from agent_bridge.db_end_retirement import exact_end_operation_db

    path = tmp_path / "bridge.db"
    db = Database(path)
    try:
        successor = routing.publish_active(tmp_path, bind="127.0.0.1", port=40232, pid=os.getpid(), version="new")
        bind_retirement_store(db, successor.port, operations=None)
        core_path = exact_end_operation_db(path)
        registry = SessionRegistryStore(core_path)
        try:
            with OperationStore(core_path) as store:
                operations = store.owner_store_identity
                assert operations is not None and registry.owner_store_identity == operations
                predecessor = routing.publish_active(tmp_path, bind="127.0.0.1", port=40231, pid=os.getpid(), version="old")
                bind_retirement_store(db, predecessor.port, operations=operations)
                assert same_retirement_store(path, successor)
                with conditional_retirement_admission(db, predecessor, operations=operations, root=tmp_path) as admission:
                    assert admission() is None
                    with pytest.raises(routing.ActivePublicationRefused, match="incoming retirement store"):
                        admission.attest_storage(successor)
        finally:
            registry.close()
    finally:
        db.close()


def test_missing_incoming_attestation_is_not_a_forwarded_venue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_bridge.retirement_store import storage_boundary
    from zdd import diagnostics

    path = tmp_path / "bridge.db"
    db = Database(path)
    try:
        monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
        old, _ = routing.publish_active_with_previous_guarded(
            tmp_path, bind="127.0.0.1", port=40231, pid=301,
            attest_storage=lambda _: storage_boundary(tmp_path, path),
        )
        monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_: True)
        with pytest.raises(routing.ActivePublicationRefused, match="incoming retirement store"):
            publish_daemon_route_unless_forwarded(
                tmp_path, bind="127.0.0.1", port=40232, pid=302, version="new",
                source_retirement_db=path, source_retirement_held=lambda: False,
            )
        assert routing.read_active_endpoint(tmp_path, verify_listener=False) == old
    finally:
        db.close()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux exact preparer identity")
@pytest.mark.parametrize("evidence", ["successor", "foreign", "unpaired", "fenceless", "mixed", "extra-fence"])
def test_only_the_exact_successors_paired_custody_is_exempt(
    tmp_path: Path, evidence: str, caplog: pytest.LogCaptureFixture,
) -> None:
    import time

    from agent_procutil._daemon_instance_identity import birth_identity
    from agent_bridge.core_v2.actor import SessionState
    from agent_bridge.core_v2.end_retirement import persist_fence, read_fence
    from agent_bridge.core_v2.operations import OperationStore
    from agent_bridge.core_v2.session_view import SessionRegistryStore
    from agent_bridge.core_v2.stop_forward_custody import capture_stop_preparer
    from agent_bridge.db_end_retirement import source_retirement_admission
    from agent_bridge.retirement_owner import _preparer_is_owner

    path = tmp_path / "bridge.db"
    core_path = tmp_path / "core_v2.db"
    sid, scope, key = "held", "session:held", "stop-key"
    legacy = Database(path)
    registry = SessionRegistryStore(core_path)
    try:
        with OperationStore(core_path) as store:
            owner = routing.publish_active(tmp_path, bind="127.0.0.1", port=40231, pid=os.getpid(), version="new")
            bind_retirement_store(legacy, owner.port, operations=store.owner_store_identity)
            assert same_retirement_store(path, owner)
            birth = capture_stop_preparer()
            assert birth is not None
            assert _preparer_is_owner(birth, os.getpid(), birth_identity(os.getpid()))
            if evidence == "foreign":
                birth["pid"] = os.getpid() + 1
            store.acquire(scope=scope, dedup_key=key, kind="end-stop")
            assert store.reserve_end_preparation(
                scope=scope, alternate=f"unkeyed-end:{sid}", dedup_key=key, owner="fixture", birth=birth,
            )
            if evidence != "fenceless":
                registry.upsert(
                    session_id=sid, venue_id="local", cwd=str(tmp_path), secret_hex="00" * 32,
                    state=SessionState.STOPPED,
                )
                legacy.create_session(sid, sid, None, str(tmp_path), "local", "stopped", time.time())
                revision = persist_fence(
                    registry, sid, "stopping", receipt=(scope, key) if evidence != "unpaired" else None,
                )
                assert legacy.retain_worktree_for_exact_end(sid, revision=revision)
                fence = read_fence(registry, sid)
                assert fence is not None and fence.revision == revision
            if evidence == "mixed":
                store.acquire(scope="session:other", dedup_key=key, kind="end-stop")
                assert store.reserve_end_preparation(
                    scope="session:other", alternate="unkeyed-end:other", dedup_key=key, owner="fixture", birth=birth,
                )
            if evidence == "extra-fence":
                registry.upsert(
                    session_id="split", venue_id="local", cwd=str(tmp_path), secret_hex="00" * 32,
                    state=SessionState.STOPPED,
                )
                persist_fence(registry, "split", "deleting")
            with source_retirement_admission(path) as held:
                assert held()
            with caplog.at_level("DEBUG"), source_retirement_admission(path, successor=owner) as held:
                with routing.routing_lock(tmp_path, deadline=time.monotonic() + 1):
                    assert held() is (evidence != "successor"), caplog.messages[-3:]
            assert legacy.exact_end_worktree_held(sid) is (evidence != "fenceless")
            receipt = store.get(scope=scope, dedup_key=key)
            assert receipt is not None and receipt.result is not None
    finally:
        registry.close()
        legacy.close()
