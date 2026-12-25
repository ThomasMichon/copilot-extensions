"""Tests for the turn-count refinement of the `status-segment` block."""

from __future__ import annotations

import argparse
import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import __main__ as m
from agent_worktrees import config as cfg
from agent_worktrees import git_ops, sessions, tracking, worktree_git_facts
from agent_worktrees.picker_support import derive
from agent_worktrees.tracking_claims import FollowUpRecord


def _record(**kw: Any) -> tracking.WorktreeRecord:
    base: dict[str, Any] = dict(
        worktree_id="anomalous-potato-win-20260625-221940-8e45",
        branch="worktree/anomalous-potato-win-20260625-221940-8e45",
        worktree_path="/w/wt",
        repo="test-chamber",
        machine="anomalous-potato",
        platform="windows",
        started_at="",
        last_resumed_at="",
        resume_count=0,
        title="",
        status="active",
        completed_at=None,
    )
    base.update(kw)
    return tracking.WorktreeRecord(**base)


def _ns(target: str) -> argparse.Namespace:
    return argparse.Namespace(path=target, fetch=False, plain=True,
                              no_title=True)


def _wire(
    monkeypatch: pytest.MonkeyPatch, target: str, *,
    state: git_ops.WorktreeState, turns: int,
    rec: tracking.WorktreeRecord | None = None,
) -> tracking.WorktreeRecord:
    info = git_ops.WorktreeStateInfo(state=state)
    if rec is None:
        rec = _record(worktree_path=target)
    monkeypatch.setattr(m, "_detect_upstream_branch", lambda *a, **k: "master")
    monkeypatch.setattr(m, "_find_record_for_path", lambda _p: rec)
    rec.finalized_checkout = {"head": "a" * 40, "branch": rec.branch}
    monkeypatch.setattr("agent_worktrees.finalized_checkout.snapshot", lambda path: rec.finalized_checkout)
    # Reflect the real classify_worktree contract: fetch_requested mirrors
    # whether THIS call actually passed fetch=True, so a test's --fetch flag
    # (ns.fetch) genuinely drives evidence_mode the same way it would for
    # the real implementation, instead of always defaulting to False.
    monkeypatch.setattr(
        git_ops, "classify_worktree",
        lambda *a, fetch=False, **k: dataclasses.replace(
            info, fetch_requested=fetch,
        ),
    )
    monkeypatch.setattr(worktree_git_facts, "apply_tracking_override", lambda r, i: i)
    ctx = sessions.SessionContext()
    if turns:
        ctx.turn_count[sessions._normalize_path(target)] = turns
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda recs: ctx)
    return rec


