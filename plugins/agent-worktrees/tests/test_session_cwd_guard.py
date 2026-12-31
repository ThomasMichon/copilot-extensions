"""Tests for foreign-CWD session registration guards and exact reconciliation."""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import __main__ as m
from agent_worktrees import config as cfg
from agent_worktrees import (
    output, session_cwd_guard, session_projection, sessions, tracking,
    tracking_lifecycle, tracking_session_registry,
)
from agent_worktrees.tracking import WorktreeRecord, load_record, save_record

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _save_record(
    tracking_dir: Path,
    wt_id: str,
    wt_path: Path,
    *,
    repo: str = "test-project",
    parent_session: str | None = None,
) -> Path:
    rec = WorktreeRecord(
        worktree_id=wt_id,
        branch=f"worktree/{wt_id}",
        worktree_path=str(wt_path),
        repo=repo,
        machine="test",
        platform=cfg.detect_platform(),
        started_at="2026-06-01T10:00:00",
        last_resumed_at="2026-06-01T10:00:00",
        resume_count=0,
        title=None,
        status="active",
        completed_at=None,
        sessions=[],
        parent_session=parent_session,
    )
    path = tracking_dir / f"{wt_id}.yaml"
    save_record(rec, path)
    return path


def _write_workspace(session_state_dir: Path, session_id: str, cwd: Path) -> Path:
    sdir = session_state_dir / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    ws = sdir / "workspace.yaml"
    ws.write_text(f"cwd: {cwd}\n", encoding="utf-8")
    return ws


def _register_args(**kw: Any) -> argparse.Namespace:
    base: dict[str, Any] = {
        "worktree_id": None,
        "session_id": None,
        "cwd": None,
        "stdin": False,
        "pid": None,
        "pane": None,
        "emit_context": False,
        "handoff_token": None,
        "handoff_candidate_token": None,
    }
    base.update(kw)
    return argparse.Namespace(**base)


def _bind_args(**kw: Any) -> argparse.Namespace:
    base: dict[str, Any] = {
        "worktree_dir": None,
        "worktree_id": None,
        "session_id": None,
        "pane": None,
        "pid": None,
        "handoff_token": None,
    }
    base.update(kw)
    return argparse.Namespace(**base)


@pytest.fixture
def workspace_env(
    tmp_path: Path,
    tmp_tracking_dir: Path,
    tmp_session_state_dir: Path,
    monkeypatch_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Path]:
    monkeypatch.setattr("agent_worktrees.worktree_trust.ensure_record_trusted", lambda _record: False)
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_session_state_dir)
    monkeypatch.setattr(m, "_spawn_status_updater", lambda _wt, _path: True)
    session_cwd_guard.invalidate_ownership_snapshot_cache()
    orig_project_dir = cfg.project_dir
    monkeypatch.setattr(
        cfg, "project_dir",
        lambda name=None: tmp_tracking_dir.parent if name in (None, "test-project") else orig_project_dir(name),
    )
    anchor = tmp_path / "repo"
    wt_a = tmp_path / "repo.worktrees" / "wt-a"
    wt_b = tmp_path / "repo.worktrees" / "wt-b"
    scratch = tmp_path / "scratch"
    home_dir = tmp_path / "home"
    for directory in (anchor, wt_a, wt_b, scratch, home_dir):
        directory.mkdir(parents=True, exist_ok=True)

    _save_record(tmp_tracking_dir, "wt-a", wt_a)
    _save_record(tmp_tracking_dir, "wt-b", wt_b)

    def _load_with_anchor(*args: Any, **kwargs: Any) -> cfg.Config:
        return cfg.Config(
            srcroot=str(tmp_path),
            machine="test",
            platform=cfg.detect_platform(),
            repo_name="test-project",
            repos={
                "test-project": cfg.RepoConfig(
                    anchor=str(anchor),
                    worktree_root=str(tmp_path / "repo.worktrees"),
                )
            },
        )

    monkeypatch.setattr(cfg, "load_config", _load_with_anchor)
    monkeypatch.setattr(cfg, "load_project_config", lambda _p, **k: _load_with_anchor())
    monkeypatch.setattr("agent_worktrees.config_authority.load_project_authority_config", lambda _p, **k: _load_with_anchor())
    cfg.set_active_project("test-project")
    return {
        "anchor": anchor,
        "wt_a": wt_a,
        "wt_b": wt_b,
        "scratch": scratch,
        "home": home_dir,
        "tracking": tmp_tracking_dir,
        "session_state": tmp_session_state_dir,
    }


def test_hook_scripts_do_not_forward_ambient_worktree_id() -> None:
    ps1 = (_PLUGIN_ROOT / "scripts" / "register-session.ps1").read_text(encoding="utf-8")
    sh = (_PLUGIN_ROOT / "scripts" / "register-session.sh").read_text(encoding="utf-8")
    assert "$env:WORKTREE_ID" not in ps1
    assert "--worktree-id" not in ps1
    assert "${WORKTREE_ID" not in sh
    assert "--worktree-id" not in sh


