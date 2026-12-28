"""Focused tests for identity-pinned CLI/mux session retirement (``agent_worktrees.session_end``)."""

from __future__ import annotations

from contextlib import nullcontext
import json
from pathlib import Path
import time
from typing import Any
from unittest.mock import Mock

import pytest

from agent_worktrees import (
    activity,
    config as cfg,
    locks,
    managed_mux_registry,
    psmux_restore_store,
    reclaim,
    session_end,
    sessions,
    tracking,
)
from agent_worktrees.mux_list_result import MuxObservationUnavailable

pytestmark = pytest.mark.contract("agent_worktrees.session_end")


def _seed_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    worktree_id: str = "wt-alpha",
    session_id: str = "sess-alpha",
    kind: tracking.WorktreeKind = "session",
    last_session_id: str | None = None,
    pending_handoff: bool = False,
) -> Path:
    track_dir = tmp_path / "tracking"
    track_dir.mkdir(parents=True, exist_ok=True)
    wt_dir = tmp_path / "checkouts" / worktree_id
    wt_dir.mkdir(parents=True, exist_ok=True)
    state_dir = tmp_path / "session-state"
    (state_dir / session_id).mkdir(parents=True, exist_ok=True)

    head = last_session_id or session_id
    rec = tracking.WorktreeRecord(
        worktree_id=worktree_id,
        branch=f"worktree/{worktree_id}",
        worktree_path=str(wt_dir),
        repo="example",
        machine="local",
        platform="windows",
        started_at="2026-12-27T00:00:00",
        last_resumed_at="2026-12-27T00:00:00",
        resume_count=0,
        title=None,
        completed_at=None,
        status="active",
        kind=kind,
        head_session=head,
        sessions=[
            tracking.SessionEntry(
                session_id=head,
                started_at="2026-12-27T00:00:00",
                state="active",
            ),
        ],
    )
    if pending_handoff:
        rec.handoffs.append(
            tracking.SessionHandoff(
                ordinal=1,
                token="tok-1",
                predecessor=session_id,
                state="pending",
                opened_at="2026-12-27T00:01:00",
            )
        )
    yaml_path = track_dir / f"{worktree_id}.yaml"
    tracking.save_record(rec, yaml_path)
    # Seed a confirmed quiescent transcript boundary by default for live-pane tests.
    (state_dir / session_id / "events.jsonl").write_text(
        json.dumps({"type": "session.start"}) + "\n" + json.dumps({"type": "session.idle"}) + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(cfg, "tracking_dir", lambda: track_dir)
    monkeypatch.setattr(cfg, "active_project", lambda: "example")
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)
    monkeypatch.setattr(session_end, "_finalize_lock_for_record", lambda _rec: nullcontext())
    monkeypatch.setattr(managed_mux_registry, "live_mapping_for_session", lambda _n: None)
    monkeypatch.setattr(tracking, "stamp_mux_live", lambda *_a, **_kw: None)
    monkeypatch.setattr(activity, "log_event", lambda *_a, **_kw: None)
    return state_dir


def _wire_live_mux(
    monkeypatch: pytest.MonkeyPatch,
    *,
    worktree_id: str = "wt-alpha",
    session_id: str = "sess-alpha",
    clients: int | None = 0,
    pane_count: int = 1,
    copilot_pid: int = 4242,
    copilot_start: str = "birth-4242",
    binding_present: bool = True,
) -> dict[str, Any]:
    mux_name = sessions.mux_session_name(worktree_id)
    state: dict[str, Any] = {
        "exists": True,
        "clients": clients,
        "alive": True,
        "sent_keys": [],
        "killed_panes": [],
        "stop_intents": [],
    }

    def mux_status(wids: list[str], *, strict: bool = False) -> dict[str, sessions.MuxInfo]:
        return {
            w: sessions.MuxInfo(exists=state["exists"], clients=state["clients"], observed=True)
            for w in wids
        }

    def binding_for(sid: str, **_kw: Any) -> dict[str, Any] | None:
        if not binding_present or sid != session_id or not state["exists"]:
            return None
        return {
            "worktree_id": worktree_id,
            "session_name": mux_name,
            "pane_id": "%1",
            "pane_pid": 3000,
            "copilot_pid": copilot_pid,
            "copilot_start_time": copilot_start,
            "session_incarnation": "$1:1700000000",
        }

    def list_panes(name: str, _mux_bin: str) -> list[dict[str, Any]]:
        if name != mux_name or not state["exists"]:
            return []
        panes = [{
            "session_name": mux_name,
            "window_pane": "0.0",
            "pane_id": "%1",
            "pane_pid": 3000,
            "session_incarnation": "$1:1700000000",
            "server_version": "3.4.0",
        }]
        for idx in range(1, pane_count):
            panes.append({
                "session_name": mux_name,
                "window_pane": f"{idx}.0",
                "pane_id": f"%{idx + 1}",
                "pane_pid": 3000 + idx,
                "session_incarnation": "$1:1700000000",
                "server_version": "3.4.0",
            })
        return panes

    monkeypatch.setattr(sessions, "mux_status_many", mux_status)
    monkeypatch.setattr(sessions, "mux_binding_for_session", binding_for)
    monkeypatch.setattr(session_end, "_list_session_panes", list_panes)
    monkeypatch.setattr(session_end, "query_psmux_client_version", lambda _bin: "psmux 3.4.0")
    monkeypatch.setattr(
        locks,
        "process_start_time",
        lambda pid: copilot_start if (pid == copilot_pid and state["alive"]) else None,
    )
    monkeypatch.setattr(
        locks,
        "pid_alive",
        lambda pid: bool(pid == copilot_pid and state["alive"]),
    )
    monkeypatch.setattr(
        psmux_restore_store,
        "record_explicit_stop",
        lambda wid, **kw: state["stop_intents"].append((wid, kw)),
    )
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    return state


def test_graceful_end_targets_pinned_pane_records_stop_intent_and_cleans_exact_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = _seed_record(tmp_path, monkeypatch)
    lock_file = state_dir / "sess-alpha" / "inuse.4242.lock"
    lock_file.write_text("4242", encoding="utf-8")
    state = _wire_live_mux(monkeypatch)

    def fake_send(target: str, _mux_bin: str, keys: str) -> bool:
        state["sent_keys"].append((target, keys))
        if len(state["sent_keys"]) == 2:
            state["exists"] = False
            state["alive"] = False
        return True

    monkeypatch.setattr(session_end, "_mux_send_keys_pinned", fake_send)
    monkeypatch.setattr(
        session_end,
        "_mux_kill_pane_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("graceful must not kill-pane")),
    )

    result = session_end.end_exact_cli_session("wt-alpha", "sess-alpha")
    assert result["ok"] is True
    assert result["ended"] is True
    assert result["method"] == "graceful"
    assert result["pane_id"] == "%1"
    assert len(state["sent_keys"]) == 2
    assert all((target.endswith(":.%1") or target == "%1") and keys == "C-c" for target, keys in state["sent_keys"])
    assert len(state["stop_intents"]) == 1
    assert state["stop_intents"][0][0] == "wt-alpha"
    assert state["stop_intents"][0][1]["project"] == "example"
    assert state["stop_intents"][0][1]["head_session_id"] == "sess-alpha"
    assert state["stop_intents"][0][1]["strict"] is True
    assert isinstance(state["stop_intents"][0][1]["attempt_token"], str)
    assert not lock_file.exists()


