"""Source/PR display qualification does not change checkout or cleanup facts."""

import argparse
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Protocol

import pytest

from agent_worktrees import __main__ as cli
from agent_worktrees import (
    closure_descriptor, config, disposition_history, downstream_obligations as downstream, git_ops,
    list_cli, list_inventory, record_reporting, sessions, status_bar_cli, tracking,
    worktree_status_audit, worktree_status_compute, worktree_git_facts,
)
from agent_worktrees.picker_support import derive


class _Publish(Protocol):
    def __call__(self, *records: tracking.WorktreeRecord) -> None: ...


def _record(
    wid: str, *, project: str = "proj", state: str | None = "completed",
    claims: Sequence[tracking.ResourceClaim] = (), prs: Sequence[tracking.PRRecord] = (),
    platform: str = "linux",
) -> tracking.WorktreeRecord:
    return tracking.WorktreeRecord(
        worktree_id=wid, branch="worktree/" + wid, worktree_path="", repo=project,
        machine="machine", platform=platform, started_at="2026-10-01T10:00:00",
        last_resumed_at="2026-10-01T10:00:00", resume_count=0, title=None,
        status="active", completed_at=None, git_state=state,
        resources=list(claims), prs=list(prs),
    )


def _edge(
    wid: str, *, machine: str = "machine", project: str = "proj", state: str = "active",
) -> tracking.ResourceClaim:
    return tracking.ResourceClaim(kind="worktree", ref=f"{machine}/{project}/{wid}", state=state)


def _pr_claim(state: str = "active") -> tracking.ResourceClaim:
    return tracking.ResourceClaim(kind="pr", ref="owner/project#17", state=state)


@pytest.fixture
def publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Publish:
    monkeypatch.setattr(record_reporting, "_hostname", lambda: "machine")
    monkeypatch.setattr(record_reporting, "_platform", lambda: "linux")
    monkeypatch.setattr(config, "project_dir", lambda name=None: tmp_path / (name or "proj"))

    def save(*records: tracking.WorktreeRecord) -> None:
        for rec in records:
            path = tmp_path / rec.repo / "worktrees" / (rec.worktree_id + ".yaml")
            path.parent.mkdir(parents=True, exist_ok=True)
            tracking.save_record(rec, path)

    return save


@pytest.mark.parametrize(("state", "label"), [
    ("dirty", "DIRTY*"), ("wip", "WIP*"), ("active", "WIP*"),
])
def test_qualified_source_does_not_change_parent_git_or_cleanup(
    publish: _Publish, state: str, label: str,
) -> None:
    parent = _record("parent", claims=[_edge("child")])
    child = _record("child", state=state)
    publish(child)
    info = git_ops.WorktreeStateInfo(git_ops.WorktreeState.COMPLETED, fetch_requested=True)
    row = cli._worktree_to_dict(parent, state_info=info)
    descriptor = row["closure"]

    publish(_record("child"))
    clean = cli._worktree_to_dict(parent, state_info=info)["closure"]
    assert row["state"] == "completed"
    for key in ("git", "base_state", "closure", "action", "blockers", "claims"):
        assert descriptor[key] == clean[key]
    assert descriptor["closure"] == {"final": False}
    assert descriptor["action"]["disposition"] == "blocked"
    assert descriptor["claims"] == {"held": 1}
    assert descriptor["label"] == clean["label"] == "MERGED"
    assert tuple(descriptor["facts"]) == closure_descriptor.FACT_NAMES
    assert descriptor["display"]["aggregate"]["label"] == label
    assert closure_descriptor.interpret_descriptor_payload(descriptor)["label"] == label
    assert "aggregate" not in clean["display"]

    picker = {"state": derive._state(row), "age_secs": 1}
    assert derive.bucket([picker]) == ([], [picker], [])
    assert parent.resources == [_edge("child")]