@pytest.mark.parametrize("foreign_key", ["wt_b", "anchor", "scratch"])
def test_explicit_worktree_id_with_foreign_cwd_is_refused(
    workspace_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    foreign_key: str,
) -> None:
    payload = json.dumps({"sessionId": "sess-foreign", "cwd": str(workspace_env[foreign_key])})
    monkeypatch.setattr(m.sys, "stdin", io.StringIO(payload))
    rc = m.cmd_register_session(_register_args(worktree_id="wt-a", stdin=True, emit_context=True))
    assert rc == 1
    out = capsys.readouterr()
    assert json.loads(out.out) == {}
    assert "refusing foreign-cwd explicit attribution" in out.err
    assert load_record(workspace_env["tracking"] / "wt-a.yaml").sessions == []


@pytest.mark.parametrize("foreign_key", ["wt_b", "anchor"])
def test_env_binding_refuses_foreign_worktree_or_anchor_cwd(
    workspace_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    foreign_key: str,
) -> None:
    monkeypatch.setenv(m._SESSION_BIND_PROJECT, "test-project")
    monkeypatch.setenv(m._SESSION_BIND_WORKTREE, "wt-a")
    monkeypatch.setenv(m._SESSION_BIND_SESSION, "sess-bound")
    monkeypatch.setattr(m, "_resolve_active_project", lambda project: (project, workspace_env["anchor"]))
    payload = json.dumps({"sessionId": "sess-bound", "cwd": str(workspace_env[foreign_key])})
    monkeypatch.setattr(m.sys, "stdin", io.StringIO(payload))

    rc = m.cmd_register_session(_register_args(stdin=True))
    assert rc == 1
    assert load_record(workspace_env["tracking"] / "wt-a.yaml").sessions == []