def test_graceful_timeout_does_not_silently_hard_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    state = _wire_live_mux(monkeypatch)
    monkeypatch.setattr(
        session_end, "_mux_send_keys_pinned", lambda t, _m, k: state["sent_keys"].append((t, k)) or True,
    )
    monkeypatch.setattr(
        session_end,
        "_mux_kill_pane_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("non-force must not hard-kill on timeout")),
    )
    clock = [100.0]

    def fake_mono() -> float:
        clock[0] += 2.0
        return clock[0]

    monkeypatch.setattr(time, "monotonic", fake_mono)
    result = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", settle_timeout=1.0)
    assert result["ok"] is False
    assert result["code"] == "native_end_unconfirmed"
    assert len(state["sent_keys"]) == 3


def test_force_hard_kills_pinned_sole_pane_after_eligibility_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    state = _wire_live_mux(monkeypatch)

    def fake_kill(target: str, _mux_bin: str) -> bool:
        state["killed_panes"].append(target)
        state["exists"] = False
        state["alive"] = False
        return True

    monkeypatch.setattr(session_end, "_mux_kill_pane_pinned", fake_kill)
    result = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert result["ok"] is True
    assert result["method"] == "hard"
    assert len(state["killed_panes"]) == 1
    assert state["killed_panes"][0].endswith(":.%1") or state["killed_panes"][0] == "%1"


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize(
    ("scenario", "expected_code"),
    [
        ("attached", "native_end_attached"),
        ("unknown_clients", "native_end_attached"),
        ("mismatch_binding", "expected_native_mismatch"),
        ("successor_head", "expected_native_mismatch"),
        ("system_kind", "native_end_custody_held"),
        ("bridge_kind", "native_end_owner_unsupported"),
        ("pending_handoff", "native_end_custody_held"),
        ("shared_mux", "native_end_shared_mux"),
        ("busy_subagent", "native_end_busy"),
        ("busy_turn", "native_end_busy"),
    ],
)
def test_force_never_bypasses_identity_custody_attachment_or_busyness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    force: bool,
    scenario: str,
    expected_code: str,
) -> None:
    state_dir = _seed_record(
        tmp_path,
        monkeypatch,
        kind="system" if scenario == "system_kind" else ("bridge" if scenario == "bridge_kind" else "session"),
        last_session_id="sess-successor" if scenario == "successor_head" else "sess-alpha",
        pending_handoff=(scenario == "pending_handoff"),
    )
    if scenario == "busy_subagent":
        (state_dir / "sess-alpha" / "events.jsonl").write_text(
            json.dumps({"type": "session.start"}) + "\n"
            + json.dumps({"type": "subagent.started", "agentId": "sub-1"}) + "\n",
            encoding="utf-8",
        )
    elif scenario == "busy_turn":
        (state_dir / "sess-alpha" / "events.jsonl").write_text(
            json.dumps({"type": "session.start"}) + "\n"
            + json.dumps({"type": "user.message", "data": {"content": "working"}}) + "\n",
            encoding="utf-8",
        )
    state = _wire_live_mux(
        monkeypatch,
        clients=1 if scenario == "attached" else (None if scenario == "unknown_clients" else 0),
        pane_count=2 if scenario == "shared_mux" else 1,
        binding_present=(scenario != "mismatch_binding"),
    )
    monkeypatch.setattr(
        session_end,
        "_mux_send_keys_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("refused target must not receive keys")),
    )
    monkeypatch.setattr(
        session_end,
        "_mux_kill_pane_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("refused target must not be killed")),
    )

    result = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=force)
    assert result["ok"] is False
    assert result["code"] == expected_code
    assert state["stop_intents"] == []


def test_mid_grace_attachment_aborts_before_second_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    state = _wire_live_mux(monkeypatch)

    def send_then_attach(target: str, _mux_bin: str, keys: str) -> bool:
        state["sent_keys"].append((target, keys))
        state["clients"] = 1  # Human attached after first Ctrl-C
        return True

    monkeypatch.setattr(session_end, "_mux_send_keys_pinned", send_then_attach)
    result = session_end.end_exact_cli_session("wt-alpha", "sess-alpha")
    assert result["ok"] is False
    assert result["code"] == "native_end_attached"
    assert len(state["sent_keys"]) == 1


def test_dry_run_previews_live_and_already_gone_without_mutating_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    state = _wire_live_mux(monkeypatch)
    monkeypatch.setattr(
        session_end,
        "_mux_send_keys_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("dry-run must not send keys")),
    )
    monkeypatch.setattr(
        session_end,
        "_mux_kill_pane_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("dry-run must not kill pane")),
    )

    live_preview = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", dry_run=True)
    assert live_preview["ok"] is True
    assert live_preview["dry_run"] is True
    assert live_preview["would_end"] is True
    assert live_preview["already_gone"] is False
    assert live_preview["method"] == "graceful"
    assert state["stop_intents"] == []

    # Already-gone mux + no bare bound Copilot -> no-op preview (would_end=False), no stop marker.
    state["exists"] = False
    monkeypatch.setattr(reclaim, "resolve_bound_copilots", lambda **_kw: [])
    gone_preview = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", dry_run=True)
    assert gone_preview["ok"] is True
    assert gone_preview["dry_run"] is True
    assert gone_preview["would_end"] is False
    assert gone_preview["already_gone"] is True
    assert gone_preview["method"] == "already_gone"
    assert state["stop_intents"] == []

    # Already-gone mux with a live bare Copilot refuses as unsupported.
    monkeypatch.setattr(
        reclaim,
        "resolve_bound_copilots",
        lambda **_kw: [{"pid": 9999, "homing": "bare"}],
    )
    bare_refused = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", dry_run=True)
    assert bare_refused["ok"] is False
    assert bare_refused["code"] == "native_end_owner_unsupported"

    # Unavailable mux observation refuses cleanly.
    monkeypatch.setattr(
        sessions,
        "mux_status_many",
        Mock(side_effect=MuxObservationUnavailable("psmux unreachable")),
    )
    unavail = session_end.end_exact_cli_session("wt-alpha", "sess-alpha")
    assert unavail["ok"] is False
    assert unavail["code"] == "native_end_owner_unavailable"


def test_transcript_stream_preserves_subagent_beyond_256k_and_ignores_nested_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = _seed_record(tmp_path, monkeypatch)
    _wire_live_mux(monkeypatch)
    events_path = state_dir / "sess-alpha" / "events.jsonl"
    padding = json.dumps({"type": "assistant.message", "data": {"content": "x" * 2048}})
    # Sub-agent started >300 KiB before EOF, followed by parent idle + nested sub-agent shutdown.
    lines = [
        json.dumps({"type": "session.start"}),
        json.dumps({"type": "subagent.started", "agentId": "long-sub-1"}),
        *(padding for _ in range(160)),
        json.dumps({"type": "assistant.turn_end"}),
        json.dumps({"type": "session.shutdown", "agentId": "other-sub-2"}),
        json.dumps({"type": "assistant.idle", "agentId": "other-sub-2"}),
    ]
    events_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Active sub-agent started before 256 KiB tail still refuses even with force=True.
    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert res["ok"] is False
    assert res["code"] == "native_end_busy"

    # Nested sub-agent shutdown/idle never clears parent busy turn or parent ask_user input.
    nested_lines = [
        json.dumps({"type": "session.start"}),
        json.dumps({"type": "user.message", "data": {"content": "parent working"}}),
        json.dumps({
            "type": "tool.execution_start",
            "data": {"toolCallId": "ask-1", "toolName": "ask_user"},
        }),
        json.dumps({"type": "session.shutdown", "agentId": "child-sub"}),
        json.dumps({"type": "assistant.idle", "agentId": "child-sub"}),
    ]
    events_path.write_text("\n".join(nested_lines) + "\n", encoding="utf-8")
    assert session_end.transcript_busy_reason("sess-alpha") == "unanswered permission or user input in transcript"


