from __future__ import annotations

import argparse
import ctypes
import json
import multiprocessing
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_worktrees import __main__ as cli
from agent_worktrees import session_projection, sessions, tracking


def _record(tmp_tracking_dir: Path, session_id: str = "session-a"):
    record = tracking.WorktreeRecord(
        worktree_id="wt-a",
        branch="worktree/wt-a",
        worktree_path="/tmp/wt-a",
        repo="example",
        machine="test",
        platform="windows",
        started_at="2026-01-01T00:00:00",
        last_resumed_at="2026-01-01T00:00:00",
        resume_count=0,
        title=None,
        status="active",
        completed_at=None,
        sessions=[tracking.SessionEntry(session_id, "2026-01-01T00:00:00")],
    )
    tracking.save_record(record, tmp_tracking_dir / "wt-a.yaml")
    return record


def _session_root(tmp_path: Path, monkeypatch, session_id: str = "session-a") -> Path:
    root = tmp_path / "session-state"
    session_dir = root / session_id
    session_dir.mkdir(parents=True)
    (session_dir / "workspace.yaml").write_text("cwd: /tmp/wt-a\n", encoding="utf-8")
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: root)
    return session_dir


def _hold_projection_lock(lock_path: str, ready, release) -> None:
    with tracking._RecordLock(Path(lock_path), require_sidecar=True) as lock:
        if not lock.acquired:
            return
        ready.set()
        release.wait(timeout=10)


def test_lifecycle_revision_writes_bound_projection(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)

    tracking.set_head_session(record, "session-a")

    loaded = json.loads(
        (session_dir / session_projection.SIDECAR_NAME).read_text(encoding="utf-8")
    )
    assert loaded["version"] == 2
    assert loaded["session_id"] == "session-a"
    assert loaded["history_complete"] is False
    assert loaded["overflow"] is False
    assert loaded["omitted_relations"] == 0
    assert loaded["relation_tombstones"] == []
    assert loaded["tombstone_sequence"] == 0
    assert loaded["tombstone_overflow"] is True
    assert loaded["relations"] == [{
        "head_revision": record.head_revision,
        "is_head": True,
        "lifecycle_state": "active",
        "lineage": {
            "handoff_ordinal": None,
            "predecessor": None,
            "successor": None,
        },
        "project": "example",
        "relation_revision": record.session_entry("session-a").relation_revision,
        "role": "bound",
        "worktree_id": "wt-a",
    }]


def test_semantic_noop_does_not_replace_projection(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    tracking.set_head_session(record, "session-a")
    sidecar = session_dir / session_projection.SIDECAR_NAME
    first_stat = sidecar.stat()

    assert session_projection.sync_bound(record, "session-a") == "current"
    assert sidecar.stat().st_mtime_ns == first_stat.st_mtime_ns


def test_delayed_writer_cannot_roll_back_secondary_revision():
    existing = {
        "project": "example",
        "worktree_id": "wt-a",
        "role": "bound",
        "relation_revision": 1,
        "head_revision": 2,
    }
    delayed = dict(existing)
    delayed["head_revision"] = 1
    projection = {
        "version": 2,
        "session_id": "session-a",
        "relations": [existing],
        "relation_tombstones": [],
        "tombstone_sequence": 0,
        "history_complete": False,
        "overflow": False,
        "omitted_relations": 0,
        "tombstone_overflow": True,
    }

    assert session_projection._merge_relation(projection, delayed) is projection


def test_complete_revision_vectors_reject_incomparable_and_accept_dominating():
    existing = {
        "project": "example",
        "worktree_id": "wt-a",
        "role": "bound",
        "relation_revision": 5,
        "head_revision": 1,
        "future_field": {"preserve": True},
    }
    projection = _v2_projection(history_complete=False)
    projection["relations"] = [existing]
    incomparable = dict(
        existing,
        relation_revision=4,
        head_revision=2,
        lifecycle_state="handed-off",
    )

    assert session_projection._merge_relation(
        projection,
        incomparable,
    ) is projection

    dominating = {
        "project": "example",
        "worktree_id": "wt-a",
        "role": "bound",
        "relation_revision": 6,
        "head_revision": 2,
        "lifecycle_state": "handed-off",
    }
    merged = session_projection._merge_relation(projection, dominating)
    assert merged["relations"][0]["relation_revision"] == 6
    assert merged["relations"][0]["head_revision"] == 2
    assert merged["relations"][0]["future_field"] == {"preserve": True}


def test_handoff_projects_per_worktree_lineage(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_a = _session_root(tmp_path, monkeypatch, "session-a")
    session_b = _session_root(tmp_path, monkeypatch, "session-b")
    record = _record(tmp_tracking_dir)
    record.sessions.append(
        tracking.SessionEntry("session-b", "2026-01-02T00:00:00")
    )
    tracking.open_handoff(record, "session-a", "token", save=False)
    tracking.link_handoff(record, "token", "session-b")

    old = session_projection.read("session-a")
    new = session_projection.read("session-b")
    assert old["relations"][0]["lineage"]["successor"] == "session-b"
    assert old["relations"][0]["lifecycle_state"] == "handed-off"
    assert new["relations"][0]["lineage"]["predecessor"] == "session-a"
    assert new["relations"][0]["is_head"] is True
    assert (session_a / session_projection.SIDECAR_NAME).is_file()
    assert (session_b / session_projection.SIDECAR_NAME).is_file()


def test_v2_projection_is_updated_as_current_schema(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    sidecar = session_dir / session_projection.SIDECAR_NAME
    original = json.dumps({
        "version": 2,
        "session_id": "session-a",
        "relations": [],
        "relation_tombstones": [],
        "tombstone_sequence": 0,
        "history_complete": True,
        "overflow": False,
        "omitted_relations": 0,
        "tombstone_overflow": False,
    }) + "\n"
    sidecar.write_text(original, encoding="utf-8")

    tracking.set_head_session(record, "session-a")

    assert sidecar.read_text(encoding="utf-8") != original
    assert session_projection.read("session-a")["version"] == 2
    assert session_projection.sync_bound(record, "session-a") == "current"


def test_future_projection_is_unsupported(tmp_path, monkeypatch):
    session_dir = _session_root(tmp_path, monkeypatch)
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        '{"version": 3, "session_id": "session-a", "relations": []}\n',
        encoding="utf-8",
    )

    with pytest.raises(session_projection.UnsupportedProjectionVersion):
        session_projection.read("session-a")


@pytest.mark.parametrize(
    ("history_complete", "overflow", "omitted", "tombstone_overflow"),
    [
        ("true", False, 0, False),
        (True, "false", 0, False),
        (True, True, 0, False),
        (True, True, None, False),
        (True, False, None, False),
        (True, False, 1, False),
        (True, False, 0, "false"),
    ],
)
def test_v2_projection_rejects_invalid_completeness_fields(
    tmp_path,
    monkeypatch,
    history_complete,
    overflow,
    omitted,
    tombstone_overflow,
):
    session_dir = _session_root(tmp_path, monkeypatch)
    projection = {
        "version": 2,
        "session_id": "session-a",
        "relations": [],
        "relation_tombstones": [],
        "tombstone_sequence": 0,
        "history_complete": history_complete,
        "overflow": overflow,
        "omitted_relations": omitted,
        "tombstone_overflow": tombstone_overflow,
    }
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps(projection),
        encoding="utf-8",
    )

    with pytest.raises(session_projection.ProjectionError):
        session_projection.read("session-a")


def test_v2_projection_accepts_opaque_tombstones(tmp_path, monkeypatch):
    session_dir = _session_root(tmp_path, monkeypatch)
    projection = {
        "version": 2,
        "session_id": "session-a",
        "relations": [],
        "relation_tombstones": [{
            "key_sha256": "a" * 64,
            "relation_revision": 4,
            "sequence": 2,
        }],
        "tombstone_sequence": 2,
        "history_complete": False,
        "overflow": True,
        "omitted_relations": None,
        "tombstone_overflow": True,
    }
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps(projection),
        encoding="utf-8",
    )

    assert session_projection.read("session-a") == projection
    assert session_projection.projection_metadata(projection) == {
        "version": 2,
        "overflow": True,
        "omitted_relations": None,
        "history_complete": False,
        "tombstone_overflow": True,
        "relation_set_incomplete": True,
    }


