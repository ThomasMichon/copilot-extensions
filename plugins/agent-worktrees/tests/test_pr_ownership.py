"""Snapshot-only controller evidence, distinct from origin and liveness."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from agent_worktrees import config, controller_lineage, pr_sweep, pr_sweep_transport, session_projection, tracking
from agent_worktrees.pr_ownership import OwnershipSnapshot, RecordKey


def record(identity: str, *sessions: tracking.SessionEntry) -> tracking.WorktreeRecord:
    return tracking.WorktreeRecord(
        worktree_id=identity, branch=f"worktree/{identity}", worktree_path=f"/example/{identity}",
        repo="host", machine="worker", platform="linux", started_at="2026-01-01",
        last_resumed_at="2026-01-01", resume_count=0, title=None, status="active",
        completed_at=None, sessions=list(sessions),
    )


@pytest.fixture(autouse=True)
def forbid_external_reads(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("ownership escaped the admitted record snapshot")

    monkeypatch.setattr(session_projection, "is_restored", forbidden)
    monkeypatch.setattr(session_projection, "read", forbidden)
    monkeypatch.setattr(controller_lineage, "_default_record_loader", forbidden)
    monkeypatch.setattr(config, "load_config", forbidden)
    yield


def observe(
    child: tracking.WorktreeRecord, *parents: tracking.WorktreeRecord,
) -> dict[str, object]:
    records: dict[RecordKey, tracking.WorktreeRecord] = {
        (item.repo, item.worktree_id): item for item in (child, *parents)
    }

    def resolve(machine: str, project: str, identity: str) -> tracking.WorktreeRecord | None:
        found = records.get((project, identity))
        return found if found is not None and found.execution_machine == machine else None

    return OwnershipSnapshot(records, resolve, local_machine="worker").observe(child)


def relation(ref: str | None, session: str | None = None) -> tracking.ControllerRelation:
    return tracking.ControllerRelation(
        kind="worktree" if ref else "session", source="explicit", relation_revision=1,
        created_at="2026-01-01", controller_ref=ref, controller_session_id=session,
    )


def test_recorded_controller_successor_is_not_origin_or_live_process() -> None:
    parent = record("parent",
                    tracking.SessionEntry("old", "2026-01-01", state="handed-off", successor="current"),
                    tracking.SessionEntry("current", "2026-01-02"))
    child = record("child")
    child.owner_ref = "worker/host/recipient#current"
    child.parent_session = "origin"
    child.controllers = [relation("worker/host/parent#old")]
    result = observe(child, parent)
    assert result["claim_owner_ref"] == "worker/host/recipient#current"
    assert "origin_owner_ref" not in result
    assert result["origin_session_id"] == "origin"
    assert result["bound_session_id"] is None
    assert result["liveness"] == "not-observed"
    assert isinstance(result["controllers"], list)
    finding = result["controllers"][0]
    assert finding["lineage"] == ["old", "current"]
    assert finding["terminal_session_id"] == finding["bound_session_id"] == "current"
    assert finding["binding_status"] == "current"


@pytest.mark.parametrize("metadata", [
    {"controllers": "unsupported"},
    {"controllers": [{"kind": "future-controller"}]},
    {"controller_revision": "invalid"},
])
def test_incomplete_controller_metadata_survives_record_loading(
    tmp_path: Path, metadata: dict[str, object],
) -> None:
    path = tmp_path / "child.yaml"
    tracking.save_record(record("child"), path)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data.update(metadata)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    loaded = tracking.load_record(path)
    result = observe(loaded)
    assert result["controllers"] == []
    assert result["controller_metadata_opaque"] is True
    assert observe(record("complete"))["controller_metadata_opaque"] is False


def test_incomplete_metadata_preserves_parsed_controller_findings() -> None:
    parent = record("parent", tracking.SessionEntry("current", "2026-01-01"))
    child = record("child")
    child.controllers = [relation("worker/host/parent#current")]
    child.controller_metadata_opaque = True
    result = observe(child, parent)
    assert result["controller_metadata_opaque"] is True
    assert isinstance(result["controllers"], list)
    assert result["controllers"][0]["binding_status"] == "current"


@pytest.mark.parametrize("case,expected", [
    ("non-head", "stale"), ("concluded", "stale"), ("cycle", "ambiguous"),
    ("split", "ambiguous"), ("foreign", "unavailable"),
])
def test_stale_ambiguous_and_foreign_controllers_stay_distinct(case: str, expected: str) -> None:
    old = tracking.SessionEntry("old", "2026-01-01")
    parent = record("parent", old, tracking.SessionEntry("current", "2026-01-02"))
    child = record("child")
    child.controllers = [relation("worker/host/parent#old")]
    if case == "concluded":
        old.state = "concluded"
    elif case == "cycle":
        old.successor = "old"
    elif case == "split":
        old.successor = "current"
        parent.handoffs = [tracking.SessionHandoff(
            ordinal=1, token="handoff", predecessor="old", state="linked",
            successor="other", opened_at="2026-01-02",
        )]
    elif case == "foreign":
        child.controllers = [relation("foreign/host/parent#old")]
    result = observe(child, parent)
    assert isinstance(result["controllers"], list)
    finding = result["controllers"][0]
    assert finding["binding_status"] == expected
    if case == "foreign":
        assert finding["status"] == "outside-snapshot"
        assert finding["bound_session_id"] is None


def test_session_only_controller_requires_unique_admitted_binding() -> None:
    child = record("child")
    child.controllers = [relation(None, "session")]
    parent = record("parent", tracking.SessionEntry("session", "2026-01-01"))
    parent.repo = "other-project"
    duplicate = record("duplicate", tracking.SessionEntry("session", "2026-01-01"))
    for parents, expected in [((), "outside-snapshot"), ((parent,), "resolved"),
                              ((parent, duplicate), "ambiguous")]:
        result = observe(child, *parents)
        assert isinstance(result["controllers"], list)
        assert result["controllers"][0]["status"] == expected


@pytest.mark.parametrize("mutation", [
    "legacy", "current", "opaque", "bad-opacity", "bad-owner", "bad-version", "bad-controller", "live",
])
def test_transport_round_trip_preserves_legacy_and_rejects_malformed_ownership(mutation: str) -> None:
    child = record("child")
    child.controllers = [relation("worker/host/missing#session")]
    ownership = observe(child)
    if mutation == "bad-version":
        ownership["version"] = True
    elif mutation == "bad-controller":
        assert isinstance(ownership["controllers"], list)
        ownership["controllers"][0]["bound_session_id"] = ["not-an-id"]
    elif mutation == "live":
        ownership["liveness"] = "live"
    elif mutation == "opaque":
        ownership["controller_metadata_opaque"] = True
    elif mutation == "bad-opacity":
        ownership["controller_metadata_opaque"] = "false"
    elif mutation == "bad-owner":
        ownership["claim_owner_ref"] = ["not-an-owner"]
    root: dict[str, object] = {"worktree_id": "child"}
    if mutation != "legacy":
        root["ownership"] = ownership
    payload = json.loads(json.dumps({
        "schema": pr_sweep.SCHEMA, "version": 1, "repo": "example/widgets",
        "cell": "worker/linux", "checked_utc": "2026-01-01T00:00:00Z",
        "roots": [root], "claims": [], "errors": [],
    }))
    if mutation in ("legacy", "current", "opaque"):
        assert pr_sweep_transport.validate_observation(payload, repo="example/widgets") == payload
    else:
        with pytest.raises(ValueError, match="ownership|controller"):
            pr_sweep_transport.validate_observation(payload, repo="example/widgets")
