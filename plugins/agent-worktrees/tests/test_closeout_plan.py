"""Tests for read-only bottom-up ``agent-worktrees closeout-plan`` (#16129)."""

from __future__ import annotations

import io
import json
import os
import time
import types
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from agent_worktrees import __main__ as m
from agent_worktrees import (
    closeout_plan_cli,
    config as cfg,
    session_lease,
    sessions,
    tracking,
    tracking_claims,
)


def _write_record(
    base: Path,
    project: str,
    wid: str,
    *,
    machine: str = "test-host",
    status: str = "active",
    resources: list[tracking_claims.ResourceClaim] | None = None,
    follow_up: bool = False,
    follow_ups: list[tracking_claims.FollowUpRecord] | None = None,
    prs: list[tracking.PRRecord] | None = None,
    pair_role: str | None = None,
    pair_ref: str | None = None,
    session_id: str | None = None,
) -> tracking.WorktreeRecord:
    tdir = base / project / "worktrees"
    tdir.mkdir(parents=True, exist_ok=True)
    wdir = base / "checkouts" / project / wid
    wdir.mkdir(parents=True, exist_ok=True)
    rec = tracking.WorktreeRecord(
        worktree_id=wid,
        branch=f"worktree/{wid}",
        worktree_path=str(wdir),
        repo=project,
        machine=machine,
        platform="wsl",
        started_at="2026-09-01T10:00:00",
        last_resumed_at="2026-09-01T10:00:00",
        resume_count=0,
        title=f"title-{wid}",
        status=status,  # type: ignore[arg-type]
        completed_at="2026-09-01T12:00:00" if status == "finalized" else None,
        sessions=(
            [tracking.SessionEntry(session_id=session_id, started_at="2026-09-01T10:00:00")]
            if session_id
            else []
        ),
        prs=list(prs or []),
        resources=list(resources or []),
        follow_up=follow_up,
        follow_ups=list(follow_ups or []),
        pair_id=f"pair-{wid}" if pair_role else None,
        pair_role=pair_role,
        pair_kind="worktree" if pair_role else None,
        pair_ref=pair_ref,
    )
    tracking.save_record(rec, tdir / f"{wid}.yaml")
    return rec


def test_closeout_plan_registered_and_parser_works() -> None:
    assert m.COMMAND_MAP["closeout-plan"] is closeout_plan_cli.cmd_closeout_plan
    assert m._WORKTREE_VERBS.get("closeout-plan") == "closeout-plan"
    parsed = m.build_parser().parse_args(["closeout-plan", "--worktree-id", "wt-1", "--json"])
    assert parsed.command == "closeout-plan"
    assert parsed.worktree_id == "wt-1"
    assert parsed.json is True


