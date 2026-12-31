"""Strictly typed tests for startup_policy sidecars, crash detection, and login auto-embody."""

from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import (
    __main__ as core,
    config as cfg,
    output,
    peer_launch_adapter,
    startup_policy,
    startup_reconcile,
    startup_reconcile_cli,
    status_cli,
    tracking,
    worktree_identity,
    worktree_notifications,
    worktrees_current_rows,
    worktrees_projection,
)


def _make_record(
    tracking_dir: Path,
    worktree_id: str,
    *,
    machine: str = "host-a",
    platform: str = "linux",
    status: tracking.WorktreeStatus = "active",
    kind: tracking.WorktreeKind = "session",
    interface: tracking.WorktreeInterface = "cli",
    paused: bool = False,
    create_checkout: bool = True,
    head_session_id: str | None = "11111111-1111-4111-8111-111111111111",
    head_ended_at: str | None = None,
    head_state: tracking.SessionState = "active",
    pending_handoff: bool = False,
) -> tracking.WorktreeRecord:
    checkout = tracking_dir / f"checkout-{worktree_id}"
    if create_checkout:
        checkout.mkdir(parents=True, exist_ok=True)
    sessions_list: list[tracking.SessionEntry] = []
    if head_session_id is not None:
        sessions_list.append(
            tracking.SessionEntry(
                session_id=head_session_id,
                started_at="2026-01-01T00:00:00",
                ended_at=head_ended_at,
                state=head_state,
            )
        )
    handoffs_list: list[tracking.SessionHandoff] = []
    if pending_handoff and head_session_id is not None:
        handoffs_list.append(
            tracking.SessionHandoff(
                ordinal=1,
                token="h-token-1",
                predecessor=head_session_id,
                state="pending",
                opened_at="2026-01-01T00:05:00",
            )
        )
    rec = tracking.WorktreeRecord(
        worktree_id=worktree_id,
        branch=f"worktree/{worktree_id}",
        worktree_path=str(checkout),
        repo="example-repo",
        machine=machine,
        platform=platform,
        started_at="2026-01-01T00:00:00",
        last_resumed_at="2026-01-01T00:00:00",
        resume_count=0,
        title="Example worktree",
        status=status,
        completed_at="2026-01-02T00:00:00" if status in {"complete", "completed", "finalized"} else None,
        kind=kind,
        interface=interface,
        paused=paused,
        head_session=head_session_id,
        sessions=sessions_list,
        handoffs=handoffs_list,
    )
    yaml_path = tracking_dir / f"{worktree_id}.yaml"
    tracking.save_record(rec, yaml_path)
    return tracking.load_record(yaml_path)


