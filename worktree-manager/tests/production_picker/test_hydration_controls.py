"""Worktree Manager UI consumer tests for reversible checkout dehydration (#13785)."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from textual.app import App, ComposeResult

from worktree_manager import engine_client
from worktree_manager.production_picker.picker_tui import (
    derive,
    hydration_controls,
    hydration_display,
    maintenance,
)
from worktree_manager.production_picker.picker_tui.engine_dialogs import SubMenuScreen
from worktree_manager.production_picker.picker_tui.engine_helpers import LIST_SPECS, fit, row_text
from worktree_manager.production_picker.picker_tui.engine_legend import LegendScreen
from worktree_manager.production_picker.picker_tui.engine_worktree_actions import (
    PickerScreenWorktreeActionsMixin,
)
from worktree_manager.production_picker.picker_tui.worktree_details_screen import WtDetailsScreen


def _raw_row(
    wt_id: str = "sample-win-20261228-100000-abcd",
    *,
    state: str = "dehydrated",
    status: str = "active",
    turn_count: int = 0,
    cleanup_bucket: str | None = "dehydrated",
    hydration: dict[str, Any] | None = None,
    closure: dict[str, Any] | None = None,
    pr: dict[str, Any] | None = None,
    last_session_id: str | None = "sess-1",
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": wt_id,
        "branch": f"worktree/{wt_id}",
        "path": f"C:/worktrees/{wt_id}",
        "repo": "sample",
        "status": status,
        "state": state,
        "turn_count": turn_count,
        "session_count": 1 if last_session_id else 0,
        "last_session_id": last_session_id,
        "title": "Hydration test row",
    }
    if cleanup_bucket is not None:
        row["cleanup_bucket"] = cleanup_bucket
    if hydration is not None:
        row["hydration"] = hydration
    if closure is not None:
        row["closure"] = closure
    if pr is not None:
        row["pr"] = pr
    return row


def _final_closure(label: str = "FINAL") -> dict[str, Any]:
    from worktree_manager.production_picker import prune

    is_final = label == "FINAL"
    compact = label if is_final else f"{label} F1"
    style = "final" if is_final else "merged-blocked"
    return {
        "version": prune.DESCRIPTOR_VERSION,
        "label": label,
        "style": style,
        "compact": compact,
        "closure": {"final": is_final},
        "action": {"disposition": "safe" if is_final else "review"},
        "claims": {"held": 0},
        "follow_ups": {"open": 0 if is_final else 1},
    }


def _phase5_caps() -> dict[str, Any]:
    return hydration_controls.parse_capabilities({
        "schema": hydration_controls.HYDRATION_CAPABILITY_SCHEMA,
        "version": 1,
        "operations": [
            "dehydrate", "rehydrate", "reconcile", "recover", "release-recovery-hold",
            "hold", "clear-hold", "policy", "set-mode",
        ],
        "automatic": True,
        "entry_hydration": True,
        "holds": True,
        "policy_control": True,
        "list_projection": True,
    })


def test_dehydrated_state_display_suffixes_and_non_gone_classification() -> None:
    # CONVO (D): unused base_state with conversation turns.
    convo = derive.norm(
        _raw_row(turn_count=4, hydration={"state": "dehydrated", "stage": "dehydrated", "base_state": "unused"}),
        "cloud4", "Win",
    )
    assert convo["state"] == "CONVO"
    assert convo["state_display"] == "CONVO (D)"
    assert convo["dehydrated"] is True
    assert convo["cleanup_bucket"] == "dehydrated"
    assert convo["ff_eligible"] is False
    assert convo["sync_eligible"] is False
    assert derive.BUCKET_DISPO["dehydrated"] == "UNSAFE"
    cleanable: Any = PickerScreenWorktreeActionsMixin._cleanable
    assert cleanable(convo) is False

    # WIP (D): unpushed commits, even if durable status was previously finalized (stamp-reopened).
    wip = derive.norm(
        _raw_row(
            status="finalized",
            closure=_final_closure("FINAL"),
            hydration={"state": "dehydrated", "stage": "dehydrated", "base_state": "wip"},
        ),
        "cloud4", "Win",
    )
    assert wip["state"] == "WIP"
    assert wip["state_display"] == "WIP (D)"

    # MERGED (D) and FINAL (D): respect closure descriptor, never blindly FINAL.
    merged = derive.norm(
        _raw_row(
            status="finalized",
            closure=_final_closure("MERGED"),
            hydration={"state": "dehydrated", "stage": "dehydrated", "base_state": "completed"},
        ),
        "cloud4", "Win",
    )
    assert merged["state"] == "MERGED"
    assert merged["state_display"] == "MERGED (D)"

    final = derive.norm(
        _raw_row(
            status="finalized",
            closure=_final_closure("FINAL"),
            hydration={"state": "dehydrated", "stage": "dehydrated", "base_state": "completed"},
        ),
        "cloud4", "Win",
    )
    assert final["state"] == "FINAL"
    assert final["state_display"] == "FINAL (D)"

    # Older Phase 3/4 provider with state="dehydrated" and no hydration.base_state:
    # never classified as GONE or falsely FINAL/MERGED.
    legacy = derive.norm(_raw_row(cleanup_bucket=None, hydration=None), "cloud4", "Win")
    assert legacy["state"] == "DEHYDRATED"
    assert legacy["state_display"] == "DEHYDRATED"
    assert legacy["cleanup_bucket"] == "dehydrated"

    # Bucket grouping keeps WIP/CONVO in Recent and MERGED/FINAL in Completed.
    active, recent, completed = derive.bucket([convo, wip, merged, final, legacy])
    assert active == []
    assert {r["state_display"] for r in recent} == {"CONVO (D)", "WIP (D)", "DEHYDRATED"}
    assert {r["state_display"] for r in completed} == {"MERGED (D)", "FINAL (D)"}

    # Row rendering fits "MERGED (D)" without truncation in LIST_SPECS.
    cols = fit(LIST_SPECS, 100, "__no_flex__", 0)
    rendered = row_text(merged, cols, 100, selected=False).plain
    assert "MERGED (D)" in rendered


def test_interrupted_transitions_and_holds_render_in_row_details_header_and_legend() -> None:
    interrupted = derive.norm(
        _raw_row(
            hydration={"state": "rehydrating", "stage": "rehydrating", "base_state": "wip"},
        ),
        "cloud4", "Win",
    )
    assert interrupted["state_display"] == "WIP (D…)"
    assert interrupted["hydration_interrupted"] is True
    assert interrupted["hydration_needs_attention"] is True

    held_catalog = derive.norm(
        _raw_row(
            hydration={
                "state": "hold",
                "catalog_error": "corrupt snapshot json",
                "hold": {"reason": "keep local cache warm", "set_at": "2026-12-28T10:00:00Z"},
            },
        ),
        "cloud4", "Win",
    )
    assert held_catalog["state_display"] == "DEHYD (D!)"
    details = WtDetailsScreen(held_catalog)._body().plain
    assert "DEHYD (D!)" in details
    assert "corrupt snapshot json" in details
    assert "keep local cache warm" in details

    submenu = SubMenuScreen(held_catalog, ["Reconcile hydration", "View details"])
    header = submenu._header().plain
    assert "DEHYD (D!)" in header
    assert "keep local cache warm" in header

    legend = LegendScreen()._body().plain
    assert "(D)" in legend and "(D…)" in legend and "(D!)" in legend


def test_capability_discovery_gating_older_provider_refusal_and_ordinary_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hydration_controls.clear_capability_cache()
    phase5 = _phase5_caps()
    phase4 = hydration_controls.parse_capabilities({
        "schema": hydration_controls.HYDRATION_CAPABILITY_SCHEMA,
        "version": 1,
        "operations": ["dehydrate", "rehydrate", "reconcile"],
        "entry_hydration": True,
    })
    old_provider = hydration_controls.parse_capabilities({"ok": False, "error": "unrecognized arguments"})

    # Hydrated stopped worktree: Phase 5 shows Dehydrate, Hold dehydration, Policy;
    # Phase 4 shows Dehydrate only; old provider hides all hydration verbs.
    hydrated = derive.norm(
        _raw_row(state="wip", cleanup_bucket="wip", hydration=None), "cloud4", "Win",
    )
    assert hydration_controls.hydration_menu_verbs(hydrated, phase5) == [
        "Dehydrate", "Hold dehydration", "Dehydration policy…",
    ]
    assert hydration_controls.hydration_menu_verbs(hydrated, phase4) == ["Dehydrate"]
    assert hydration_controls.hydration_menu_verbs(hydrated, old_provider) == []
    # Older provider retains existing hydrated behavior.
    assert hydration_controls.check_dehydrated_entry(SimpleNamespace(real_ops=True), hydrated, "Resume") is None

    # Hydrated worktree with an active hold offers Clear dehydration hold;
    # manual Dehydrate still delegates to provider (no override flag).
    held = derive.norm(
        _raw_row(
            state="wip", cleanup_bucket="wip",
            hydration={"state": "hydrated", "hold": {"reason": "active repro"}},
        ),
        "cloud4", "Win",
    )
    assert "Clear dehydration hold" in hydration_controls.hydration_menu_verbs(held, phase5)

    # Dehydrated worktree still offers ordinary Resume (hydrates even in manual mode),
    # offers Rehydrate (never Dehydrate), and refuses Resume honestly on an old provider.
    dehydrated = derive.norm(
        _raw_row(hydration={"state": "dehydrated", "stage": "dehydrated", "base_state": "wip"}),
        "cloud4", "Win",
    )
    assert "Resume" in PickerScreenWorktreeActionsMixin._session_action_verbs(dehydrated)
    assert "Cleanup" not in PickerScreenWorktreeActionsMixin._session_action_verbs(dehydrated)
    assert hydration_controls.hydration_menu_verbs(dehydrated, phase5) == [
        "Rehydrate", "Hold dehydration", "Dehydration policy…",
    ]
    dehydrated["_hydration_capabilities"] = phase5
    assert hydration_controls.check_dehydrated_entry(SimpleNamespace(real_ops=True), dehydrated, "Resume") is None
    dehydrated["_hydration_capabilities"] = old_provider
    refusal = hydration_controls.check_dehydrated_entry(SimpleNamespace(real_ops=True), dehydrated, "Resume")
    assert refusal is not None and "does not support rehydrating dehydrated checkouts" in refusal

    # Interrupted dehydrated worktree offers Reconcile hydration.
    interrupted = derive.norm(
        _raw_row(hydration={"state": "removing", "stage": "removing", "base_state": "wip"}),
        "cloud4", "Win",
    )
    assert "Reconcile hydration" in hydration_controls.hydration_menu_verbs(interrupted, phase5)

    # Finalize blocker explains dehydrated checkouts cleanly.
    blocker = maintenance._finalize_blocker(dehydrated)
    assert blocker is not None and "rehydrate" in blocker.lower()


def test_run_hydration_op_local_remote_and_hold_refusal_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hydration_controls.clear_capability_cache()
    calls: list[list[str]] = []

    def _fake_run_json(project: str, args: list[str], **_kwargs: Any) -> dict[str, Any]:
        calls.append(list(args))
        if args == ["dehydrate", "--capabilities"]:
            return {
                "schema": hydration_controls.HYDRATION_CAPABILITY_SCHEMA,
                "version": 1,
                "operations": ["dehydrate", "rehydrate", "reconcile", "hold", "clear-hold", "policy", "set-mode"],
                "entry_hydration": True,
                "holds": True,
                "policy_control": True,
            }
        if args[0] == "dehydrate":
            return {
                "complete": False,
                "code": "dehydration-hold",
                "error": "dehydration hold active: keeping build cache",
                "hold": {"reason": "keeping build cache"},
            }
        if args[:2] == ["hydration", "--hold"]:
            reason_arg = next((a.split("=", 1)[1] for a in args if a.startswith("--reason=")), "")
            return {"complete": True, "held": True, "hold": {"reason": reason_arg}}
        if args[:2] == ["hydration", "--set-mode"]:
            return {"complete": True, "mode": args[2], "key": "checkout_dehydration.mode"}
        return {"complete": True, "state": "hydrated"}

    monkeypatch.setattr(engine_client, "run_json", _fake_run_json)

    # Manual Dehydrate never passes any hold-override flag and surfaces the hold refusal cleanly.
    dehyd = hydration_controls.run_hydration_op("dehydrate", "wt-1", project="sample", is_local=True)
    assert hydration_controls.hydration_result_ok("dehydrate", dehyd) is False
    assert ["dehydrate", "wt-1", "--json"] in calls
    diags = hydration_display.hydration_diagnostics(dehyd)
    assert diags and "dehydration-hold" in diags[0] and "keeping build cache" in diags[0]

    held = hydration_controls.run_hydration_op(
        "hold_dehydration", "wt-1", project="sample", is_local=True, reason="  local   repro  ",
    )
    assert hydration_controls.hydration_result_ok("hold_dehydration", held) is True
    assert ["hydration", "--hold", "wt-1", "--reason=local repro", "--json"] in calls

    # Stable reconciliation results without 'complete' succeed; hold/error results fail.
    assert hydration_controls.hydration_result_ok(
        "reconcile_hydration", {"schema": hydration_controls.HYDRATION_CAPABILITY_SCHEMA, "state": "hydrated"},
    ) is True
    assert hydration_controls.hydration_result_ok(
        "reconcile_hydration", {"schema": hydration_controls.HYDRATION_CAPABILITY_SCHEMA, "state": "dehydrated"},
    ) is True
    assert hydration_controls.hydration_result_ok(
        "reconcile_hydration", {"schema": hydration_controls.HYDRATION_CAPABILITY_SCHEMA, "state": "hold"},
    ) is False
    assert hydration_controls.hydration_result_ok(
        "reconcile_hydration", {"complete": False, "code": "error", "error": "boom"},
    ) is False

    # Remote SSH argv quotes leading-dash hold reasons to prevent command injection.
    from worktree_manager.production_picker.picker_tui import data_ssh

    fake_source = SimpleNamespace(
        source_kind=data_ssh.SOURCE_KIND_MACHINE_SSH,
        local=False,
        ready=True,
        alias="remote-host",
        shell="posix",
    )
    monkeypatch.setattr(data_ssh, "_find_source", lambda *_a, **_k: fake_source)
    monkeypatch.setattr(data_ssh, "_project", lambda: "sample")
    captured_inner: list[str] = []

    def _wrap(_shell: str, alias: str, inner: str) -> list[str]:
        captured_inner.append(inner)
        return ["ssh", alias, inner]

    monkeypatch.setattr(data_ssh, "_wrap_remote", _wrap)
    argv = hydration_controls._remote_hydration_argv(
        "remote-host", "Linux",
        ["hydration", "--hold", "wt-1", "--reason=- keep cache; printf INJECTED", "--json"],
    )
    assert argv is not None and len(captured_inner) == 1
    assert "'--reason=- keep cache; printf INJECTED'" in captured_inner[0]

    mode_res = hydration_controls.run_hydration_op(
        "set_hydration_mode", None, project="sample", is_local=True, mode="automatic",
    )
    assert "automatic" in hydration_controls.format_policy_notice(mode_res, "cloud4 Win")

    # Older provider fails closed with structured unsupported-provider refusal before running hold/policy.
    hydration_controls.clear_capability_cache()
    monkeypatch.setattr(
        engine_client, "run_json",
        lambda _p, _a, **_k: {"ok": False, "error": "unrecognized arguments: --capabilities"},
    )
    unsupported = hydration_controls.run_hydration_op(
        "hold_dehydration", "wt-1", project="sample", is_local=True, reason="test",
    )
    assert unsupported["complete"] is False and unsupported["code"] == "unsupported-provider"


def test_hold_reason_and_policy_modal_screens() -> None:
    rec = derive.norm(_raw_row(state="wip", cleanup_bucket="wip"), "cloud4", "Win")
    captured: list[Any] = []

    class _Harness(App[None]):
        def compose(self) -> ComposeResult:
            return []

    async def _run() -> None:
        app = _Harness()
        async with app.run_test() as pilot:
            app.push_screen(hydration_controls.HoldReasonScreen(rec), captured.append)
            await pilot.pause()
            # Blank submission stays open with validation message.
            await pilot.press("enter")
            await pilot.pause()
            assert captured == []
            # Non-empty reason submits cleaned text.
            inp = app.screen.query_one("#hold-reason")
            inp.value = "  keep   cache  "  # type: ignore[attr-defined]
            await pilot.press("enter")
            await pilot.pause()
            assert captured == ["keep cache"]

            captured.clear()
            policy = {"mode": "manual", "configured": False, "malformed": False}
            app.push_screen(
                hydration_controls.DehydrationPolicyScreen("cloud4 Win", policy),
                captured.append,
            )
            await pilot.pause()
            await pilot.press("down")
            await pilot.press("enter")
            await pilot.pause()
            assert captured == ["automatic"]

    asyncio.run(_run())


def test_real_git_end_to_end_dehydrate_rehydrate_projection_and_byte_savings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disposable real-Git fixture qualifying provider->Manager projection, byte savings, and restore."""
    from agent_worktrees import __main__ as aw_main
    from agent_worktrees import checkout_hydration as hydration
    from agent_worktrees import checkout_hydration_controls as aw_controls
    from agent_worktrees import config as aw_cfg
    from agent_worktrees import execution_spaces, procs, sessions, tracking, worktree_git_facts

    base = tmp_path.resolve()
    monkeypatch.setattr(aw_cfg, "_home", lambda: base / "home")
    records = base / "proj" / "worktrees"
    records.mkdir(parents=True)
    monkeypatch.setattr(aw_cfg, "tracking_dir", lambda _repo=None: records)
    monkeypatch.setattr(aw_cfg, "project_dir", lambda _project=None: records.parent)
    monkeypatch.setattr(
        sessions, "verify_worktree_active",
        lambda *_a, **_k: SimpleNamespace(probes_ok=True, active=False),
    )
    monkeypatch.setattr(procs, "checkout_retirement_blocker", lambda *_a, **_k: None)
    monkeypatch.setattr(execution_spaces, "require_record_mutation", lambda *_a, **_k: None)

    def _git(cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
        ).stdout.strip()

    anchor = base / "anchor"
    anchor.mkdir()
    _git(anchor, "init", "-q", "-b", "main")
    _git(anchor, "config", "user.email", "t@example.invalid")
    _git(anchor, "config", "user.name", "t")
    (anchor / ".gitignore").write_text("build/\n", encoding="utf-8")
    (anchor / "base.txt").write_text("base\n", encoding="utf-8")
    _git(anchor, "add", ".")
    _git(anchor, "commit", "-q", "-m", "init")
    _git(anchor, "update-ref", "refs/remotes/origin/main", _git(anchor, "rev-parse", "HEAD"))

    wt_id = "fixture-win-20261228-100000-e2e1"
    root = base / "worktrees"
    root.mkdir()
    checkout = root / wt_id
    branch = f"worktree/{wt_id}"
    _git(anchor, "worktree", "add", "-q", "-b", branch, str(checkout))
    _git(checkout, "config", "user.email", "t@example.invalid")
    _git(checkout, "config", "user.name", "t")
    payload = checkout / "feature.bin"
    payload.write_bytes(b"X" * 32768)
    _git(checkout, "add", "feature.bin")
    _git(checkout, "commit", "-q", "-m", "wip feature")
    (checkout / "build").mkdir()
    (checkout / "build" / "cache.bin").write_bytes(b"Y" * 32768)

    ledger = records / f"{wt_id}.yaml"
    rec = tracking.WorktreeRecord(
        worktree_id=wt_id, branch=branch, worktree_path=str(checkout), repo="sample",
        machine="fixture", platform="windows", started_at="2026-12-28T10:00:00Z",
        last_resumed_at="2026-12-28T10:00:00Z", resume_count=0, title="Real Git UI test",
        status="active", completed_at=None,
    )
    tracking.save_record(rec, ledger)
    repo_cfg: Any = SimpleNamespace(
        anchor=str(anchor), worktree_root=str(root), remote="origin", default_branch="main",
    )
    config = SimpleNamespace(repo_name="sample", default_repo=repo_cfg)

    before_bytes = sum(p.stat().st_size for p in checkout.rglob("*") if p.is_file())
    assert before_bytes >= 65536

    # Persist a hold, verify Manager projection surfaces hold and manual dehydrate refuses.
    aw_controls.set_hold(wt_id, "pinned for UI test", config)
    held_raw = aw_main._worktree_to_dict(rec, state_info=worktree_git_facts.compute(
        rec, repo=repo_cfg, fetch=False, active_paths=None,
    ))
    held_norm = derive.norm(held_raw, "fixture", "Win")
    assert held_norm["hydration_hold"]["reason"] == "pinned for UI test"
    with pytest.raises(hydration.HydrationRefused) as held_exc:
        hydration.dehydrate(wt_id, config)
    assert held_exc.value.code == "dehydration-hold"

    # Clear hold, dehydrate, measure reclaimed checkout bytes, verify Manager renders "WIP (D)".
    aw_controls.clear_hold(wt_id, config)
    hydration.dehydrate(wt_id, config)
    assert not checkout.exists()
    after_bytes = 0
    assert before_bytes - after_bytes >= 65536

    dehyd_raw = aw_main._worktree_to_dict(rec, state_info=worktree_git_facts.compute(
        rec, repo=repo_cfg, fetch=False, active_paths=None,
    ))
    dehyd_norm = derive.norm(dehyd_raw, "fixture", "Win")
    assert dehyd_norm["state"] == "WIP"
    assert dehyd_norm["state_display"] == "WIP (D)"
    assert dehyd_norm["cleanup_bucket"] == "dehydrated"
    assert not checkout.exists()  # passive normalization never hydrates

    # Rehydrate restores tracked feature.bin intact and clears "(D)".
    hydration.rehydrate(wt_id, config)
    assert payload.read_bytes() == b"X" * 32768
    assert not (checkout / "build").exists()
    restored_raw = aw_main._worktree_to_dict(rec, state_info=worktree_git_facts.compute(
        rec, repo=repo_cfg, fetch=False, active_paths=None,
    ))
    restored_norm = derive.norm(restored_raw, "fixture", "Win")
    assert restored_norm["state_display"] == "WIP"
    assert restored_norm["dehydrated"] is False