def test_closeout_plan_topological_bottom_up_order_across_child_companion_and_blockers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cfg, "project_dir", lambda project=None: tmp_path / (project or "harness"))
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path / "session-state")
    monkeypatch.setattr(
        closeout_plan_cli,
        "_classify_git_read_only",
        lambda rec, proj: ("dirty", 2) if rec.worktree_id == "child-dirty" else ("completed", 0),
    )

    # Create expired session state for child-finalized's active self-session claim.
    sess_file = tmp_path / "session-state" / "sess-dead" / "events.jsonl"
    sess_file.parent.mkdir(parents=True)
    sess_file.write_text("{}\n", encoding="utf-8")
    old = time.time() - (session_lease.ACTIVE_LEASE_TTL_S + 120)
    os.utime(sess_file, (old, old))

    # Child 1: dirty checkout in another repo + open PR
    _write_record(
        tmp_path,
        "lib-repo",
        "child-dirty",
        status="active",
        prs=[tracking.PRRecord(number=42, url="https://example.test/org/lib/pull/42", state="open")],
    )
    # Child 2: finalized with expired self-session claim (save first so receiving machine identity matches)
    c2 = _write_record(
        tmp_path,
        "lib-repo",
        "child-expired-sess",
        status="finalized",
        session_id="sess-dead",
    )
    c2_path = tmp_path / "lib-repo" / "worktrees" / "child-expired-sess.yaml"
    c2 = tracking.load_record(c2_path)
    c2.resources.append(
        tracking_claims.ResourceClaim(
            kind="session",
            ref=tracking_claims.format_claim_ref(c2.execution_machine, "lib-repo", "child-expired-sess", "sess-dead"),
            state="active",
        )
    )
    tracking.save_record(c2, c2_path)

    # Paired knowledge companion (not yet finalized)
    _write_record(
        tmp_path,
        "knowledge",
        "root-wt-k",
        status="active",
        pair_role="knowledge",
        pair_ref="test-host/harness/root-wt",
    )

    # Root harness worktree holding both children, companion, an at-rest claim, a task claim, and a legacy follow_up.
    _write_record(
        tmp_path,
        "harness",
        "root-wt",
        status="active",
        session_id="sess-root",
        follow_up=True,
        pair_role="harness",
        pair_ref="test-host/knowledge/root-wt-k",
        resources=[
            tracking_claims.ResourceClaim(kind="worktree", ref="test-host/lib-repo/child-dirty", state="active"),
            tracking_claims.ResourceClaim(kind="worktree", ref="test-host/lib-repo/child-expired-sess", state="active"),
            tracking_claims.ResourceClaim(kind="worktree", ref="test-host/knowledge/root-wt-k", state="active"),
            tracking_claims.ResourceClaim(kind="worktree", ref="test-host/lib-repo/done-child", state="at-rest"),
            tracking_claims.ResourceClaim(kind="task", ref="task-abc", state="active"),
            tracking_claims.ResourceClaim(kind="worktree", ref="other-host/lib-repo/remote-child", state="active"),
        ],
    )

    monkeypatch.setattr(
        cfg,
        "load_config",
        lambda *a, **k: types.SimpleNamespace(machine="test-host", repo_name="harness"),
    )
    monkeypatch.setattr(cfg, "active_project", lambda: "harness")

    rc = closeout_plan_cli.cmd_closeout_plan(
        m.build_parser().parse_args(["closeout-plan", "--worktree-id", "root-wt", "--json"])
    )
    assert rc == 0
    plan = json.loads(capfd.readouterr().out)
    assert plan["ready_to_finalize"] is False
    assert plan["unresolved_count"] == 1
    assert plan["unresolved"][0]["category"] == "cross-machine-child"

    steps = plan["steps"]
    # Verify bottom-up ordering: children before companion before root finalize before joint paired cleanup.
    idx_dirty = next(i for i, s in enumerate(steps) if s["worktree_id"] == "child-dirty" and s["category"] == "inspect-dirty-checkout")
    idx_expired = next(i for i, s in enumerate(steps) if s["worktree_id"] == "child-expired-sess" and s["category"] == "sweep-expired-session-claims")
    idx_comp_fin = next(i for i, s in enumerate(steps) if s["worktree_id"] == "root-wt-k" and s["category"] == "finalize-worktree")
    idx_root_at_rest = next(i for i, s in enumerate(steps) if s["worktree_id"] == "root-wt" and s["category"] == "reconcile-at-rest-claims")
    idx_root_legacy = next(i for i, s in enumerate(steps) if s["worktree_id"] == "root-wt" and s["category"] == "resolve-legacy-follow-up")
    idx_root_fin = next(i for i, s in enumerate(steps) if s["worktree_id"] == "root-wt" and s["category"] == "finalize-worktree")
    idx_joint = next(i for i, s in enumerate(steps) if s["worktree_id"] == "root-wt" and s["category"] == "joint-paired-cleanup")

    assert idx_dirty < idx_comp_fin < idx_root_at_rest < idx_root_fin < idx_joint
    assert idx_expired < idx_comp_fin
    assert idx_root_legacy < idx_root_fin
    # Companion must NOT get an independent cleanup step (removed jointly with harness).
    assert not any(s["worktree_id"] == "root-wt-k" and s["category"] == "cleanup-worktree" for s in steps)
    # Never recommend claim handoff or --force.
    for step in steps:
        cmd = step.get("command") or ""
        assert "--handoff-to" not in cmd
        assert "claims handoff" not in cmd
        assert "--force" not in cmd

    # Text rendering also succeeds cleanly.
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert closeout_plan_cli.cmd_closeout_plan(
            m.build_parser().parse_args(["closeout-plan", "--worktree-id", "root-wt"])
        ) == 0
    text = buf.getvalue()
    assert "Closeout plan for harness/root-wt" in text
    assert "cross-machine-child" in text
    assert "cleanup --worktree-id root-wt --paired --json" in text