def test_startup_sidecar_crud_confinement_and_projection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rec = _make_record(tmp_path, "wt-start-1")
    assert startup_policy.load_startup_state_for_record(rec).is_default
    assert "startup_policy" not in core._worktree_to_dict(rec)
    assert "recovery_candidate" not in core._worktree_to_dict(rec)

    pushed: list[str] = []

    def _record_notify(path: str | None) -> bool:
        pushed.append(str(path))
        return True

    monkeypatch.setattr(worktree_notifications, "notify_worktree_changed", _record_notify)

    updated = startup_policy.update_startup_state(
        tmp_path, "wt-start-1", startup_policy="auto-embody"
    )
    assert updated.startup_policy == "auto-embody"
    assert not updated.recovery_candidate
    assert pushed == [rec.worktree_path]

    sidecar = startup_policy.startup_path(tmp_path, "wt-start-1")
    assert sidecar.name == "wt-start-1.startup"
    assert [p.name for p in tmp_path.glob("*.yaml")] == ["wt-start-1.yaml"]
    assert [r.worktree_id for r in tracking.list_records(tmp_path)] == ["wt-start-1"]

    flagged = startup_policy.flag_recovery_candidate(
        tmp_path, "wt-start-1", reason="host-epoch-changed", epoch="linux:env1:boot2"
    )
    assert flagged.startup_policy == "auto-embody"
    assert flagged.recovery_candidate is True
    assert flagged.recovery_reason == "host-epoch-changed"
    assert flagged.recovery_epoch == "linux:env1:boot2"

    pending = startup_policy.record_reconcile_outcome(
        tmp_path, "wt-start-1", epoch="linux:env1:boot2", pending_auth=True, pending_auth_reason="vault-locked"
    )
    assert pending.pending_auth is True
    assert pending.pending_auth_reason == "vault-locked"
    assert pending.last_reconciled_epoch == ""

    serialized = core._worktree_to_dict(rec)
    assert serialized["startup_policy"] == "auto-embody"
    assert serialized["recovery_candidate"] is True
    assert serialized["startup_pending_auth"] is True

    rows = worktrees_current_rows.materialize(
        [rec],
        serialize=core._worktree_to_dict,
        observed_at=1.0,
        state_map={},
        mux_map={},
        session_ctx=None,
        bare_orphan_wts=set(),
        bridge_live_wts=set(),
    )
    store = worktrees_projection.WorktreesProjection(tmp_path / "current.sqlite3")
    store.publish("example-repo", rows, observed_at=1.0)
    published = store.read("example-repo")["worktrees"][0]
    assert published["startup_policy"] == "auto-embody"
    assert published["recovery_candidate"] is True
    assert published["startup_pending_auth"] is True

    # Resetting all fields back to defaults deletes the sidecar file cleanly.
    cleared = startup_policy.update_startup_state(
        tmp_path,
        "wt-start-1",
        startup_policy="manual",
        recovery_candidate=False,
        pending_auth=False,
        last_reconciled_epoch="",
    )
    assert cleared.is_default
    assert not sidecar.exists()

    # Corrupt non-UTF-8 sidecar degrades cleanly to defaults.
    sidecar.write_bytes(b"\xff\xfe\x00bad")
    assert startup_policy.load_startup_state(tmp_path, "wt-start-1").is_default

    # Invalid policy and path traversal are rejected.
    with pytest.raises(ValueError, match="invalid startup_policy"):
        startup_policy.update_startup_state(tmp_path, "wt-start-1", startup_policy="always")
    with pytest.raises(ValueError, match="invalid worktree_id"):
        startup_policy.startup_path(tmp_path, "../escape")

    # @anchor is permitted.
    anchor_state = startup_policy.update_startup_state(
        tmp_path, tracking.ANCHOR_ID, startup_policy="reopen-tab"
    )
    assert anchor_state.startup_policy == "reopen-tab"

    # Terminal managed worktree refuses startup_policy change.
    _make_record(tmp_path, "wt-sys-done", kind="system", status="finalized")
    with pytest.raises(ValueError, match="terminal and managed"):
        startup_policy.update_startup_state(tmp_path, "wt-sys-done", startup_policy="auto-embody")


def test_startup_sidecar_rejects_symlink(tmp_path: Path) -> None:
    target = tmp_path / "outside.txt"
    target.write_text("startup_policy: auto-embody\n", encoding="utf-8")
    link = tmp_path / "wt-sym.startup"
    try:
        os.symlink(target, link)
    except OSError:
        pytest.skip("symlinks unavailable in this environment")
    with pytest.raises(ValueError, match="symlink"):
        startup_policy.startup_path(tmp_path, "wt-sym")
    assert startup_policy.load_startup_state(tmp_path, "wt-sym").is_default


def test_status_cli_startup_policy_and_clear_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_record(tmp_path, "wt-cli-1")
    startup_policy.flag_recovery_candidate(tmp_path, "wt-cli-1", reason="host-epoch-changed", epoch="e1")
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(cfg, "load_config", lambda: argparse.Namespace())
    monkeypatch.setattr(worktree_identity, "_infer_worktree_id", lambda raw, _cfg: raw)
    monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda raw: raw)
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr(output, "_json_output", emitted.append)

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    status_cli.add_parsers(sub)
    args = parser.parse_args(
        ["status", "--worktree-id", "wt-cli-1", "--startup-policy", "auto-embody", "--clear-recovery-candidate", "--json"]
    )
    rc = status_cli.cmd_status(args)
    assert rc == 0
    assert len(emitted) == 1
    payload = emitted[0]
    assert payload["ok"] is True
    assert payload["worktree_id"] == "wt-cli-1"
    assert payload["startup"]["startup_policy"] == "auto-embody"
    assert payload["startup"]["recovery_candidate"] is False