def test_revalidates_live_target_after_record_explicit_stop_before_signaling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    monkeypatch.setattr(psmux_restore_store, "receipt_dir", lambda: tmp_path / "psmux-restore")
    psmux_restore_store.save_last_live({
        "worktree_id": "wt-alpha",
        "project": "example",
        "head_session_id": "sess-alpha",
    })
    # Capture the REAL record_explicit_stop BEFORE _wire_live_mux replaces it.
    real_record_stop = psmux_restore_store.record_explicit_stop
    state = _wire_live_mux(monkeypatch)
    stop_path = psmux_restore_store._stop_marker_path("example", "wt-alpha")
    observed_written = [False]

    def attach_during_stop_persist(wid: str, **kw: Any) -> None:
        real_record_stop(wid, **kw)
        # Prove the real Stop marker was persisted and last_live was cleared before refusal.
        assert stop_path.exists()
        assert psmux_restore_store.load_last_live("wt-alpha", project="example") is None
        observed_written[0] = True
        state["clients"] = 1

    monkeypatch.setattr(psmux_restore_store, "record_explicit_stop", attach_during_stop_persist)
    monkeypatch.setattr(
        session_end,
        "_mux_send_keys_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("must not send keys after attach during stop persist")),
    )
    monkeypatch.setattr(
        session_end,
        "_mux_kill_pane_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("must not kill pane after attach during stop persist")),
    )

    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert res["ok"] is False
    assert res["code"] == "native_end_attached"
    assert observed_written[0] is True
    # Refused pre-signal retirement rolled back the Stop marker and restored last-live snapshot.
    assert not stop_path.exists()
    restored_live = psmux_restore_store.load_last_live("wt-alpha", project="example")
    assert restored_live is not None and restored_live["head_session_id"] == "sess-alpha"


def test_post_persistence_busy_event_refuses_and_rolls_back_stop_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = _seed_record(tmp_path, monkeypatch)
    monkeypatch.setattr(psmux_restore_store, "receipt_dir", lambda: tmp_path / "psmux-restore")
    events_path = state_dir / "sess-alpha" / "events.jsonl"
    events_path.write_text(
        json.dumps({"type": "session.start"}) + "\n" + json.dumps({"type": "session.idle"}) + "\n",
        encoding="utf-8",
    )
    psmux_restore_store.save_last_live({
        "worktree_id": "wt-alpha",
        "project": "example",
        "head_session_id": "sess-alpha",
    })
    real_record_stop = psmux_restore_store.record_explicit_stop
    _wire_live_mux(monkeypatch)
    stop_path = psmux_restore_store._stop_marker_path("example", "wt-alpha")

    def start_work_during_persist(wid: str, **kw: Any) -> None:
        real_record_stop(wid, **kw)
        assert stop_path.exists()
        with events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "subagent.started", "agentId": "late-sub"}) + "\n")

    monkeypatch.setattr(psmux_restore_store, "record_explicit_stop", start_work_during_persist)
    monkeypatch.setattr(
        session_end,
        "_mux_kill_pane_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("must not kill pane after work started")),
    )

    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert res["ok"] is False
    assert res["code"] == "native_end_busy"
    assert not stop_path.exists()
    assert psmux_restore_store.load_last_live("wt-alpha", project="example") is not None


def test_unreadable_birth_token_falls_back_to_conservative_pid_liveness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    state = _wire_live_mux(monkeypatch)

    def kill_mux_but_pid_birth_unreadable(_target: str, _mux_bin: str) -> bool:
        state["exists"] = False
        # Birth query fails (returns None), while OS reports PID 4242 still alive!
        monkeypatch.setattr(locks, "process_start_time", lambda _pid: None)
        monkeypatch.setattr(locks, "pid_alive", lambda pid: pid == 4242)
        return True

    monkeypatch.setattr(session_end, "_mux_kill_pane_pinned", kill_mux_but_pid_birth_unreadable)
    clock = [100.0]

    def adv() -> float:
        clock[0] += 1.0
        return clock[0]

    monkeypatch.setattr(time, "monotonic", adv)
    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert res["ok"] is False
    assert res["code"] == "native_end_unconfirmed"


def test_lock_resolution_failure_refuses_before_stop_write_or_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    state = _wire_live_mux(monkeypatch)
    monkeypatch.setattr(session_end, "_finalize_lock_for_record", lambda _rec: None)
    monkeypatch.setattr(
        session_end,
        "_mux_kill_pane_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("must not signal without lifecycle lock")),
    )
    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert res["ok"] is False
    assert res["code"] == "native_end_owner_unavailable"
    assert state["stop_intents"] == []


def test_mux_disappearance_before_pin_still_verifies_process_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    _wire_live_mux(monkeypatch)
    calls = [0]

    def disappearing_mux(wids: list[str], *, strict: bool = False) -> dict[str, sessions.MuxInfo]:
        calls[0] += 1
        exists = calls[0] == 1
        return {w: sessions.MuxInfo(exists=exists, clients=0, observed=True) for w in wids}

    monkeypatch.setattr(sessions, "mux_status_many", disappearing_mux)
    seen_census_kwargs: list[dict[str, Any]] = []

    def capture_census(**kw: Any) -> list[dict[str, Any]]:
        seen_census_kwargs.append(dict(kw))
        return [{"pid": 4242, "homing": "bare"}]

    monkeypatch.setattr(reclaim, "resolve_bound_copilots", capture_census)
    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha")
    assert res["ok"] is False
    assert res["code"] == "native_end_owner_unsupported"
    assert seen_census_kwargs and seen_census_kwargs[0]["worktree_path"] is None


def test_permission_clears_on_root_idle_but_persists_across_turn_end_and_nested_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = _seed_record(tmp_path, monkeypatch)
    events_path = state_dir / "sess-alpha" / "events.jsonl"

    # Permission followed by turn_end or nested sub-agent idle remains busy.
    events_path.write_text(
        "\n".join([
            json.dumps({"type": "session.start"}),
            json.dumps({"type": "permission.requested", "data": {"requestId": "perm-1"}}),
            json.dumps({"type": "assistant.turn_end"}),
            json.dumps({"type": "session.idle", "agentId": "sub-1"}),
        ]) + "\n",
        encoding="utf-8",
    )
    assert session_end.transcript_busy_reason("sess-alpha") == "unanswered permission or user input in transcript"

    # Root session.idle clears the permission obligation.
    with events_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"type": "session.idle"}) + "\n")
    assert session_end.transcript_busy_reason("sess-alpha") is None


def test_graceful_end_waits_for_settling_original_pane_after_native_exit_without_extra_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    state = _wire_live_mux(monkeypatch)
    mux_checks = [0]

    def settling_mux(wids: list[str], *, strict: bool = False) -> dict[str, sessions.MuxInfo]:
        mux_checks[0] += 1
        # After Ctrl-C #1 kills native Copilot, the original pane lingers for 2 checks then closes.
        if not state["alive"] and mux_checks[0] >= 5:
            state["exists"] = False
        return {w: sessions.MuxInfo(exists=state["exists"], clients=0, observed=True) for w in wids}

    monkeypatch.setattr(sessions, "mux_status_many", settling_mux)

    def first_ctrl_c_exits_native(target: str, _mux_bin: str, keys: str) -> bool:
        state["sent_keys"].append((target, keys))
        state["alive"] = False  # Copilot exits immediately; pane wrapper settles slightly later.
        return True

    monkeypatch.setattr(session_end, "_mux_send_keys_pinned", first_ctrl_c_exits_native)
    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", settle_timeout=2.0)
    assert res["ok"] is True
    assert res["method"] == "graceful"
    assert len(state["sent_keys"]) == 1


def test_lazy_cli_dispatch_invokes_end_session_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: Any,
) -> None:
    from agent_worktrees import __main__ as wt_main

    _seed_record(tmp_path, monkeypatch)
    _wire_live_mux(monkeypatch)
    rc = wt_main.main(["end-session", "wt-alpha", "--session-id", "sess-alpha", "--dry-run", "--json"])
    assert rc == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert payload["would_end"] is True
    assert payload["session_id"] == "sess-alpha"


