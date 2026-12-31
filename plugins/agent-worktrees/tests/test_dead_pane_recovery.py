"""Isolated synthetic regressions for safe Windows PSMux dead-pane same-head recovery."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from agent_remote_driver.mux_observation_types import Observation, Pane

from agent_worktrees import __main__ as core
from agent_worktrees import (
    agent_policy,
    bridge_acquisition_launch,
    config as cfg,
    dead_pane_recovery as dpr,
    embody_completion,
    handoff_cli,
    launch_admission,
    launch_seed_exec,
    launch_seed_state,
    psmux_hibernate_restore as restore,
    sessions,
    tracking,
    worktree_identity,
)
from agent_worktrees.launch_preflight import LaunchPreflight

HEAD_UUID = "11111111-2222-4333-8444-555555555555"


def _make_record(
    tmp_path: Path,
    *,
    wt_id: str = "demo-dead-1234",
    head_id: str | None = HEAD_UUID,
    pending_seed: str | None = None,
    pending_seed_revision: int = 0,
    pending_handoff: bool = False,
) -> tuple[tracking.WorktreeRecord, Path]:
    wt_dir = tmp_path / "worktrees" / wt_id
    wt_dir.mkdir(parents=True, exist_ok=True)
    track_dir = tmp_path / "tracking"
    track_dir.mkdir(parents=True, exist_ok=True)
    yaml_path = track_dir / f"{wt_id}.yaml"
    entry = (
        tracking.SessionEntry(
            session_id=head_id,
            started_at="2026-12-26T00:00:00Z",
            state="active",
            activations=[
                tracking.SessionActivation(
                    ordinal=1,
                    started_at="2026-12-26T00:00:00Z",
                    start_recorded_at="2026-12-26T00:00:00Z",
                )
            ],
        )
        if head_id
        else None
    )
    handoffs = (
        [
            tracking.SessionHandoff(
                ordinal=1,
                token="handoff-1",
                predecessor=HEAD_UUID,
                state="pending",
                opened_at="2026-12-26T00:05:00Z",
            )
        ]
        if pending_handoff
        else []
    )
    rec = tracking.WorktreeRecord(
        worktree_id=wt_id,
        branch=f"worktree/{wt_id}",
        worktree_path=str(wt_dir),
        repo="demo",
        machine="demo-host",
        platform="windows",
        status="active",
        started_at="2026-12-26T00:00:00Z",
        last_resumed_at="2026-12-26T00:00:00Z",
        resume_count=1,
        title="Demo worktree",
        completed_at=None,
        mux_live=True,
        creation_nonce="0123456789abcdef",
        head_session=head_id,
        head_revision=3,
        sessions=[entry] if entry is not None else [],
        handoffs=handoffs,
        pending_seed=pending_seed,
        pending_seed_revision=pending_seed_revision,
        kind="session",
    )
    tracking.save_record(rec, yaml_path)
    return tracking.load_record(yaml_path), yaml_path


def _write_seed(
    yaml_path: Path,
    *,
    payload: dict[str, Any],
    backdate_days: int = 0,
) -> Path:
    seed_path = launch_seed_state.state_path(yaml_path)
    seed_path.parent.mkdir(parents=True, exist_ok=True)
    seed_path.write_text(json.dumps(payload), encoding="utf-8")
    if backdate_days > 0:
        old_ts = os.path.getmtime(seed_path) - backdate_days * 86400
        os.utime(seed_path, (old_ts, old_ts))
    return seed_path


def _dead_obs(
    *,
    incarnation: str = "$1:100",
    clients: int | None = 0,
    panes: tuple[Pane, ...] = (Pane("%0", True, True, ""),),
) -> Observation:
    return Observation("present", incarnation=incarnation, clients=clients, panes=panes)


# -- 1. Occupancy classification ---------------------------------------------


def test_classify_observation_distinguishes_absent_live_all_dead_and_unknown() -> None:
    assert dpr.classify_observation(Observation("absent")).status == "absent"
    assert dpr.classify_observation(Observation("unknown", "timeout")).status == "unknown"
    assert dpr.classify_observation(Observation("unsupported", "bad")).status == "unknown"
    # Present with empty panes fails closed.
    assert dpr.classify_observation(Observation("present", incarnation="$1:1", clients=0, panes=())).status == "unknown"
    # Mixed live + dead panes is a live incumbent.
    mixed = Observation("present", incarnation="$1:1", clients=0, panes=(Pane("%0", True, False, ""), Pane("%1", False, True, "")))
    assert dpr.classify_observation(mixed).status == "live"
    # All-dead without valid incarnation fails closed.
    assert dpr.classify_observation(Observation("present", incarnation="", clients=0, panes=(Pane("%0", True, True, ""),))).status == "unknown"
    # All-dead with duplicate pane IDs fails closed.
    dup = Observation("present", incarnation="$1:1", clients=0, panes=(Pane("%0", True, True, ""), Pane("%0", True, False, "")))
    assert dpr.classify_observation(dup).status == "unknown"
    # All-dead with valid incarnation & pane IDs.
    dead = dpr.classify_observation(_dead_obs())
    assert dead.status == "all-dead" and dead.incarnation == "$1:100" and dead.pane_ids == ("%0",)


# -- 2. Fail-closed safety gates & age-independent seed disposition ----------


def test_safety_gates_refuse_incumbents_attached_clients_and_unknowns(tmp_path: Path) -> None:
    rec, yaml_path = _make_record(tmp_path)
    base: dict[str, Any] = dict(
        yaml_path=yaml_path,
        resume_target=HEAD_UUID,
        occupancy=dpr.classify_observation(_dead_obs()),
        check_liveness=lambda _sid: "dead",
        has_conversation=lambda _sid: True,
        find_bound_copilots=lambda _w, _p: [],
        find_bridge_worktrees=lambda: set(),
        checkout_blocker=lambda _p: None,
    )
    assert dpr.check_dead_pane_recovery_safety(rec, **base) is None

    assert dpr.check_dead_pane_recovery_safety(
        rec, **{**base, "occupancy": dpr.classify_observation(_dead_obs(clients=1))},
    ) == "attached-client-present"
    assert dpr.check_dead_pane_recovery_safety(
        rec, **{**base, "occupancy": dpr.classify_observation(_dead_obs(clients=None))},
    ) == "pane-clients-unknown"
    assert dpr.check_dead_pane_recovery_safety(
        rec, **{**base, "check_liveness": lambda _sid: "live"},
    ) == "live-native-head"
    assert dpr.check_dead_pane_recovery_safety(
        rec, **{**base, "check_liveness": lambda _sid: "unknown"},
    ) == "head-liveness-unverified"
    assert dpr.check_dead_pane_recovery_safety(
        rec, **{**base, "find_bound_copilots": lambda _w, _p: [{"pid": 42}]},
    ) == "active-copilot-owner"
    assert dpr.check_dead_pane_recovery_safety(
        rec, **{**base, "find_bridge_worktrees": lambda: {rec.worktree_id}},
    ) == "active-bridge-owner"
    assert dpr.check_dead_pane_recovery_safety(
        rec, **{**base, "checkout_blocker": lambda _p: "live process(es) still use the checkout: node(99)"},
    ) == "active-checkout-process"
    assert dpr.check_dead_pane_recovery_safety(
        rec, **{**base, "checkout_blocker": lambda _p: (_ for _ in ()).throw(OSError("denied"))},
    ) == "checkout-process-unverified"


@pytest.mark.parametrize(
    ("seed_payload", "record_revision", "expected"),
    [
        # Unclaimed historical seed backdated 365 days -> STILL REFUSED (not inferred terminal from age).
        ({"version": 1, "seed_id": "s1", "kind": "new", "text": "old prompt", "revision": 1, "handoff_id": None}, 1, "unresolved-launch-seed"),
        # Unconfirmed handoff historical seed backdated 365 days -> STILL REFUSED.
        ({"version": 1, "seed_id": "s2", "kind": "resume", "text": "old resume", "revision": 1, "handoff_id": "h-old"}, 1, "unresolved-launch-seed"),
        # Explicit qualified terminal disposition: finished=True -> ADMITTED.
        ({"version": 1, "finished": True, "seed_id": "s3", "revision": 2}, 2, None),
        # Explicit qualified terminal disposition: superseded record revision > seed revision -> ADMITTED.
        ({"version": 1, "seed_id": "s4", "kind": "new", "text": "superseded", "revision": 1, "handoff_id": "h-old"}, 2, None),
    ],
)
def test_seed_disposition_is_never_inferred_from_age(
    tmp_path: Path,
    seed_payload: dict[str, Any],
    record_revision: int,
    expected: str | None,
) -> None:
    rec, yaml_path = _make_record(tmp_path, pending_seed_revision=record_revision)
    _write_seed(yaml_path, payload=seed_payload, backdate_days=365)
    result = dpr.check_dead_pane_recovery_safety(
        rec,
        yaml_path=yaml_path,
        resume_target=HEAD_UUID,
        occupancy=dpr.classify_observation(_dead_obs()),
        check_liveness=lambda _sid: "dead",
        has_conversation=lambda _sid: True,
        find_bound_copilots=lambda _w, _p: [],
        find_bridge_worktrees=lambda: set(),
        checkout_blocker=lambda _p: None,
    )
    assert result == expected


def test_corrupt_launch_seed_file_fails_closed(tmp_path: Path) -> None:
    rec, yaml_path = _make_record(tmp_path)
    seed_path = launch_seed_state.state_path(yaml_path)
    seed_path.parent.mkdir(parents=True, exist_ok=True)
    seed_path.write_text("{corrupt-json", encoding="utf-8")
    assert dpr.check_unresolved_launch_seed(rec, yaml_path) == "launch-seed-unverified"


# -- 3. Exact targeting & TOCTOU retirement vetoes ---------------------------


def test_default_kill_pane_targets_exact_session_qualified_pane_id() -> None:
    captured: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> Any:
        captured.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with patch("subprocess.run", side_effect=fake_run):
        assert dpr._default_kill_pane("wt-demo-1234", "%0", mux="psmux") is True
    assert captured == [["psmux", "kill-pane", "-t", "wt-demo-1234:%0"]]


@pytest.mark.parametrize(
    ("second_obs", "expected_reason"),
    [
        # Same pane ID respawned live before kill.
        (_dead_obs(panes=(Pane("%0", False, True, ""),)), "pane-became-live"),
        # Late client attach before kill.
        (_dead_obs(clients=1), "attached-client-present"),
        # Same-name server replaced before kill.
        (_dead_obs(incarnation="$2:200"), "mux-incarnation-changed"),
        # Unexpected additional pane appeared before kill.
        (_dead_obs(panes=(Pane("%0", True, True, ""), Pane("%1", True, False, ""))), "mux-panes-changed"),
        # Observation turned unknown before kill.
        (Observation("unknown", "ipc-timeout"), "ipc-timeout"),
    ],
)
def test_retire_dead_psmux_session_vetoes_before_sending_any_kill(
    second_obs: Observation,
    expected_reason: str,
) -> None:
    kills: list[tuple[str, str]] = []

    def _record_kill(sess: str, pane: str) -> bool:
        kills.append((sess, pane))
        return True

    ok, reason = dpr.retire_dead_psmux_session(
        "demo-dead-1234",
        expected_incarnation="$1:100",
        expected_pane_ids=frozenset({"%0"}),
        observe_mux=lambda _s: second_obs,
        kill_pane=_record_kill,
        confirm_timeout_s=0.1,
        poll_s=0.01,
    )
    assert ok is False and reason == expected_reason
    assert kills == []


def test_retire_dead_psmux_session_fails_closed_on_partial_or_unknown_post_kill() -> None:
    observations = iter([_dead_obs(), _dead_obs(), Observation("unknown", "post-kill-lost")])
    kills: list[tuple[str, str]] = []

    def _obs(_s: str) -> Observation:
        return next(observations, Observation("unknown", "post-kill-lost"))

    def _record_kill(sess: str, pane: str) -> bool:
        kills.append((sess, pane))
        return True

    ok, reason = dpr.retire_dead_psmux_session(
        "demo-dead-1234",
        expected_incarnation="$1:100",
        expected_pane_ids=frozenset({"%0"}),
        observe_mux=_obs,
        kill_pane=_record_kill,
        confirm_timeout_s=0.05,
        poll_s=0.01,
    )
    assert ok is False and reason == "post-retire-unconfirmed"
    assert kills == [("wt-demo-dead-1234", "%0")]


# -- 4. End-to-end embody --resume-head synthetic fixtures -------------------


def _embody_args(**overrides: Any) -> argparse.Namespace:
    base: dict[str, Any] = dict(
        worktree_id="demo-dead-1234", new=False, codename=None, anchor=False,
        seed=None, fresh=False, resume_head=True, driver=None, profile=None,
        seed_ready_timeout=180.0, verify_timeout=0.0, recovery=False,
        dry_run=False, ensure_mux=False, bridge_acquisition=None,
        bridge_seed_operation=None, deliver_pending_seed=False,
        copilot_args=None, copilot_process_launcher=None, bridge_scope_id=None,
    )
    base.update(overrides)
    return argparse.Namespace(**base)


def _setup_embody_fixture(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    pending_seed_revision: int = 0,
) -> tuple[tracking.WorktreeRecord, Path]:
    rec, yaml_path = _make_record(tmp_path, pending_seed_revision=pending_seed_revision)
    repo = SimpleNamespace(
        worktree_root=str(tmp_path / "worktrees"),
        anchor=str(tmp_path / "anchor"),
        name="demo",
    )
    fake_cfg = SimpleNamespace(repos={"demo": repo}, default_repo=repo, copilot_profiles=[], profile_assignment=None)
    monkeypatch.setattr(agent_policy, "require", lambda *a, **k: None)
    monkeypatch.setattr(agent_policy, "json_refusal", lambda *a, **k: None)
    monkeypatch.setattr("agent_worktrees.worktree_trust.ensure_record_trusted", lambda *a, **k: False)
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: fake_cfg)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *a, **k: yaml_path.parent)
    monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda r: rec.worktree_id)
    monkeypatch.setattr(core, "_preflight_launch", lambda *a, **k: LaunchPreflight())
    monkeypatch.setattr(core, "_build_launch_cmd", lambda *a, **k: ["copilot"])
    monkeypatch.setattr(core, "_build_env", lambda *a, **k: {})
    monkeypatch.setattr(core, "_repo_session_env", lambda *a, **k: {})
    monkeypatch.setattr(sessions, "session_has_conversation_data", lambda sid: sid == HEAD_UUID)
    monkeypatch.setattr("agent_worktrees.embody_resume.session_liveness", lambda _sid: "dead")
    monkeypatch.setattr(dpr, "session_liveness", lambda _sid: "dead")
    monkeypatch.setattr(dpr, "_default_bound_copilots", lambda *a, **k: [])
    monkeypatch.setattr(dpr, "_default_bridge_worktrees", lambda: set())
    monkeypatch.setattr(dpr, "_default_checkout_blocker", lambda _p: None)
    return rec, yaml_path


def test_embody_resume_head_recovers_positively_dead_pane_on_exact_same_head(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _rec, _yaml_path = _setup_embody_fixture(monkeypatch, tmp_path)
    state = {"obs": _dead_obs()}
    kills: list[tuple[str, str]] = []
    spawned: list[dict[str, Any]] = []
    prepared_resume: list[str | None] = []

    def _fake_retire(
        wt_id: str,
        *,
        expected_incarnation: str,
        expected_pane_ids: frozenset[str],
        **_k: Any,
    ) -> tuple[bool, str]:
        kills.append((expected_incarnation, ",".join(sorted(expected_pane_ids))))
        state["obs"] = Observation("absent")
        return True, "retired"

    monkeypatch.setattr(dpr, "embody_mux_occupancy", lambda _w: dpr.classify_observation(state["obs"]))
    monkeypatch.setattr(dpr, "retire_dead_psmux_session", _fake_retire)
    orig_prepare = embody_completion.prepare_mux_command

    def _spy_prepare(cmd: list[str], rp: Path, **kw: Any) -> list[str]:
        prepared_resume.append(kw.get("native_resume_session"))
        return orig_prepare(cmd, rp, **kw)

    def _fake_spawn(
        wt: str, wd: str, cmd: list[str], env: dict[str, str] | None, **_k: Any,
    ) -> dict[str, Any]:
        spawned.append({"wt": wt, "wd": wd, "cmd": list(cmd)})
        return {"ok": True, "session": f"wt-{wt}", "new_pane": "%9", "error": None, "created": True}

    monkeypatch.setattr(embody_completion, "prepare_mux_command", _spy_prepare)
    monkeypatch.setattr(launch_seed_exec, "deferred_command", lambda cmd, *_a, **_k: list(cmd))
    monkeypatch.setattr(sessions, "mux_new_session", _fake_spawn)

    rc = handoff_cli.cmd_embody(_embody_args())
    assert rc == 0
    out = json.loads(capfd.readouterr().out)
    assert out["ok"] is True and out["created"] is True
    assert out["resume_session"] == HEAD_UUID
    assert out["dead_pane_recovered"] is True
    assert kills == [("$1:100", "%0")]
    assert prepared_resume == [HEAD_UUID]
    assert len(spawned) == 1 and f"--resume={HEAD_UUID}" in spawned[0]["cmd"]


def test_embody_resume_head_refuses_unknown_pane_liveness_without_false_reuse(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _setup_embody_fixture(monkeypatch, tmp_path)
    monkeypatch.setattr(
        dpr, "embody_mux_occupancy",
        lambda _w: dpr.PaneOccupancy(status="unknown", reason="native-query-unavailable"),
    )
    monkeypatch.setattr(dpr, "retire_dead_psmux_session", lambda *a, **k: pytest.fail("must not kill"))
    monkeypatch.setattr(sessions, "mux_new_session", lambda *a, **k: pytest.fail("must not spawn"))

    rc = handoff_cli.cmd_embody(_embody_args())
    assert rc == 3
    out = json.loads(capfd.readouterr().out)
    assert out["ok"] is False and "pane liveness" in out["error"]


def test_embody_resume_head_refuses_backdated_unresolved_seed_without_killing_pane(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _rec, yaml_path = _setup_embody_fixture(monkeypatch, tmp_path, pending_seed_revision=1)
    seed_path = _write_seed(
        yaml_path,
        payload={"version": 1, "seed_id": "s-old", "kind": "new", "text": "historical", "revision": 1, "handoff_id": "h-old"},
        backdate_days=365,
    )
    monkeypatch.setattr(dpr, "embody_mux_occupancy", lambda _w: dpr.classify_observation(_dead_obs()))
    monkeypatch.setattr(dpr, "retire_dead_psmux_session", lambda *a, **k: pytest.fail("must not kill"))
    monkeypatch.setattr(sessions, "mux_new_session", lambda *a, **k: pytest.fail("must not spawn"))

    rc = handoff_cli.cmd_embody(_embody_args())
    assert rc == 3
    out = json.loads(capfd.readouterr().out)
    assert out["ok"] is False and "unresolved-launch-seed" in out["error"]
    assert seed_path.is_file()


def test_embody_join_result_rechecks_occupancy_and_refuses_false_reuse_on_dead_pane(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _rec, _yaml_path = _setup_embody_fixture(monkeypatch, tmp_path)
    # Initial / fenced / admitted checks see absent; creation joins a session that is dead.
    calls = iter([
        dpr.PaneOccupancy(status="absent"),
        dpr.PaneOccupancy(status="absent"),
        dpr.PaneOccupancy(status="absent"),
        dpr.classify_observation(_dead_obs()),
    ])
    monkeypatch.setattr(dpr, "embody_mux_occupancy", lambda _w: next(calls))
    monkeypatch.setattr(launch_seed_exec, "deferred_command", lambda cmd, *_a, **_k: list(cmd))
    monkeypatch.setattr(
        sessions, "mux_new_session",
        lambda wt, *_a, **_k: {"ok": True, "session": f"wt-{wt}", "new_pane": None, "error": None, "created": False},
    )

    rc = handoff_cli.cmd_embody(_embody_args())
    assert rc == 3
    out = json.loads(capfd.readouterr().out)
    assert out["ok"] is False and "false reuse" in out["error"]


# -- 5. End-to-end restore-mux provenance, admission fence & receipt ordering -


def test_restore_mux_dead_pane_requires_incarnation_provenance_and_respects_vetoes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    rec, yaml_path = _make_record(tmp_path)
    repo = SimpleNamespace(worktree_root=str(tmp_path / "worktrees"), anchor=str(tmp_path / "anchor"), name="demo")
    fake_cfg = SimpleNamespace(repos={"demo": repo}, default_repo=repo, copilot_profiles=[], profile_assignment=None)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_k: yaml_path.parent)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: fake_cfg)
    monkeypatch.setattr(tracking, "_repo_for_record", lambda *_a, **_k: repo)

    snap_match = restore.LiveMuxSnapshot(
        worktree_id=rec.worktree_id, project="demo", worktree_path=rec.worktree_path,
        mux_session=f"wt-{rec.worktree_id}", session_incarnation="$1:100",
        head_session_id=HEAD_UUID, head_revision=3, creation_nonce="0123456789abcdef",
        observed_at=100.0,
    )
    snap_wrong = restore.LiveMuxSnapshot(
        worktree_id=rec.worktree_id, project="demo", worktree_path=rec.worktree_path,
        mux_session=f"wt-{rec.worktree_id}", session_incarnation="$9:999",
        head_session_id=HEAD_UUID, head_revision=3, creation_nonce="0123456789abcdef",
        observed_at=100.0,
    )
    common: dict[str, Any] = dict(
        check_liveness=lambda _sid: "dead",
        has_conversation=lambda _sid: True,
        find_bound_copilots=lambda _w, _p: [],
        find_bridge_worktrees=lambda: set(),
        checkout_blocker=lambda _p: None,
    )

    # Missing or mismatched incarnation provenance refuses without touching dead pane.
    assert restore.evaluate_worktree_for_restore(
        rec, yaml_path=yaml_path, snapshot=None, observe_mux=lambda _s: _dead_obs(), **common,
    )["reason"] == "mux_dead_pane_unverified_provenance"
    assert restore.evaluate_worktree_for_restore(
        rec, yaml_path=yaml_path, snapshot=snap_wrong, observe_mux=lambda _s: _dead_obs(), **common,
    )["reason"] == "mux_dead_pane_unverified_provenance"

    # Backdated unresolved historical seed refuses with pending_seed before touching dead pane.
    seed_path = _write_seed(
        yaml_path,
        payload={"version": 1, "seed_id": "s-hist", "kind": "resume", "text": "old", "revision": 1, "handoff_id": "h-1"},
        backdate_days=365,
    )
    assert restore.evaluate_worktree_for_restore(
        rec, yaml_path=yaml_path, snapshot=snap_match, observe_mux=lambda _s: _dead_obs(), **common,
    )["reason"] == "pending_seed"
    # Explicit qualified terminal disposition (finished=True) clears the seed gate.
    _write_seed(yaml_path, payload={"version": 1, "finished": True, "seed_id": "s-hist", "revision": 1})
    assert seed_path.is_file()

    # Pre-kill veto (late attach during retirement) leaves NO false launch-dispatched receipt!
    receipt_store = restore.RestoreReceiptStore(tmp_path / "receipts")
    veto_obs = iter([_dead_obs(), _dead_obs(), _dead_obs(clients=1)])
    veto_kills: list[tuple[str, str]] = []

    def _record_veto_kill(sess: str, pane: str) -> bool:
        veto_kills.append((sess, pane))
        return True

    vetoed = restore.restore_worktree_mux(
        rec.worktree_id,
        resume_epoch=77,
        snapshot=snap_match,
        receipts=receipt_store,
        observe_mux=lambda _s: next(veto_obs),
        kill_dead_pane=_record_veto_kill,
        launcher=lambda *_a: pytest.fail("must not launch after retirement veto"),
        **common,
    )
    assert vetoed["ok"] is False and vetoed["reason"] == "dead_pane_retire_failed:attached-client-present"
    assert veto_kills == []
    assert receipt_store.get(rec.worktree_id, HEAD_UUID, 77) is None

    # Full positive dead-pane restore holds launch_admission during kill, releases before launch!
    mux_state = {"obs": _dead_obs()}
    kills: list[tuple[str, str]] = []
    admission_free_at_launch: list[bool] = []

    def _kill(sess: str, pane: str) -> bool:
        kills.append((sess, pane))
        mux_state["obs"] = Observation("absent")
        return True

    def _launch(_c: Any, _r: Any, sid: str) -> dict[str, Any]:
        # Verify launch_admission.guard was released before invoking launcher!
        with launch_admission.guard(yaml_path):
            admission_free_at_launch.append(True)
        assert sid == HEAD_UUID
        return {"ok": True, "created": True, "session": f"wt-{rec.worktree_id}", "new_pane": "%5"}

    restored = restore.restore_worktree_mux(
        rec.worktree_id,
        resume_epoch=78,
        snapshot=snap_match,
        receipts=receipt_store,
        observe_mux=lambda _s: mux_state["obs"],
        kill_dead_pane=_kill,
        launcher=_launch,
        confirm_native_start=lambda _s, _h: (True, "restored"),
        **common,
    )
    assert restored["ok"] is True and restored["restored"] is True
    assert kills == [(f"wt-{rec.worktree_id}", "%0")]
    assert admission_free_at_launch == [True]
    saved_receipt = receipt_store.get(rec.worktree_id, HEAD_UUID, 78)
    assert saved_receipt is not None and saved_receipt["state"] == "restored"