def test_review_regressions_nonblocking_remote_probe_liveness_order_and_modal_resume_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers review findings: non-blocking check_dehydrated_entry, capability retention
    across liveness replacement, and local Resume gating before launch confirmation."""
    from worktree_manager.production_picker.picker_tui.engine import PickerScreen

    hydration_controls.clear_capability_cache()
    # 1. check_dehydrated_entry must NEVER run synchronous discover_capabilities on UI thread.
    def _must_not_probe(**_kw: Any) -> dict[str, Any]:
        raise AssertionError("check_dehydrated_entry must not probe synchronously on UI thread")

    monkeypatch.setattr(hydration_controls, "discover_capabilities", _must_not_probe)
    remote_dehyd = derive.norm(
        _raw_row(hydration={"state": "dehydrated", "stage": "dehydrated", "base_state": "wip"}),
        "remote-box", "Linux",
    )
    pending = hydration_controls.check_dehydrated_entry(
        SimpleNamespace(real_ops=True, src=SimpleNamespace(LOCAL=("cloud4", "Win"))),
        remote_dehyd,
        "Resume",
    )
    assert pending is not None and "still loading" in pending

    # 2. Capabilities stored on the engine survive rec.clear(); rec.update(refreshed)
    # when capability discovery finishes BEFORE liveness refinement.
    phase5 = _phase5_caps()

    class _Base:
        def __init__(self) -> None:
            self.real_ops = True
            self.src = SimpleNamespace(LOCAL=("cloud4", "Win"))
            self.data: list[dict[str, Any]] = []
            self.debug = ""
            self.decided: list[dict[str, Any]] = []

        def refresh(self) -> None:
            return None

        def _wt_submenu_verbs(self, rec: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
            return (["Resume", "Refresh", "View details"], {})

        def _resume_decision(
            self, rec: dict[str, Any], no_mux: bool = False, ahp: bool = False, seed_prompt: str = "",
        ) -> dict[str, Any]:
            return {
                "action": "resume",
                "worktree_id": rec["id"],
                "machine": rec["machine"],
                "env": rec["env"],
                "is_local": True,
                "seed_prompt": seed_prompt,
            }

        def _decide(self, decision: dict[str, Any], *, surface: str = "picker-action") -> bool:
            self.decided.append(decision)
            return True

    from worktree_manager.production_picker.picker_tui.hydration_mixin import PickerScreenHydrationMixin

    class _Engine(PickerScreenHydrationMixin, _Base):
        pass

    eng = _Engine()
    hydrated_row = derive.norm(_raw_row(state="wip", cleanup_bucket="wip"), "cloud4", "Win")
    # Order A: capabilities arrive first, then liveness replaces rec contents in place.
    eng._store_hydration_caps(hydrated_row, phase5)
    refreshed = derive.norm(_raw_row(state="wip", cleanup_bucket="wip"), "cloud4", "Win")
    hydrated_row.clear()
    hydrated_row.update(refreshed)
    assert "_hydration_capabilities" not in hydrated_row
    verbs_after_liveness, _ = eng._wt_submenu_verbs(hydrated_row)
    assert "Dehydrate" in verbs_after_liveness
    assert "Hold dehydration" in verbs_after_liveness
    assert "Dehydration policy…" in verbs_after_liveness

    # Order B: liveness runs first, then capabilities arrive.
    eng2 = _Engine()
    hydrated_row2 = derive.norm(_raw_row(state="wip", cleanup_bucket="wip"), "cloud4", "Win")
    assert "Dehydrate" not in eng2._wt_submenu_verbs(hydrated_row2)[0]
    eng2._store_hydration_caps(hydrated_row2, phase5)
    assert "Dehydrate" in eng2._wt_submenu_verbs(hydrated_row2)[0]

    # 3. Local Resume through SubMenuScreen._confirm_prompt_resume is gated BEFORE
    # launch confirmation when the executing provider lacks entry_hydration.
    old_provider = hydration_controls.parse_capabilities({"ok": False, "error": "unknown"})
    dehyd_local = derive.norm(
        _raw_row(hydration={"state": "dehydrated", "stage": "dehydrated", "base_state": "wip"}),
        "cloud4", "Win",
    )
    eng3 = _Engine()
    eng3.data = [dehyd_local]
    eng3._store_hydration_caps(dehyd_local, old_provider)
    decision = eng3._resume_decision(dehyd_local)
    assert decision["deferred"] is True
    assert decision["refusal_code"] == "hydration-unsupported"
    assert "does not support rehydrating dehydrated checkouts" in decision["reason"]

    # Also test actual SubMenuScreen._confirm_prompt_resume passes the refusal into confirm_before_effect.
    from worktree_manager.production_picker import context as picker_context
    from worktree_manager.production_picker.picker_tui import actions_prompt

    captured_confirm: list[dict[str, Any]] = []
    monkeypatch.setattr(
        actions_prompt, "confirm_before_effect",
        lambda _scr, _proj, dec, **kw: captured_confirm.append({"decision": dec, **kw}),
    )
    monkeypatch.setattr(picker_context, "project", lambda: "sample")
    submenu: Any = SubMenuScreen(dehyd_local, ["Resume", "Refresh", "View details"], engine=eng3)
    submenu._prompt_rec = {"primary": SimpleNamespace(text="", seed_store=SimpleNamespace())}
    assert submenu._confirm_prompt_resume("") is True
    assert len(captured_confirm) == 1
    assert captured_confirm[0]["refusal"] is not None
    assert "does not support rehydrating dehydrated checkouts" in captured_confirm[0]["refusal"]
    # Direct _decide on an un-deferred decision also blocks cleanly.
    assert eng3._decide({
        "action": "resume", "worktree_id": dehyd_local["id"], "machine": "cloud4", "env": "Win",
    }) is False
    assert eng3.decided == []
    assert "does not support rehydrating dehydrated checkouts" in eng3.debug
    # Sanity check PickerScreen inherits our mixin ahead of WorktreeActionsMixin.
    assert PickerScreenHydrationMixin in PickerScreen.__mro__


def test_review2_regressions_interrupted_pr_legacy_finalized_direct_probe_and_running_esc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers review #2 findings: interrupted hydration with open PR retains base_state,
    missing base_state never infers MERGED/FINAL, direct Resume triggers off-thread
    discovery, and Esc keeps running hydration operations observable."""
    from worktree_manager.production_picker import context as picker_context
    from worktree_manager.production_picker.picker_tui.hydration_mixin import PickerScreenHydrationMixin

    # 1. Interrupted hydration (state="wip", hydration.state="removing", open PR) -> WIP (D…), not PR (D…).
    interrupted_pr = derive.norm(
        _raw_row(
            state="wip",
            cleanup_bucket="dehydrated",
            pr={"number": 42, "state": "open"},
            hydration={"state": "removing", "stage": "removing", "base_state": "wip"},
        ),
        "cloud4", "Win",
    )
    assert interrupted_pr["state"] == "WIP"
    assert interrupted_pr["state_display"] == "WIP (D…)"

    # 2. Older provider without hydration.base_state never infers MERGED/FINAL from stale finalized/PR fields.
    legacy_finalized = derive.norm(
        _raw_row(
            status="finalized",
            pr={"number": 12, "state": "merged"},
            closure=_final_closure("FINAL"),
            hydration=None,
        ),
        "cloud4", "Win",
    )
    assert legacy_finalized["state"] == "DEHYDRATED"
    assert legacy_finalized["state_display"] == "DEHYDRATED"
    _, recent, completed = derive.bucket([legacy_finalized])
    assert legacy_finalized in recent and completed == []

    # 3. Direct _resume_decision with empty cache schedules off-thread discovery; subsequent retry succeeds.
    hydration_controls.clear_capability_cache()
    phase5 = _phase5_caps()
    monkeypatch.setattr(picker_context, "project", lambda: "sample")
    monkeypatch.setattr(hydration_controls, "probe_for_submenu", lambda *_a, **_k: phase5)
    bg_runs: list[tuple[str, Any, Any]] = []

    class _Base:
        def __init__(self) -> None:
            self.real_ops = True
            self.src = SimpleNamespace(LOCAL=("cloud4", "Win"))
            self.data: list[dict[str, Any]] = []
            self.debug = ""
            self.progress: dict[str, Any] | None = None
            self.executor: Any = None
            self.key_progress_calls: list[str] = []

        def _run_bg(self, label: str, work: Any, done: Any, quiet: bool = True) -> None:
            bg_runs.append((label, work, done))

        def _resume_decision(
            self, rec: dict[str, Any], no_mux: bool = False, ahp: bool = False, seed_prompt: str = "",
        ) -> dict[str, Any]:
            return {"action": "resume", "worktree_id": rec["id"], "machine": rec["machine"], "env": rec["env"]}

        def _key_progress(self, key: str) -> None:
            self.key_progress_calls.append(key)

    class _Eng(PickerScreenHydrationMixin, _Base):
        pass

    eng = _Eng()
    dehyd = derive.norm(
        _raw_row(hydration={"state": "dehydrated", "stage": "dehydrated", "base_state": "wip"}),
        "cloud4", "Win",
    )
    first = eng._resume_decision(dehyd)
    assert first["deferred"] is True and "still loading" in first["reason"]
    assert len(bg_runs) == 1
    # Calling again while in-flight deduplicates the background probe.
    eng._resume_decision(dehyd)
    assert len(bg_runs) == 1
    # Complete the background probe with a transient unprobed failure -> must NOT cache;
    # the next direct Resume retry starts a fresh probe and succeeds once probed=True.
    _lbl, _work_fn, done_fn = bg_runs[0]
    done_fn(hydration_controls.parse_capabilities(None, probed=False))
    assert eng._hydration_caps_for(dehyd) is None
    retry_after_failure = eng._resume_decision(dehyd)
    assert retry_after_failure["deferred"] is True and "still loading" in retry_after_failure["reason"]
    assert len(bg_runs) == 2
    _lbl2, work_fn2, done_fn2 = bg_runs[1]
    done_fn2(work_fn2())
    second = eng._resume_decision(dehyd)
    assert not second.get("deferred")

    # 4. Pressing Esc while a real hydration op is running keeps progress & executor intact.
    eng.progress = {"verb": "Dehydrate", "op": "dehydrate", "armed": True, "done": False, "items": []}
    eng.executor = object()
    eng._key_progress("escape")
    assert eng.progress is not None and eng.executor is not None
    assert "still running" in eng.debug
    assert eng.key_progress_calls == []
    # Once settled (done=True), Esc delegates normally to close and refresh.
    eng.progress["done"] = True
    eng._key_progress("escape")
    assert eng.key_progress_calls == ["escape"]


