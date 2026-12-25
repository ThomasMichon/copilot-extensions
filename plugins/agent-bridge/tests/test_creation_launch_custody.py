"""Same-row creation native observations; no native effect or enrollment grant."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import sqlite3
from typing import Any

import pytest

from agent_bridge.creation_custody import CreationJournal
from agent_bridge.creation_launch_schema import COLUMNS, schema_triggers
from agent_bridge.db import Database, SCHEMA_VERSION
from agent_bridge.db_adoption import open_existing_writable
from agent_bridge.runtime_custody import RuntimeCustodyError
from test_creation_custody import creation_request
from test_retained_turn_durability import observing_commits
from test_runtime_custody import close, enrolled
from test_creation_allocation import allocation as allocation  # noqa: F401


@pytest.fixture
def native_creation(tmp_db: Any) -> Any:
    installation, producer, admission = enrolled(tmp_db)
    request = creation_request()
    journal = CreationJournal(tmp_db)
    journal.claim(request, installation, admission)
    journal.begin_allocation(request, installation, admission)
    journal.report_allocation(request, {
        "id": "workspace-a", "repo": "fixture", "path": "/synthetic/workspace",
        "creation_nonce": "allocation-a",
    })
    handoff = journal.prepare_launch(
        request, installation, admission, consumer_incarnation="consumer-a",
    )
    return tmp_db, installation, producer, admission, journal, request, handoff


def test_custody_retains_raw_digest_and_replays_drift_only_untripped(
    tmp_db: Any, monkeypatch: Any, tmp_path: Any,
) -> None:
    import json
    from agent_bridge.creation_custody import CreationRequest
    from agent_bridge.spawn_target import (
        CREATION_PLUGIN_DRIFT_KILLSWITCH_GUID, REQUEST_OVERRIDES_KEY, raw_creation_facts_digest,
    )

    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(tmp_path / "killswitch.json"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    installation, _producer, admission = enrolled(tmp_db)

    def request(automatic: list[str]) -> Any:
        target = {
            "type": "local", "project": "fixture", "copilot_args": ["--flag-a", *automatic],
            "venue": {REQUEST_OVERRIDES_KEY: {"plugin_preparation": {
                "static_plugin_args": {"base": ["--flag-a"], "automatic": automatic},
                "local_plugin_preparation": False,
            }}},
        }
        return CreationRequest.capture("workspace", "a" * 64, {
            "target": target, "options": {"model": "fixture-model"}, "prompt": "Original work",
        })

    original, drifted = request(["--plugin-dir", "/p1"]), request(["--plugin-dir", "/p2"])
    journal = CreationJournal(tmp_db)
    row = journal.claim(original, installation, admission)
    assert row["facts_digest"] == original.facts_digest == raw_creation_facts_digest(json.loads(original.facts_json))
    journal.begin_allocation(original, installation, admission)
    journal.report_allocation(original, {
        "id": "workspace-a", "repo": "fixture", "path": "/synthetic/workspace",
        "creation_nonce": "allocation-a",
    })
    # Untripped, automatic plugin drift replays the same original row and handoff.
    handoff = journal.prepare_launch(drifted, installation, admission, consumer_incarnation="consumer-a")
    assert handoff["facts_digest"] == row["facts_digest"]
    assert journal.read(drifted)["creation_facts_json"] == original.facts_json
    monkeypatch.setenv("CE_KILLSWITCH", CREATION_PLUGIN_DRIFT_KILLSWITCH_GUID)
    assert journal.read_launch(original)["handoff"] == handoff
    with pytest.raises(RuntimeCustodyError, match="original admission and facts"):
        journal.read(drifted)


def test_creation_launch_keeps_all_original_inputs_and_one_unknown(native_creation: Any) -> None:
    db, owner, producer, admission, journal, request, handoff = native_creation
    original = journal.read(request)
    assert original["creation_facts_json"] == request.facts_json
    assert original["session_id"] == handoff["consumer"]["session_id"]
    assert original["state"] == "preparing"
    assert journal.begin_launch(request, owner, admission, handoff["id"], now=10)
    assert not journal.begin_launch(request, owner, admission, handoff["id"], now=11)
    close(db, owner, producer)
    with pytest.raises(RuntimeCustodyError, match="open epoch"):
        journal.begin_launch(request, owner, admission, handoff["id"], now=12)
    passive = Database(db.db_path, read_only=True)
    try:
        report = CreationJournal(passive).read_launch(request)
        assert report["handoff"] == handoff and report["started_at"] == 10
        assert report["result"] is report["binding_started_at"] is None
        assert not passive.execute_read("SELECT * FROM sessions")
        assert not passive.execute_read("SELECT * FROM acquisition_attempts")
    finally:
        passive.close()


def test_creation_native_and_binding_replies_are_immutable_after_closure(native_creation: Any) -> None:
    db, owner, producer, admission, journal, request, handoff = native_creation
    assert journal.begin_launch(request, owner, admission, handoff["id"], now=10)
    journal.report_launch(request, handoff["id"], native_session_id="native-a", now=11)
    assert journal.begin_binding(request, owner, admission, handoff["id"], now=12)
    assert not journal.begin_binding(request, owner, admission, handoff["id"], now=13)
    close(db, owner, producer)
    report = journal.report_binding(request, handoff["id"], now=14)
    assert report["binding_accepted_at"] == 14
    assert journal.report_binding(request, handoff["id"], now=15) == report
    assert journal.report_launch(
        request, handoff["id"], native_session_id="native-a", now=16,
    ) == report
    with pytest.raises(RuntimeCustodyError, match="cannot be replaced"):
        journal.report_launch(request, handoff["id"], native_session_id="native-b", now=17)
    assert journal.read(request)["state"] == "bound"


def test_creation_native_acceptance_can_be_observed_after_closed_reply(native_creation: Any) -> None:
    db, owner, producer, admission, journal, request, handoff = native_creation
    assert journal.begin_launch(request, owner, admission, handoff["id"], now=10)
    close(db, owner, producer)
    report = journal.report_launch(request, handoff["id"], native_session_id="native-a", now=11)
    assert report["result"] == {"native_session_id": "native-a", "accepted_at": 11}
    with pytest.raises(RuntimeCustodyError, match="open epoch"):
        journal.begin_binding(request, owner, admission, handoff["id"], now=12)
    assert journal.read_launch(request) == report


def test_creation_launch_prepare_replay_is_observation_not_new_owner(native_creation: Any) -> None:
    db, owner, producer, admission, journal, request, handoff = native_creation
    close(db, owner, producer)
    before = db.runtime_epoch(owner)
    assert journal.prepare_launch(
        request, owner, admission, consumer_incarnation="consumer-a",
    ) == handoff
    assert db.runtime_epoch(owner) == before
    with pytest.raises(RuntimeCustodyError, match="cannot be replaced"):
        journal.prepare_launch(request, owner, admission, consumer_incarnation="consumer-b")
    with pytest.raises(RuntimeCustodyError):
        journal.prepare_launch(
            request, replace(owner, source_fingerprint="another"), admission,
            consumer_incarnation="consumer-a",
        )


@pytest.mark.parametrize("field", [
    "launch_handoff_json", "launch_started_at", "launch_result_json",
    "binding_started_at", "binding_accepted_at", "native_session_id", "worktree_json",
])
def test_creation_native_observations_cannot_be_removed_or_replaced(native_creation: Any, field: Any) -> None:
    db, owner, _producer, admission, journal, request, handoff = native_creation
    journal.begin_launch(request, owner, admission, handoff["id"], now=10)
    journal.report_launch(request, handoff["id"], native_session_id="native-a", now=11)
    journal.begin_binding(request, owner, admission, handoff["id"], now=12)
    journal.report_binding(request, handoff["id"], now=13)
    before = journal.read(request)
    for value in (None, "replacement"):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute_write(
                f"UPDATE workspace_embodiments SET {field}=? WHERE key_digest=?",
                (value, request.key_digest),
            )
    assert journal.read(request) == before


def test_creation_native_effect_commit_is_full_on_adopted_connection(native_creation: Any) -> None:
    db, owner, _producer, admission, _journal, request, handoff = native_creation
    passive = Database(db.db_path, read_only=True)
    writable = open_existing_writable(passive)
    try:
        journal = CreationJournal(writable)
        with observing_commits(writable) as commits:
            assert journal.begin_launch(request, owner, admission, handoff["id"], now=10)
            journal.report_launch(request, handoff["id"], native_session_id="native-a", now=11)
            assert journal.begin_binding(request, owner, admission, handoff["id"], now=12)
            journal.report_binding(request, handoff["id"], now=13)
        assert commits == [2, 2, 2, 2]
        assert writable._get_conn().execute("PRAGMA synchronous").fetchone()[0] == 1
        assert writable._writer_thread is None
    finally:
        writable.close()
        passive.close()


def test_creation_launch_two_sqlite_owners_admit_only_original_once(native_creation: Any) -> None:
    db, owner, _producer, admission, _journal, request, handoff = native_creation

    def begin(_index: Any) -> Any:
        other = Database(db.db_path)
        try:
            return CreationJournal(other).begin_launch(request, owner, admission, handoff["id"], now=10)
        finally:
            other.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(begin, range(2))) == [False, True]


def test_creation_first_prompt_keeps_original_zero_index_and_unknown(native_creation: Any) -> None:
    db, owner, producer, admission, journal, request, handoff = native_creation
    with pytest.raises(RuntimeCustodyError, match="remains held"):
        journal.begin_delivery(request, owner, admission, handoff["id"], turn_index=0)
    journal.begin_launch(request, owner, admission, handoff["id"], now=10)
    journal.report_launch(request, handoff["id"], native_session_id="native-a", now=11)
    journal.begin_binding(request, owner, admission, handoff["id"], now=12)
    journal.report_binding(request, handoff["id"], now=13)
    for index in (-1, 1, True):
        with pytest.raises(RuntimeCustodyError, match="zero turn"):
            journal.begin_delivery(request, owner, admission, handoff["id"], turn_index=index)
    journal.begin_delivery(request, owner, admission, handoff["id"], turn_index=0)
    with pytest.raises(RuntimeCustodyError, match="remains held"):
        journal.begin_delivery(request, owner, admission, handoff["id"], turn_index=0)
    for stored in (None, 1):
        with pytest.raises(sqlite3.IntegrityError, match="retained"):
            db.execute_write(
                "UPDATE workspace_embodiments SET turn_index=? WHERE key_digest=?",
                (stored, request.key_digest),
            )
    close(db, owner, producer)
    with pytest.raises(RuntimeCustodyError, match="prompt admission"):
        journal.complete_launch(request, handoff["id"])
    assert journal.read(request)["state"] == "delivering"
    assert journal.read(request)["turn_index"] == 0
    assert not db.execute_read("SELECT * FROM turns")


@pytest.mark.parametrize("mode", ["normal", "readonly", "adopted"])
def test_creation_launch_damaged_current_schema_never_repairs(native_creation: Any, mode: Any) -> None:
    db, _owner, _producer, _admission, _journal, _request, _handoff = native_creation
    passive = Database(db.db_path, read_only=True) if mode == "adopted" else None
    name = next(iter(schema_triggers()))
    db.execute_write(f"DROP TRIGGER {name}")
    try:
        with pytest.raises(RuntimeCustodyError, match="writable preparation"):
            if passive:
                open_existing_writable(passive)
            else:
                Database(db.db_path, read_only=mode == "readonly")
        assert not db.execute_read("SELECT 1 FROM sqlite_master WHERE name=?", (name,))
    finally:
        if passive:
            passive.close()


def test_creation_launch_strict_inventory_keeps_corrupt_terminal_row_visible(native_creation: Any) -> None:
    db, owner, _producer, _admission, _journal, request, _handoff = native_creation
    db.execute_write(
        "UPDATE workspace_embodiments SET state='terminal' WHERE key_digest=?", (request.key_digest,),
    )
    with pytest.raises(RuntimeCustodyError, match="state disagrees"):
        db.runtime_custody_inventory(owner)
    assert set(COLUMNS) <= {row[1] for row in db.execute_read("PRAGMA table_info(workspace_embodiments)")}


def test_creation_launch_migration_from_36_preserves_original_allocation(tmp_db: Any) -> None:
    owner, _producer, admission = enrolled(tmp_db)
    request = creation_request()
    journal = CreationJournal(tmp_db)
    journal.claim(request, owner, admission)
    journal.begin_allocation(request, owner, admission)
    journal.report_allocation(request, {
        "id": "workspace-a", "repo": "fixture", "path": "/synthetic/workspace",
        "creation_nonce": "allocation-a",
    })
    before = journal.read(request)
    for name in schema_triggers():
        tmp_db.execute_write(f"DROP TRIGGER {name}")
    for name in COLUMNS:
        tmp_db.execute_write(f"ALTER TABLE workspace_embodiments DROP COLUMN {name}")
    tmp_db.execute_write("UPDATE schema_version SET version=36")
    from legacy_inbox_schema import restore_prior_inbox_guards

    restore_prior_inbox_guards(tmp_db._get_conn(), version=36)
    with pytest.raises(ValueError, match="current schema"):
        Database(tmp_db.db_path, read_only=True)
    migrated = Database(tmp_db.db_path)
    try:
        assert CreationJournal(migrated).read(request) == before
        assert migrated.execute_read("SELECT version FROM schema_version")[0][0] == SCHEMA_VERSION
        assert all(before[name] is None for name in COLUMNS)
    finally:
        migrated.close()


@pytest.mark.asyncio
async def test_creation_launch_owner_keeps_original_identity_across_drift_killswitch_trip(
    allocation: Any, monkeypatch: Any, tmp_path: Any,
) -> None:
    import json
    import sys
    import time
    from dataclasses import replace
    from pathlib import Path
    from agent_bridge.session_manager import Session
    from agent_bridge.session_status import SessionStatus
    from agent_bridge import workspace_creation
    from agent_bridge.creation_allocation import creation_request
    from agent_bridge.spawn_target import CREATION_PLUGIN_DRIFT_KILLSWITCH_GUID

    rig = allocation
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(tmp_path / "killswitch.json"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    def target(automatic: Any) -> Any:
        return replace(
            rig.target, copilot_args=["--flag-a", *automatic],
            static_plugin_args={"base": ["--flag-a"], "automatic": list(automatic)},
        )

    original = creation_request(target(["--plugin-dir", "/p1"]), "original-key", None, {})
    drifted = creation_request(target(["--plugin-dir", "/p2"]), "original-key", None, {})
    other = creation_request(target(["--plugin-dir", "/p1"]), "other-key", None, {})
    other_drifted = creation_request(target(["--plugin-dir", "/p2"]), "other-key", None, {})
    await rig.frontend.allocate(target(["--plugin-dir", "/p1"]), key="original-key")
    other_worktree = {
        "id": "other-worktree", "repo": "fixture", "path": str(tmp_path / "other"),
        "creation_nonce": "other-nonce",
    }

    async def other_command(args: Any, project: Any, *, before_spawn: Any = None) -> Any:
        before_spawn()
        return {"creation": {"version": 1, "status": "complete"}, "worktree": other_worktree}

    monkeypatch.setattr(workspace_creation, "worktree_command", other_command)
    await rig.frontend.allocate(target(["--plugin-dir", "/p1"]), key="other-key")

    # Untripped, automatic plugin drift is admitted once and bound to the retained original.
    owner = rig.frontend.prepare(drifted)
    assert owner.request == original
    launch_target = replace(
        target(["--plugin-dir", "/p2"]), worktree_id=rig.worktree["id"], cwd=rig.worktree["path"],
        explicit_cwd=True,
    )
    Path(launch_target.cwd).mkdir()
    session = Session(owner.session_id, "original-creation", launch_target)
    session.status = SessionStatus.STARTING
    rig.db.create_session(
        session.session_id, session.name, None, launch_target.cwd, "local", "starting", 1.0,
        runtime_admission=rig.admission, target_json=launch_target.to_json(),
    )
    rig.manager._sessions[session.session_id] = session
    owner.bind(rig.manager, session, launch_target)
    assert owner.begin_launch()
    context = json.loads(owner.child_context([sys.executable, "-c", "pass"], launch_target.cwd))
    assert context["facts_digest"] == original.facts_digest

    # Tripping the KillSwitch before the native reply never strands the admitted launch.
    monkeypatch.setenv("CE_KILLSWITCH", CREATION_PLUGIN_DRIFT_KILLSWITCH_GUID)
    owner.report_launch("native-1")
    assert owner.read_launch()["result"]["native_session_id"] == "native-1"
    journal = CreationJournal(rig.db)
    assert journal.begin_binding(owner.request, rig.identity, rig.admission, owner.handoff_id, now=time.time())
    journal.report_binding(owner.request, owner.handoff_id, now=time.time())
    journal.complete_launch(owner.request, owner.handoff_id)
    assert journal.read(owner.request)["state"] == "complete"

    # A new drifted admission is refused while tripped; the exact original is still admitted.
    with pytest.raises(RuntimeCustodyError):
        rig.frontend.prepare(other_drifted)
    assert rig.frontend.prepare(other).request == other


def test_creation_facts_match_reads_the_drift_killswitch_at_most_once(monkeypatch: Any) -> None:
    from agent_bridge import spawn_target

    reads: list[bool] = []

    def toggling() -> bool:
        reads.append(True)
        return len(reads) > 1  # untripped on the first read, tripped on every later read

    def facts(automatic: list[str]) -> dict[str, Any]:
        return {"target": {
            "type": "local", "project": "fixture", "copilot_args": ["--flag-a", *automatic],
            "venue": {spawn_target.REQUEST_OVERRIDES_KEY: {"plugin_preparation": {
                "static_plugin_args": {"base": ["--flag-a"], "automatic": automatic},
            }}},
        }, "options": {}, "prompt": None}

    monkeypatch.setattr(spawn_target, "creation_plugin_drift_killed", toggling)
    original, drifted = facts(["--plugin-dir", "/p1"]), facts(["--plugin-dir", "/p2"])
    assert spawn_target.creation_facts_match(original, facts(["--plugin-dir", "/p1"]))
    assert reads == []
    # One read decides the rule for both sides, even though the switch flips on the next read.
    assert spawn_target.creation_facts_match(original, drifted)
    assert len(reads) == 1


@pytest.mark.asyncio
async def test_identical_custody_replay_never_reads_the_drift_killswitch(allocation: Any, monkeypatch: Any) -> None:
    from agent_bridge import spawn_target

    rig = allocation
    await rig.frontend.allocate(rig.target, key="original-key")
    owner = rig.frontend.prepare(rig.request)
    assert owner.begin_launch()

    def unexpected() -> bool:
        raise AssertionError("an identical replay must not read the drift KillSwitch")

    monkeypatch.setattr(spawn_target, "creation_plugin_drift_killed", unexpected)
    owner.report_launch("native-1")
    assert owner.read_launch()["result"]["native_session_id"] == "native-1"


def test_provider_handoff_uses_retained_target_when_automatic_plugins_drift(
    tmp_db: Any, monkeypatch: Any, tmp_path: Any,
) -> None:
    import json
    from agent_bridge.creation_custody import CreationRequest
    from agent_bridge.spawn_target import REQUEST_OVERRIDES_KEY

    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(tmp_path / "killswitch.json"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    installation, _producer, admission = enrolled(tmp_db)

    def request(automatic: list[str]) -> CreationRequest:
        return CreationRequest.capture("provider", "b" * 64, {"target": {
            "type": "local", "project": "fixture", "copilot_args": ["--flag-a", *automatic],
            "venue": {REQUEST_OVERRIDES_KEY: {"plugin_preparation": {
                "static_plugin_args": {"base": ["--flag-a"], "automatic": automatic},
                "local_plugin_preparation": False,
            }}},
        }, "options": {"model": "fixture-model"}})

    original, drifted = request(["--plugin-dir", "/p1"]), request(["--plugin-dir", "/p2"])
    journal = CreationJournal(tmp_db)
    journal.claim(original, installation, admission)
    # Untripped, drift is admitted, but the handoff retains the original provider target.
    handoff = journal.prepare_launch(drifted, installation, admission, consumer_incarnation="consumer-a")
    assert handoff["provider"] == json.loads(original.facts_json)["target"]
    assert handoff["provider"] != json.loads(drifted.facts_json)["target"]
    assert journal.read_launch(drifted)["handoff"] == handoff
    assert journal.begin_launch(drifted, installation, admission, handoff["id"], now=10)
    report = journal.report_launch(drifted, handoff["id"], native_session_id="native-p1", now=11)
    assert report["result"]["native_session_id"] == "native-p1"
