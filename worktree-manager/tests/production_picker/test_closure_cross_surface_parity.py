"""Cross-surface closure-descriptor parity (worktree-finality-and-obligations
Phase 1): ONE real fixture -- a genuine ``WorktreeRecord`` plus a genuine
``WorktreeStateInfo`` -- run through agent-worktrees' own list-JSON row
builder (``_worktree_to_dict``), its mux status segment
(``cmd_status_segment`` / ``_render_status_segment``), and the production
Picker's ``derive.norm`` (fed the exact ``closure`` payload list JSON would
serialize), must all report the identical label/compact/marker facts.

Every existing per-surface test (``test_closure_descriptor_wiring.py``,
``test_status_segment.py``, ``test_status_markers.py``,
``test_prune_shim.py``) proves its own surface is individually well-formed
against either a real fixture or a hand-typed payload -- none of them prove
that TWO surfaces, given the SAME underlying facts, actually agree. That is
the specific gap this Phase 1 Plan bullet ("assert the same expected compact
token, semantic style, blocker counts, and prune verdict across list JSON,
mux rendering, and Picker derivation") calls out. This lives under
worktree-manager's test suite (not agent-worktrees' own) because only this
package's conftest (``ensure_engine_runtime``) puts a real ``agent_worktrees``
on ``sys.path`` for tests to import both sides.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import __main__ as m
from agent_worktrees import git_ops, sessions, tracking, worktree_git_facts
from agent_worktrees.picker_support import derive as engine_derive

from worktree_manager.production_picker.picker_tui import data_local, derive


@pytest.fixture(autouse=True)
def confirmed_fixture_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_worktrees.finalized_checkout.matches", lambda record: True)


def _rec(**kw: Any) -> tracking.WorktreeRecord:
    base: dict[str, Any] = {
        "worktree_id": "wt-parity", "branch": "worktree/wt-parity",
        "worktree_path": str(Path("wt-parity").resolve()), "repo": "owner/repo",
        "machine": "host", "platform": "wsl", "started_at": "2026-06-01T10:00:00",
        "last_resumed_at": "2026-06-01T10:00:00", "resume_count": 0, "title": None,
        "status": "finalized", "completed_at": None,
    }
    base.update(kw)
    return tracking.WorktreeRecord(**base)


def _wire_mux(
    monkeypatch: pytest.MonkeyPatch, rec: tracking.WorktreeRecord, *,
    state: git_ops.WorktreeState, fetch_requested: bool,
) -> argparse.Namespace:
    """Mirror ``test_status_segment.py``'s ``_wire`` helper so the mux
    surface is driven through its own real, unmodified code path (not a
    re-derivation) against the SAME record."""
    target = rec.worktree_path
    info = git_ops.WorktreeStateInfo(state=state)
    monkeypatch.setattr(m, "_detect_upstream_branch", lambda *a, **k: "main")
    monkeypatch.setattr(m, "_find_record_for_path", lambda _p: rec)
    monkeypatch.setattr(
        git_ops, "classify_worktree",
        lambda *a, fetch=False, **k: dataclasses.replace(
            info, fetch_requested=fetch,
        ),
    )
    monkeypatch.setattr(worktree_git_facts, "apply_tracking_override", lambda r, i: i)
    monkeypatch.setattr(sessions, "scan_sessions_fast",
                        lambda recs: sessions.SessionContext())
    return argparse.Namespace(
        path=target, fetch=fetch_requested, plain=True, no_title=True)


def _picker_row_for(closure: dict[str, Any], worktree_id: str = "wt-parity") -> dict[str, Any]:
    return derive.norm(
        {"id": worktree_id, "status": "finalized", "state": "completed",
         "closure": closure},
        "host", "wsl",
    )


def test_clean_completed_record_reports_final_on_every_surface(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    rec = _rec()
    info = git_ops.WorktreeStateInfo(
        state=git_ops.WorktreeState.COMPLETED, fetch_requested=True)

    # Surface 1: list JSON.
    row = m._worktree_to_dict(rec, state_info=info)
    closure = row["closure"]
    assert closure["label"] == "FINAL"
    assert closure["compact"] == "FINAL"

    # Surface 2: the mux status segment, driven through its own real,
    # unmodified rendering path against the identical record.
    ns = _wire_mux(monkeypatch, rec, state=git_ops.WorktreeState.COMPLETED,
                   fetch_requested=True)
    rc = m.cmd_status_segment(ns)
    assert rc == 0
    mux_out = capsys.readouterr().out
    assert "FINAL" in mux_out
    assert "MERGED" not in mux_out

    # Surface 3: the production Picker, fed the EXACT closure payload list
    # JSON serialized above (the shape agent-bridge's crawl actually
    # carries cross-machine).
    picker_row = _picker_row_for(closure)
    assert picker_row["state"] == "FINAL"
    assert picker_row["status_markers"] == ""


def test_held_claim_and_open_follow_up_agree_on_merged_with_markers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    rec = _rec(
        resources=[
            tracking.ResourceClaim(kind="codespace", ref="cs-1", state="active"),
        ],
        follow_up=True,
    )
    info = git_ops.WorktreeStateInfo(
        state=git_ops.WorktreeState.COMPLETED, fetch_requested=True)

    # Surface 1: list JSON.
    row = m._worktree_to_dict(rec, state_info=info)
    closure = row["closure"]
    assert closure["label"] == "MERGED"
    assert closure["claims"] == {"held": 1}
    assert closure["follow_ups"] == {"open": 1}
    assert {"code": "held-claims", "count": 1} in closure["blockers"]

    # Surface 2: the mux status segment -- same held-claim/follow-up markers
    # must appear in its rendered text, not just list JSON's structured
    # fields.
    ns = _wire_mux(monkeypatch, rec, state=git_ops.WorktreeState.COMPLETED,
                   fetch_requested=True)
    rc = m.cmd_status_segment(ns)
    assert rc == 0
    mux_out = capsys.readouterr().out
    assert "MERGED" in mux_out
    assert "C1" in mux_out
    assert "F1" in mux_out
    assert "FINAL" not in mux_out

    # Surface 3: the production Picker, fed list JSON's own closure payload.
    picker_row = _picker_row_for(closure)
    assert picker_row["state"] == "MERGED"
    assert picker_row["status_markers"] == "C1 F1"


def test_style_metadata_agrees_between_list_json_and_picker(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Validation Plan "Parity": beyond the label/marker checks above, the
    descriptor's semantic ``style`` (list JSON's `closure["style"]`) must
    match the Picker's own `state_style` field for the SAME fixture -- not
    just an equivalent-looking label."""
    rec = _rec(
        resources=[
            tracking.ResourceClaim(kind="codespace", ref="cs-1", state="active"),
        ],
    )
    info = git_ops.WorktreeStateInfo(
        state=git_ops.WorktreeState.COMPLETED, fetch_requested=True)
    row = m._worktree_to_dict(rec, state_info=info)
    closure = row["closure"]
    assert closure["label"] == "MERGED"
    assert closure["style"] == "merged-blocked"

    picker_row = _picker_row_for(closure)
    assert picker_row["state"] == closure["label"]
    assert picker_row["state_style"] == closure["style"]

    # And the clean/FINAL fixture from the first test above: style "final"
    # agrees too.
    clean_rec = _rec()
    clean_info = git_ops.WorktreeStateInfo(
        state=git_ops.WorktreeState.COMPLETED, fetch_requested=True)
    clean_row = m._worktree_to_dict(clean_rec, state_info=clean_info)
    clean_closure = clean_row["closure"]
    assert clean_closure["style"] == "final"
    clean_picker_row = _picker_row_for(clean_closure)
    assert clean_picker_row["state_style"] == clean_closure["style"]