def test_split_write_jsonl_does_not_advance_offset_and_catches_completed_subagent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees.session_end_helpers import TranscriptFold

    state_dir = _seed_record(tmp_path, monkeypatch)
    events_path = state_dir / "sess-alpha" / "events.jsonl"
    events_path.write_text(
        json.dumps({"type": "session.start"}) + "\n" + json.dumps({"type": "session.idle"}) + "\n",
        encoding="utf-8",
    )
    fold = TranscriptFold(events_path)
    assert fold.refresh() is None

    # Write first half of a subagent.started JSON record without trailing newline.
    full_record = json.dumps({"type": "subagent.started", "agentId": "split-sub"}) + "\n"
    half = len(full_record) // 2
    with events_path.open("ab") as handle:
        handle.write(full_record[:half].encode("utf-8"))
    assert fold.refresh() == "incomplete trailing transcript record"

    # Complete the record: the fold resumes from line_start and sees the subagent.started event!
    with events_path.open("ab") as handle:
        handle.write(full_record[half:].encode("utf-8"))
    assert fold.refresh() == "active background sub-agent in transcript"


def test_already_gone_real_end_persists_stop_intent_for_current_head_with_last_live_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    monkeypatch.setattr(psmux_restore_store, "receipt_dir", lambda: tmp_path / "psmux-restore")
    psmux_restore_store.save_last_live({
        "worktree_id": "wt-alpha",
        "project": "example",
        "head_session_id": "sess-alpha",
    })
    real_record_stop = psmux_restore_store.record_explicit_stop
    state = _wire_live_mux(monkeypatch)
    monkeypatch.setattr(psmux_restore_store, "record_explicit_stop", real_record_stop)
    state["exists"] = False
    monkeypatch.setattr(reclaim, "resolve_bound_copilots", lambda **_kw: [])
    stop_path = psmux_restore_store._stop_marker_path("example", "wt-alpha")

    # Dry-run stays strictly read-only.
    dry = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", dry_run=True)
    assert dry["ok"] is True and dry["already_gone"] is True
    assert not stop_path.exists()
    assert psmux_restore_store.load_last_live("wt-alpha", project="example") is not None

    # Real end persists generation-scoped Stop intent and clears last_live so restore stays disabled.
    real = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", dry_run=False)
    assert real["ok"] is True and real["already_gone"] is True
    assert stop_path.exists()
    assert psmux_restore_store.load_last_live("wt-alpha", project="example") is None


@pytest.mark.parametrize("inject_on_signal", [1, 2])
def test_mid_grace_busy_event_before_second_or_third_signal_aborts_without_extra_ctrl_c(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inject_on_signal: int,
) -> None:
    state_dir = _seed_record(tmp_path, monkeypatch)
    events_path = state_dir / "sess-alpha" / "events.jsonl"
    events_path.write_text(
        json.dumps({"type": "session.start"}) + "\n" + json.dumps({"type": "session.idle"}) + "\n",
        encoding="utf-8",
    )
    state = _wire_live_mux(monkeypatch)
    clock = [100.0]

    def adv() -> float:
        clock[0] += 2.0
        return clock[0]

    monkeypatch.setattr(time, "monotonic", adv)

    def send_and_inject(target: str, _mux_bin: str, keys: str) -> bool:
        state["sent_keys"].append((target, keys))
        if len(state["sent_keys"]) == inject_on_signal:
            with events_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"type": "subagent.started", "agentId": "mid-sub"}) + "\n")
        return True

    monkeypatch.setattr(session_end, "_mux_send_keys_pinned", send_and_inject)
    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", settle_timeout=1.0)
    assert res["ok"] is False
    assert res["code"] == "native_end_busy"
    assert len(state["sent_keys"]) == inject_on_signal


def test_stale_finalize_lock_warning_goes_to_stderr_in_json_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: Any,
) -> None:
    from agent_worktrees import __main__ as wt_main, finalize

    _seed_record(tmp_path, monkeypatch)
    state = _wire_live_mux(monkeypatch)
    lock_path = tmp_path / ".finalize.lock"
    # Write a stale lock owned by an unreachable dead PID with an old timestamp so FinalizeLock warns on break.
    lock_path.write_text(
        json.dumps({"pid": 999999, "created_at": 1.0, "hostname": "stale-box"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        session_end,
        "_finalize_lock_for_record",
        lambda _rec: finalize.FinalizeLock(lock_path, timeout=5, stale_after=1),
    )

    def fake_kill(_target: str, _mux_bin: str) -> bool:
        state["exists"] = False
        state["alive"] = False
        return True

    monkeypatch.setattr(session_end, "_mux_kill_pane_pinned", fake_kill)
    rc = wt_main.main(["end-session", "wt-alpha", "--session-id", "sess-alpha", "--force", "--json"])
    assert rc == 0
    captured = capfd.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["method"] == "hard"


def test_transcript_read_oserror_fails_closed_instead_of_allowing_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees.session_end_helpers import TranscriptFold

    state_dir = _seed_record(tmp_path, monkeypatch)
    events_path = state_dir / "sess-alpha" / "events.jsonl"
    events_path.write_text(
        json.dumps({"type": "session.start"}) + "\n"
        + json.dumps({"type": "subagent.started", "agentId": "sub-io"}) + "\n",
        encoding="utf-8",
    )
    fold = TranscriptFold(events_path)
    assert fold.refresh() == "active background sub-agent in transcript"
    # Subsequent OSError on open must fail closed rather than discarding busyness.
    with monkeypatch.context() as mp:
        mp.setattr(Path, "open", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("locked")))
        assert fold.refresh() == "transcript unreadable"
    # Unlinking a previously observed transcript file also fails closed.
    events_path.unlink()
    assert fold.refresh() == "transcript unreadable"


def test_handoff_opened_during_stop_persistence_refuses_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    monkeypatch.setattr(psmux_restore_store, "receipt_dir", lambda: tmp_path / "psmux-restore")
    psmux_restore_store.save_last_live({
        "worktree_id": "wt-alpha",
        "project": "example",
        "head_session_id": "sess-alpha",
    })
    real_record_stop = psmux_restore_store.record_explicit_stop
    _wire_live_mux(monkeypatch)
    stop_path = psmux_restore_store._stop_marker_path("example", "wt-alpha")
    yaml_path = cfg.tracking_dir() / "wt-alpha.yaml"

    def open_handoff_during_persist(wid: str, **kw: Any) -> None:
        real_record_stop(wid, **kw)
        assert stop_path.exists()
        rec = tracking.load_record(yaml_path)
        rec.handoffs.append(
            tracking.SessionHandoff(
                ordinal=1,
                token="tok-late",
                predecessor="sess-alpha",
                state="pending",
                opened_at="2026-12-28T02:45:00",
            )
        )
        tracking.save_record(rec, yaml_path)

    monkeypatch.setattr(psmux_restore_store, "record_explicit_stop", open_handoff_during_persist)
    monkeypatch.setattr(
        session_end,
        "_mux_kill_pane_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("must not kill pane after handoff opened")),
    )
    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert res["ok"] is False
    assert res["code"] == "native_end_custody_held"
    assert not stop_path.exists()
    assert psmux_restore_store.load_last_live("wt-alpha", project="example") is not None


def test_record_lock_requires_sidecar_and_refuses_on_cross_process_contention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    _wire_live_mux(monkeypatch)
    seen_require_sidecar: list[bool] = []

    class _ContendedLock:
        def __init__(self, _path: Path, *, require_sidecar: bool = False, **_kw: Any) -> None:
            seen_require_sidecar.append(require_sidecar)

        def __enter__(self) -> _ContendedLock:
            raise TimeoutError("sidecar held by concurrent writer")

        def __exit__(self, *_a: object) -> None:
            return None

    monkeypatch.setattr(tracking, "_RecordLock", _ContendedLock)
    monkeypatch.setattr(
        session_end,
        "_mux_kill_pane_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("must not signal under sidecar contention")),
    )
    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert res["ok"] is False
    assert res["code"] == "native_end_owner_unavailable"
    assert seen_require_sidecar == [True]


def test_pane_replacement_during_post_persist_custody_reload_refuses_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    monkeypatch.setattr(psmux_restore_store, "receipt_dir", lambda: tmp_path / "psmux-restore")
    psmux_restore_store.save_last_live({
        "worktree_id": "wt-alpha",
        "project": "example",
        "head_session_id": "sess-alpha",
    })
    real_record_stop = psmux_restore_store.record_explicit_stop
    _wire_live_mux(monkeypatch)
    monkeypatch.setattr(psmux_restore_store, "record_explicit_stop", real_record_stop)
    stop_path = psmux_restore_store._stop_marker_path("example", "wt-alpha")

    replaced = [False]
    lock_entries = [0]
    real_lock_cls = tracking._RecordLock

    class _ReplacingLock:
        def __init__(self, path: Path, **kw: Any) -> None:
            self._inner = real_lock_cls(path, **kw)
            self._path = path

        def __enter__(self) -> Any:
            entered = self._inner.__enter__()
            if self._path.name == "wt-alpha.yaml":
                lock_entries[0] += 1
                # On the post-persistence custody reload (2nd lock on wt-alpha.yaml),
                # simulate a replacement pane taking over index 0.0 during the lock wait!
                if lock_entries[0] == 2:
                    replaced[0] = True
            return entered

        def __exit__(self, *args: object) -> Any:
            return self._inner.__exit__(*args)

    monkeypatch.setattr(tracking, "_RecordLock", _ReplacingLock)
    real_list_panes = session_end._list_session_panes

    def list_panes_with_replacement(name: str, mux_bin: str) -> list[dict[str, Any]] | None:
        panes = real_list_panes(name, mux_bin)
        if replaced[0] and panes:
            return [{**panes[0], "pane_id": "%99", "session_incarnation": "$99:1700009999"}]
        return panes

    monkeypatch.setattr(session_end, "_list_session_panes", list_panes_with_replacement)
    monkeypatch.setattr(
        session_end,
        "_mux_kill_pane_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("must not kill replacement pane")),
    )
    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert res["ok"] is False
    assert res["code"] == "expected_native_mismatch"
    assert replaced[0] is True
    assert not stop_path.exists()
    assert psmux_restore_store.load_last_live("wt-alpha", project="example") is not None


def test_linked_tmux_window_shared_with_another_session_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    _seed_record(tmp_path, monkeypatch)
    mux_name = sessions.mux_session_name("wt-alpha")
    real_list_panes = session_end._list_session_panes
    _wire_live_mux(monkeypatch)
    monkeypatch.setattr(session_end, "_list_session_panes", real_list_panes)

    fake_stdout = (
        f"{mux_name}\t0.0\t%1\t3000\t$1:1700000000\n"
        "other-attached-session\t2.0\t%1\t3000\t$2:1700000010\n"
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_stdout, stderr=""),
    )
    monkeypatch.setattr(
        session_end,
        "_mux_kill_pane_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("must not kill pane linked into another session")),
    )
    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True, mux="tmux")
    assert res["ok"] is False
    assert res["code"] == "native_end_shared_mux"
    assert res["linked_sessions"] == ["other-attached-session"]