def test_closeout_plan_handles_cycles_and_missing_records_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cfg, "project_dir", lambda project=None: tmp_path / (project or "p"))
    monkeypatch.setattr(closeout_plan_cli, "_classify_git_read_only", lambda rec, proj: ("completed", 0))
    _write_record(
        tmp_path, "p", "wt-a",
        resources=[
            tracking_claims.ResourceClaim(kind="worktree", ref="test-host/p/wt-b", state="active"),
            tracking_claims.ResourceClaim(kind="worktree", ref="test-host/p/wt-missing", state="active"),
        ],
    )
    _write_record(
        tmp_path, "p", "wt-b",
        resources=[
            tracking_claims.ResourceClaim(kind="worktree", ref="test-host/p/wt-a", state="active"),
        ],
    )
    plan = closeout_plan_cli.build_closeout_plan("wt-a", "p", machine="test-host")
    cats = {u["category"] for u in plan["unresolved"]}
    assert "cycle-detected" in cats
    assert "missing-or-unreadable-record" in cats
    assert plan["ready_to_finalize"] is False


def test_closeout_plan_covers_unsettled_finalized_child_unknown_git_active_session_anchor_pair_and_readonly_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cfg, "project_dir", lambda project=None: tmp_path / (project or "p"))

    # 1. Parent with active claim on an already-finalized child -> NOT ready_to_finalize,
    #    settlement step emitted BEFORE child cleanup and parent finalize, with --worktree-id on finalize.
    _write_record(tmp_path, "lib", "done-child", status="finalized")
    _write_record(
        tmp_path, "p", "parent-wt", status="active",
        resources=[
            tracking_claims.ResourceClaim(kind="worktree", ref="test-host/lib/done-child", state="active"),
        ],
    )
    monkeypatch.setattr(closeout_plan_cli, "_classify_git_read_only", lambda rec, proj: ("completed", 0))
    plan1 = closeout_plan_cli.build_closeout_plan("parent-wt", "p", machine="test-host")
    assert plan1["ready_to_finalize"] is False
    steps1 = plan1["steps"]
    idx_settle = next(i for i, s in enumerate(steps1) if s["category"] == "settle-finalized-child-claim")
    idx_child_clean = next(i for i, s in enumerate(steps1) if s["worktree_id"] == "done-child" and s["category"] == "cleanup-worktree")
    idx_parent_fin = next(i for i, s in enumerate(steps1) if s["worktree_id"] == "parent-wt" and s["category"] == "finalize-worktree")
    assert idx_settle < idx_child_clean < idx_parent_fin
    assert "--worktree-id parent-wt" in steps1[idx_parent_fin]["command"]

    # 2. Unknown Git state adds manual blocker and prevents ready_to_finalize.
    _write_record(tmp_path, "p", "wt-unknown", status="active")
    monkeypatch.setattr(closeout_plan_cli, "_classify_git_read_only", lambda rec, proj: ("unknown", 0))
    plan2 = closeout_plan_cli.build_closeout_plan("wt-unknown", "p", machine="test-host")
    assert plan2["ready_to_finalize"] is False
    assert any(b["code"] == "git-state-unknown" for b in plan2["nodes"][0]["blockers"])
    fin2 = next(s for s in plan2["steps"] if s["category"] == "finalize-worktree")
    assert fin2["safe_automatic"] is False

    # 3. Non-finalized node with live session claim: advisory for finalize (ready_to_finalize=True),
    #    but holds cleanup (cleanup step safe_automatic=False).
    _write_record(
        tmp_path, "p", "wt-live-sess", status="active", session_id="s-live",
        resources=[
            tracking_claims.ResourceClaim(kind="session", ref="test-host/p/wt-live-sess#s-live", state="active"),
        ],
    )
    monkeypatch.setattr(closeout_plan_cli, "_classify_git_read_only", lambda rec, proj: ("completed", 0))
    plan3 = closeout_plan_cli.build_closeout_plan("wt-live-sess", "p", machine="test-host")
    assert plan3["ready_to_finalize"] is True
    assert any(b["code"] == "active-session-claims" for b in plan3["nodes"][0]["blockers"])
    clean3 = next(s for s in plan3["steps"] if s["category"] == "cleanup-worktree")
    assert clean3["safe_automatic"] is False

    # 4. Anchor-kind pair (pair_kind == "anchor") does NOT invent a missing companion record
    #    and emits ordinary cleanup for the harness checkout.
    anchor_rec = _write_record(tmp_path, "p", "wt-anchor-pair", status="finalized")
    anchor_path = tmp_path / "p" / "worktrees" / "wt-anchor-pair.yaml"
    anchor_rec = tracking.load_record(anchor_path)
    anchor_rec.pair_id = "pair-anchor"
    anchor_rec.pair_role = "harness"
    anchor_rec.pair_kind = "anchor"
    anchor_rec.pair_ref = "test-host/knowledge/@anchor"
    tracking.save_record(anchor_rec, anchor_path)
    plan4 = closeout_plan_cli.build_closeout_plan("wt-anchor-pair", "p", machine="test-host")
    assert plan4["unresolved"] == []
    assert [s["category"] for s in plan4["steps"]] == ["cleanup-worktree"]

    # 5. Omitted --worktree-id uses read-only lookup and refuses unregistered CWD without adopting.
    monkeypatch.setattr(
        cfg, "load_config",
        lambda *a, **k: types.SimpleNamespace(machine="test-host", repo_name="p"),
    )
    monkeypatch.setattr(tracking, "find_worktree_id_by_cwd", lambda _cwd: None)
    rc_unreg = closeout_plan_cli.cmd_closeout_plan(
        m.build_parser().parse_args(["closeout-plan", "--json"])
    )
    assert rc_unreg == 1
    assert "not a tracked worktree" in json.loads(capfd.readouterr().out)["error"]