def test_status_segment_skips_control_plane_pr_overlay(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def load_config(**kwargs: Any) -> SimpleNamespace:
        seen.update(kwargs)
        return SimpleNamespace(
            default_repo=SimpleNamespace(
                remote="origin",
                default_branch="main",
            )
        )

    monkeypatch.setattr(cfg, "load_config", load_config)
    monkeypatch.setattr(m, "_detect_upstream_branch", lambda *args, **kwargs: "main")
    monkeypatch.setattr(m, "_find_record_for_path", lambda path: None)
    monkeypatch.setattr(
        git_ops, "_get_current_branch_safe", lambda path, **kwargs: "main"
    )
    monkeypatch.setattr(
        git_ops,
        "classify_worktree",
        lambda *args, **kwargs: git_ops.WorktreeStateInfo(
            state=git_ops.WorktreeState.GONE
        ),
    )

    assert m._render_status_segment(str(Path.cwd())) == ""
    assert seen == {"include_control_plane_related_pr": False}


def test_unknown_observation_cannot_reuse_finalized_assertion(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import finalized_checkout
    monkeypatch.setattr(git_ops, "_windows_observation", lambda: True)

    target = str(Path("unknown-finalized").resolve())
    rec = _wire(monkeypatch, target, state=git_ops.WorktreeState.UNKNOWN, turns=0)
    rec.status = "finalized"

    def forbidden(*args: Any) -> Any:
        raise AssertionError("UNKNOWN must not reobserve or become concrete")

    monkeypatch.setattr(finalized_checkout, "matches", forbidden)
    monkeypatch.setattr(worktree_git_facts, "apply_tracking_override", forbidden)
    assert "FINAL" not in m._render_status_segment(target, plain=True, no_title=True)
    value = m._status_segment_json(target)
    assert value is not None
    assert value["state"] == "unknown"
    assert not value["closure"]["closure"]["final"]


def test_unused_with_turns_renders_convo(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    target = str(Path("wt-x").resolve())
    _wire(monkeypatch, target, state=git_ops.WorktreeState.UNUSED, turns=7)
    rc = m.cmd_status_segment(_ns(target))
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert "CONVO" in out
    assert "7" in out
    assert "UNUSED" not in out


def test_unused_without_turns_stays_unused(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    target = str(Path("wt-y").resolve())
    _wire(monkeypatch, target, state=git_ops.WorktreeState.UNUSED, turns=0)
    rc = m.cmd_status_segment(_ns(target))
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert "UNUSED" in out
    assert "CONVO" not in out


def test_turns_do_not_override_dirty(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # CONVO only refines UNUSED; a worktree with real git state is unaffected.
    target = str(Path("wt-z").resolve())
    _wire(monkeypatch, target, state=git_ops.WorktreeState.DIRTY, turns=12)
    rc = m.cmd_status_segment(_ns(target))
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert "DIRTY" in out
    assert "CONVO" not in out


# ---------------------------------------------------------------------------
# worktree-finality-and-obligations (Phase 5): the status segment now
# consumes prune.assemble_closure_descriptor instead of re-deriving its own
# label/color from the raw git state -- so held claims / open follow-ups
# surface as C<N>/F<N> markers here too, and COMPLETED only reads FINAL when
# genuinely claim-free/follow-up-free AND freshly (fetched) evidenced.
# ---------------------------------------------------------------------------

def test_completed_and_fetched_and_clean_renders_final(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    target = str(Path("wt-final").resolve())
    _wire(monkeypatch, target, state=git_ops.WorktreeState.COMPLETED, turns=0)
    ns = argparse.Namespace(path=target, fetch=True, plain=True, no_title=True)
    rc = m.cmd_status_segment(ns)
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert "FINAL" in out
    assert "MERGED" not in out


def test_fetch_requested_but_failed_still_renders_merged_not_final(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # A requested --fetch that itself failed (network down, remote
    # unreachable) must NOT be treated as refreshed evidence -- classification
    # ran on stale local refs, so this must render MERGED, not FINAL, even
    # though the caller asked for --fetch (#discussion_r4008048471).
    target = str(Path("wt-fetch-failed").resolve())
    info = git_ops.WorktreeStateInfo(
        state=git_ops.WorktreeState.COMPLETED,
        fetch_requested=True, fetch_failed=True,
    )
    rec = _record(worktree_path=target)
    monkeypatch.setattr(m, "_detect_upstream_branch", lambda *a, **k: "master")
    monkeypatch.setattr(m, "_find_record_for_path", lambda _p: rec)
    monkeypatch.setattr(git_ops, "classify_worktree", lambda *a, **k: info)
    monkeypatch.setattr(worktree_git_facts, "apply_tracking_override", lambda r, i: i)
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda recs: sessions.SessionContext())
    ns = argparse.Namespace(path=target, fetch=True, plain=True, no_title=True)
    rc = m.cmd_status_segment(ns)
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert "MERGED" in out
    assert "FINAL" not in out


def test_completed_but_not_fetched_renders_merged_not_final(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # Fetch-free (cached) evidence must never authorize FINAL, even when the
    # record is otherwise claim-free/follow-up-free (design.md's destructive-
    # freshness rule, mirrored here from prune.assemble_closure_descriptor).
    target = str(Path("wt-cached").resolve())
    _wire(monkeypatch, target, state=git_ops.WorktreeState.COMPLETED, turns=0)
    rc = m.cmd_status_segment(_ns(target))  # _ns() defaults fetch=False
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert "MERGED" in out
    assert "FINAL" not in out


def test_explicit_finalization_survives_fetch_free_mux_polling(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    target = str(Path("wt-finalized").resolve())
    rec = _record(worktree_path=target, status="finalized")
    _wire(monkeypatch, target, state=git_ops.WorktreeState.COMPLETED, turns=0, rec=rec)
    for _ in range(3):
        assert m.cmd_status_segment(_ns(target)) == 0
        assert capsys.readouterr().out.strip() == "[FINAL]"
    rec.status = "active"
    assert m.cmd_status_segment(_ns(target)) == 0
    assert "MERGED" in capsys.readouterr().out


def test_legacy_finalized_record_without_stamp_remains_conservative(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    target = str(Path("legacy-finalized").resolve())
    rec = _record(worktree_path=target, status="finalized")
    _wire(monkeypatch, target, state=git_ops.WorktreeState.COMPLETED, turns=0, rec=rec)
    rec.finalized_checkout = None
    assert m.cmd_status_segment(_ns(target)) == 0
    assert "MERGED" in capsys.readouterr().out


def test_completed_with_held_claim_renders_merged_with_marker(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    rec = _record(
        worktree_path=str(Path("wt-claimed").resolve()),
        resources=[tracking.ResourceClaim(kind="codespace", ref="cs-1", state="active")],
    )
    target = rec.worktree_path
    _wire(monkeypatch, target, state=git_ops.WorktreeState.COMPLETED, turns=0, rec=rec)
    ns = argparse.Namespace(path=target, fetch=True, plain=True, no_title=True)
    rc = m.cmd_status_segment(ns)
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert "MERGED" in out
    assert "C1" in out
    assert "FINAL" not in out


def test_completed_with_cross_machine_claim_renders_xm_marker(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # A cross-machine worktree-kind claim must render its own XM<N> marker
    # alongside C<N> -- existing coverage above only exercises a generic
    # (codespace) claim, which would leave this status-segment path green
    # even if cross_machine_claims were never threaded through.
    rec = _record(
        worktree_path=str(Path("wt-xm").resolve()),
        resources=[tracking.ResourceClaim(
            kind="worktree",
            ref=tracking.format_claim_ref("other-machine", "proj", "wt-child"),
            state="active")],
    )
    target = rec.worktree_path
    _wire(monkeypatch, target, state=git_ops.WorktreeState.COMPLETED, turns=0, rec=rec)
    ns = argparse.Namespace(path=target, fetch=True, plain=True, no_title=True)
    rc = m.cmd_status_segment(ns)
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert "MERGED" in out
    assert "C1" in out
    assert "XM1" in out
    assert "FINAL" not in out


def test_dirty_with_open_follow_up_shows_marker_but_keeps_dirty_label(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # design.md: blocker markers ride on ANY base state's compact text; only
    # COMPLETED gets the MERGED/FINAL label swap.
    rec = _record(worktree_path=str(Path("wt-followup").resolve()))
    rec.follow_ups = [
        FollowUpRecord(id="f1", summary="finish the thing", state="open")
    ]
    target = rec.worktree_path
    _wire(monkeypatch, target, state=git_ops.WorktreeState.DIRTY, turns=0, rec=rec)
    rc = m.cmd_status_segment(_ns(target))
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert "DIRTY" in out
    assert "F1" in out


def test_completed_without_tracking_record_renders_merged_never_final(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # #discussion_r4008048471's sibling finding: without a record, held
    # claims/open follow-ups are unknowable, so a COMPLETED worktree must
    # never render as more settled (FINAL) than a *tracked* worktree could
    # without --fetch. The legacy _SEGMENT_STYLE mapped COMPLETED -> FINAL
    # directly here; that was the bug.
    target = str(Path("wt-untracked").resolve())
    info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED)
    monkeypatch.setattr(m, "_detect_upstream_branch", lambda *a, **k: "master")
    monkeypatch.setattr(m, "_find_record_for_path", lambda _p: None)
    monkeypatch.setattr(git_ops, "classify_worktree", lambda *a, **k: info)
    monkeypatch.setattr(git_ops, "_get_current_branch_safe", lambda *a, **k: "HEAD")
    ns = argparse.Namespace(path=target, fetch=True, plain=True, no_title=True)
    rc = m.cmd_status_segment(ns)
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert "MERGED" in out
    assert "FINAL" not in out


def test_completed_with_held_claim_uses_merged_blocked_color(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # #discussion_r4008114780's sibling finding: every prior descriptor test
    # used plain=True, so the actual styled (non-plain) branch that consumes
    # descriptor.style / _DESCRIPTOR_STYLE_BG was never exercised -- a
    # regression in the color mapping would have passed silently.
    rec = _record(
        worktree_path=str(Path("wt-claimed-styled").resolve()),
        resources=[tracking.ResourceClaim(kind="codespace", ref="cs-1", state="active")],
    )
    target = rec.worktree_path
    _wire(monkeypatch, target, state=git_ops.WorktreeState.COMPLETED, turns=0, rec=rec)
    ns = argparse.Namespace(path=target, fetch=True, plain=False, no_title=True)
    rc = m.cmd_status_segment(ns)
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert f"bg={m._DESCRIPTOR_STYLE_BG['merged-blocked']}" in out
    assert "MERGED C1" in out


def test_completed_and_fetched_and_clean_uses_final_color(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    target = str(Path("wt-final-styled").resolve())
    _wire(monkeypatch, target, state=git_ops.WorktreeState.COMPLETED, turns=0)
    ns = argparse.Namespace(path=target, fetch=True, plain=False, no_title=True)
    rc = m.cmd_status_segment(ns)
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert f"bg={m._DESCRIPTOR_STYLE_BG['final']}" in out
    assert "FINAL" in out


# ---------------------------------------------------------------------------
# status-segment --json: the cheap, non-daemon single-worktree JSON snapshot
# (worktree-status-json-segment) used by the Mux Companion instead of `list
# --json --classify --worktree-id`, which still pays the resident classify
# daemon's whole-fleet negotiation cost even when scoped to one id.
# ---------------------------------------------------------------------------

def _json_ns(target: str, *, fetch: bool = False) -> argparse.Namespace:
    return argparse.Namespace(path=target, fetch=fetch, plain=True,
                              no_title=True, json=True)


def test_status_segment_json_outside_worktree_reports_error(monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    target = str(Path("wt-gone").resolve())
    monkeypatch.setattr(m, "_detect_upstream_branch", lambda *a, **k: "master")
    monkeypatch.setattr(m, "_find_record_for_path", lambda _p: None)
    monkeypatch.setattr(git_ops, "_get_current_branch_safe", lambda p, **kwargs: "main")
    monkeypatch.setattr(
        git_ops, "classify_worktree",
        lambda *a, **k: git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.GONE),
    )
    rc = m.cmd_status_segment(_json_ns(target))
    assert rc == 0
    out = json.loads(capfd.readouterr().out)
    assert "error" in out


def test_status_segment_json_untracked_worktree_has_no_closure(monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    target = str(Path("wt-untracked").resolve())
    monkeypatch.setattr(m, "_detect_upstream_branch", lambda *a, **k: "master")
    monkeypatch.setattr(m, "_find_record_for_path", lambda _p: None)
    monkeypatch.setattr(git_ops, "_get_current_branch_safe", lambda p, **kwargs: "main")
    monkeypatch.setattr(
        git_ops, "classify_worktree",
        lambda *a, fetch=False, **k: git_ops.WorktreeStateInfo(
            state=git_ops.WorktreeState.WIP, ahead=2, fetch_requested=fetch,
        ),
    )
    rc = m.cmd_status_segment(_json_ns(target))
    assert rc == 0
    out = json.loads(capfd.readouterr().out)
    assert out["id"] is None
    assert out["state"] == "wip"
    assert out["ahead"] == 2
    assert out["closure"] is None


def test_status_segment_json_tracked_completed_matches_rendered_label(monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    target = str(Path("wt-json-completed").resolve())
    _wire(monkeypatch, target, state=git_ops.WorktreeState.COMPLETED, turns=0)
    rc = m.cmd_status_segment(_json_ns(target, fetch=True))
    assert rc == 0
    out = json.loads(capfd.readouterr().out)
    assert out["id"] == "anomalous-potato-win-20260625-221940-8e45"
    assert out["closure"]["label"] == "FINAL"


def test_status_segment_json_held_claim_surfaces_blocker(monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    rec = _record(
        worktree_path=str(Path("wt-json-claimed").resolve()),
        resources=[tracking.ResourceClaim(kind="codespace", ref="cs-1", state="active")],
    )
    target = rec.worktree_path
    _wire(monkeypatch, target, state=git_ops.WorktreeState.COMPLETED, turns=0, rec=rec)
    rc = m.cmd_status_segment(_json_ns(target, fetch=True))
    assert rc == 0
    out = json.loads(capfd.readouterr().out)
    assert out["closure"]["label"] == "MERGED"
    codes = {b["code"] for b in out["closure"]["blockers"]}
    assert "held-claims" in codes


def test_status_segment_json_cross_machine_claim_surfaces_xm_fact(monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    # The JSON status-segment path (_status_segment_json) must also carry
    # the cross-machine claim count -- separate call site from the
    # plain-text path above, so covering only that one would still leave
    # this path green even if cross_machine_claims were never threaded
    # through here.
    rec = _record(
        worktree_path=str(Path("wt-json-xm").resolve()),
        resources=[tracking.ResourceClaim(
            kind="worktree",
            ref=tracking.format_claim_ref("other-machine", "proj", "wt-child"),
            state="active")],
    )
    target = rec.worktree_path
    _wire(monkeypatch, target, state=git_ops.WorktreeState.COMPLETED, turns=0, rec=rec)
    rc = m.cmd_status_segment(_json_ns(target, fetch=True))
    assert rc == 0
    out = json.loads(capfd.readouterr().out)
    assert out["closure"]["label"] == "MERGED"
    assert out["closure"]["facts"]["open_claims"]["cross_machine_held"] == 1
    assert "XM1" in out["closure"]["compact"]


def test_status_segment_json_reports_turn_count(monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    target = str(Path("wt-json-turns").resolve())
    _wire(monkeypatch, target, state=git_ops.WorktreeState.UNUSED, turns=7)
    rc = m.cmd_status_segment(_json_ns(target))
    assert rc == 0
    out = json.loads(capfd.readouterr().out)
    assert out["turn_count"] == 7
    assert out["state"] == "convo"  # refined by session turn count


# ---------------------------------------------------------------------------
# Picker title slot: rec.title is the single read slot, with a live
# latest_summary fallback so an un-persisted worktree still reads meaningfully.
# ---------------------------------------------------------------------------

def test_worktree_to_dict_title_falls_back_to_summary() -> None:
    rec = _record(worktree_path="/w/wt", title=None)
    ctx = sessions.SessionContext()
    ctx.latest_summary[sessions._normalize_path("/w/wt")] = "Resume PushChannel E2E"
    d = m._worktree_to_dict(rec, session_ctx=ctx)
    assert d["title"] == "Resume PushChannel E2E"


def test_worktree_to_dict_title_prefers_persisted() -> None:
    rec = _record(worktree_path="/w/wt", title="Curated Title")
    ctx = sessions.SessionContext()
    ctx.latest_summary[sessions._normalize_path("/w/wt")] = "Live Summary"
    d = m._worktree_to_dict(rec, session_ctx=ctx)
    assert d["title"] == "Curated Title"


def test_worktree_to_dict_title_none_without_summary() -> None:
    rec = _record(worktree_path="/w/wt", title=None)
    d = m._worktree_to_dict(rec, session_ctx=sessions.SessionContext())
    assert not (d["title"] and d["title"] != "null")


# ---------------------------------------------------------------------------
# Picker session ownership: the durable succession journal is authoritative on
# cache-first and enriched rows; live mux/transcript metadata cannot replace it.
# ---------------------------------------------------------------------------

def _session_chain() -> list[tracking.SessionEntry]:
    return [
        tracking.SessionEntry(
            "predecessor", "2026-08-01T00:00:00",
            state="handed-off", successor="successor", pane_id="%1",
        ),
        tracking.SessionEntry(
            "successor", "2026-08-01T01:00:00",
            predecessor="predecessor", pane_id="%2",
        ),
    ]


def test_worktree_to_dict_emits_saved_head_without_session_scan() -> None:
    rec = _record(sessions=_session_chain(), head_session="successor")

    d = m._worktree_to_dict(rec)

    assert d["session_count"] == 2
    assert d["last_session_id"] == "successor"
    assert "session_head_mismatch" not in d
    row = derive.norm(d, "machine", "windows")
    assert row["sessionless"] is False
    assert row["last_session_id"] == "successor"
    assert row["session_head_mismatch"] is False


def test_worktree_to_dict_keeps_head_over_newer_transcript_and_mux() -> None:
    rec = _record(
        worktree_path="/w/wt",
        sessions=_session_chain(),
        head_session="successor",
    )
    ctx = sessions.SessionContext()
    norm = sessions._normalize_path(rec.worktree_path)
    ctx.session_count[norm] = 1
    ctx.last_session_id[norm] = "predecessor"

    d = m._worktree_to_dict(
        rec,
        session_ctx=ctx,
        mux_info=sessions.MuxInfo(exists=True, clients=0),
    )

    assert d["session_count"] == 2
    assert d["last_session_id"] == "successor"
    assert d["mux_session"] is True
    # #3307 Phase 7 (dotfiles#1298): the head still wins (unchanged, above),
    # but the disagreement with the on-disk scan is now a surfaced warning.
    assert d["session_head_mismatch"] is True
    assert d["session_head_mismatch_scanned_id"] == "predecessor"
    row = derive.norm(d, "machine", "windows")
    assert row["session_head_mismatch"] is True
    assert row["session_head_mismatch_scanned_id"] == "predecessor"


def test_worktree_to_dict_no_mismatch_when_scan_agrees_with_head() -> None:
    rec = _record(
        worktree_path="/w/wt",
        sessions=_session_chain(),
        head_session="successor",
    )
    ctx = sessions.SessionContext()
    norm = sessions._normalize_path(rec.worktree_path)
    ctx.session_count[norm] = 1
    ctx.last_session_id[norm] = "successor"

    d = m._worktree_to_dict(rec, session_ctx=ctx)

    assert d["last_session_id"] == "successor"
    assert "session_head_mismatch" not in d
    assert "session_head_mismatch_scanned_id" not in d


def test_worktree_to_dict_does_not_resurrect_concluded_session() -> None:
    rec = _record(
        worktree_path="/w/wt",
        sessions=[
            tracking.SessionEntry(
                "finished", "2026-08-01T00:00:00", state="concluded",
            ),
        ],
        head_session="finished",
    )
    ctx = sessions.SessionContext()
    norm = sessions._normalize_path(rec.worktree_path)
    ctx.session_count[norm] = 1
    ctx.last_session_id[norm] = "finished"

    d = m._worktree_to_dict(rec, session_ctx=ctx)

    assert d["session_count"] == 1
    assert "last_session_id" not in d


# ---------------------------------------------------------------------------
# #93: bare (un-muxed) orphan flag exposure (list --json / streaming path -> the
# Picker marks the row, including over SSH).
# ---------------------------------------------------------------------------

def test_worktree_to_dict_flags_bare_orphan_when_in_set() -> None:
    rec = _record(worktree_id="wtA", worktree_path="/w/wtA")
    d = m._worktree_to_dict(rec, bare_orphan_wts={"wtA"})
    assert d.get("session_bare_orphan") is True


def test_worktree_to_dict_omits_bare_orphan_when_not_orphan() -> None:
    rec = _record(worktree_id="wtA", worktree_path="/w/wtA")
    # Lean dict: the field is absent (not False) when the worktree is not an
    # orphan, so a stale remote/list consumer sees nothing new.
    assert "session_bare_orphan" not in m._worktree_to_dict(
        rec, bare_orphan_wts={"other"})
    assert "session_bare_orphan" not in m._worktree_to_dict(
        rec, bare_orphan_wts=None)


# ---------------------------------------------------------------------------
# status-updater title persistence: the daemon that already resolves the
# title each tick lands it in rec.title (the Picker's slot).
# ---------------------------------------------------------------------------

def _wire_persist(
    monkeypatch: pytest.MonkeyPatch, target: str, *,
    rec: tracking.WorktreeRecord, summary: str | None,
) -> list[str | None]:
    info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNUSED)
    monkeypatch.setattr(m, "_detect_upstream_branch", lambda *a, **k: "master")
    monkeypatch.setattr(m, "_find_record_for_path", lambda _p: rec)
    monkeypatch.setattr(git_ops, "classify_worktree", lambda *a, **k: info)
    monkeypatch.setattr(worktree_git_facts, "apply_tracking_override", lambda r, i: i)
    ctx = sessions.SessionContext()
    if summary is not None:
        ctx.latest_summary[sessions._normalize_path(target)] = summary
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda recs: ctx)
    saved: list[str | None] = []
    monkeypatch.setattr(
        tracking, "save_record", lambda r, *a, **k: saved.append(r.title)
    )
    return saved


def test_updater_persists_summary_into_title(monkeypatch: pytest.MonkeyPatch) -> None:
    target = str(Path("wt-persist").resolve())
    rec = _record(worktree_path=target, title=None, status="active")
    saved = _wire_persist(monkeypatch, target, rec=rec,
                          summary="Investigate Agent-Bridge")
    m._render_status_segment(target, persist_title=True)
    assert rec.title == "Investigate Agent-Bridge"
    assert saved == ["Investigate Agent-Bridge"]


def test_updater_does_not_clobber_finalized_title(monkeypatch: pytest.MonkeyPatch) -> None:
    target = str(Path("wt-final").resolve())
    rec = _record(worktree_path=target, title="Curated PR Title",
                  status="finalized")
    saved = _wire_persist(monkeypatch, target, rec=rec, summary="Live Summary")
    m._render_status_segment(target, persist_title=True)
    assert rec.title == "Curated PR Title"
    assert saved == []


def test_updater_does_not_clobber_agent_asserted_title(monkeypatch: pytest.MonkeyPatch) -> None:
    # An agent-asserted title (`status --title`, title_asserted=True) is
    # authoritative: the per-tick persist must NOT overwrite it with the live
    # session summary, and the segment renders the asserted title. This is the
    # fix for the "mux bar reverts to the session summary" bug.
    target = str(Path("wt-asserted").resolve())
    rec = _record(worktree_path=target, title="Agent-Set Headline",
                  status="active", title_asserted=True)
    saved = _wire_persist(monkeypatch, target, rec=rec, summary="Live Summary")
    seg = m._render_status_segment(target, persist_title=True, plain=True)
    assert rec.title == "Agent-Set Headline"   # not clobbered
    assert saved == []                          # no write at all
    assert "Agent-Set Headline" in seg          # displayed


def test_updater_persists_when_title_not_asserted(monkeypatch: pytest.MonkeyPatch) -> None:
    # Control: with title_asserted False (auto-derived), the persist still lands
    # the session summary as before -- the guard is scoped to asserted titles.
    target = str(Path("wt-notasserted").resolve())
    rec = _record(worktree_path=target, title=None, status="active",
                  title_asserted=False)
    saved = _wire_persist(monkeypatch, target, rec=rec, summary="Derived Title")
    m._render_status_segment(target, persist_title=True)
    assert rec.title == "Derived Title"
    assert saved == ["Derived Title"]


def test_updater_title_persist_is_noop_when_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    target = str(Path("wt-same").resolve())
    rec = _record(worktree_path=target, title="Investigate X", status="active")
    saved = _wire_persist(monkeypatch, target, rec=rec, summary="Investigate X")
    m._render_status_segment(target, persist_title=True)
    assert saved == []


def test_render_without_persist_flag_never_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    target = str(Path("wt-readonly").resolve())
    rec = _record(worktree_path=target, title=None, status="active")
    saved = _wire_persist(monkeypatch, target, rec=rec, summary="Live Summary")
    m._render_status_segment(target)  # persist_title defaults False
    assert saved == []
    assert rec.title is None
