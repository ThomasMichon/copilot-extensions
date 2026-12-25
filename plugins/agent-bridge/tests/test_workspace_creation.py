"""Standalone creation retains one allocation, native session and first turn."""

import asyncio
from argparse import Namespace
from collections.abc import Awaitable, Callable
import hashlib
import json
import os
import sys
import subprocess
import time
import sqlite3
from dataclasses import replace
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from agent_procutil import no_window_kwargs
from fastapi import HTTPException

from agent_bridge import workspace_creation, acquisition_authority
from agent_bridge.acquisition_contract import AcquisitionRefused
from agent_bridge.acquisition_store import AcquisitionStore
from agent_bridge.client import BridgeClient, BridgeClientError
from agent_bridge.session_status import SessionStatus
from agent_bridge.session_start_models import StartSessionRequest
from agent_bridge.session_manager import Session
from agent_bridge.transport import SpawnTarget
from test_acquisition_runtime import rig as _connected_rig

rig = _connected_rig

pytestmark = pytest.mark.contract("agent_bridge.workspace_creation")

OwnerCommand = Callable[[list[str], str | None], Awaitable[dict[str, Any]]]
NativeOwner = tuple[Path, OwnerCommand, list[str]]


@pytest.mark.asyncio
async def test_original_creation_custody_refuses_ordinary_allocation(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.creation_custody import CreationJournal, CreationRequest
    from test_runtime_custody import enrolled

    rig = creation_rig
    owner, _producer, admission = enrolled(rig.db)
    digest = hashlib.sha256(json.dumps([rig.target.project, "logical-work"]).encode()).hexdigest()
    request = CreationRequest.capture("workspace", digest, {
        "target": json.loads(rig.target.to_json()), "options": {}, "prompt": "Original work",
    })
    row = CreationJournal(rig.db).claim(request, owner, admission)
    monkeypatch.setattr(
        rig.manager, "start_session", lambda *_a, **_k: pytest.fail("must not launch"),
    )
    with pytest.raises(AcquisitionRefused) as refused:
        await workspace_creation.start(
            rig.manager, rig.target, key="logical-work", prompt="Original work",
        )
    assert refused.value.code == "creation_custody_required"
    assert not rig.calls
    assert not rig.manager.list_sessions()
    assert CreationJournal(rig.db).read(request) == row


def _plugin_target(base: list[str], automatic: list[str]) -> SpawnTarget:
    return SpawnTarget(
        type="local", project="example", copilot_args=[*base, *automatic],
        static_plugin_args={"base": list(base), "automatic": list(automatic)},
    )


def test_creation_identity_ignores_automatic_plugin_drift_but_not_caller_args() -> None:
    from agent_bridge.creation_allocation import creation_request
    from agent_bridge.spawn_target import (
        creation_facts_match, normalized_creation_facts_digest, normalized_creation_target_facts,
        raw_creation_facts_digest,
    )

    original = _plugin_target(["--model", "m"], ["--plugin-dir", "a"])
    drifted = _plugin_target(["--model", "m"], ["--plugin-dir", "b"])
    changed = _plugin_target(["--model", "n"], ["--plugin-dir", "a"])
    requests = [creation_request(target, "key", "go", {}) for target in (original, drifted, changed)]
    facts = [json.loads(request.facts_json) for request in requests]
    identity = [normalized_creation_facts_digest(fact) for fact in facts]
    assert identity[0] == identity[1] != identity[2]
    assert creation_facts_match(facts[0], facts[1]) and not creation_facts_match(facts[0], facts[2])
    # The persisted digest stays raw, and retained launch facts keep the automatic arguments.
    assert requests[0].facts_digest == raw_creation_facts_digest(facts[0]) != requests[1].facts_digest
    assert facts[1]["target"]["copilot_args"] == ["--model", "m", "--plugin-dir", "b"]
    legacy = [normalized_creation_facts_digest(workspace_creation.creation_facts(target, "go", {}))
              for target in (original, drifted, changed)]
    assert legacy[0] == legacy[1] != legacy[2]
    assert workspace_creation.creation_facts(original, "other", {}) != workspace_creation.creation_facts(original, "go", {})
    keyed = [normalized_creation_target_facts(json.loads(target.to_json())) for target in (original, drifted, changed)]
    assert keyed[0] == keyed[1] != keyed[2]


def _keyed_payload(target: SpawnTarget) -> dict[str, Any]:
    from agent_bridge.core_v2.session_view import serialize_spawn_target

    return {"target": serialize_spawn_target(target), "agent_name": "worker"}


def test_keyed_create_resolution_keeps_pre_upgrade_raw_binding_strict(tmp_path: Path) -> None:
    from agent_bridge.core_v2.operations import OperationConflictError
    from agent_bridge.core_v2.facade_compat import resolve_keyed_create_id
    from agent_bridge.core_v2.session_view import SessionRegistryStore, canonical_payload_hash

    store = SessionRegistryStore(tmp_path / "sessions.db")
    current = _keyed_payload(_plugin_target(["--flag-a"], ["--plugin-dir", "/p1"]))
    # Earlier releases bound create keys with only the raw payload hash.
    store.resolve_create_key("legacy-key", canonical_payload_hash(current), "v2-legacy")
    assert resolve_keyed_create_id(store, "legacy-key", current, "v2-new") == "v2-legacy"
    for changed in (["--flag-b"], ["--plugin-dir", "/p1"]), (["--flag-a"], ["--plugin-dir", "/p2"]):
        with pytest.raises(OperationConflictError):
            resolve_keyed_create_id(store, "legacy-key", _keyed_payload(_plugin_target(*changed)), "v2-new")
    assert resolve_keyed_create_id(store, "new-key", current, "v2-new") == "v2-new"


def test_creation_plugin_drift_killswitch_restores_raw_target_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2.operations import OperationConflictError
    from agent_bridge.core_v2.facade_compat import resolve_keyed_create_id
    from agent_bridge.core_v2.session_view import SessionRegistryStore, serialize_spawn_target
    from agent_bridge.spawn_target import CREATION_PLUGIN_DRIFT_KILLSWITCH_GUID, creation_facts_match

    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(tmp_path / "killswitch.json"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    targets = [_plugin_target(["--flag-a"], automatic) for automatic in (["--plugin-dir", "/p1"], ["--plugin-dir", "/p2"])]
    facts = [{"target": serialize_spawn_target(target), "options": {}} for target in targets]
    assert creation_facts_match(facts[0], facts[1]) is True
    monkeypatch.setenv("CE_KILLSWITCH", CREATION_PLUGIN_DRIFT_KILLSWITCH_GUID)
    assert creation_facts_match(facts[0], facts[1]) is False
    store = SessionRegistryStore(tmp_path / "sessions.db")
    assert resolve_keyed_create_id(store, "key", _keyed_payload(targets[0]), "v2-a") == "v2-a"
    with pytest.raises(OperationConflictError):
        resolve_keyed_create_id(store, "key", _keyed_payload(targets[1]), "v2-b")
    monkeypatch.delenv("CE_KILLSWITCH")
    # A key bound while tripped retains no normalized hash, so it stays strict after reset.
    with pytest.raises(OperationConflictError):
        resolve_keyed_create_id(store, "key", _keyed_payload(targets[1]), "v2-b")


def test_keyed_v2_resolution_survives_drift_killswitch_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_bridge.core_v2.operations import OperationConflictError
    from agent_bridge.core_v2.facade_compat import resolve_keyed_create_id
    from agent_bridge.core_v2.session_view import SessionRegistryStore
    from agent_bridge.spawn_target import CREATION_PLUGIN_DRIFT_KILLSWITCH_GUID

    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(tmp_path / "killswitch.json"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    store = SessionRegistryStore(tmp_path / "sessions.db")
    original = _keyed_payload(_plugin_target(["--flag-a"], ["--plugin-dir", "/p1"]))
    drifted = _keyed_payload(_plugin_target(["--flag-a"], ["--plugin-dir", "/p2"]))
    # Bound untripped, with no v2_sessions record ever persisted.
    sid = resolve_keyed_create_id(store, "key", original, "v2-a")
    assert store.get(sid) is None
    assert resolve_keyed_create_id(store, "key", drifted, "v2-b") == sid
    monkeypatch.setenv("CE_KILLSWITCH", CREATION_PLUGIN_DRIFT_KILLSWITCH_GUID)
    assert resolve_keyed_create_id(store, "key", original, "v2-c") == sid
    with pytest.raises(OperationConflictError):
        resolve_keyed_create_id(store, "key", drifted, "v2-d")


def test_predecessor_schema_without_normalized_facts_digest_requires_writable_preparation(tmp_path: Any) -> None:
    from agent_bridge.creation_custody import legacy_creation
    from agent_bridge.db import Database
    from agent_bridge.db_adoption import open_existing_writable

    path = tmp_path / "bridge.db"
    prepared = Database(path)
    legacy_creation(prepared, "workspace", "a" * 64, "b" * 64, normalized_facts_digest="c" * 64)
    prepared.close()
    passive = Database(path, read_only=True)
    try:
        # A predecessor (pre-upgrade) database lacks the normalized identity column.
        with sqlite3.connect(path) as conn:
            conn.execute("ALTER TABLE workspace_embodiments DROP COLUMN normalized_facts_digest")
        conn.close()
        before = path.read_bytes()
        with pytest.raises(ValueError, match="preparation"):
            Database(path, read_only=True)
        with pytest.raises(ValueError, match="preparation"):
            open_existing_writable(passive)
        assert path.read_bytes() == before
    finally:
        passive.close()

    Database(path).close()  # supported writable preparation adds the column
    passive = Database(path, read_only=True)
    writable = open_existing_writable(passive)
    try:
        assert [row["key_digest"] for row in writable.execute_read(
            "SELECT key_digest FROM workspace_embodiments")] == ["a" * 64]
        row = legacy_creation(writable, "workspace", "d" * 64, "e" * 64, normalized_facts_digest="f" * 64)
        assert row["normalized_facts_digest"] == "f" * 64
    finally:
        writable.close()
        passive.close()

    # A malformed column is refused the same way.
    malformed = tmp_path / "malformed.db"
    Database(malformed).close()
    with sqlite3.connect(malformed) as conn:
        conn.execute("ALTER TABLE workspace_embodiments DROP COLUMN normalized_facts_digest")
        conn.execute("ALTER TABLE workspace_embodiments ADD COLUMN normalized_facts_digest INTEGER")
    conn.close()
    with pytest.raises(ValueError, match="preparation"):
        Database(malformed, read_only=True)


@pytest.fixture
def creation_rig(rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    from agent_bridge import local_launch_preparation

    async def resolve(target: SpawnTarget, **_kwargs: Any) -> tuple[list[str], str | None, dict[str, str]]:
        return ["copilot", "--acp", "--stdio"], target.cwd, {}

    monkeypatch.setattr(local_launch_preparation, "resolve_local_launch", resolve)
    row: dict[str, Any] = {
        "id": "worktree-a", "repo": "test-project", "path": str(tmp_path),
        "creation_nonce": "original-allocation", "session_count": 0, "status": "active",
        "last_session_id": None, "execution_leg": None, "execution_leg_opaque": False,
        "session_backend": None, "session_backend_opaque": False, "sessions_indexed": True,
    }

    async def command(args: list[str], project: str | None) -> dict[str, Any]:
        rig.calls.append((args, project))
        assert project == "test-project"
        if args[0] == "create":
            return {"worktree": dict(row), "creation": {"version": 1, "status": "complete"}}
        if args[0] == "list":
            return {"worktrees": [dict(row)]}
        if args[0] == "record":
            return {"version": 1, "ok": True, "worktree": {
                **row, "last_session_id": row.get("last_session_id") or rig.head["id"],
            }}
        if args[0] == "head-session":
            return {
                "tracked": True, "head_session": rig.head["id"],
                "active": bool(rig.head["id"]), "state": "active" if rig.head["id"] else None,
            }
        assert args[0] == "bind-session"
        rig.head["id"] = args[args.index("--session-id") + 1]
        row["session_count"] = 1
        row["last_session_id"] = rig.head["id"]
        return {"ok": True}

    monkeypatch.setattr(workspace_creation, "worktree_command", command)
    rig.command = command
    rig.row = row
    rig.target = SpawnTarget(type="local", project="test-project", cwd=str(tmp_path))
    return rig


@pytest.mark.asyncio
@pytest.mark.parametrize("generation", [37, 38, 39, 40, 41])
async def test_finalizing_workspace_matches_frozen_retryable_http_refusal(
    creation_rig: Any, generation: int,
) -> None:
    fixture = json.loads(
        (Path(__file__).resolve().parents[1] / "contract/fixtures/http/current"
         / f"workspace-finalization-retry-generation-{generation}.json").read_text(encoding="utf-8")
    )
    assert fixture["captured_from"]["protocol_generation"] == generation
    rig = creation_rig
    rig.row["status"] = "finalizing"
    request = StartSessionRequest.model_validate(fixture["request"]["json"])
    with pytest.raises(HTTPException) as refused:
        await workspace_creation.start_request(
            request, rig.manager, rig.target,
            agent_name=None, env={}, source="caller-settings",
        )
    assert {
        "status": refused.value.status_code,
        "json": {"detail": refused.value.detail},
    } == fixture["response"]
    assert rig.db.execute_read(
        "SELECT state FROM workspace_embodiments"
    )[0]["state"] == "allocated"
    assert not rig.manager.list_sessions()
    assert not rig.db.execute_read("SELECT * FROM turns")
    assert not rig.db.execute_read("SELECT 1 FROM acquisition_launch_gates")


@pytest.mark.asyncio
async def test_finalizing_workspace_retains_retryable_original_allocation(creation_rig: Any) -> None:
    rig = creation_rig
    rig.row["status"] = "finalizing"
    for _ in range(2):
        with pytest.raises(AcquisitionRefused) as refused:
            await workspace_creation.start(
                rig.manager, rig.target, key="logical-work", prompt="Do the work",
            )
        assert refused.value.code == "transition_pending"
        assert refused.value.effect is None
        assert rig.db.execute_read(
            "SELECT state FROM workspace_embodiments"
        )[0]["state"] == "allocated"
    assert not rig.manager.list_sessions()
    assert not rig.db.execute_read("SELECT * FROM turns")
    assert not rig.db.execute_read("SELECT 1 FROM acquisition_launch_gates")
    assert not any(args[0] == "head-session" for args, _ in rig.calls)
    rig.row["status"] = "active"
    _, receipt = await workspace_creation.start(
        rig.manager, rig.target, key="logical-work", prompt="Do the work",
    )
    assert receipt["worktree"]["id"] == rig.row["id"]
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1
    assert len(rig.manager.list_sessions()) == 1
    assert len(rig.db.execute_read("SELECT * FROM turns")) == 1
    await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_read", [1, 2])
@pytest.mark.parametrize("projected", [False, True])
async def test_missing_exact_record_retains_allocation_for_exact_replay(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch, missing_read: int, projected: bool,
) -> None:
    rig = creation_rig
    command: OwnerCommand = rig.command
    reads = 0

    async def lagging_owner(args: list[str], project: str | None) -> dict[str, Any]:
        nonlocal reads
        result = await command(args, project)
        if args[0] == "record":
            reads += 1
            if reads == missing_read:
                result["ok"] = False
                result["worktree"] = None
                result["error"] = {"code": "record-unavailable"}
            if projected:
                result["projection"] = {"quality": "current"}
        return result

    monkeypatch.setattr(workspace_creation, "worktree_command", lagging_owner)
    with pytest.raises(AcquisitionRefused) as refused:
        await workspace_creation.start(
            rig.manager, rig.target, key="logical-work", prompt="Do the work",
        )
    assert refused.value.code == "owner_refused"
    saved = rig.db.execute_read("SELECT state,session_id,worktree_json FROM workspace_embodiments")[0]
    assert saved["state"] == "allocated"
    assert not rig.manager.list_sessions()
    assert not rig.db.execute_read("SELECT * FROM turns")
    assert not rig.db.execute_read("SELECT 1 FROM acquisition_launch_gates")
    session, receipt = await workspace_creation.start(
        rig.manager, rig.target, key="logical-work", prompt="Do the work",
    )
    assert session.session_id == saved["session_id"]
    assert receipt["worktree"]["id"] == rig.row["id"]
    assert receipt["native_session_id"] == rig.head["id"]
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1
    assert len(rig.manager.list_sessions()) == len(rig.db.execute_read("SELECT * FROM turns")) == 1
    await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metadata",
    [
        {"projection": {"quality": "advisory"}},
        {"projection": {"quality": "current"}, "availability": {"status": "stale"}},
        {"availability": {"status": "stale"}},
        {"projection": {}},
        {"projection": "invalid"},
    ],
)
async def test_noncurrent_roster_does_not_override_exact_owner(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch, metadata: dict[str, Any],
) -> None:
    rig = creation_rig
    command: OwnerCommand = rig.command

    async def stale_owner(args: list[str], project: str | None) -> dict[str, Any]:
        result = await command(args, project)
        if args[0] == "list":
            result.update(metadata)
        return result

    monkeypatch.setattr(workspace_creation, "worktree_command", stale_owner)
    first, _ = await workspace_creation.start(rig.manager, rig.target, key="logical-work")
    replay, _ = await workspace_creation.start(rig.manager, rig.target, key="logical-work")
    assert replay is first
    assert rig.db.execute_read("SELECT state FROM workspace_embodiments")[0]["state"] == "complete"
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1
    assert len(rig.manager.list_sessions()) == 1
    assert not rig.db.execute_read("SELECT * FROM turns")
    assert not rig.db.execute_read("SELECT 1 FROM acquisition_launch_gates")
    assert not any(args[0] == "list" for args, _ in rig.calls)
    await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blocker", [None, "native", "turn", "session", "gate", "head", "status", "count", "nonce"],
)
async def test_legacy_terminal_reconciles_only_unstarted_original_allocation(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, blocker: str | None,
) -> None:
    rig = creation_rig
    command: OwnerCommand = rig.command

    async def legacy_missing_owner(args: list[str], project: str | None) -> dict[str, Any]:
        if args[0] == "record":
            return {"worktrees": []}
        return await command(args, project)

    monkeypatch.setattr(workspace_creation, "worktree_command", legacy_missing_owner)
    with pytest.raises(AcquisitionRefused) as failed_read:
        await workspace_creation.start(rig.manager, rig.target, key="logical-work", prompt="Do the work")
    assert failed_read.value.code == "owner_response_invalid"
    assert rig.db.execute_read("SELECT state FROM workspace_embodiments")[0]["state"] == "allocated"
    # Reproduce a terminal journal written by the historical roster-based reader.
    rig.db.execute_write("UPDATE workspace_embodiments SET state='terminal'")
    original = dict(rig.db.execute_read("SELECT * FROM workspace_embodiments")[0])
    assert original["state"] == "terminal" and original["native_session_id"] is None
    monkeypatch.setattr(workspace_creation, "worktree_command", command)
    if blocker == "native":
        rig.db.execute_write("UPDATE workspace_embodiments SET native_session_id='retired-native'")
    elif blocker == "turn":
        rig.db.execute_write("UPDATE workspace_embodiments SET turn_index=0")
    elif blocker == "session":
        rig.db.execute_write(
            "INSERT INTO sessions (id,name,status,created_at,updated_at) VALUES (?,?,'ended',?,?)",
            (original["session_id"], "Retired original", time.time(), time.time()),
        )
    elif blocker == "gate":
        from agent_bridge.acquisition_store import AcquisitionStore

        AcquisitionStore(rig.db).gate_workspace(
            rig.row["id"], "other-delivery", "acp", "other-session", None, "agent-bridge",
        )
    elif blocker == "head":
        rig.head["id"] = "existing-native"
    elif blocker == "status":
        rig.row.pop("status")
    elif blocker == "count":
        rig.row["session_count"] = 1
    elif blocker == "nonce":
        rig.row["creation_nonce"] = "replacement-allocation"
    if blocker is not None:
        with pytest.raises(AcquisitionRefused) as refused:
            await workspace_creation.start(
                rig.manager, rig.target, key="logical-work", prompt="Do the work",
            )
        expected = (
            "creation_conflict" if blocker == "nonce"
            else "owner_response_invalid" if blocker == "status"
            else "creation_terminal"
        )
        assert refused.value.code == expected
        assert rig.db.execute_read("SELECT state FROM workspace_embodiments")[0]["state"] == "terminal"
        assert not rig.manager.list_sessions()
        assert not rig.db.execute_read("SELECT * FROM turns")
        assert sum(args[0] == "create" for args, _ in rig.calls) == 1
        assert "Reconciling pre-launch terminal embodiment" not in caplog.text
        return
    session, receipt = await workspace_creation.start(
        rig.manager, rig.target, key="logical-work", prompt="Do the work",
    )
    assert session.session_id == original["session_id"]
    assert receipt["worktree"]["id"] == rig.row["id"]
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1
    assert len(rig.manager.list_sessions()) == len(rig.db.execute_read("SELECT * FROM turns")) == 1
    assert "Reconciling pre-launch terminal embodiment" in caplog.text
    await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "changed", "code"),
    [
        ("creation_nonce", "replacement-allocation", "creation_conflict"),
        ("status", None, "owner_response_invalid"),
    ],
)
async def test_allocation_change_during_revalidation_prevents_native_start(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch, field: str, changed: Any, code: str,
) -> None:
    rig = creation_rig
    command: OwnerCommand = rig.command
    reads = 0

    async def changed_owner(args: list[str], project: str | None) -> dict[str, Any]:
        nonlocal reads
        if args[0] == "record":
            reads += 1
            if reads == 2:
                rig.row[field] = changed
        return await command(args, project)

    monkeypatch.setattr(workspace_creation, "worktree_command", changed_owner)
    with pytest.raises(AcquisitionRefused) as refused:
        await workspace_creation.start(rig.manager, rig.target, key="logical-work")
    assert refused.value.code == code
    assert not rig.manager.list_sessions()
    assert not rig.db.execute_read("SELECT * FROM turns")
    assert not rig.db.execute_read("SELECT 1 FROM acquisition_launch_gates")
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1