def test_cached_evidence_never_upgrades_to_final_on_any_surface(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """design.md's destructive-freshness rule: a fetch-free (cached) poll of
    a COMPLETED worktree must render MERGED, never FINAL, on every surface --
    not just list JSON, which is the only one most existing tests check."""
    rec = _rec(status="active")
    info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED)

    row = m._worktree_to_dict(rec, state_info=info)
    closure = row["closure"]
    assert closure["label"] == "MERGED"

    ns = _wire_mux(monkeypatch, rec, state=git_ops.WorktreeState.COMPLETED,
                   fetch_requested=False)
    rc = m.cmd_status_segment(ns)
    assert rc == 0
    mux_out = capsys.readouterr().out
    assert "MERGED" in mux_out
    assert "FINAL" not in mux_out

    picker_row = _picker_row_for(closure)
    assert picker_row["state"] == "MERGED"


@pytest.mark.parametrize(("git_state", "pr_state", "number", "expected"), [
    ("wip", None, None, "WIP"),
    ("wip", "creating", None, "WIP"),
    ("wip", "open", 17, "PR"),
    ("wip", "closed", 17, "WIP"),
    ("dirty", "open", 17, "PR"),
    ("unused", "open", 17, "PR"),
    ("unused", "merged", 17, "FINAL"),
])
def test_own_pr_lifecycle_agrees_across_surfaces(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    git_state: str, pr_state: str | None, number: int | None, expected: str,
) -> None:
    prs = [tracking.PRRecord(state=pr_state, branch="pr/topic", number=number)] if pr_state else []
    rec = _rec(status="active", prs=prs)
    state = git_ops.WorktreeState(git_state)
    info = git_ops.WorktreeStateInfo(state=state, fetch_requested=True)
    row = m._worktree_to_dict(rec, state_info=info)
    assert row["state"] == git_state
    assert row["closure"]["display"]["label"] == expected
    assert row["closure"].get("downstream_obligations") is None
    if expected == "PR":
        assert row["closure"]["action"]["disposition"] != "safe"

    ns = _wire_mux(monkeypatch, rec, state=state, fetch_requested=True)
    assert m.cmd_status_segment(ns) == 0
    assert capsys.readouterr().out.lstrip("[").split(" ", 1)[0].rstrip("]\n") == expected
    picker_row = derive.norm(row, "host", "wsl")
    assert picker_row["state"] == expected
    if expected == "PR":
        assert picker_row["state_style"] == "pr"
        row["session_lock_live"] = True
        live_row = derive.norm(row, "host", "wsl")
        assert live_row["state"] == "PR"
        assert derive.bucket([live_row]) == ([live_row], [], [])
        engine_row = engine_derive.norm(row, "host", "wsl")
        assert engine_row["state"] == "PR"
        assert engine_derive.bucket([engine_row]) == ([engine_row], [], [])
        row.pop("closure")
        assert derive.norm(row, "host", "wsl")["state"] == "PR"
        cached_engine_row = engine_derive.norm(row, "host", "wsl")
        assert cached_engine_row["state"] == "PR"
        assert engine_derive.bucket([cached_engine_row]) == ([cached_engine_row], [], [])