def test_v2_projection_requires_explicit_fields(tmp_path, monkeypatch):
    session_dir = _session_root(tmp_path, monkeypatch)
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps({
            "version": 2,
            "session_id": "session-a",
            "relations": [],
            "history_complete": True,
            "tombstone_overflow": False,
        }),
        encoding="utf-8",
    )

    with pytest.raises(
        session_projection.ProjectionError,
        match="missing required field",
    ):
        session_projection.read("session-a")


def test_v2_tombstone_classifies_matching_relation_without_repair(
    tmp_tracking_dir,
):
    record = _record(tmp_tracking_dir)
    relation_key = ("example", "wt-a", "bound")
    projection = {
        "version": 2,
        "session_id": "session-a",
        "relations": [],
        "relation_tombstones": [{
            "key_sha256": session_projection._relation_key_sha256(relation_key),
            "relation_revision": 0,
            "sequence": 1,
        }],
        "tombstone_sequence": 1,
        "history_complete": True,
        "overflow": False,
        "omitted_relations": 0,
        "tombstone_overflow": False,
    }

    item = session_projection._classify_relation(
        record,
        "session-a",
        role="bound",
        projection=projection,
        restored=False,
        record_loader=lambda _project, _worktree_id: record,
    )

    assert item["status"] == "collision"
    assert item["repairable"] is False


def test_v2_missing_relation_is_report_only(tmp_tracking_dir):
    record = _record(tmp_tracking_dir)
    projection = {
        "version": 2,
        "session_id": "session-a",
        "relations": [],
        "relation_tombstones": [],
        "tombstone_sequence": 0,
        "history_complete": True,
        "overflow": False,
        "omitted_relations": 0,
        "tombstone_overflow": False,
    }

    item = session_projection._classify_relation(
        record,
        "session-a",
        role="bound",
        projection=projection,
        restored=False,
        record_loader=lambda _project, _worktree_id: record,
    )

    assert item["status"] == "missing"
    assert item["repairable"] is True


def test_v2_tombstone_digest_has_canonical_fixture():
    assert session_projection._relation_key_sha256(
        ("example", "wt-a", "bound")
    ) == "1abcfb014ee9c38e384adf080bb22779b166c456331b2846abd9e4aa282236dd"


def test_v2_recoverable_reader_returns_current_writable_schema(
    tmp_path, monkeypatch
):
    session_dir = _session_root(tmp_path, monkeypatch)
    projection = {
        "version": 2,
        "session_id": "session-a",
        "relations": [],
        "relation_tombstones": [],
        "tombstone_sequence": 0,
        "history_complete": True,
        "overflow": False,
        "omitted_relations": 0,
        "tombstone_overflow": False,
    }
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps(projection),
        encoding="utf-8",
    )

    recovered = session_projection._read_recoverable("session-a")
    assert recovered["version"] == 2
    assert recovered["relations"] == []
    assert recovered["history_complete"] is False
    assert recovered["overflow"] is False
    assert recovered["omitted_relations"] == 0
    assert recovered["tombstone_overflow"] is True