@pytest.mark.asyncio
async def test_known_terminal_workspace_still_permanently_refuses_replay(creation_rig: Any) -> None:
    rig = creation_rig
    rig.row["status"] = "finalized"
    for _ in range(2):
        with pytest.raises(AcquisitionRefused) as refused:
            await workspace_creation.start(rig.manager, rig.target, key="logical-work")
        assert refused.value.code == "creation_terminal"
    assert rig.db.execute_read("SELECT state FROM workspace_embodiments")[0]["state"] == "terminal"
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1
    assert not rig.manager.list_sessions()
    assert not rig.db.execute_read("SELECT * FROM turns")


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [
    ("path", "/other-workspace"), ("creation_nonce", "replacement-allocation"),
])
async def test_changed_terminal_record_cannot_terminalize_original_allocation(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch, field: str, value: str,
) -> None:
    rig = creation_rig
    command: OwnerCommand = rig.command
    reads = 0

    async def replaced_owner(args: list[str], project: str | None) -> dict[str, Any]:
        nonlocal reads
        result = await command(args, project)
        if args[0] == "record":
            reads += 1
            if reads == 2:
                result["worktree"].update({field: value, "status": "finalized"})
        return result

    monkeypatch.setattr(workspace_creation, "worktree_command", replaced_owner)
    with pytest.raises(AcquisitionRefused) as failure:
        await workspace_creation.start(rig.manager, rig.target, key="logical-work")
    assert failure.value.code == "creation_conflict"
    original = dict(rig.db.execute_read("SELECT * FROM workspace_embodiments")[0])
    assert original["state"] == "allocated"
    assert not rig.manager.list_sessions()
    assert not rig.db.execute_read("SELECT * FROM turns")
    monkeypatch.setattr(workspace_creation, "worktree_command", command)
    session, receipt = await workspace_creation.start(rig.manager, rig.target, key="logical-work")
    assert session.session_id == original["session_id"]
    assert receipt["worktree"]["path"] == rig.row["path"]
    assert receipt["worktree"]["creation_nonce"] == rig.row["creation_nonce"]
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_exact_lost_response_replay_keeps_workspace_session_and_turn(creation_rig: Any) -> None:
    rig = creation_rig
    first, result = await workspace_creation.start(
        rig.manager, rig.target, key="logical-work", prompt="Do the work", agent_name="worker",
    )
    second, replay = await workspace_creation.start(
        rig.manager, rig.target, key="logical-work", prompt="Do the work", agent_name="worker",
    )
    assert first is second
    assert result["native_session_id"] == replay["native_session_id"] == rig.head["id"]
    assert result["turn_index"] == replay["turn_index"] == 0
    assert replay["replayed"]
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1
    assert sum(args[0] == "bind-session" for args, _ in rig.calls) == 1
    assert len(rig.manager.list_sessions()) == 1
    assert len(rig.db.execute_read("SELECT * FROM turns")) == 1
    with pytest.raises(AcquisitionRefused, match="different embodiment facts"):
        await workspace_creation.start(rig.manager, rig.target, key="logical-work", prompt="Changed", agent_name="worker")
    await asyncio.sleep(0)