def test_detect_recovery_candidates_evidence_only_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crashed = _make_record(tmp_path, "wt-crashed", head_session_id="11111111-1111-4111-8111-111111111101")
    local_machine = crashed.execution_machine
    local_platform = crashed.platform
    _make_record(
        tmp_path,
        "wt-graceful",
        head_session_id="11111111-1111-4111-8111-111111111102",
        head_ended_at="2026-01-01T01:00:00",
    )
    _make_record(tmp_path, "wt-live", head_session_id="11111111-1111-4111-8111-111111111103")
    _make_record(tmp_path, "wt-unknown", head_session_id="11111111-1111-4111-8111-111111111104")
    _make_record(tmp_path, "wt-paused", paused=True, head_session_id="11111111-1111-4111-8111-111111111106")
    _make_record(tmp_path, "wt-done", status="finalized", head_session_id="11111111-1111-4111-8111-111111111107")
    # Pre-flag wt-done and wt-live to verify stale flags are cleared.
    startup_policy.flag_recovery_candidate(tmp_path, "wt-done", reason="old-crash", epoch="e0")
    startup_policy.flag_recovery_candidate(tmp_path, "wt-live", reason="old-crash", epoch="e0")

    liveness_map = {
        "11111111-1111-4111-8111-111111111101": "dead",
        "11111111-1111-4111-8111-111111111103": "live",
        "11111111-1111-4111-8111-111111111104": "unknown",
    }

    # Foreign environment is strictly skipped.
    foreign = startup_reconcile.detect_recovery_candidates(
        tmp_path,
        current_epoch="linux:env1:boot2",
        local_machine="other-host",
        local_platform=local_platform,
        dry_run=True,
        liveness_probe=lambda sid: liveness_map.get(sid, "dead"),
        mux_probe=lambda: set(),
    )
    assert foreign.flagged == []
    assert all(e.reason == "foreign-environment" for e in foreign.skipped)

    # Dry-run leaves sidecars untouched.
    preview = startup_reconcile.detect_recovery_candidates(
        tmp_path,
        current_epoch="linux:env1:boot2",
        local_machine=local_machine,
        local_platform=local_platform,
        dry_run=True,
        liveness_probe=lambda sid: liveness_map.get(sid, "dead"),
        mux_probe=lambda: set(),
    )
    assert [e.worktree_id for e in preview.flagged] == ["wt-crashed"]
    assert not startup_policy.load_startup_state(tmp_path, "wt-crashed").recovery_candidate

    # Apply flags crashed, clears stale live/done, fails closed on unknown.
    applied = startup_reconcile.detect_recovery_candidates(
        tmp_path,
        current_epoch="linux:env1:boot2",
        local_machine=local_machine,
        local_platform=local_platform,
        dry_run=False,
        liveness_probe=lambda sid: liveness_map.get(sid, "dead"),
        mux_probe=lambda: set(),
    )
    assert [e.worktree_id for e in applied.flagged] == ["wt-crashed"]
    assert {e.worktree_id for e in applied.cleared} == {"wt-done", "wt-live"}
    assert [e.worktree_id for e in applied.unknown] == ["wt-unknown"]

    crashed_state = startup_policy.load_startup_state(tmp_path, "wt-crashed")
    assert crashed_state.recovery_candidate is True
    assert crashed_state.startup_policy == "manual"  # evidence-only, never promotes policy
    assert not startup_policy.load_startup_state(tmp_path, "wt-done").recovery_candidate
    assert not startup_policy.load_startup_state(tmp_path, "wt-live").recovery_candidate

    # Second pass in the same epoch is idempotent.
    second = startup_reconcile.detect_recovery_candidates(
        tmp_path,
        current_epoch="linux:env1:boot2",
        local_machine=local_machine,
        local_platform=local_platform,
        dry_run=False,
        liveness_probe=lambda sid: liveness_map.get(sid, "dead"),
        mux_probe=lambda: set(),
    )
    assert second.flagged == []

    # Unavailable mux listing fails closed rather than misclassifying CLI worktrees.
    _make_record(tmp_path, "wt-mux-unknown", head_session_id="11111111-1111-4111-8111-111111111108")
    mux_down = startup_reconcile.detect_recovery_candidates(
        tmp_path,
        current_epoch="linux:env1:boot3",
        local_machine=local_machine,
        local_platform=local_platform,
        dry_run=False,
        liveness_probe=lambda _sid: "dead",
        mux_probe=lambda: None,
    )
    assert "wt-mux-unknown" in {e.worktree_id for e in mux_down.unknown}
    assert not startup_policy.load_startup_state(tmp_path, "wt-mux-unknown").recovery_candidate