@pytest.mark.parametrize("where", ["parent", "descendant"])
@pytest.mark.parametrize("source", ["claim", "record"])
def test_downstream_open_pr_is_evidence_not_a_status(
    publish: _Publish, where: str, source: str,
) -> None:
    claims = [_pr_claim()] if source == "claim" else []
    prs = [tracking.PRRecord(state="open", branch="worktree/live", number=17)] if source == "record" else []
    if where == "parent":
        root = _record("root", claims=claims, prs=prs)
    else:
        root = _record("root", claims=[_edge("child")])
        publish(_record("child", claims=claims, prs=prs))
    result = downstream.project(root, root.git_state)
    if where == "parent" and source == "record":
        assert result is None
        return
    assert result is not None
    assert result["open_pr"] and result["confirmed"] and result["label"] is None
    info = git_ops.WorktreeStateInfo(git_ops.WorktreeState.COMPLETED, fetch_requested=True)
    row = cli._worktree_to_dict(root, state_info=info)
    assert row["closure"]["claims"] == {"held": 1}
    assert row["closure"]["downstream_obligations"]["open_pr"]
    assert derive._state(row) == "MERGED"


def test_cross_project_grandchild_resolves_without_mistaking_diamond_for_cycle(
    publish: _Publish,
) -> None:
    root = _record("root", claims=[_edge("first"), _edge("second")])
    grandchild = _edge("grandchild", project="another")
    publish(
        _record("first", claims=[grandchild]),
        _record("second", claims=[grandchild]),
        _record("grandchild", project="another", state="dirty"),
    )
    result = downstream.project(root, root.git_state)
    assert result is not None
    assert result["label"] == "DIRTY*" and result["confirmed"]


def test_known_work_display_still_marks_uncertainty_and_stays_local_for_unmerged_parent(
    publish: _Publish,
) -> None:
    root = _record("root", claims=[_edge("child"), _edge("unknown")])
    publish(_record("child", state="dirty"))
    merged = cli._worktree_to_dict(root, state_info=git_ops.WorktreeStateInfo(git_ops.WorktreeState.COMPLETED))
    local = cli._worktree_to_dict(root, state_info=git_ops.WorktreeStateInfo(git_ops.WorktreeState.WIP))
    assert merged["closure"]["display"]["aggregate"]["compact"].startswith("DIRTY* DS?")
    assert not merged["closure"]["downstream_obligations"]["confirmed"]
    assert derive._state(local) == "WIP"


@pytest.mark.parametrize("problem", [
    "remote", "missing", "malformed", "platform", "identity", "cycle",
    "unknown", "absent", "unqualified", "traversal", "drive", "cap",
])
def test_unresolved_edges_are_not_finished(
    publish: _Publish, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str,
) -> None:
    claim = _edge("child")
    child = _record("child")
    if problem == "remote":
        claim = _edge("child", machine="remote")
    elif problem == "cycle":
        child.resources = [_edge("root")]
    elif problem == "platform":
        child.platform = "other-platform"
    elif problem in ("unknown", "absent"):
        child.git_state = "unknown" if problem == "unknown" else None
    elif problem == "unqualified":
        claim.ref = "child"
    elif problem == "traversal":
        claim = _edge("child", project=".. ")
    elif problem == "drive":
        claim = _edge("child", project="Q:evil")
    elif problem == "cap":
        child.resources = [_edge("grandchild"), _edge("extra")]
        publish(_record("grandchild"), _record("extra", state="dirty"))
        monkeypatch.setattr(downstream, "_MAX_CLAIM_EDGES", 2)

    if problem not in ("missing", "malformed", "identity", "platform"):
        publish(child)
    elif problem in ("malformed", "identity"):
        records = tmp_path / "proj" / "worktrees"
        records.mkdir(parents=True)
        if problem == "malformed":
            (records / "child.yaml").write_text("bad: [not closed", encoding="utf-8")
        else:
            tracking.save_record(_record("different"), records / "child.yaml")

    if problem in ("remote", "unqualified", "traversal", "drive"):
        def unexpected(*args: object, **kwargs: object) -> None:
            pytest.fail("unresolvable reference must not reach the record loader")
        monkeypatch.setattr(tracking, "load_record_by_id", unexpected)

    root = _record("root", claims=[claim])
    observation = downstream.Observation([child]) if problem == "platform" else None
    result = downstream.project(root, root.git_state, observation=observation)
    assert result is not None
    assert result["unknown"] and not result["confirmed"]
    assert result["label"] == "MERGED*"