def _drifting_target(
    rig: Any, base: list[str], automatic: list[str], suffix: tuple[str, ...] = (),
) -> SpawnTarget:
    target: SpawnTarget = replace(
        rig.target, copilot_args=[*base, *automatic, *suffix],
        static_plugin_args={"base": list(base), "automatic": list(automatic)},
    )
    return target


@pytest.mark.asyncio
async def test_automatic_plugin_drift_replays_but_caller_args_conflict(creation_rig: Any) -> None:
    rig = creation_rig
    first, result = await workspace_creation.start(
        rig.manager, _drifting_target(rig, ["--flag-a"], ["--plugin-dir", "/p1"]),
        key="logical-work", prompt="Do the work", agent_name="worker",
    )
    second, replay = await workspace_creation.start(
        rig.manager, _drifting_target(rig, ["--flag-a"], ["--plugin-dir", "/p1", "--plugin-dir", "/p2"]),
        key="logical-work", prompt="Do the work", agent_name="worker",
    )
    assert first is second and replay["replayed"]
    assert replay["native_session_id"] == result["native_session_id"] == rig.head["id"]
    assert rig.row["id"] == "worktree-a" and len(rig.manager.list_sessions()) == 1
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1
    with pytest.raises(AcquisitionRefused) as refused:
        await workspace_creation.start(
            rig.manager, _drifting_target(rig, ["--flag-b"], ["--plugin-dir", "/p1"]),
            key="logical-work", prompt="Do the work", agent_name="worker",
        )
    assert refused.value.code == "creation_conflict"


