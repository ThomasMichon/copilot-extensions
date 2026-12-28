"""Tests for targeted closeout reconciliation and target-verified local claim locality."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import (
    closeout_reconcile as cr,
    config as cfg,
    doctor_cli_parser,
    doctor_dispatch,
    execution_spaces,
    git_ops,
    obligations,
    prune,
    record_reporting,
    session_liveness,
    sessions,
    tracking,
)


def _write_record(
    tracking_dir: Path,
    *,
    worktree_id: str,
    repo: str,
    worktree_path: Path,
    machine: str = "alias-host",
    status: str = "active",
    sessions_list: list[tracking.SessionEntry] | None = None,
    resources: list[tracking.ResourceClaim] | None = None,
    prs: list[tracking.PRRecord] | None = None,
    controllers: list[tracking.ControllerRelation] | None = None,
    follow_up: bool = False,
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
        completed_at="2026-12-02T00:00:00" if status in ("finalized", "archived") else None,
        status=status,  # type: ignore[arg-type]
        follow_up=follow_up,
        sessions=list(sessions_list or []),
        resources=list(resources or []),
        prs=list(prs or []),
        controllers=list(controllers or []),
        controller_revision=max((c.relation_revision for c in (controllers or ())), default=0),
    )
    tracking.save_record(rec, yaml_path)
    return tracking.load_record(yaml_path)


@pytest.fixture
def env_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    home = tmp_path / "home"
    home.mkdir()
    state_dir = home / ".copilot" / "session-state"
    state_dir.mkdir(parents=True)
    wt_root = tmp_path / "worktrees"
    wt_root.mkdir()

    monkeypatch.setattr(cfg, "project_dir", lambda name: home / f".{name}")
    monkeypatch.setattr(execution_spaces, "project_record_config", lambda _rec: SimpleNamespace(machine="alias-host"))
    monkeypatch.setattr(execution_spaces, "registry_for_config", lambda _cfg: {})
    monkeypatch.setattr(execution_spaces, "require_record_mutation", lambda _rec, _cfg=None: None)
    monkeypatch.setattr(execution_spaces, "require_project_record_mutation", lambda _rec: None)
    monkeypatch.setattr(record_reporting, "require_current_subject", lambda _rec, _cfg=None: None)
    monkeypatch.setattr(
        record_reporting,
        "current_context",
        lambda _repo: SimpleNamespace(
            machine="alias-host",
            execution_machine="alias-host",
            hostname="legacy-hostname",
            environment="linux",
            unavailable=False,
        ),
    )
    monkeypatch.setattr(
        sessions,
        "verify_worktree_active",
        lambda _rec, strict=True: SimpleNamespace(probes_ok=True, active=False, mux_live=False),
    )
    monkeypatch.setattr(
        sessions,
        "has_mux_session",
        lambda _wid, strict=True: False,
    )
    monkeypatch.setattr(
        session_liveness,
        "session_liveness",
        lambda _sid: "dead",
    )
    monkeypatch.setattr(git_ops, "is_clean", lambda cwd=None: True)
    from agent_worktrees import closeout_locality

    monkeypatch.setattr(
        closeout_locality,
        "checkout_strictly_clean",
        lambda cwd: (bool(git_ops.is_clean(cwd=cwd)), "" if git_ops.is_clean(cwd=cwd) else "child checkout has uncommitted/untracked changes"),
    )
    return {"home": home, "state_dir": state_dir, "wt_root": wt_root}


def test_duplicate_alias_finalized_self_session_claims_released_atomically(
    env_setup: dict[str, Path],
) -> None:
    tdir = env_setup["home"] / ".app" / "worktrees"
    rec = _write_record(
        tdir,
        worktree_id="wt-fin",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-fin",
        status="finalized",
        sessions_list=[
            tracking.SessionEntry(
                session_id="sess-concluded",
                started_at="2026-12-01T00:00:00",
                state="concluded",
            )
        ],
        resources=[
            tracking.ResourceClaim(
                kind="session",
                ref="legacy-hostname/app/wt-fin#sess-concluded",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            ),
            tracking.ResourceClaim(
                kind="session",
                ref="alias-host/app/wt-fin#sess-concluded",
                created_at="2026-12-01T00:01:00",
                state=obligations.ACTIVE,
            ),
        ],
    )
    # Preview is report-only
    preview = cr.run_closeout_reconcile(
        records=[rec], apply=False, session_state_dir=env_setup["state_dir"],
    )
    assert preview["repairable_count"] == 1
    assert preview["applied_count"] == 0
    assert len([c for c in tracking.load_record(tdir / "wt-fin.yaml").resources if c.is_live]) == 2

    # Fix settles both alias-equivalent claims atomically and writes backup/audit
    applied = cr.run_closeout_reconcile(
        records=[rec], apply=True, session_state_dir=env_setup["state_dir"],
    )
    assert applied["applied_count"] == 1
    reloaded = tracking.load_record(tdir / "wt-fin.yaml")
    assert all(c.state == obligations.RELEASED for c in reloaded.resources)
    assert (tdir / "wt-fin" / "closeout-reconcile-audit" / "audit.jsonl").is_file()


def test_unregistered_foreign_hostname_and_live_process_veto_self_claim_release(
    env_setup: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tdir = env_setup["home"] / ".app" / "worktrees"
    # Unregistered foreign hostname in claim group must veto the ENTIRE group
    rec_foreign = _write_record(
        tdir,
        worktree_id="wt-foreign-alias",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-foreign-alias",
        status="finalized",
        sessions_list=[
            tracking.SessionEntry(
                session_id="sess-f1",
                started_at="2026-12-01T00:00:00",
                state="concluded",
            )
        ],
        resources=[
            tracking.ResourceClaim(
                kind="session",
                ref="alias-host/app/wt-foreign-alias#sess-f1",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            ),
            tracking.ResourceClaim(
                kind="session",
                ref="unregistered-box/app/wt-foreign-alias#sess-f1",
                created_at="2026-12-01T00:01:00",
                state=obligations.ACTIVE,
            ),
        ],
    )
    res_foreign = cr.run_closeout_reconcile(
        records=[rec_foreign], apply=True, session_state_dir=env_setup["state_dir"],
    )
    assert res_foreign["applied_count"] == 0
    assert len([c for c in tracking.load_record(tdir / "wt-foreign-alias.yaml").resources if c.is_live]) == 2

    # Absent session directory settles when inactive, but live process vetoes release
    rec_absent = _write_record(
        tdir,
        worktree_id="wt-absent-dir",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-absent-dir",
        status="finalized",
        sessions_list=[
            tracking.SessionEntry(
                session_id="sess-gone",
                started_at="2026-12-01T00:00:00",
                state="active",
            )
        ],
        resources=[
            tracking.ResourceClaim(
                kind="session",
                ref="alias-host/app/wt-absent-dir#sess-gone",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            ),
        ],
    )
    monkeypatch.setattr(
        sessions,
        "verify_worktree_active",
        lambda _rec, strict=True: SimpleNamespace(probes_ok=True, active=True),
    )
    res_live = cr.run_closeout_reconcile(
        records=[rec_absent], apply=True, session_state_dir=env_setup["state_dir"],
    )
    assert res_live["applied_count"] == 0
    assert tracking.load_record(tdir / "wt-absent-dir.yaml").resources[0].state == obligations.ACTIVE

    # Once inactive, absent session directory on finalized record settles cleanly
    monkeypatch.setattr(
        sessions,
        "verify_worktree_active",
        lambda _rec, strict=True: SimpleNamespace(probes_ok=True, active=False),
    )
    res_ok = cr.run_closeout_reconcile(
        records=[rec_absent], apply=True, session_state_dir=env_setup["state_dir"],
    )
    assert res_ok["applied_count"] == 1
    assert tracking.load_record(tdir / "wt-absent-dir.yaml").resources[0].state == obligations.RELEASED


def test_settled_child_claim_and_terminal_controller_reconciliation(
    env_setup: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tdir = env_setup["home"] / ".app" / "worktrees"
    child_clean = _write_record(
        tdir,
        worktree_id="wt-child-done",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-child-done",
        status="finalized",
    )
    child_dirty = _write_record(
        tdir,
        worktree_id="wt-child-dirty",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-child-dirty",
        status="finalized",
    )
    parent = _write_record(
        tdir,
        worktree_id="wt-parent",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-parent",
        status="active",
        resources=[
            tracking.ResourceClaim(
                kind="worktree",
                ref="legacy-hostname/app/wt-child-done",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            ),
            tracking.ResourceClaim(
                kind="worktree",
                ref="alias-host/app/wt-child-dirty",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            ),
        ],
    )
    # Child whose controller worktree is finalized and has no active claim back on it
    term_ctrl = _write_record(
        tdir,
        worktree_id="wt-term-ctrl",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-term-ctrl",
        status="finalized",
    )
    controlled_child = _write_record(
        tdir,
        worktree_id="wt-controlled",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-controlled",
        status="active",
        controllers=[
            tracking.ControllerRelation(
                kind="worktree",
                source="owner-ref",
                controller_ref="alias-host/app/wt-term-ctrl",
                state="active",
                relation_revision=1,
                created_at="2026-12-01T00:00:00",
            )
        ],
    )

    monkeypatch.setattr(
        git_ops,
        "is_clean",
        lambda cwd=None: "wt-child-dirty" not in str(cwd or ""),
    )

    res = cr.run_closeout_reconcile(
        records=[parent, child_clean, child_dirty, term_ctrl, controlled_child],
        apply=True,
        session_state_dir=env_setup["state_dir"],
    )
    assert res["applied_count"] == 2
    p_reloaded = tracking.load_record(tdir / "wt-parent.yaml")
    by_ref = {c.ref: c.state for c in p_reloaded.resources}
    assert by_ref["legacy-hostname/app/wt-child-done"] == obligations.RELEASED
    assert by_ref["alias-host/app/wt-child-dirty"] == obligations.ACTIVE

    c_reloaded = tracking.load_record(tdir / "wt-controlled.yaml")
    assert len(c_reloaded.controllers) == 1
    assert c_reloaded.controllers[0].state == "ended"


def test_cross_machine_claim_count_respects_target_verified_local_alias(
    env_setup: dict[str, Path],
) -> None:
    tdir = env_setup["home"] / ".app" / "worktrees"
    _write_record(
        tdir,
        worktree_id="wt-local-sib",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-local-sib",
        status="active",
    )
    holder = _write_record(
        tdir,
        worktree_id="wt-holder",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-holder",
        machine="alias-host",
        status="active",
        resources=[
            # Legacy hostname pointing to a REAL local target -> NOT cross-machine
            tracking.ResourceClaim(
                kind="worktree",
                ref="legacy-hostname/app/wt-local-sib",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            ),
            # Unregistered remote machine -> STILL cross-machine
            tracking.ResourceClaim(
                kind="worktree",
                ref="remote-box/app/wt-remote-sib",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            ),
        ],
    )
    assert prune.cross_machine_claim_count(holder) == 1


def test_doctor_closeout_cli_validation(capfd: pytest.CaptureFixture[str]) -> None:
    root = argparse.ArgumentParser()
    sub = root.add_subparsers(dest="cmd")
    doctor_cli_parser.add_parser(sub)

    missing_flag = root.parse_args(["doctor", "--closeout-worktree", "wt-1", "--json"])
    assert doctor_dispatch.dispatch_targeted(missing_flag) == 1
    assert "requires --reconcile-closeout" in json.loads(capfd.readouterr().out)["error"]

    conflict = root.parse_args(["doctor", "--reconcile-closeout", "--gc-sessions", "--json"])
    assert doctor_dispatch.dispatch_targeted(conflict) == 1
    assert "gc-sessions" in json.loads(capfd.readouterr().out)["error"]


def test_mux_live_string_liveness_unqualified_child_and_at_rest_claim_hardening(
    env_setup: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tdir = env_setup["home"] / ".app" / "worktrees"
    rec = _write_record(
        tdir,
        worktree_id="wt-mux-live",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-mux-live",
        status="finalized",
        sessions_list=[
            tracking.SessionEntry(session_id="sess-m1", started_at="2026-12-01T00:00:00", state="concluded"),
        ],
        resources=[
            tracking.ResourceClaim(
                kind="session",
                ref="alias-host/app/wt-mux-live#sess-m1",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            )
        ],
    )
    # 1. mux_live=True with active=False MUST veto release
    monkeypatch.setattr(
        sessions,
        "verify_worktree_active",
        lambda _rec, strict=True: SimpleNamespace(probes_ok=True, active=False, mux_live=True),
    )
    assert cr.run_closeout_reconcile(records=[rec], apply=True, session_state_dir=env_setup["state_dir"])["applied_count"] == 0

    # 2. String verdict "live" from session_liveness MUST veto release
    monkeypatch.setattr(
        sessions,
        "verify_worktree_active",
        lambda _rec, strict=True: SimpleNamespace(probes_ok=True, active=False, mux_live=False),
    )
    monkeypatch.setattr(session_liveness, "session_liveness", lambda _sid: "live")
    assert cr.run_closeout_reconcile(records=[rec], apply=True, session_state_dir=env_setup["state_dir"])["applied_count"] == 0

    # 3. Unqualified legacy outbound worktree claim on finalized controller MUST veto ending controller relation
    monkeypatch.setattr(session_liveness, "session_liveness", lambda _sid: "dead")
    ctrl_with_unqual = _write_record(
        tdir,
        worktree_id="wt-ctrl-unqual",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-ctrl-unqual",
        status="finalized",
        resources=[
            tracking.ResourceClaim(
                kind="worktree",
                ref="wt-child-unqual",
                created_at="2026-12-01T00:00:00",
                state=obligations.AT_REST,
            )
        ],
    )
    child_unqual = _write_record(
        tdir,
        worktree_id="wt-child-unqual",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-child-unqual",
        status="active",
        controllers=[
            tracking.ControllerRelation(
                kind="worktree",
                source="owner-ref",
                controller_ref="alias-host/app/wt-ctrl-unqual",
                state="active",
                relation_revision=1,
                created_at="2026-12-01T00:00:00",
            )
        ],
    )
    res_unqual = cr.run_closeout_reconcile(
        records=[ctrl_with_unqual, child_unqual],
        apply=True,
        session_state_dir=env_setup["state_dir"],
    )
    assert res_unqual["applied_count"] == 0
    assert tracking.load_record(tdir / "wt-child-unqual.yaml").controllers[0].state == "active"

    # 4. Held at-rest qualified child worktree claim IS settled once child is finalized & clean
    child_done = _write_record(
        tdir,
        worktree_id="wt-atrest-child",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-atrest-child",
        status="finalized",
    )
    parent_atrest = _write_record(
        tdir,
        worktree_id="wt-atrest-parent",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-atrest-parent",
        status="finalized",
        resources=[
            tracking.ResourceClaim(
                kind="worktree",
                ref="alias-host/app/wt-atrest-child",
                created_at="2026-12-01T00:00:00",
                state=obligations.AT_REST,
            )
        ],
    )
    res_atrest = cr.run_closeout_reconcile(
        records=[parent_atrest, child_done],
        apply=True,
        session_state_dir=env_setup["state_dir"],
    )
    assert res_atrest["applied_count"] == 1
    assert tracking.load_record(tdir / "wt-atrest-parent.yaml").resources[0].state == obligations.RELEASED


def test_absent_dir_live_pid_unconfirmed_merged_pr_rebind_fence_and_multiple_absent_dirs(
    env_setup: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tdir = env_setup["home"] / ".app" / "worktrees"

    # 1. Missing session directory with a LIVE recorded PID MUST veto release
    rec_live_pid = _write_record(
        tdir,
        worktree_id="wt-live-pid",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-live-pid",
        status="finalized",
        sessions_list=[
            tracking.SessionEntry(
                session_id="sess-bare-live",
                started_at="2026-12-01T00:00:00",
                pid=424242,
            ),
        ],
        resources=[
            tracking.ResourceClaim(
                kind="session",
                ref="alias-host/app/wt-live-pid#sess-bare-live",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            )
        ],
    )
    monkeypatch.setattr(session_liveness, "session_liveness", lambda _sid: "unknown")
    monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid, **_kw: pid == 424242)
    monkeypatch.setattr(
        sessions,
        "verify_worktree_active",
        lambda rec, strict=True: SimpleNamespace(
            probes_ok=(len(rec.sessions or ()) == 0),
            active=False,
            mux_live=False,
            mux_probe_ok=True,
        ),
    )
    res_live = cr.run_closeout_reconcile(
        records=[rec_live_pid],
        apply=True,
        session_state_dir=env_setup["state_dir"],
    )
    assert res_live["applied_count"] == 0
    assert tracking.load_record(tdir / "wt-live-pid.yaml").resources[0].state == obligations.ACTIVE

    # 2. Multiple absent session directories (plus an already-released historical absent session)
    #    with provably dead PIDs MUST all recover cleanly while remaining atomic per group.
    rec_multi = _write_record(
        tdir,
        worktree_id="wt-multi-absent",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-multi-absent",
        status="finalized",
        sessions_list=[
            tracking.SessionEntry(session_id="sess-gone-1", started_at="2026-12-01T00:00:00", pid=11111),
            tracking.SessionEntry(session_id="sess-gone-2", started_at="2026-12-01T00:01:00", pid=22222),
            tracking.SessionEntry(session_id="sess-hist-released", started_at="2026-12-01T00:02:00", pid=33333),
        ],
        resources=[
            tracking.ResourceClaim(
                kind="session",
                ref="alias-host/app/wt-multi-absent#sess-gone-1",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            ),
            tracking.ResourceClaim(
                kind="session",
                ref="alias-host/app/wt-multi-absent#sess-gone-2",
                created_at="2026-12-01T00:01:00",
                state=obligations.ACTIVE,
            ),
            tracking.ResourceClaim(
                kind="session",
                ref="alias-host/app/wt-multi-absent#sess-hist-released",
                created_at="2026-12-01T00:02:00",
                state=obligations.RELEASED,
            ),
        ],
    )
    res_multi = cr.run_closeout_reconcile(
        records=[rec_multi],
        apply=True,
        session_state_dir=env_setup["state_dir"],
    )
    assert res_multi["applied_count"] == 2
    reloaded_multi = tracking.load_record(tdir / "wt-multi-absent.yaml")
    assert all(c.state == obligations.RELEASED for c in reloaded_multi.resources)

    # 3. Same-source session rebind updating entry.pid without advancing lifecycle_revision
    #    between observation and lock acquisition MUST fail the fence and preserve the claim.
    rec_rebind = _write_record(
        tdir,
        worktree_id="wt-rebind-race",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-rebind-race",
        status="finalized",
        sessions_list=[
            tracking.SessionEntry(session_id="sess-rb", started_at="2026-12-01T00:00:00", pid=55555),
        ],
        resources=[
            tracking.ResourceClaim(
                kind="session",
                ref="alias-host/app/wt-rebind-race#sess-rb",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            ),
        ],
    )
    rb_findings = cr.audit_closeout([rec_rebind], session_state_dir=env_setup["state_dir"])
    rb_finding = next(f for f in rb_findings if f.kind == "finalized-self-session-claims")
    assert rb_finding.repairable is True
    real_groups = cr._finalized_self_session_groups

    def mutating_groups(record: tracking.WorktreeRecord, **kwargs: Any) -> Any:
        out = real_groups(record, **kwargs)
        # Simulate a same-source session rebind changing entry.pid on disk without touching lifecycle_revision
        on_disk = tracking.load_record(tdir / "wt-rebind-race.yaml")
        assert on_disk.sessions is not None
        on_disk.sessions[0].pid = 99999
        tracking.save_record(on_disk, tdir / "wt-rebind-race.yaml")
        return out

    monkeypatch.setattr(cr, "_finalized_self_session_groups", mutating_groups)
    res_rebind = cr._apply_finding(
        rb_finding,
        yaml_path=tdir / "wt-rebind-race.yaml",
        session_state_dir=env_setup["state_dir"],
    )
    assert res_rebind["applied"] is False
    assert "changed during observation" in res_rebind["reason"]
    assert tracking.load_record(tdir / "wt-rebind-race.yaml").resources[0].state == obligations.ACTIVE
    monkeypatch.setattr(cr, "_finalized_self_session_groups", real_groups)

    # 4. Unconfirmed cached merged PR (provider_confirmed_terminal=False) MUST keep parent worktree claim blocked
    child_unconf = _write_record(
        tdir,
        worktree_id="wt-child-unconf-pr",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-child-unconf-pr",
        status="finalized",
        prs=[
            tracking.PRRecord(
                pr_id="pr-unconf-1",
                number=777,
                url="https://github.com/example/repo/pull/777",
                branch="pr/unconf",
                state="merged",
                provider="github",
                repo="example/repo",
                provider_confirmed_terminal=False,
            )
        ],
    )
    parent_unconf = _write_record(
        tdir,
        worktree_id="wt-parent-unconf",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-parent-unconf",
        status="active",
        resources=[
            tracking.ResourceClaim(
                kind="worktree",
                ref="alias-host/app/wt-child-unconf-pr",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            )
        ],
    )
    monkeypatch.setattr(
        sessions,
        "verify_worktree_active",
        lambda _rec, strict=True: SimpleNamespace(probes_ok=True, active=False, mux_live=False, mux_probe_ok=True),
    )
    monkeypatch.setattr(git_ops, "is_clean", lambda cwd=None: True)
    res_unconf = cr.run_closeout_reconcile(
        records=[parent_unconf, child_unconf],
        apply=True,
        session_state_dir=env_setup["state_dir"],
    )
    assert res_unconf["applied_count"] == 0
    assert tracking.load_record(tdir / "wt-parent-unconf.yaml").resources[0].state == obligations.ACTIVE

    # Once provider_confirmed_terminal=True is recorded, parent worktree claim settles cleanly
    confirmed_child = tracking.load_record(tdir / "wt-child-unconf-pr.yaml")
    confirmed_child.prs[0].provider_confirmed_terminal = True
    tracking.save_record(confirmed_child, tdir / "wt-child-unconf-pr.yaml")
    res_conf = cr.run_closeout_reconcile(
        records=[parent_unconf, tracking.load_record(tdir / "wt-child-unconf-pr.yaml")],
        apply=True,
        session_state_dir=env_setup["state_dir"],
    )
    assert res_conf["applied_count"] == 1
    assert tracking.load_record(tdir / "wt-parent-unconf.yaml").resources[0].state == obligations.RELEASED


def test_registered_windows_vs_wsl_execution_space_and_protected_cached_pr_claims(
    env_setup: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tdir = env_setup["home"] / ".app" / "worktrees"

    # 1. Registered Windows execution space sharing the WSL guest's physical hostname
    #    MUST NOT be classified as a local alias from WSL.
    wsl_rec = _write_record(
        tdir,
        worktree_id="wt-wsl",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-wsl",
        machine="example-host",
        status="finalized",
    )
    entries = {
        "example-host": cfg.MachineEntry(key="example-host", display_name="example-host", execution_platform="windows"),
        "example-host-wsl": cfg.MachineEntry(key="example-host-wsl", display_name="example-host-wsl", execution_platform="wsl"),
    }
    monkeypatch.setattr(
        record_reporting,
        "current_context",
        lambda _proj=None: SimpleNamespace(
            machine="example-host-wsl",
            execution_machine="example-host-wsl",
            hostname="example-host",
            environment="wsl",
            unavailable=False,
        ),
    )
    monkeypatch.setattr(execution_spaces, "project_record_config", lambda _rec: SimpleNamespace(machine="example-host-wsl"))
    monkeypatch.setattr(execution_spaces, "registry_for_config", lambda _cfg: entries)

    def _require_owner(machine: str, _receiving: Any, *, canonical_ref: bool = False) -> str:
        if machine == "example-host-wsl":
            return "example-host-wsl"
        raise execution_spaces.ExecutionSpaceError(f"foreign execution space: {machine}")

    monkeypatch.setattr(execution_spaces, "require_owner_identity", _require_owner)
    assert cr.is_proven_local_machine_alias("example-host", wsl_rec) is False
    assert cr.is_proven_local_machine_alias("example-host-wsl", wsl_rec) is True

    # 2. Protected (producer-owned and opaque) cached terminal PR claims MUST be preserved
    #    without aborting --fix, while an eligible terminal PR claim in the same record settles.
    rec_prs = _write_record(
        tdir,
        worktree_id="wt-mixed-prs",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-mixed-prs",
        status="active",
        prs=[
            tracking.PRRecord(
                pr_id="pr-101",
                number=101,
                url="https://github.com/example/repo/pull/101",
                branch="pr/101",
                state="merged",
                provider="github",
                repo="example/repo",
                provider_confirmed_terminal=True,
            ),
            tracking.PRRecord(
                pr_id="pr-102",
                number=102,
                url="https://github.com/example/repo/pull/102",
                branch="pr/102",
                state="closed",
                provider="github",
                repo="example/repo",
                provider_confirmed_terminal=True,
            ),
            tracking.PRRecord(
                pr_id="pr-103",
                number=103,
                url="https://github.com/example/repo/pull/103",
                branch="pr/103",
                state="closed",
                provider="github",
                repo="example/repo",
                provider_confirmed_terminal=True,
            ),
        ],
        resources=[
            tracking.ResourceClaim(
                kind="pr",
                ref="https://github.com/example/repo/pull/101",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            ),
            tracking.ResourceClaim(
                kind="pr",
                ref="https://github.com/example/repo/pull/102",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            ),
            tracking.ResourceClaim(
                kind="pr",
                ref="https://github.com/example/repo/pull/103",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
                metadata_opaque=True,
            ),
        ],
    )
    # Mark PR #102's claim as producer-owned on disk (as written by a producer transaction)
    import yaml as _yaml

    mixed_path = tdir / "wt-mixed-prs.yaml"
    raw_doc = _yaml.safe_load(mixed_path.read_text(encoding="utf-8"))
    for res_entry in raw_doc["resources"]:
        if res_entry["ref"] == "https://github.com/example/repo/pull/102":
            res_entry["producer"] = {"plugin": "external-plugin", "version": "1.0.0", "token": "tok-102"}
    mixed_path.write_text(_yaml.safe_dump(raw_doc, sort_keys=False), encoding="utf-8")
    rec_prs = tracking.load_record(mixed_path)
    assert any(c.ref.endswith("/102") and c.has_producer for c in rec_prs.resources)
    res_prs = cr.run_closeout_reconcile(
        records=[rec_prs],
        apply=True,
        session_state_dir=env_setup["state_dir"],
    )
    assert res_prs["applied_count"] == 1
    reloaded_prs = tracking.load_record(tdir / "wt-mixed-prs.yaml")
    states = {c.ref: c.state for c in reloaded_prs.resources}
    assert states["https://github.com/example/repo/pull/101"] == obligations.RELEASED
    assert states["https://github.com/example/repo/pull/102"] == obligations.ACTIVE
    assert states["https://github.com/example/repo/pull/103"] == obligations.ACTIVE


def test_child_controller_pid_absent_dir_cross_project_cache_probe_budget_and_lock_timeout(
    env_setup: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tdir = env_setup["home"] / ".app" / "worktrees"
    other_tdir = env_setup["home"] / ".other" / "worktrees"
    cr.clear_locality_cache()

    # 1. Live recorded PID on finalized child/controller MUST veto settlement even when mux & locks are absent
    live_child = _write_record(
        tdir,
        worktree_id="wt-live-child",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-live-child",
        status="finalized",
        sessions_list=[tracking.SessionEntry(session_id="sess-lc", started_at="2026-12-01T00:00:00", pid=77701)],
    )
    parent_lc = _write_record(
        tdir,
        worktree_id="wt-parent-lc",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-parent-lc",
        status="active",
        resources=[
            tracking.ResourceClaim(
                kind="worktree",
                ref="alias-host/app/wt-live-child",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            )
        ],
    )
    monkeypatch.setattr(session_liveness, "session_liveness", lambda _sid: "unknown")
    monkeypatch.setattr(session_liveness, "copilot_pid_state", lambda pid, **_kw: pid == 77701)
    monkeypatch.setattr(
        sessions,
        "verify_worktree_active",
        lambda rec, strict=True: SimpleNamespace(
            probes_ok=(len(rec.sessions or ()) == 0),
            active=False,
            mux_live=False,
            mux_probe_ok=True,
        ),
    )
    monkeypatch.setattr(git_ops, "is_clean", lambda cwd=None: True)
    res_lc = cr.run_closeout_reconcile(
        records=[parent_lc, live_child],
        apply=True,
        session_state_dir=env_setup["state_dir"],
    )
    assert res_lc["applied_count"] == 0
    assert tracking.load_record(tdir / "wt-parent-lc.yaml").resources[0].state == obligations.ACTIVE

    # 2. Finalized child & controller with deleted historical session dirs and dead PIDs recover cleanly
    dead_child = _write_record(
        tdir,
        worktree_id="wt-dead-child",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-dead-child",
        status="finalized",
        sessions_list=[tracking.SessionEntry(session_id="sess-dc", started_at="2026-12-01T00:00:00", pid=77702)],
    )
    parent_dc = _write_record(
        tdir,
        worktree_id="wt-parent-dc",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-parent-dc",
        status="active",
        resources=[
            tracking.ResourceClaim(
                kind="worktree",
                ref="alias-host/app/wt-dead-child",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            )
        ],
    )
    dead_ctrl = _write_record(
        tdir,
        worktree_id="wt-dead-ctrl",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-dead-ctrl",
        status="finalized",
        sessions_list=[tracking.SessionEntry(session_id="sess-ctrl-gone", started_at="2026-12-01T00:00:00", pid=77703)],
    )
    child_of_dead_ctrl = _write_record(
        tdir,
        worktree_id="wt-child-dc",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-child-dc",
        status="active",
        controllers=[
            tracking.ControllerRelation(
                kind="worktree",
                source="owner-ref",
                controller_ref="alias-host/app/wt-dead-ctrl",
                state="active",
                relation_revision=1,
                created_at="2026-12-01T00:00:00",
            )
        ],
    )
    res_dc = cr.run_closeout_reconcile(
        records=[parent_dc, dead_child, dead_ctrl, child_of_dead_ctrl],
        apply=True,
        session_state_dir=env_setup["state_dir"],
    )
    assert res_dc["applied_count"] == 2
    assert tracking.load_record(tdir / "wt-parent-dc.yaml").resources[0].state == obligations.RELEASED
    assert tracking.load_record(tdir / "wt-child-dc.yaml").controllers[0].state == "ended"

    # 3. Cross-project target registry lookup + locality cache work-count & invalidation
    target_other = _write_record(
        other_tdir,
        worktree_id="wt-xproj-target",
        repo="other",
        worktree_path=env_setup["wt_root"] / "wt-xproj-target",
        status="finalized",
    )
    holder_x = _write_record(
        tdir,
        worktree_id="wt-xproj-holder",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-xproj-holder",
        status="active",
        resources=[
            tracking.ResourceClaim(
                kind="worktree",
                ref="other-alias/other/wt-xproj-target",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            )
        ],
    )
    cfg_calls = [0]

    def _proj_cfg(rec: tracking.WorktreeRecord) -> Any:
        cfg_calls[0] += 1
        return SimpleNamespace(repo=rec.repo, machine="alias-host")

    monkeypatch.setattr(execution_spaces, "project_record_config", _proj_cfg)
    monkeypatch.setattr(
        execution_spaces,
        "registry_for_config",
        lambda c: (
            {"other-alias": cfg.MachineEntry(key="other-alias", display_name="other-alias", execution_platform="linux")}
            if getattr(c, "repo", "") == "other"
            else {}
        ),
    )
    monkeypatch.setattr(
        execution_spaces,
        "require_owner_identity",
        lambda machine, _c, canonical_ref=False: machine if machine == "other-alias" else None,
    )
    cr.clear_locality_cache()
    assert prune.cross_machine_claim_count(holder_x) == 0
    assert cfg_calls[0] == 1
    # Second status calculation reuses cached locality without re-reading project config
    assert prune.cross_machine_claim_count(holder_x) == 0
    assert cfg_calls[0] == 1
    # Explicit invalidation forces fresh lookup
    cr.clear_locality_cache()
    assert prune.cross_machine_claim_count(holder_x) == 0
    assert cfg_calls[0] == 2
    assert target_other.worktree_id == "wt-xproj-target"

    # 4. Probe-budget check: 3 repairable self-session groups on one record run O(1) worktree probes
    #    and O(N) session probes (not quadratic O(N^2)) across audit + batched apply.
    probe_calls = [0]
    sess_probe_calls = [0]

    def _counting_probe(rec: tracking.WorktreeRecord, strict: bool = True) -> Any:
        probe_calls[0] += 1
        return SimpleNamespace(probes_ok=True, active=False, mux_live=False, mux_probe_ok=True)

    def _counting_sess_probe(_sid: str) -> str:
        sess_probe_calls[0] += 1
        return "dead"

    monkeypatch.setattr(sessions, "verify_worktree_active", _counting_probe)
    monkeypatch.setattr(session_liveness, "session_liveness", _counting_sess_probe)
    rec_budget = _write_record(
        tdir,
        worktree_id="wt-budget",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-budget",
        status="finalized",
        sessions_list=[
            tracking.SessionEntry(session_id=f"sess-b{i}", started_at="2026-12-01T00:00:00", state="concluded")
            for i in range(3)
        ],
        resources=[
            tracking.ResourceClaim(
                kind="session",
                ref=f"alias-host/app/wt-budget#sess-b{i}",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            )
            for i in range(3)
        ],
    )
    res_budget = cr.run_closeout_reconcile(
        records=[rec_budget],
        apply=True,
        session_state_dir=env_setup["state_dir"],
    )
    assert res_budget["applied_count"] == 3
    # 1 audit worktree probe + 1 batched apply worktree probe = 2 (O(1), not O(N))
    assert probe_calls[0] == 2
    # Bounded linear session probes across audit + batched apply (never quadratic)
    assert sess_probe_calls[0] <= 12

    # 5. Lock TimeoutError on one finding records an unapplied action and continues to apply remaining findings
    rec_busy = _write_record(
        tdir,
        worktree_id="wt-busy",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-busy",
        status="finalized",
        sessions_list=[tracking.SessionEntry(session_id="sess-busy", started_at="2026-12-01T00:00:00", state="concluded")],
        resources=[
            tracking.ResourceClaim(
                kind="session",
                ref="alias-host/app/wt-busy#sess-busy",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            )
        ],
    )
    rec_free = _write_record(
        tdir,
        worktree_id="wt-free",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-free",
        status="finalized",
        sessions_list=[tracking.SessionEntry(session_id="sess-free", started_at="2026-12-01T00:00:00", state="concluded")],
        resources=[
            tracking.ResourceClaim(
                kind="session",
                ref="alias-host/app/wt-free#sess-free",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            )
        ],
    )
    real_lock = tracking._RecordLock

    class _BusyOnceLock:
        def __init__(self, path: Path, *args: Any, **kwargs: Any) -> None:
            self._path = path
            self._inner = real_lock(path, *args, **kwargs)

        def __enter__(self) -> Any:
            if self._path.name == "wt-busy.yaml":
                raise TimeoutError("busy record lock")
            return self._inner.__enter__()

        def __exit__(self, *args: Any) -> Any:
            return self._inner.__exit__(*args)

    monkeypatch.setattr(tracking, "_RecordLock", _BusyOnceLock)
    res_timeout = cr.run_closeout_reconcile(
        records=[rec_busy, rec_free],
        apply=True,
        session_state_dir=env_setup["state_dir"],
    )
    assert res_timeout["applied_count"] == 1
    by_act = {a["worktree_id"]: a for a in res_timeout["actions"]}
    assert by_act["wt-busy"]["applied"] is False
    assert "timeout" in by_act["wt-busy"]["reason"]
    assert by_act["wt-free"]["applied"] is True

    # 6. Regular-file child checkout path MUST refuse claim settlement (not skip cleanliness check)
    monkeypatch.setattr(tracking, "_RecordLock", real_lock)
    file_wt_path = env_setup["wt_root"] / "wt-regular-file"
    file_wt_path.write_text("not a directory", encoding="utf-8")
    file_child = tracking.WorktreeRecord(
        worktree_id="wt-regular-file",
        branch="worktree/wt-regular-file",
        worktree_path=str(file_wt_path),
        repo="app",
        machine="alias-host",
        platform="linux",
        started_at="2026-12-01T00:00:00",
        last_resumed_at="2026-12-01T00:00:00",
        resume_count=0,
        title=None,
        completed_at="2026-12-02T00:00:00",
        status="finalized",
        sessions=[],
    )
    tracking.save_record(file_child, tdir / "wt-regular-file.yaml")
    ok_file, reason_file = cr._child_positively_at_rest(
        tracking.load_record(tdir / "wt-regular-file.yaml"),
        session_state_dir=env_setup["state_dir"],
    )
    assert ok_file is False
    assert "not a regular directory" in reason_file

    # 7. Rebound controller session MUST return unapplied BEFORE writing any audit entry
    ctrl_rb = _write_record(
        tdir,
        worktree_id="wt-ctrl-rb",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-ctrl-rb",
        status="finalized",
    )
    child_rb = _write_record(
        tdir,
        worktree_id="wt-child-rb",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-child-rb",
        status="active",
        controllers=[
            tracking.ControllerRelation(
                kind="worktree",
                source="owner-ref",
                controller_ref="alias-host/app/wt-ctrl-rb",
                controller_session_id="sess-new",
                state="active",
                relation_revision=2,
                created_at="2026-12-01T00:00:00",
            )
        ],
    )
    stale_ctrl_finding = cr.CloseoutFinding(
        worktree_id="wt-child-rb",
        repo="app",
        status="active",
        kind="terminal-controller-relation",
        repairable=True,
        detail="stale session selector",
        target_ref="alias-host/app/wt-ctrl-rb",
        session_id="sess-old",
    )
    res_ctrl_rb = cr._apply_finding(
        stale_ctrl_finding,
        yaml_path=tdir / "wt-child-rb.yaml",
        session_state_dir=env_setup["state_dir"],
    )
    assert res_ctrl_rb["applied"] is False
    assert "rebound" in res_ctrl_rb["reason"]
    assert not (tdir / "wt-child-rb" / "closeout-reconcile-audit" / "audit.jsonl").exists()
    assert ctrl_rb.worktree_id == "wt-ctrl-rb"
    assert child_rb.worktree_id == "wt-child-rb"

    # 8. Lock-scope guarantee: project_record_config MUST NOT run while _RecordLock is held
    in_lock = [False]
    cfg_called_in_lock = [False]

    class _TrackingLock:
        def __init__(self, path: Path, *args: Any, **kwargs: Any) -> None:
            self._inner = real_lock(path, *args, **kwargs)

        def __enter__(self) -> Any:
            in_lock[0] = True
            return self._inner.__enter__()

        def __exit__(self, *args: Any) -> Any:
            try:
                return self._inner.__exit__(*args)
            finally:
                in_lock[0] = False

    def _guarded_cfg(rec: tracking.WorktreeRecord) -> Any:
        if in_lock[0]:
            cfg_called_in_lock[0] = True
        return SimpleNamespace(machine="alias-host")

    monkeypatch.setattr(tracking, "_RecordLock", _TrackingLock)
    monkeypatch.setattr(execution_spaces, "project_record_config", _guarded_cfg)
    rec_ls = _write_record(
        tdir,
        worktree_id="wt-lock-scope",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-lock-scope",
        status="finalized",
        sessions_list=[tracking.SessionEntry(session_id="sess-ls", started_at="2026-12-01T00:00:00", state="concluded")],
        resources=[
            tracking.ResourceClaim(
                kind="session",
                ref="alias-host/app/wt-lock-scope#sess-ls",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            )
        ],
    )
    res_ls = cr.run_closeout_reconcile(
        records=[rec_ls],
        apply=True,
        session_state_dir=env_setup["state_dir"],
    )
    assert res_ls["applied_count"] == 1
    assert cfg_called_in_lock[0] is False


def test_target_subject_unindexed_hosted_foreign_session_and_duplicate_pr_claim_guards(
    env_setup: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tdir = env_setup["home"] / ".app" / "worktrees"
    cr.clear_locality_cache()

    # 1. Target checkout outside receiving namespace (require_current_subject raises) MUST fail locality check
    target_bad_ns = _write_record(
        tdir,
        worktree_id="wt-bad-ns",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-bad-ns",
        status="finalized",
    )
    holder_ns = _write_record(
        tdir,
        worktree_id="wt-holder-ns",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-holder-ns",
        status="active",
    )
    parsed_ns = tracking.parse_claim_ref("alias-host/app/wt-bad-ns")
    assert parsed_ns is not None
    monkeypatch.setattr(
        record_reporting,
        "require_current_subject",
        lambda _rec, _cfg=None: (_ for _ in ()).throw(
            execution_spaces.ExecutionSpaceError("record conflicts with receiving worktree namespace")
        ),
    )
    assert cr.target_worktree_is_proven_local(parsed_ns, holder_ns, use_cache=False) is False
    monkeypatch.setattr(record_reporting, "require_current_subject", lambda _rec, _cfg=None: None)
    assert cr.target_worktree_is_proven_local(parsed_ns, holder_ns, use_cache=False) is True
    assert target_bad_ns.worktree_id == "wt-bad-ns"

    # 2. Unindexed sessions (sessions=None) MUST be rejected by _worktree_positively_inactive
    unindexed = _write_record(
        tdir,
        worktree_id="wt-unindexed",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-unindexed",
        status="finalized",
    )
    unindexed.sessions = None
    ok_unidx, reason_unidx = cr._worktree_positively_inactive(unindexed)
    assert ok_unidx is False
    assert "unindexed" in reason_unidx
    # _record_fence MUST distinguish sessions=None from sessions=[]
    indexed_empty = _write_record(
        tdir,
        worktree_id="wt-unindexed",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-unindexed",
        status="finalized",
    )
    assert cr._record_fence(unindexed) != cr._record_fence(indexed_empty)

    # 3. Active/opaque hosted session MUST block _worktree_positively_inactive
    hosted_rec = _write_record(
        tdir,
        worktree_id="wt-hosted",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-hosted",
        status="finalized",
    )
    hosted_rec.session_backend_opaque = True
    ok_host, reason_host = cr._worktree_positively_inactive(hosted_rec)
    assert ok_host is False
    assert "hosted" in reason_host

    # 4. Foreign held session claim on finalized child MUST keep child blocked (not at rest)
    child_foreign_sess = _write_record(
        tdir,
        worktree_id="wt-foreign-sess-child",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-foreign-sess-child",
        status="finalized",
        resources=[
            tracking.ResourceClaim(
                kind="session",
                ref="remote-box/app/other#live-session",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            )
        ],
    )
    ok_fs, reason_fs = cr._child_positively_at_rest(child_foreign_sess)
    assert ok_fs is False
    assert "non-self or protected" in reason_fs

    # 5. Duplicate PR claim refs (protected + eligible OR two eligible duplicates) MUST be excluded
    dup_rec = _write_record(
        tdir,
        worktree_id="wt-dup-pr",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-dup-pr",
        status="active",
        prs=[
            tracking.PRRecord(
                pr_id="pr-201",
                number=201,
                url="https://github.com/example/repo/pull/201",
                branch="pr/201",
                state="closed",
                provider="github",
                repo="example/repo",
                provider_confirmed_terminal=True,
            ),
            tracking.PRRecord(
                pr_id="pr-202",
                number=202,
                url="https://github.com/example/repo/pull/202",
                branch="pr/202",
                state="closed",
                provider="github",
                repo="example/repo",
                provider_confirmed_terminal=True,
            ),
        ],
        resources=[
            tracking.ResourceClaim(
                kind="pr",
                ref="https://github.com/example/repo/pull/201",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
                metadata_opaque=True,
            ),
            tracking.ResourceClaim(
                kind="pr",
                ref="https://github.com/example/repo/pull/201",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            ),
            tracking.ResourceClaim(
                kind="pr",
                ref="https://github.com/example/repo/pull/202",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            ),
            tracking.ResourceClaim(
                kind="pr",
                ref="https://github.com/example/repo/pull/202",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            ),
        ],
    )
    assert cr._eligible_cached_terminal_pr_claims(dup_rec) == []
    res_dup = cr.run_closeout_reconcile(
        records=[dup_rec],
        apply=True,
        session_state_dir=env_setup["state_dir"],
    )
    assert res_dup["applied_count"] == 0
    assert all(c.state == obligations.ACTIVE for c in tracking.load_record(tdir / "wt-dup-pr.yaml").resources)

    # 6. Registered session with live lock, foreign workspace CWD, and pid=None MUST veto inactivity
    foreign_cwd_child = _write_record(
        tdir,
        worktree_id="wt-live-foreign-cwd",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-live-foreign-cwd",
        status="finalized",
        sessions_list=[tracking.SessionEntry(session_id="sess-foreign-live", started_at="2026-12-01T00:00:00", pid=None)],
    )
    monkeypatch.setattr(
        sessions,
        "verify_worktree_active",
        lambda _rec, strict=True: SimpleNamespace(probes_ok=True, active=False, mux_live=False, mux_probe_ok=True),
    )
    monkeypatch.setattr(
        session_liveness,
        "session_liveness",
        lambda sid: "live" if sid == "sess-foreign-live" else "dead",
    )
    ok_fc, reason_fc = cr._worktree_positively_inactive(foreign_cwd_child, session_state_dir=env_setup["state_dir"])
    assert ok_fc is False
    assert "live" in reason_fc

    # 7. Archived/non-reciprocal paired sibling MUST NOT emit repairable claim or write audit entry
    monkeypatch.setattr(session_liveness, "session_liveness", lambda _sid: "dead")
    know_tdir = env_setup["home"] / ".knowledge" / "worktrees"
    arch_sib = _write_record(
        know_tdir,
        worktree_id="wt-p-arch-k",
        repo="knowledge",
        worktree_path=env_setup["wt_root"] / "wt-p-arch-k",
        status="archived",
    )
    harness_p = _write_record(
        tdir,
        worktree_id="wt-p-arch",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-p-arch",
        status="active",
        resources=[
            tracking.ResourceClaim(
                kind="worktree",
                ref="alias-host/knowledge/wt-p-arch-k",
                created_at="2026-12-01T00:00:00",
                state=obligations.ACTIVE,
            )
        ],
    )
    harness_p.pair_id = "pair-arch"
    harness_p.pair_role = "harness"
    harness_p.pair_kind = "worktree"
    harness_p.pair_ref = "alias-host/knowledge/wt-p-arch-k"
    tracking.save_record(harness_p, tdir / "wt-p-arch.yaml")
    reloaded_hp = tracking.load_record(tdir / "wt-p-arch.yaml")
    res_pair_arch = cr.run_closeout_reconcile(
        records=[reloaded_hp, arch_sib],
        apply=True,
        session_state_dir=env_setup["state_dir"],
    )
    assert res_pair_arch["applied_count"] == 0
    assert not (tdir / "wt-p-arch" / "closeout-reconcile-audit" / "audit.jsonl").exists()
    # Legacy-hostname alias for the same paired sibling MUST ALSO fail paired clearability
    from agent_worktrees import closeout_locality

    alias_ok, _alias_err = closeout_locality.paired_claim_clearable(
        reloaded_hp, "legacy-hostname/knowledge/wt-p-arch-k",
    )
    assert alias_ok is False

    # 8. Empty session registry (sessions=[]) with a live unregistered inuse.*.lock session MUST veto inactivity
    bare_live_wt = _write_record(
        tdir,
        worktree_id="wt-bare-live-unreg",
        repo="app",
        worktree_path=env_setup["wt_root"] / "wt-bare-live-unreg",
        status="finalized",
    )
    unreg_sdir = env_setup["state_dir"] / "sess-unreg-99"
    unreg_sdir.mkdir(parents=True, exist_ok=True)
    (unreg_sdir / "inuse.99999.lock").write_text("", encoding="utf-8")
    (unreg_sdir / "workspace.yaml").write_text(
        f"id: sess-unreg-99\ncwd: {env_setup['wt_root'] / 'wt-bare-live-unreg' / 'subdir'}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        session_liveness,
        "session_liveness",
        lambda sid: "live" if sid == "sess-unreg-99" else "dead",
    )
    ok_unreg, reason_unreg = cr._worktree_positively_inactive(
        bare_live_wt, session_state_dir=env_setup["state_dir"],
    )
    assert ok_unreg is False
    assert "unregistered live session" in reason_unreg
    # Dead registered session + live unregistered session MUST STILL veto inactivity
    bare_live_wt.sessions = [
        tracking.SessionEntry(session_id="sess-dead-old", started_at="2026-12-01T00:00:00", state="concluded"),
    ]
    ok_unreg2, reason_unreg2 = cr._worktree_positively_inactive(
        bare_live_wt, session_state_dir=env_setup["state_dir"],
    )
    assert ok_unreg2 is False
    assert "unregistered live session" in reason_unreg2

    # Live lock holder without usable workspace.yaml/worktree-binding.json MUST fail closed (incomplete scan)
    no_meta_root = env_setup["home"] / ".copilot" / "session-state-nometa"
    no_meta_sdir = no_meta_root / "sess-nometa"
    no_meta_sdir.mkdir(parents=True, exist_ok=True)
    (no_meta_sdir / "inuse.88888.lock").write_text("", encoding="utf-8")
    monkeypatch.setattr(session_liveness, "session_liveness", lambda _sid: "live")
    complete_nm, _cwds_nm, _ids_nm = closeout_locality.scan_live_session_bindings(no_meta_root)
    assert complete_nm is False

    # 9. checkout_strictly_clean detects untracked files even when status.showUntrackedFiles=no
    real_git_wt = env_setup["wt_root"] / "wt-git-untracked"
    real_git_wt.mkdir(parents=True, exist_ok=True)
    git_ops.git("init", cwd=str(real_git_wt))
    git_ops.git("config", "status.showUntrackedFiles", "no", cwd=str(real_git_wt))
    (real_git_wt / "surviving_work.txt").write_text("do not lose\n", encoding="utf-8")
    # Unpatch checkout_strictly_clean to exercise the real git --untracked-files=normal probe
    monkeypatch.undo()
    ok_clean, reason_clean = closeout_locality.checkout_strictly_clean(str(real_git_wt))
    assert ok_clean is False
    assert "uncommitted/untracked" in reason_clean

    # Subdirectory without its own .git inside a clean enclosing repo MUST fail top-level verification
    nested_nonroot = real_git_wt / "nested-child"
    nested_nonroot.mkdir(parents=True, exist_ok=True)
    ok_nested, reason_nested = closeout_locality.checkout_strictly_clean(str(nested_nonroot))
    assert ok_nested is False
    assert "git worktree root" in reason_nested
