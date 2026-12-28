"""Tests for session-bound vs bare ownership stitching and creation hardening."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import (
    config as cfg,
    doctor_cli_parser,
    doctor_dispatch,
    execution_spaces,
    ownership_doctor,
    ownership_stitcher as stitcher,
    session_cwd_guard,
    tracking,
    tracking_controller_relations as ctrl,
    worktree_identity,
)


def _write_record(
    tracking_dir: Path,
    *,
    worktree_id: str,
    repo: str,
    worktree_path: Path,
    machine: str = "host-a",
    status: str = "active",
    owner_ref: str | None = None,
    parent_session: str | None = None,
    pair_id: str | None = None,
    pair_role: str | None = None,
    pair_ref: str | None = None,
    pair_kind: str | None = None,
    creation_nonce: str = "nonce-0001",
    sessions_list: list[tracking.SessionEntry] | None = None,
    controllers: list[tracking.ControllerRelation] | None = None,
    head_session: str | None = None,
) -> tracking.WorktreeRecord:
    worktree_path.mkdir(parents=True, exist_ok=True)
    tracking_dir.mkdir(parents=True, exist_ok=True)
    yaml_path = tracking_dir / f"{worktree_id}.yaml"
    rec = tracking.WorktreeRecord(
        worktree_id=worktree_id,
        branch=f"worktree/{worktree_id}",
        worktree_path=str(worktree_path),
        repo=repo,
        machine=machine,
        platform="linux",
        started_at="2026-12-01T00:00:00",
        last_resumed_at="2026-12-01T00:00:00",
        resume_count=0,
        title=None,
        completed_at=None,
        status=status,  # type: ignore[arg-type]
        owner_ref=owner_ref,
        parent_session=parent_session,
        pair_id=pair_id,
        pair_role=pair_role,
        pair_ref=pair_ref,
        pair_kind=pair_kind,
        creation_nonce=creation_nonce,
        sessions=list(sessions_list or []),
        controllers=list(controllers or []),
        controller_revision=max((c.relation_revision for c in (controllers or ())), default=0),
    )
    if head_session:
        rec.head_revision = 1
        rec.head_transitions = [
            tracking.HeadTransition(
                revision=1,
                session_id=head_session,
                reason="initial",
                at="2026-12-01T00:00:00",
            )
        ]
    tracking.save_record(rec, yaml_path)
    return tracking.load_record(yaml_path)


def _write_session_state(
    state_dir: Path,
    session_id: str,
    *,
    cwd: Path | None = None,
    branch: str | None = None,
    binding: dict[str, Any] | None = None,
    events: dict[str, list[dict[str, Any]]] | None = None,
) -> Path:
    sdir = state_dir / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    if cwd is not None:
        lines = [f"id: {session_id}", f"cwd: {cwd}"]
        if branch:
            lines.append(f"branch: {branch}")
        (sdir / "workspace.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if binding is not None:
        payload = {"sessionId": session_id, **binding}
        (sdir / "worktree-binding.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )
    for fname, items in (events or {}).items():
        (sdir / fname).write_text(
            "\n".join(json.dumps(item) for item in items) + "\n",
            encoding="utf-8",
        )
    return sdir


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    home = tmp_path / "home"
    home.mkdir()
    state_dir = home / ".copilot" / "session-state"
    state_dir.mkdir(parents=True)
    wt_root = tmp_path / "worktrees"
    anchor_root = tmp_path / "anchors"
    wt_root.mkdir()
    anchor_root.mkdir()

    def _project_dir(name: str) -> Path:
        return home / f".{name}"

    monkeypatch.setattr(cfg, "project_dir", _project_dir)
    monkeypatch.setattr(
        execution_spaces,
        "require_project_record_mutation",
        lambda _rec: None,
    )
    return {
        "home": home,
        "state_dir": state_dir,
        "wt_root": wt_root,
        "anchor_root": anchor_root,
    }


def _snapshot_for(
    records: list[tracking.WorktreeRecord],
    anchors: list[tuple[str, Path]] | None = None,
) -> session_cwd_guard.OwnershipSnapshot:
    wts = []
    for rec in records:
        norm = session_cwd_guard._normalize_path(rec.worktree_path)
        wts.append((len(norm), norm, rec.repo, rec.worktree_id, rec.worktree_path))
    wts.sort(key=lambda item: item[0], reverse=True)
    anc = []
    for repo_name, path in (anchors or []):
        path.mkdir(parents=True, exist_ok=True)
        norm = session_cwd_guard._normalize_path(str(path))
        anc.append((len(norm), norm, repo_name, str(path)))
    anc.sort(key=lambda item: item[0], reverse=True)
    return session_cwd_guard.OwnershipSnapshot(tuple(wts), tuple(anc), {})


def test_classify_session_bound_vs_bare(isolated_env: dict[str, Path]) -> None:
    tdir = isolated_env["home"] / ".app" / "worktrees"
    bound = _write_record(
        tdir,
        worktree_id="wt-bound",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-bound",
        sessions_list=[tracking.SessionEntry(session_id="sess-1", started_at="2026-12-01T00:00:00")],
        head_session="sess-1",
    )
    bare = _write_record(
        tdir,
        worktree_id="wt-bare",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-bare",
    )
    assert stitcher.classify_worktree_ownership(bound) == "session-bound"
    assert stitcher.classify_worktree_ownership(bare) == "bare"


def test_paired_knowledge_reciprocal_stitch_and_non_reciprocal_refusal(
    isolated_env: dict[str, Path],
) -> None:
    harness_tdir = isolated_env["home"] / ".harness" / "worktrees"
    know_tdir = isolated_env["home"] / ".knowledge" / "worktrees"

    harness = _write_record(
        harness_tdir,
        worktree_id="wt-pair-1",
        repo="harness",
        worktree_path=isolated_env["wt_root"] / "wt-pair-1",
        pair_id="pair-1",
        pair_role="harness",
        pair_ref="host-a/knowledge/wt-pair-1-k",
        pair_kind="worktree",
        sessions_list=[tracking.SessionEntry(session_id="sess-h1", started_at="2026-12-01T00:00:00")],
        head_session="sess-h1",
    )
    companion = _write_record(
        know_tdir,
        worktree_id="wt-pair-1-k",
        repo="knowledge",
        worktree_path=isolated_env["wt_root"] / "wt-pair-1-k",
        pair_id="pair-1",
        pair_role="knowledge",
        pair_ref="host-a/harness/wt-pair-1",
        pair_kind="worktree",
    )
    non_recip = _write_record(
        know_tdir,
        worktree_id="wt-orphan-k",
        repo="knowledge",
        worktree_path=isolated_env["wt_root"] / "wt-orphan-k",
        pair_id="pair-2",
        pair_role="knowledge",
        pair_ref="host-a/harness/wt-pair-1",
        pair_kind="worktree",
    )

    records = [harness, companion, non_recip]
    snap = _snapshot_for(records)
    findings, summary, _stats = stitcher.audit_ownership(
        records,
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=snap,
    )
    assert summary["session_bound"] == 1
    assert summary["bare_total"] == 2
    assert summary["bare_missing_owner"] == 2

    by_wt = {f.worktree_id: f for f in findings}
    assert by_wt["wt-pair-1-k"].kind == "paired-missing-owner"
    assert by_wt["wt-pair-1-k"].repairable is True
    assert by_wt["wt-orphan-k"].kind == "unresolved-bare"
    assert by_wt["wt-orphan-k"].repairable is False

    report = ownership_doctor.run_stitch_ownership(
        records=records,
        apply=True,
        session_state_dir=isolated_env["state_dir"],
    )
    assert report["applied_count"] == 1
    reloaded = tracking.load_record(know_tdir / "wt-pair-1-k.yaml")
    assert reloaded.owner_ref is not None
    assert reloaded.owner_ref.endswith("/harness/wt-pair-1")
    assert any(c.source == "owner-ref" and c.state == "active" for c in reloaded.controllers)
    assert tracking.load_record(know_tdir / "wt-orphan-k.yaml").owner_ref is None
    audit_dir = know_tdir / "wt-pair-1-k" / "ownership-stitch-audit"
    assert (audit_dir / "audit.jsonl").is_file()


def test_parent_session_stitches_worktree_owner_and_reports_anchor_only(
    isolated_env: dict[str, Path],
) -> None:
    tdir = isolated_env["home"] / ".app" / "worktrees"
    owner_wt = _write_record(
        tdir,
        worktree_id="wt-owner",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-owner",
        sessions_list=[tracking.SessionEntry(session_id="sess-owner", started_at="2026-12-01T00:00:00")],
        head_session="sess-owner",
    )
    child_wt = _write_record(
        tdir,
        worktree_id="wt-child",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-child",
        parent_session="sess-owner",
        controllers=[
            tracking.ControllerRelation(
                kind="session",
                source="parent-session",
                controller_ref=None,
                controller_session_id="sess-owner",
                state="active",
                relation_revision=1,
                created_at="2026-12-01T00:00:00",
            )
        ],
    )
    anchor_child = _write_record(
        tdir,
        worktree_id="wt-from-anchor",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-from-anchor",
        parent_session="sess-anchor",
    )
    anchor_path = isolated_env["anchor_root"] / "app"
    _write_session_state(
        isolated_env["state_dir"],
        "sess-owner",
        cwd=isolated_env["wt_root"] / "wt-owner",
        binding={"worktreeId": "wt-owner", "project": "app", "worktreeDir": str(isolated_env["wt_root"] / "wt-owner")},
    )
    _write_session_state(
        isolated_env["state_dir"],
        "sess-anchor",
        cwd=anchor_path,
        branch="main",
    )

    records = [owner_wt, child_wt, anchor_child]
    snap = _snapshot_for(records, anchors=[("app", anchor_path)])
    findings, _summary, _stats = stitcher.audit_ownership(
        records,
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=snap,
    )
    by_wt = {f.worktree_id: f for f in findings}
    assert by_wt["wt-child"].kind == "parent-session-missing-owner"
    assert by_wt["wt-child"].repairable is True
    assert by_wt["wt-from-anchor"].kind == "anchor-hosted-parent-session"
    assert by_wt["wt-from-anchor"].repairable is False

    report = ownership_doctor.run_stitch_ownership(
        records=records,
        apply=True,
        session_state_dir=isolated_env["state_dir"],
    )
    assert report["applied_count"] == 1
    reloaded = tracking.load_record(tdir / "wt-child.yaml")
    assert reloaded.owner_ref is not None
    assert reloaded.owner_ref.endswith("/app/wt-owner#sess-owner")
    active_parent = [c for c in reloaded.controllers if c.source == "parent-session" and c.state == "active"]
    active_owner = [c for c in reloaded.controllers if c.source == "owner-ref" and c.state == "active"]
    assert active_parent == []
    assert len(active_owner) == 1
    assert active_owner[0].controller_ref is not None
    assert active_owner[0].controller_ref.endswith("/app/wt-owner#sess-owner")
    assert tracking.load_record(tdir / "wt-from-anchor.yaml").owner_ref is None


def test_self_referential_parent_session_ended_and_not_rederived(
    isolated_env: dict[str, Path],
) -> None:
    tdir = isolated_env["home"] / ".app" / "worktrees"
    self_ref = _write_record(
        tdir,
        worktree_id="wt-self",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-self",
        parent_session="sess-self",
        sessions_list=[tracking.SessionEntry(session_id="sess-self", started_at="2026-12-01T00:00:00")],
        head_session="sess-self",
        controllers=[
            tracking.ControllerRelation(
                kind="session",
                source="parent-session",
                controller_ref=None,
                controller_session_id="sess-self",
                state="active",
                relation_revision=1,
                created_at="2026-12-01T00:00:00",
            )
        ],
    )
    report = ownership_doctor.run_stitch_ownership(
        records=[self_ref],
        apply=True,
        session_state_dir=isolated_env["state_dir"],
    )
    assert report["applied_count"] == 1
    reloaded = tracking.load_record(tdir / "wt-self.yaml")
    assert len(reloaded.controllers) == 1
    assert reloaded.controllers[0].state == "ended"

    # Legacy controller derivation must also ignore self-referential parent_session
    legacy_rec = _write_record(
        tdir,
        worktree_id="wt-legacy-self",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-legacy-self",
        parent_session="sess-own",
        sessions_list=[tracking.SessionEntry(session_id="sess-own", started_at="2026-12-01T00:00:00")],
    )
    assert ctrl.derive_legacy_controller_relations(legacy_rec) == []


def test_rotated_events_corroborated_creation_vs_audit_optout_truncated_ambiguous(
    isolated_env: dict[str, Path],
) -> None:
    tdir = isolated_env["home"] / ".app" / "worktrees"
    owner_a = _write_record(
        tdir,
        worktree_id="wt-owner-a",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-owner-a",
        sessions_list=[tracking.SessionEntry(session_id="sess-a", started_at="2026-12-01T00:00:00")],
        head_session="sess-a",
    )
    owner_b = _write_record(
        tdir,
        worktree_id="wt-owner-b",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-owner-b",
        sessions_list=[tracking.SessionEntry(session_id="sess-b", started_at="2026-12-01T00:00:00")],
        head_session="sess-b",
    )
    bare_good = _write_record(
        tdir,
        worktree_id="wt-good-bare",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-good-bare",
        creation_nonce="nonce-good-7777",
    )
    bare_audit_only = _write_record(
        tdir,
        worktree_id="wt-audit-only",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-audit-only",
        creation_nonce="nonce-audit-8888",
    )
    bare_opt_out = _write_record(
        tdir,
        worktree_id="wt-opt-out",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-opt-out",
        creation_nonce="nonce-opt-9999",
    )
    bare_ambiguous = _write_record(
        tdir,
        worktree_id="wt-ambiguous",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-ambiguous",
        creation_nonce="nonce-amb-4444",
    )

    _write_session_state(
        isolated_env["state_dir"],
        "sess-a",
        cwd=isolated_env["wt_root"] / "wt-owner-a",
        binding={"worktreeId": "wt-owner-a", "project": "app"},
        events={
            "events.1.jsonl": [
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": "call-1",
                        "toolName": "powershell",
                        "arguments": {"command": "agent-worktrees -p app create --json"},
                    },
                },
                {
                    "type": "tool.execution_complete",
                    "data": {
                        "toolCallId": "call-1",
                        "success": True,
                        "result": {"content": '{"id":"wt-good-bare","creation_nonce":"nonce-good-7777"}'},
                    },
                },
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": "call-2",
                        "toolName": "powershell",
                        "arguments": {"command": "agent-worktrees -p app create --no-owner --json"},
                    },
                },
                {
                    "type": "tool.execution_complete",
                    "data": {
                        "toolCallId": "call-2",
                        "success": True,
                        "result": {"content": '{"id":"wt-opt-out","creation_nonce":"nonce-opt-9999"}'},
                    },
                },
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": "call-3",
                        "toolName": "powershell",
                        "arguments": {"command": "agent-worktrees -p app create --json"},
                    },
                },
                {
                    "type": "tool.execution_complete",
                    "data": {
                        "toolCallId": "call-3",
                        "success": True,
                        "result": {"content": '{"id":"wt-ambiguous","creation_nonce":"nonce-amb-4444"}'},
                    },
                },
            ],
            "events.jsonl": [
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": "call-audit",
                        "toolName": "view",
                        "arguments": {"path": str(isolated_env["wt_root"] / "wt-audit-only" / "README.md")},
                    },
                },
            ],
        },
    )
    _write_session_state(
        isolated_env["state_dir"],
        "sess-b",
        cwd=isolated_env["wt_root"] / "wt-owner-b",
        binding={"worktreeId": "wt-owner-b", "project": "app"},
        events={
            "events.jsonl": [
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": "call-b1",
                        "toolName": "powershell",
                        "arguments": {"command": "agent-worktrees -p app create --json"},
                    },
                },
                {
                    "type": "tool.execution_complete",
                    "data": {
                        "toolCallId": "call-b1",
                        "success": True,
                        "result": {"content": '{"id":"wt-ambiguous","creation_nonce":"nonce-amb-4444"}'},
                    },
                },
            ]
        },
    )

    records = [owner_a, owner_b, bare_good, bare_audit_only, bare_opt_out, bare_ambiguous]
    snap = _snapshot_for(records)
    findings, _summary, stats = stitcher.audit_ownership(
        records,
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=snap,
    )
    assert stats.complete is True
    by_wt = {f.worktree_id: f for f in findings}
    assert by_wt["wt-good-bare"].kind == "transcript-corroborated-owner"
    assert by_wt["wt-good-bare"].repairable is True
    assert by_wt["wt-good-bare"].evidence[0].file == "events.1.jsonl"
    assert by_wt["wt-audit-only"].kind == "transcript-candidate-only"
    assert by_wt["wt-audit-only"].repairable is False
    assert by_wt["wt-opt-out"].kind == "transcript-candidate-only"
    assert by_wt["wt-opt-out"].repairable is False
    assert by_wt["wt-ambiguous"].kind == "ambiguous-owner"
    assert by_wt["wt-ambiguous"].repairable is False

    # Truncated scan (max_sessions=1) MUST refuse auto-fix even for wt-good-bare!
    trunc_findings, _s2, trunc_stats = stitcher.audit_ownership(
        records,
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=snap,
        max_sessions=1,
    )
    assert trunc_stats.complete is False
    trunc_by_wt = {f.worktree_id: f for f in trunc_findings}
    assert trunc_by_wt["wt-good-bare"].repairable is False
    assert trunc_by_wt["wt-good-bare"].scan_complete is False

    # Full scan --fix applies ONLY wt-good-bare and leaves the others untouched
    report = ownership_doctor.run_stitch_ownership(
        records=records,
        apply=True,
        session_state_dir=isolated_env["state_dir"],
    )
    assert report["applied_count"] == 1
    assert tracking.load_record(tdir / "wt-good-bare.yaml").owner_ref is not None
    assert tracking.load_record(tdir / "wt-audit-only.yaml").owner_ref is None
    assert tracking.load_record(tdir / "wt-opt-out.yaml").owner_ref is None
    assert tracking.load_record(tdir / "wt-ambiguous.yaml").owner_ref is None


def test_duplicate_occupied_head_disambiguated_and_reconciled(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tdir = isolated_env["home"] / ".app" / "worktrees"
    wt_real = _write_record(
        tdir,
        worktree_id="wt-real",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-real",
        sessions_list=[tracking.SessionEntry(session_id="sess-dup", started_at="2026-12-01T00:00:00")],
        head_session="sess-dup",
    )
    wt_foreign = _write_record(
        tdir,
        worktree_id="wt-foreign",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-foreign",
        sessions_list=[tracking.SessionEntry(session_id="sess-dup", started_at="2026-12-01T00:00:00")],
        head_session="sess-dup",
    )
    _write_session_state(
        isolated_env["state_dir"],
        "sess-dup",
        cwd=isolated_env["wt_root"] / "wt-real",
        branch="worktree/wt-real",
    )
    records = [wt_real, wt_foreign]
    snap = _snapshot_for(records)
    monkeypatch.setattr(session_cwd_guard, "build_ownership_snapshot", lambda *_a, **_kw: snap)

    findings, summary, _stats = stitcher.audit_ownership(
        records,
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=snap,
    )
    assert summary["duplicate_heads"] == 1
    dup_findings = [f for f in findings if f.kind == "duplicate-occupied-head"]
    assert len(dup_findings) == 1
    assert dup_findings[0].worktree_id == "wt-foreign"
    assert dup_findings[0].winning_worktree_id == "wt-real"
    assert dup_findings[0].repairable is True

    report = ownership_doctor.run_stitch_ownership(
        records=records,
        apply=True,
        session_state_dir=isolated_env["state_dir"],
    )
    assert report["applied_count"] == 1
    assert tracking.load_record(tdir / "wt-foreign.yaml").resolved_head_session is None
    assert tracking.load_record(tdir / "wt-real.yaml").resolved_head_session == "sess-dup"


def test_duplicate_head_without_workspace_evidence_fails_closed(
    isolated_env: dict[str, Path],
) -> None:
    tdir = isolated_env["home"] / ".app" / "worktrees"
    wt_1 = _write_record(
        tdir,
        worktree_id="wt-1",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-1",
        sessions_list=[tracking.SessionEntry(session_id="sess-ghost", started_at="2026-12-01T00:00:00")],
        head_session="sess-ghost",
    )
    wt_2 = _write_record(
        tdir,
        worktree_id="wt-2",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-2",
        sessions_list=[tracking.SessionEntry(session_id="sess-ghost", started_at="2026-12-01T00:00:00")],
        head_session="sess-ghost",
    )
    records = [wt_1, wt_2]
    snap = _snapshot_for(records)
    findings, _summary, _stats = stitcher.audit_ownership(
        records,
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=snap,
    )
    dup = [f for f in findings if f.kind == "duplicate-occupied-head"]
    assert len(dup) == 2
    assert all(not f.repairable for f in dup)


def test_resolve_session_owner_ref_fallback_and_checkout_boundary(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tdir = isolated_env["home"] / ".app" / "worktrees"
    owner_wt = _write_record(
        tdir,
        worktree_id="wt-calling",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-calling",
        sessions_list=[tracking.SessionEntry(session_id="sess-call", started_at="2026-12-01T00:00:00")],
        head_session="sess-call",
    )
    other_wt = _write_record(
        tdir,
        worktree_id="wt-other",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-other",
    )
    anchor_dir = isolated_env["anchor_root"] / "app"
    _write_session_state(
        isolated_env["state_dir"],
        "sess-call",
        cwd=isolated_env["wt_root"] / "wt-calling",
        binding={"worktreeId": "wt-calling", "project": "app"},
    )
    from types import SimpleNamespace

    snap = _snapshot_for([owner_wt, other_wt], anchors=[("app", anchor_dir)])
    monkeypatch.setattr(session_cwd_guard, "build_ownership_snapshot", lambda *_a, **_kw: snap)
    monkeypatch.setattr(cfg, "load_config", lambda project=None: SimpleNamespace(machine="host-a", repo_name=project or "app"))
    monkeypatch.setattr(worktree_identity, "reference_machine", lambda *_a, **_kw: "host-a")

    # Neutral CWD outside any worktree/anchor falls back to COPILOT_AGENT_SESSION_ID owner
    neutral = isolated_env["home"]
    ref = stitcher.resolve_session_owner_ref(
        "sess-call",
        invocation_cwd=neutral,
        session_state_dir=isolated_env["state_dir"],
    )
    assert ref == "host-a/app/wt-calling#sess-call"

    # CWD inside a positively identified anchor or distinct worktree must NOT be overridden
    assert stitcher.resolve_session_owner_ref(
        "sess-call",
        invocation_cwd=anchor_dir,
        session_state_dir=isolated_env["state_dir"],
    ) is None
    assert stitcher.resolve_session_owner_ref(
        "sess-call",
        invocation_cwd=isolated_env["wt_root"] / "wt-other",
        session_state_dir=isolated_env["state_dir"],
    ) is None


def test_doctor_cli_parser_and_dispatch_conflict_rejection(capfd: pytest.CaptureFixture[str]) -> None:
    root = argparse.ArgumentParser()
    sub = root.add_subparsers(dest="cmd")
    doctor_cli_parser.add_parser(sub)
    parsed = root.parse_args([
        "doctor", "--stitch-ownership", "--worktree-id", "wt-1", "--gc-sessions", "--json",
    ])
    rc = doctor_dispatch.dispatch_targeted(parsed)
    assert rc == 1
    out = json.loads(capfd.readouterr().out)
    assert out["ok"] is False
    assert "gc-sessions" in out["error"]

    # Ownership-only selectors without --stitch-ownership must be rejected before routing
    bare_wt = root.parse_args(["doctor", "--worktree-id", "wt-1", "--fix", "--json"])
    assert doctor_dispatch.dispatch_targeted(bare_wt) == 1
    assert "require --stitch-ownership" in json.loads(capfd.readouterr().out)["error"]

    # Conflicting agenda / foreign-session selectors with --stitch-ownership must be rejected
    agenda_conflict = root.parse_args(["doctor", "--stitch-ownership", "--agenda", "wt-1", "--json"])
    assert doctor_dispatch.dispatch_targeted(agenda_conflict) == 1
    assert "agenda" in json.loads(capfd.readouterr().out)["error"]

    sess_conflict = root.parse_args(["doctor", "--stitch-ownership", "--session-id", "s1", "--json"])
    assert doctor_dispatch.dispatch_targeted(sess_conflict) == 1
    assert "session-id" in json.loads(capfd.readouterr().out)["error"]


def test_review_hardening_optout_malformed_jsonl_binding_mismatch_and_anchor_conflict(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tdir = isolated_env["home"] / ".app" / "worktrees"
    owner_a = _write_record(
        tdir,
        worktree_id="wt-ra",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-ra",
        sessions_list=[tracking.SessionEntry(session_id="sess-ra", started_at="2026-12-01T00:00:00")],
        head_session="sess-ra",
    )
    owner_b = _write_record(
        tdir,
        worktree_id="wt-rb",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-rb",
        sessions_list=[tracking.SessionEntry(session_id="sess-rb", started_at="2026-12-01T00:00:00")],
        head_session="sess-rb",
    )
    bare_opt_conflict = _write_record(
        tdir,
        worktree_id="wt-opt-conflict",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-opt-conflict",
        creation_nonce="nonce-opt-c",
    )
    bare_anchor_conflict = _write_record(
        tdir,
        worktree_id="wt-anc-conflict",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-anc-conflict",
        parent_session="sess-conflict",
    )
    anchor_dir = isolated_env["anchor_root"] / "app"

    # Session A has corroborated create, Session B has explicit --no-owner opt-out: opt-out MUST win (report-only)
    _write_session_state(
        isolated_env["state_dir"],
        "sess-ra",
        cwd=isolated_env["wt_root"] / "wt-ra",
        binding={"worktreeId": "wt-ra", "project": "app"},
        events={
            "events.jsonl": [
                {
                    "type": "tool.execution_start",
                    "data": {"toolCallId": "c1", "toolName": "powershell", "arguments": {"command": "agent-worktrees -p app create --json"}},
                },
                {
                    "type": "tool.execution_complete",
                    "data": {"toolCallId": "c1", "success": True, "result": {"content": '{"id":"wt-opt-conflict","creation_nonce":"nonce-opt-c"}'}},
                },
            ]
        },
    )
    _write_session_state(
        isolated_env["state_dir"],
        "sess-rb",
        cwd=isolated_env["wt_root"] / "wt-rb",
        binding={"worktreeId": "wt-rb", "project": "app"},
        events={
            "events.jsonl": [
                {
                    "type": "tool.execution_start",
                    "data": {"toolCallId": "c2", "toolName": "powershell", "arguments": {"command": "agent-worktrees -p app create --no-owner --json"}},
                },
                {
                    "type": "tool.execution_complete",
                    "data": {"toolCallId": "c2", "success": True, "result": {"content": '{"id":"wt-opt-conflict","creation_nonce":"nonce-opt-c"}'}},
                },
            ]
        },
    )
    # Anchor workspace cwd vs stale worktree-binding.json must be treated as ambiguous
    _write_session_state(
        isolated_env["state_dir"],
        "sess-conflict",
        cwd=anchor_dir,
        binding={"worktreeId": "wt-ra", "project": "app"},
    )
    # Mismatched sessionId in worktree-binding.json must be ignored
    _write_session_state(
        isolated_env["state_dir"],
        "sess-mismatch",
        binding={"sessionId": "other-session", "worktreeId": "wt-ra", "project": "app"},
    )

    records = [owner_a, owner_b, bare_opt_conflict, bare_anchor_conflict]
    snap = _snapshot_for(records, anchors=[("app", anchor_dir)])
    findings, _summary, _stats = stitcher.audit_ownership(
        records,
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=snap,
    )
    by_wt = {f.worktree_id: f for f in findings}
    assert by_wt["wt-opt-conflict"].repairable is False
    assert by_wt["wt-anc-conflict"].kind == "ambiguous-owner"
    assert by_wt["wt-anc-conflict"].repairable is False

    monkeypatch.setattr(session_cwd_guard, "build_ownership_snapshot", lambda *_a, **_kw: snap)
    assert stitcher.resolve_session_owner_ref(
        "sess-conflict", invocation_cwd=isolated_env["home"], session_state_dir=isolated_env["state_dir"]
    ) is None
    assert stitcher.resolve_session_owner_ref(
        "sess-mismatch", invocation_cwd=isolated_env["home"], session_state_dir=isolated_env["state_dir"]
    ) is None

    # Malformed JSONL line must mark sweep incomplete and refuse transcript auto-fix
    malformed_dir = isolated_env["state_dir"] / "sess-bad"
    malformed_dir.mkdir(parents=True, exist_ok=True)
    (malformed_dir / "events.jsonl").write_text("{not valid json\n", encoding="utf-8")
    _f2, _s2, bad_stats = stitcher.audit_ownership(
        [owner_a, bare_opt_conflict],
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=snap,
    )
    assert bad_stats.complete is False
    assert any("malformed JSONL" in err for err in bad_stats.read_errors)


def test_quoted_printf_and_cd_or_foreign_cwd_create_stay_report_only(
    isolated_env: dict[str, Path],
) -> None:
    tdir = isolated_env["home"] / ".app" / "worktrees"
    owner_a = _write_record(
        tdir,
        worktree_id="wt-a",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-a",
        sessions_list=[tracking.SessionEntry(session_id="sess-a", started_at="2026-12-01T00:00:00")],
        head_session="sess-a",
    )
    owner_b = _write_record(
        tdir,
        worktree_id="wt-b",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-b",
        sessions_list=[tracking.SessionEntry(session_id="sess-b", started_at="2026-12-01T00:00:00")],
        head_session="sess-b",
    )
    bare_printf = _write_record(
        tdir,
        worktree_id="wt-printf",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-printf",
        creation_nonce="nonce-printf",
    )
    bare_cd = _write_record(
        tdir,
        worktree_id="wt-cd",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-cd",
        creation_nonce="nonce-cd",
    )
    bare_tool_cwd = _write_record(
        tdir,
        worktree_id="wt-tool-cwd",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-tool-cwd",
        creation_nonce="nonce-tool-cwd",
    )

    wt_b_path = isolated_env["wt_root"] / "wt-b"
    _write_session_state(
        isolated_env["state_dir"],
        "sess-a",
        cwd=isolated_env["wt_root"] / "wt-a",
        binding={"worktreeId": "wt-a", "project": "app"},
        events={
            "events.jsonl": [
                # Quoted ';' and 'agent-worktrees' 'create' printed by printf must NOT be classified as create
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": "c-printf",
                        "toolName": "bash",
                        "arguments": {
                            "command": "printf '%s\\n' ';' 'agent-worktrees' 'create' '{\"id\":\"wt-printf\",\"creation_nonce\":\"nonce-printf\"}'",
                        },
                    },
                },
                {
                    "type": "tool.execution_complete",
                    "data": {
                        "toolCallId": "c-printf",
                        "success": True,
                        "result": {"content": '{"id":"wt-printf","creation_nonce":"nonce-printf"}'},
                    },
                },
                # Chained `cd <worktree-B>; agent-worktrees create` must stay report-only
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": "c-cd",
                        "toolName": "bash",
                        "arguments": {
                            "command": f"cd {wt_b_path}; agent-worktrees -p app create --json",
                        },
                    },
                },
                {
                    "type": "tool.execution_complete",
                    "data": {
                        "toolCallId": "c-cd",
                        "success": True,
                        "result": {"content": '{"id":"wt-cd","creation_nonce":"nonce-cd"}'},
                    },
                },
                # Clean create whose tool argument cwd points at worktree-B must stay report-only
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": "c-cwd",
                        "toolName": "bash",
                        "arguments": {
                            "command": "agent-worktrees -p app create --json",
                            "cwd": str(wt_b_path),
                        },
                    },
                },
                {
                    "type": "tool.execution_complete",
                    "data": {
                        "toolCallId": "c-cwd",
                        "success": True,
                        "result": {"content": '{"id":"wt-tool-cwd","creation_nonce":"nonce-tool-cwd"}'},
                    },
                },
            ]
        },
    )

    records = [owner_a, owner_b, bare_printf, bare_cd, bare_tool_cwd]
    snap = _snapshot_for(records)
    findings, _summary, stats = stitcher.audit_ownership(
        records,
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=snap,
    )
    assert stats.complete is True
    by_wt = {f.worktree_id: f for f in findings}
    assert by_wt["wt-printf"].repairable is False
    assert by_wt["wt-printf"].kind == "transcript-candidate-only"
    assert by_wt["wt-cd"].repairable is False
    assert by_wt["wt-cd"].kind == "ambiguous-owner"
    assert by_wt["wt-tool-cwd"].repairable is False
    assert by_wt["wt-tool-cwd"].kind == "ambiguous-owner"


def test_lock_time_owner_nonce_pair_machine_and_conflicting_controller_refusals(
    isolated_env: dict[str, Path],
) -> None:
    app_tdir = isolated_env["home"] / ".app" / "worktrees"
    harness_tdir = isolated_env["home"] / ".harness" / "worktrees"
    know_tdir = isolated_env["home"] / ".knowledge" / "worktrees"

    # 1. Conflicting explicit controller host-a/app/wt-b#sess-s vs parent_session resolving to wt-a
    owner_a = _write_record(
        app_tdir,
        worktree_id="wt-a",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-a",
        creation_nonce="nonce-owner-a",
        sessions_list=[tracking.SessionEntry(session_id="sess-s", started_at="2026-12-01T00:00:00")],
        head_session="sess-s",
    )
    child_conflict = _write_record(
        app_tdir,
        worktree_id="wt-conflict",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-conflict",
        parent_session="sess-s",
        controllers=[
            tracking.ControllerRelation(
                kind="worktree",
                source="explicit",
                controller_ref="host-a/app/wt-b#sess-s",
                controller_session_id="sess-s",
                state="active",
                relation_revision=1,
                created_at="2026-12-01T00:00:00",
            )
        ],
    )
    _write_session_state(
        isolated_env["state_dir"],
        "sess-s",
        cwd=isolated_env["wt_root"] / "wt-a",
        binding={"worktreeId": "wt-a", "project": "app"},
    )
    findings, _s, _st = stitcher.audit_ownership(
        [owner_a, child_conflict],
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=_snapshot_for([owner_a, child_conflict]),
    )
    by_wt = {f.worktree_id: f for f in findings}
    assert by_wt["wt-conflict"].kind == "ambiguous-owner"
    assert by_wt["wt-conflict"].repairable is False

    # Lock-time refusal when conflicting explicit controller is added AFTER audit
    child_race = _write_record(
        app_tdir,
        worktree_id="wt-race",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-race",
        parent_session="sess-s",
    )
    race_findings, _s2, _st2 = stitcher.audit_ownership(
        [owner_a, child_race],
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=_snapshot_for([owner_a, child_race]),
    )
    race_finding = next(f for f in race_findings if f.worktree_id == "wt-race")
    assert race_finding.repairable is True
    ctrl.set_controller_relation(
        child_race,
        controller_ref="host-a/app/wt-b#sess-s",
        controller_session_id="sess-s",
        source="explicit",
        save=True,
        path=app_tdir / "wt-race.yaml",
    )
    res_conflict = ownership_doctor._apply_owner_stitch(
        race_finding,
        yaml_path=app_tdir / "wt-race.yaml",
        audited_rec=child_race,
    )
    assert res_conflict["applied"] is False
    reloaded_race = tracking.load_record(app_tdir / "wt-race.yaml")
    assert reloaded_race.owner_ref is None
    assert reloaded_race.controllers[0].controller_ref == "host-a/app/wt-b#sess-s"

    # 2. Lock-time owner creation_nonce drift refusal
    child_drift = _write_record(
        app_tdir,
        worktree_id="wt-drift",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-drift",
        parent_session="sess-s",
    )
    drift_findings, _s3, _st3 = stitcher.audit_ownership(
        [owner_a, child_drift],
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=_snapshot_for([owner_a, child_drift]),
    )
    drift_finding = next(f for f in drift_findings if f.worktree_id == "wt-drift")
    assert drift_finding.repairable is True
    assert drift_finding.target_owner_creation_nonce == "nonce-owner-a"
    # Replace owner incarnation under the same ID with a new creation_nonce
    (app_tdir / "wt-a.yaml").unlink()
    _write_record(
        app_tdir,
        worktree_id="wt-a",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-a",
        creation_nonce="nonce-owner-a-REPLACED",
        sessions_list=[tracking.SessionEntry(session_id="sess-s", started_at="2026-12-01T00:00:00")],
        head_session="sess-s",
    )
    res_drift = ownership_doctor._apply_owner_stitch(
        drift_finding,
        yaml_path=app_tdir / "wt-drift.yaml",
        audited_rec=child_drift,
    )
    assert res_drift["applied"] is False
    assert "creation_nonce" in res_drift["reason"]
    assert tracking.load_record(app_tdir / "wt-drift.yaml").owner_ref is None

    # 3. Lock-time reciprocal pair machine drift refusal via reciprocal_pair_subjects
    harness = _write_record(
        harness_tdir,
        worktree_id="wt-p1",
        repo="harness",
        worktree_path=isolated_env["wt_root"] / "wt-p1",
        creation_nonce="nonce-p1",
        pair_id="pair-m",
        pair_role="harness",
        pair_ref="host-a/knowledge/wt-p1-k",
        pair_kind="worktree",
        sessions_list=[tracking.SessionEntry(session_id="sess-p1", started_at="2026-12-01T00:00:00")],
        head_session="sess-p1",
    )
    companion = _write_record(
        know_tdir,
        worktree_id="wt-p1-k",
        repo="knowledge",
        worktree_path=isolated_env["wt_root"] / "wt-p1-k",
        creation_nonce="nonce-p1-k",
        pair_id="pair-m",
        pair_role="knowledge",
        pair_ref="host-a/harness/wt-p1",
        pair_kind="worktree",
    )
    pair_findings, _s4, _st4 = stitcher.audit_ownership(
        [harness, companion],
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=_snapshot_for([harness, companion]),
    )
    pair_finding = next(f for f in pair_findings if f.worktree_id == "wt-p1-k")
    assert pair_finding.repairable is True
    # Mutate harness pair_ref machine to another host before lock-time apply
    harness_yaml = harness_tdir / "wt-p1.yaml"
    harness_yaml.write_text(
        harness_yaml.read_text(encoding="utf-8").replace(
            "host-a/knowledge/wt-p1-k", "host-other/knowledge/wt-p1-k"
        ),
        encoding="utf-8",
    )
    res_pair = ownership_doctor._apply_owner_stitch(
        pair_finding,
        yaml_path=know_tdir / "wt-p1-k.yaml",
        audited_rec=companion,
    )
    assert res_pair["applied"] is False
    assert "reciprocal pair" in res_pair["reason"]
    assert tracking.load_record(know_tdir / "wt-p1-k.yaml").owner_ref is None


def test_session_reassignment_reciprocal_subject_rejected_owner_state_and_shell_optout_edge_cases(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from agent_worktrees import obligations, worktree_ops_cli

    app_tdir = isolated_env["home"] / ".app" / "worktrees"
    owner_a = _write_record(
        app_tdir,
        worktree_id="wt-sa",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-sa",
        creation_nonce="nonce-sa",
        sessions_list=[tracking.SessionEntry(session_id="sess-mv", started_at="2026-12-01T00:00:00")],
        head_session="sess-mv",
    )
    owner_b = _write_record(
        app_tdir,
        worktree_id="wt-sb",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-sb",
        creation_nonce="nonce-sb",
        sessions_list=[tracking.SessionEntry(session_id="sess-b0", started_at="2026-12-01T00:00:00")],
        head_session="sess-b0",
    )
    child_mv = _write_record(
        app_tdir,
        worktree_id="wt-mv-child",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-mv-child",
        parent_session="sess-mv",
    )
    _write_session_state(
        isolated_env["state_dir"],
        "sess-mv",
        cwd=isolated_env["wt_root"] / "wt-sa",
        binding={"worktreeId": "wt-sa", "project": "app"},
    )
    snap = _snapshot_for([owner_a, owner_b, child_mv])
    monkeypatch.setattr(session_cwd_guard, "build_ownership_snapshot", lambda *_a, **_kw: snap)

    # 1. Session reassignment from wt-sa to wt-sb after audit MUST fail revalidation under lock
    mv_findings, _s, _st = stitcher.audit_ownership(
        [owner_a, owner_b, child_mv],
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=snap,
    )
    mv_finding = next(f for f in mv_findings if f.worktree_id == "wt-mv-child")
    assert mv_finding.repairable is True
    _write_session_state(
        isolated_env["state_dir"],
        "sess-mv",
        cwd=isolated_env["wt_root"] / "wt-sb",
        binding={"worktreeId": "wt-sb", "project": "app"},
    )
    res_mv = ownership_doctor._apply_owner_stitch(
        mv_finding,
        yaml_path=app_tdir / "wt-mv-child.yaml",
        audited_rec=child_mv,
        session_state_dir=isolated_env["state_dir"],
        all_records=[owner_a, owner_b, child_mv],
    )
    assert res_mv["applied"] is False
    assert "no longer resolves" in res_mv["reason"]
    assert tracking.load_record(app_tdir / "wt-mv-child.yaml").owner_ref is None

    # 2. Foreign-machine or session-qualified claim on owner MUST NOT suppress restoring canonical reciprocal claim
    _write_session_state(
        isolated_env["state_dir"],
        "sess-mv",
        cwd=isolated_env["wt_root"] / "wt-sa",
        binding={"worktreeId": "wt-sa", "project": "app"},
    )
    owner_sa_disk = tracking.load_record(app_tdir / "wt-sa.yaml")
    owner_sa_disk.resources.append(
        tracking.ResourceClaim(
            kind="worktree",
            ref="other-host/app/wt-mv-child#sess-mv",
            created_at="2026-12-01T00:00:00",
            state=obligations.ACTIVE,
        )
    )
    tracking.save_record(owner_sa_disk, app_tdir / "wt-sa.yaml")
    res_recip = ownership_doctor._apply_owner_stitch(
        mv_finding,
        yaml_path=app_tdir / "wt-mv-child.yaml",
        audited_rec=child_mv,
        session_state_dir=isolated_env["state_dir"],
        all_records=[tracking.load_record(app_tdir / "wt-sa.yaml"), owner_b, child_mv],
    )
    assert res_recip["applied"] is True
    owner_after = tracking.load_record(app_tdir / "wt-sa.yaml")
    expected_child_ref = f"{owner_a.execution_machine}/app/wt-mv-child"
    assert any(
        c.kind == "worktree" and c.ref == expected_child_ref
        for c in owner_after.resources
    )

    # 3. Owner in finalizing state (add_resource_claim raises ValueError) returns applied=False without aborting run
    owner_fin = _write_record(
        app_tdir,
        worktree_id="wt-fin-owner",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-fin-owner",
        status="finalizing",
        sessions_list=[tracking.SessionEntry(session_id="sess-fin", started_at="2026-12-01T00:00:00")],
        head_session="sess-fin",
    )
    child_fin = _write_record(
        app_tdir,
        worktree_id="wt-fin-child",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-fin-child",
        parent_session="sess-fin",
    )
    _write_session_state(
        isolated_env["state_dir"],
        "sess-fin",
        cwd=isolated_env["wt_root"] / "wt-fin-owner",
        binding={"worktreeId": "wt-fin-owner", "project": "app"},
    )
    snap2 = _snapshot_for([owner_fin, child_fin])
    monkeypatch.setattr(session_cwd_guard, "build_ownership_snapshot", lambda *_a, **_kw: snap2)
    fin_report = ownership_doctor.run_stitch_ownership(
        records=[owner_fin, child_fin],
        apply=True,
        session_state_dir=isolated_env["state_dir"],
    )
    assert fin_report["applied_count"] == 0
    assert len(fin_report["actions"]) == 1
    assert fin_report["actions"][0]["applied"] is False
    assert "reciprocal claim refused" in fin_report["actions"][0]["reason"]
    assert tracking.load_record(app_tdir / "wt-fin-child.yaml").owner_ref is None

    # 4. Embedded-quote opt-out (--no-'owner') and substring opt-out isolation (wt-child vs wt-child-k)
    child_short = _write_record(
        app_tdir,
        worktree_id="wt-child",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-child",
        creation_nonce="nonce-short",
    )
    child_long = _write_record(
        app_tdir,
        worktree_id="wt-child-k",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-child-k",
        creation_nonce="nonce-long",
    )
    child_quoted_opt = _write_record(
        app_tdir,
        worktree_id="wt-qopt",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-qopt",
        creation_nonce="nonce-qopt",
    )
    _write_session_state(
        isolated_env["state_dir"],
        "sess-b0",
        cwd=isolated_env["wt_root"] / "wt-sb",
        binding={"worktreeId": "wt-sb", "project": "app"},
        events={
            "events.jsonl": [
                {
                    "type": "tool.execution_start",
                    "data": {"toolCallId": "q1", "toolName": "bash", "arguments": {"command": "agent-worktrees -p app create --json"}},
                },
                {
                    "type": "tool.execution_complete",
                    "data": {"toolCallId": "q1", "success": True, "result": {"content": '{"id":"wt-child","creation_nonce":"nonce-short"}'}},
                },
                {
                    "type": "tool.execution_start",
                    "data": {"toolCallId": "q2", "toolName": "bash", "arguments": {"command": "agent-worktrees -p app create --no-owner --json"}},
                },
                {
                    "type": "tool.execution_complete",
                    "data": {"toolCallId": "q2", "success": True, "result": {"content": '{"id":"wt-child-k","creation_nonce":"nonce-long"}'}},
                },
                {
                    "type": "tool.execution_start",
                    "data": {"toolCallId": "q3", "toolName": "bash", "arguments": {"command": "agent-worktrees -p app create --no-'owner' --json"}},
                },
                {
                    "type": "tool.execution_complete",
                    "data": {"toolCallId": "q3", "success": True, "result": {"content": '{"id":"wt-qopt","creation_nonce":"nonce-qopt"}'}},
                },
            ]
        },
    )
    opt_records = [owner_b, child_short, child_long, child_quoted_opt]
    opt_snap = _snapshot_for(opt_records)
    opt_findings, _os, opt_stats = stitcher.audit_ownership(
        opt_records,
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=opt_snap,
    )
    assert opt_stats.complete is True
    by_opt = {f.worktree_id: f for f in opt_findings}
    assert by_opt["wt-child"].kind == "transcript-corroborated-owner"
    assert by_opt["wt-child"].repairable is True
    assert by_opt["wt-child-k"].repairable is False
    assert by_opt["wt-qopt"].repairable is False

    # 5. _resolve_owner_ref() with neutral _INVOCATION_CWD while process CWD is a singleton anchor
    #    must pass captured invocation CWD to _resolve_anchor_owner_ref and use session fallback.
    anchor_dir = isolated_env["anchor_root"] / "singleton-app"
    anchor_dir.mkdir(parents=True, exist_ok=True)
    neutral_dir = isolated_env["home"]
    snap_anc = _snapshot_for([owner_b], anchors=[("singleton-app", anchor_dir)])
    monkeypatch.setattr(session_cwd_guard, "build_ownership_snapshot", lambda *_a, **_kw: snap_anc)
    monkeypatch.setattr(worktree_ops_cli._core(), "_INVOCATION_CWD", neutral_dir)
    monkeypatch.chdir(anchor_dir)
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "sess-b0")
    monkeypatch.setattr(cfg, "project_name", lambda: "singleton-app")
    monkeypatch.setattr(cfg, "load_config", lambda project=None: SimpleNamespace(machine="host-a", repo_name=project or "singleton-app"))
    monkeypatch.setattr(worktree_ops_cli, "_infer_worktree_id_from_cwd", lambda _c: None)
    monkeypatch.setattr(worktree_identity, "reference_machine", lambda *_a, **_kw: "host-a")
    from agent_worktrees import create_destination, repos as _repos
    monkeypatch.setattr(create_destination, "_cwd_project", lambda _p: None)
    monkeypatch.setattr(
        _repos,
        "find_repo",
        lambda name: SimpleNamespace(repo_class="singleton", local_path=lambda: str(anchor_dir)) if name == "singleton-app" else None,
    )
    from agent_worktrees import sessions as _sessions
    monkeypatch.setattr(_sessions, "_session_state_dir", lambda: isolated_env["state_dir"])
    resolved = worktree_ops_cli._resolve_owner_ref()
    assert resolved == "host-a/app/wt-sb#sess-b0"


def test_settled_reciprocal_claim_restored_and_var_abbrev_replayed_create_controls(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import obligations

    app_tdir = isolated_env["home"] / ".app" / "worktrees"
    _write_record(
        app_tdir,
        worktree_id="wt-o1",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-o1",
        creation_nonce="nonce-o1",
        sessions_list=[tracking.SessionEntry(session_id="sess-o1", started_at="2026-12-01T00:00:00")],
        head_session="sess-o1",
    )
    child_active = _write_record(
        app_tdir,
        worktree_id="wt-unfinished",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-unfinished",
        status="active",
        parent_session="sess-o1",
    )
    # Pre-seed an AT_REST reciprocal claim on owner for this unfinished child
    owner_disk = tracking.load_record(app_tdir / "wt-o1.yaml")
    owner_disk.resources.append(
        tracking.ResourceClaim(
            kind="worktree",
            ref=f"{owner_disk.execution_machine}/app/wt-unfinished",
            created_at="2026-12-01T00:00:00",
            state=obligations.AT_REST,
        )
    )
    tracking.save_record(owner_disk, app_tdir / "wt-o1.yaml")

    _write_session_state(
        isolated_env["state_dir"],
        "sess-o1",
        cwd=isolated_env["wt_root"] / "wt-o1",
        binding={"worktreeId": "wt-o1", "project": "app"},
    )
    snap = _snapshot_for([owner_disk, child_active])
    monkeypatch.setattr(session_cwd_guard, "build_ownership_snapshot", lambda *_a, **_kw: snap)

    # Stitching an unfinished child MUST restore an ACTIVE obligation (not accept the released claim)
    rep = ownership_doctor.run_stitch_ownership(
        records=[tracking.load_record(app_tdir / "wt-o1.yaml"), child_active],
        apply=True,
        session_state_dir=isolated_env["state_dir"],
    )
    assert rep["applied_count"] == 1
    owner_after = tracking.load_record(app_tdir / "wt-o1.yaml")
    matching = [
        c for c in owner_after.resources
        if c.kind == "worktree" and c.ref == f"{owner_disk.execution_machine}/app/wt-unfinished"
    ]
    assert any(c.state == obligations.ACTIVE for c in matching)

    # Transcript negative controls: $OWNER_FLAGS, "$OWNER_FLAGS", --no-ow, and creation.replayed=True
    b_var = _write_record(app_tdir, worktree_id="wt-var", repo="app", worktree_path=isolated_env["wt_root"] / "wt-var", creation_nonce="nonce-var")
    b_qvar = _write_record(app_tdir, worktree_id="wt-qvar", repo="app", worktree_path=isolated_env["wt_root"] / "wt-qvar", creation_nonce="nonce-qvar")
    b_abbr = _write_record(app_tdir, worktree_id="wt-abbr", repo="app", worktree_path=isolated_env["wt_root"] / "wt-abbr", creation_nonce="nonce-abbr")
    b_repl = _write_record(app_tdir, worktree_id="wt-repl", repo="app", worktree_path=isolated_env["wt_root"] / "wt-repl", creation_nonce="nonce-repl")
    _write_session_state(
        isolated_env["state_dir"],
        "sess-o1",
        cwd=isolated_env["wt_root"] / "wt-o1",
        binding={"worktreeId": "wt-o1", "project": "app"},
        events={
            "events.jsonl": [
                {"type": "tool.execution_start", "data": {"toolCallId": "v1", "toolName": "bash", "arguments": {"command": "agent-worktrees -p app create --json $OWNER_FLAGS"}}},
                {"type": "tool.execution_complete", "data": {"toolCallId": "v1", "success": True, "result": {"content": '{"id":"wt-var","creation_nonce":"nonce-var"}'}}},
                {"type": "tool.execution_start", "data": {"toolCallId": "v2", "toolName": "bash", "arguments": {"command": 'agent-worktrees -p app create --json "$OWNER_FLAGS"'}}},
                {"type": "tool.execution_complete", "data": {"toolCallId": "v2", "success": True, "result": {"content": '{"id":"wt-qvar","creation_nonce":"nonce-qvar"}'}}},
                {"type": "tool.execution_start", "data": {"toolCallId": "v3", "toolName": "bash", "arguments": {"command": "agent-worktrees -p app create --no-ow --json"}}},
                {"type": "tool.execution_complete", "data": {"toolCallId": "v3", "success": True, "result": {"content": '{"id":"wt-abbr","creation_nonce":"nonce-abbr"}'}}},
                {"type": "tool.execution_start", "data": {"toolCallId": "v4", "toolName": "bash", "arguments": {"command": "agent-worktrees -p app create --json"}}},
                {"type": "tool.execution_complete", "data": {"toolCallId": "v4", "success": True, "result": {"content": '{"worktree":{"id":"wt-repl","creation_nonce":"nonce-repl"},"creation":{"replayed":true}}'}}},
            ]
        },
    )
    recs = [owner_after, b_var, b_qvar, b_abbr, b_repl]
    findings, _sum, stats = stitcher.audit_ownership(
        recs,
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=_snapshot_for(recs),
    )
    assert stats.complete is True
    by_wt = {f.worktree_id: f for f in findings}
    assert by_wt["wt-var"].repairable is False
    assert by_wt["wt-qvar"].repairable is False
    assert by_wt["wt-abbr"].repairable is False
    assert by_wt["wt-repl"].repairable is False

    # Unsafe (non-directory/symlink/reparse) session directory MUST return had_read_errors=True
    # and refuse registered-session fallback during audit AND under repair locks.
    unsafe_child = _write_record(
        app_tdir,
        worktree_id="wt-unsafe-sdir",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-unsafe-sdir",
        parent_session="sess-unsafe",
    )
    unsafe_owner = _write_record(
        app_tdir,
        worktree_id="wt-unsafe-owner",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-unsafe-owner",
        sessions_list=[tracking.SessionEntry(session_id="sess-unsafe", started_at="2026-12-01T00:00:00")],
        head_session="sess-unsafe",
    )
    # Place a regular file where the session directory would live (non-directory / unsafe path)
    (isolated_env["state_dir"] / "sess-unsafe").write_text("not a dir", encoding="utf-8")
    unsafe_errs: list[str] = []
    unsafe_meta = stitcher.read_session_metadata(
        "sess-unsafe", session_state_dir=isolated_env["state_dir"], read_errors=unsafe_errs,
    )
    assert unsafe_meta is not None and unsafe_meta.had_read_errors is True
    assert unsafe_errs
    u_findings, _us, _ust = stitcher.audit_ownership(
        [unsafe_owner, unsafe_child],
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=_snapshot_for([unsafe_owner, unsafe_child]),
    )
    u_by_wt = {f.worktree_id: f for f in u_findings}
    assert u_by_wt["wt-unsafe-sdir"].kind == "ambiguous-owner"
    assert u_by_wt["wt-unsafe-sdir"].repairable is False

    # Failed/pending CreationRequestFailure payload (even with tool success=True) MUST be rejected
    from agent_worktrees import ownership_transcript_sweep as _sweep

    failed_rec = _write_record(
        app_tdir,
        worktree_id="wt-fail-payload",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-fail-payload",
        creation_nonce="nonce-fail-p",
    )
    assert _sweep._corroborates_creation_result(
        failed_rec,
        json.dumps({
            "error": "creation key pending",
            "worktree": {"id": "wt-fail-payload", "creation_nonce": "nonce-fail-p"},
            "creation": {"status": "pending"},
        }),
    ) == "none"

    # Dangling symlink for workspace.yaml or worktree-binding.json MUST set had_read_errors=True
    dangling_dir = isolated_env["state_dir"] / "sess-dangling"
    dangling_dir.mkdir(parents=True, exist_ok=True)
    ws_link = dangling_dir / "workspace.yaml"
    try:
        ws_link.symlink_to(isolated_env["home"] / "nonexistent-target.yaml")
    except OSError:
        # On Windows without symlink privilege, simulate via monkeypatch on Path.is_symlink
        ws_link_present = False
    else:
        ws_link_present = True
    if ws_link_present:
        d_errs: list[str] = []
        d_meta = stitcher.read_session_metadata(
            "sess-dangling", session_state_dir=isolated_env["state_dir"], read_errors=d_errs,
        )
        assert d_meta is not None and d_meta.had_read_errors is True
        assert d_errs

    # Contradictory binding worktreeDir (naming wt-o1 while pointing into wt-other-b) MUST be rejected
    # in BOTH audit_ownership and resolve_session_owner_ref when workspace.yaml is absent.
    wt_other_b = _write_record(
        app_tdir,
        worktree_id="wt-other-b",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-other-b",
        sessions_list=[tracking.SessionEntry(session_id="sess-b-only", started_at="2026-12-01T00:00:00")],
        head_session="sess-b-only",
    )
    child_bdir = _write_record(
        app_tdir,
        worktree_id="wt-bdir-child",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-bdir-child",
        parent_session="sess-bad-bdir",
    )
    _write_session_state(
        isolated_env["state_dir"],
        "sess-bad-bdir",
        binding={
            "worktreeId": "wt-o1",
            "project": "app",
            "worktreeDir": str(isolated_env["wt_root"] / "wt-other-b"),
        },
    )
    snap_bdir = _snapshot_for([owner_after, wt_other_b, child_bdir])
    bdir_findings, _bs, _bst = stitcher.audit_ownership(
        [owner_after, wt_other_b, child_bdir],
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=snap_bdir,
    )
    bdir_f = next(f for f in bdir_findings if f.worktree_id == "wt-bdir-child")
    assert bdir_f.kind == "ambiguous-owner"
    assert bdir_f.repairable is False
    monkeypatch.setattr(session_cwd_guard, "build_ownership_snapshot", lambda *_a, **_kw: snap_bdir)
    assert stitcher.resolve_session_owner_ref(
        "sess-bad-bdir",
        invocation_cwd=isolated_env["home"],
        session_state_dir=isolated_env["state_dir"],
    ) is None

    # Legacy caller_worktree conflict (no persisted controllers) MUST refuse stitching to a different owner
    legacy_caller_child = _write_record(
        app_tdir,
        worktree_id="wt-legacy-caller",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-legacy-caller",
        parent_session="sess-o1",
    )
    legacy_caller_child.caller_worktree = "wt-other-b"
    tracking.save_record(legacy_caller_child, app_tdir / "wt-legacy-caller.yaml")
    lc_findings, _lcs, _lcst = stitcher.audit_ownership(
        [owner_after, wt_other_b, tracking.load_record(app_tdir / "wt-legacy-caller.yaml")],
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=_snapshot_for([owner_after, wt_other_b, legacy_caller_child]),
    )
    lc_f = next(f for f in lc_findings if f.worktree_id == "wt-legacy-caller")
    assert lc_f.kind == "ambiguous-owner"
    assert lc_f.repairable is False

    # Unquoted glob/caret shell expansions (--no-o?ner, --no-ow^ner) and CMD delayed expansion (!VAR!)
    assert _sweep._parse_create_invocation("bash", "agent-worktrees -p app create --no-o?ner --json")[0] == "ambiguous"
    assert _sweep._parse_create_invocation("cmd", "agent-worktrees -p app create --no-ow^ner --json")[0] == "ambiguous"
    assert _sweep._parse_create_invocation("bash", 'agent-worktrees -p app create --no-"o"?ner --json')[0] == "ambiguous"
    assert _sweep._parse_create_invocation("cmd", "agent-worktrees -p app create --json !OWNER_FLAGS!")[0] == "ambiguous"
    assert _sweep._parse_create_invocation("cmd", 'agent-worktrees -p app create --json "!OWNER_FLAGS!"')[0] == "ambiguous"
    assert _sweep._parse_create_invocation("bash", "agent-worktrees -p app create --sy --json") == ("clean", True)
    assert _sweep._parse_create_invocation("bash", "agent-worktrees -p app create --ow host/app/wt --json") == ("clean", True)

    # Unqualified worktree-binding.json pointing to an unavailable record MUST NOT fall back to registered-session
    unavail_child = _write_record(
        app_tdir,
        worktree_id="wt-unavail-bind",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-unavail-bind",
        parent_session="sess-unavail",
    )
    stale_reg_owner = _write_record(
        app_tdir,
        worktree_id="wt-stale-reg",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-stale-reg",
        sessions_list=[tracking.SessionEntry(session_id="sess-unavail", started_at="2026-12-01T00:00:00")],
        head_session="sess-unavail",
    )
    _write_session_state(
        isolated_env["state_dir"],
        "sess-unavail",
        binding={"worktreeId": "wt-archived-or-missing"},
    )
    ub_findings, _ubs, _ubst = stitcher.audit_ownership(
        [stale_reg_owner, unavail_child],
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=_snapshot_for([stale_reg_owner, unavail_child]),
    )
    ub_f = next(f for f in ub_findings if f.worktree_id == "wt-unavail-bind")
    assert ub_f.kind == "ambiguous-owner"
    assert ub_f.repairable is False

    # Inherited parent_session whose transcript shows explicit --owner-ref MUST stay report-only
    ps_override_child = _write_record(
        app_tdir,
        worktree_id="wt-ps-explicit",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-ps-explicit",
        creation_nonce="nonce-ps-exp",
        parent_session="sess-ps-exp",
    )
    ps_caller_owner = _write_record(
        app_tdir,
        worktree_id="wt-ps-caller",
        repo="app",
        worktree_path=isolated_env["wt_root"] / "wt-ps-caller",
        sessions_list=[tracking.SessionEntry(session_id="sess-ps-exp", started_at="2026-12-01T00:00:00")],
        head_session="sess-ps-exp",
    )
    _write_session_state(
        isolated_env["state_dir"],
        "sess-ps-exp",
        cwd=isolated_env["wt_root"] / "wt-ps-caller",
        binding={"worktreeId": "wt-ps-caller", "project": "app"},
        events={
            "events.jsonl": [
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": "ps-exp-1",
                        "toolName": "bash",
                        "arguments": {"command": "agent-worktrees -p app create --owner-ref host-a/app/wt-other-b --json"},
                    },
                },
                {
                    "type": "tool.execution_complete",
                    "data": {
                        "toolCallId": "ps-exp-1",
                        "success": True,
                        "result": {"content": '{"id":"wt-ps-explicit","creation_nonce":"nonce-ps-exp"}'},
                    },
                },
            ]
        },
    )
    pse_findings, _pses, _psest = stitcher.audit_ownership(
        [ps_caller_owner, ps_override_child],
        session_state_dir=isolated_env["state_dir"],
        ownership_snapshot=_snapshot_for([ps_caller_owner, ps_override_child]),
    )
    pse_f = next(f for f in pse_findings if f.worktree_id == "wt-ps-explicit")
    assert pse_f.repairable is False
