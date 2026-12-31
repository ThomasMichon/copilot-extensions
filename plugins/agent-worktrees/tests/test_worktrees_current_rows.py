"""Owner-side current serialization preserves aggregates, not growing ledgers."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_worktrees import __main__ as core
from agent_worktrees import config as cfg
from agent_worktrees import delegate_cli, git_ops, list_cache, list_cli, sessions, tracking
from agent_worktrees import status_monitor_cutover as control
from agent_worktrees import worktrees_client, worktrees_reporting
from agent_worktrees import worktrees_current_rows as current
from agent_worktrees import worktrees_projection as projection
from agent_worktrees.worktrees_projection_index import ProjectionError
from agent_worktrees.worktrees_runtime import WorktreesRuntime


def test_worktrees_current_rows_bound_links_and_keep_exact_asset_totals(tmp_path: Path) -> None:
    record = SimpleNamespace(resources=[
        tracking.ResourceClaim(kind="worktree", ref=f"child-{i}", state="active")
        for i in range(1100)
    ] + [
        tracking.ResourceClaim(kind="pr", ref="held", state="at-rest"),
        tracking.ResourceClaim(kind="pr", ref="gone", state="released"),
    ])
    entries = [{"label": f"child-{i}", "url": f"https://example/{i}"} for i in range(1100)]
    row: dict[str, Any] = {"id": "owner"}
    current.add_claims(row, record, entries, current_only=True)
    assert row["claims_assets"] == {
        "held_count": 1101, "by_kind": {"worktree": 1100, "pr": 1}, "details_available": True,
    }
    assert row["claims_link_count"] == 1100
    assert row["claims_links_complete"] is False
    assert len(row["claims_links"]) == current.MAX_CURRENT_CLAIM_LINKS
    store = projection.WorktreesProjection(tmp_path / "current.sqlite3")
    store.publish("project", [row], observed_at=1)
    assert store.read("project", worktree_id="owner")["worktrees"] == [row]


def test_worktrees_current_rows_keep_legacy_claim_summary_and_details_unchanged() -> None:
    record = SimpleNamespace(resources=[])
    entries = [{"label": str(i), "url": str(i)} for i in range(100)]
    row: dict[str, Any] = {}
    current.add_claims(row, record, entries, current_only=False)
    assert row == {"claims_summary": " \u00b7 ".join(str(i) for i in range(100)),
                   "claims_links": entries}


def test_worktrees_current_rows_bound_summary_bytes_not_just_link_count() -> None:
    row: dict[str, Any] = {}
    current.add_claims(
        row, SimpleNamespace(resources=[]),
        [{"label": "x" * projection.MAX_TEXT_BYTES}] * 10, current_only=True,
    )
    assert len(row["claims_summary"].encode("utf-8")) == projection.MAX_TEXT_BYTES
    assert len(row["claims_links"]) == 1
    assert row["claims_links_complete"] is False
    assert row["claims_link_count"] == 10


def test_worktrees_current_rows_do_not_hide_claim_materialization_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable() -> None:
        raise OSError("claim registry unavailable")

    monkeypatch.setattr(core.claim_kinds_registry, "effective_pecking_order", unavailable)
    with pytest.raises(OSError, match="registry unavailable"):
        current.populate_claims({}, SimpleNamespace(resources=[], repo="project"), None,
                                current_only=True)


def test_worktrees_current_rows_materialization_is_producer_only_and_marks_unknown_facts(tmp_path: Path) -> None:
    path = tmp_path / "checkout"
    path.mkdir()
    (path / ".git").write_text("gitdir: unused")
    record = SimpleNamespace(
        worktree_id="one", worktree_path=str(path), status="active",
        machine_fields={}, creation_nonce="", codename="",
    )
    calls: list[tuple[SimpleNamespace, dict[str, Any]]] = []

    def serialize(rec: SimpleNamespace, **kwargs: Any) -> dict[str, Any]:
        calls.append((rec, kwargs))
        return {"id": rec.worktree_id}

    rows = current.materialize(
        cast(Any, [record]), serialize=serialize, observed_at=123, state_map={}, mux_map={},
        session_ctx=None, bare_orphan_wts=None, bridge_live_wts=None,
    )
    assert calls[0][1]["current_only"] is True
    assert rows[0]["checkout_present"] is True
    assert rows[0]["fact_provenance"]["record"]["quality"] == "current"
    assert rows[0]["fact_provenance"]["git"]["quality"] == "unavailable"
    assert rows[0]["fact_provenance"]["session"]["observed_at"] is None
    store = projection.WorktreesProjection(tmp_path / "current.sqlite3")
    store.publish("project", rows, observed_at=123)
    calls.clear()
    store.read("project", worktree_id="one")
    projection.read_advisory(tmp_path / "current.sqlite3", "project", worktree_id="one")
    assert calls == []


@pytest.mark.parametrize("yielded", [False, True])
def test_worktrees_current_rows_real_engine_serialization_preserves_counts_and_git_state(
    tmp_path: Path, yielded: bool,
) -> None:
    record = tracking.WorktreeRecord(
        worktree_id="one", branch="worktree/one", worktree_path=str(tmp_path),
        repo="project", machine="host", platform="windows",
        started_at="2026-10-13T00:00:00", last_resumed_at="2026-10-13T00:00:00",
        resume_count=0, title="Current task", status="active", completed_at=None,
        sessions=None, prs=[tracking.PRRecord(state="open", branch="worktree/one", number=7)],
        resources=[tracking.ResourceClaim(kind="worktree", ref=f"child-{i}") for i in range(1000)],
        creation_nonce="current-creation",
    )
    if yielded:
        record.sessions = [
            tracking.SessionEntry(
                session_id="yielded-head", started_at=record.started_at, state="yielded",
            ),
        ]
        record.head_transitions = [
            tracking.HeadTransition(1, "yielded-head", "handoff", record.started_at),
        ]
        assert record.resolved_head_session is None
    info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.WIP, ahead=3, behind=2, dirty=4)
    row = core._worktree_to_dict(record, state_info=info, current_only=True)
    assert "resources" not in row and "prs" not in row and "sessions" not in row
    assert row["claims_assets"]["held_count"] == 1000
    assert row["claims_assets"]["by_kind"] == {"worktree": 1000}
    assert row["pr_count"] == 1 and row["pr"]["number"] == 7
    assert row["dirty"] == 4
    assert row["creation_nonce"] == "current-creation"
    if yielded:
        assert row["head_yielded"] is True
        assert row["last_session_id"] == "yielded-head"
    else:
        assert "head_yielded" not in row
    store = projection.WorktreesProjection(tmp_path / "current.sqlite3")
    store.publish("project", [row], observed_at=123)
    assert store.read("project", worktree_id="one")["worktrees"] == [row]
    assert projection.read_advisory(
        tmp_path / "current.sqlite3", "project", worktree_id="one",
    )["worktrees"] == [row]


@pytest.mark.parametrize(
    ("field", "value"), [
        ("creation_nonce", True), ("head_yielded", "true"),
        ("pair_ref", True), ("pair_ref", 123),
        ("mux_observation_unavailable", "true"),
        ("session_lock_observation_unavailable", "true"),
    ],
)
def test_worktrees_current_rows_reject_invalid_current_identity_field_types(
    tmp_path: Path, field: str, value: object,
) -> None:
    store = projection.WorktreesProjection(tmp_path / "current.sqlite3")
    with pytest.raises(ProjectionError, match=f"field type: {field}"):
        store.publish("project", [{"id": "one", field: value}], observed_at=123)


def _paired_record(
    checkout: Path, *, pair_ref: str = "host:knowledge:paired-k-abcd",
) -> tracking.WorktreeRecord:
    checkout.mkdir(parents=True, exist_ok=True)
    (checkout / ".git").write_text("gitdir: unused", encoding="utf-8")
    return tracking.WorktreeRecord(
        worktree_id="paired-h-abcd",
        branch="worktree/paired-h-abcd",
        worktree_path=str(checkout),
        repo="project",
        machine="host",
        platform="windows",
        started_at="2026-12-30T00:00:00",
        last_resumed_at="2026-12-30T00:00:00",
        resume_count=1,
        title="Paired task",
        status="active",
        completed_at=None,
        creation_nonce="paired-nonce-1",
        codename="paired-h-abcd",
        pair_id="20261230-120000-abcd",
        pair_role="harness",
        pair_ref=pair_ref,
        pair_kind="worktree",
    )


def _materialize_paired(
    record: tracking.WorktreeRecord, *, observed_at: float,
) -> list[dict[str, Any]]:
    rows = current.materialize(
        [record],
        serialize=core._worktree_to_dict,
        observed_at=observed_at,
        state_map={
            record.worktree_id: git_ops.WorktreeStateInfo(
                state=git_ops.WorktreeState.WIP, ahead=1, behind=0, dirty=0,
            ),
        },
        mux_map={},
        session_ctx=None,
        bare_orphan_wts=None,
        bridge_live_wts=None,
    )
    delegate_cli.annotate_delegate_graph(rows, current_only=True)
    return rows


@pytest.mark.parametrize("version", [1, 2])
def test_paired_worktree_row_publishes_current_across_update_boundary(
    tmp_path: Path, version: int,
) -> None:
    db_path = tmp_path / "worktrees-current.sqlite3"
    checkout = tmp_path / "checkout"
    record = _paired_record(checkout)
    pre_update_rows = _materialize_paired(record, observed_at=10)
    pre_update_row = worktrees_reporting.publication_row(pre_update_rows[0])
    assert pre_update_row.pop("pair_ref") == "host:knowledge:paired-k-abcd"

    prior = projection.WorktreesProjection(db_path, wire_platform=cfg.detect_platform())
    prior.activate()
    prior.publish("project", [pre_update_row], observed_at=10)
    prior_generation = prior.generation
    prior.close()

    owner = WorktreesRuntime(db_path)
    owner.activate()
    try:
        rows = _materialize_paired(record, observed_at=20)
        owner.publish("project", rows, observed_at=20)
        query: dict[str, Any] = {
            "contract_version": version,
            "project": "project",
            "passive": True,
        }
        live = worktrees_client.validate_result(owner.handle(query), query)
        assert live["projection"]["quality"] == "current"
        assert live["projection"]["generation"] == owner.store.generation
        assert live["projection"]["generation"] != prior_generation
        assert live["projection"]["revision"] == 1
        assert "availability" not in live
        row = live["worktrees"][0]
        assert row["pair_id"] == "20261230-120000-abcd"
        assert row["pair_role"] == "harness"
        assert row["pair_ref"] == "host:knowledge:paired-k-abcd"
        assert row["pair_kind"] == "worktree"

        updated_ref = "host:knowledge:paired-k-ef01"
        updated_rows = _materialize_paired(
            _paired_record(checkout, pair_ref=updated_ref), observed_at=30,
        )
        owner.publish("project", updated_rows, observed_at=30, incremental=((), 1))
        live_v2 = worktrees_client.validate_result(owner.handle(query), query)
        assert live_v2["projection"]["revision"] == 2
        assert live_v2["worktrees"][0]["pair_ref"] == updated_ref
        if version == 2:
            assert live_v2["worktrees"][0]["semantic_revision"] == 2

        saved = worktrees_client.saved_result(query, "resident stopped", db_path=db_path)
        assert saved["projection"]["quality"] == "advisory"
        assert saved["availability"] == {"status": "advisory", "reason": "resident stopped"}
        assert saved["worktrees"][0]["pair_ref"] == updated_ref
    finally:
        owner.shutdown()


def test_passive_list_cli_serves_current_paired_row_across_update_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "worktrees-current.sqlite3"
    checkout = tmp_path / "checkout"
    record = _paired_record(checkout)
    pre_update_row = worktrees_reporting.publication_row(
        _materialize_paired(record, observed_at=10)[0],
    )
    pre_update_row.pop("pair_ref")

    prior = projection.WorktreesProjection(db_path, wire_platform=cfg.detect_platform())
    prior.activate()
    prior.publish("project", [pre_update_row], observed_at=10)
    prior_generation = prior.generation
    prior.close()

    owner = WorktreesRuntime(db_path)
    owner.activate()
    token_path = tmp_path / "token"
    token_path.write_text("fixture-token", encoding="utf-8")
    server = control.ControlServer(lambda _action, payload: owner.handle(payload), token="fixture-token")
    server.start()
    try:
        owner.publish("project", _materialize_paired(record, observed_at=20), observed_at=20)
        monkeypatch.setattr(
            "zdd.routing.read_active_endpoint",
            lambda *a, **kw: SimpleNamespace(base_url=f"http://127.0.0.1:{server.port}"),
        )
        monkeypatch.setattr(control, "control_token_path", lambda runtime_home=None: token_path)
        monkeypatch.setattr(worktrees_client.monitor, "_aw_runtime_home", lambda: tmp_path)
        monkeypatch.setattr(worktrees_client.monitor, "_status_monitor_enabled", lambda: True)
        monkeypatch.setattr(list_cli, "_status_monitor_enabled", lambda: True)
        monkeypatch.setattr(cfg, "project_name", lambda: "project")
        monkeypatch.setattr(
            worktrees_client.monitor, "_ensure_status_monitor",
            lambda: pytest.fail("started the resident"),
        )
        monkeypatch.setattr(
            list_cache, "note_demand", lambda *a, **k: pytest.fail("recorded demand"),
        )

        rc = list_cli.cmd_list(argparse.Namespace(
            json=True, passive=True, tracking_status="all", all=True, include_other_platforms=True,
        ))
        result = json.loads(capfd.readouterr().out)
        assert rc == 0
        assert result["ok"] is True
        assert result["projection"]["quality"] == "current"
        assert result["projection"]["generation"] == owner.store.generation
        assert result["projection"]["generation"] != prior_generation
        assert result["projection"]["revision"] == 1
        assert "availability" not in result
        assert len(result["worktrees"]) == 1
        assert result["worktrees"][0]["pair_ref"] == "host:knowledge:paired-k-abcd"

        saved = worktrees_client.saved_result(
            {"contract_version": 1, "project": "project"}, "offline check", db_path=db_path,
        )
        assert saved["projection"]["quality"] == "advisory"
        assert saved["availability"]["status"] == "advisory"
        assert saved["worktrees"][0]["pair_ref"] == "host:knowledge:paired-k-abcd"
    finally:
        server.close()
        owner.shutdown()


def test_pair_ref_rollback_keeps_strict_unknown_field_validation_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "current.sqlite3"
    store = projection.WorktreesProjection(db_path)
    with pytest.raises(ProjectionError, match="undeclared fields"):
        store.publish("project", [{"id": "one", "undeclared_field": "x"}], observed_at=1)

    paired = {
        "id": "paired-h-abcd",
        "pair_id": "20261230-120000-abcd",
        "pair_role": "harness",
        "pair_ref": "host:knowledge:paired-k-abcd",
        "pair_kind": "worktree",
    }
    store.publish("project", [paired], observed_at=1)
    assert projection.read_advisory(db_path, "project")["worktrees"] == [paired]

    monkeypatch.setattr(projection, "ROW_FIELDS", projection.ROW_FIELDS - {"pair_ref"})
    with pytest.raises(ProjectionError, match="undeclared fields"):
        projection.read_advisory(db_path, "project")

    # Rolling back to a pre-pair_ref baseline writer refuses the expanded
    # advisory row until the baseline writer activates and republishes rows
    # without pair_ref.
    legacy = projection.WorktreesProjection(db_path)
    legacy.activate(expected_generation=store.generation)
    legacy_row = {k: v for k, v in paired.items() if k != "pair_ref"}
    legacy.publish("project", [legacy_row], observed_at=2)
    assert projection.read_advisory(db_path, "project")["worktrees"] == [legacy_row]


def test_worktrees_current_rows_rich_record_serialization_matches_row_fields(
    tmp_path: Path,
) -> None:
    checkout = tmp_path / "rich-checkout"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: unused", encoding="utf-8")
    record = tracking.WorktreeRecord(
        worktree_id="rich-wt-1",
        branch="worktree/rich-wt-1",
        worktree_path=str(checkout),
        repo="project",
        machine="host",
        platform="windows",
        started_at="2026-12-30T00:00:00",
        last_resumed_at="2026-12-30T01:00:00",
        resume_count=2,
        title="Rich current row",
        status="active",
        completed_at="2026-12-30T02:00:00",
        kind="session",
        owner="owner-name",
        checkout_managed=False,
        bound_agent="agent-x",
        sparse_mode="cone",
        sparse_paths=["apps/a"],
        dispatch_attempt=tracking.DispatchAttempt(
            task_id="task-1", reservation_key="res-1", attempt=1, driver="core-v2",
            supervisor="sup-1", creator_machine="host",
        ),
        follow_up=True,
        paused=True,
        summary="Working on fix",
        status_note_at="2026-12-30T01:30:00",
        activity="Running checks",
        activity_at="2026-12-30T01:45:00",
        caller_worktree="host:project:caller-1",
        owner_ref="host:project:owner-1",
        pair_id="20261230-120000-rich",
        pair_role="harness",
        pair_ref="host:knowledge:rich-k-1",
        pair_kind="worktree",
        creation_nonce="rich-nonce",
        codename="rich-wt-1",
        prs=[tracking.PRRecord(state="open", branch="worktree/rich-wt-1", number=42)],
        resources=[tracking.ResourceClaim(kind="pr", ref="org/repo#42")],
    )
    ctx = sessions.SessionContext()
    norm = sessions._normalize_path(str(checkout))
    ctx.turn_count[norm] = 5
    ctx.last_message_at[norm] = "2026-12-30T01:50:00Z"
    ctx.active_sessions[norm] = ["sess-1"]
    ctx.stale_locks[norm] = [99999]
    ctx.live_intent[norm] = "Validating"
    ctx.live_intent_at[norm] = "2026-12-30T01:50:00Z"
    ctx.live_intent_idle[norm] = True
    ctx.live_rest[norm] = "idle"
    ctx.live_rest_at[norm] = "2026-12-30T01:50:00Z"

    rows = current.materialize(
        [record],
        serialize=core._worktree_to_dict,
        observed_at=50,
        state_map={
            record.worktree_id: git_ops.WorktreeStateInfo(
                state=git_ops.WorktreeState.WIP, ahead=2, behind=1, dirty=3,
                branch_drift=True, current_branch="other-branch",
            ),
        },
        mux_map={record.worktree_id: sessions.MuxInfo(exists=True, clients=1)},
        session_ctx=ctx,
        bare_orphan_wts={record.worktree_id},
        bridge_live_wts={record.worktree_id},
    )
    delegate_cli.annotate_delegate_graph(rows, current_only=True)
    pub_row = worktrees_reporting.publication_row(rows[0])
    assert set(pub_row) - projection.ROW_FIELDS == set()

    store = projection.WorktreesProjection(tmp_path / "rich.sqlite3")
    store.publish("project", [pub_row], observed_at=50)
    assert store.read("project", worktree_id="rich-wt-1")["worktrees"] == [pub_row]
    assert projection.read_advisory(
        tmp_path / "rich.sqlite3", "project", worktree_id="rich-wt-1",
    )["worktrees"] == [pub_row]


@pytest.mark.parametrize("unavailable", ["mux", "session", "both"])
def test_worktrees_current_rows_publish_real_unavailable_observations(tmp_path: Path, unavailable: str) -> None:
    record = tracking.WorktreeRecord(
        worktree_id="one", branch="worktree/one", worktree_path=str(tmp_path),
        repo="project", machine="host", platform="windows",
        started_at="2026-10-13T00:00:00", last_resumed_at="2026-10-13T00:00:00",
        resume_count=0, title="Current task", status="active", completed_at=None,
        mux_live=True, mux_live_at="2026-10-13T00:00:00",
    )
    context = sessions.SessionContext()
    if unavailable in {"session", "both"}:
        context.unavailable_paths.add(sessions._normalize_path(str(tmp_path)))
    row = core._worktree_to_dict(
        record, current_only=True, session_ctx=context,
        mux_info=sessions.MuxInfo(observed=unavailable not in {"mux", "both"}),
    )
    if unavailable in {"mux", "both"}:
        assert row["mux_observation_unavailable"] is True
        assert "mux_session" not in row
        assert row["mux_last_known"]["present"] is True
    if unavailable in {"session", "both"}:
        assert row["session_lock_observation_unavailable"] is True
        assert row["session_lock_live"] is None
        assert row["ff_eligible"] is False
    store = projection.WorktreesProjection(tmp_path / "current.sqlite3")
    store.publish("project", [{"id": "previous"}], observed_at=1)
    store.publish("project", [row], observed_at=123)
    assert store.read("project")["worktrees"] == [row]
    assert projection.read_advisory(tmp_path / "current.sqlite3", "project")["worktrees"] == [row]