def test_older_projection_is_rebuilt_from_authority(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    sidecar = session_dir / session_projection.SIDECAR_NAME
    sidecar.write_text(
        '{"version": 0, "session_id": "session-a", "relations": []}\n',
        encoding="utf-8",
    )

    tracking.set_head_session(record, "session-a")

    loaded = session_projection.read("session-a")
    assert loaded is not None
    assert loaded["version"] == session_projection.SCHEMA_VERSION
    assert loaded["relations"][0]["worktree_id"] == "wt-a"


def test_rescue_ingest_marker_is_read_only(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    (session_dir / "rescued-origin.json").write_text("{}", encoding="utf-8")
    record = _record(tmp_tracking_dir)

    tracking.set_head_session(record, "session-a")

    assert not (session_dir / session_projection.SIDECAR_NAME).exists()
    assert session_projection.sync_bound(record, "session-a") == "blocked"


def test_explicit_backfill_repairs_missing_local_projection(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)

    report = session_projection.backfill_relations(
        [record],
        apply=True,
        budget=1,
    )

    assert report["checked"] == 1
    assert report["repaired"] == 1
    assert report["remaining"] == 0
    assert report["items"][0]["status"] == "repaired"
    assert (session_dir / session_projection.SIDECAR_NAME).is_file()


def test_explicit_backfill_keeps_valid_restored_projection_report_only(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    expected = session_projection.bound_relation(record, "session-a")
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps({
            "version": 1,
            "session_id": "session-a",
            "relations": [expected],
            "overflow": False,
            "omitted_relations": 0,
        }),
        encoding="utf-8",
    )
    (session_dir / "rescued-origin.json").write_text("{}", encoding="utf-8")

    report = session_projection.backfill_relations(
        [record],
        apply=True,
        budget=1,
        record_loader=lambda project, worktree_id: record,
    )

    assert report["repaired"] == 0
    assert report["items"][0]["status"] == "restored-current"
    assert report["items"][0]["repairable"] is False
    assert report["report_only"] == 1


def test_restored_hint_rejects_multiple_bound_projects(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    first = session_projection.bound_relation(record, "session-a")
    second = dict(first)
    second["project"] = "other"
    second["worktree_id"] = "other-wt"
    projection = {
        "version": 1,
        "session_id": "session-a",
        "relations": [first, second],
        "overflow": False,
        "omitted_relations": 0,
    }
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps(projection),
        encoding="utf-8",
    )
    (session_dir / "rescued-origin.json").write_text("{}", encoding="utf-8")

    validation = session_projection.validate_restored_hint(
        "session-a",
        projection,
        record_loader=lambda project, worktree_id: record,
    )

    assert validation["status"] == "restored-ambiguous"


def test_restored_hint_rejects_incomplete_projection(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    projection = {
        "version": 1,
        "session_id": "session-a",
        "relations": [session_projection.bound_relation(record, "session-a")],
        "overflow": True,
        "omitted_relations": 1,
    }

    validation = session_projection.validate_restored_hint(
        "session-a",
        projection,
        record_loader=lambda project, worktree_id: record,
    )

    assert validation["status"] == "restored-incomplete"


@pytest.mark.parametrize(
    ("overflow", "omitted"),
    [
        ("false", 0),
        (False, "0"),
        (False, True),
        (False, -1),
    ],
)
def test_restored_hint_rejects_malformed_overflow_fields(
    tmp_path,
    tmp_tracking_dir,
    monkeypatch,
    monkeypatch_config,
    overflow,
    omitted,
):
    _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    projection = {
        "version": 1,
        "session_id": "session-a",
        "relations": [session_projection.bound_relation(record, "session-a")],
        "overflow": overflow,
        "omitted_relations": omitted,
    }

    validation = session_projection.validate_restored_hint(
        "session-a",
        projection,
        record_loader=lambda project, worktree_id: record,
    )

    assert validation["status"] == "restored-invalid"


def test_restored_hint_reports_unreadable_authority(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    projection = {
        "version": 1,
        "session_id": "session-a",
        "relations": [session_projection.bound_relation(record, "session-a")],
        "overflow": False,
        "omitted_relations": 0,
    }

    validation = session_projection.validate_restored_hint(
        "session-a",
        projection,
        record_loader=lambda project, worktree_id: (
            (_ for _ in ()).throw(OSError("unreadable"))
        ),
    )

    assert validation["status"] == "restored-unreadable"


def test_backfill_repairs_stale_secondary_revision(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    record.head_revision = 2
    tracking.save_record(record, tmp_tracking_dir / "wt-a.yaml")
    expected = session_projection.bound_relation(record, "session-a")
    stale = dict(expected)
    stale["head_revision"] = 1
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps({
            "version": 1,
            "session_id": "session-a",
            "relations": [stale],
            "overflow": False,
            "omitted_relations": 0,
        }),
        encoding="utf-8",
    )

    report = session_projection.backfill_relations(
        [record],
        apply=True,
        budget=1,
    )

    assert report["items"][0]["status"] == "repaired"
    repaired = session_projection.read("session-a")
    assert repaired["version"] == 2
    assert repaired["history_complete"] is False
    assert repaired["relations"][0] == expected


def test_backfill_preserves_newer_relation_tombstone(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps({
            "version": 1,
            "session_id": "session-a",
            "relations": [],
            "relation_tombstones": [{
                "project": "example",
                "worktree_id": "wt-a",
                "role": "bound",
                "relation_revision": 2,
            }],
            "overflow": False,
            "omitted_relations": 0,
        }),
        encoding="utf-8",
    )

    report = session_projection.backfill_relations(
        [record],
        apply=True,
        budget=1,
    )

    assert report["items"][0]["status"] == "newer-state"
    assert report["items"][0]["repaired"] is False
    assert session_projection.read("session-a")["relations"] == []


def test_backfill_migrates_incomplete_v1_and_preserves_sticky_overflow(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    original = {
        "version": 1,
        "session_id": "session-a",
        "relations": [],
        "overflow": True,
        "omitted_relations": 1,
    }
    sidecar = session_dir / session_projection.SIDECAR_NAME
    sidecar.write_text(json.dumps(original), encoding="utf-8")

    report = session_projection.backfill_relations(
        [record],
        apply=True,
        budget=1,
    )

    assert report["items"][0]["status"] == "repaired"
    assert report["items"][0]["repaired"] is True
    migrated = session_projection.read("session-a")
    assert migrated["version"] == 2
    assert migrated["overflow"] is True
    assert migrated["omitted_relations"] is None
    assert migrated["history_complete"] is False
    assert migrated["relations"] == [
        session_projection.bound_relation(record, "session-a")
    ]


def test_backfill_revalidates_collision_under_projection_lock(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    collision = {
        "version": 1,
        "session_id": "session-a",
        "relations": [{
            "project": "other",
            "worktree_id": "other-wt",
            "role": "bound",
            "relation_revision": 1,
            "head_revision": 0,
        }],
        "overflow": False,
        "omitted_relations": 0,
    }
    reads = iter([None, collision])
    monkeypatch.setattr(session_projection, "read", lambda session_id: next(reads))
    monkeypatch.setattr(
        session_projection,
        "_atomic_replace",
        lambda *args: pytest.fail("collision must not be overwritten"),
    )

    item = session_projection.audit_relation(
        record,
        "session-a",
        role="bound",
        apply=True,
    )

    assert item["status"] == "collision"
    assert item["repaired"] is False


def test_projection_backfill_budget_is_bounded(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    _session_root(tmp_path, monkeypatch, "session-a")
    _session_root(tmp_path, monkeypatch, "session-b")
    record = _record(tmp_tracking_dir)
    record.sessions.append(
        tracking.SessionEntry("session-b", "2026-01-02T00:00:00")
    )

    report = session_projection.backfill_relations(
        [record],
        apply=False,
        budget=1,
    )

    assert report["candidates"] == 2
    assert report["checked"] == 1
    assert report["remaining"] == 1


def test_projection_backfill_preserves_duplicate_bound_authority(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    first = _record(tmp_tracking_dir)
    second = tracking.WorktreeRecord(
        worktree_id="wt-b",
        branch="worktree/wt-b",
        worktree_path="/tmp/wt-b",
        repo="other",
        machine="test",
        platform="windows",
        started_at="2026-01-01T00:00:00",
        last_resumed_at="2026-01-01T00:00:00",
        resume_count=0,
        title=None,
        status="active",
        completed_at=None,
        sessions=[
            tracking.SessionEntry("session-a", "2026-01-01T00:00:00")
        ],
    )

    report = session_projection.backfill_relations(
        [first, second],
        apply=True,
        budget=2,
    )

    assert [item["status"] for item in report["items"]] == [
        "ambiguous-authority",
        "ambiguous-authority",
    ]
    assert report["repaired"] == 0
    assert not (session_dir / session_projection.SIDECAR_NAME).exists()


def test_recovery_report_points_to_validated_bound_worktree(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    projection = {
        "version": 1,
        "session_id": "session-a",
        "relations": [session_projection.bound_relation(record, "session-a")],
        "overflow": False,
        "omitted_relations": 0,
    }
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps(projection),
        encoding="utf-8",
    )

    report = session_projection.recovery_report(
        "session-a",
        cwd="/tmp/other",
        record_loader=lambda project, worktree_id: record,
    )

    assert report["status"] == "bound-elsewhere"
    assert report["recommended_action"] == "verify-and-bind"
    assert report["primary"]["worktree_id"] == "wt-a"
    assert "projection did not change the binding" in (
        session_projection.render_recovery_context(report)
    )


@pytest.mark.parametrize(
    "evidence",
    ["direct", "missing", "stale", "ambiguous", "restored", "delegated", "unregistered"],
)
def test_session_binding_telemetry_origin(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config, capfd, evidence
):
    from agent_worktrees import project_state, repos

    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    if evidence == "delegated":
        record.caller_worktree = "parent-wt"
    project_tracking = tmp_path / ".example" / "worktrees"
    project_tracking.mkdir(parents=True)
    tracking.save_record(record, project_tracking / "wt-a.yaml")
    if evidence != "missing":
        assert session_projection.sync_bound(record, "session-a") == "written"
    if evidence in {"stale", "ambiguous"}:
        sidecar = session_dir / session_projection.SIDECAR_NAME
        projection = json.loads(sidecar.read_text(encoding="utf-8"))
        if evidence == "stale":
            projection["relations"][0]["is_head"] = False
        else:
            projection["relations"].append({**projection["relations"][0], "project": "other"})
        sidecar.write_text(json.dumps(projection), encoding="utf-8")
    if evidence == "restored":
        (session_dir / "rescued-origin.json").write_text("{}", encoding="utf-8")

    registry = tmp_path / "repos.yaml"
    remote = "https://git.example.test/projects/example.git"
    if evidence != "unregistered":
        registry.write_text(f"repos:\n  example:\n    remote: {remote}\n", encoding="utf-8")
    monkeypatch.setattr(repos, "_repos_yaml_path", lambda: registry)
    # A caller's current directory and selected project are not origin evidence.
    monkeypatch.chdir(tmp_path)

    assert cli.main(["session-binding", "--session-id", "session-a", "--telemetry-origin"]) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["schema"] == "agent-worktrees.telemetry-origin.v1"
    if evidence == "direct":
        assert result["state"] == "direct"
        assert result["origin"] == {
            "repository_id": project_state.canonical_repository_id("example", remote=remote),
            "worktree_id": "wt-a",
        }
    else:
        assert result["state"] == "unknown"
        assert result["origin"] is None


def test_recovery_report_surfaces_handoff_successor(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    record.sessions[0].state = "handed-off"
    record.sessions[0].successor = "session-b"
    record.sessions.append(
        tracking.SessionEntry("session-b", "2026-01-02T00:00:00")
    )
    projection = {
        "version": 1,
        "session_id": "session-a",
        "relations": [session_projection.bound_relation(record, "session-a")],
        "overflow": False,
        "omitted_relations": 0,
    }
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps(projection),
        encoding="utf-8",
    )

    report = session_projection.recovery_report(
        "session-a",
        cwd="/tmp/other",
        record_loader=lambda project, worktree_id: record,
    )

    assert report["status"] == "handed-off"
    assert report["primary"]["successor_session_id"] == "session-b"
    assert "session-b" in session_projection.render_recovery_context(report)


def test_recovery_report_keeps_concluded_session_terminal(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    record.sessions[0].state = "concluded"
    projection = {
        "version": 1,
        "session_id": "session-a",
        "relations": [session_projection.bound_relation(record, "session-a")],
        "overflow": False,
        "omitted_relations": 0,
    }
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps(projection),
        encoding="utf-8",
    )

    report = session_projection.recovery_report(
        "session-a",
        cwd="/tmp/other",
        record_loader=lambda project, worktree_id: record,
    )

    assert report["status"] == "concluded"
    assert report["recommended_action"] == "none"
    assert "no successor recovery action" in (
        session_projection.render_recovery_context(report)
    )


def test_recovery_report_does_not_guess_unresolved_handoff_successor(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    record.sessions[0].state = "handed-off"
    record.sessions[0].successor = "missing-session"
    projection = {
        "version": 1,
        "session_id": "session-a",
        "relations": [session_projection.bound_relation(record, "session-a")],
        "overflow": False,
        "omitted_relations": 0,
    }
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps(projection),
        encoding="utf-8",
    )

    report = session_projection.recovery_report(
        "session-a",
        cwd="/tmp/other",
        record_loader=lambda project, worktree_id: record,
    )

    assert report["status"] == "handoff-unresolved"
    assert report["recommended_action"] == "inspect"
    context = session_projection.render_recovery_context(report)
    assert "no terminal successor was selected" in context
    assert "missing-session" in context


def test_recovery_report_distinguishes_remote_controller(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch, "controller")
    record = _record(tmp_tracking_dir, "bound")
    record.machine = "remote"
    record.controllers = [
        tracking.ControllerRelation(
            kind="session",
            source="explicit",
            relation_revision=1,
            created_at="2026-01-01T00:00:00",
            controller_session_id="controller",
        )
    ]
    record.controller_revision = 1
    projection = {
        "version": 1,
        "session_id": "controller",
        "relations": [
            session_projection.controller_relation(record, "controller")
        ],
        "overflow": False,
        "omitted_relations": 0,
    }
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps(projection),
        encoding="utf-8",
    )

    report = session_projection.recovery_report(
        "controller",
        record_loader=lambda project, worktree_id: record,
        local_machine="local",
    )

    assert report["status"] == "controlled-remote"
    assert report["recommended_action"] == "inspect-controllers"
    assert "remote/example/wt-a" in (
        session_projection.render_recovery_context(report)
    )


def test_recovery_report_uses_configured_machine_identity(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch, "controller")
    record = _record(tmp_tracking_dir, "bound")
    record.machine = "configured"
    record.controllers = [
        tracking.ControllerRelation(
            kind="session",
            source="explicit",
            relation_revision=1,
            created_at="2026-01-01T00:00:00",
            controller_session_id="controller",
        )
    ]
    record.controller_revision = 1
    projection = {
        "version": 1,
        "session_id": "controller",
        "relations": [
            session_projection.controller_relation(record, "controller")
        ],
        "overflow": False,
        "omitted_relations": 0,
    }
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps(projection),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        session_projection,
        "_configured_machine",
        lambda project: "configured",
    )

    report = session_projection.recovery_report(
        "controller",
        record_loader=lambda project, worktree_id: record,
    )

    assert report["status"] == "controlled-elsewhere"


def test_session_recovery_command_emits_context(monkeypatch, capsys):
    monkeypatch.setattr(
        session_projection,
        "recovery_report",
        lambda session_id, cwd=None: {
            "session_id": session_id,
            "status": "ambiguous",
            "restored": True,
            "relations": [],
            "recommended_action": "inspect",
        },
    )

    result = cli.cmd_session_recovery(
        argparse.Namespace(
            session_id="session-a",
            cwd="/tmp/other",
            stdin=False,
            emit_context=True,
            json=False,
        )
    )

    assert result == 0
    output = json.loads(capsys.readouterr().out)
    assert "cannot be used automatically" in output["additionalContext"]


@pytest.mark.parametrize("status", ["unsupported", "invalid"])
def test_recovery_context_surfaces_unreadable_projection(status):
    report = {
        "session_id": "session-a",
        "status": status,
        "restored": False,
        "relations": [],
        "recommended_action": "inspect",
    }

    context = session_projection.render_recovery_context(report)

    assert status in context
    assert "no binding was changed" in context


def test_recovery_report_fails_open_when_authority_loader_raises(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    projection = {
        "version": 1,
        "session_id": "session-a",
        "relations": [session_projection.bound_relation(record, "session-a")],
        "overflow": False,
        "omitted_relations": 0,
    }
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps(projection),
        encoding="utf-8",
    )

    report = session_projection.recovery_report(
        "session-a",
        record_loader=lambda project, worktree_id: (
            (_ for _ in ()).throw(OSError("unreadable"))
        ),
    )

    assert report["status"] == "unreadable"
    assert report["recommended_action"] == "inspect"
    assert "cannot be used automatically" in (
        session_projection.render_recovery_context(report)
    )


@pytest.mark.parametrize("session_id", ["../escape", "a/b", r"a\b", ".", ".."])
def test_invalid_session_id_is_rejected(tmp_path, monkeypatch, session_id):
    root = tmp_path / "session-state"
    root.mkdir()
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: root)

    with pytest.raises(session_projection.ProjectionError):
        session_projection.read(session_id)


def test_invalid_session_id_blocks_projection_sync(
    tmp_tracking_dir,
) -> None:
    record = _record(tmp_tracking_dir, "../escape")

    assert session_projection.sync_bound(record, "../escape") == "blocked"


def test_projection_target_symlink_is_rejected(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    target = session_dir / session_projection.SIDECAR_NAME
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    try:
        target.symlink_to(outside)
    except OSError:
        pytest.skip("symlink creation is unavailable")
    record = _record(tmp_tracking_dir)

    tracking.set_head_session(record, "session-a")

    assert outside.read_text(encoding="utf-8") == "{}"


@pytest.mark.skipif(os.name != "nt", reason="Windows path alias behavior")
def test_case_aliased_session_directory_is_rejected(tmp_path, monkeypatch):
    root = tmp_path / "session-state"
    (root / "Session-A").mkdir(parents=True)
    if not (root / "session-a").is_dir():
        pytest.skip("case-insensitive directory aliases are unavailable")
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: root)

    with pytest.raises(
        session_projection.ProjectionError,
        match="session directory identity",
    ):
        session_projection.read("session-a")


@pytest.mark.skipif(os.name != "nt", reason="Windows extended path behavior")
def test_extended_session_state_path_is_supported(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    root = tmp_path / "session-state"
    (root / "session-a").mkdir(parents=True)
    extended_root = Path("\\\\?\\" + str(root))
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: extended_root)
    record = _record(tmp_tracking_dir)

    tracking.set_head_session(record, "session-a")

    loaded = session_projection.read("session-a")
    assert loaded is not None
    assert loaded["relations"][0]["worktree_id"] == "wt-a"


@pytest.mark.skipif(os.name != "nt", reason="Windows short-name behavior")
def test_short_name_session_alias_is_rejected(tmp_path, monkeypatch):
    root = tmp_path / "session-state"
    session_dir = root / "session-directory-for-alias"
    session_dir.mkdir(parents=True)
    get_short_path = ctypes.windll.kernel32.GetShortPathNameW
    get_short_path.argtypes = (
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_uint32,
    )
    get_short_path.restype = ctypes.c_uint32
    size = get_short_path(str(session_dir), None, 0)
    if not size:
        pytest.skip("short-name aliases are unavailable")
    buffer = ctypes.create_unicode_buffer(size)
    if not get_short_path(str(session_dir), buffer, size):
        pytest.skip("short-name aliases are unavailable")
    alias = Path(buffer.value).name
    if alias == session_dir.name:
        pytest.skip("short-name aliases are disabled on this volume")
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: root)

    with pytest.raises(
        session_projection.ProjectionError,
        match="session directory identity",
    ):
        session_projection.read(alias)


def test_read_does_not_create_projection_runtime_dirs(tmp_path, monkeypatch):
    _session_root(tmp_path, monkeypatch)

    assert session_projection.read("session-a") is None
    root = sessions._session_state_dir()
    assert not (root / ".agent-worktrees-locks").exists()
    assert not (root / ".agent-worktrees-tmp").exists()


def test_relation_cap_never_evicts_bound_relation():
    projection = {
        "version": 1,
        "session_id": "session-a",
        "relations": [
            {
                "project": "example",
                "worktree_id": f"controller-{index:03d}",
                "role": "controller",
                "relation_revision": index,
                "relation_state": "finalized",
            }
            for index in range(session_projection.MAX_RELATIONS)
        ],
        "overflow": False,
        "omitted_relations": 0,
    }
    bound = {
        "project": "example",
        "worktree_id": "bound",
        "role": "bound",
    }

    merged = session_projection._merge_relation(projection, bound)

    assert len(merged["relations"]) == session_projection.MAX_RELATIONS
    assert bound in merged["relations"]
    assert merged["overflow"] is True
    assert merged["omitted_relations"] is None
    assert merged["history_complete"] is False

    updated_bound = dict(bound, relation_revision=2)
    merged_again = session_projection._merge_relation(merged, updated_bound)
    assert merged_again["overflow"] is True
    assert merged_again["omitted_relations"] is None

    extra = {
        "project": "example",
        "worktree_id": "controller-extra",
        "role": "controller",
    }
    merged_extra = session_projection._merge_relation(merged_again, extra)
    assert merged_extra["overflow"] is True
    assert merged_extra["omitted_relations"] is None
    retained_ids = {
        relation["worktree_id"] for relation in merged_extra["relations"]
    }
    assert "controller-000" not in retained_ids
    assert "controller-extra" in retained_ids


def test_relation_update_preserves_unknown_future_fields():
    projection = {
        "version": 1,
        "session_id": "session-a",
        "relations": [{
            "project": "example",
            "worktree_id": "wt-a",
            "role": "bound",
            "relation_revision": 1,
            "head_revision": 1,
            "lineage": {
                "predecessor": None,
                "successor": None,
                "future_lineage_field": {"preserve": True},
            },
            "future_relation_field": {"preserve": True},
        }],
        "overflow": False,
        "omitted_relations": 0,
        "future_projection_field": ["preserve"],
    }
    update = {
        "project": "example",
        "worktree_id": "wt-a",
        "role": "bound",
        "relation_revision": 2,
        "head_revision": 2,
        "lineage": {
            "predecessor": None,
            "successor": "session-b",
        },
    }

    merged = session_projection._merge_relation(projection, update)

    assert merged["future_projection_field"] == ["preserve"]
    assert merged["relations"][0]["future_relation_field"] == {"preserve": True}
    assert merged["relations"][0]["head_revision"] == 2
    assert merged["relations"][0]["lineage"] == {
        "predecessor": None,
        "successor": "session-b",
        "future_lineage_field": {"preserve": True},
    }


def test_restored_validation_ignores_unknown_future_lineage_fields(
    tmp_tracking_dir,
):
    record = _record(tmp_tracking_dir)
    relation = session_projection.bound_relation(record, "session-a")
    relation["lineage"]["future_lineage_field"] = {"preserve": True}
    projection = {
        "version": 1,
        "session_id": "session-a",
        "relations": [relation],
        "overflow": False,
        "omitted_relations": 0,
    }

    validation = session_projection.validate_restored_hint(
        "session-a",
        projection,
        record_loader=lambda _project, _worktree_id: record,
    )

    assert validation["status"] == "restored-validated"


def test_relations_are_serialized_by_revision_then_identity():
    projection = {
        "version": 1,
        "session_id": "session-a",
        "relations": [
            {
                "project": "example",
                "worktree_id": "later",
                "role": "controller",
                "relation_revision": 9,
            },
            {
                "project": "example",
                "worktree_id": "earlier",
                "role": "controller",
                "relation_revision": 2,
            },
        ],
        "overflow": False,
        "omitted_relations": 0,
    }
    update = {
        "project": "example",
        "worktree_id": "middle",
        "role": "controller",
        "relation_revision": 5,
    }

    merged = session_projection._merge_relation(projection, update)

    assert [
        relation["worktree_id"] for relation in merged["relations"]
    ] == ["earlier", "middle", "later"]


def test_projection_encoding_is_deterministic_and_bounded():
    projection = {
        "session_id": "session-a",
        "version": 1,
        "relations": [],
        "omitted_relations": 0,
        "overflow": False,
    }

    encoded = session_projection._encode(projection)

    assert encoded == session_projection._encode(dict(reversed(projection.items())))
    assert encoded.endswith(b"\n")
    with pytest.raises(session_projection.ProjectionError, match="exceeds"):
        session_projection._encode(
            dict(projection, future_field="x" * session_projection.MAX_BYTES)
        )


def test_non_object_relation_is_rejected(tmp_path, monkeypatch):
    session_dir = _session_root(tmp_path, monkeypatch)
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps({
            "version": 1,
            "session_id": "session-a",
            "relations": ["not-an-object"],
        }),
        encoding="utf-8",
    )

    with pytest.raises(session_projection.ProjectionError):
        session_projection.read("session-a")


def test_stale_relation_revision_cannot_replace_newer():
    newer = {
        "project": "example",
        "worktree_id": "wt-a",
        "role": "bound",
        "relation_revision": 5,
    }
    projection = {
        "version": 1,
        "session_id": "session-a",
        "relations": [newer],
        "overflow": False,
        "omitted_relations": 0,
    }

    stale = dict(newer, relation_revision=4, lifecycle_state="handed-off")

    migrated = session_projection._merge_relation(projection, stale)
    assert migrated["version"] == 2
    assert migrated["relations"] == [newer]


def test_corrupt_projection_is_rebuilt(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        "{not-json",
        encoding="utf-8",
    )

    tracking.set_head_session(record, "session-a")

    loaded = session_projection.read("session-a")
    assert loaded is not None
    assert loaded["relations"][0]["worktree_id"] == "wt-a"


def test_oversized_projection_is_blocked_without_replacement(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    sidecar = session_dir / session_projection.SIDECAR_NAME
    original = b"x" * (session_projection.MAX_BYTES + 4096)
    sidecar.write_bytes(original)

    tracking.set_head_session(record, "session-a")

    assert sidecar.read_bytes() == original
    assert session_projection.sync_bound(record, "session-a") == "blocked"


def test_oversized_projection_race_is_blocked_under_sidecar_lock(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    sidecar = session_dir / session_projection.SIDECAR_NAME
    oversized = b"x" * (session_projection.MAX_BYTES + 1)

    class GrowOnEnter:
        acquired = True

        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            sidecar.write_bytes(oversized)
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(tracking, "_RecordLock", GrowOnEnter)

    assert session_projection.sync_bound(record, "session-a") == "blocked"
    assert sidecar.read_bytes() == oversized


def test_handoff_updates_predecessor_when_it_is_not_head(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    _session_root(tmp_path, monkeypatch, "old")
    _session_root(tmp_path, monkeypatch, "current")
    _session_root(tmp_path, monkeypatch, "new")
    record = _record(tmp_tracking_dir, "old")
    record.sessions.extend([
        tracking.SessionEntry("current", "2026-01-02T00:00:00"),
        tracking.SessionEntry("new", "2026-01-03T00:00:00"),
    ])
    tracking.set_head_session(record, "current")
    tracking.open_handoff(record, "old", "token", save=False)

    tracking.link_handoff(record, "token", "new")

    old = session_projection.read("old")
    assert old is not None
    relation = old["relations"][0]
    assert relation["lifecycle_state"] == "handed-off"
    assert relation["lineage"]["successor"] == "new"


def test_concluded_succession_updates_non_head_predecessor(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    _session_root(tmp_path, monkeypatch, "old")
    _session_root(tmp_path, monkeypatch, "current")
    _session_root(tmp_path, monkeypatch, "new")
    record = _record(tmp_tracking_dir, "old")
    record.sessions.extend([
        tracking.SessionEntry("current", "2026-01-02T00:00:00"),
        tracking.SessionEntry("new", "2026-01-03T00:00:00"),
    ])
    tracking.set_head_session(record, "current")

    tracking.link_succession(
        record,
        "old",
        "new",
        predecessor_state="concluded",
    )

    old = session_projection.read("old")
    assert old is not None
    relation = old["relations"][0]
    assert relation["lifecycle_state"] == "concluded"
    assert relation["lineage"]["successor"] == "new"


def test_unrelated_session_sidecar_stays_byte_identical(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_a = _session_root(tmp_path, monkeypatch, "session-a")
    _session_root(tmp_path, monkeypatch, "session-b")
    record = _record(tmp_tracking_dir)
    tracking.set_head_session(record, "session-a")
    sidecar_a = session_a / session_projection.SIDECAR_NAME
    before = sidecar_a.read_bytes()

    record.sessions.append(
        tracking.SessionEntry("session-b", "2026-01-02T00:00:00")
    )
    tracking._next_lifecycle_revision(record, "session-b")
    tracking.save_record(record)

    assert sidecar_a.read_bytes() == before
    assert session_projection.read("session-b") is not None


def test_concurrent_projection_updates_do_not_corrupt_sidecar(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    tracking.set_head_session(record, "session-a")

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda _index: session_projection.sync_bound(record, "session-a"),
                range(24),
            )
        )

    loaded = session_projection.read("session-a")
    assert loaded is not None
    assert len(loaded["relations"]) == 1
    assert loaded["relations"][0]["worktree_id"] == "wt-a"
    assert results.count("written") <= 1
    assert set(results) <= {"written", "current"}


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_projection_has_private_permissions(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    root = sessions._session_state_dir()
    lock_dir = root / ".agent-worktrees-locks"
    temp_dir = root / ".agent-worktrees-tmp"
    lock_dir.mkdir(mode=0o777)
    temp_dir.mkdir(mode=0o777)
    lock_dir.chmod(0o777)
    temp_dir.chmod(0o777)
    record = _record(tmp_tracking_dir)

    tracking.set_head_session(record, "session-a")

    mode = (session_dir / session_projection.SIDECAR_NAME).stat().st_mode & 0o777
    assert mode == 0o600
    assert lock_dir.stat().st_mode & 0o777 == 0o700
    assert temp_dir.stat().st_mode & 0o777 == 0o700


def test_projection_temporary_files_stay_outside_session_tree(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)

    tracking.set_head_session(record, "session-a")

    assert list(session_dir.glob("*.tmp")) == []
    assert (sessions._session_state_dir() / ".agent-worktrees-tmp").is_dir()


def test_atomic_replace_failure_preserves_target_and_cleans_temp(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    tracking.set_head_session(record, "session-a")
    sidecar = session_dir / session_projection.SIDECAR_NAME
    original = sidecar.read_bytes()
    temp_dir = sessions._session_state_dir() / ".agent-worktrees-tmp"
    monkeypatch.setattr(
        tracking,
        "_replace_with_retry",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OSError("interrupted replacement")
        ),
    )

    with pytest.raises(OSError, match="interrupted replacement"):
        session_projection._atomic_replace(sidecar, temp_dir, b"replacement\n")

    assert sidecar.read_bytes() == original
    assert list(temp_dir.glob("*.tmp")) == []


def test_nonblocking_projection_sync_defers_under_lock_contention(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    _target, lock_base, _temp_dir = session_projection._session_paths(
        "session-a",
        writing=True,
    )
    context = multiprocessing.get_context("spawn")
    ready = context.Event()
    release = context.Event()
    holder = context.Process(
        target=_hold_projection_lock,
        args=(str(lock_base), ready, release),
        daemon=True,
    )
    holder.start()
    try:
        assert ready.wait(timeout=10)
        outcome = session_projection.sync_bound(
            record,
            "session-a",
            blocking=False,
        )
    finally:
        release.set()
        holder.join(timeout=10)

    assert outcome == "deferred"
    assert holder.exitcode == 0


def test_transient_path_resolution_failure_defers_projection_sync(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    monkeypatch.setattr(
        session_projection,
        "_validate_session_directory",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            session_projection.ProjectionUnavailable("temporarily unavailable")
        ),
    )

    assert session_projection.sync_bound(record, "session-a") == "deferred"


def test_deferred_projection_remains_dirty_for_next_save(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    outcomes = iter(["deferred", "written"])
    monkeypatch.setattr(
        session_projection,
        "sync_bound",
        lambda _record, _session_id, **_kwargs: next(outcomes),
    )
    tracking._next_lifecycle_revision(record, "session-a")

    tracking.save_record(record)
    assert record._session_projection_dirty == {"session-a"}

    tracking.save_record(record)
    assert record._session_projection_dirty == set()


def test_controller_retraction_salvages_parseable_projection(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    unrelated_relation = {
        "project": "example",
        "worktree_id": "other",
        "role": "controller",
        "relation_revision": 9,
    }
    unrelated_tombstone = {
        "project": "example",
        "worktree_id": "removed",
        "role": "controller",
        "relation_revision": 8,
    }
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps({
            "version": 1,
            "session_id": "session-a",
            "relations": [unrelated_relation, "malformed"],
            "relation_tombstones": [unrelated_tombstone, 42],
            "overflow": False,
            "omitted_relations": 0,
            "future_metadata": {"preserve": True},
        }),
        encoding="utf-8",
    )

    outcome = session_projection.sync_controller(record, "session-a")

    assert outcome == "written"
    rebuilt = session_projection.read("session-a")
    assert rebuilt is not None
    assert rebuilt["relations"] == [unrelated_relation]
    assert rebuilt["relation_tombstones"][0] == {
        "key_sha256": session_projection._relation_key_sha256(
            ("example", "removed", "controller")
        ),
        "relation_revision": 8,
        "sequence": 1,
    }
    assert len(rebuilt["relation_tombstones"]) == 2
    assert rebuilt["tombstone_overflow"] is True
    assert rebuilt["future_metadata"] == {"preserve": True}


def test_controller_retraction_defers_unparseable_json(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        "{not-json",
        encoding="utf-8",
    )

    assert session_projection.sync_controller(record, "session-a") == "deferred"


def _v2_projection(
    session_id: str = "session-a",
    *,
    history_complete: bool = True,
    overflow: bool = False,
    tombstone_overflow: bool = False,
) -> dict:
    return {
        "version": 2,
        "session_id": session_id,
        "relations": [],
        "relation_tombstones": [],
        "tombstone_sequence": 0,
        "history_complete": history_complete,
        "overflow": overflow,
        "omitted_relations": None if overflow else 0,
        "tombstone_overflow": tombstone_overflow,
    }


def _controller(
    worktree_id: str,
    revision: int,
    *,
    state: str = "active",
    payload_size: int = 0,
) -> dict:
    relation = {
        "project": "example",
        "worktree_id": worktree_id,
        "role": "controller",
        "relation_revision": revision,
        "controller_revision": revision,
        "relation_state": state,
    }
    if payload_size:
        relation["future_payload"] = "\\" * payload_size
    return relation


def test_explicit_new_registration_is_the_only_complete_creation_path(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    _session_root(tmp_path, monkeypatch, "fresh")
    record = _record(tmp_tracking_dir, "existing")
    record.sessions = []
    tracking.save_record(record, tmp_tracking_dir / "wt-a.yaml")

    tracking.register_session(
        "wt-a",
        "fresh",
        source="hook:new",
        initial_projection=True,
    )

    projection = session_projection.read("fresh")
    assert projection is not None
    assert projection["history_complete"] is True
    assert projection["overflow"] is False
    assert projection["omitted_relations"] == 0
    assert projection["tombstone_overflow"] is False

    _session_root(tmp_path, monkeypatch, "resume")
    tracking.register_session(
        "wt-a",
        "resume",
        source="hook:resume",
        initial_projection=False,
    )
    resumed = session_projection.read("resume")
    assert resumed is not None
    assert resumed["history_complete"] is False
    assert resumed["tombstone_overflow"] is True


def test_v1_migration_preserves_additive_fields_and_hashes_tombstones():
    relation = _controller("child", 4)
    relation["future_relation"] = {"preserve": True}
    v1 = {
        "version": 1,
        "session_id": "session-a",
        "relations": [relation],
        "relation_tombstones": [{
            "project": "example",
            "worktree_id": "removed",
            "role": "controller",
            "relation_revision": 7,
        }],
        "overflow": False,
        "omitted_relations": 0,
        "future_projection": {"preserve": True},
    }

    migrated = session_projection._migrate_v1_projection(v1)

    assert migrated["version"] == 2
    assert migrated["history_complete"] is False
    assert migrated["overflow"] is False
    assert migrated["omitted_relations"] == 0
    assert migrated["tombstone_overflow"] is False
    assert migrated["tombstone_sequence"] == 1
    assert migrated["future_projection"] == {"preserve": True}
    assert migrated["relations"][0]["future_relation"] == {"preserve": True}
    assert migrated["relation_tombstones"] == [{
        "key_sha256": session_projection._relation_key_sha256(
            ("example", "removed", "controller")
        ),
        "relation_revision": 7,
        "sequence": 1,
    }]


def test_v1_overflow_and_tombstone_loss_migrate_conservatively():
    tombstones = [
        {
            "project": "example",
            "worktree_id": f"removed-{index:03d}",
            "role": "controller",
            "relation_revision": index,
        }
        for index in range(130)
    ]
    tombstones.insert(4, {"project": "malformed"})
    v1 = {
        "version": 1,
        "session_id": "session-a",
        "relations": [],
        "relation_tombstones": tombstones,
        "overflow": True,
        "omitted_relations": 999999,
    }

    migrated = session_projection._migrate_v1_projection(v1)

    assert migrated["history_complete"] is False
    assert migrated["overflow"] is True
    assert migrated["omitted_relations"] is None
    assert migrated["tombstone_sequence"] == 130
    assert migrated["tombstone_overflow"] is True
    assert len(migrated["relation_tombstones"]) == 128
    assert [
        item["sequence"] for item in migrated["relation_tombstones"]
    ] == list(range(3, 131))


def test_v1_migrates_on_lifecycle_write(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    expected = session_projection.bound_relation(record, "session-a")
    sidecar = session_dir / session_projection.SIDECAR_NAME
    sidecar.write_text(
        json.dumps({
            "version": 1,
            "session_id": "session-a",
            "relations": [expected],
            "overflow": False,
            "omitted_relations": 0,
        }),
        encoding="utf-8",
    )

    assert session_projection.sync_bound(record, "session-a") == "written"
    migrated = session_projection.read("session-a")
    assert migrated is not None
    assert migrated["version"] == 2
    assert migrated["history_complete"] is False


def test_apply_backfill_migrates_current_v1_projection(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    expected = session_projection.bound_relation(record, "session-a")
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps({
            "version": 1,
            "session_id": "session-a",
            "relations": [expected],
            "overflow": False,
            "omitted_relations": 0,
        }),
        encoding="utf-8",
    )

    report = session_projection.backfill_relations(
        [record],
        apply=True,
        budget=1,
    )

    assert report["items"][0]["status"] == "repaired"
    assert session_projection.read("session-a")["version"] == 2


def test_apply_backfill_reconstructs_corrupt_projection_conservatively(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        "{not-json",
        encoding="utf-8",
    )

    report = session_projection.backfill_relations(
        [record],
        apply=True,
        budget=1,
    )

    assert report["items"][0]["status"] == "repaired"
    rebuilt = session_projection.read("session-a")
    assert rebuilt["relations"] == [
        session_projection.bound_relation(record, "session-a")
    ]
    assert rebuilt["history_complete"] is False
    assert rebuilt["overflow"] is False
    assert rebuilt["omitted_relations"] == 0
    assert rebuilt["tombstone_overflow"] is True


def test_compact_encoder_has_exact_canonical_bytes():
    projection = _v2_projection(
        history_complete=False,
        tombstone_overflow=True,
    )

    assert session_projection._encode(projection) == (
        b'{"history_complete":false,"omitted_relations":0,"overflow":false,'
        b'"relation_tombstones":[],"relations":[],"session_id":"session-a",'
        b'"tombstone_overflow":true,"tombstone_sequence":0,"version":2}\n'
    )


def test_count_retention_uses_contract_priority_and_stored_order():
    candidates = [
        _controller(
            f"terminal-{index:03d}",
            index,
            state="ended",
        )
        for index in range(128)
    ]
    nonterminal = _controller("nonterminal", 0)
    bound = {
        "project": "example",
        "worktree_id": "bound",
        "role": "bound",
        "relation_revision": 0,
        "head_revision": 0,
    }
    result = session_projection._select_relations(
        _v2_projection(),
        [*candidates, nonterminal, bound],
        [],
    )

    retained = {
        relation["worktree_id"] for relation in result["relations"]
    }
    assert len(retained) == session_projection.MAX_RELATIONS
    assert "bound" in retained
    assert "nonterminal" in retained
    assert "terminal-000" not in retained
    assert result["overflow"] is True
    assert result["history_complete"] is False
    assert result["omitted_relations"] is None
    assert result["relations"] == sorted(
        result["relations"],
        key=session_projection._relation_sort_key,
    )


def test_byte_retention_is_a_deterministic_priority_prefix():
    bound = {
        "project": "example",
        "worktree_id": "bound",
        "role": "bound",
        "relation_revision": 1,
        "head_revision": 1,
        "future_payload": "\\" * 1024,
    }
    candidates = [
        bound,
        *[
            _controller(
                f"controller-{index}",
                100 - index,
                payload_size=20_000,
            )
            for index in range(10)
        ],
    ]
    base = _v2_projection()

    forward = session_projection._select_relations(base, candidates, [])
    reverse = session_projection._select_relations(
        base,
        list(reversed(candidates)),
        [],
    )

    assert session_projection._encode(forward) == session_projection._encode(
        reverse
    )
    assert len(session_projection._encode(forward)) <= session_projection.MAX_BYTES
    assert forward["overflow"] is True
    retained = {
        relation["worktree_id"] for relation in forward["relations"]
    }
    priority = [
        relation["worktree_id"]
        for relation in sorted(
            candidates,
            key=session_projection._relation_priority_key,
        )
    ]
    assert retained == set(priority[:len(retained)])


def test_repeated_omitted_update_is_byte_stable_and_can_reenter():
    retained = [
        _controller(f"retained-{index:03d}", 1000 - index)
        for index in range(session_projection.MAX_RELATIONS)
    ]
    omitted = _controller("omitted", 1, state="ended")
    projection = session_projection._select_relations(
        _v2_projection(),
        [*retained, omitted],
        [],
    )
    before = session_projection._encode(projection)

    repeated = session_projection._merge_relation(projection, omitted)
    assert session_projection._encode(repeated) == before

    promoted = dict(
        omitted,
        relation_revision=2000,
        controller_revision=2000,
        relation_state="active",
    )
    reentered = session_projection._merge_relation(repeated, promoted)
    assert any(
        relation["worktree_id"] == "omitted"
        for relation in reentered["relations"]
    )
    assert reentered["overflow"] is True
    assert reentered["history_complete"] is False


def test_relation_and_tombstone_incompleteness_are_sticky():
    projection = _v2_projection(
        history_complete=False,
        overflow=True,
        tombstone_overflow=True,
    )
    projection["relations"] = [_controller("child", 3)]

    removed = session_projection._remove_relation(
        projection,
        ("example", "child", "controller"),
        3,
    )

    assert removed["overflow"] is True
    assert removed["omitted_relations"] is None
    assert removed["history_complete"] is False
    assert removed["tombstone_overflow"] is True


def test_tombstone_sequence_noop_fencing_and_newer_reassignment():
    key = ("example", "child", "controller")
    projection = _v2_projection()
    projection["relations"] = [_controller("child", 5)]

    removed = session_projection._remove_relation(projection, key, 5)
    assert removed["tombstone_sequence"] == 1
    assert removed["relation_tombstones"] == [{
        "key_sha256": session_projection._relation_key_sha256(key),
        "relation_revision": 5,
        "sequence": 1,
    }]
    assert session_projection._remove_relation(removed, key, 5) == removed

    stale = _controller("child", 5)
    assert session_projection._merge_relation(removed, stale) == removed

    reassigned = _controller("child", 6)
    restored = session_projection._merge_relation(removed, reassigned)
    assert restored["relation_tombstones"] == []
    assert restored["relations"] == [reassigned]
    assert restored["tombstone_sequence"] == 1


def test_tombstone_overflow_retains_latest_sequences_deterministically():
    projection = _v2_projection()
    for index in range(130):
        projection = session_projection._remove_relation(
            projection,
            ("example", f"child-{index:03d}", "controller"),
            index,
        )

    assert projection["tombstone_sequence"] == 130
    assert projection["tombstone_overflow"] is True
    assert len(projection["relation_tombstones"]) == 128
    assert [
        item["sequence"] for item in projection["relation_tombstones"]
    ] == list(range(3, 131))

    last = session_projection._encode(projection)
    same = session_projection._remove_relation(
        projection,
        ("example", "child-129", "controller"),
        129,
    )
    assert session_projection._encode(same) == last


def test_tombstone_growth_reruns_byte_retention():
    low = 0
    high = 40_000
    best = None
    while low <= high:
        size = (low + high) // 2
        candidates = [
            _controller("higher", 2, payload_size=size),
            _controller("lower", 1, payload_size=size),
        ]
        selected = session_projection._select_relations(
            _v2_projection(),
            candidates,
            [],
        )
        if not selected["overflow"] and len(selected["relations"]) == 2:
            best = selected
            low = size + 1
        else:
            high = size - 1
    assert best is not None

    with_tombstone = session_projection._remove_relation(
        best,
        ("example", "unrelated", "controller"),
        1,
    )

    assert with_tombstone["overflow"] is True
    assert len(with_tombstone["relations"]) == 1
    assert with_tombstone["relations"][0]["worktree_id"] == "higher"


def test_corrupt_incremental_reconstruction_uses_conservative_flags(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    sidecar = session_dir / session_projection.SIDECAR_NAME
    sidecar.write_text("{not-json", encoding="utf-8")

    assert session_projection.sync_bound(record, "session-a") == "written"
    rebuilt = session_projection.read("session-a")
    assert rebuilt is not None
    assert rebuilt["history_complete"] is False
    assert rebuilt["overflow"] is False
    assert rebuilt["omitted_relations"] == 0
    assert rebuilt["tombstone_overflow"] is True


def test_parseable_corrupt_v1_reconstructs_conservatively(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    expected = session_projection.bound_relation(record, "session-a")
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps({
            "version": 1,
            "session_id": "session-a",
            "relations": [expected],
            "overflow": "false",
            "omitted_relations": -1,
        }),
        encoding="utf-8",
    )

    assert session_projection.sync_bound(record, "session-a") == "written"
    rebuilt = session_projection.read("session-a")
    assert rebuilt["relations"] == [expected]
    assert rebuilt["history_complete"] is False
    assert rebuilt["overflow"] is False
    assert rebuilt["omitted_relations"] == 0
    assert rebuilt["tombstone_overflow"] is True


def test_parseable_corrupt_v1_preserves_valid_sticky_overflow(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    expected = session_projection.bound_relation(record, "session-a")
    (session_dir / session_projection.SIDECAR_NAME).write_text(
        json.dumps({
            "version": 1,
            "session_id": "session-a",
            "relations": [expected],
            "overflow": True,
            "omitted_relations": -1,
        }),
        encoding="utf-8",
    )

    assert session_projection.sync_bound(record, "session-a") == "written"
    rebuilt = session_projection.read("session-a")
    assert rebuilt["history_complete"] is False
    assert rebuilt["overflow"] is True
    assert rebuilt["omitted_relations"] is None
    assert rebuilt["tombstone_overflow"] is True


def test_recoverable_v2_preserves_valid_sticky_overflow():
    duplicate = _controller("duplicate", 1)
    projection = _v2_projection(
        history_complete=False,
        overflow=True,
    )
    projection["relations"] = [duplicate, duplicate]
    recovered = session_projection._recover_v2_projection(projection)

    assert recovered["history_complete"] is False
    assert recovered["overflow"] is True
    assert recovered["omitted_relations"] is None
    assert recovered["tombstone_overflow"] is True


def test_maximum_shape_is_within_the_hard_byte_limit():
    projection = _v2_projection(history_complete=False)
    projection["relations"] = [
        _controller(
            f"controller-{index:03d}",
            index,
            state="ended" if index % 2 else "active",
            payload_size=256,
        )
        for index in range(session_projection.MAX_RELATIONS)
    ]
    projection["relation_tombstones"] = [
        {
            "key_sha256": f"{index:064x}",
            "relation_revision": index,
            "sequence": index + 1,
        }
        for index in range(session_projection.MAX_RELATION_TOMBSTONES)
    ]
    projection["tombstone_sequence"] = session_projection.MAX_RELATION_TOMBSTONES

    encoded = session_projection._encode(projection)
    assert len(encoded) <= session_projection.MAX_BYTES


def test_future_schema_write_is_blocked_and_byte_identical(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    sidecar = session_dir / session_projection.SIDECAR_NAME
    original = (
        b'{"version":3,"session_id":"session-a","relations":[],"future":true}\n'
    )
    sidecar.write_bytes(original)

    assert session_projection.sync_bound(record, "session-a") == "blocked"
    assert sidecar.read_bytes() == original


def test_bound_relation_that_cannot_fit_blocks_without_replacement(
    tmp_path, tmp_tracking_dir, monkeypatch, monkeypatch_config
):
    session_dir = _session_root(tmp_path, monkeypatch)
    record = _record(tmp_tracking_dir)
    sidecar = session_dir / session_projection.SIDECAR_NAME
    original_projection = _v2_projection(history_complete=False)
    original = session_projection._encode(original_projection)
    sidecar.write_bytes(original)
    huge = session_projection.bound_relation(record, "session-a")
    huge["future_payload"] = "x" * session_projection.MAX_BYTES
    monkeypatch.setattr(
        session_projection,
        "bound_relation",
        lambda _record, _session_id: huge,
    )

    assert session_projection.sync_bound(record, "session-a") == "blocked"
    assert sidecar.read_bytes() == original