@pytest.mark.asyncio
async def test_automatic_plugin_drift_keeps_trailing_caller_args_in_identity(creation_rig: Any) -> None:
    rig = creation_rig
    first, _ = await workspace_creation.start(
        rig.manager, _drifting_target(rig, ["--flag-a"], ["--plugin-dir", "/p1"], ("--agent", "a")),
        key="logical-work", prompt="Do the work", agent_name="worker",
    )
    second, replay = await workspace_creation.start(
        rig.manager, _drifting_target(rig, ["--flag-a"], ["--plugin-dir", "/p2"], ("--agent", "a")),
        key="logical-work", prompt="Do the work", agent_name="worker",
    )
    assert first is second and replay["replayed"]
    with pytest.raises(AcquisitionRefused) as refused:
        await workspace_creation.start(
            rig.manager, _drifting_target(rig, ["--flag-a"], ["--plugin-dir", "/p1"], ("--agent", "b")),
            key="logical-work", prompt="Do the work", agent_name="worker",
        )
    assert refused.value.code == "creation_conflict"
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1


@pytest.mark.asyncio
async def test_ordinary_creation_exact_replay_survives_drift_killswitch_trip(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_bridge.spawn_target import CREATION_PLUGIN_DRIFT_KILLSWITCH_GUID
    rig = creation_rig
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(tmp_path / "killswitch.json"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    async def start(automatic: list[str]) -> Any:
        return await workspace_creation.start(
            rig.manager, _drifting_target(rig, ["--flag-a"], automatic),
            key="logical-work", prompt="Do the work", agent_name="worker",
        )

    first, result = await start(["--plugin-dir", "/p1"])  # retained with the normalized digest
    monkeypatch.setenv("CE_KILLSWITCH", CREATION_PLUGIN_DRIFT_KILLSWITCH_GUID)
    second, replay = await start(["--plugin-dir", "/p1"])
    assert first is second and replay["replayed"]
    assert replay["native_session_id"] == result["native_session_id"]
    with pytest.raises(AcquisitionRefused) as refused:
        await start(["--plugin-dir", "/p2"])
    assert refused.value.code == "creation_conflict"
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1


@pytest.mark.asyncio
async def test_allocated_creation_exact_replay_survives_drift_killswitch_trip(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_bridge.spawn_target import CREATION_PLUGIN_DRIFT_KILLSWITCH_GUID
    rig = creation_rig
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(tmp_path / "killswitch.json"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    command: OwnerCommand = rig.command
    head_reads = 0

    async def drain_during_owner_read(args: list[str], project: str | None) -> dict[str, Any]:
        nonlocal head_reads
        result = await command(args, project)
        if args[0] == "head-session":
            head_reads += 1
            if head_reads == 2:
                rig.manager._draining = True
        return result

    async def start(automatic: list[str]) -> Any:
        return await workspace_creation.start(
            rig.manager, _drifting_target(rig, ["--flag-a"], automatic), key="logical-work", prompt="Do the work",
        )

    monkeypatch.setattr(workspace_creation, "worktree_command", drain_during_owner_read)
    with pytest.raises(AcquisitionRefused) as refused:
        await start(["--plugin-dir", "/p1"])
    assert refused.value.code == "creation_draining"
    saved = rig.db.execute_read("SELECT state,session_id FROM workspace_embodiments")[0]
    assert saved["state"] == "allocated" and not rig.manager.list_sessions()
    rig.manager._draining = False
    monkeypatch.setenv("CE_KILLSWITCH", CREATION_PLUGIN_DRIFT_KILLSWITCH_GUID)
    with pytest.raises(AcquisitionRefused) as refused:
        await start(["--plugin-dir", "/p2"])
    assert refused.value.code == "creation_conflict"
    session, receipt = await start(["--plugin-dir", "/p1"])
    assert session.session_id == saved["session_id"] and receipt["status"] == "complete"
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_request_copilot_args_creation_exact_replay_survives_drift_killswitch_trip(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_bridge.spawn_target import CREATION_PLUGIN_DRIFT_KILLSWITCH_GUID
    rig = creation_rig
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(tmp_path / "killswitch.json"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    async def start(automatic: list[str]) -> Any:
        return await workspace_creation.start(
            rig.manager, _drifting_target(rig, ["--flag-a"], automatic), key="logical-work",
            prompt="Do the work", agent_name="worker", copilot_args=["--agent", "reviewer"],
        )

    first, result = await start(["--plugin-dir", "/p1"])
    monkeypatch.setenv("CE_KILLSWITCH", CREATION_PLUGIN_DRIFT_KILLSWITCH_GUID)
    second, replay = await start(["--plugin-dir", "/p1"])
    assert first is second and replay["replayed"]
    assert replay["native_session_id"] == result["native_session_id"]
    with pytest.raises(AcquisitionRefused) as refused:
        await start(["--plugin-dir", "/p2"])
    assert refused.value.code == "creation_conflict"
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_bound", [False, True])
async def test_keyed_v2_replay_ignores_automatic_plugin_drift(tmp_path: Path, legacy_bound: bool) -> None:
    from types import SimpleNamespace
    from agent_bridge.core_v2.facade_compat import _FacadeCompatMixin
    from agent_bridge.core_v2.session_view import SessionRegistryStore, canonical_payload_hash, serialize_spawn_target

    store = SessionRegistryStore(tmp_path / "sessions.db")
    store.upsert(session_id="sess-a", venue_id="local", secret_hex="00", cwd=str(tmp_path), launch_id="launch-a")
    # The first resolve binds the key's payload hash, as the original creation does.
    registry = SimpleNamespace(
        lookup_create_key=lambda _key: "sess-a", resolve_create_key=store.resolve_create_key, get=store.get,
    )
    facade: Any = SimpleNamespace(_registry=registry, get_session=lambda sid: SimpleNamespace(acp_session_id=None))

    def target(base: list[str], automatic: list[str]) -> SpawnTarget:
        return SpawnTarget(
            type="local", project="test-project", cwd=str(tmp_path), copilot_args=[*base, *automatic],
            static_plugin_args={"base": list(base), "automatic": list(automatic)},
        )

    async def start(base: list[str], automatic: list[str]) -> dict[str, Any]:
        _session, info = await _FacadeCompatMixin.start_keyed_v2_session(
            facade, target(base, automatic), creation_key="logical-work",
        )
        return info

    if legacy_bound:
        # A key bound before automatic plugin arguments were excluded hashed the full target.
        store.resolve_create_key("logical-work", canonical_payload_hash({
            "target": serialize_spawn_target(target(["--flag-a"], ["--plugin-dir", "/p1"])),
            "agent_name": None, "caller_id": "logical-work", "caller_session_id": None,
            "caller_owner_ref": None, "model": None, "effort": None, "mcp_servers": None,
            "copilot_args": None, "env_overrides": None,
            "creation_prompt_present": False, "creation_prompt": "",
        }), "sess-a")
    assert (await start(["--flag-a"], ["--plugin-dir", "/p1"]))["session_id"] == "sess-a"
    if not legacy_bound:
        replay = await start(["--flag-a"], ["--plugin-dir", "/p1", "--plugin-dir", "/p2"])
        assert replay["replayed"] and replay["session_id"] == "sess-a"
    with pytest.raises(AcquisitionRefused) as refused:
        await start(["--flag-b"], ["--plugin-dir", "/p1"])
    assert refused.value.code == "creation_conflict"


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", [
    "admitted", "unknown_interrupted", "pending_receipt", "missing-prompt", "missing-native",
])
async def test_keyed_v2_local_target_settings_replays_only_recorded_effects(
    tmp_path: Path, prior: str,
) -> None:
    from types import SimpleNamespace

    from agent_bridge.core_v2.facade_compat import _FacadeCompatMixin
    from agent_bridge.core_v2.facade_prompts import _FacadePromptsMixin
    from agent_bridge.core_v2.session_view import SessionRegistryStore, canonical_payload_hash, serialize_spawn_target
    from agent_remote_driver.session_preferences import SOURCE_ENV

    target = SpawnTarget(type="local", cwd=str(tmp_path), env={SOURCE_ENV: "target-settings"})
    payload = {
        "target": serialize_spawn_target(target), "agent_name": None, "caller_id": "fixture-key",
        "caller_session_id": None, "caller_owner_ref": None, "model": None, "effort": None,
        "mcp_servers": None, "copilot_args": None, "env_overrides": None,
        "creation_prompt_present": True, "creation_prompt": "saved prompt",
    }
    store = SessionRegistryStore(tmp_path / "core-v2.db")
    try:
        native = None if prior == "missing-native" else "fixture-native"
        store.upsert(
            session_id="fixture-session", venue_id="local", secret_hex="00", cwd=str(tmp_path),
            launch_id="fixture-launch", acp_session_id=native,
        )
        store.resolve_create_key("fixture-key", canonical_payload_hash(payload), "fixture-session")
        if prior in {"admitted", "unknown_interrupted", "pending_receipt"}:
            store.allocate_turn_index(
                "fixture-session", prompt="saved prompt", dedup_key="creation-prompt:fixture-key",
                payload_hash=canonical_payload_hash({"prompt": "saved prompt"}),
                initial_status="dispatched" if prior == "unknown_interrupted" else prior,
            )
            if prior == "unknown_interrupted":
                store.update_turn_status("fixture-session", 0, prior)
        facade: Any = SimpleNamespace(
            _registry=store,
            get_session=lambda _sid: SimpleNamespace(acp_session_id=native),
        )
        facade._peek_existing_turn_key = lambda *args: _FacadePromptsMixin._peek_existing_turn_key(
            facade, *args,
        )
        with pytest.raises(AcquisitionRefused) as conflict:
            await _FacadeCompatMixin.start_keyed_v2_session(
                facade, target, creation_key="fixture-key", creation_prompt="different prompt",
            )
        assert conflict.value.code == "creation_conflict"
        if prior in {"admitted", "unknown_interrupted"}:
            _, outcome = await _FacadeCompatMixin.start_keyed_v2_session(
                facade, target, creation_key="fixture-key", creation_prompt="saved prompt",
            )
            assert outcome["replayed"] and outcome["status"] == "complete"
            assert outcome["native_session_id"] == native and outcome["turn_index"] == 0
        else:
            with pytest.raises(AcquisitionRefused) as refused:
                await _FacadeCompatMixin.start_keyed_v2_session(
                    facade, target, creation_key="fixture-key", creation_prompt="saved prompt",
                )
            assert refused.value.code == "creation_outcome_unconfirmed"
            assert refused.value.effect is None

        with pytest.raises(KeyError):
            store.resolve_create_key("absent", canonical_payload_hash(payload), "fixture-session",
                                     must_exist=True)
        assert store.lookup_create_key("absent") is None
    finally:
        store.close()


@pytest.mark.asyncio
async def test_workspace_key_bound_before_plugin_normalization_still_replays(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = creation_rig
    target = _drifting_target(rig, ["--flag-a"], ["--plugin-dir", "/p1"])
    with monkeypatch.context() as patch:
        # Earlier releases retained only the raw digest, never a normalized one.
        patch.setattr(workspace_creation, "creation_plugin_drift_killed", lambda: True)
        first, _result = await workspace_creation.start(
            rig.manager, target, key="logical-work", prompt="Do the work", agent_name="worker",
        )
    second, replay = await workspace_creation.start(
        rig.manager, target, key="logical-work", prompt="Do the work", agent_name="worker",
    )
    assert second is first and replay["replayed"]
    with pytest.raises(AcquisitionRefused) as refused:
        await workspace_creation.start(
            rig.manager, _drifting_target(rig, ["--flag-b"], ["--plugin-dir", "/p1"]),
            key="logical-work", prompt="Do the work", agent_name="worker",
        )
    assert refused.value.code == "creation_conflict"


@pytest.mark.asyncio
async def test_drain_after_owner_revalidation_restores_allocated_creation_for_same_key(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = creation_rig
    command: OwnerCommand = rig.command
    head_reads = 0

    async def drain_during_owner_read(args: list[str], project: str | None) -> dict[str, Any]:
        nonlocal head_reads
        result = await command(args, project)
        if args[0] == "head-session":
            head_reads += 1
            if head_reads == 2:
                rig.manager._draining = True
        return result

    monkeypatch.setattr(workspace_creation, "worktree_command", drain_during_owner_read)
    with pytest.raises(AcquisitionRefused) as refused:
        await workspace_creation.start(rig.manager, rig.target, key="logical-work", prompt="Do the work")
    assert refused.value.code == "creation_draining" and refused.value.effect == "not_started"
    saved = rig.db.execute_read("SELECT state,session_id FROM workspace_embodiments")[0]
    assert saved["state"] == "allocated" and saved["session_id"]
    assert not rig.manager.list_sessions()
    assert not rig.db.execute_read("SELECT 1 FROM acquisition_launch_gates")
    rig.manager._draining = False
    session, receipt = await workspace_creation.start(rig.manager, rig.target, key="logical-work", prompt="Do the work")
    assert session.session_id == saved["session_id"] and receipt["status"] == "complete"
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1
    assert len(rig.db.execute_read("SELECT * FROM turns")) == 1
    await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("holder", ["manager", "ownership"])
async def test_holder_during_owner_revalidation_prevents_keyed_native_start(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch, holder: str,
) -> None:
    rig = creation_rig
    command: OwnerCommand = rig.command
    head_reads = 0

    async def claim_during_owner_read(args: list[str], project: str | None) -> dict[str, Any]:
        nonlocal head_reads
        result = await command(args, project)
        if args[0] == "head-session":
            head_reads += 1
            if head_reads == 2:
                if holder == "manager":
                    target = replace(
                        rig.target, worktree_id="worktree-a", cwd=rig.row["path"], explicit_cwd=True,
                    )
                    session = Session("ordinary-session", "ordinary", target)
                    session.status = SessionStatus.STARTING
                    rig.manager._sessions[session.session_id] = session
                else:
                    assert rig.db.reserve_worktree_ownership("worktree-a", "ordinary-session", now=time.time())
        return result

    monkeypatch.setattr(workspace_creation, "worktree_command", claim_during_owner_read)
    with pytest.raises(AcquisitionRefused) as refused:
        await workspace_creation.start(rig.manager, rig.target, key="logical-work", prompt="Do the work")
    assert refused.value.code == "live_holder"
    operation = rig.db.execute_read("SELECT state,session_id FROM workspace_embodiments")[0]
    assert operation["state"] == "allocated"
    assert rig.manager.get_session(operation["session_id"]) is None
    assert len(rig.manager.list_sessions()) == (1 if holder == "manager" else 0)
    assert not rig.db.execute_read("SELECT 1 FROM acquisition_launch_gates")
    assert not rig.db.execute_read("SELECT * FROM turns")
    assert not rig.head["id"]
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1
    assert not any(args[0] == "bind-session" for args, _ in rig.calls)
    await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("holder", ["manager", "live_session"])
async def test_launch_gate_fences_ordinary_registration_during_owner_read(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch, holder: str,
) -> None:
    rig = creation_rig
    command: OwnerCommand = rig.command
    head_reads = 0

    async def register_during_owner_read(args: list[str], project: str | None) -> dict[str, Any]:
        nonlocal head_reads
        result = await command(args, project)
        if args[0] == "head-session":
            head_reads += 1
            if head_reads == 2:
                with pytest.raises(sqlite3.IntegrityError, match="acquisition launch fence held"):
                    if holder == "manager":
                        await rig.manager.start_session(replace(
                            rig.target, worktree_id="worktree-a", cwd=rig.row["path"], explicit_cwd=True,
                        ))
                    else:
                        rig.db.register_live_session(
                            "ordinary-native", machine="test-machine", cwd=rig.row["path"],
                            worktree_id="worktree-a", repo="test-project", branch="test",
                            pid=os.getpid(), role="worker", now=time.time(),
                        )
        return result

    monkeypatch.setattr(workspace_creation, "worktree_command", register_during_owner_read)
    session, receipt = await workspace_creation.start(
        rig.manager, rig.target, key="logical-work", prompt="Do the work",
    )
    assert receipt["native_session_id"] == session.acp_session_id == rig.head["id"]
    assert rig.manager.list_sessions() == [session]
    assert len(rig.db.execute_read("SELECT * FROM sessions")) == 1
    assert not rig.db.list_fresh_live_sessions("worktree-a", now=time.time())
    assert len(rig.db.execute_read("SELECT * FROM turns")) == 1
    assert not rig.db.execute_read("SELECT 1 FROM acquisition_launch_gates")
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_completed_creation_with_missing_turn_evidence_never_resubmits(creation_rig: Any) -> None:
    rig = creation_rig
    _, _ = await workspace_creation.start(rig.manager, rig.target, key="logical-work", prompt="Do the work")
    rig.db.execute_write("DELETE FROM turns")
    with pytest.raises(AcquisitionRefused, match="receipt is missing"):
        await workspace_creation.start(rig.manager, rig.target, key="logical-work", prompt="Do the work")
    assert len(rig.manager.list_sessions()) == 1
    assert not rig.db.execute_read("SELECT * FROM turns")
    await asyncio.sleep(0)

@pytest.mark.asyncio
@pytest.mark.parametrize("foreign_gate", [False, True])
async def test_completed_replay_releases_only_its_stranded_launch_gate(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch, foreign_gate: bool,
) -> None:
    rig = creation_rig
    release = AcquisitionStore.release_workspace_gate

    def interrupted(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("after completed receipt, before launch-gate release")

    monkeypatch.setattr(AcquisitionStore, "release_workspace_gate", interrupted)
    with pytest.raises(RuntimeError, match="completed receipt"):
        await workspace_creation.start(rig.manager, rig.target, key="logical-work", prompt="Do the work")
    assert rig.db.execute_read("SELECT state FROM workspace_embodiments")[0]["state"] == "complete"
    assert rig.db.execute_read("SELECT 1 FROM acquisition_launch_gates")
    if foreign_gate:
        rig.db.execute_write("UPDATE acquisition_launch_gates SET delivery_id='another-request'")
    monkeypatch.setattr(AcquisitionStore, "release_workspace_gate", release)
    _, replay = await workspace_creation.start(rig.manager, rig.target, key="logical-work", prompt="Do the work")
    assert replay["replayed"]
    gates = rig.db.execute_read("SELECT delivery_id FROM acquisition_launch_gates")
    assert bool(gates) is foreign_gate
    if foreign_gate:
        assert gates[0]["delivery_id"] == "another-request"
    assert len(rig.db.execute_read("SELECT * FROM turns")) == 1
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1
    assert sum(args[0] == "bind-session" for args, _ in rig.calls) == 1
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_cold_pending_first_prompt_strictly_resumes_original_native(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = creation_rig
    original = rig.manager._submit_prompt_locked

    async def interrupted(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("before native prompt admission")

    monkeypatch.setattr(rig.manager, "_submit_prompt_locked", interrupted)
    with pytest.raises(RuntimeError):
        await workspace_creation.start(rig.manager, rig.target, key="logical-work", prompt="Do the work")
    session = rig.manager.list_sessions()[0]
    native = session.acp_session_id
    caller = session.caller_id
    assert caller.startswith("acquisition:creation:")
    assert not rig.db.execute_read("SELECT 1 FROM acquisition_attempts")
    session.status = SessionStatus.STOPPED
    session.client = None
    monkeypatch.setattr(rig.manager, "_submit_prompt_locked", original)
    resume = rig.manager.resume_session
    calls = []

    async def strict(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return await resume(*args, **kwargs)

    monkeypatch.setattr(rig.manager, "resume_session", strict)
    recovered, result = await workspace_creation.start(
        rig.manager, rig.target, key="logical-work", prompt="Do the work",
    )
    assert recovered is session and result["native_session_id"] == native
    assert recovered.caller_id == caller
    assert calls == [{"drain": False, "allow_recreate": False}]
    assert len(rig.manager.list_sessions()) == len(rig.db.execute_read("SELECT * FROM turns")) == 1
    await asyncio.sleep(0)

@pytest.mark.asyncio
async def test_cold_unprompted_creation_replay_restores_same_ready_native(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = creation_rig
    session, first = await workspace_creation.start(rig.manager, rig.target, key="logical-work")
    native = session.acp_session_id
    caller = session.caller_id
    assert caller.startswith("acquisition:creation:")
    assert not rig.db.execute_read("SELECT 1 FROM acquisition_attempts")
    session.status = SessionStatus.STOPPED
    session.client = None
    calls = []
    resume = rig.manager.resume_session

    async def strict(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return await resume(*args, **kwargs)

    monkeypatch.setattr(rig.manager, "resume_session", strict)
    recovered, replay = await workspace_creation.start(rig.manager, rig.target, key="logical-work")
    assert recovered is session and recovered.status == SessionStatus.IDLE
    assert replay["replayed"] and replay["native_session_id"] == first["native_session_id"] == native
    assert recovered.caller_id == caller
    assert calls == [{"drain": False, "allow_recreate": False}]
    assert not rig.db.execute_read("SELECT * FROM turns")
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_existing_sessionless_allocation_is_embodied_without_create(creation_rig: Any) -> None:
    rig = creation_rig
    session, result = await workspace_creation.start(
        rig.manager, replace(rig.target, worktree_id="worktree-a"), key="logical-work", agent_name="worker",
    )
    assert result["worktree"]["id"] == session.target.worktree_id == "worktree-a"
    assert session.target.cwd == rig.row["path"]
    assert not any(args[0] == "create" for args, _ in rig.calls)
    assert any(args[0] == "record" for args, _ in rig.calls)
    assert not any(args[0] == "list" for args, _ in rig.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", [None, "native-start", "prompt-admission"])
async def test_saved_topology_seed_reaches_existing_workspace_once(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, interruption: str | None,
) -> None:
    rig = creation_rig
    skill = Path(__file__).resolve().parents[2] / "agent-roles" / "skills" / "managing-agent-topology"
    topology = json.loads((skill / "assets" / "topology.example.json").read_text(encoding="utf-8"))
    assignment = topology["assignments"][0]
    assignment.update(state="proposed", effects=[], nativeWorktree={
        "machine": assignment["machine"], "project": rig.target.project, "worktree": rig.row["id"],
    })
    topology["observations"]["owners"] = []
    source = tmp_path / "topology.json"
    source.write_text(json.dumps(topology), encoding="utf-8")
    produced = subprocess.run(
        [sys.executable, str(skill / "scripts" / "topology.py"), "seed", str(source),
         "--request", assignment["requestId"], "--at", "2026-01-01T00:01:00Z"],
        capture_output=True, text=True, timeout=15, **no_window_kwargs(),
    )
    assert produced.returncode == 0, produced.stdout + produced.stderr
    seed = json.loads(produced.stdout)
    assert seed["assignment"] == assignment
    assert seed["role"] == next(role for role in topology["roles"] if role["id"] == assignment["role"])
    assert seed["machine"] == next(
        machine for machine in topology["machines"] if machine["id"] == assignment["machine"]
    )
    assert seed["dispatcher"] == topology["dispatcher"]["owner"]
    assert seed["holds"] == []
    envelope = tmp_path / "launch-envelope.json"
    envelope.write_text(json.dumps({
        "key": assignment["creationKey"], "prompt": produced.stdout,
    }), encoding="utf-8")
    target = replace(rig.target, worktree_id=rig.row["id"])
    start = rig.manager.start_session
    submit = rig.manager._submit_prompt_locked
    starts = []

    async def start_once(*args: Any, **kwargs: Any) -> Any:
        starts.append(kwargs)
        session = await start(*args, **kwargs)
        if interruption == "native-start":
            raise RuntimeError("native-start response lost")
        return session

    async def submit_once(*args: Any, **kwargs: Any) -> Any:
        turn = await submit(*args, **kwargs)
        if interruption == "prompt-admission":
            raise RuntimeError("prompt-admission response lost")
        return turn

    monkeypatch.setattr(rig.manager, "start_session", start_once)
    monkeypatch.setattr(rig.manager, "_submit_prompt_locked", submit_once)
    saved = json.loads(envelope.read_text(encoding="utf-8"))
    if interruption:
        with pytest.raises(RuntimeError, match=interruption):
            await workspace_creation.start(rig.manager, target, **saved)
        original_session = rig.manager.list_sessions()[0]
        original_native = original_session.acp_session_id
    session, receipt = await workspace_creation.start(
        rig.manager, target, **json.loads(envelope.read_text(encoding="utf-8")),
    )
    if interruption:
        assert session is original_session and receipt["native_session_id"] == original_native
    replay, replay_receipt = await workspace_creation.start(rig.manager, target, **saved)
    await asyncio.sleep(0)
    assert replay is session and replay_receipt["replayed"]
    assert len(starts) == len(rig.manager.list_sessions()) == 1
    assert not any(args[0] == "create" for args, _ in rig.calls)
    turns = rig.db.execute_read("SELECT session_id,turn_index,prompt FROM turns")
    assert len(turns) == 1
    assert (turns[0]["session_id"], turns[0]["turn_index"], turns[0]["prompt"]) == (
        session.session_id, receipt["turn_index"], saved["prompt"],
    )
    rig.manager._run_prompt.assert_awaited_once_with(session, receipt["turn_index"], saved["prompt"])


@pytest.mark.asyncio
async def test_caller_session_changes_do_not_redefine_the_owner_worktree(creation_rig: Any) -> None:
    rig = creation_rig
    first, _ = await workspace_creation.start(
        rig.manager, rig.target, key="logical-work",
        caller_owner_ref="machine/controller/parent-worktree#session-one",
    )
    replay, _ = await workspace_creation.start(
        rig.manager, rig.target, key="logical-work",
        caller_owner_ref="machine/controller/parent-worktree#session-two",
    )
    assert replay is first
    with pytest.raises(AcquisitionRefused, match="different embodiment facts"):
        await workspace_creation.start(
            rig.manager, rig.target, key="logical-work",
            caller_owner_ref="machine/controller/other-worktree#session-two",
        )
    assert len(rig.manager.list_sessions()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [
    ("creation_nonce", None), ("session_count", 1), ("execution_leg_live", True),
    ("sessions_indexed", False), ("session_count", None),
    ("execution_leg_opaque", True), ("session_backend_opaque", True),
    ("session_backend", {"version": 99, "kind": "future-provider"}),
])
async def test_legacy_or_occupied_allocation_cannot_start_another_conversation(
    creation_rig: Any, field: str, value: Any,
) -> None:
    rig = creation_rig
    rig.row[field] = value
    with pytest.raises(AcquisitionRefused):
        await workspace_creation.start(
            rig.manager, replace(rig.target, worktree_id="worktree-a"), key="logical-work",
        )
    assert not rig.manager.list_sessions()


@pytest.mark.asyncio
async def test_interrupted_native_start_recovers_only_its_recorded_session(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = creation_rig
    original = rig.manager.start_session

    async def interrupted(*args: Any, **kwargs: Any) -> None:
        await original(*args, **kwargs)
        raise RuntimeError("response lost")

    monkeypatch.setattr(rig.manager, "start_session", interrupted)
    with pytest.raises(RuntimeError, match="response lost"):
        await workspace_creation.start(rig.manager, rig.target, key="logical-work")
    session, result = await workspace_creation.start(rig.manager, rig.target, key="logical-work")
    assert result["native_session_id"] == session.acp_session_id
    assert len(rig.manager.list_sessions()) == 1
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1


@pytest.mark.asyncio
async def test_interrupted_unproven_start_never_starts_again(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = creation_rig
    calls = []

    async def interrupted(*args: Any, **kwargs: Any) -> None:
        calls.append(kwargs)
        raise RuntimeError("outcome unknown")

    monkeypatch.setattr(rig.manager, "start_session", interrupted)
    with pytest.raises(RuntimeError):
        await workspace_creation.start(rig.manager, rig.target, key="logical-work")
    with pytest.raises(AcquisitionRefused, match="reconciliation"):
        await workspace_creation.start(rig.manager, rig.target, key="logical-work")
    assert len(calls) == 1
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1


@pytest.mark.asyncio
async def test_concurrent_creations_start_once(creation_rig: Any) -> None:
    rig = creation_rig
    results = await asyncio.gather(*(
        workspace_creation.start(rig.manager, rig.target, key="logical-work") for _ in range(2)
    ), return_exceptions=True)
    assert sum(isinstance(result, tuple) for result in results) >= 1
    assert all(isinstance(result, (tuple, AcquisitionRefused)) for result in results)
    assert len(rig.manager.list_sessions()) == 1
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1


@pytest.mark.asyncio
async def test_retired_native_result_is_terminal_not_fresh_creation(creation_rig: Any) -> None:
    rig = creation_rig
    session, _ = await workspace_creation.start(rig.manager, rig.target, key="logical-work")
    session.status = SessionStatus.ENDED
    with pytest.raises(AcquisitionRefused):
        await workspace_creation.start(rig.manager, rig.target, key="logical-work")
    assert len(rig.manager.list_sessions()) == 1
    assert sum(args[0] == "create" for args, _ in rig.calls) == 1


@pytest.mark.asyncio
async def test_unsupported_venue_refuses_before_effects(creation_rig: Any) -> None:
    rig = creation_rig
    with pytest.raises(AcquisitionRefused) as failure:
        await workspace_creation.start(rig.manager, replace(rig.target, type="ssh"), key="logical-work")
    assert failure.value.effect == "not_started"
    assert not rig.calls and not rig.manager.list_sessions()


def test_client_gates_old_protocol_without_sending_creation(monkeypatch: pytest.MonkeyPatch) -> None:
    client = BridgeClient(base_url="http://127.0.0.1:1", token="test")
    monkeypatch.setattr(client, "daemon_supports", lambda _floor: False)
    monkeypatch.setattr(client, "_request", lambda *_a, **_k: pytest.fail("must not send"))
    with pytest.raises(BridgeClientError) as failure:
        client.start_session(agent="worker", creation_key="logical-work")
    assert failure.value.status == 426


def test_client_uses_nonfallback_keyed_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    client = BridgeClient(base_url="http://127.0.0.1:1", token="test")
    monkeypatch.setattr(client, "daemon_supports", lambda _floor: True)
    calls: list[tuple[Any, ...]] = []

    def request(*args: Any, **_kwargs: Any) -> dict[str, Any]:
        calls.append(args)
        return {}

    monkeypatch.setattr(client, "_request", request)
    client.start_session(agent="worker", creation_key="logical-work", creation_prompt="Do the work")
    assert calls[0][1] == "/api/v1/sessions/workspace-creations"
    assert calls[0][2]["creation_key"] == "logical-work"
    assert calls[0][2]["creation_prompt"] == "Do the work"


def test_keyed_http_endpoint_replays_one_session(creation_rig: Any) -> None:
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from agent_bridge.routes.sessions import router

    rig = creation_rig
    app = FastAPI()
    app.state.session_manager = rig.manager

    async def resolve(_name: str, **_kwargs: Any) -> SpawnTarget:
        target: SpawnTarget = rig.target
        return replace(target)

    app.state.resolver = SimpleNamespace(resolve_async=resolve)
    app.include_router(router)
    with TestClient(app) as client:
        missing = client.post("/api/v1/sessions/workspace-creations", json={"agent": "worker"})
        assert missing.status_code == 422
        assert not rig.manager.list_sessions()
        first = client.post("/api/v1/sessions/workspace-creations", json={
            "agent": "worker", "creation_key": "logical-work",
        })
        replay = client.post("/api/v1/sessions/workspace-creations", json={
            "agent": "worker", "creation_key": "logical-work",
        })
    assert first.status_code == replay.status_code == 200, (first.text, replay.text)
    assert first.json()["session_id"] == replay.json()["session_id"]
    assert replay.json()["creation"]["replayed"] is True
    assert len(rig.manager.list_sessions()) == 1
    assert rig.manager._active_acquisitions == 0


def test_cli_streams_admitted_creation_prompt_without_resubmitting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from types import SimpleNamespace
    from agent_bridge import session_targeting_cli

    core = session_targeting_cli._core()
    monkeypatch.setattr(core, "_connection_identity", lambda *_args: {})
    client = SimpleNamespace(submit_prompt=lambda *_a, **_kw: pytest.fail("must not resubmit"))
    session_targeting_cli._submit_and_stream(
        client, Namespace(json=True), "original-session", "Do the work", caller_id=None,
        submitted_result={"session_id": "original-session", "turn_index": 0, "queued": False},
    )
    assert "original-session" in capsys.readouterr().out


@pytest.fixture
def native_owner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> NativeOwner:
    root = tmp_path / "owner"
    anchor = root / "anchor"
    anchor.mkdir(parents=True)
    owner_config = anchor / ".copilot-extensions" / "agent-worktrees" / "config.yaml"
    owner_config.parent.mkdir(parents=True)
    owner_config.write_text("default_branch: main\n", encoding="utf-8")
    for args in (
        ["init", "-q", "--initial-branch=main"],
        ["add", ".copilot-extensions/agent-worktrees/config.yaml"],
        ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "commit", "--allow-empty", "-qm", "fixture"],
        ["remote", "add", "origin", str(anchor)],
        ["fetch", "-q", "origin"],
        ["remote", "set-head", "origin", "-a"],
    ):
        subprocess.run(
            ["git", "-C", str(anchor), *args], check=True, capture_output=True,
            text=True, timeout=15, **no_window_kwargs(),
        )
    fixture = Path(__file__).resolve().parents[2] / "agent-worktrees" / "tests" / "workspace_owner_fixture.py"
    prefix = [sys.executable, str(fixture), str(root)]
    monkeypatch.setattr(acquisition_authority, "_agent_worktrees_launch_prefix", lambda: prefix)
    return root, _native_owner_command, prefix


@pytest.mark.skipif(
    os.environ.get("AGENT_WORKTREES_CREATION_NATIVE") != "1",
    reason="opt-in connected fresh-owner subprocess boundary",
)
@pytest.mark.timeout(120)
@pytest.mark.asyncio
async def test_native_ground_and_bridge_creation_share_one_fresh_workspace(
    rig: Any, monkeypatch: pytest.MonkeyPatch, native_owner: NativeOwner,
) -> None:
    root, command, _prefix = native_owner
    # Use the real owner adapter, not the rig's simulated owner responses.
    monkeypatch.setattr(workspace_creation, "worktree_command", command)
    target = SpawnTarget(type="local", project="fixture")
    ground = await command([
        "create", "--creation-key", "logical-work", "--no-owner",
        "--interface", "acp", "--origin", "delegate", "--json",
    ], "fixture")
    assert ground["worktree"]["session_count"] == 0
    first, result = await workspace_creation.start(
        rig.manager, target, key="logical-work", prompt="Do the work",
    )
    replay, receipt = await workspace_creation.start(
        rig.manager, target, key="logical-work", prompt="Do the work",
    )
    assert first is replay
    assert result["worktree"]["id"] == receipt["worktree"]["id"] == ground["worktree"]["id"]
    assert first.target.project == "fixture" and first.target.cwd == ground["worktree"]["path"]
    assert len(list((root / "worktrees").iterdir())) == 1
    assert len(list((root / "state" / "worktrees").glob("*.yaml"))) == 1
    assert len(rig.manager.list_sessions()) == len(rig.db.execute_read("SELECT * FROM turns")) == 1
    head = await command(["head-session", "--worktree-id", first.target.worktree_id, "--json"], "fixture")
    assert head["head_session"] == result["native_session_id"]
    await asyncio.sleep(0)


@pytest.mark.skipif(
    os.environ.get("AGENT_WORKTREES_CREATION_NATIVE") != "1",
    reason="opt-in connected queue/allocation/bridge subprocess boundary",
)
@pytest.mark.timeout(120)
@pytest.mark.asyncio
@pytest.mark.parametrize("new_generation", [False, True])
async def test_native_dispatch_lost_allocation_response_retains_execution_owner(
    rig: Any, monkeypatch: pytest.MonkeyPatch, native_owner: NativeOwner, new_generation: bool,
) -> None:
    from agent_bridge import acquisition_runtime, transport
    from agent_bridge.acquisition_contract import AcquisitionRequest
    from agent_bridge.plugin_readiness import prepared_readiness
    from agent_bridge.session_manager import SessionManager
    from plugin_resolve.registration import atomic_json

    repository = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(repository / "plugins" / "agent-dispatch" / "src"))
    from agent_dispatch import embody
    from agent_dispatch.client import DispatchClient
    from agent_dispatch.queue import TaskQueue
    from agent_dispatch.queue_common import Task
    from agent_dispatch.workspace_binding import record_prepared

    root, command, prefix = native_owner
    queue = TaskQueue(root / "queue.db")
    task = queue.create(title="work", repo="queue-repo", dedup_key="logical-work")
    assert isinstance(task, Task)
    class QueueClient(DispatchClient):
        def __init__(self, owner: TaskQueue) -> None:
            self.owner = owner

        def record_spawn_allocation(self, key: str, project: str, **kwargs: Any) -> dict[str, Any]:
            return asdict(self.owner.record_spawn_allocation(key, project, **kwargs))

        def record_spawn_worktree(self, key: str, worktree: str, **kwargs: Any) -> dict[str, Any]:
            return asdict(self.owner.record_spawn_worktree(key, worktree, **kwargs))

    client = QueueClient(queue)
    monkeypatch.setattr(embody, "_agent_worktrees_launch_prefix", lambda: prefix)
    run = subprocess.run
    attempts: list[list[str]] = []

    def lost_response(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        result = run(argv, **kwargs)
        attempts.append(argv)
        if len(attempts) == 1:
            assert result.returncode == 0, result.stderr
            raise subprocess.TimeoutExpired(argv, 1)
        return result

    monkeypatch.setattr(subprocess, "run", lost_response)
    first, _ = queue.reserve_spawn(task.id)
    with pytest.raises(subprocess.TimeoutExpired):
        embody.prepare_reusable_worktree(
            asdict(task), asdict(first), project="fixture", interface="acp",
            driver="agent-dispatch", supervisor="first", allocation_client=client,
        )
    queue.fail_spawn(first.key, detail="owner response lost")
    original_task = task
    if new_generation:
        queue.claim_one("first-worker", task_id=task.id)
        queue.start(task.id, "first-worker")
        queue.complete(task.id, "first-worker")
        task = queue.create(title="next generation", repo="queue-repo", dedup_key="logical-work")
        assert isinstance(task, Task)
        assert task.id != original_task.id
    restarted = TaskQueue(root / "queue.db")
    retry, _ = restarted.reserve_spawn(task.id)
    prepared = embody.prepare_reusable_worktree(
        asdict(task), asdict(retry), project="wrong-routing", interface="acp",
        driver="agent-dispatch", supervisor="second", allocation_client=client,
    )
    record_prepared(client, asdict(retry), prepared, driver="agent-dispatch", creating_host="fixture")
    recorded = restarted.get_reservation(retry.key)
    assert recorded is not None
    assert recorded.creation_key == first.creation_key
    assert recorded.allocation_project == "fixture"
    assert recorded.allocation_reservation_key == first.key
    assert all(argv[argv.index("--dispatch-task-id") + 1] == original_task.id for argv in attempts)
    monkeypatch.setattr(acquisition_authority, "worktree_command", command)
    monkeypatch.setattr(acquisition_runtime, "worktree_command", command)

    async def resolve(name: str) -> SpawnTarget:
        if name == f"dispatch:{task.id}":
            current_task = restarted.get(task.id)
            assert current_task is not None
            return SpawnTarget(type="session", worktree_id=recorded.worktree, venue={
                "task": asdict(current_task),
                "attachments": [], "acquisition_reservation": asdict(recorded),
            })
        assert name == "task-worker"
        return SpawnTarget(type="local", project="fixture")

    rig.resolver.resolve_async = resolve
    assert recorded.worktree_path is not None
    assert recorded.worktree is not None
    checkout = Path(recorded.worktree_path)
    settings = checkout / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(settings, {
        "extraKnownMarketplaces": {}, "enabledPlugins": {},
    })
    monkeypatch.setenv("COPILOT_PATH", sys.executable)
    prepared_connections = []

    async def prepared_connect(self: SessionManager, target: SpawnTarget, **kwargs: Any) -> Any:
        args, cwd, _environment = await transport.resolve_local_launch(
            target, session_id=kwargs["session_id"],
        )
        assert target.local_plugin_preparation
        assert cwd is not None
        assert Path(cwd).resolve() == checkout.resolve()
        assert target.prepared_plugins is not None
        expectation = prepared_readiness(
            target.prepared_plugins, cwd=str(checkout),
            session_id=rig.client.acp_session_id,
        )
        assert expectation.plugins == []
        assert target.prepared_plugins["logical_payloads"] == {}
        assert not rig.db.execute_read("SELECT * FROM turns")
        prepared_connections.append((args, cwd, expectation))
        return rig.client, rig.client.acp_session_id

    monkeypatch.setattr(SessionManager, "_connect_via_session_host", prepared_connect)
    request = AcquisitionRequest(
        version=2, target="task-worker", mode="acp", task_id=task.id, task_generation=0,
        worktree_id=recorded.worktree, allocation="created", conversation_retired=False,
        reservation_key=retry.key, delivery_id=f"{retry.key}:acquire",
        prompt="Do the work", project=recorded.allocation_project, worktree_path=recorded.worktree_path,
    )
    result = await rig.runtime.acquire(request)
    assert await rig.runtime.acquire(request) == result
    assert result.worktree_id == prepared["worktree"]
    assert len(list((root / "worktrees").iterdir())) == 1
    assert len(rig.manager.list_sessions()) == len(rig.db.execute_read("SELECT * FROM turns")) == 1
    assert len(prepared_connections) == 1
    assert attempts[0][attempts[0].index("--dispatch-reservation-key") + 1] == first.key
    assert attempts[1][attempts[1].index("--dispatch-reservation-key") + 1] == first.key
    await asyncio.sleep(0)


_native_owner_command = acquisition_authority.worktree_command
@pytest.mark.parametrize("status,turn_count,ready", [
    ("idle", 0, True), ("idle", 1, False), ("running", 0, False),
])
def test_keyed_cli_no_prompt_preserves_ordinary_creation_receipt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    status: str, turn_count: int, ready: bool,
) -> None:
    import json
    from types import SimpleNamespace
    from agent_bridge import __main__ as core, session_start_cli, session_targeting_cli, workspace_creation_cli

    calls: list[dict[str, Any]] = []

    def start_session(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {
            "session_id": "bridge-a", "status": status,
            "creation": {"status": "complete", "native_session_id": "native-a",
                         "worktree": {"id": "worktree-a", "path": "synthetic-path"}},
        }

    client = SimpleNamespace(
        start_session=start_session,
        get_session=lambda _sid: {"status": status, "turn_count": turn_count},
    )
    monkeypatch.setattr(session_start_cli, "_read_agent_inventory", lambda _client: {})
    monkeypatch.setattr(session_start_cli, "_prepare_sender_preference", lambda *_a, **_kw: SimpleNamespace(project="example"))
    monkeypatch.setattr(session_targeting_cli, "_hold_protocol_floor", lambda *_a: None)
    monkeypatch.setattr(core, "_get_caller_session_id", lambda: None)
    monkeypatch.setattr(core, "_worktrees_get", lambda _field: None)
    monkeypatch.setattr(core, "_connection_identity", lambda *_a: {"repo": "example", "worktree_id": "worktree-a"})
    workspace_creation_cli.create(
        Namespace(target="example@local", creation_key="logical-work", json=True),
        client, caller_id="caller",
    )
    receipt = json.loads(capsys.readouterr().out)
    assert calls[0]["creation_key"] == "logical-work" and calls[0]["creation_prompt"] is None
    assert receipt["connection"]["native_session_id"] == "native-a"
    assert receipt["connection"]["target_dir"] == "synthetic-path"
    assert receipt["ready"] is ready
    assert receipt["status"] == ("awaiting_first_prompt" if ready else status)