def test_review3_regressions_unprobed_op_refusal_12cell_width_ttl_expiry_and_reopened_menu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers review #3 findings: unprobed ops return capability-unavailable, 12-cell
    STATE column preserves MERGED* (D!) vs MERGED* (D…), engine-stored caps expire after
    TTL, and a reopened SubMenuScreen refreshes when an in-flight probe completes."""
    from worktree_manager.production_picker import context as picker_context
    from worktree_manager.production_picker.picker_tui import hydration_mixin
    from worktree_manager.production_picker.picker_tui.engine_helpers import ACTIVE_SPECS

    # 1. Unprobed capability discovery refuses mutating ops with capability-unavailable.
    hydration_controls.clear_capability_cache()
    monkeypatch.setattr(
        hydration_controls, "discover_capabilities",
        lambda **_kw: hydration_controls.parse_capabilities(None, probed=False),
    )
    unprobed_res = hydration_controls.run_hydration_op("dehydrate", "wt-1", project="sample", is_local=True)
    assert unprobed_res["complete"] is False and unprobed_res["code"] == "capability-unavailable"

    # 2. Both LIST_SPECS and ACTIVE_SPECS preserve 12-cell qualified hydration suffixes.
    for specs in (LIST_SPECS, ACTIVE_SPECS):
        cols = fit(specs, 120, "__no_flex__", 0)
        hold_row = {"id4": "abcd", "state": "MERGED*", "state_display": "MERGED* (D!)", "machine_env": "cloud4 Win"}
        intr_row = {"id4": "abcd", "state": "MERGED*", "state_display": "MERGED* (D…)", "machine_env": "cloud4 Win"}
        assert "MERGED* (D!)" in row_text(hold_row, cols, 120, selected=False).plain
        assert "MERGED* (D…)" in row_text(intr_row, cols, 120, selected=False).plain

    # 3. Engine-stored capability copies expire after _CAP_TTL_SECS and re-probe an upgraded provider.
    import time as time_mod

    clock = [100.0]
    monkeypatch.setattr(time_mod, "monotonic", lambda: clock[0])
    monkeypatch.setattr(picker_context, "project", lambda: "sample")
    old_caps = hydration_controls.parse_capabilities({"ok": False})
    new_caps = _phase5_caps()
    monkeypatch.setattr(hydration_controls, "probe_for_submenu", lambda *_a, **_k: new_caps)
    bg_runs: list[tuple[str, Any, Any]] = []
    refreshed_screens: list[Any] = []

    class _Base:
        def __init__(self) -> None:
            self.real_ops = True
            self.src = SimpleNamespace(LOCAL=("cloud4", "Win"))
            self.app: Any = SimpleNamespace(screen=None)
            self.debug = ""

        def _run_bg(self, label: str, work: Any, done: Any, quiet: bool = True) -> None:
            bg_runs.append((label, work, done))

        def _refresh_wt_submenu(self, rec: dict[str, Any], *, screen: Any = None, status: str = "") -> None:
            refreshed_screens.append((rec, screen))

        def _resume_decision(
            self, rec: dict[str, Any], no_mux: bool = False, ahp: bool = False, seed_prompt: str = "",
        ) -> dict[str, Any]:
            return {"action": "resume", "worktree_id": rec["id"], "machine": rec["machine"], "env": rec["env"]}

    class _Eng(hydration_mixin.PickerScreenHydrationMixin, _Base):
        pass

    eng = _Eng()
    dehyd = derive.norm(
        _raw_row(hydration={"state": "dehydrated", "stage": "dehydrated", "base_state": "wip"}),
        "cloud4", "Win",
    )
    eng._store_hydration_caps(dehyd, old_caps)
    assert "does not support" in eng._resume_decision(dehyd)["reason"]

    # Advance past TTL -> stale copy expires, direct Resume schedules a fresh probe.
    clock[0] += hydration_controls._CAP_TTL_SECS + 5.0
    expired_dec = eng._resume_decision(dehyd)
    assert expired_dec["deferred"] is True and "still loading" in expired_dec["reason"]
    assert len(bg_runs) == 1

    # 4. Reopening a SubMenuScreen for the same source while probe is running refreshes it on completion.
    reopened_rec = derive.norm(
        _raw_row(state="wip", cleanup_bucket="wip"), "cloud4", "Win",
    )
    reopened_menu = SubMenuScreen(reopened_rec, ["Resume", "Refresh", "View details"], engine=eng)
    eng.app.screen = reopened_menu
    _lbl, work_fn, done_fn = bg_runs[0]
    done_fn(work_fn())
    assert len(refreshed_screens) == 1 and refreshed_screens[0][1] is reopened_menu
    assert not eng._resume_decision(dehyd).get("deferred")
