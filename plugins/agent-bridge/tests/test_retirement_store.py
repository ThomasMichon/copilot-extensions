"""Verify retirement preflight against the predecessor's store, not incoming config."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest
from zdd import process_exit, routing

from agent_bridge.db import Database
from agent_bridge.retirement_store import (
    STORE_UNCONFIRMED,
    bind_retirement_store,
    conditional_retirement_admission,
    same_retirement_store,
)
from agent_bridge.routing_state import RetirementPublicationRouting


@pytest.mark.parametrize("held", [False, True])
def test_conditional_restart_uses_captured_store_not_caller_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], held: bool,
) -> None:
    import argparse
    import json
    import time
    from functools import partial
    from types import SimpleNamespace

    from agent_bridge import retirement_store, service_process_cli
    from zdd import diagnostics
    from zdd.conditional import ConditionalCutover, RuntimeAttestation, RuntimeSnapshot

    db = Database(tmp_path / "bridge.db")
    try:
        pid = os.getpid()
        monkeypatch.setattr(diagnostics, "process_start_time", lambda who: str(who))
        monkeypatch.setattr(retirement_store, "birth_identity", lambda who: f"fixture:{who}")
        old = routing.publish_active(tmp_path, bind="127.0.0.1", port=61001, pid=pid, version="0.0.1")
        bind_retirement_store(db, old.port, operations=None)
        if held:
            db.create_session("held", "held", None, str(tmp_path), "local", "stopped", time.time())
            assert db.retain_worktree_for_exact_end("held")
        calls: list[str] = []

        def terminate_candidate(candidate_pid: int, _start: str | None, **_kwargs: Any) -> dict[str, bool]:
            assert candidate_pid == pid + 1
            return {"killed": True, "identity_verified": True, "exit_confirmed": True}

        def drain(*_args: Any) -> dict[str, bool]:
            calls.append("drain")
            return {"drained": True, "clean": True, "forced": False}

        monkeypatch.setattr(diagnostics, "terminate_pid_if_identity", terminate_candidate)
        monkeypatch.setattr("agent_bridge.config.load_config", lambda: pytest.fail("ambient config"))
        snapshot = RuntimeSnapshot(
            "fixture",
            spawn_passive=lambda _: SimpleNamespace(pid=pid + 1, poll=lambda: None),
            attest=lambda endpoint: RuntimeAttestation(
                endpoint.pid, endpoint.process_start_time, endpoint.version, "fixture", True,
            ),
            make_client=lambda _: pytest.fail("uncaptured client"),
            retire=lambda *_: calls.append("retire"),
            confirm_retired=lambda *_: True,
            drain_predecessor=drain,
            undrain_predecessor=lambda _: None,
            adopt_successor=lambda _: {"adopted": True},
            publication_admission=partial(conditional_retirement_admission, db, operations=None),
        )
        request = ConditionalCutover(old, selected_is_newer=lambda *_: True, capture_runtime=lambda _: snapshot)
        args = argparse.Namespace(
            json=True, force=False, recover=False, health_timeout=1, drain_timeout=1, service_action="restart",
        )
        with pytest.raises(SystemExit) as exc:
            service_process_cli._cmd_service(args, conditional=request, routing_dir=tmp_path)
        assert exc.value.code == int(held)
        assert json.loads(capsys.readouterr().out)["ok"] is not held
        assert ((routing.read_table(tmp_path) or {})["active"] == old.to_dict()) is held
        assert calls == ([] if held else ["drain", "retire"])
    finally:
        db.close()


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
        publish(original)
        assert (routing.read_table(tmp_path, strict=True) or {})["active"]["version"] == "new"
    finally:
        incumbent.close()
        successor_db.close()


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


def test_conditional_check_revisits_retirement_at_publication_under_the_writer_slot(tmp_path: Path) -> None:
    import sqlite3
    import time
    from contextlib import closing

    path = tmp_path / "bridge.db"
    db = Database(path)
    try:
        old = routing.publish_active(tmp_path, bind="127.0.0.1", port=40231, pid=os.getpid(), version="old")
        bind_retirement_store(db, old.port, operations=None)
        with conditional_retirement_admission(db, old, operations=None) as refuse:
            with closing(sqlite3.connect(path, timeout=0)) as writer:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    writer.execute("BEGIN IMMEDIATE")
            assert refuse() is None
        db.create_session("held", "held", None, str(tmp_path), "local", "idle", time.time())
        assert db.retain_worktree_for_exact_end("held")
        with conditional_retirement_admission(db, old, operations=None) as refuse:
            assert refuse() == "Exact retirement keeps the current predecessor active"
    finally:
        db.close()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux exact preparer identity")
@pytest.mark.parametrize("evidence", ["successor", "foreign", "unpaired"])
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
            registry.upsert(
                session_id=sid, venue_id="local", cwd=str(tmp_path), secret_hex="00" * 32,
                state=SessionState.STOPPED,
            )
            legacy.create_session(sid, sid, None, str(tmp_path), "local", "stopped", time.time())
            revision = persist_fence(registry, sid, "stopping", receipt=(scope, key) if evidence != "unpaired" else None)
            assert legacy.retain_worktree_for_exact_end(sid, revision=revision)
            fence = read_fence(registry, sid)
            assert fence is not None and fence.revision == revision
            with source_retirement_admission(path) as held:
                assert held()
            with caplog.at_level("DEBUG"), source_retirement_admission(path, successor=owner) as held:
                with routing.routing_lock(tmp_path, deadline=time.monotonic() + 1):
                    assert held() is (evidence != "successor"), caplog.messages[-3:]
            assert legacy.exact_end_worktree_held(sid)
            receipt = store.get(scope=scope, dedup_key=key)
            assert receipt is not None and receipt.result is not None
    finally:
        registry.close()
        legacy.close()