def test_reconcile_startup_policies_opt_in_guards_auth_and_stagger(tmp_path: Path) -> None:
    anchor_rec = _make_record(tmp_path, "wt-manual", head_session_id="22222222-2222-4222-8222-222222222201")
    local_machine = anchor_rec.execution_machine
    local_platform = anchor_rec.platform
    _make_record(tmp_path, "wt-reopen", head_session_id="22222222-2222-4222-8222-222222222202")
    _make_record(tmp_path, "wt-auto-cli", interface="cli", head_session_id="22222222-2222-4222-8222-222222222203")
    _make_record(tmp_path, "wt-auto-acp", interface="acp", head_session_id="22222222-2222-4222-8222-222222222204")
    _make_record(tmp_path, "wt-auto-live", interface="cli", head_session_id="22222222-2222-4222-8222-222222222205")
    _make_record(tmp_path, "wt-auto-unk", interface="cli", head_session_id="22222222-2222-4222-8222-222222222206")
    _make_record(tmp_path, "wt-auto-paused", paused=True, head_session_id="22222222-2222-4222-8222-222222222207")
    _make_record(tmp_path, "wt-auto-handoff", pending_handoff=True, head_session_id="22222222-2222-4222-8222-222222222208")
    _make_record(tmp_path, "wt-auto-done", status="finalized", head_session_id="22222222-2222-4222-8222-222222222209")

    startup_policy.update_startup_state(tmp_path, "wt-reopen", startup_policy="reopen-tab")
    for wid in (
        "wt-auto-cli",
        "wt-auto-acp",
        "wt-auto-live",
        "wt-auto-unk",
        "wt-auto-paused",
        "wt-auto-handoff",
        "wt-auto-done",
    ):
        startup_policy.update_startup_state(tmp_path, wid, startup_policy="auto-embody")
    startup_policy.flag_recovery_candidate(tmp_path, "wt-auto-cli", reason="host-epoch-changed", epoch="e2")

    liveness_map = {
        "22222222-2222-4222-8222-222222222205": "live",
        "22222222-2222-4222-8222-222222222206": "unknown",
    }
    cli_calls: list[str] = []
    acp_calls: list[str] = []
    sleeps: list[float] = []

    def _record_cli(rec: tracking.WorktreeRecord, _sid: str | None) -> tuple[bool, str]:
        cli_calls.append(rec.worktree_id)
        return True, "detached"

    def _record_acp(rec: tracking.WorktreeRecord, _sid: str | None) -> tuple[bool, str]:
        acp_calls.append(rec.worktree_id)
        return True, "resumed"

    # 1. Auth unavailable -> marks eligible worktrees pending_auth and launches nothing.
    blocked = startup_reconcile.reconcile_startup_policies(
        tmp_path,
        current_epoch="linux:env1:boot2",
        local_machine=local_machine,
        local_platform=local_platform,
        dry_run=False,
        stagger_seconds=1.5,
        liveness_probe=lambda sid: liveness_map.get(sid, "dead"),
        mux_probe=lambda: set(),
        acp_live_probe=lambda _rec: False,
        auth_readiness_check=lambda: (False, "vault-locked"),
        cli_launcher=_record_cli,
        acp_launcher=_record_acp,
        sleep_fn=sleeps.append,
    )
    assert blocked.auth_ready is False
    assert blocked.launched == []
    assert {item.worktree_id for item in blocked.pending_auth} == {"wt-auto-cli", "wt-auto-acp"}
    assert [item.worktree_id for item in blocked.reopen_tab_candidates] == ["wt-reopen"]
    assert cli_calls == [] and acp_calls == [] and sleeps == []
    assert startup_policy.load_startup_state(tmp_path, "wt-auto-cli").pending_auth is True

    # 2. Auth becomes ready -> launches only wt-auto-cli and wt-auto-acp with stagger between them.
    ran = startup_reconcile.reconcile_startup_policies(
        tmp_path,
        current_epoch="linux:env1:boot2",
        local_machine=local_machine,
        local_platform=local_platform,
        dry_run=False,
        stagger_seconds=1.5,
        liveness_probe=lambda sid: liveness_map.get(sid, "dead"),
        mux_probe=lambda: set(),
        acp_live_probe=lambda _rec: False,
        auth_readiness_check=lambda: (True, ""),
        cli_launcher=_record_cli,
        acp_launcher=_record_acp,
        sleep_fn=sleeps.append,
    )
    assert ran.auth_ready is True
    assert {item.worktree_id for item in ran.launched} == {"wt-auto-cli", "wt-auto-acp"}
    assert cli_calls == ["wt-auto-cli"]
    assert acp_calls == ["wt-auto-acp"]
    assert sleeps == [1.5]
    assert ran.failed == []

    cli_state = startup_policy.load_startup_state(tmp_path, "wt-auto-cli")
    assert cli_state.pending_auth is False
    assert cli_state.recovery_candidate is False
    assert cli_state.last_reconciled_epoch == "linux:env1:boot2"

    # 3. Repeating in the same epoch is idempotent (skips already-reconciled).
    repeat = startup_reconcile.reconcile_startup_policies(
        tmp_path,
        current_epoch="linux:env1:boot2",
        local_machine=local_machine,
        local_platform=local_platform,
        dry_run=False,
        stagger_seconds=0.0,
        liveness_probe=lambda sid: liveness_map.get(sid, "dead"),
        mux_probe=lambda: set(),
        acp_live_probe=lambda _rec: False,
        auth_readiness_check=lambda: (True, ""),
        cli_launcher=_record_cli,
        acp_launcher=_record_acp,
    )
    assert repeat.launched == []
    assert any(s.worktree_id == "wt-auto-cli" and s.reason == "already-reconciled-this-epoch" for s in repeat.skipped)