@pytest.mark.parametrize(("pr_state", "expected"), [("closed", "UNUSED"), ("merged", "MERGED")])
def test_picker_reconcile_recomputes_publication_display(pr_state: str, expected: str) -> None:
    rec = _rec(status="active")
    row = m._worktree_to_dict(rec, state_info=git_ops.WorktreeStateInfo(git_ops.WorktreeState.UNUSED))
    assert derive.norm(row, "host", "wsl")["state"] == "UNUSED"
    opened_pr = {"number": 17, "state": "open"}
    data_local._stamp_from_raw(None, row, {"pr": opened_pr, "prs": [opened_pr], "pr_count": 1})
    assert row["closure"]["display"]["label"] == "UNUSED"
    assert derive.norm(row, "host", "wsl")["state"] == "PR"

    rec.prs = [tracking.PRRecord(state="open", branch="pr/topic", number=17)]
    row = m._worktree_to_dict(rec, state_info=git_ops.WorktreeStateInfo(git_ops.WorktreeState.UNUSED))
    confirmed_pr = {"number": 17, "state": pr_state}
    data_local._stamp_from_raw(None, row, {"pr": confirmed_pr, "prs": [confirmed_pr], "pr_count": 1})
    assert row["closure"]["display"]["label"] == "PR"
    normalized = derive.norm(row, "host", "wsl")
    assert normalized["state"] == expected
    assert normalized["state_style"] is None