def test_psmux_independent_sessions_sharing_pane_id_succeed_and_use_pane_id_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    _seed_record(tmp_path, monkeypatch)
    mux_name = sessions.mux_session_name("wt-alpha")
    real_list_panes = session_end._list_session_panes
    state = _wire_live_mux(monkeypatch)
    monkeypatch.setattr(session_end, "_list_session_panes", real_list_panes)

    # Two independent PSMux sessions BOTH allocate session-local pane ID %1.
    fake_stdout = (
        f"{mux_name}\t0.0\t%1\t3000\t$1:1700000000\t3.4.0\n"
        "wt-wt-other\t0.0\t%1\t9999\t$2:1700000010\t3.4.0\n"
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_stdout, stderr=""),
    )

    def fake_kill(target: str, _mux_bin: str) -> bool:
        state["killed_panes"].append(target)
        state["exists"] = False
        state["alive"] = False
        return True

    monkeypatch.setattr(session_end, "_mux_kill_pane_pinned", fake_kill)
    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True, mux="psmux")
    assert res["ok"] is True
    assert res["method"] == "hard"
    # PSMux 3.4 + 3.4 uses session:.%id (never mutable window.index).
    assert state["killed_panes"] == [f"{mux_name}:.%1"]


@pytest.mark.parametrize(
    ("client_ver", "server_ver", "expected_target"),
    [
        ("psmux 3.3.6", "3.3.6", "wt-wt-alpha:%1"),
        ("psmux 3.3.6", "3.4.0", "wt-wt-alpha:%1"),
        ("psmux 3.4.0", "3.4.0", "wt-wt-alpha:.%1"),
        ("psmux 3.4.0", "3.3.6", None),
        ("psmux unknown", "3.4.0", None),
        ("psmux 3.4.0", None, None),
    ],
)
def test_psmux_client_server_version_matrix_selects_safe_syntax_or_refuses_before_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client_ver: str,
    server_ver: str | None,
    expected_target: str | None,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    state = _wire_live_mux(monkeypatch)
    mux_name = sessions.mux_session_name("wt-alpha")
    monkeypatch.setattr(session_end, "query_psmux_client_version", lambda _bin: client_ver)
    monkeypatch.setattr(
        session_end,
        "_list_session_panes",
        lambda _name, _bin: [{
            "session_name": mux_name,
            "window_pane": "0.0",
            "pane_id": "%1",
            "pane_pid": 3000,
            "session_incarnation": "$1:1700000000",
            "server_version": server_ver,
        }],
    )

    def fake_kill(target: str, _mux_bin: str) -> bool:
        state["killed_panes"].append(target)
        state["exists"] = False
        state["alive"] = False
        return True

    monkeypatch.setattr(session_end, "_mux_kill_pane_pinned", fake_kill)
    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True, mux="psmux")
    if expected_target is None:
        assert res["ok"] is False
        assert res["code"] == "native_end_owner_unsupported"
        assert state["stop_intents"] == []
        assert state["killed_panes"] == []
    else:
        assert res["ok"] is True
        assert state["killed_panes"] == [expected_target]


def test_rollback_preserves_newer_concurrent_stop_marker_written_after_ours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    monkeypatch.setattr(psmux_restore_store, "receipt_dir", lambda: tmp_path / "psmux-restore")
    psmux_restore_store.save_last_live({
        "worktree_id": "wt-alpha",
        "project": "example",
        "head_session_id": "sess-alpha",
    })
    real_record_stop = psmux_restore_store.record_explicit_stop
    state = _wire_live_mux(monkeypatch)
    stop_path = psmux_restore_store._stop_marker_path("example", "wt-alpha")

    def persist_then_newer_stop_and_attach(wid: str, **kw: Any) -> None:
        real_record_stop(wid, **kw)
        # Another concurrent Stop writer replaces the marker right after ours releases its lock.
        real_record_stop(
            wid, project=kw.get("project"), head_session_id="sess-newer", strict=True,
        )
        state["clients"] = 1

    monkeypatch.setattr(psmux_restore_store, "record_explicit_stop", persist_then_newer_stop_and_attach)
    monkeypatch.setattr(
        session_end,
        "_mux_kill_pane_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("must not kill attached pane")),
    )
    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert res["ok"] is False
    assert res["code"] == "native_end_attached"
    # Newer Stop marker must NOT be deleted and old last_live snapshot must NOT be restored!
    assert stop_path.exists()
    stored = json.loads(stop_path.read_text(encoding="utf-8"))
    assert stored["head_session_id"] == "sess-newer"
    assert psmux_restore_store.load_last_live("wt-alpha", project="example") is None