def test_reconcile_failed_launch_preserves_recovery_and_epoch(tmp_path: Path) -> None:
    rec = _make_record(tmp_path, "wt-fail", interface="cli", head_session_id="33333333-3333-4333-8333-333333333301")
    startup_policy.update_startup_state(tmp_path, "wt-fail", startup_policy="auto-embody")
    startup_policy.flag_recovery_candidate(tmp_path, "wt-fail", reason="host-epoch-changed", epoch="e9")

    report = startup_reconcile.reconcile_startup_policies(
        tmp_path,
        current_epoch="e9",
        local_machine=rec.execution_machine,
        local_platform=rec.platform,
        dry_run=False,
        stagger_seconds=0.0,
        liveness_probe=lambda _sid: "dead",
        mux_probe=lambda: set(),
        auth_readiness_check=lambda: (True, ""),
        cli_launcher=lambda _rec, _sid: (False, "embody-exit-1"),
    )
    assert len(report.failed) == 1
    assert report.failed[0].worktree_id == "wt-fail"
    state = startup_policy.load_startup_state(tmp_path, "wt-fail")
    assert state.recovery_candidate is True
    assert state.last_reconciled_epoch == ""


def test_startup_reconcile_cli_dry_run_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _make_record(tmp_path, "wt-cli-rec", head_session_id="44444444-4444-4444-8444-444444444401")
    startup_policy.update_startup_state(tmp_path, "wt-cli-rec", startup_policy="auto-embody")
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(cfg, "detect_machine", lambda: rec.execution_machine)
    monkeypatch.setattr(cfg, "detect_platform", lambda: rec.platform)
    monkeypatch.setattr(startup_reconcile, "session_liveness", lambda _sid: "dead")
    monkeypatch.setattr(startup_reconcile, "_default_mux_probe", lambda: set())
    monkeypatch.setattr(startup_reconcile, "_default_auth_readiness_check", lambda: (True, ""))
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr(output, "_json_output", emitted.append)

    # Rejects mutually exclusive --apply and --dry-run.
    assert startup_reconcile_cli.run_startup_reconcile(["--apply", "--dry-run"]) == 2

    # Default (no --apply) runs dry-run preview.
    rc = startup_reconcile_cli.run_startup_reconcile(["--detect-crash", "--epoch", "e10", "--json"])
    assert rc == 0
    assert len(emitted) == 1
    data = emitted[0]
    assert data["ok"] is True
    assert data["dry_run"] is True
    assert [e["worktree_id"] for e in data["crash_detection"]["flagged"]] == ["wt-cli-rec"]
    assert [e["action"] for e in data["reconcile"]["launched"]] == ["would_launch"]
    assert not startup_policy.load_startup_state(tmp_path, "wt-cli-rec").recovery_candidate