def test_closeout_plan_handles_missing_dehydrated_diamond_unresolved_pair_producer_and_knowledge_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import checkout_hydration_catalog

    monkeypatch.setattr(cfg, "project_dir", lambda project=None: tmp_path / (project or "p"))

    # 1. Missing non-finalized checkout and dehydrated checkout both produce manual blockers.
    _write_record(tmp_path, "p", "wt-missing-dir", status="active")
    monkeypatch.setattr(closeout_plan_cli, "_classify_git_read_only", lambda rec, proj: ("missing", 0))
    plan_miss = closeout_plan_cli.build_closeout_plan("wt-missing-dir", "p", machine="test-host")
    assert plan_miss["ready_to_finalize"] is False
    assert any(b["code"] == "missing-checkout" for b in plan_miss["nodes"][0]["blockers"])

    monkeypatch.setattr(checkout_hydration_catalog, "is_dehydrated", lambda rec: rec.worktree_id == "wt-missing-dir")
    plan_dehyd = closeout_plan_cli.build_closeout_plan("wt-missing-dir", "p", machine="test-host")
    assert plan_dehyd["ready_to_finalize"] is False
    assert any(b["code"] == "dehydrated-checkout" for b in plan_dehyd["nodes"][0]["blockers"])
    monkeypatch.setattr(checkout_hydration_catalog, "is_dehydrated", lambda _rec: False)

    # 2. Diamond DAG: root -> A and B, both claiming dirty C; B must NOT get safe_automatic finalize.
    _write_record(tmp_path, "p", "shared-c", status="active")
    _write_record(tmp_path, "p", "mid-a", status="active", resources=[
        tracking_claims.ResourceClaim(kind="worktree", ref="test-host/p/shared-c", state="active"),
    ])
    _write_record(tmp_path, "p", "mid-b", status="active", resources=[
        tracking_claims.ResourceClaim(kind="worktree", ref="test-host/p/shared-c", state="active"),
    ])
    _write_record(tmp_path, "p", "top-root", status="active", resources=[
        tracking_claims.ResourceClaim(kind="worktree", ref="test-host/p/mid-a", state="active"),
        tracking_claims.ResourceClaim(kind="worktree", ref="test-host/p/mid-b", state="active"),
    ])
    monkeypatch.setattr(
        closeout_plan_cli,
        "_classify_git_read_only",
        lambda rec, proj: ("dirty", 1) if rec.worktree_id == "shared-c" else ("completed", 0),
    )
    plan_diamond = closeout_plan_cli.build_closeout_plan("top-root", "p", machine="test-host")
    fin_b = next(s for s in plan_diamond["steps"] if s["worktree_id"] == "mid-b" and s["category"] == "finalize-worktree")
    assert fin_b["safe_automatic"] is False

    # 3. Unresolved cross-machine pair_ref is surfaced even when companion claim is absent.
    _write_record(
        tmp_path, "p", "wt-bad-pair", status="active",
        pair_role="harness", pair_ref="remote-host/knowledge/wt-bad-pair-k",
    )
    plan_bad_pair = closeout_plan_cli.build_closeout_plan("wt-bad-pair", "p", machine="test-host")
    assert any(u["category"] == "unresolved-pair-ref" for u in plan_bad_pair["unresolved"])
    assert plan_bad_pair["ready_to_finalize"] is False

    # 4. Protected producer claim on finalized child does NOT suggest `claims sweep --apply`.
    import yaml

    _write_record(tmp_path, "p", "prod-child", status="finalized")
    _write_record(tmp_path, "p", "prod-parent", status="active")
    prod_path = tmp_path / "p" / "worktrees" / "prod-parent.yaml"
    raw_doc = yaml.safe_load(prod_path.read_text(encoding="utf-8"))
    raw_doc["resources"] = [{
        "kind": "worktree",
        "ref": "test-host/p/prod-child",
        "state": "active",
        "producer": {
            "version": 1,
            "kind": "owned-worktree",
            "lifetime": "owned-worktree",
            "phase": "active",
            "token": "tok-123",
        },
    }]
    prod_path.write_text(yaml.safe_dump(raw_doc, sort_keys=False), encoding="utf-8")
    plan_prod = closeout_plan_cli.build_closeout_plan("prod-parent", "p", machine="test-host")
    assert plan_prod["ready_to_finalize"] is False
    prod_step = next(s for s in plan_prod["steps"] if s["category"] == "reconcile-producer-child-claim")
    assert prod_step["safe_automatic"] is False
    assert "claims sweep" not in (prod_step["command"] or "")

    # 5. Knowledge-role paired root emits harness-targeted joint cleanup step instead of empty plan.
    _write_record(tmp_path, "harness", "pair-h", status="finalized", pair_role="harness", pair_ref="test-host/knowledge/pair-h-k")
    _write_record(tmp_path, "knowledge", "pair-h-k", status="finalized", pair_role="knowledge", pair_ref="test-host/harness/pair-h")
    plan_k = closeout_plan_cli.build_closeout_plan("pair-h-k", "knowledge", machine="test-host")
    assert any(
        s["category"] == "joint-paired-cleanup"
        and "--project harness cleanup --worktree-id pair-h --paired --json" in (s["command"] or "")
        for s in plan_k["steps"]
    )