@pytest.mark.parametrize("state", ["at-rest", "released"])
def test_settled_edges_do_not_inspect_or_qualify_children(
    publish: _Publish, state: str,
) -> None:
    publish(_record("child", state="dirty"))
    root = _record("root", claims=[_edge("child", state=state), _pr_claim(state)])
    assert downstream.project(root, root.git_state) is None


@pytest.mark.parametrize(("fresh", "label"), [
    (git_ops.WorktreeState.DIRTY, "DIRTY*"),
    (git_ops.WorktreeState.WIP, "WIP*"), (git_ops.WorktreeState.UNKNOWN, "MERGED*"),
])
def test_list_classify_uses_batch_evidence_before_cached_state(
    monkeypatch: pytest.MonkeyPatch, fresh: git_ops.WorktreeState, label: str,
) -> None:
    records = [_record("root", claims=[_edge("child")]), _record("child")]
    args = argparse.Namespace(classify=True, tracking_status="all")
    enriched = list_cli._ListEnrichment(
        records, list_cli._list_selection_key(args), session_ctx=sessions.SessionContext(),
        state_map={
            "root": git_ops.WorktreeStateInfo(git_ops.WorktreeState.COMPLETED),
            "child": git_ops.WorktreeStateInfo(fresh, ahead=1 if fresh == git_ops.WorktreeState.DIRTY else 0),
        },
    )

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("the already classified child should not be read or reclassified")

    monkeypatch.setattr(tracking, "load_record_by_id", unexpected)
    monkeypatch.setattr(git_ops, "classify_worktree", unexpected)
    payload = list_cli._build_list_json_payload(args, records, stamp_session_state=False, enrichment=enriched)
    root = next(row for row in payload["worktrees"] if row["id"] == "root")
    assert root["state"] == "completed"
    assert derive._state(root) == label
    if fresh == git_ops.WorktreeState.DIRTY:
        obligations = root["closure"]["downstream_obligations"]
        assert obligations["dirty"] is True
        assert obligations["unmerged"] is True


@pytest.mark.parametrize(("child_state", "label"), [("dirty", "DIRTY*"), (None, "MERGED*")])
def test_inventory_segment_and_bundle_share_display_projection(
    publish: _Publish, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    child_state: str | None, label: str,
) -> None:
    root = _record("root", claims=[_edge("child")])
    publish(root, _record("child", state=child_state))
    info = git_ops.WorktreeStateInfo(git_ops.WorktreeState.COMPLETED)
    monkeypatch.setattr(status_bar_cli, "_segment_git_observation", lambda *a, **k: (root, root.branch, info))
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda *a, **k: sessions.SessionContext())
    monkeypatch.setattr(sessions, "verify_worktree_active", lambda *a, **k: sessions.LiveVerdict(active=False))
    monkeypatch.setattr(config, "load_config", lambda *a, **k: SimpleNamespace(default_repo=object()))
    monkeypatch.setattr(worktree_git_facts, "compute", lambda *a, **k: info)
    monkeypatch.setattr(disposition_history, "read", lambda *a, **k: [])

    inventory: dict[str, Any] = {"state": "completed"}
    list_inventory.attach_local_closure(inventory, root, allow_git_probe=False)
    segment = status_bar_cli._status_segment_json(str(tmp_path))
    rendered = status_bar_cli._render_status_segment(str(tmp_path), plain=True, no_title=True)
    bundle = worktree_status_compute.compute("proj", "root")

    assert segment is not None
    assert segment["state"] == bundle["facts"]["git_state"]["value"]["state"] == "completed"
    fact = bundle["facts"]["downstream_obligations"]
    assert fact["value"] == segment["closure"]["downstream_obligations"]
    assert fact["value"] == inventory["closure"]["downstream_obligations"]
    assert fact["confirmed"] is (child_state is not None)
    assert f"[{label} " in rendered
    assert derive._state(inventory) == label