def test_rollback_preserves_concurrent_stop_written_just_before_our_write_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    monkeypatch.setattr(psmux_restore_store, "receipt_dir", lambda: tmp_path / "psmux-restore")
    psmux_restore_store.save_last_live({
        "worktree_id": "wt-alpha",
        "project": "example",
        "head_session_id": "sess-alpha",
    })
    real_record_stop = psmux_restore_store.record_explicit_stop
    state = _wire_live_mux(monkeypatch)
    stop_path = psmux_restore_store._stop_marker_path("example", "wt-alpha")

    def concurrent_stop_before_ours_then_attach(wid: str, **kw: Any) -> None:
        # Another Stop writer commits and clears last_live right BEFORE our writer enters its lock.
        real_record_stop(
            wid, project=kw.get("project"), head_session_id="sess-concurrent", strict=True,
        )
        real_record_stop(wid, **kw)
        state["clients"] = 1

    monkeypatch.setattr(psmux_restore_store, "record_explicit_stop", concurrent_stop_before_ours_then_attach)
    monkeypatch.setattr(
        session_end,
        "_mux_kill_pane_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("must not kill attached pane")),
    )
    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert res["ok"] is False
    assert res["code"] == "native_end_attached"
    # Because prior_out was captured inside record_explicit_stop's lock, rollback restores
    # the concurrent Stop marker and keeps last_live cleared (never re-enabling auto-restore).
    assert stop_path.exists()
    stored = json.loads(stop_path.read_text(encoding="utf-8"))
    assert stored["head_session_id"] == "sess-concurrent"
    assert psmux_restore_store.load_last_live("wt-alpha", project="example") is None


@pytest.mark.parametrize("bad_timeout", [float("inf"), float("-inf"), float("nan"), -1.0])
def test_non_finite_or_negative_settle_timeout_refused_before_locking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_timeout: float,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    monkeypatch.setattr(
        session_end,
        "_finalize_lock_for_record",
        lambda _rec: (_ for _ in ()).throw(AssertionError("must refuse invalid timeout before locking")),
    )
    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", settle_timeout=bad_timeout)
    assert res["ok"] is False
    assert res["code"] == "expected_native_mismatch"


def test_already_gone_head_change_during_stop_write_refuses_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    monkeypatch.setattr(psmux_restore_store, "receipt_dir", lambda: tmp_path / "psmux-restore")
    psmux_restore_store.save_last_live({
        "worktree_id": "wt-alpha",
        "project": "example",
        "head_session_id": "sess-alpha",
    })
    real_record_stop = psmux_restore_store.record_explicit_stop
    state = _wire_live_mux(monkeypatch)
    state["exists"] = False
    monkeypatch.setattr(reclaim, "resolve_bound_copilots", lambda **_kw: [])
    stop_path = psmux_restore_store._stop_marker_path("example", "wt-alpha")
    yaml_path = cfg.tracking_dir() / "wt-alpha.yaml"

    def advance_head_during_absent_stop(wid: str, **kw: Any) -> None:
        real_record_stop(wid, **kw)
        assert stop_path.exists()
        rec = tracking.load_record(yaml_path)
        rec.head_session = "sess-successor"
        assert rec.sessions is not None
        rec.sessions.append(
            tracking.SessionEntry(
                session_id="sess-successor",
                started_at="2026-12-28T06:20:00",
                state="active",
            )
        )
        tracking.save_record(rec, yaml_path)

    monkeypatch.setattr(psmux_restore_store, "record_explicit_stop", advance_head_during_absent_stop)
    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", dry_run=False)
    assert res["ok"] is False
    assert res["code"] == "expected_native_mismatch"
    assert not stop_path.exists()
    restored = psmux_restore_store.load_last_live("wt-alpha", project="example")
    assert restored is not None and restored["head_session_id"] == "sess-alpha"


