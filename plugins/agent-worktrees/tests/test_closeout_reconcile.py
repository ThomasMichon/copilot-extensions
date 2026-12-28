"""Tests for targeted closeout reconciliation and target-verified local claim locality."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace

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
    monkeypatch.setattr(execution_spaces, "require_project_record_mutation", lambda _rec: None)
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
