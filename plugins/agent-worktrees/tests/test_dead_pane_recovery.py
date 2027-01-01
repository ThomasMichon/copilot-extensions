"""Isolated synthetic regressions for safe Windows PSMux dead-pane same-head recovery."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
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


_Status = Literal["active", "complete", "completed", "pushed", "finalizing", "finalized", "orphaned", "archived"]


def _make_record(
    tmp_path: Path,
    *,
    wt_id: str = "demo-dead-1234",
    head_id: str | None = HEAD_UUID,
    status: _Status = "active",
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
        status=status,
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


def _dead_pid_obs(
    *,
    incarnation: str = "$1:100",
    clients: int | None = 0,
    pid: int | None = 999999,
) -> Observation:
    return Observation("present", incarnation=incarnation, clients=clients, panes=(Pane("%0", True, True, "", pid=pid),))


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
    # Duplicate pane IDs fail closed even when one row is marked live.
    dup_live = Observation("present", incarnation="$1:1", clients=0, panes=(Pane("%0", False, True, ""), Pane("%0", True, False, "")))
    assert dpr.classify_observation(dup_live).status == "unknown"
    # All-dead with duplicate pane IDs fails closed.
    dup = Observation("present", incarnation="$1:1", clients=0, panes=(Pane("%0", True, True, ""), Pane("%0", True, False, "")))
    assert dpr.classify_observation(dup).status == "unknown"
    # All-dead with valid incarnation & pane IDs.
    dead = dpr.classify_observation(_dead_obs())
    assert dead.status == "all-dead" and dead.incarnation == "$1:100" and dead.pane_ids == ("%0",)


# -- 2. Fail-closed safety gates & age-independent seed disposition ----------


def test_inspect_windows_psmux_occupancy_uses_multi_namespace_observer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[str]] = []

    def _fake_many(names: list[str], *, timeout: float = 1.0) -> dict[str, Observation]:
        seen.append(list(names))
        return {names[0]: Observation("unknown", "other-namespace")}

    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setattr(dpr, "observe_psmux_many", _fake_many)
    occ = dpr.inspect_windows_psmux_occupancy("demo-dead-1234")
    assert seen == [["wt-demo-dead-1234"]]
    assert occ.status == "unknown" and occ.reason == "other-namespace"


def test_safety_gates_refuse_incumbents_attached_clients_status_pids_and_namespaces(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    rec, yaml_path = _make_record(tmp_path)
    monkeypatch.setattr(dpr, "_pane_pid_running", lambda pid: pid == os.getpid())
    base: dict[str, Any] = dict(
        yaml_path=yaml_path,
        resume_target=HEAD_UUID,
        occupancy=dpr.classify_observation(_dead_obs()),
        check_liveness=lambda _sid: "dead",
        has_conversation=lambda _sid: True,
        find_bound_copilots=lambda _w, _p: [],
        find_bridge_worktrees=lambda: set(),
        checkout_blocker=lambda _p: None,
        observe_with_pid=lambda _s: _dead_pid_obs(),
        check_provenance=lambda _r, _o: None,
        check_creation_binary=lambda: None,
    )
    assert dpr.check_dead_pane_recovery_safety(rec, **base) is None

    # Child terminal status eligibility enforced in shared gate (preview + destructive).
    completed_rec, completed_yaml = _make_record(tmp_path, wt_id="demo-done-1234", status="completed")
    assert dpr.check_dead_pane_recovery_safety(
        completed_rec, **{**base, "yaml_path": completed_yaml},
    ) == "ineligible-worktree-status"

    # Missing/null pane PID, live pane PID, or unverified PID read all refuse.
    assert dpr.check_dead_pane_recovery_safety(
        rec, **{**base, "observe_with_pid": lambda _s: _dead_pid_obs(pid=None)},
    ) == "pane-pid-unverified"
    assert dpr.check_dead_pane_recovery_safety(
        rec, **{**base, "observe_with_pid": lambda _s: _dead_pid_obs(pid=os.getpid())},
    ) == "pane-process-alive"
    assert dpr.check_dead_pane_recovery_safety(
        rec, **{**base, "observe_with_pid": lambda _s: Observation("unknown", "pid-query-failed")},
    ) == "pane-pid-unverified"

    # Provenance & creation-binary checks refuse before retirement.
    assert dpr.check_dead_pane_recovery_safety(
        rec, **{**base, "check_provenance": lambda _r, _o: "unverified-mux-provenance"},
    ) == "unverified-mux-provenance"
    assert dpr.check_dead_pane_recovery_safety(
        rec, **{**base, "check_creation_binary": lambda: "mux-creation-binary-unsupported"},
    ) == "mux-creation-binary-unsupported"

    # Prepared native argument validation rejects startup prompts and conflicting selectors.
    assert dpr.check_prepared_native_arguments(["copilot", f"--resume={HEAD_UUID}"], expected_head=HEAD_UUID) is None
    assert dpr.check_prepared_native_arguments(["copilot", "--interactive", "hi"], expected_head=HEAD_UUID) == "startup-prompt-disallowed-during-dead-pane-recovery"
    assert dpr.check_prepared_native_arguments(["copilot", "--resume=other"], expected_head=HEAD_UUID) == "conflicting-session-selector-during-dead-pane-recovery"
    assert dpr.check_prepared_native_arguments(["copilot", "--continue"], expected_head=HEAD_UUID) == "conflicting-session-selector-during-dead-pane-recovery"

    # Unscoped named namespace refuses before retirement.
    monkeypatch.setenv("COPILOT_DRIVER_PSMUX_NAMESPACE", "foreign-ns")
    assert dpr.check_dead_pane_recovery_safety(rec, **base) == "named-namespace-unscoped"
    assert dpr.check_dead_pane_recovery_safety(rec, **{**base, "namespace": "foreign-ns"}) is None
    monkeypatch.delenv("COPILOT_DRIVER_PSMUX_NAMESPACE", raising=False)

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
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    seed_payload: dict[str, Any],
    record_revision: int,
    expected: str | None,
) -> None:
    rec, yaml_path = _make_record(tmp_path, pending_seed_revision=record_revision)
    _write_seed(yaml_path, payload=seed_payload, backdate_days=365)
    monkeypatch.setattr(dpr, "_pane_pid_running", lambda _pid: False)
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
        observe_with_pid=lambda _s: _dead_pid_obs(),
        check_provenance=lambda _r, _o: None,
        check_creation_binary=lambda: None,
    )
    assert result == expected


def test_corrupt_launch_seed_file_fails_closed(tmp_path: Path) -> None:
    rec, yaml_path = _make_record(tmp_path)
    seed_path = launch_seed_state.state_path(yaml_path)
    seed_path.parent.mkdir(parents=True, exist_ok=True)
    seed_path.write_text("{corrupt-json", encoding="utf-8")
    assert dpr.check_unresolved_launch_seed(rec, yaml_path) == "launch-seed-unverified"


# -- 3. Exact targeting & TOCTOU retirement vetoes ---------------------------


def test_default_kill_pane_uses_direct_authenticated_tcp_without_spawning_psmux_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "wt-demo-1234.port").write_text("45123\n", encoding="utf-8")
    (tmp_path / "wt-demo-1234.key").write_text("0123456789abcdef0123456789abcdef\n", encoding="utf-8")
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("COPILOT_DRIVER_PSMUX_NAMESPACE", raising=False)
    sent: list[tuple[int, str]] = []

    def fake_tcp(
        port: int, key: str, command: str, *, timeout: float = 2.0, deadline: float | None = None,
    ) -> str | None:
        assert key == "0123456789abcdef0123456789abcdef"
        assert deadline is not None
        sent.append((port, command))
        if command.startswith("display-message"):
            return "wt-demo-1234\t$0:100\t3.4.0\n"
        if command.startswith("show-options -p"):
            return "on\n"
        if command.startswith("if-shell -t %1 -F"):
            return "RETIRED\n"
        return ""

    monkeypatch.setattr(dpr, "_tcp_exchange", fake_tcp)
    # Must NEVER spawn psmux.exe CLI, NEVER issue kill-session -t, and NEVER touch window/session options!
    with patch("subprocess.run", side_effect=AssertionError("must not spawn psmux CLI")):
        assert dpr._default_kill_pane(
            "wt-demo-1234", "%1", expected_incarnation="$0:100", sole_pane=True,
        ) is True
    assert len(sent) == 3
    assert sent[1][1] == "show-options -p -t %1 -v remain-on-exit"
    assert "if-shell -t %1 -F" in sent[2][1]
    assert "session_name" in sent[2][1] and "session_windows" in sent[2][1] and "window_panes" in sent[2][1]
    assert "session_attached" in sent[2][1] and "pane_dead" in sent[2][1]
    assert "wt-demo-1234|$0:100|1|1|0|1" in sent[2][1]
    assert "set-option -p -t %1 remain-on-exit off" in sent[2][1]
    assert 'respawn-pane -t %1 \\"cmd.exe /d /c exit 0\\"' in sent[2][1]
    assert all("set-option -w" not in cmd and "set-option remain-on-exit" not in cmd for _p, cmd in sent)
    assert all("kill-session" not in cmd for _p, cmd in sent)

    # Running 3.3.4 server endpoint is rejected BEFORE any option query/write or respawn!
    sent_334: list[str] = []

    def fake_tcp_334(
        port: int, key: str, command: str, *, timeout: float = 2.0, deadline: float | None = None,
    ) -> str | None:
        sent_334.append(command)
        return "wt-demo-1234\t$0:100\t3.3.4\n"

    monkeypatch.setattr(dpr, "_tcp_exchange", fake_tcp_334)
    assert dpr._default_kill_pane(
        "wt-demo-1234", "%1", expected_incarnation="$0:100", sole_pane=True,
    ) is False
    assert len(sent_334) == 1 and sent_334[0].startswith("display-message")

    # Single-guard REFUSED (late client attach or live pane) leaves pane options completely untouched!
    sent_refused: list[str] = []

    def fake_tcp_refused(
        port: int, key: str, command: str, *, timeout: float = 2.0, deadline: float | None = None,
    ) -> str | None:
        sent_refused.append(command)
        if command.startswith("display-message"):
            return "wt-demo-1234\t$0:100\t3.4.0\n"
        if command.startswith("show-options -p"):
            return "on\n"
        return "REFUSED\n"

    monkeypatch.setattr(dpr, "_tcp_exchange", fake_tcp_refused)
    assert dpr._default_kill_pane(
        "wt-demo-1234", "%1", expected_incarnation="$0:100", sole_pane=True,
    ) is False
    assert len(sent_refused) == 3  # no rollback needed because REFUSED never ran set-option

    # Unexpected ERROR from respawn inside if-shell runs guarded rollback to original remain-on-exit!
    sent_err: list[str] = []

    def fake_tcp_err(
        port: int, key: str, command: str, *, timeout: float = 2.0, deadline: float | None = None,
    ) -> str | None:
        sent_err.append(command)
        if command.startswith("display-message"):
            return "wt-demo-1234\t$0:100\t3.4.0\n"
        if command.startswith("show-options -p"):
            return "failed\n"
        if command.startswith("if-shell") and "respawn-pane" in command:
            return "ERROR: respawn failed\n"
        return ""

    monkeypatch.setattr(dpr, "_tcp_exchange", fake_tcp_err)
    assert dpr._default_kill_pane(
        "wt-demo-1234", "%1", expected_incarnation="$0:100", sole_pane=True,
    ) is False
    assert "if-shell -t %1 -F" in sent_err[-1] and "set-option -p -t %1 remain-on-exit failed" in sent_err[-1]

    # Ambiguous/lost reply (None) MUST NOT send any rollback!
    sent_none: list[str] = []

    def fake_tcp_none(
        port: int, key: str, command: str, *, timeout: float = 2.0, deadline: float | None = None,
    ) -> str | None:
        sent_none.append(command)
        if command.startswith("display-message"):
            return "wt-demo-1234\t$0:100\t3.4.0\n"
        if command.startswith("show-options -p"):
            return "on\n"
        return None

    monkeypatch.setattr(dpr, "_tcp_exchange", fake_tcp_none)
    assert dpr._default_kill_pane(
        "wt-demo-1234", "%1", expected_incarnation="$0:100", sole_pane=True,
    ) is False
    assert len(sent_none) == 3  # no rollback after ambiguous None reply

    # Rendezvous swapped after identity reply MUST fail before touching the replacement server!
    swapped_ports: list[int] = []

    def fake_tcp_swap(
        port: int, key: str, command: str, *, timeout: float = 2.0, deadline: float | None = None,
    ) -> str | None:
        swapped_ports.append(port)
        if command.startswith("display-message"):
            (tmp_path / "wt-demo-1234.port").write_text("55555\n", encoding="utf-8")
            return "wt-demo-1234\t$0:100\t3.4.0\n"
        raise AssertionError("must not send options or respawn after rendezvous swap")

    monkeypatch.setattr(dpr, "_tcp_exchange", fake_tcp_swap)
    assert dpr._default_kill_pane(
        "wt-demo-1234", "%1", expected_incarnation="$0:100", sole_pane=True,
    ) is False
    assert swapped_ports == [45123]
    (tmp_path / "wt-demo-1234.port").write_text("45123\n", encoding="utf-8")

    # Refuses when COPILOT_DRIVER_PSMUX_NAMESPACE is set without explicit namespace scope.
    monkeypatch.setattr(dpr, "_tcp_exchange", fake_tcp)
    sent.clear()
    monkeypatch.setenv("COPILOT_DRIVER_PSMUX_NAMESPACE", "other-ns")
    assert dpr._default_kill_pane(
        "wt-demo-1234", "%1", expected_incarnation="$0:100", sole_pane=True,
    ) is False
    assert sent == []

    # Refuses mismatched server incarnation before sending options or respawn-pane.
    monkeypatch.delenv("COPILOT_DRIVER_PSMUX_NAMESPACE", raising=False)
    assert dpr._default_kill_pane(
        "wt-demo-1234", "%1", expected_incarnation="$9:999", sole_pane=True,
    ) is False
    assert len(sent) == 1 and sent[0][1].startswith("display-message")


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
    monkeypatch.setattr(dpr, "_associated_unreadable_process_blocker", lambda *_a, **_k: None)
    monkeypatch.setattr(dpr, "_observe_panes_with_pid", lambda _s, **_k: _dead_pid_obs())
    monkeypatch.setattr(dpr, "_pane_pid_running", lambda _pid: False)
    monkeypatch.setattr(dpr, "verify_mux_incarnation_provenance", lambda _r, _o: None)
    monkeypatch.setattr(dpr, "_default_creation_binary_check", lambda: None)
    monkeypatch.setattr(dpr, "check_other_namespace_conflict", lambda _s, **_k: None)
    monkeypatch.setattr(dpr, "verify_running_server_version", lambda _s, **_k: None)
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


def test_embody_join_result_rechecks_occupancy_on_windows_and_never_reports_false_reuse(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _rec, _yaml_path = _setup_embody_fixture(monkeypatch, tmp_path)
    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setattr(dpr, "embody_mux_occupancy", lambda _w: dpr.PaneOccupancy(status="absent"))
    monkeypatch.setattr(dpr, "inspect_windows_psmux_occupancy", lambda _w: dpr.classify_observation(_dead_obs()))
    monkeypatch.setattr(launch_seed_exec, "deferred_command", lambda cmd, *_a, **_k: list(cmd))
    monkeypatch.setattr(
        sessions, "mux_new_session",
        lambda wt, *_a, **_k: {"ok": True, "session": f"wt-{wt}", "new_pane": None, "error": None, "created": False},
    )

    rc = handoff_cli.cmd_embody(_embody_args())
    assert rc == 3
    out = json.loads(capfd.readouterr().out)
    assert out["ok"] is False and "false reuse" in out["error"]
    assert out["launch_action"] == "attempted"


def test_embody_join_result_preserves_posix_join_without_extra_probe(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _rec, _yaml_path = _setup_embody_fixture(monkeypatch, tmp_path)
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr(dpr, "embody_mux_occupancy", lambda _w: dpr.PaneOccupancy(status="absent"))
    monkeypatch.setattr(dpr, "inspect_windows_psmux_occupancy", lambda _w: pytest.fail("must not probe on POSIX"))
    monkeypatch.setattr(launch_seed_exec, "deferred_command", lambda cmd, *_a, **_k: list(cmd))
    monkeypatch.setattr(
        sessions, "mux_new_session",
        lambda wt, *_a, **_k: {"ok": True, "session": f"wt-{wt}", "new_pane": None, "error": None, "created": False},
    )

    rc = handoff_cli.cmd_embody(_embody_args())
    assert rc == 0
    out = json.loads(capfd.readouterr().out)
    assert out["ok"] is True and out["created"] is False and out["launch_action"] == "reuse"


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
    monkeypatch.setattr(dpr, "_pane_pid_running", lambda _pid: False)
    monkeypatch.setattr(dpr, "_default_creation_binary_check", lambda: None)
    common: dict[str, Any] = dict(
        check_liveness=lambda _sid: "dead",
        has_conversation=lambda _sid: True,
        find_bound_copilots=lambda _w, _p: [],
        find_bridge_worktrees=lambda: set(),
        checkout_blocker=lambda _p: None,
        observe_with_pid=lambda _s: _dead_pid_obs(),
    )

    # Default (resident monitor) skips present dead panes without retiring them.
    assert restore.evaluate_worktree_for_restore(
        rec, yaml_path=yaml_path, snapshot=snap_match, observe_mux=lambda _s: _dead_obs(), **common,
    )["reason"] == "mux_already_live"

    # Explicit CLI opt-in: missing or mismatched incarnation provenance refuses without touching dead pane.
    assert restore.evaluate_worktree_for_restore(
        rec, yaml_path=yaml_path, snapshot=None, observe_mux=lambda _s: _dead_obs(),
        allow_dead_pane_recovery=True, **common,
    )["reason"] == "mux_dead_pane_unverified_provenance"
    assert restore.evaluate_worktree_for_restore(
        rec, yaml_path=yaml_path, snapshot=snap_wrong, observe_mux=lambda _s: _dead_obs(),
        allow_dead_pane_recovery=True, **common,
    )["reason"] == "mux_dead_pane_unverified_provenance"

    # Backdated unresolved historical seed refuses with pending_seed before touching dead pane.
    seed_path = _write_seed(
        yaml_path,
        payload={"version": 1, "seed_id": "s-hist", "kind": "resume", "text": "old", "revision": 1, "handoff_id": "h-1"},
        backdate_days=365,
    )
    assert restore.evaluate_worktree_for_restore(
        rec, yaml_path=yaml_path, snapshot=snap_match, observe_mux=lambda _s: _dead_obs(),
        allow_dead_pane_recovery=True, **common,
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
        allow_dead_pane_recovery=True,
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
        allow_dead_pane_recovery=True,
        launcher=_launch,
        confirm_native_start=lambda _s, _h: (True, "restored"),
        **common,
    )
    assert restored["ok"] is True and restored["restored"] is True
    assert kills == [(f"wt-{rec.worktree_id}", "%0")]
    assert admission_free_at_launch == [True]
    saved_receipt = receipt_store.get(rec.worktree_id, HEAD_UUID, 78)
    assert saved_receipt is not None and saved_receipt["state"] == "restored"

    # Preflight failure OR exception (default launcher) refuses BEFORE retiring pane or reserving receipt!
    preflight_kills: list[tuple[str, str]] = []

    def _record_preflight_kill(sess: str, pane: str) -> bool:
        preflight_kills.append((sess, pane))
        return True

    monkeypatch.setattr(
        handoff_cli, "_preflight_launch",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("launcher unsupported")),
    )
    preflight_failed = restore.restore_worktree_mux(
        rec.worktree_id,
        resume_epoch=79,
        snapshot=snap_match,
        receipts=receipt_store,
        observe_mux=lambda _s: _dead_obs(),
        kill_dead_pane=_record_preflight_kill,
        allow_dead_pane_recovery=True,
        **common,
    )
    assert preflight_failed["ok"] is False and "launcher unsupported" in preflight_failed["reason"]
    assert preflight_kills == []
    assert receipt_store.get(rec.worktree_id, HEAD_UUID, 79) is None

    # Contention on launch_admission returns a retryable per-worktree result (never raises).
    with launch_admission.guard(yaml_path):
        busy = restore.restore_worktree_mux(
            rec.worktree_id,
            resume_epoch=80,
            snapshot=snap_match,
            receipts=receipt_store,
            observe_mux=lambda _s: _dead_obs(),
            kill_dead_pane=lambda *_a: pytest.fail("must not kill while admission is busy"),
            launcher=_launch,
            allow_dead_pane_recovery=True,
            **common,
        )
    assert busy["ok"] is False and busy["reason"] == "launch_admission_busy"
    assert receipt_store.get(rec.worktree_id, HEAD_UUID, 80) is None

    # Restored pane dying again in the same resume epoch MUST return ok=False, restored=False!
    died_again = restore.restore_worktree_mux(
        rec.worktree_id,
        resume_epoch=78,
        snapshot=snap_match,
        receipts=receipt_store,
        observe_mux=lambda _s: _dead_obs(),
        kill_dead_pane=lambda *_a: pytest.fail("must not retire when already attempted"),
        launcher=_launch,
        allow_dead_pane_recovery=True,
        **common,
    )
    assert died_again["ok"] is False and died_again["restored"] is False
    assert died_again["already_attempted"] is True and died_again["prior_state"] == "restored"

    # Resident restorer schedules busy retries per-candidate so unrelated ready peers proceed immediately!
    now = [100.0]
    snap_peer = restore.LiveMuxSnapshot(
        worktree_id="peer-wt-5678", project="demo", worktree_path=rec.worktree_path,
        mux_session="wt-peer-wt-5678", session_incarnation="$2:200",
        head_session_id=HEAD_UUID, head_revision=1, creation_nonce="fedcba9876543210",
        observed_at=100.0,
    )
    seen_allow: list[bool] = []

    def _resident_restore(_wt: str, **kw: Any) -> dict[str, Any]:
        seen_allow.append(bool(kw.get("allow_dead_pane_recovery")))
        return {"ok": False, "restored": False, "reason": "launch_admission_busy"}

    restorer = restore.ResidentPsmuxResumeRestorer(
        sleep_bias_reader=lambda: 80,
        clock=lambda: now[0],
        receipts=receipt_store,
        restore_fn=_resident_restore,
    )
    restorer._pending_epoch = 80
    restorer._pending_queue = [snap_peer]
    due = restore.DueRestoreCandidate(snapshot=snap_match, resume_epoch=80, managed_mux_live=False)
    restorer.execute_candidate(due)
    assert seen_allow == [False]
    assert restorer.has_demand is True
    # Unrelated ready peer proceeds immediately without waiting for busy worktree's 2s backoff!
    next_peer = restorer.take_due_candidate("psmux")
    assert next_peer is not None and next_peer.snapshot.worktree_id == "peer-wt-5678"
    assert restorer.take_due_candidate("psmux") is None  # busy candidate still backing off
    now[0] += 3.0
    retried = restorer.take_due_candidate("psmux")
    assert retried is not None and retried.snapshot.worktree_id == rec.worktree_id


def test_prepared_native_arguments_validates_windows_wrappers_json_payloads_and_short_aliases() -> None:
    # 1. Windows launch-command.ps1 wrapper past `--`
    ok_wrapper = ["pwsh.exe", "-File", r"C:\scripts\launch-command.ps1", "--", "copilot", f"--resume={HEAD_UUID}"]
    assert dpr.check_prepared_native_arguments(ok_wrapper, expected_head=HEAD_UUID) is None
    bad_wrapper_prompt = [*ok_wrapper, "-i", "sneaky prompt"]
    assert dpr.check_prepared_native_arguments(bad_wrapper_prompt, expected_head=HEAD_UUID) == "startup-prompt-disallowed-during-dead-pane-recovery"
    bad_wrapper_short_r = ["pwsh.exe", "-File", r"C:\scripts\launch-command.ps1", "--", "copilot", "-r", "other-head", f"--resume={HEAD_UUID}"]
    assert dpr.check_prepared_native_arguments(bad_wrapper_short_r, expected_head=HEAD_UUID) == "conflicting-session-selector-during-dead-pane-recovery"

    # 2. Windows default-setup.ps1 -NativeArgumentsJson payload
    ok_json = [
        "pwsh.exe", "-File", r"C:\scripts\default-setup.ps1",
        "-NativeArgumentsJson", json.dumps({"args": ["--model", "gpt-5", f"--resume={HEAD_UUID}"]}),
    ]
    assert dpr.check_prepared_native_arguments(ok_json, expected_head=HEAD_UUID) is None
    bad_json_prompt = [
        "pwsh.exe", "-File", r"C:\scripts\default-setup.ps1",
        "-NativeArgumentsJson", json.dumps({"args": ["-p", "run me", f"--resume={HEAD_UUID}"]}),
    ]
    assert dpr.check_prepared_native_arguments(bad_json_prompt, expected_head=HEAD_UUID) == "startup-prompt-disallowed-during-dead-pane-recovery"
    bad_json_short_r = [
        "pwsh.exe", "-File", r"C:\scripts\default-setup.ps1",
        "-NativeArgumentsJson", json.dumps({"args": ["-r=other", f"--resume={HEAD_UUID}"]}),
    ]
    assert dpr.check_prepared_native_arguments(bad_json_short_r, expected_head=HEAD_UUID) == "conflicting-session-selector-during-dead-pane-recovery"
    # Bare copilot without expected head selector refuses.
    assert dpr.check_prepared_native_arguments(["copilot", "--model", "gpt-5"], expected_head=HEAD_UUID) == "conflicting-session-selector-during-dead-pane-recovery"
    # Positional prompt after native `--` refuses.
    assert dpr.check_prepared_native_arguments(["copilot", f"--resume={HEAD_UUID}", "--", "hello"], expected_head=HEAD_UUID) == "startup-prompt-disallowed-during-dead-pane-recovery"


def test_restore_mux_validates_replayed_profile_args_in_dry_run_and_live_outside_fence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    rec, yaml_path = _make_record(tmp_path)
    repo = SimpleNamespace(worktree_root=str(tmp_path / "worktrees"), anchor=str(tmp_path / "anchor"), name="demo")
    fake_cfg = SimpleNamespace(repos={"demo": repo}, default_repo=repo, copilot_profiles=[], profile_assignment=None)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_k: yaml_path.parent)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: fake_cfg)
    monkeypatch.setattr(tracking, "_repo_for_record", lambda *_a, **_k: repo)
    monkeypatch.setattr(dpr, "_pane_pid_running", lambda _pid: False)
    monkeypatch.setattr(dpr, "_default_creation_binary_check", lambda: None)
    monkeypatch.setattr(handoff_cli, "_preflight_launch", lambda *_a, **_k: LaunchPreflight())
    monkeypatch.setattr(
        handoff_cli, "_build_launch_cmd",
        lambda *_a, **_k: ["pwsh.exe", "-File", r"C:\scripts\launch-command.ps1", "--", "copilot", "-i", "bad-profile-prompt"],
    )
    fence_entered: list[bool] = []

    def _forbid_fence(*_a: Any, **_k: Any) -> Any:
        fence_entered.append(True)
        raise AssertionError("must validate outside fence")

    monkeypatch.setattr(bridge_acquisition_launch, "launch_fence", _forbid_fence)
    snap = restore.LiveMuxSnapshot(
        worktree_id=rec.worktree_id, project="demo", worktree_path=rec.worktree_path,
        mux_session=f"wt-{rec.worktree_id}", session_incarnation="$1:100",
        head_session_id=HEAD_UUID, head_revision=3, creation_nonce="0123456789abcdef",
        observed_at=100.0,
    )
    receipt_store = restore.RestoreReceiptStore(tmp_path / "receipts")
    for is_dry in (True, False):
        res = restore.restore_worktree_mux(
            rec.worktree_id,
            resume_epoch=91,
            dry_run=is_dry,
            snapshot=snap,
            receipts=receipt_store,
            observe_mux=lambda _s: _dead_obs(),
            observe_with_pid=lambda _s: _dead_pid_obs(),
            check_liveness=lambda _sid: "dead",
            has_conversation=lambda _sid: True,
            find_bound_copilots=lambda _w, _p: [],
            find_bridge_worktrees=lambda: set(),
            checkout_blocker=lambda _p: None,
            kill_dead_pane=lambda *_a: pytest.fail("must not retire when profile args fail validation"),
            allow_dead_pane_recovery=True,
        )
        assert res["ok"] is False and res["reason"] == "startup-prompt-disallowed-during-dead-pane-recovery"
    assert fence_entered == []


def test_other_namespace_conflict_blocks_before_retiring_default_namespace_pane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_remote_driver import mux_inventory

    monkeypatch.delenv("COPILOT_DRIVER_PSMUX_NAMESPACE", raising=False)
    monkeypatch.setattr(
        mux_inventory, "observe_registrations",
        lambda **_k: {"wt-demo-dead-1234": ("wt-demo-dead-1234", 0), "alt__wt-demo-dead-1234": ("wt-demo-dead-1234", 0)},
    )
    assert dpr.check_other_namespace_conflict("wt-demo-dead-1234") == "other-namespace"
    kills: list[tuple[str, str]] = []

    def _record_ns_kill(sess: str, pane: str) -> bool:
        kills.append((sess, pane))
        return True

    ok, reason = dpr.retire_dead_psmux_session(
        "demo-dead-1234",
        expected_incarnation="$1:100",
        expected_pane_ids=frozenset({"%0"}),
        observe_mux=None,
        kill_pane=_record_ns_kill,
    )
    assert ok is False and reason == "other-namespace"
    assert kills == []


def test_associated_unreadable_windows_process_uses_census_command_line(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from agent_worktrees import procs, windows_process_census

    wt_dir = tmp_path / "wt-assoc"
    wt_dir.mkdir()
    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setattr(procs, "parent_pid", lambda _pid: None)
    monkeypatch.setattr(procs, "_win_kernel32", lambda: object())
    monkeypatch.setattr(procs, "_win_enum_pids", lambda strict=True: [424242])
    monkeypatch.setattr(windows_process_census, "command_line", lambda pid: f"node.exe --cwd {wt_dir}" if pid == 424242 else None)
    monkeypatch.setattr(procs, "_win_read_cwd", lambda _k32, _pid: ("", "node.exe"))
    monkeypatch.setattr(dpr, "_pane_pid_running", lambda pid: pid == 424242)
    blocker = dpr._associated_unreadable_process_blocker(str(wt_dir), worktree_id="demo-assoc-1234")
    assert blocker is not None and "unreadable working directory" in blocker


def test_embody_mux_occupancy_on_windows_ignores_patched_has_mux_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setattr(sessions, "has_mux_session", lambda _w: True)
    monkeypatch.setattr(
        dpr, "observe_psmux_many",
        lambda names, **_k: {names[0]: _dead_obs()},
    )
    occ = dpr.embody_mux_occupancy("demo-dead-1234")
    assert occ.status == "all-dead"


def test_retire_refuses_multi_pane_sessions_before_sending_any_command() -> None:
    kills: list[str] = []

    def _forbid_kill(_s: str, pane: str) -> bool:
        kills.append(pane)
        return True

    ok, reason = dpr.retire_dead_psmux_session(
        "demo-multi-1234",
        expected_incarnation="$1:100",
        expected_pane_ids=frozenset({"%1", "%2"}),
        observe_mux=lambda _s: _dead_obs(panes=(Pane("%1", True, True, ""), Pane("%2", True, False, ""))),
        kill_pane=_forbid_kill,
        confirm_timeout_s=1.0,
        poll_s=0.005,
    )
    assert ok is False and reason == "multi-pane-session-unsupported"
    assert kills == []


def test_restore_mux_all_continues_batch_after_lifecycle_fence_timeout(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    from agent_worktrees import reclaim_cli

    rec1, y1 = _make_record(tmp_path, wt_id="wt-timeout-1")
    rec2, _y2 = _make_record(tmp_path, wt_id="wt-ok-2")
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_k: y1.parent)
    seen: list[str] = []

    def _fake_restore(wt_id: str, **_k: Any) -> dict[str, Any]:
        seen.append(wt_id)
        if wt_id == rec1.worktree_id:
            raise TimeoutError("relocation fence timed out")
        return {"contract": restore.CONTRACT, "worktree_id": wt_id, "eligible": False, "ok": True, "restored": False, "reason": "mux_already_live"}

    monkeypatch.setattr(restore, "restore_worktree_mux", _fake_restore)
    rc = reclaim_cli.cmd_restore_mux(argparse.Namespace(worktree_id=None, all=True, dry_run=False, resume_epoch=12, json=True))
    assert rc == 1
    assert set(seen) == {rec1.worktree_id, rec2.worktree_id}
    payload = json.loads(capfd.readouterr().out)
    by_id = {item["worktree_id"]: item for item in payload["results"]}
    assert by_id[rec1.worktree_id]["ok"] is False and by_id[rec1.worktree_id]["reason"] == "lifecycle_fence_timeout"
    assert by_id[rec2.worktree_id]["ok"] is True


def test_non_interactive_modes_ssh_route_and_334_server_are_refused_before_retirement(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # 1. Non-interactive modes (--help, -h, --version, -v, --acp, --stdio) are rejected.
    for flag in ("--help", "-h", "--version", "-v", "--acp", "--stdio"):
        assert (
            dpr.check_prepared_native_arguments(["copilot", f"--resume={HEAD_UUID}", flag], expected_head=HEAD_UUID)
            == "non-interactive-mode-disallowed-during-dead-pane-recovery"
        )
    # 2. Windows SSH caller refuses dead-pane creation route before retirement.
    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setattr("agent_worktrees.windows_worktree_mux.ssh_caller", lambda: True)
    assert dpr._default_creation_binary_check() == "mux-creation-ssh-route-unverified"

    # 3. Running 3.3.4 server fails read-only eligibility BEFORE retirement even if 3.4+ is on PATH!
    (tmp_path / "wt-demo-dead-1234.port").write_text("45123\n", encoding="utf-8")
    (tmp_path / "wt-demo-dead-1234.key").write_text("0123456789abcdef0123456789abcdef\n", encoding="utf-8")
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("COPILOT_DRIVER_PSMUX_NAMESPACE", raising=False)
    monkeypatch.setattr(dpr, "_tcp_exchange", lambda *_a, **_k: "wt-demo-dead-1234\t$1:100\t3.3.4\n")
    assert dpr.verify_running_server_version("wt-demo-dead-1234", expected_incarnation="$1:100") == "mux-server-version-unsupported"


def test_restore_mux_dry_run_writes_no_shell_files_reserves_receipt_before_retire_and_registry_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from agent_worktrees import managed_mux_registry, psmux_restore_store

    rec, yaml_path = _make_record(tmp_path)
    repo = SimpleNamespace(worktree_root=str(tmp_path / "worktrees"), anchor=str(tmp_path / "anchor"), name="demo")
    fake_cfg = SimpleNamespace(repos={"demo": repo}, default_repo=repo, copilot_profiles=[], profile_assignment=None)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_k: yaml_path.parent)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: fake_cfg)
    monkeypatch.setattr(tracking, "_repo_for_record", lambda *_a, **_k: repo)
    monkeypatch.setattr(dpr, "_pane_pid_running", lambda _pid: False)
    monkeypatch.setattr(dpr, "_default_creation_binary_check", lambda: None)
    monkeypatch.setattr(handoff_cli, "_preflight_launch", lambda *_a, **_k: LaunchPreflight())
    monkeypatch.setattr(handoff_cli, "_build_launch_cmd", lambda *_a, **_k: ["copilot"])
    monkeypatch.setattr(handoff_cli, "_build_env", lambda *_a, **_k: {})
    monkeypatch.setattr(handoff_cli, "_repo_session_env", lambda *_a, **_k: {})
    monkeypatch.setattr(dpr, "supports_automatic_restore", lambda *_a, **_k: True)
    monkeypatch.setattr(
        launch_seed_exec, "deferred_command",
        lambda *_a, **_k: pytest.fail("dry-run must not materialize deferred launch scripts"),
    )
    # Scoped Worktree Manager mapping fallback works when no last-live snapshot exists!
    monkeypatch.setattr(
        managed_mux_registry, "live_mapping_for_session",
        lambda sess: {"worktree_id": rec.worktree_id, "project": "demo", "session_incarnation": "$1:100"} if sess == f"wt-{rec.worktree_id}" else None,
    )
    monkeypatch.setattr(psmux_restore_store, "load_last_live", lambda *_a, **_k: None)

    receipt_store = restore.RestoreReceiptStore(tmp_path / "receipts")
    common: dict[str, Any] = dict(
        observe_with_pid=lambda _s: _dead_pid_obs(),
        check_liveness=lambda _sid: "dead",
        has_conversation=lambda _sid: True,
        find_bound_copilots=lambda _w, _p: [],
        find_bridge_worktrees=lambda: set(),
        checkout_blocker=lambda _p: None,
    )
    dry = restore.restore_worktree_mux(
        rec.worktree_id,
        resume_epoch=95,
        dry_run=True,
        snapshot=None,
        receipts=receipt_store,
        observe_mux=lambda _s: _dead_obs(),
        allow_dead_pane_recovery=True,
        **common,
    )
    assert dry["ok"] is True and dry["dry_run"] is True and dry["dead_mux_incarnation"] == "$1:100"

    # Unwritable receipt store MUST fail BEFORE retiring the dead pane!
    class _ReadOnlyStore(restore.RestoreReceiptStore):
        def reserve_uncertain(self, *args: Any, **kwargs: Any) -> tuple[bool, dict[str, Any]]:
            raise restore.ReceiptStoreError("disk full")

    ro_store = _ReadOnlyStore(tmp_path / "receipts-ro")
    res_ro = restore.restore_worktree_mux(
        rec.worktree_id,
        resume_epoch=96,
        dry_run=False,
        snapshot=None,
        receipts=ro_store,
        observe_mux=lambda _s: _dead_obs(),
        kill_dead_pane=lambda *_a: pytest.fail("must not retire pane when receipt reservation fails"),
        launcher=lambda *_a: pytest.fail("must not launch"),
        allow_dead_pane_recovery=True,
        **common,
    )
    assert res_ro["ok"] is False and res_ro["reason"] == "receipt_store_unavailable"


def test_retire_passes_remaining_budget_to_observer_and_restore_all_handles_missing_and_value_errors(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    from agent_worktrees import reclaim_cli

    seen_timeouts: list[float] = []

    def _timed_obs(_s: str, *, timeout: float = 9.9) -> Observation:
        seen_timeouts.append(timeout)
        return Observation("absent")

    ok, reason = dpr.retire_dead_psmux_session(
        "demo-dead-1234",
        expected_incarnation="$1:100",
        expected_pane_ids=frozenset({"%0"}),
        observe_mux=_timed_obs,
        confirm_timeout_s=0.12,
    )
    assert ok is True and reason == "already-absent"
    assert seen_timeouts and all(0 < t <= 0.12 for t in seen_timeouts)

    # restore-mux --all continues after FileNotFoundError and ValueError!
    r1, y1 = _make_record(tmp_path, wt_id="wt-gone-1")
    r2, _y2 = _make_record(tmp_path, wt_id="wt-refused-2")
    r3, _y3 = _make_record(tmp_path, wt_id="wt-still-runs-3")
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_k: y1.parent)

    def _fake_restore_batch(wt_id: str, **_k: Any) -> dict[str, Any]:
        if wt_id == r1.worktree_id:
            raise FileNotFoundError("vanished")
        if wt_id == r2.worktree_id:
            raise ValueError("hosting refused")
        return {"contract": restore.CONTRACT, "worktree_id": wt_id, "eligible": False, "ok": True, "restored": False, "reason": "mux_already_live"}

    monkeypatch.setattr(restore, "restore_worktree_mux", _fake_restore_batch)
    rc = reclaim_cli.cmd_restore_mux(argparse.Namespace(worktree_id=None, all=True, dry_run=False, resume_epoch=13, json=True))
    assert rc == 1
    by_id = {item["worktree_id"]: item for item in json.loads(capfd.readouterr().out)["results"]}
    assert by_id[r1.worktree_id]["reason"] == "missing_worktree_record"
    assert "hosting refused" in by_id[r2.worktree_id]["reason"]
    assert by_id[r3.worktree_id]["ok"] is True


def test_round6_bash_c_refusal_3phase_receipt_target_pinning_and_dry_run_native_capability(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # 1. Unrecognized bash -c launcher refuses even when trailing args contain --resume=<head>.
    bash_c = ["bash", "/scripts/launch-command.sh", "--", "bash", "-c", "copilot --fresh", "_", f"--resume={HEAD_UUID}"]
    assert dpr.check_prepared_native_arguments(bash_c, expected_head=HEAD_UUID) == "unverified-native-arguments-during-dead-pane-recovery"

    # 2. _write_temp OSError translates to ReceiptStoreError in mark_detail / reserve_uncertain.
    store = restore.RestoreReceiptStore(tmp_path / "receipts-io")
    monkeypatch.setattr("tempfile.mkstemp", lambda **_k: (_ for _ in ()).throw(OSError("ENOSPC")))
    with pytest.raises(restore.ReceiptStoreError):
        store.mark_detail("wt-1", HEAD_UUID, 1, detail="launch-dispatched")
    monkeypatch.undo()

    # 3. 3-phase receipt: pre-retire-reserved crash is reclaimable under admission; ambiguous TCP outcome is retained!
    rec, yaml_path = _make_record(tmp_path)
    repo = SimpleNamespace(worktree_root=str(tmp_path / "worktrees"), anchor=str(tmp_path / "anchor"), name="demo")
    fake_cfg = SimpleNamespace(repos={"demo": repo}, default_repo=repo, copilot_profiles=[], profile_assignment=None)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_k: yaml_path.parent)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: fake_cfg)
    monkeypatch.setattr(tracking, "_repo_for_record", lambda *_a, **_k: repo)
    monkeypatch.setattr(dpr, "_pane_pid_running", lambda _pid: False)
    monkeypatch.setattr(dpr, "_default_creation_binary_check", lambda: None)
    snap = restore.LiveMuxSnapshot(
        worktree_id=rec.worktree_id, project="demo", worktree_path=rec.worktree_path,
        mux_session=f"wt-{rec.worktree_id}", session_incarnation="$1:100",
        head_session_id=HEAD_UUID, head_revision=3, creation_nonce="0123456789abcdef",
        observed_at=100.0,
    )
    common: dict[str, Any] = dict(
        observe_with_pid=lambda _s: _dead_pid_obs(),
        check_liveness=lambda _sid: "dead",
        has_conversation=lambda _sid: True,
        find_bound_copilots=lambda _w, _p: [],
        find_bridge_worktrees=lambda: set(),
        checkout_blocker=lambda _p: None,
    )
    # Simulated crash after pre-retire-reserved (no command sent): retry under admission reclaims & succeeds!
    rstore = restore.RestoreReceiptStore(tmp_path / "receipts-3p")
    rstore.reserve_uncertain(rec.worktree_id, HEAD_UUID, 101, detail="pre-retire-reserved")
    # Ambiguous failure on dispatch (kill_pane returns False without confirmed refusal) MUST retain uncertain receipt!
    ambig = restore.restore_worktree_mux(
        rec.worktree_id,
        resume_epoch=101,
        snapshot=snap,
        receipts=rstore,
        observe_mux=lambda _s: _dead_obs(),
        kill_dead_pane=lambda *_a: False,
        launcher=lambda *_a: pytest.fail("must not launch"),
        allow_dead_pane_recovery=True,
        **common,
    )
    assert ambig["ok"] is False and ambig["reason"] == "dead_pane_retire_failed:kill-pane-failed"
    retained = rstore.get(rec.worktree_id, HEAD_UUID, 101)
    assert retained is not None and retained["state"] == "uncertain" and retained["detail"] == "retire-uncertain"

    # 4. Preflight saw absent, fenced probe sees a NEW dead pane ($2:200) -> refuses dead_pane_target_changed_retry_preflight without retiring!
    snap2 = restore.LiveMuxSnapshot(
        worktree_id=rec.worktree_id, project="demo", worktree_path=rec.worktree_path,
        mux_session=f"wt-{rec.worktree_id}", session_incarnation="$2:200",
        head_session_id=HEAD_UUID, head_revision=3, creation_nonce="0123456789abcdef",
        observed_at=100.0,
    )
    seq = iter([Observation("absent"), _dead_obs(incarnation="$2:200")])
    changed = restore.restore_worktree_mux(
        rec.worktree_id,
        resume_epoch=102,
        snapshot=snap2,
        receipts=rstore,
        observe_mux=lambda _s: next(seq),
        kill_dead_pane=lambda *_a: pytest.fail("must not retire unqualified dead pane"),
        launcher=lambda *_a: pytest.fail("must not launch"),
        allow_dead_pane_recovery=True,
        **{**common, "observe_with_pid": lambda _s: _dead_pid_obs(incarnation="$2:200")},
    )
    assert changed["ok"] is False and changed["reason"] == "dead_pane_target_changed_retry_preflight"

    # 5. Dry-run checks automatic_restore native setup prerequisite without writing files!
    monkeypatch.setattr(handoff_cli, "_preflight_launch", lambda *_a, **_k: LaunchPreflight())
    monkeypatch.setattr(handoff_cli, "_build_launch_cmd", lambda *_a, **_k: ["copilot"])
    monkeypatch.setattr(handoff_cli, "_build_env", lambda *_a, **_k: {})
    monkeypatch.setattr(handoff_cli, "_repo_session_env", lambda *_a, **_k: {})
    monkeypatch.setattr(dpr, "supports_automatic_restore", lambda *_a, **_k: False)
    dry_unsup = restore.restore_worktree_mux(
        rec.worktree_id,
        resume_epoch=103,
        dry_run=True,
        snapshot=snap2,
        receipts=rstore,
        observe_mux=lambda _s: _dead_obs(incarnation="$2:200"),
        allow_dead_pane_recovery=True,
        **{**common, "observe_with_pid": lambda _s: _dead_pid_obs(incarnation="$2:200")},
    )
    assert dry_unsup["ok"] is False and dry_unsup["reason"] == "automatic_restore_native_setup_unsupported"


def test_round7_concurrent_retirement_marker_blocks_false_reuse_and_fenced_owner_revalidation(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    from agent_worktrees import dead_pane_args

    # 1. In-progress dead-pane retirement marker makes a concurrent embody refuse instead of reusing the transient exit helper!
    rec, yaml_path = _setup_embody_fixture(monkeypatch, tmp_path)
    marker = dead_pane_args.retirement_marker_path(yaml_path)
    marker.write_text(json.dumps({"pid": 999998, "started_at": 9999999999.0}), encoding="utf-8")
    monkeypatch.setattr(dpr, "_pane_pid_running", lambda pid: pid == 999998)
    # Even if the mux observer reports a transiently "live" exit helper, concurrent embody MUST refuse!
    monkeypatch.setattr(
        dpr, "embody_mux_occupancy",
        lambda _w: dpr.PaneOccupancy(status="live", incarnation="$1:100", clients=0, panes=(Pane("%0", False, True, ""),)),
    )
    rc = handoff_cli.cmd_embody(_embody_args())
    assert rc == 3
    out = json.loads(capfd.readouterr().out)
    assert out["ok"] is False and "dead-pane-retirement-in-progress" in out["error"]
    marker.unlink()

    # 2. Fenced restore-mux revalidates Bridge/Copilot ownership at admission even when preflight saw none!
    repo = SimpleNamespace(worktree_root=str(tmp_path / "worktrees"), anchor=str(tmp_path / "anchor"), name="demo")
    fake_cfg = SimpleNamespace(repos={"demo": repo}, default_repo=repo, copilot_profiles=[], profile_assignment=None)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_k: yaml_path.parent)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: fake_cfg)
    monkeypatch.setattr(tracking, "_repo_for_record", lambda *_a, **_k: repo)
    bridge_calls = [set(), {rec.worktree_id}]
    rstore = restore.RestoreReceiptStore(tmp_path / "receipts-r7")
    res = restore.restore_worktree_mux(
        rec.worktree_id,
        resume_epoch=110,
        receipts=rstore,
        observe_mux=lambda _s: Observation("absent"),
        check_liveness=lambda _sid: "dead",
        has_conversation=lambda _sid: True,
        find_bound_copilots=lambda _w, _p: [],
        find_bridge_worktrees=lambda: bridge_calls.pop(0) if bridge_calls else {rec.worktree_id},
        launcher=lambda *_a: pytest.fail("must not launch when Bridge took ownership before admission"),
    )
    assert res["ok"] is False and res["reason"] == "active_bridge_owner_present"


def test_round8_atomic_marker_generation_overlap_absent_cutoff_and_scoped_fenced_owners(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    from agent_worktrees import dead_pane_args

    rec, yaml_path = _setup_embody_fixture(monkeypatch, tmp_path)
    marker = dead_pane_args.retirement_marker_path(yaml_path)

    # 1. Corrupt / partial marker JSON fails closed!
    marker.write_text("{partial", encoding="utf-8")
    assert dpr.retirement_in_progress(yaml_path) is True
    marker.unlink()

    # 2. Overlapping retirement (started and finished DURING mux probe) is caught via generation bump in BOTH early check and post-join!
    def _probe_with_overlap(_wt: str) -> dpr.PaneOccupancy:
        with dead_pane_args.retirement_marker(yaml_path):
            pass
        return dpr.PaneOccupancy(status="live", incarnation="$1:100", clients=0, panes=(Pane("%0", False, True, ""),))

    overlapped = dpr.observe_occupancy_with_retirement_guard(
        rec.worktree_id, yaml_path=yaml_path, probe_fn=_probe_with_overlap,
    )
    assert overlapped.status == "unknown" and overlapped.reason == "dead-pane-retirement-in-progress"

    # 3. Atomic marker publish failure refuses BEFORE dispatching any retirement command!
    monkeypatch.setattr(dead_pane_args, "_atomic_write_json", lambda *_a: (_ for _ in ()).throw(dead_pane_args.RetirementMarkerError("ro fs")))
    monkeypatch.setattr(dpr, "embody_mux_occupancy", lambda _w: dpr.classify_observation(_dead_obs()))
    monkeypatch.setattr(dpr, "retire_dead_psmux_session", lambda *_a, **_k: pytest.fail("must not retire when marker fails"))
    monkeypatch.setattr(launch_seed_exec, "deferred_command", lambda cmd, *_a, **_k: list(cmd))
    monkeypatch.setattr(sessions, "mux_new_session", lambda *_a, **_k: pytest.fail("must not spawn"))
    rc = handoff_cli.cmd_embody(_embody_args())
    assert rc == 3
    assert "retirement-marker-unavailable" in json.loads(capfd.readouterr().out)["error"]
    monkeypatch.undo()

    # 4. Absent-mux restore skips dead-pane preflight cutoff even if preflight took > 5s!
    rec2, yaml2 = _make_record(tmp_path, wt_id="wt-absent-slow")
    repo = SimpleNamespace(worktree_root=str(tmp_path / "worktrees"), anchor=str(tmp_path / "anchor"), name="demo")
    fake_cfg = SimpleNamespace(repos={"demo": repo}, default_repo=repo, copilot_profiles=[], profile_assignment=None)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_k: yaml2.parent)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: fake_cfg)
    monkeypatch.setattr(tracking, "_repo_for_record", lambda *_a, **_k: repo)
    rstore = restore.RestoreReceiptStore(tmp_path / "receipts-r8")
    _, _, _, early = dpr.prepare_restore_under_admission(
        rec2.worktree_id, yaml2, HEAD_UUID, 120,
        store=rstore, receipt_error_cls=restore.ReceiptStoreError,
        evaluate=lambda _r: {"eligible": True, "head_session_id": HEAD_UUID, "mux_session": f"wt-{rec2.worktree_id}", "reason": "qualified_for_same_head_restore"},
        observe_mux=lambda _s: Observation("absent"), kill_pane=None,
        expected_dead_incarnation=None, expected_dead_panes=None,
        preflight_monotonic=0.0,
    )
    assert early is None

    # 5. fast_fenced=True uses scoped target-only owner check (ZERO host-wide scans inside .finalize.lock)!
    monkeypatch.setattr(dpr, "_default_bound_copilots", lambda *_a, **_k: pytest.fail("must not run host-wide bound_copilots under lock"))
    monkeypatch.setattr(dpr, "_default_bridge_worktrees", lambda: pytest.fail("must not run host-wide bridge scan under lock"))
    monkeypatch.setattr(dpr, "_pane_pid_running", lambda _pid: False)
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path / "empty-session-state")
    assert dpr.check_dead_pane_recovery_safety(
        rec2, yaml_path=yaml2, resume_target=HEAD_UUID, occupancy=dpr.classify_observation(_dead_obs()),
        check_liveness=lambda _sid: "dead", has_conversation=lambda _sid: True,
        checkout_blocker=lambda _p: None,
        observe_with_pid=lambda _s: _dead_pid_obs(), check_provenance=lambda _r, _o: None,
        check_creation_binary=lambda: None, fast_fenced=True,
    ) is None


def test_round9_invalid_utf8_uncertain_marker_late_unregistered_bridge_detached_and_delta_pids(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from agent_worktrees import dead_pane_args, locks

    rec, yaml_path = _make_record(tmp_path, wt_id="wt-r9-1234")
    marker = dead_pane_args.retirement_marker_path(yaml_path)

    # 1. Invalid UTF-8 bytes in retirement marker fail closed without raising UnicodeDecodeError!
    marker.write_bytes(b"\xff\xfe\xfd")
    assert dpr.retirement_in_progress(yaml_path) is True
    marker.unlink()

    # 2. Abandoned active marker (dead sender PID) persists target and treats it as uncertain; probe stays read-only!
    marker.write_text(
        json.dumps({"active": True, "generation": 7, "incarnation": "$1:100", "panes": ["%0"], "pid": 999997, "started_at": 1.0}),
        encoding="utf-8",
    )
    monkeypatch.setattr(dpr, "_pane_pid_running", lambda _pid: False)
    before_bytes = marker.read_bytes()
    still_there = dpr.observe_occupancy_with_retirement_guard(
        rec.worktree_id, yaml_path=yaml_path,
        probe_fn=lambda _w: dpr.PaneOccupancy(status="live", incarnation="$1:100", clients=0, panes=(Pane("%0", False, True, ""),)),
    )
    assert still_there.status == "unknown" and still_there.reason == "dead-pane-retirement-uncertain"
    resolved_absent = dpr.observe_occupancy_with_retirement_guard(
        rec.worktree_id, yaml_path=yaml_path,
        probe_fn=lambda _w: dpr.PaneOccupancy(status="absent"),
    )
    assert resolved_absent.status == "absent"
    assert marker.read_bytes() == before_bytes  # read-only probe never rewrites marker!
    marker.unlink()

    # 3. New unregistered session/Bridge dir detected in O(1) via session-state mtime_ns change!
    state_dir = tmp_path / "session-state-r9"
    state_dir.mkdir(parents=True)
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)
    mtime_before = dead_pane_args.snapshot_session_state_mtime_ns()
    assert mtime_before is not None
    # Simulate directory mtime change when an unregistered Bridge/Copilot dir appears after preflight.
    assert dead_pane_args.check_target_session_owners(
        rec, HEAD_UUID, check_liveness=lambda _s: "dead",
        preflight_session_dir_mtime_ns=mtime_before - 1,
    ) == "owner-evidence-stale-retry-preflight"

    # Registered session Bridge lock caught directly in O(1)!
    head_dir = state_dir / HEAD_UUID
    head_dir.mkdir(parents=True)
    (head_dir / "bridge.lock").write_text(
        json.dumps({"pid": os.getpid(), "worktree_id": rec.worktree_id}), encoding="utf-8",
    )
    monkeypatch.setattr(locks, "lock_is_running", lambda data: data.get("pid") == os.getpid())
    assert dead_pane_args.check_target_session_owners(
        rec, HEAD_UUID, check_liveness=lambda _s: "dead",
    ) == "active-bridge-owner"
    (head_dir / "bridge.lock").unlink()

    # 4. Existing detached non-head historical session dir fails closed in BOTH recovery AND real fast_launch_guard!
    from agent_worktrees import fast_launch_guard

    detached_sid = "22222222-3333-4444-8555-666666666666"
    assert rec.sessions is not None
    rec.sessions.append(tracking.SessionEntry(session_id=detached_sid, started_at="2026-12-25T00:00:00Z", state="handed-off"))
    detached_dir = state_dir / detached_sid
    detached_dir.mkdir(parents=True)
    (detached_dir / "workspace.yaml").write_text("cwd: /other\n", encoding="utf-8")
    monkeypatch.setattr(sessions, "_is_detached_session", lambda p: p.name == detached_sid)
    assert dead_pane_args.check_target_session_owners(
        rec, HEAD_UUID, check_liveness=lambda sid: "dead" if sid == HEAD_UUID else "unknown",
    ) == "process-owner-unverified"
    with pytest.raises(fast_launch_guard.FastLaunchRefusal) as exc_info:
        fast_launch_guard.check_fast_cold_admission(
            rec, native_resume_session=HEAD_UUID, require_cold_stop=False,
        )
    assert exc_info.value.code == "session-liveness-unknown"
    # When detached dir does NOT exist on disk, recovery proceeds cleanly!
    (detached_dir / "workspace.yaml").unlink()
    detached_dir.rmdir()
    assert dead_pane_args.check_target_session_owners(
        rec, HEAD_UUID, check_liveness=lambda _sid: "dead",
    ) is None

    # 5. Existing PID changing its CWD into the checkout between preflight and admission is caught!
    cwd_state = {"in_checkout": False}

    def _dynamic_blocker(path: str) -> str | None:
        return "pid 100 (pwsh.exe) cwd inside checkout" if cwd_state["in_checkout"] else None

    assert dead_pane_args.check_checkout_occupancy_at_admission(
        rec.worktree_path, worktree_id=rec.worktree_id, checkout_blocker=_dynamic_blocker,
    ) is None
    cwd_state["in_checkout"] = True
    assert dead_pane_args.check_checkout_occupancy_at_admission(
        rec.worktree_path, worktree_id=rec.worktree_id, checkout_blocker=_dynamic_blocker,
    ) == "active-checkout-process"

    # 6. Pre-send TCP failure (0 bytes sent) invokes on_confirmed_refused so no false uncertain receipt/marker is left!
    (tmp_path / "wt-presend.port").write_text("45123\n", encoding="utf-8")
    (tmp_path / "wt-presend.key").write_text("0123456789abcdef0123456789abcdef\n", encoding="utf-8")
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("COPILOT_DRIVER_PSMUX_NAMESPACE", raising=False)
    refused_called: list[bool] = []

    def _presend_tcp(port: int, key: str, command: str, *, timeout: float = 2.0, deadline: float | None = None) -> str | None:
        if command.startswith("display-message"):
            return "wt-presend\t$0:100\t3.4.0\n"
        if command.startswith("show-options -p"):
            return "on\n"
        dpr._LAST_TCP_BYTES_SENT.set(False)
        return None

    def _mark_refused() -> None:
        refused_called.append(True)

    monkeypatch.setattr(dpr, "_tcp_exchange", _presend_tcp)
    assert dpr._default_kill_pane(
        "wt-presend", "%1", expected_incarnation="$0:100", on_confirmed_refused=_mark_refused,
    ) is False
    assert refused_called == [True]

    # 7. Grouped short flags (-xi, -sp, -vp) are rejected before pane retirement!
    for grouped in ("-xi", "-sp", "-vp"):
        assert (
            dpr.check_prepared_native_arguments(["copilot", f"--resume={HEAD_UUID}", grouped], expected_head=HEAD_UUID)
            == "unverified-native-arguments-during-dead-pane-recovery"
        )

    # 8. Bridge writing bridge.lock inside an EXISTING unregistered session dir via session-lock write (Windows) bumps worktree revision!
    from agent_worktrees import session_metadata_cli

    monkeypatch.setattr("platform.system", lambda: "Windows")
    existing_unreg = state_dir / "88888888-8888-4888-8888-888888888888"
    existing_unreg.mkdir(parents=True, exist_ok=True)
    rev_before = dead_pane_args.snapshot_worktree_bridge_revision(rec.worktree_id)
    assert rev_before == 0
    assert session_metadata_cli.cmd_session_lock(argparse.Namespace(
        action="write", kind="bridge", session=existing_unreg.name,
        worktree=rec.worktree_id, pid=os.getpid(), json=False,
    )) == 0
    assert dead_pane_args.check_target_session_owners(
        rec, HEAD_UUID, check_liveness=lambda _s: "dead",
        preflight_bridge_revision=rev_before,
    ) == "owner-evidence-stale-retry-preflight"
    assert dead_pane_args.check_target_session_owners(
        rec, HEAD_UUID, check_liveness=lambda _s: "dead",
    ) == "active-bridge-owner"

    # 9. Uncertain retirement marker left by embody blocks restore-mux preflight AND live restore until pane is absent!
    with dead_pane_args.retirement_marker(yaml_path, incarnation="$1:100", panes=["%0"]) as r_out:
        r_out.resolved = False
    snap = restore.LiveMuxSnapshot(
        worktree_id=rec.worktree_id, project="demo", worktree_path=rec.worktree_path,
        mux_session=f"wt-{rec.worktree_id}", session_incarnation="$1:100",
        head_session_id=HEAD_UUID, head_revision=3, creation_nonce="0123456789abcdef",
        observed_at=100.0,
    )
    blocked = restore.evaluate_worktree_for_restore(
        rec, yaml_path=yaml_path, snapshot=snap,
        observe_mux=lambda _s: _dead_obs(), observe_with_pid=lambda _s: _dead_pid_obs(),
        check_liveness=lambda _s: "dead", has_conversation=lambda _s: True,
        find_bound_copilots=lambda _w, _p: [], find_bridge_worktrees=lambda: set(),
        checkout_blocker=lambda _p: None, allow_dead_pane_recovery=True,
    )
    assert blocked["eligible"] is False and blocked["reason"] == "dead_pane_retirement_uncertain"
    # Once the pane is conclusively gone (absent), restore-mux is eligible again!
    unblocked = restore.evaluate_worktree_for_restore(
        rec, yaml_path=yaml_path, snapshot=snap,
        observe_mux=lambda _s: Observation("absent"),
        check_liveness=lambda _s: "dead", has_conversation=lambda _s: True,
        find_bound_copilots=lambda _w, _p: [], find_bridge_worktrees=lambda: set(),
        checkout_blocker=lambda _p: None, allow_dead_pane_recovery=True,
    )
    assert unblocked["eligible"] is True


def test_round10_bridge_claim_coordination_omitted_pid_bounded_census_and_absent_mux_cwd(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    import time
    from agent_worktrees import dead_pane_args, locks, procs, session_metadata_cli, windows_process_census

    rec, yaml_path = _make_record(tmp_path, wt_id="wt-r10-1234")
    state_dir = tmp_path / "session-state-r10"
    state_dir.mkdir(parents=True)
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)

    # 1. session-lock write --worktree ... with omitted --pid (None) on Windows uses effective PID, does not crash, and publishes JSON!
    monkeypatch.setattr("platform.system", lambda: "Windows")
    unreg_sid = "77777777-7777-4777-8777-777777777777"
    (state_dir / unreg_sid).mkdir()
    rc = session_metadata_cli.cmd_session_lock(argparse.Namespace(
        action="write", kind="bridge", session=unreg_sid,
        worktree=rec.worktree_id, pid=None, json=True,
    ))
    assert rc == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["ok"] is True and payload["pid"] == os.getpid()
    lock_data = locks.read_lock(state_dir / unreg_sid / "bridge.lock")
    assert lock_data is not None and lock_data["pid"] == os.getpid()
    rev = dead_pane_args.snapshot_worktree_bridge_revision(rec.worktree_id)
    assert rev is not None and rev >= 2
    (state_dir / unreg_sid / "bridge.lock").unlink()

    # 2. Failed revision publication fails session-lock write closed and NEVER writes bridge.lock!
    fail_sid = "66666666-6666-4666-8666-666666666666"
    (state_dir / fail_sid).mkdir()
    monkeypatch.setattr(
        dead_pane_args, "_atomic_write_json",
        lambda *_a: (_ for _ in ()).throw(dead_pane_args.RetirementMarkerError("disk full")),
    )
    rc_fail = session_metadata_cli.cmd_session_lock(argparse.Namespace(
        action="write", kind="bridge", session=fail_sid,
        worktree=rec.worktree_id, pid=None, json=False,
    ))
    assert rc_fail == 1
    assert not (state_dir / fail_sid / "bridge.lock").exists()
    monkeypatch.undo()
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)
    monkeypatch.setattr("platform.system", lambda: "Windows")

    # 3. Incomplete in-flight Bridge claim (state == "publishing", BEFORE bridge.lock exists) blocks recovery!
    pub_sid = "55555555-5555-4555-8555-555555555555"
    (state_dir / pub_sid).mkdir()
    dead_pane_args.record_worktree_bridge_owner_revision(rec.worktree_id, pub_sid, os.getpid(), state="publishing")
    assert not (state_dir / pub_sid / "bridge.lock").exists()
    assert dead_pane_args.check_target_session_owners(
        rec, HEAD_UUID, check_liveness=lambda _s: "dead",
    ) == "active-bridge-owner"
    dead_pane_args.record_worktree_bridge_owner_revision(rec.worktree_id, pub_sid, os.getpid(), state="aborted")

    # 4. Held worktree_bridge_claim_guard blocks prepare_restore_under_admission fail-closed without retiring pane!
    rstore = restore.RestoreReceiptStore(tmp_path / "receipts-r10")
    with dead_pane_args.worktree_bridge_claim_guard(rec.worktree_id):
        monkeypatch.setattr(
            dead_pane_args, "worktree_bridge_claim_guard",
            lambda *_a, **_k: (_ for _ in ()).throw(TimeoutError("busy")),
        )
        _, _, _, early = dpr.prepare_restore_under_admission(
            rec.worktree_id, yaml_path, HEAD_UUID, 130,
            store=rstore, receipt_error_cls=restore.ReceiptStoreError,
            evaluate=lambda _r: pytest.fail("must not evaluate while bridge claim lock busy"),
            observe_mux=lambda _s: _dead_obs(), kill_pane=lambda *_a: pytest.fail("must not retire"),
            expected_dead_incarnation="$1:100", expected_dead_panes=["%0"],
            preflight_monotonic=time.monotonic(),
        )
        assert early is not None and early["reason"] == "bridge_owner_unverified"
    monkeypatch.undo()
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)

    # 5. Single-pass Windows preflight census + bounded admission check skips unchanged unreadable PIDs & catches new/cd PIDs!
    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setattr(procs, "_win_kernel32", lambda: object())
    monkeypatch.setattr(dpr, "_pane_pid_running", lambda _pid: True)
    table = {
        os.getpid(): {"ppid": 1, "name": "python.exe", "start_time": "100"},
        2001: {"ppid": 1, "name": "svchost.exe", "start_time": "200"},
        2002: {"ppid": 1, "name": "pwsh.exe", "start_time": "300"},
    }
    cwds: dict[int, str] = {2001: "", 2002: str(tmp_path)}
    cmd_calls: list[int] = []
    monkeypatch.setattr(locks, "windows_process_table", lambda: dict(table))
    monkeypatch.setattr(procs, "_win_read_cwd", lambda _k32, pid: (cwds.get(pid, ""), "proc.exe"))

    def _fake_cmdline(pid: int) -> str | None:
        cmd_calls.append(pid)
        return "svchost.exe -k netsvcs" if pid == 2001 else f"node.exe --wt {rec.worktree_id}"

    monkeypatch.setattr(windows_process_census, "command_line", _fake_cmdline)
    census, err = dead_pane_args.capture_checkout_census(rec.worktree_path, worktree_id=rec.worktree_id)
    assert err is None and census is not None and 2002 in census.readable_pids and 2001 not in census.readable_pids
    assert cmd_calls == [2001]  # only unreadable PID queried in preflight
    cmd_calls.clear()
    # Admission recheck skips unchanged unreadable PID 2001 (ZERO command_line rescans)!
    assert dead_pane_args.check_checkout_occupancy_at_admission(
        rec.worktree_path, worktree_id=rec.worktree_id, preflight_census=census, deadline=time.monotonic() + 2.0,
    ) is None
    assert cmd_calls == []
    # Existing readable PID 2002 cd-ing into checkout IS caught at admission!
    cwds[2002] = rec.worktree_path
    assert dead_pane_args.check_checkout_occupancy_at_admission(
        rec.worktree_path, worktree_id=rec.worktree_id, preflight_census=census, deadline=time.monotonic() + 2.0,
    ) == "active-checkout-process"
    cwds[2002] = str(tmp_path)
    # Newly spawned unreadable worktree-associated PID 2003 IS caught at admission!
    table[2003] = {"ppid": 1, "name": "node.exe", "start_time": "400"}
    assert dead_pane_args.check_checkout_occupancy_at_admission(
        rec.worktree_path, worktree_id=rec.worktree_id, preflight_census=census, deadline=time.monotonic() + 2.0,
    ) == "checkout-process-unverified"
    assert cmd_calls == [2003]
    del table[2003]
    # Expired deadline fails closed!
    assert dead_pane_args.check_checkout_occupancy_at_admission(
        rec.worktree_path, worktree_id=rec.worktree_id, preflight_census=census, deadline=time.monotonic() - 0.1,
    ) == "checkout-process-unverified"

    # 6. Absent-mux restore-mux does NOT apply checkout-retirement veto even when caller CWD is inside checkout!
    monkeypatch.undo()
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)
    (state_dir / HEAD_UUID).mkdir(exist_ok=True)
    snap = restore.LiveMuxSnapshot(
        worktree_id=rec.worktree_id, project="demo", worktree_path=rec.worktree_path,
        mux_session=f"wt-{rec.worktree_id}", session_incarnation="$1:100",
        head_session_id=HEAD_UUID, head_revision=3, creation_nonce="0123456789abcdef",
        observed_at=100.0,
    )
    for fenced in (False, True):
        res_absent = restore.evaluate_worktree_for_restore(
            rec, yaml_path=yaml_path, snapshot=snap,
            observe_mux=lambda _s: Observation("absent"),
            check_liveness=lambda _s: "dead", has_conversation=lambda _s: True,
            checkout_blocker=lambda _p: "live process still uses the checkout: current process",
            fast_fenced=fenced,
        )
        assert res_absent["reason"] == "qualified_for_same_head_restore"
        assert res_absent["eligible"] is True


def test_round11_variadic_options_posix_lock_reconcile_retire_and_bridge_reserve(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import time
    from agent_worktrees import dead_pane_args, fast_launch_guard, locks, procs, session_metadata_cli, windows_process_census

    # 1. Variadic permission options (--deny-tool shell, --allow-tool read write) accepted!
    assert dpr.check_prepared_native_arguments(
        ["copilot", f"--resume={HEAD_UUID}", "--deny-tool", "shell"], expected_head=HEAD_UUID,
    ) is None
    assert dpr.check_prepared_native_arguments(
        ["copilot", "--allow-tool", "read", "write", f"--resume={HEAD_UUID}"], expected_head=HEAD_UUID,
    ) is None

    rec, yaml_path = _make_record(tmp_path, wt_id="wt-r11-1234")
    state_dir = tmp_path / "session-state-r11"
    state_dir.mkdir(parents=True)
    (state_dir / HEAD_UUID).mkdir()
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)

    # 2. POSIX session-lock write keeps fast single-write path without Windows Bridge claim lease/revision!
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr(
        dead_pane_args, "publish_worktree_bridge_lock",
        lambda *_a, **_k: pytest.fail("POSIX session-lock write must not invoke Windows bridge-claim guard"),
    )
    assert session_metadata_cli.cmd_session_lock(argparse.Namespace(
        action="write", kind="bridge", session="posix-sid", worktree=rec.worktree_id, pid=os.getpid(), json=False,
    )) == 0
    assert (state_dir / "posix-sid" / "bridge.lock").exists()
    (state_dir / "posix-sid" / "bridge.lock").unlink()
    monkeypatch.undo()
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)
    monkeypatch.setattr("platform.system", lambda: "Windows")

    # 3. publish_worktree_bridge_lock preserves ok=True when write_lock succeeds and only final 'published' update fails!
    orig_record = dead_pane_args.record_worktree_bridge_owner_revision
    calls: list[str] = []

    def _fail_published(wt: str, sid: str, pid: int, *, state: str = "published", writer_pid: int | None = None) -> None:
        calls.append(state)
        if state == "published":
            raise dead_pane_args.RetirementMarkerError("late io")
        orig_record(wt, sid, pid, state=state, writer_pid=writer_pid)

    monkeypatch.setattr("agent_worktrees.dead_pane_guards.record_worktree_bridge_owner_revision", _fail_published)
    ok_pub = dead_pane_args.publish_worktree_bridge_lock(
        state_dir / "pub-sid" / "bridge.lock", worktree_id=rec.worktree_id, session_id="pub-sid",
        pid=os.getpid(), extra={"kind": "bridge", "session_id": "pub-sid", "worktree_id": rec.worktree_id},
    )
    assert ok_pub is True and calls == ["publishing", "published"]
    (state_dir / "pub-sid" / "bridge.lock").unlink()
    monkeypatch.setattr("agent_worktrees.dead_pane_guards.record_worktree_bridge_owner_revision", orig_record)

    # 4. session-lock reserve blocks BOTH dead-pane recovery AND real fast_launch_guard; release clears it!
    assert session_metadata_cli.cmd_session_lock(argparse.Namespace(
        action="reserve", kind="bridge", session="res-sid", worktree=rec.worktree_id, pid=os.getpid(), json=False,
    )) == 0
    assert dead_pane_args.check_worktree_bridge_claims(rec.worktree_id) == "active-bridge-owner"
    with pytest.raises(fast_launch_guard.FastLaunchRefusal) as exc_info:
        fast_launch_guard.check_fast_cold_admission(rec, native_resume_session=HEAD_UUID, require_cold_stop=False)
    assert exc_info.value.code == "live-session-holder"
    assert session_metadata_cli.cmd_session_lock(argparse.Namespace(
        action="release", kind="bridge", session="res-sid", worktree=rec.worktree_id, pid=os.getpid(), json=False,
    )) == 0
    assert dead_pane_args.check_worktree_bridge_claims(rec.worktree_id) is None

    # 5. Previously unreadable preflight PID whose CWD becomes readable inside checkout IS caught at admission!
    monkeypatch.setattr(procs, "_win_kernel32", lambda: object())
    monkeypatch.setattr(dpr, "_pane_pid_running", lambda _pid: True)
    table = {os.getpid(): {"ppid": 1, "name": "python.exe", "start_time": "1"}, 3001: {"ppid": 1, "name": "pwsh.exe", "start_time": "2"}}
    cwds = {3001: ""}
    monkeypatch.setattr(locks, "windows_process_table", lambda: dict(table))
    monkeypatch.setattr(procs, "_win_read_cwd", lambda _k32, pid: (cwds.get(pid, ""), "pwsh.exe"))
    monkeypatch.setattr(windows_process_census, "command_line", lambda _pid: "pwsh.exe")
    census, cerr = dead_pane_args.capture_checkout_census(rec.worktree_path, worktree_id=rec.worktree_id)
    assert cerr is None and census is not None and 3001 not in census.readable_pids
    cwds[3001] = rec.worktree_path
    assert dead_pane_args.check_checkout_occupancy_at_admission(
        rec.worktree_path, worktree_id=rec.worktree_id, preflight_census=census, deadline=time.monotonic() + 2.0,
    ) == "active-checkout-process"

    # 6. Expired deadline refuses verify_dead_pane_pids & evaluate_worktree_for_restore without rounding up!
    assert dpr.verify_dead_pane_pids("wt-x", dpr.classify_observation(_dead_obs()), deadline=time.monotonic() - 0.1) == "pane-pid-unverified"
    snap = restore.LiveMuxSnapshot(
        worktree_id=rec.worktree_id, project="demo", worktree_path=rec.worktree_path,
        mux_session=f"wt-{rec.worktree_id}", session_incarnation="$1:100",
        head_session_id=HEAD_UUID, head_revision=3, creation_nonce="0123456789abcdef", observed_at=100.0,
    )
    exp = restore.evaluate_worktree_for_restore(
        rec, yaml_path=yaml_path, snapshot=snap, observe_mux=lambda _s: pytest.fail("must not probe after deadline"),
        check_liveness=lambda _s: "dead", has_conversation=lambda _s: True, deadline=time.monotonic() - 0.1,
    )
    assert exp["eligible"] is False and exp["reason"] == "mux_observation_unverified"

    # 7. Absent-mux fenced restore runs full bridge scan (catches legacy bridge.lock in existing unregistered dir)!
    legacy_dir = state_dir / "legacy-unreg"
    legacy_dir.mkdir()
    locks.write_lock(legacy_dir / "bridge.lock", pid=os.getpid(), extra={"worktree_id": rec.worktree_id})
    abs_blocked = restore.evaluate_worktree_for_restore(
        rec, yaml_path=yaml_path, snapshot=snap, observe_mux=lambda _s: Observation("absent"),
        check_liveness=lambda _s: "dead", has_conversation=lambda _s: True, fast_fenced=True,
    )
    assert abs_blocked["eligible"] is False and abs_blocked["reason"] == "active_bridge_owner_present"
    (legacy_dir / "bridge.lock").unlink()

    # 8. Reconcile retire-dispatched / retire-uncertain when target is conclusively absent; keep launch-dispatched non-replayable!
    repo = SimpleNamespace(worktree_root=str(tmp_path / "worktrees"), anchor=str(tmp_path / "anchor"), name="demo")
    fake_cfg = SimpleNamespace(repos={"demo": repo}, default_repo=repo, copilot_profiles=[], profile_assignment=None)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_k: yaml_path.parent)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: fake_cfg)
    monkeypatch.setattr(tracking, "_repo_for_record", lambda *_a, **_k: repo)
    rstore = restore.RestoreReceiptStore(tmp_path / "receipts-r11")
    rstore.reserve_uncertain(rec.worktree_id, HEAD_UUID, 140, detail="retire-uncertain")
    reconciled = restore.restore_worktree_mux(
        rec.worktree_id, resume_epoch=140, snapshot=snap, receipts=rstore,
        observe_mux=lambda _s: Observation("absent"), check_liveness=lambda _s: "dead",
        has_conversation=lambda _s: True, find_bound_copilots=lambda _w, _p: [],
        find_bridge_worktrees=lambda: set(),
        launcher=lambda *_a: {"ok": True, "created": True, "session": f"wt-{rec.worktree_id}"},
        confirm_native_start=lambda *_a: (True, "confirmed"),
    )
    assert reconciled["ok"] is True and reconciled["restored"] is True
    # launch-dispatched remains strictly non-replayable!
    rstore.reserve_uncertain(rec.worktree_id, HEAD_UUID, 141, detail="launch-dispatched")
    non_replay = restore.restore_worktree_mux(
        rec.worktree_id, resume_epoch=141, snapshot=snap, receipts=rstore,
        observe_mux=lambda _s: Observation("absent"), check_liveness=lambda _s: "dead",
        has_conversation=lambda _s: True, find_bound_copilots=lambda _w, _p: [],
        find_bridge_worktrees=lambda: set(),
        launcher=lambda *_a: pytest.fail("launch-dispatched must never replay"),
    )
    assert non_replay["ok"] is False and non_replay["reason"] == "already_attempted"