def test_default_launchers_and_max_launches_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec_cli = _make_record(tmp_path, "wt-cap-1", interface="cli", head_session_id="55555555-5555-4555-8555-555555555501")
    rec_acp = _make_record(tmp_path, "wt-cap-2", interface="acp", head_session_id="55555555-5555-4555-8555-555555555502")
    startup_policy.update_startup_state(tmp_path, "wt-cap-1", startup_policy="auto-embody")
    startup_policy.update_startup_state(tmp_path, "wt-cap-2", startup_policy="auto-embody")

    # max_launches=1 launches only one worktree and skips the second with max-launches-reached.
    launched_ids: list[str] = []

    def _ok_launch(rec: tracking.WorktreeRecord, _sid: str | None) -> tuple[bool, str]:
        launched_ids.append(rec.worktree_id)
        return True, "ok"

    capped = startup_reconcile.reconcile_startup_policies(
        tmp_path,
        current_epoch="e-cap",
        local_machine=rec_cli.execution_machine,
        local_platform=rec_cli.platform,
        dry_run=False,
        stagger_seconds=0.0,
        max_launches=1,
        liveness_probe=lambda _sid: "dead",
        mux_probe=lambda: set(),
        acp_live_probe=lambda _rec: False,
        auth_readiness_check=lambda: (True, ""),
        cli_launcher=_ok_launch,
        acp_launcher=_ok_launch,
    )
    assert len(capped.launched) == 1
    assert len(launched_ids) == 1
    assert any(item.reason == "max-launches-reached" for item in capped.skipped)

    # Verify default CLI and ACP launchers invoke headless subprocesses with exact flags.
    seen_calls: list[tuple[list[str], dict[str, Any]]] = []
    next_stdout = '{"ok": true, "state": "live", "session_verified": true}'

    class _FakeCompleted:
        def __init__(self, stdout_text: str) -> None:
            self.returncode = 0
            self.stdout = stdout_text
            self.stderr = ""

    def _fake_run(argv: list[str], **kwargs: Any) -> _FakeCompleted:
        seen_calls.append((list(argv), dict(kwargs)))
        return _FakeCompleted(next_stdout)

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr(peer_launch_adapter, "explicit_context", lambda: False)
    monkeypatch.setattr(startup_reconcile, "_resolve_legacy_peer_launcher", lambda peer: [f"/opt/{peer}/bin/{peer}"])

    ok_cli, detail_cli = startup_reconcile._default_cli_launcher(rec_cli, None)
    assert ok_cli is True and detail_cli == "embody-live-verified"
    assert "embody" in seen_calls[0][0]
    assert "--worktree-id" in seen_calls[0][0] and "wt-cap-1" in seen_calls[0][0]
    assert "--wait-session-timeout" in seen_calls[0][0]

    # Exit 0 with state=starting / session_verified=false must NOT be treated as confirmed success.
    next_stdout = '{"version": 1, "state": "starting", "session_verified": false, "session_reason": "unregistered"}'
    ok_unconf, detail_unconf = startup_reconcile._default_cli_launcher(rec_cli, None)
    assert ok_unconf is False
    assert "cli-embody-unconfirmed" in detail_unconf and "state=starting" in detail_unconf
    next_stdout = '{"ok": true}'

    # Legacy non-cell ACP launch uses installed payload launcher and exact strict resume without --project.
    ok_acp, detail_acp = startup_reconcile._default_acp_launcher(rec_acp, None)
    assert ok_acp is True and detail_acp == "acp-resumed-strict"
    assert seen_calls[2][0] == [
        "/opt/agent-bridge/bin/agent-bridge",
        "--json",
        "resume",
        "--worktree-id",
        "wt-cap-2",
        "--strict",
    ]
    assert "--project" not in seen_calls[2][0]

    # Same-cell ACP launch routes explicitly through peer_launch_adapter (never PATH).
    peer_calls: list[tuple[str, tuple[str, ...]]] = []

    def _fake_peer_run(peer: str, *args: str, timeout: float, cwd: str | None = None) -> subprocess.CompletedProcess[str]:
        del timeout, cwd
        peer_calls.append((peer, args))
        return subprocess.CompletedProcess(args=[peer, *args], returncode=0, stdout='{"ok": true}', stderr="")

    monkeypatch.setattr(peer_launch_adapter, "explicit_context", lambda: True)
    monkeypatch.setattr(peer_launch_adapter, "run", _fake_peer_run)
    ok_cell, detail_cell = startup_reconcile._default_acp_launcher(rec_acp, None)
    assert ok_cell is True and detail_cell == "acp-resumed-strict"
    assert peer_calls == [
        ("agent-bridge", ("--json", "resume", "--worktree-id", "wt-cap-2", "--strict"))
    ]


def test_locked_update_bypasses_stale_batch_cache(tmp_path: Path) -> None:
    _make_record(tmp_path, "wt-batch-race")
    with startup_policy.startup_batch_scope():
        # Prime the batch cache while no sidecar exists yet.
        assert startup_policy.load_startup_state(tmp_path, "wt-batch-race").is_default
        # Simulate another process creating the sidecar on disk after the batch scan.
        sidecar = startup_policy.startup_path(tmp_path, "wt-batch-race")
        sidecar.write_text("startup_policy: auto-embody\n", encoding="utf-8")
        # Flagging recovery inside the same batch scope must preserve startup_policy.
        merged = startup_policy.flag_recovery_candidate(
            tmp_path, "wt-batch-race", reason="host-epoch-changed", epoch="e-race"
        )
        assert merged.startup_policy == "auto-embody"
        assert merged.recovery_candidate is True
        # Subsequent batch reads in the same scope also see the newly persisted sidecar.
        assert startup_policy.load_startup_state(tmp_path, "wt-batch-race").startup_policy == "auto-embody"