def test_audit_compares_downstream_separately_and_accepts_old_bundles() -> None:
    def bundle(dirty: bool, confirmed: bool = True) -> dict[str, object]:
        return {"facts": {"downstream_obligations": {
            "confirmed": confirmed, "value": {"dirty": dirty},
        }}}

    assert worktree_status_audit._diff_git_state(bundle(False), bundle(True)) == []
    diffs = worktree_status_audit._diff_downstream(bundle(False), bundle(True))
    assert [entry.check for entry in diffs] == ["downstream_obligations_accuracy"]
    assert worktree_status_audit._diff_downstream({}, bundle(True)) == []
    assert worktree_status_audit._diff_downstream(bundle(False), bundle(True, confirmed=False)) == []


@pytest.mark.parametrize(
    "state",
    [git_ops.WorktreeState.COMPLETED, git_ops.WorktreeState.UNUSED, git_ops.WorktreeState.CONVO],
)
def test_completed_unused_and_convo_with_ahead_do_not_falsely_qualify_wip(
    publish: _Publish, state: git_ops.WorktreeState,
) -> None:
    root = _record("root", claims=[_edge("child")])
    child = _record("child", state=state.value)
    publish(root, child)
    live = downstream.Observation(
        [root, child], {"child": git_ops.WorktreeStateInfo(state, ahead=2)},
    )
    from_live = downstream.project(root, git_ops.WorktreeState.COMPLETED, observation=live)
    from_yaml = downstream.project(root, git_ops.WorktreeState.COMPLETED)
    assert from_live == from_yaml
    assert from_live is not None
    assert from_live["dirty"] is False
    assert from_live["unmerged"] is False
    assert from_live["label"] is None