def test_picker_reconcile_does_not_promote_a_drifted_checkout() -> None:
    rec = _rec(status="active")
    row = m._worktree_to_dict(rec, state_info=git_ops.WorktreeStateInfo(
        git_ops.WorktreeState.WIP, branch_drift=True, current_branch="topic",
    ))
    opened_pr = {"number": 17, "state": "open"}
    data_local._stamp_from_raw(None, row, {"pr": opened_pr, "prs": [opened_pr], "pr_count": 1})
    assert derive.norm(row, "host", "wsl")["state"] == "WIP"


@pytest.mark.parametrize(("state", "expected"), [("unused", "MERGED"), ("convo", "MERGED"), ("wip", "WIP")])
def test_descriptor_free_merged_pr_preserves_landed_display(state: str, expected: str) -> None:
    rec = _rec(status="active", prs=[tracking.PRRecord(state="merged", branch="pr/topic", number=17)])
    row = m._worktree_to_dict(rec)
    row["state"] = state
    for picker in (derive, engine_derive):
        normalized = picker.norm(row, "host", "wsl")
        assert normalized["state"] == expected


@pytest.mark.parametrize(("child_state", "expected"), [
    ("dirty", "DIRTY*"), ("wip", "WIP*"), ("unknown", "MERGED*"),
])
@pytest.mark.parametrize("state", [git_ops.WorktreeState.UNUSED, git_ops.WorktreeState.COMPLETED])
def test_landed_pr_keeps_downstream_source_warning(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    child_state: str, expected: str, state: git_ops.WorktreeState,
) -> None:
    rec = _rec(
        status="active", prs=[tracking.PRRecord(state="merged", branch="pr/topic", number=17)],
        resources=[tracking.ResourceClaim(kind="worktree", ref="host/example/child", state="active")],
    )
    child = _rec(worktree_id="child", repo="example", status="active", git_state=child_state)
    monkeypatch.setattr(tracking, "load_record_by_id", lambda *a, **k: child)
    row = m._worktree_to_dict(rec, state_info=git_ops.WorktreeStateInfo(state, fetch_requested=True))
    assert row["closure"]["display"]["aggregate"]["label"] == expected
    assert derive.norm(row, "host", "wsl")["state"] == expected
    assert engine_derive.norm(row, "host", "wsl")["state"] == expected
    assert m.cmd_status_segment(_wire_mux(monkeypatch, rec, state=state, fetch_requested=True)) == 0
    assert capsys.readouterr().out.startswith(f"[{expected} C1")

    rec.prs[0].state = "open"
    row = m._worktree_to_dict(rec, state_info=git_ops.WorktreeStateInfo(state))
    assert derive.norm(row, "host", "wsl")["state"] == "PR"
    merged_pr = {"number": 17, "state": "merged"}
    data_local._stamp_from_raw(None, row, {"pr": merged_pr, "prs": [merged_pr], "pr_count": 1})
    normalized = derive.norm(row, "host", "wsl")
    assert normalized["state"] == expected
    assert "C1" in normalized["status_markers"]


def test_explicit_finalize_is_stable_across_cached_surfaces_and_attached_shell(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    rec = _rec(resources=[
        tracking.ResourceClaim(kind="session", ref="host/owner/wt-parity#s", state="at-rest"),
    ])
    info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED)
    for _ in range(3):
        row = m._worktree_to_dict(rec, state_info=info)
        closure = row["closure"]
        assert closure["action"]["disposition"] == "blocked"
        assert closure["closure"]["final"] is False
        ns = _wire_mux(monkeypatch, rec, state=git_ops.WorktreeState.COMPLETED,
                       fetch_requested=False)
        assert m.cmd_status_segment(ns) == 0
        assert capsys.readouterr().out.strip() == "[FINAL]"
        picker_row = derive.norm(
            {**row, "mux_session": True, "mux_attached": True, "session_lock_live": True},
            "host", "wsl",
        )
        assert picker_row["state"] == "FINAL"
        assert picker_row["state_style"] == "final"
        assert picker_row["status_markers"] == ""
    rec.status = "active"
    reopened = m._worktree_to_dict(rec, state_info=info)
    assert derive.norm(
        {**reopened, "session_lock_live": True}, "host", "wsl",
    )["state"] == "ACTIVE"