def test_reconcile_revalidates_eligibility_after_stagger(tmp_path: Path) -> None:
    rec1 = _make_record(tmp_path, "wt-stag-1", interface="cli", head_session_id="66666666-6666-4666-8666-666666666601")
    _make_record(tmp_path, "wt-stag-2", interface="cli", head_session_id="66666666-6666-4666-8666-666666666602")
    startup_policy.update_startup_state(tmp_path, "wt-stag-1", startup_policy="auto-embody")
    startup_policy.update_startup_state(tmp_path, "wt-stag-2", startup_policy="auto-embody")

    launched: list[str] = []

    def _revoke_second(_delay: float) -> None:
        # Operator switches wt-stag-2 back to manual during stagger delay.
        startup_policy.update_startup_state(tmp_path, "wt-stag-2", startup_policy="manual")

    def _launch(rec: tracking.WorktreeRecord, _sid: str | None) -> tuple[bool, str]:
        launched.append(rec.worktree_id)
        return True, "detached"

    report = startup_reconcile.reconcile_startup_policies(
        tmp_path,
        current_epoch="e-stag",
        local_machine=rec1.execution_machine,
        local_platform=rec1.platform,
        dry_run=False,
        stagger_seconds=1.0,
        liveness_probe=lambda _sid: "dead",
        mux_probe=lambda: set(),
        auth_readiness_check=lambda: (True, ""),
        cli_launcher=_launch,
        sleep_fn=_revoke_second,
    )
    assert launched == ["wt-stag-1"]
    assert any(s.worktree_id == "wt-stag-2" and s.reason == "policy-changed-manual" for s in report.skipped)


def test_default_auth_readiness_checks_copilot_and_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    (fake_home / ".copilot").mkdir(parents=True)
    custom_copilot = tmp_path / "custom-copilot"
    custom_copilot.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    monkeypatch.setenv("COPILOT_HOME", str(custom_copilot))
    for var in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(peer_launch_adapter, "explicit_context", lambda: False)
    monkeypatch.setattr(startup_reconcile, "_resolve_legacy_peer_launcher", lambda _peer: None)

    # Empty COPILOT_HOME without auth evidence must fail closed.
    ready, reason = startup_reconcile._default_auth_readiness_check()
    assert ready is False and reason == "copilot-auth-unavailable"

    # Auth evidence inside COPILOT_HOME (while ~/.copilot is empty) must be honored.
    (custom_copilot / "config.json").write_text(
        '{"logged_in_users": [{"login": "example-user"}]}', encoding="utf-8"
    )
    ready, reason = startup_reconcile._default_auth_readiness_check()
    assert ready is True and reason == ""

    # Installed vault uses `installer-readiness` JSON contract: locked -> pending_auth; unlocked -> ready.
    seen_vault_calls: list[tuple[str, tuple[str, ...]]] = []

    def _vault_locked(peer: str, *args: str, timeout: float, cwd: str | None = None) -> subprocess.CompletedProcess[str]:
        del timeout, cwd
        seen_vault_calls.append((peer, args))
        return subprocess.CompletedProcess(
            args=[peer, *args],
            returncode=0,
            stdout=(
                '{"schema":"copilot-extensions.module-readiness","version":1,'
                '"module":"agent-vault/runtime","state":"ready",'
                '"detail":"The configured agent-vault runtime and service are healthy and '
                'currently locked; unlock it explicitly when credential access is needed."}\n'
            ),
            stderr="",
        )

    monkeypatch.setattr(peer_launch_adapter, "explicit_context", lambda: True)
    monkeypatch.setattr(peer_launch_adapter, "run", _vault_locked)
    ready, reason = startup_reconcile._default_auth_readiness_check()
    assert ready is False and reason == "vault-locked"
    assert seen_vault_calls == [("agent-vault", ("installer-readiness",))]

    def _vault_unlocked(peer: str, *args: str, timeout: float, cwd: str | None = None) -> subprocess.CompletedProcess[str]:
        del timeout, cwd
        return subprocess.CompletedProcess(
            args=[peer, *args],
            returncode=0,
            stdout=(
                '{"schema":"copilot-extensions.module-readiness","version":1,'
                '"module":"agent-vault/runtime","state":"ready",'
                '"detail":"The configured agent-vault runtime and service are healthy and '
                'currently unlocked."}\n'
            ),
            stderr="",
        )

    monkeypatch.setattr(peer_launch_adapter, "run", _vault_unlocked)
    ready, reason = startup_reconcile._default_auth_readiness_check()
    assert ready is True and reason == ""