def test_incremental_publish_refreshes_transitive_claim_ancestors_on_git_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import worktrees_producer as producer
    from agent_worktrees.worktrees_runtime import WorktreesRuntime

    project = "demo"
    track_dir = tmp_path / "projects" / project / "worktrees"
    track_dir.mkdir(parents=True)
    wt_root = tmp_path / "checkouts"
    wt_root.mkdir()
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    session_dir = tmp_path / "session-state"
    session_dir.mkdir()
    repo_cfg = SimpleNamespace(anchor=str(anchor), default_branch="main", remote="origin")
    fake_cfg = SimpleNamespace(default_repo=repo_cfg, repo_name=project, machine="m", platform="linux")
    monkeypatch.setattr(config, "project_name", lambda: project)
    monkeypatch.setattr(config, "project_dir", lambda name=None: tmp_path / "projects" / (name or project))
    monkeypatch.setattr(config, "tracking_dir", lambda name=None: tmp_path / "projects" / (name or project) / "worktrees")
    monkeypatch.setattr(config, "load_config", lambda *a, **kw: fake_cfg)
    monkeypatch.setattr(config, "detect_platform", lambda: "linux")
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: session_dir)
    monkeypatch.setattr(
        sessions, "mux_status_for_display",
        lambda ids: {wid: sessions.MuxInfo(exists=False, clients=0) for wid in ids},
    )

    def make_rec(wid: str, claims: list[tracking.ResourceClaim]) -> tracking.WorktreeRecord:
        wt_path = wt_root / wid
        wt_path.mkdir(parents=True, exist_ok=True)
        (wt_path / ".git").write_text("gitdir: /tmp/fake\n", encoding="utf-8")
        rec = tracking.WorktreeRecord(
            worktree_id=wid, branch=f"worktree/{wid}", worktree_path=str(wt_path),
            repo=project, machine="m", platform="linux", status="active",
            started_at="2026-12-10T00:00:00+00:00", last_resumed_at="",
            resume_count=0, completed_at=None, title=f"Title {wid}",
            creation_nonce=f"nonce-{wid}", resources=claims, git_state="completed",
        )
        yaml_path = track_dir / f"{wid}.yaml"
        tracking.save_record(rec, yaml_path)
        return tracking.load_record(yaml_path)

    child = make_rec("child", [])
    machine = child.execution_machine
    parent = make_rec("parent", [tracking.ResourceClaim(kind="worktree", ref=f"{machine}/demo/child", state="active")])
    grandparent = make_rec("gp", [tracking.ResourceClaim(kind="worktree", ref=f"{machine}/demo/parent", state="active")])
    assert grandparent.worktree_id == "gp" and parent.worktree_id == "parent"

    current_states: dict[str, git_ops.WorktreeStateInfo] = {
        "gp": git_ops.WorktreeStateInfo(git_ops.WorktreeState.COMPLETED),
        "parent": git_ops.WorktreeStateInfo(git_ops.WorktreeState.COMPLETED),
        "child": git_ops.WorktreeStateInfo(git_ops.WorktreeState.COMPLETED),
    }
    classified: list[str] = []

    def spy_classify(
        recs: list[tracking.WorktreeRecord], *a: Any, **kw: Any,
    ) -> dict[str, git_ops.WorktreeStateInfo]:
        classified.extend(r.worktree_id for r in recs)
        return {r.worktree_id: current_states[r.worktree_id] for r in recs}

    monkeypatch.setattr(cli, "_classify_records_live", spy_classify)
    runtime = WorktreesRuntime(tmp_path / "projection.db")
    runtime.activate()
    try:
        assert producer.publish_active_project(runtime, allow_incremental=False) == 3
        rows = {row["id"]: row for row in runtime.store.read(project, contract_version=2)["worktrees"]}
        assert derive._state(rows["parent"]) == "MERGED"
        assert derive._state(rows["gp"]) == "MERGED"

        # Step 1: only child becomes DIRTY; transitive ancestors update without reclassification.
        classified.clear()
        current_states["child"] = git_ops.WorktreeStateInfo(git_ops.WorktreeState.DIRTY, dirty=2)
        runtime.note_changed(child.worktree_path)
        assert runtime.take_changed_projects(lambda p: project if p == child.worktree_path else None) == {project}
        assert producer.publish_active_project(runtime, allow_incremental=True) == 3
        assert classified == ["child"]
        rows = {row["id"]: row for row in runtime.store.read(project, contract_version=2)["worktrees"]}
        assert derive._state(rows["parent"]) == "DIRTY*"
        assert derive._state(rows["gp"]) == "DIRTY*"
        assert rows["gp"]["state"] == "completed"

        # Step 2: only child becomes clean/COMPLETED again; ancestors clear back to MERGED.
        classified.clear()
        current_states["child"] = git_ops.WorktreeStateInfo(git_ops.WorktreeState.COMPLETED)
        runtime.note_changed(child.worktree_path)
        assert runtime.take_changed_projects(lambda p: project if p == child.worktree_path else None) == {project}
        assert producer.publish_active_project(runtime, allow_incremental=True) == 3
        assert classified == ["child"]
        rows = {row["id"]: row for row in runtime.store.read(project, contract_version=2)["worktrees"]}
        assert derive._state(rows["parent"]) == "MERGED"
        assert derive._state(rows["gp"]) == "MERGED"
    finally:
        runtime.shutdown()


def test_cache_only_picker_load_reuses_loaded_descendants_without_reloading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees.picker_support import data_local

    gp = _record("gp", claims=[_edge("parent")])
    parent = _record("parent", claims=[_edge("child")])
    child = _record("child", state="dirty")
    for rec in (gp, parent, child):
        checkout = tmp_path / rec.worktree_id
        checkout.mkdir()
        (checkout / ".git").write_text("gitdir: /tmp/fake\n", encoding="utf-8")
        rec.worktree_path = str(checkout)
    monkeypatch.setattr(config, "tracking_dir", lambda *a, **k: tmp_path)
    monkeypatch.setattr(config, "detect_platform", lambda: "linux")
    monkeypatch.setattr(config, "project_name", lambda: "proj")
    monkeypatch.setattr(tracking, "list_records", lambda *a, **k: [gp, parent, child])

    def unexpected_load(*args: object, **kwargs: object) -> None:
        pytest.fail("cache-only first paint should reuse already-loaded descendants")

    monkeypatch.setattr(tracking, "load_record_by_id", unexpected_load)
    rows = {
        str(row["selection_id"]).split("\x1f", 1)[1]: row
        for row in data_local.load("machine", "linux", classify=False)
    }
    assert rows["gp"]["state"] == "DIRTY*"
    assert rows["parent"]["state"] == "DIRTY*"
    assert rows["child"]["state"] == "DIRTY"