def test_truncated_finalized_display_never_overrides_live_picker() -> None:
    from worktree_manager.production_picker import prune

    rec = _rec()
    row = m._worktree_to_dict(
        rec, state_info=git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED),
    )
    del row["closure"]["display"]["settled_sessions"]
    assert not prune.interpret_descriptor_payload(row["closure"])["supported"]
    assert derive.norm({**row, "session_lock_live": True}, "host", "wsl")["state"] == "ACTIVE"


def test_unknown_finalized_checkout_does_not_render_as_merged(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    rec = _rec()
    state = git_ops.WorktreeState.UNKNOWN
    row = m._worktree_to_dict(rec, state_info=git_ops.WorktreeStateInfo(state=state))
    assert row["closure"]["display"]["label"] == "UNKNOWN"
    assert derive.norm(row, "host", "wsl")["state"] == "?"
    assert m.cmd_status_segment(_wire_mux(monkeypatch, rec, state=state, fetch_requested=False)) == 0
    assert capsys.readouterr().out.startswith("[UNKNOWN ")


def test_native_picker_rebuilds_when_own_pr_session_moves_sections() -> None:
    from worktree_manager.production_picker.picker_tui.engine import PickerApp, PickerScreen

    raw: dict[str, Any] = {
        "id": "wt-parity", "title": "Open PR", "status": "active", "state": "wip",
        "started_at": "2026-06-01T10:00:00", "turn_count": 1, "last_session_id": "session",
        "closure": m._worktree_to_dict(
            _rec(status="active", prs=[tracking.PRRecord(state="open", number=17)]),
            state_info=git_ops.WorktreeStateInfo(git_ops.WorktreeState.WIP),
        )["closure"],
    }

    async def run() -> None:
        local = ("host", "wsl")
        src = SimpleNamespace(
            LOCAL=local, LOCAL_LABEL="host",
            machines=lambda: [("host wsl", *local, True)],
            bucket=derive.bucket, for_machine=derive.for_machine,
            load=lambda: [derive.norm(raw, *local)],
        )
        app: Any = PickerApp(src, live=False)
        async with app.run_test(size=(118, 40)) as pilot:
            scr: Any = app.query_one(PickerScreen)
            scr.machine_idx = scr.local_index()
            await pilot.pause()
            native = scr.query_one("#nf-body-data")
            rid = scr._row_key(scr.data[0])
            original_rebuild = native._rebuild
            rebuilds = []

            def rebuild() -> None:
                rebuilds.append(1)
                original_rebuild()

            object.__setattr__(native, "_rebuild", rebuild)
            try:
                for live in (True, False):
                    start = len(rebuilds)
                    raw["session_lock_live"] = live
                    scr.data[0] = derive.norm(raw, *local)
                    assert scr.data[0]["state"] == "PR"
                    native.refresh_data()
                    assert len(rebuilds) == start + 1
                    _cols, sections = scr.current_list_visible()
                    assert next(label for label, rows in sections
                                if any(scr._row_key(row) == rid for row in rows)) == (
                                    "Active" if live else "Recent"
                                )
            finally:
                object.__setattr__(native, "_rebuild", original_rebuild)

    asyncio.run(run())


def test_descriptor_interpreters_share_acceptance_contract() -> None:
    import copy
    from agent_worktrees.closure_descriptor import interpret_descriptor_payload as canonical_interpret
    from worktree_manager.production_picker import prune as manager

    payload = m._worktree_to_dict(
        _rec(), state_info=git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED),
    )["closure"]
    variants: list[dict[str, Any] | None] = [None, {}, payload]
    for key in ("settled_sessions", "finalized", "compact"):
        altered = copy.deepcopy(payload)
        del altered["display"][key]
        variants.append(altered)
    for drift in (False, True, "unknown"):
        altered = copy.deepcopy(payload)
        altered["git"]["branch_drift"] = drift
        variants.append(altered)
    for candidate in variants:
        assert canonical_interpret(candidate) == manager.interpret_descriptor_payload(candidate)