def test_graceful_double_ctrl_c_compensates_for_slow_intervening_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    state = _wire_live_mux(monkeypatch)
    clock = [100.0]
    sleeps: list[float] = []
    send_times: list[float] = []

    def fake_mono() -> float:
        return clock[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    real_load = tracking.load_record

    def slow_load(path: Path) -> Any:
        # Simulate slow 400ms custody reload during the Ctrl-C #1 -> #2 interval!
        if len(send_times) == 1:
            clock[0] += 0.40
        return real_load(path)

    def record_send(target: str, _mux_bin: str, keys: str) -> bool:
        send_times.append(clock[0])
        state["sent_keys"].append((target, keys))
        if len(send_times) == 2:
            state["exists"] = False
            state["alive"] = False
        return True

    monkeypatch.setattr(time, "monotonic", fake_mono)
    monkeypatch.setattr(time, "sleep", fake_sleep)
    monkeypatch.setattr(tracking, "load_record", slow_load)
    monkeypatch.setattr(session_end, "_mux_send_keys_pinned", record_send)

    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", settle_timeout=2.0)
    assert res["ok"] is True
    assert len(send_times) == 2
    # Elapsed between Ctrl-C #1 and #2 stayed inside Copilot's 300-800ms window (no extra 500ms sleep!).
    delta = send_times[1] - send_times[0]
    assert 0.30 <= delta <= 0.80
    assert sleeps == []


def test_delayed_verify_live_pin_repairs_missed_double_ctrl_c_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    state = _wire_live_mux(monkeypatch)
    clock = [100.0]
    send_times: list[float] = []

    def fake_mono() -> float:
        return clock[0]

    def fake_sleep(seconds: float) -> None:
        clock[0] += seconds

    real_panes = session_end._list_session_panes

    def slow_panes_on_second_pin(name: str, mux_bin: str) -> list[dict[str, Any]] | None:
        # Simulate slow 500ms mux probe inside _verify_live_pin right before Ctrl-C #2!
        if len(send_times) == 1:
            clock[0] += 0.50
        return real_panes(name, mux_bin)

    def record_send(target: str, _mux_bin: str, keys: str) -> bool:
        send_times.append(clock[0])
        state["sent_keys"].append((target, keys))
        if len(send_times) == 3:
            state["exists"] = False
            state["alive"] = False
        return True

    monkeypatch.setattr(time, "monotonic", fake_mono)
    monkeypatch.setattr(time, "sleep", fake_sleep)
    monkeypatch.setattr(session_end, "_list_session_panes", slow_panes_on_second_pin)
    monkeypatch.setattr(session_end, "_mux_send_keys_pinned", record_send)

    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", settle_timeout=2.0)
    assert res["ok"] is True
    assert len(send_times) == 3
    # Ctrl-C #1 -> #2 missed the 800ms window due to the slow pin probe (~850ms),
    # so Ctrl-C #3 was immediately paired within Copilot's 300-800ms window of Ctrl-C #2!
    assert (send_times[1] - send_times[0]) > 0.75
    assert 0.30 <= (send_times[2] - send_times[1]) <= 0.80


def test_expected_pid_mismatch_and_darwin_platform_refuse_before_stop_or_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_record(tmp_path, monkeypatch)
    state = _wire_live_mux(monkeypatch)
    monkeypatch.setattr(
        session_end,
        "_mux_kill_pane_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("must not kill pane on mismatch or unsupported platform")),
    )
    # 1. Replacement PID before first pin refuses with expected_native_mismatch without writing Stop!
    mismatch = session_end.end_exact_cli_session(
        "wt-alpha", "sess-alpha", force=True, expected_pid=9999,
    )
    assert mismatch["ok"] is False
    assert mismatch["code"] == "expected_native_mismatch"
    assert state["stop_intents"] == []

    # 2. Darwin platform fails closed cleanly with native_end_owner_unsupported.
    monkeypatch.setattr("agent_worktrees.session_end.sys.platform", "darwin")
    mac = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert mac["ok"] is False
    assert mac["code"] == "native_end_owner_unsupported"
    assert state["stop_intents"] == []


@pytest.mark.parametrize("mode", ["missing", "empty", "start_only"])
def test_missing_empty_or_start_only_transcript_refuses_even_with_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    state_dir = _seed_record(tmp_path, monkeypatch)
    events_path = state_dir / "sess-alpha" / "events.jsonl"
    if mode == "missing":
        events_path.unlink()
    elif mode == "empty":
        events_path.write_text("", encoding="utf-8")
    else:
        events_path.write_text(json.dumps({"type": "session.start"}) + "\n", encoding="utf-8")
    state = _wire_live_mux(monkeypatch)
    monkeypatch.setattr(
        session_end,
        "_mux_kill_pane_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("must not signal without quiescence evidence")),
    )
    res = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert res["ok"] is False
    assert res["code"] == "native_end_owner_unavailable"
    assert state["stop_intents"] == []


def test_absent_only_refuses_live_replacement_and_transcript_reset_during_persist_refuses_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = _seed_record(tmp_path, monkeypatch)
    monkeypatch.setattr(psmux_restore_store, "receipt_dir", lambda: tmp_path / "psmux-restore")
    real_record_stop = psmux_restore_store.record_explicit_stop
    state = _wire_live_mux(monkeypatch)
    monkeypatch.setattr(
        session_end,
        "_mux_kill_pane_pinned",
        lambda *_a: (_ for _ in ()).throw(AssertionError("must not kill pane on absent-only or transcript reset")),
    )
    # 1. absent_only=True refuses live replacement pane with expected_native_mismatch without Stop write.
    r_abs = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True, absent_only=True)
    assert r_abs["ok"] is False
    assert r_abs["code"] == "expected_native_mismatch"
    assert state["stop_intents"] == []
    # Confirmed absent mux still succeeds cleanly under absent_only=True.
    state["exists"] = False
    monkeypatch.setattr(reclaim, "resolve_bound_copilots", lambda **_kw: [])
    r_gone = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True, absent_only=True)
    assert r_gone["ok"] is True and r_gone["already_gone"] is True

    # 2. A session.resume boundary appended during Stop persistence clears quiescence,
    # refuses pre-signal, and rolls back Stop intent & restores last_live!
    state["exists"] = True
    psmux_restore_store.save_last_live({
        "worktree_id": "wt-alpha",
        "project": "example",
        "head_session_id": "sess-alpha",
    })
    events_path = state_dir / "sess-alpha" / "events.jsonl"
    stop_path = psmux_restore_store._stop_marker_path("example", "wt-alpha")

    def append_resume_during_persist(wid: str, **kw: Any) -> None:
        real_record_stop(wid, **kw)
        assert stop_path.exists()
        with events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "session.resume"}) + "\n")

    monkeypatch.setattr(psmux_restore_store, "record_explicit_stop", append_resume_during_persist)
    r_reset = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert r_reset["ok"] is False
    assert r_reset["code"] == "native_end_busy"
    assert not stop_path.exists()
    assert psmux_restore_store.load_last_live("wt-alpha", project="example") is not None

    # 3. Microsecond birth-time check rejects a reused same PID with a 0.5s newer birth time.
    import psutil  # type: ignore[import-untyped]
    from agent_worktrees.session_end_helpers import verify_expected_incarnation

    class _ReusedProc:
        def __init__(self, _pid: int) -> None:
            pass

        def create_time(self) -> float:
            return 1700000000.500000

    monkeypatch.setattr(psutil, "Process", _ReusedProc)
    assert verify_expected_incarnation(
        4242, expected_pid=4242, expected_started_at=1700000000.000000,
    ) is not None
    assert verify_expected_incarnation(
        4242, expected_pid=4242, expected_started_at=1700000000.500001,
    ) is None

    # 4. A sub-agent starting DURING the final _verify_live_pin probe aborts before first signal
    # and rolls back Stop intent & restores last_live!
    events_path.write_text(
        json.dumps({"type": "session.start"}) + "\n" + json.dumps({"type": "session.idle"}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(psmux_restore_store, "record_explicit_stop", real_record_stop)
    psmux_restore_store.save_last_live({
        "worktree_id": "wt-alpha",
        "project": "example",
        "head_session_id": "sess-alpha",
    })
    real_panes = session_end._list_session_panes
    pin_calls = [0]

    def inject_busy_on_post_stop_pin(name: str, mux_bin: str) -> list[dict[str, Any]] | None:
        pin_calls[0] += 1
        if pin_calls[0] == 2:
            with events_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"type": "subagent.started", "agentId": "sub-pin-race"}) + "\n")
        return real_panes(name, mux_bin)

    monkeypatch.setattr(session_end, "_list_session_panes", inject_busy_on_post_stop_pin)
    r_pin_race = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert r_pin_race["ok"] is False
    assert r_pin_race["code"] == "native_end_busy"
    assert not stop_path.exists()
    assert psmux_restore_store.load_last_live("wt-alpha", project="example") is not None

    # 5. Work starting DURING the 3rd-signal _verify_live_pin probe aborts before Ctrl-C #3!
    events_path.write_text(
        json.dumps({"type": "session.start"}) + "\n" + json.dumps({"type": "session.idle"}) + "\n",
        encoding="utf-8",
    )
    sent3: list[str] = []
    pin3_calls = [0]

    def inject_busy_on_third_signal_pin(name: str, mux_bin: str) -> list[dict[str, Any]] | None:
        pin3_calls[0] += 1
        # Pin calls: 1=initial, 2=post-stop, 3=pre-Ctrl-C-#2, 4=pre-Ctrl-C-#3.
        if pin3_calls[0] == 4:
            with events_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"type": "subagent.started", "agentId": "sub-3rd-pin"}) + "\n")
        return real_panes(name, mux_bin)

    monkeypatch.setattr(session_end, "_list_session_panes", inject_busy_on_third_signal_pin)
    def _rec_send(_t: str, _b: str, k: str) -> bool:
        sent3.append(k)
        return True

    monkeypatch.setattr(session_end, "_mux_send_keys_pinned", _rec_send)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    r_pin3 = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=False, settle_timeout=0.5)
    assert r_pin3["ok"] is False
    assert r_pin3["code"] == "native_end_busy"
    assert len(sent3) == 2  # Never sent 3rd Ctrl-C!

    # 6. Pre-signal rollback preserves a newer last_live snapshot published concurrently by
    # the hibernate observer instead of overwriting it with the predecessor's snapshot!
    stop_path.unlink(missing_ok=True)
    events_path.write_text(
        json.dumps({"type": "session.start"}) + "\n" + json.dumps({"type": "session.idle"}) + "\n",
        encoding="utf-8",
    )
    psmux_restore_store.save_last_live({
        "worktree_id": "wt-alpha",
        "project": "example",
        "head_session_id": "sess-alpha",
    })

    def publish_newer_live_during_persist(wid: str, **kw: Any) -> None:
        real_record_stop(wid, **kw)
        # Hibernate observer publishes a newer snapshot after Stop cleared the old one,
        # and then a concurrent client attaches to force pre-signal rollback!
        psmux_restore_store.save_last_live({
            "worktree_id": "wt-alpha",
            "project": "example",
            "head_session_id": "sess-observer-newer",
        })
        state["clients"] = 1

    monkeypatch.setattr(session_end, "_list_session_panes", real_panes)
    monkeypatch.setattr(psmux_restore_store, "record_explicit_stop", publish_newer_live_during_persist)
    r_obs = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert r_obs["ok"] is False
    assert r_obs["code"] == "native_end_attached"
    assert not stop_path.exists()
    preserved = psmux_restore_store.load_last_live("wt-alpha", project="example")
    assert preserved is not None and preserved["head_session_id"] == "sess-observer-newer"

    # 7. Malformed interior JSON record after session.idle fails closed without advancing past it!
    state["clients"] = 0
    events_path.write_text(
        json.dumps({"type": "session.idle"})
        + "\n{corrupt interior record\n"
        + json.dumps({"type": "assistant.idle", "agentId": "sub-1"})
        + "\n",
        encoding="utf-8",
    )
    r_mal = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert r_mal["ok"] is False
    assert r_mal["code"] == "native_end_busy"

    # 8. Idle foreground turn with an active non-detached background shell (including qualified
    # dotted tool names like functions.bash) refuses teardown until completion!
    bg_events = [
        {"type": "session.start"},
        {"type": "tool.execution_start", "data": {"toolCallId": "tc-1", "toolName": "functions.bash", "arguments": {"command": "pytest", "mode": "async"}}},
        {"type": "tool.execution_complete", "data": {"toolCallId": "tc-1", "success": True, "result": {"content": "Command started in background with shellId: build-1"}}},
        {"type": "session.idle"},
    ]
    events_path.write_text("\n".join(json.dumps(e) for e in bg_events) + "\n", encoding="utf-8")
    r_bg = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert r_bg["ok"] is False
    assert r_bg["code"] == "native_end_busy"
    # Detached shell (detach=True) does NOT block, and completing build-1 clears quiescence.
    bg_events.extend([
        {"type": "tool.execution_start", "data": {"toolCallId": "tc-det", "toolName": "functions.bash", "arguments": {"command": "srv", "mode": "async", "detach": True}}},
        {"type": "tool.execution_complete", "data": {"toolCallId": "tc-det", "success": True, "result": {"content": "Command started in background with shellId: srv-1"}}},
        {"type": "tool.execution_start", "data": {"toolCallId": "tc-2", "toolName": "functions.read_bash", "arguments": {"shellId": "build-1"}}},
        {"type": "tool.execution_complete", "data": {"toolCallId": "tc-2", "success": True, "result": {"content": "<shellId: build-1 completed with exit code 0>"}}},
        {"type": "session.idle"},
    ])
    events_path.write_text("\n".join(json.dumps(e) for e in bg_events) + "\n", encoding="utf-8")
    r_bg_done = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", dry_run=True)
    assert r_bg_done["ok"] is True and r_bg_done["would_end"] is True

    # 9. Armed manage_schedule (both text and structured dict/list results) blocks across
    # session.idle even with --force until stopped or reconciled empty!
    sc_events = [
        {"type": "session.start"},
        {"type": "tool.execution_start", "data": {"toolCallId": "sc-1", "toolName": "manage_schedule", "arguments": {"action": "create", "interval": "5m", "prompt": "poll"}}},
        {"type": "tool.execution_complete", "data": {"toolCallId": "sc-1", "success": True, "result": {"id": 42}}},
        {"type": "session.idle"},
    ]
    events_path.write_text("\n".join(json.dumps(e) for e in sc_events) + "\n", encoding="utf-8")
    r_sc = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert r_sc["ok"] is False and r_sc["code"] == "native_end_busy"
    # Structured stop(id=42) clears the structured create(id=42), and structured list discovers/clears schedules!
    sc_events.extend([
        {"type": "tool.execution_start", "data": {"toolCallId": "sc-stop", "toolName": "manage_schedule", "arguments": {"action": "stop", "id": 42}}},
        {"type": "tool.execution_complete", "data": {"toolCallId": "sc-stop", "success": True, "result": {"ok": True}}},
        {"type": "session.idle"},
    ])
    events_path.write_text("\n".join(json.dumps(e) for e in sc_events) + "\n", encoding="utf-8")
    r_sc_stopped = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", dry_run=True)
    assert r_sc_stopped["ok"] is True and r_sc_stopped["would_end"] is True
    # Structured nonempty list discovers an active schedule -> refuses!
    sc_events.extend([
        {"type": "tool.execution_start", "data": {"toolCallId": "sc-l1", "toolName": "manage_schedule", "arguments": {"action": "list"}}},
        {"type": "tool.execution_complete", "data": {"toolCallId": "sc-l1", "success": True, "result": {"schedules": [{"id": 99}]}}},
        {"type": "session.idle"},
    ])
    events_path.write_text("\n".join(json.dumps(e) for e in sc_events) + "\n", encoding="utf-8")
    r_sc_disc = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert r_sc_disc["ok"] is False and r_sc_disc["code"] == "native_end_busy"
    # Structured empty list clears active schedules -> eligible!
    sc_events.extend([
        {"type": "tool.execution_start", "data": {"toolCallId": "sc-l2", "toolName": "manage_schedule", "arguments": {"action": "list"}}},
        {"type": "tool.execution_complete", "data": {"toolCallId": "sc-l2", "success": True, "result": {"schedules": []}}},
        {"type": "session.idle"},
    ])
    events_path.write_text("\n".join(json.dumps(e) for e in sc_events) + "\n", encoding="utf-8")
    r_sc_done = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", dry_run=True)
    assert r_sc_done["ok"] is True and r_sc_done["would_end"] is True

    # 10. Absent mux + empty resolve_bound_copilots still refuses if expected_pid is alive!
    state["exists"] = False
    monkeypatch.setattr(reclaim, "resolve_bound_copilots", lambda **_kw: [])

    class _AliveDetachedProc:
        def __init__(self, _pid: int) -> None:
            pass

        def is_running(self) -> bool:
            return True

        def status(self) -> str:
            return "running"

        def create_time(self) -> float:
            return 1700005555.0

    monkeypatch.setattr(psutil, "Process", _AliveDetachedProc)
    r_alive = session_end.end_exact_cli_session(
        "wt-alpha", "sess-alpha", expected_pid=4242, expected_started_at=1700005555.0,
    )
    assert r_alive["ok"] is False and r_alive["code"] == "native_end_owner_unsupported"

    # 11. Failure deleting last_live inside record_explicit_stop rolls back the Stop marker!
    stop_path.unlink(missing_ok=True)
    psmux_restore_store.save_last_live({
        "worktree_id": "wt-alpha",
        "project": "example",
        "head_session_id": "sess-alpha",
    })
    live_path = psmux_restore_store._live_snapshot_path("example", "wt-alpha")
    real_unlink = Path.unlink

    def fail_live_unlink(self_path: Path, missing_ok: bool = False) -> None:
        if self_path == live_path:
            raise PermissionError("sharing violation on live snapshot")
        real_unlink(self_path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_live_unlink)
    with pytest.raises(PermissionError):
        psmux_restore_store.record_explicit_stop(
            "wt-alpha", project="example", head_session_id="sess-alpha", strict=True, attempt_token="tok-fail",
        )
    monkeypatch.setattr(Path, "unlink", real_unlink)
    assert not stop_path.exists()

    # 12. On Linux, stale inuse.<pid>.lock / PID reuse where session_process_hold_state returns
    # "absent" refuses with expected_native_mismatch BEFORE persisting Stop intent or killing pane!
    import platform
    from agent_worktrees import session_liveness

    state["exists"] = True
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        session_liveness,
        "session_process_hold_state",
        lambda _sid, _pid, _start: "absent",
    )
    r_linux_stale = session_end.end_exact_cli_session("wt-alpha", "sess-alpha", force=True)
    assert r_linux_stale["ok"] is False
    assert r_linux_stale["code"] == "expected_native_mismatch"
    assert not stop_path.exists()