def test_env_binding_still_allows_home_cwd_bare_resume(
    workspace_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(m._SESSION_BIND_PROJECT, "test-project")
    monkeypatch.setenv(m._SESSION_BIND_WORKTREE, "wt-a")
    monkeypatch.setenv(m._SESSION_BIND_SESSION, "sess-home")
    monkeypatch.setattr(m, "_resolve_active_project", lambda project: (project, workspace_env["anchor"]))
    payload = json.dumps({"sessionId": "sess-home", "cwd": str(workspace_env["home"])})
    monkeypatch.setattr(m.sys, "stdin", io.StringIO(payload))

    assert m.cmd_register_session(_register_args(stdin=True)) == 0
    rec = load_record(workspace_env["tracking"] / "wt-a.yaml")
    assert rec.resolved_head_session == "sess-home"


def test_mux_recovery_refuses_anchor_cwd(
    workspace_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = json.dumps({"sessionId": "sess-mux-anchor", "cwd": str(workspace_env["anchor"])})
    monkeypatch.setattr(m.sys, "stdin", io.StringIO(payload))
    monkeypatch.setattr(m, "_activate_project_for_path", lambda _cwd, *, force=False: "test-project")
    monkeypatch.setattr(m, "_activate_project_for_worktree_id", lambda _wt: "test-project")
    monkeypatch.setattr(
        sessions,
        "mux_binding_for_session",
        lambda _sid: {"worktree_id": "wt-a", "session_name": "wt-wt-a", "pane_id": "%9", "copilot_pid": 300},
    )

    assert m.cmd_register_session(_register_args(stdin=True)) == 1
    assert load_record(workspace_env["tracking"] / "wt-a.yaml").sessions == []


def test_workspace_yaml_bound_to_wt_a_cannot_register_as_head_of_wt_b(
    workspace_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_workspace(workspace_env["session_state"], "sess-shared", workspace_env["wt_a"])
    payload_a = json.dumps({"sessionId": "sess-shared", "cwd": str(workspace_env["wt_a"])})
    monkeypatch.setattr(m.sys, "stdin", io.StringIO(payload_a))
    assert m.cmd_register_session(_register_args(stdin=True)) == 0

    payload_b = json.dumps({"sessionId": "sess-shared", "cwd": str(workspace_env["wt_b"])})
    monkeypatch.setattr(m.sys, "stdin", io.StringIO(payload_b))
    assert m.cmd_register_session(_register_args(stdin=True)) == 1

    assert load_record(workspace_env["tracking"] / "wt-a.yaml").resolved_head_session == "sess-shared"
    assert load_record(workspace_env["tracking"] / "wt-b.yaml").sessions == []


def test_bind_session_refuses_contradictory_worktree_dir_and_foreign_workspace(
    workspace_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    errors: list[tuple[str, int]] = []

    def _capture_err(message: str, exit_code: int = 1) -> int:
        errors.append((message, exit_code))
        return exit_code

    monkeypatch.setattr(output, "_json_error", _capture_err)

    rc = m.cmd_bind_session(_bind_args(
        worktree_id="wt-a",
        worktree_dir=str(workspace_env["wt_b"]),
        session_id="sess-conflict",
    ))
    assert rc == 3
    assert errors and "refusing foreign-cwd env-binding attribution" in errors[-1][0]
    assert load_record(workspace_env["tracking"] / "wt-a.yaml").sessions == []

    _write_workspace(workspace_env["session_state"], "sess-anchor", workspace_env["anchor"])
    rc2 = m.cmd_bind_session(_bind_args(
        worktree_dir=str(workspace_env["wt_b"]),
        session_id="sess-anchor",
    ))
    assert rc2 == 3
    assert "recorded workspace cwd belongs to repository anchor" in errors[-1][0]
    assert load_record(workspace_env["tracking"] / "wt-b.yaml").sessions == []


def test_audit_and_exact_reconciliation_preserve_conversation_and_lineage(
    workspace_env: dict[str, Path],
) -> None:
    ws_path = _write_workspace(workspace_env["session_state"], "sess-owned-by-a", workspace_env["wt_a"])
    # Legitimate registration on wt-a and pre-existing foreign registration on wt-b.
    tracking_session_registry.register_session("wt-a", "sess-owned-by-a", initial_projection=True)
    tracking_session_registry.register_session("wt-b", "sess-owned-by-a", initial_projection=True)
    # Legitimate sessionless parent-spawned PR vessel must never be flagged as a duplicate session.
    vessel_path = workspace_env["wt_a"].parent / "wt-vessel"
    vessel_path.mkdir(parents=True, exist_ok=True)
    _save_record(workspace_env["tracking"], "wt-vessel", vessel_path, parent_session="sess-owned-by-a")

    records = tracking.list_records(workspace_env["tracking"])
    findings = session_cwd_guard.audit_foreign_session_registrations(
        records, session_state_dir=workspace_env["session_state"],
    )
    assert len(findings) == 1
    assert findings[0]["worktree_id"] == "wt-b"
    assert findings[0]["session_id"] == "sess-owned-by-a"
    assert findings[0]["is_head"] is True

    wt_b_yaml = workspace_env["tracking"] / "wt-b.yaml"
    result = session_cwd_guard.reconcile_foreign_session_registration(
        wt_b_yaml, "sess-owned-by-a", session_state_dir=workspace_env["session_state"],
    )
    assert result["reconciled"] is True
    assert result["prior_head"] == "sess-owned-by-a"
    assert result["new_head"] is None

    reloaded_b = load_record(wt_b_yaml)
    assert reloaded_b.resolved_head_session is None
    assert reloaded_b.head_session is None
    assert not any(c.kind == "session" and c.is_live for c in reloaded_b.resources)
    assert reloaded_b.replayed_head_transition is not None
    assert reloaded_b.replayed_head_transition.reason == "foreign-cwd-reconcile"
    # Cache repair and re-audit must never reassert the foreign session as head.
    assert tracking_lifecycle.repair_head_cache(reloaded_b) is False
    assert reloaded_b.resolved_head_session is None
    assert session_cwd_guard.audit_foreign_session_registrations(
        tracking.list_records(workspace_env["tracking"]),
        session_state_dir=workspace_env["session_state"],
    ) == []
    # Conversation transcript/workspace and wt-a's legitimate ownership remain intact.
    assert ws_path.is_file()
    assert load_record(workspace_env["tracking"] / "wt-a.yaml").resolved_head_session == "sess-owned-by-a"
    # Projection must exist and show wt-b concluded/non-head while wt-a remains active head.
    proj = session_projection.read("sess-owned-by-a")
    assert proj is not None
    wt_a_rels = [r for r in proj.get("relations", []) if r.get("worktree_id") == "wt-a"]
    wt_b_rels = [r for r in proj.get("relations", []) if r.get("worktree_id") == "wt-b"]
    assert len(wt_a_rels) == 1 and wt_a_rels[0].get("lifecycle_state") == "active" and wt_a_rels[0].get("is_head") is True
    assert len(wt_b_rels) == 1 and wt_b_rels[0].get("lifecycle_state") == "concluded" and wt_b_rels[0].get("is_head") is False

    # Refusing reconciliation for the legitimate owner wt-a stays fail-closed.
    with pytest.raises(ValueError, match="does not have a proven foreign workspace cwd"):
        session_cwd_guard.reconcile_foreign_session_registration(
            workspace_env["tracking"] / "wt-a.yaml",
            "sess-owned-by-a",
            session_state_dir=workspace_env["session_state"],
        )


def test_bind_session_by_worktree_id_without_dir_refuses_foreign_process_cwd(
    workspace_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    errors: list[tuple[str, int]] = []

    def _capture_err(message: str, exit_code: int = 1) -> int:
        errors.append((message, exit_code))
        return exit_code

    monkeypatch.setattr(output, "_json_error", _capture_err)
    # No workspace.yaml exists for sess-no-ws, and process cwd is inside wt-b.
    monkeypatch.chdir(workspace_env["wt_b"])
    rc = m.cmd_bind_session(_bind_args(worktree_id="wt-a", session_id="sess-no-ws"))
    assert rc == 3
    assert errors and "cwd belongs to tracked worktree 'wt-b'" in errors[-1][0]
    assert load_record(workspace_env["tracking"] / "wt-a.yaml").sessions == []


def test_reconciliation_preserves_authoritative_head_with_stale_cache_and_rejects_yielded_replacement(
    workspace_env: dict[str, Path],
) -> None:
    from agent_worktrees import obligations, session_self_claims, tracking_claims

    _write_workspace(workspace_env["session_state"], "sess-foreign", workspace_env["wt_a"])
    _write_workspace(workspace_env["session_state"], "sess-legit", workspace_env["wt_b"])
    _write_workspace(workspace_env["session_state"], "sess-yielded", workspace_env["wt_b"])
    tracking_session_registry.register_session("wt-b", "sess-foreign")
    tracking_session_registry.register_session("wt-b", "sess-legit")
    tracking_session_registry.register_session("wt-b", "sess-yielded")

    wt_b_yaml = workspace_env["tracking"] / "wt-b.yaml"
    rec = load_record(wt_b_yaml)
    # Make sess-legit the authoritative ledger head, mark sess-yielded as yielded,
    # poison head_session cache with sess-foreign, and attach an unrelated foreign claim.
    tracking_lifecycle._append_head_transition(rec, "sess-legit", reason="test-legit")
    yielded_entry = rec.session_entry("sess-yielded")
    assert yielded_entry is not None
    yielded_entry.state = "yielded"
    rec.head_session = "sess-foreign"
    other_claim = tracking_claims.ResourceClaim(
        kind="session",
        ref="other-machine/other-project/wt-other#sess-foreign",
        created_at="2026-06-01T10:00:00",
        state=obligations.ACTIVE,
        note="foreign worktree claim",
    )
    rec.resources.append(other_claim)
    save_record(rec, wt_b_yaml)

    # Yielded replacement must be rejected.
    with pytest.raises(ValueError, match="not head-eligible"):
        session_cwd_guard.reconcile_foreign_session_registration(
            wt_b_yaml,
            "sess-foreign",
            new_head="sess-yielded",
            session_state_dir=workspace_env["session_state"],
        )

    # Reconciling non-head sess-foreign preserves authoritative head sess-legit,
    # repairs stale head_session cache, and leaves unrelated foreign claim untouched.
    result = session_cwd_guard.reconcile_foreign_session_registration(
        wt_b_yaml,
        "sess-foreign",
        session_state_dir=workspace_env["session_state"],
    )
    assert result["reconciled"] is True
    assert result["prior_head"] == "sess-legit"
    assert result["new_head"] == "sess-legit"

    reloaded = load_record(wt_b_yaml)
    assert reloaded.resolved_head_session == "sess-legit"
    assert reloaded.head_session == "sess-legit"
    foreign_entry = reloaded.session_entry("sess-foreign")
    assert foreign_entry is not None and foreign_entry.state == "concluded"
    kept = next(c for c in reloaded.resources if c.ref == other_claim.ref)
    assert kept.state == obligations.ACTIVE
    assert not any(
        c.is_live for c in session_self_claims.self_claims(reloaded, "sess-foreign")
    )


def test_reconciliation_rejects_unauthorized_execution_space_without_writes(
    workspace_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import execution_spaces

    _write_workspace(workspace_env["session_state"], "sess-foreign", workspace_env["wt_a"])
    tracking_session_registry.register_session("wt-b", "sess-foreign")
    wt_b_yaml = workspace_env["tracking"] / "wt-b.yaml"
    before_bytes = wt_b_yaml.read_bytes()

    def _deny(_record: Any) -> None:
        raise execution_spaces.ExecutionSpaceError("foreign execution space")

    monkeypatch.setattr(execution_spaces, "require_project_record_mutation", _deny)
    with pytest.raises(execution_spaces.ExecutionSpaceError, match="foreign execution space"):
        session_cwd_guard.reconcile_foreign_session_registration(
            wt_b_yaml, "sess-foreign", session_state_dir=workspace_env["session_state"],
        )
    assert wt_b_yaml.read_bytes() == before_bytes


def test_reconciliation_retries_and_aborts_if_workspace_and_activation_become_valid_before_lock(
    workspace_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import tracking_write

    ws_path = _write_workspace(workspace_env["session_state"], "sess-race", workspace_env["wt_a"])
    tracking_session_registry.register_session("wt-b", "sess-race")
    wt_b_yaml = workspace_env["tracking"] / "wt-b.yaml"

    real_dispatch = tracking_write.dispatch
    injected = {"done": False}

    def _interleave(verb: str, args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if verb == "session_reconcile_foreign" and not injected["done"]:
            injected["done"] = True
            ws_path.write_text(f"cwd: {workspace_env['wt_b']}\n", encoding="utf-8")
            tracking_session_registry.register_session(
                "wt-b", "sess-race", source="hook:resume", source_identity="native:fresh-activation",
            )
        return real_dispatch(verb, args, **kwargs)

    monkeypatch.setattr(tracking_write, "dispatch", _interleave)
    with pytest.raises(ValueError, match="does not have a proven foreign workspace cwd"):
        session_cwd_guard.reconcile_foreign_session_registration(
            wt_b_yaml, "sess-race", session_state_dir=workspace_env["session_state"],
        )
    reloaded = load_record(wt_b_yaml)
    entry = reloaded.session_entry("sess-race")
    assert entry is not None and entry.state == "active"
    assert len(entry.activations) == 2
    assert reloaded.resolved_head_session == "sess-race"


def test_ownership_snapshot_reused_once_per_admission_and_audit(
    workspace_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_workspace(workspace_env["session_state"], "sess-neutral", workspace_env["home"])
    _write_workspace(workspace_env["session_state"], "sess-foreign-1", workspace_env["wt_a"])
    _write_workspace(workspace_env["session_state"], "sess-foreign-2", workspace_env["anchor"])
    tracking_session_registry.register_session("wt-b", "sess-foreign-1")
    tracking_session_registry.register_session("wt-b", "sess-foreign-2")

    calls = 0
    real_iter = session_cwd_guard._iter_project_scopes

    def _counting_iter(project: str | None) -> list[tuple[str | None, Path, list[tuple[str, str]]]]:
        nonlocal calls
        calls += 1
        return real_iter(project)

    monkeypatch.setattr(session_cwd_guard, "_iter_project_scopes", _counting_iter)

    assert session_cwd_guard.check_registration_admission(
        session_id="sess-neutral",
        worktree_id="wt-a",
        cwd=str(workspace_env["home"]),
        selector_kind="env-binding",
        session_state_dir=workspace_env["session_state"],
    ) is None
    assert calls == 1

    calls = 0
    findings = session_cwd_guard.audit_foreign_session_registrations(
        tracking.list_records(workspace_env["tracking"]),
        session_state_dir=workspace_env["session_state"],
    )
    assert len(findings) == 2
    assert calls == 1


def test_nested_checkout_owned_by_different_worktree_is_rejected_everywhere(
    workspace_env: dict[str, Path],
) -> None:
    nested_dir = workspace_env["wt_a"] / "nested-child"
    nested_dir.mkdir(parents=True, exist_ok=True)
    _save_record(workspace_env["tracking"], "wt-nested", nested_dir, repo="other-project")
    _write_workspace(workspace_env["session_state"], "sess-nested", nested_dir)

    refusal = session_cwd_guard.check_registration_admission(
        session_id="sess-nested",
        worktree_id="wt-a",
        cwd=str(nested_dir),
        selector_kind="env-binding",
        session_state_dir=workspace_env["session_state"],
    )
    assert refusal is not None and "wt-nested" in refusal

    tracking_session_registry.register_session("wt-a", "sess-nested")
    findings = session_cwd_guard.audit_foreign_session_registrations(
        [load_record(workspace_env["tracking"] / "wt-a.yaml")],
        session_state_dir=workspace_env["session_state"],
    )
    assert len(findings) == 1 and findings[0]["worktree_id"] == "wt-a"

    res = session_cwd_guard.reconcile_foreign_session_registration(
        workspace_env["tracking"] / "wt-a.yaml",
        "sess-nested",
        session_state_dir=workspace_env["session_state"],
    )
    assert res["reconciled"] is True
    assert load_record(workspace_env["tracking"] / "wt-a.yaml").resolved_head_session is None


def test_reconciling_foreign_handoff_candidate_restores_predecessor_and_preserves_newer_head(
    workspace_env: dict[str, Path],
) -> None:
    _write_workspace(workspace_env["session_state"], "sess-pred", workspace_env["wt_b"])
    _write_workspace(workspace_env["session_state"], "sess-foreign-cand", workspace_env["wt_a"])
    tracking_session_registry.register_session("wt-b", "sess-pred")
    wt_b_yaml = workspace_env["tracking"] / "wt-b.yaml"
    rec = load_record(wt_b_yaml)
    tracking_lifecycle.open_handoff(rec, "sess-pred", "tok-1", save=False)
    save_record(rec, wt_b_yaml)
    tracking_session_registry.register_session("wt-b", "sess-foreign-cand", candidate_token="tok-1")
    rec = load_record(wt_b_yaml)
    tracking_lifecycle.associate_handoff_candidate(rec, "tok-1", "sess-foreign-cand", save=False)
    save_record(rec, wt_b_yaml)

    res = session_cwd_guard.reconcile_foreign_session_registration(
        wt_b_yaml, "sess-foreign-cand", session_state_dir=workspace_env["session_state"],
    )
    assert res["reconciled"] is True
    assert res["restored_predecessor"] == "sess-pred"
    reloaded = load_record(wt_b_yaml)
    assert reloaded.resolved_head_session == "sess-pred"
    pred_entry = reloaded.session_entry("sess-pred")
    assert pred_entry is not None and pred_entry.state == "active"

    # When a newer head has already superseded the predecessor, preserve newer lineage.
    _write_workspace(workspace_env["session_state"], "sess-newer", workspace_env["wt_b"])
    _write_workspace(workspace_env["session_state"], "sess-foreign-cand-2", workspace_env["wt_a"])
    rec2 = load_record(wt_b_yaml)
    tracking_lifecycle.open_handoff(rec2, "sess-pred", "tok-2", save=False)
    save_record(rec2, wt_b_yaml)
    tracking_session_registry.register_session("wt-b", "sess-foreign-cand-2", candidate_token="tok-2")
    rec2 = load_record(wt_b_yaml)
    tracking_lifecycle.associate_handoff_candidate(rec2, "tok-2", "sess-foreign-cand-2", save=False)
    save_record(rec2, wt_b_yaml)
    tracking_session_registry.register_session("wt-b", "sess-newer")
    assert load_record(wt_b_yaml).resolved_head_session == "sess-newer"

    res2 = session_cwd_guard.reconcile_foreign_session_registration(
        wt_b_yaml, "sess-foreign-cand-2", session_state_dir=workspace_env["session_state"],
    )
    assert res2["restored_predecessor"] is None
    assert load_record(wt_b_yaml).resolved_head_session == "sess-newer"


def test_reserved_self_session_claim_aborts_reconciliation_without_saving(
    workspace_env: dict[str, Path],
) -> None:
    _write_workspace(workspace_env["session_state"], "sess-reserved", workspace_env["wt_a"])
    tracking_session_registry.register_session("wt-b", "sess-reserved")
    wt_b_yaml = workspace_env["tracking"] / "wt-b.yaml"
    rec = load_record(wt_b_yaml)
    rec.resources[0].handoff_bundle = "bundle-active"
    save_record(rec, wt_b_yaml, preserve_handoff_reservations=False)
    before_bytes = wt_b_yaml.read_bytes()

    with pytest.raises(RuntimeError, match="cannot release live session claim"):
        session_cwd_guard.reconcile_foreign_session_registration(
            wt_b_yaml, "sess-reserved", session_state_dir=workspace_env["session_state"],
        )
    assert wt_b_yaml.read_bytes() == before_bytes


def test_doctor_repair_foreign_session_cli_audits_and_reconciles_via_tracking_write(
    workspace_env: dict[str, Path],
) -> None:
    _write_workspace(workspace_env["session_state"], "sess-cli-foreign", workspace_env["wt_a"])
    tracking_session_registry.register_session("wt-b", "sess-cli-foreign")

    with output.capture_json_output() as capture_audit:
        rc_audit = m.main(["doctor", "--repair-foreign-session", "wt-b", "--json"])
    assert rc_audit == 0
    audit_out = json.loads(capture_audit.getvalue())
    assert audit_out["ok"] is True
    assert audit_out["applied"] is False
    assert audit_out["count"] == 1
    assert audit_out["findings"][0]["session_id"] == "sess-cli-foreign"

    with output.capture_json_output() as capture_fix:
        rc_fix = m.main([
            "doctor", "--repair-foreign-session", "wt-b",
            "--session-id", "sess-cli-foreign", "--fix", "--json",
        ])
    assert rc_fix == 0
    fix_out = json.loads(capture_fix.getvalue())
    assert fix_out["ok"] is True
    assert fix_out["reconciled"] is True
    assert fix_out["new_head"] is None
    assert load_record(workspace_env["tracking"] / "wt-b.yaml").resolved_head_session is None


def test_repeated_reconciliation_of_already_concluded_session_is_rejected(
    workspace_env: dict[str, Path],
) -> None:
    _write_workspace(workspace_env["session_state"], "sess-foreign", workspace_env["wt_a"])
    _write_workspace(workspace_env["session_state"], "sess-old", workspace_env["wt_b"])
    _write_workspace(workspace_env["session_state"], "sess-newer", workspace_env["wt_b"])
    tracking_session_registry.register_session("wt-b", "sess-old")
    tracking_session_registry.register_session("wt-b", "sess-foreign")
    wt_b_yaml = workspace_env["tracking"] / "wt-b.yaml"
    rec = load_record(wt_b_yaml)
    tracking_lifecycle._append_head_transition(rec, "sess-foreign", reason="test-foreign")
    save_record(rec, wt_b_yaml)

    first = session_cwd_guard.reconcile_foreign_session_registration(
        wt_b_yaml, "sess-foreign", new_head="sess-old", session_state_dir=workspace_env["session_state"],
    )
    assert first["reconciled"] is True and first["new_head"] == "sess-old"

    # A newer head takes over after repair; repeating the old repair must refuse.
    tracking_session_registry.register_session("wt-b", "sess-newer")
    rec2 = load_record(wt_b_yaml)
    tracking_lifecycle._append_head_transition(rec2, "sess-newer", reason="test-newer")
    save_record(rec2, wt_b_yaml)

    with pytest.raises(ValueError, match="is already 'concluded'"):
        session_cwd_guard.reconcile_foreign_session_registration(
            wt_b_yaml, "sess-foreign", new_head="sess-old", session_state_dir=workspace_env["session_state"],
        )
    assert load_record(wt_b_yaml).resolved_head_session == "sess-newer"


def test_nested_anchor_inside_worktree_is_rejected_in_admission_audit_and_repair(
    workspace_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nested_anchor = workspace_env["wt_a"] / "child-repo"
    nested_anchor.mkdir(parents=True, exist_ok=True)
    orig_load = cfg.load_config

    def _load_with_nested_anchor(*args: Any, **kwargs: Any) -> cfg.Config:
        base = orig_load(*args, **kwargs)
        repos = dict(base.repos)
        repos["child-repo"] = cfg.RepoConfig(anchor=str(nested_anchor), worktree_root=str(nested_anchor.parent))
        return cfg.Config(
            srcroot=base.srcroot, machine=base.machine, platform=base.platform,
            repo_name=base.repo_name, repos=repos,
        )

    monkeypatch.setattr(cfg, "load_config", _load_with_nested_anchor)
    monkeypatch.setattr(cfg, "load_project_config", lambda _p, **k: _load_with_nested_anchor())
    session_cwd_guard.invalidate_ownership_snapshot_cache()

    _write_workspace(workspace_env["session_state"], "sess-nested-anchor", nested_anchor / "src")
    refusal = session_cwd_guard.check_registration_admission(
        session_id="sess-nested-anchor",
        worktree_id="wt-a",
        cwd=str(nested_anchor / "src"),
        selector_kind="env-binding",
        session_state_dir=workspace_env["session_state"],
    )
    assert refusal is not None and "repository anchor for 'child-repo'" in refusal

    tracking_session_registry.register_session("wt-a", "sess-nested-anchor")
    findings = session_cwd_guard.audit_foreign_session_registrations(
        [load_record(workspace_env["tracking"] / "wt-a.yaml")],
        session_state_dir=workspace_env["session_state"],
    )
    assert len(findings) == 1 and "child-repo" in findings[0]["reason"]


def test_explicit_registration_uses_target_record_repo_not_ambient_project(
    workspace_env: dict[str, Path],
) -> None:
    other_wt = workspace_env["wt_a"].parent / "wt-other-proj"
    other_wt.mkdir(parents=True, exist_ok=True)
    _save_record(workspace_env["tracking"], "wt-other-proj", other_wt, repo="project-b")
    cfg.set_active_project("project-a")
    session_cwd_guard.invalidate_ownership_snapshot_cache()

    assert session_cwd_guard.check_registration_admission(
        session_id="sess-other-proj",
        worktree_id="wt-other-proj",
        cwd=str(other_wt),
        selector_kind="explicit",
        session_state_dir=workspace_env["session_state"],
    ) is None


def test_repeated_warm_admissions_reuse_cached_ownership_snapshot(
    workspace_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_workspace(workspace_env["session_state"], "sess-warm-1", workspace_env["home"])
    _write_workspace(workspace_env["session_state"], "sess-warm-2", workspace_env["home"])
    calls = 0
    real_iter = session_cwd_guard._iter_project_scopes

    def _counting_iter(project: str | None) -> list[tuple[str | None, Path, list[tuple[str, str]]]]:
        nonlocal calls
        calls += 1
        return real_iter(project)

    monkeypatch.setattr(session_cwd_guard, "_iter_project_scopes", _counting_iter)
    session_cwd_guard.invalidate_ownership_snapshot_cache()

    for sid in ("sess-warm-1", "sess-warm-2"):
        assert session_cwd_guard.check_registration_admission(
            session_id=sid,
            worktree_id="wt-a",
            cwd=str(workspace_env["home"]),
            selector_kind="env-binding",
            session_state_dir=workspace_env["session_state"],
        ) is None
    assert calls == 1


def test_main_cli_explicit_project_bind_from_home_preserves_pre_routing_cwd(
    workspace_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import invocation_project

    monkeypatch.chdir(workspace_env["home"])
    invocation_project.resolve_invocation_project(
        ["bind-session", "--worktree-id", "wt-a", "--session-id", "sess-from-home"],
        "test-project",
        resolve_project=lambda _p: ("test-project", workspace_env["anchor"]),
        contains_cwd=lambda p: session_cwd_guard.cwd_within(str(Path.cwd()), str(p)),
        is_no_project=lambda _a: False,
    )
    # Process CWD moved to anchor, but pre-routing CWD remains HOME -> bind succeeds.
    assert session_cwd_guard.cwd_within(str(Path.cwd()), str(workspace_env["anchor"]))
    assert invocation_project.pre_routing_cwd() == str(workspace_env["home"])
    captured: dict[str, Any] = {}
    monkeypatch.setattr(output, "_json_output", lambda data: captured.update(data))
    rc = m.cmd_bind_session(_bind_args(worktree_id="wt-a", session_id="sess-from-home"))
    assert rc == 0
    assert load_record(workspace_env["tracking"] / "wt-a.yaml").resolved_head_session == "sess-from-home"


def test_cross_project_target_preserves_ambient_project_anchor_rejection(
    workspace_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    anchor_a = workspace_env["anchor"]
    anchor_b = tmp_path / "repo-b"
    wt_b_dir = tmp_path / "repo-b.worktrees" / "wt-proj-b"
    proj_b_tracking = tmp_path / "proj-b" / "worktrees"
    for directory in (anchor_b, wt_b_dir, proj_b_tracking):
        directory.mkdir(parents=True, exist_ok=True)
    _save_record(proj_b_tracking, "wt-proj-b", wt_b_dir, repo="project-b")

    orig_project_dir = cfg.project_dir

    def _project_dir(name: str | None = None) -> Path:
        if name == "project-b":
            return proj_b_tracking.parent
        return orig_project_dir(name)

    def _load_proj_cfg(name: str, **_kwargs: Any) -> cfg.Config:
        if name == "project-b":
            return cfg.Config(
                srcroot=str(tmp_path), machine="test", platform=cfg.detect_platform(),
                repo_name="project-b",
                repos={"project-b": cfg.RepoConfig(anchor=str(anchor_b), worktree_root=str(wt_b_dir.parent))},
            )
        return cfg.Config(
            srcroot=str(tmp_path), machine="test", platform=cfg.detect_platform(),
            repo_name="test-project",
            repos={"test-project": cfg.RepoConfig(anchor=str(anchor_a), worktree_root=str(workspace_env["wt_a"].parent))},
        )

    monkeypatch.setattr(cfg, "project_dir", _project_dir)
    monkeypatch.setattr(cfg, "load_project_config", _load_proj_cfg)
    monkeypatch.setattr(tracking, "_owning_tracking_dir", lambda wid: proj_b_tracking if wid == "wt-proj-b" else workspace_env["tracking"])
    cfg.set_active_project("test-project")
    session_cwd_guard.invalidate_ownership_snapshot_cache()

    _write_workspace(workspace_env["session_state"], "sess-in-anchor-a", anchor_a)
    refusal = session_cwd_guard.check_registration_admission(
        session_id="sess-in-anchor-a",
        worktree_id="wt-proj-b",
        cwd=str(wt_b_dir),
        selector_kind="explicit",
        session_state_dir=workspace_env["session_state"],
    )
    assert refusal is not None and "repository anchor for 'test-project'" in refusal


def test_reconciling_foreign_candidate_never_restores_foreign_yielded_predecessor(
    workspace_env: dict[str, Path],
) -> None:
    _write_workspace(workspace_env["session_state"], "sess-foreign-pred", workspace_env["wt_a"])
    _write_workspace(workspace_env["session_state"], "sess-foreign-cand", workspace_env["wt_a"])
    tracking_session_registry.register_session("wt-b", "sess-foreign-pred")
    wt_b_yaml = workspace_env["tracking"] / "wt-b.yaml"
    rec = load_record(wt_b_yaml)
    tracking_lifecycle.open_handoff(rec, "sess-foreign-pred", "tok-foreign", save=False)
    save_record(rec, wt_b_yaml)
    tracking_session_registry.register_session("wt-b", "sess-foreign-cand", candidate_token="tok-foreign")
    rec = load_record(wt_b_yaml)
    tracking_lifecycle.associate_handoff_candidate(rec, "tok-foreign", "sess-foreign-cand", save=False)
    save_record(rec, wt_b_yaml)

    res = session_cwd_guard.reconcile_foreign_session_registration(
        wt_b_yaml, "sess-foreign-cand", session_state_dir=workspace_env["session_state"],
    )
    assert res["reconciled"] is True
    assert res["restored_predecessor"] is None
    reloaded = load_record(wt_b_yaml)
    assert reloaded.resolved_head_session is None
    pred_entry = reloaded.session_entry("sess-foreign-pred")
    assert pred_entry is not None and pred_entry.state == "yielded"