def test_configured_machine_alias_matches_local_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _make_record(tmp_path, "wt-alias-1", head_session_id="88888888-8888-4888-8888-888888888801")
    # Simulate a record stored under a configured machine alias differing from raw hostname.
    aliased_rec = tracking.WorktreeRecord(
        worktree_id=rec.worktree_id,
        branch=rec.branch,
        worktree_path=rec.worktree_path,
        repo=rec.repo,
        machine="configured-alias",
        platform="linux",
        started_at=rec.started_at,
        last_resumed_at=rec.last_resumed_at,
        resume_count=0,
        title=rec.title,
        status="active",
        completed_at=None,
        head_session=rec.head_session,
        sessions=rec.sessions,
    )
    startup_policy.update_startup_state(tmp_path, "wt-alias-1", startup_policy="auto-embody")
    monkeypatch.setattr(tracking, "list_records", lambda _dir: [aliased_rec])
    monkeypatch.setattr(
        cfg,
        "load_config",
        lambda: argparse.Namespace(
            machine="configured-alias",
            platform="linux",
            default_repo=argparse.Namespace(anchor=str(tmp_path)),
        ),
    )
    monkeypatch.setattr(cfg, "detect_machine", lambda *_a, **_kw: "raw-hostname")
    monkeypatch.setattr(cfg, "detect_platform", lambda: "linux")

    crash = startup_reconcile.detect_recovery_candidates(
        tmp_path,
        current_epoch="linux:env:b1",
        dry_run=True,
        liveness_probe=lambda _sid: "dead",
        mux_probe=lambda: set(),
    )
    assert [e.worktree_id for e in crash.flagged] == ["wt-alias-1"]

    rec_report = startup_reconcile.reconcile_startup_policies(
        tmp_path,
        current_epoch="linux:env:b1",
        dry_run=True,
        liveness_probe=lambda _sid: "dead",
        mux_probe=lambda: set(),
        auth_readiness_check=lambda: (True, ""),
    )
    assert [e.worktree_id for e in rec_report.launched] == ["wt-alias-1"]


def test_startup_reconcile_cli_derives_epoch_and_enforces_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _make_record(tmp_path, "wt-ep-1", head_session_id="77777777-7777-4777-8777-777777777701")
    startup_policy.update_startup_state(tmp_path, "wt-ep-1", startup_policy="auto-embody")
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(cfg, "detect_machine", lambda: rec.execution_machine)
    monkeypatch.setattr(cfg, "detect_platform", lambda: rec.platform)
    monkeypatch.setattr(startup_reconcile, "session_liveness", lambda _sid: "dead")
    monkeypatch.setattr(startup_reconcile, "_default_mux_probe", lambda: set())
    monkeypatch.setattr(startup_reconcile, "_default_auth_readiness_check", lambda: (True, ""))
    launches: list[str] = []

    def _fake_cli_launch(record: tracking.WorktreeRecord, _sid: str | None) -> tuple[bool, str]:
        launches.append(record.worktree_id)
        return True, "detached"

    monkeypatch.setattr(startup_reconcile, "_default_cli_launcher", _fake_cli_launch)
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr(output, "_json_output", emitted.append)

    # When local boot epoch cannot be derived, --apply fails closed unless --force or --epoch is given.
    monkeypatch.setattr(startup_reconcile, "resolve_local_boot_epoch", lambda: "")
    assert startup_reconcile_cli.run_startup_reconcile(["--apply", "--json"]) == 1
    assert launches == []

    # When local boot epoch is derived, first --apply launches once and second --apply is idempotent.
    monkeypatch.setattr(startup_reconcile, "resolve_local_boot_epoch", lambda: "linux:env1:boot42")
    emitted.clear()
    assert startup_reconcile_cli.run_startup_reconcile(["--apply", "--stagger", "0", "--json"]) == 0
    assert launches == ["wt-ep-1"]
    assert emitted[-1]["epoch"] == "linux:env1:boot42"

    assert startup_reconcile_cli.run_startup_reconcile(["--apply", "--stagger", "0", "--json"]) == 0
    assert launches == ["wt-ep-1"]  # not launched a second time in the same boot epoch


