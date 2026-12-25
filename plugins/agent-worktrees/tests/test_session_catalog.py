"""Tests for the resident bounded session/mux reconciler."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from conftest import make_session_dir

from agent_worktrees import config as cfg
from agent_worktrees import installer
from agent_worktrees import session_catalog
from agent_worktrees import session_projection
from agent_worktrees import sessions
from agent_worktrees import tracking


def _record(
    wt_id: str,
    path: str,
    *,
    sessions_list: list[tracking.SessionEntry] | None = None,
    head: str | None = None,
) -> tracking.WorktreeRecord:
    return tracking.WorktreeRecord(
        worktree_id=wt_id,
        branch=f"worktree/{wt_id}",
        worktree_path=path,
        repo="test",
        machine="test",
        platform="windows",
        started_at="2026-06-01T10:00:00",
        last_resumed_at="2026-06-01T10:00:00",
        resume_count=0,
        title=None,
        status="active",
        completed_at=None,
        sessions=sessions_list,
        head_session=head,
    )


def _wire(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    records: list[tracking.WorktreeRecord],
) -> tuple[Path, Path]:
    tracking_dir = tmp_path / "tracking"
    state_dir = tmp_path / "sessions"
    tracking_dir.mkdir()
    state_dir.mkdir()
    for record in records:
        tracking.save_record(
            record, tracking_dir / f"{record.worktree_id}.yaml")

    monkeypatch.setattr(
        installer,
        "read_projects_registry",
        lambda: {"projects": {"project-a": {}}},
    )
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tracking_dir)
    monkeypatch.setattr(cfg, "detect_platform", lambda: "windows")
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)
    return tracking_dir, state_dir


def test_registers_missing_session_on_populated_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rec = _record(
        "wt-a",
        str(tmp_path / "wt-a"),
        sessions_list=[
            tracking.SessionEntry("known", "2026-06-01T10:00:00")],
        head="known",
    )
    tracking_dir, state_dir = _wire(tmp_path, monkeypatch, [rec])
    make_session_dir(
        state_dir,
        "missing",
        rec.worktree_path,
        updated_at="2026-06-02T10:00:00.000Z",
    )
    monkeypatch.setattr(session_catalog, "_session_live_pid", lambda entry: None)

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=8)
    report = reconciler.step()

    after = tracking.load_record(tracking_dir / "wt-a.yaml")
    assert [entry.session_id for entry in after.sessions or []] == [
        "known", "missing"]
    missing = after.session_entry("missing")
    assert missing is not None
    assert missing.state == "active"
    assert missing.ended_at is None
    assert after.lifecycle_revision > 0
    assert report["registered"] == 1


def test_discovery_preserves_existing_derived_head_and_same_day_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = tracking.SessionEntry("current", "2026-06-01T10:00:00")
    rec = _record(
        "wt-head",
        str(tmp_path / "wt-head"),
        sessions_list=[current],
    )
    tracking_dir, state_dir = _wire(tmp_path, monkeypatch, [rec])
    make_session_dir(
        state_dir,
        "older",
        rec.worktree_path,
        updated_at="2026-06-01T09:00:00.000Z",
    )
    make_session_dir(
        state_dir,
        "newer-unasserted",
        rec.worktree_path,
        updated_at="2026-06-01T20:00:00.000Z",
    )
    monkeypatch.setattr(session_catalog, "_session_live_pid", lambda entry: None)

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=8)
    reconciler.step()

    after = tracking.load_record(tracking_dir / "wt-head.yaml")
    assert [entry.session_id for entry in after.sessions or []] == [
        "older", "current", "newer-unasserted"]
    assert after.head_session == "current"
    assert after.resolved_head_session == "current"


@pytest.mark.parametrize("catalog_started", [
    "2026-06-01T10:00:00.000Z", "2026-06-02T10:00:00.000Z",
])
def test_pid_catalog_refresh_preserves_source_bound_start_through_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_started: str,
) -> None:
    from agent_worktrees import (
        config_authority, obligations, tracking_session_registration_write,
        tracking_session_deregistration_write,
    )

    record = _record("wt-source", str(tmp_path / "trees" / "wt-source"), sessions_list=[])
    _, state_dir = _wire(tmp_path, monkeypatch, [])
    # Registration verifies the record is the receiving project's own ledger.
    ledger_dir = tmp_path / "projects" / record.repo / "worktrees"
    ledger_dir.mkdir(parents=True)
    path = ledger_dir / "wt-source.yaml"
    tracking.save_record(record, path)
    monkeypatch.setattr(cfg, "tracking_dir", lambda: ledger_dir)
    monkeypatch.setattr(cfg, "project_dir", lambda name: tmp_path / "projects" / name)
    config = cfg.Config(
        srcroot=str(tmp_path), machine="test", platform="windows", repo_name="test",
        repos={"test": cfg.RepoConfig(anchor=str(tmp_path), worktree_root=str(tmp_path / "trees"))},
    )
    monkeypatch.setattr(config_authority, "load_project_authority_config", lambda *_a, **_k: config)
    monkeypatch.setattr(cfg, "load_project_config", lambda *_a, **_k: config)
    assert tracking_session_registration_write.apply_session_register({
        "yaml_path": str(path), "worktree_id": record.worktree_id,
        "session_id": "qualified", "pane_id": "%1", "source": "hook",
        "source_identity": "native:original", "started_at": "2026-06-01T10:00:00",
    })["ok"]
    started = tracking.load_record(path)
    assert started.sessions is not None
    assert started.sessions[0].pid is None
    ref = tracking.format_claim_ref(
        record.machine, record.repo, record.worktree_id, session="qualified",
    )
    assert next(item for item in started.resources if item.ref == ref).state == obligations.ACTIVE
    make_session_dir(
        state_dir, "qualified", record.worktree_path, updated_at=catalog_started,
    )
    monkeypatch.setattr(session_catalog, "_session_live_pid", lambda _entry: 12345)
    reconciler = session_catalog.ResidentSessionReconciler(record_budget=8, session_budget=8)
    report = reconciler.step()
    refreshed = tracking.load_record(path)
    assert report["pids"] == 1
    assert refreshed.sessions is not None
    assert refreshed.sessions[0].pid == 12345
    assert len(refreshed.sessions[0].activations) == 1
    assert refreshed.sessions[0].activations[0].source_identity == "native:original"
    assert refreshed.sessions[0].activations[0].ended_at is None
    assert refreshed.lifecycle_revision == started.lifecycle_revision
    stops: list[str] = []
    monkeypatch.setattr(tracking_session_deregistration_write, "stop_fsmonitor_daemon", stops.append)
    assert tracking_session_deregistration_write.apply_session_deregister({
        "yaml_path": str(path), "session_id": "qualified",
        "source_identity": "native:original", "end_reason": "user_exit",
        "ended_at": "2026-06-03T10:00:00",
    })["lifecycle"] == "ended"
    ended = tracking.load_record(path)
    assert ended.sessions is not None
    assert ended.sessions[0].ended_at == "2026-06-03T10:00:00"
    assert next(item for item in ended.resources if item.ref == ref).state == obligations.RELEASED
    assert stops == [record.worktree_path]
    reconciler.step()
    final = tracking.load_record(path)
    assert final.sessions is not None
    assert final.sessions[0].ended_at == ended.sessions[0].ended_at
    assert final.sessions[0].activations == ended.sessions[0].activations
    assert final.lifecycle_revision == ended.lifecycle_revision
    assert next(item for item in final.resources if item.ref == ref).state == obligations.RELEASED
    assert stops == [record.worktree_path]


def test_empty_registry_derives_newest_across_same_catalog_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _record("wt-empty", str(tmp_path / "wt-empty"), sessions_list=[])
    tracking_dir, state_dir = _wire(tmp_path, monkeypatch, [rec])
    make_session_dir(
        state_dir,
        "older",
        rec.worktree_path,
        updated_at="2026-06-01T09:00:00.000Z",
    )
    make_session_dir(
        state_dir,
        "newer",
        rec.worktree_path,
        updated_at="2026-06-01T20:00:00.000Z",
    )
    monkeypatch.setattr(session_catalog, "_session_live_pid", lambda entry: None)

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=8)
    reconciler.step()

    after = tracking.load_record(tracking_dir / "wt-empty.yaml")
    assert after.head_session is None
    assert after.resolved_head_session == "newer"


def test_malformed_workspace_is_skipped_without_stopping_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _record("wt-a", str(tmp_path / "wt-a"), sessions_list=[])
    tracking_dir, state_dir = _wire(tmp_path, monkeypatch, [rec])
    broken = make_session_dir(state_dir, "broken", rec.worktree_path)
    (broken / "workspace.yaml").write_text("cwd: [unterminated", encoding="utf-8")

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=8)
    report = reconciler.step()

    assert report["scanned_sessions"] == 1
    after = tracking.load_record(tracking_dir / "wt-a.yaml")
    assert after.sessions == []


def test_session_cursor_respects_budget_and_completes_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _record("wt-a", str(tmp_path / "wt-a"), sessions_list=[])
    tracking_dir, state_dir = _wire(tmp_path, monkeypatch, [rec])
    for index in range(5):
        make_session_dir(
            state_dir,
            f"session-{index}",
            rec.worktree_path,
            updated_at=f"2026-06-0{index + 1}T10:00:00.000Z",
        )
    monkeypatch.setattr(session_catalog, "_session_live_pid", lambda entry: None)

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=2)
    reports = [reconciler.step() for _ in range(3)]

    assert [report["scanned_sessions"] for report in reports] == [2, 2, 1]
    assert reports[-1]["cycle_complete"] is True
    after = tracking.load_record(tracking_dir / "wt-a.yaml")
    assert len(after.sessions or []) == 5


def test_repairs_stale_stored_head_without_concluding_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = tracking.SessionEntry(
        "old", "2026-06-01T10:00:00", state="concluded")
    current = tracking.SessionEntry("current", "2026-06-02T10:00:00")
    rec = _record(
        "wt-head",
        str(tmp_path / "wt-head"),
        sessions_list=[old, current],
        head="old",
    )
    tracking_dir, _state_dir = _wire(tmp_path, monkeypatch, [rec])

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=8)
    report = reconciler.step()

    after = tracking.load_record(tracking_dir / "wt-head.yaml")
    assert after.head_session == "current"
    old_entry = after.session_entry("old")
    current_entry = after.session_entry("current")
    assert old_entry is not None and current_entry is not None
    assert old_entry.state == "concluded"
    assert current_entry.state == "active"
    assert report["heads"] == 1


def test_mux_catalog_refreshes_hint_and_monitor_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _record("wt-mux", str(tmp_path / "wt-mux"), sessions_list=[])
    tracking_dir, _state_dir = _wire(tmp_path, monkeypatch, [rec])
    registered: list[tuple[str, str | None]] = []

    def register_monitor_session(name: str, path: str | None) -> bool:
        registered.append((name, path))
        return True

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8,
        session_budget=8,
        register_monitor_session=register_monitor_session,
    )
    reconciler.observe_mux({"wt-wt-mux", "unmanaged-session"})

    report = reconciler.step()

    after = tracking.load_record(tracking_dir / "wt-mux.yaml")
    assert after.mux_live is True
    assert registered == [("wt-wt-mux", rec.worktree_path)]
    assert report["registered_mux"] == 1
    assert reconciler.has_live_worktree_mux is True


def test_dark_worktree_with_no_live_process_stops_fsmonitor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worktree observed mux-dark right now, with no live Copilot process,
    gets its fsmonitor daemon reaped -- level-triggered, so it also covers a
    worktree that was ALREADY dark before this reconciler ever started
    watching it (the common case for a long-finalized worktree whose daemon
    `git` quietly restarted from an unrelated later command; #2270)."""
    rec = _record("wt-mux", str(tmp_path / "wt-mux"), sessions_list=[])
    tracking_dir, _state_dir = _wire(tmp_path, monkeypatch, [rec])
    monkeypatch.setattr(sessions, "worktree_has_live_session", lambda record: False)
    stopped: list[str] = []
    monkeypatch.setattr(
        tracking, "stop_fsmonitor_daemon", lambda path: stopped.append(path))

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=8)
    reconciler.observe_mux(set())  # no live wt-* mux sessions this tick

    reconciler.step()

    assert stopped == [rec.worktree_path]


def test_dark_worktree_with_live_process_does_not_stop_fsmonitor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bare/bound Copilot process still holding the worktree's session lock
    vetoes the reap even though mux itself is dark."""
    rec = _record("wt-mux", str(tmp_path / "wt-mux"), sessions_list=[])
    tracking_dir, _state_dir = _wire(tmp_path, monkeypatch, [rec])
    monkeypatch.setattr(sessions, "worktree_has_live_session", lambda record: True)
    stopped: list[str] = []
    monkeypatch.setattr(
        tracking, "stop_fsmonitor_daemon", lambda path: stopped.append(path))

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=8)
    reconciler.observe_mux(set())

    reconciler.step()

    assert stopped == []


def test_finalized_worktree_still_gets_reaped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A finalized record is exactly the case the level-triggered check exists
    for: its directory is deliberately kept, so a daemon can (and does, in
    practice) come back after finalization from an unrelated incidental git
    command. The active-only bookkeeping (heads/projections/mux registration)
    must still be skipped for it."""
    rec = _record("wt-done", str(tmp_path / "wt-done"), sessions_list=[])
    rec.status = "finalized"
    tracking_dir, _state_dir = _wire(tmp_path, monkeypatch, [rec])
    monkeypatch.setattr(sessions, "worktree_has_live_session", lambda record: False)
    stopped: list[str] = []
    monkeypatch.setattr(
        tracking, "stop_fsmonitor_daemon", lambda path: stopped.append(path))

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=8)
    reconciler.observe_mux(set())

    report = reconciler.step()

    assert stopped == [rec.worktree_path]
    assert report["records"] == 0  # active-only bookkeeping correctly skipped


def test_fsmonitor_reap_is_cooldown_throttled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A persistently-dark record costs one reap attempt per cooldown window,
    not one per tick -- otherwise a stale worktree left forever would spawn
    `git fsmonitor--daemon stop` on every ~15s resident-monitor tick."""
    rec = _record("wt-mux", str(tmp_path / "wt-mux"), sessions_list=[])
    _wire(tmp_path, monkeypatch, [rec])
    monkeypatch.setattr(sessions, "worktree_has_live_session", lambda record: False)
    stopped: list[str] = []
    monkeypatch.setattr(
        tracking, "stop_fsmonitor_daemon", lambda path: stopped.append(path))
    now = {"value": 1000.0}
    monkeypatch.setattr(
        time, "monotonic", lambda: now["value"])

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=8)
    reconciler.observe_mux(set())

    reconciler.step()
    now["value"] += 1.0  # well within the cooldown window
    reconciler.step()

    assert stopped == [rec.worktree_path]  # only the first tick reaped

    now["value"] += session_catalog._FSMONITOR_REAP_COOLDOWN_S + 1.0
    reconciler.observe_mux(set())  # refresh the mux snapshot's freshness window
    reconciler.step()

    assert stopped == [rec.worktree_path, rec.worktree_path]  # cooldown elapsed


# --- repo-scoped freshness sweep (worktree-finality-and-obligations Phase 9) -

def _fake_git_result(returncode: int) -> Any:
    return SimpleNamespace(returncode=returncode)


def test_repo_freshness_sweep_fetches_and_records_when_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_worktrees import git_ops

    wt_dir = tmp_path / "wt-a"
    wt_dir.mkdir()
    rec = _record("wt-a", str(wt_dir), sessions_list=[])
    rec.repo = "owner/repo"
    _wire(tmp_path, monkeypatch, [rec])
    monkeypatch.setattr(sessions, "worktree_has_live_session", lambda record: False)
    monkeypatch.setattr(tracking, "is_repo_fetch_fresh", lambda repo: False)
    fetch_calls: list[tuple[tuple[str, ...], Any]] = []

    def fake_git(*args: str, **kw: Any) -> Any:
        fetch_calls.append((args, kw.get("cwd")))
        return _fake_git_result(0)

    monkeypatch.setattr(git_ops, "git", fake_git)
    recorded: list[str] = []
    monkeypatch.setattr(
        tracking, "record_repo_fetch_confirmed", lambda repo: recorded.append(repo))

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=8)
    reconciler.step()

    assert len(fetch_calls) == 1
    assert fetch_calls[0][1] == str(wt_dir)
    assert recorded == ["owner/repo"]


def test_repo_freshness_sweep_skips_when_already_fresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import git_ops

    wt_dir = tmp_path / "wt-a"
    wt_dir.mkdir()
    rec = _record("wt-a", str(wt_dir), sessions_list=[])
    rec.repo = "owner/repo"
    _wire(tmp_path, monkeypatch, [rec])
    monkeypatch.setattr(sessions, "worktree_has_live_session", lambda record: False)
    monkeypatch.setattr(tracking, "is_repo_fetch_fresh", lambda repo: True)
    fetch_calls: list[int] = []

    def fake_git(*_args: str, **_kwargs: Any) -> Any:
        fetch_calls.append(1)
        return _fake_git_result(0)

    monkeypatch.setattr(git_ops, "git", fake_git)

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=8)
    reconciler.step()

    assert fetch_calls == []


def test_repo_freshness_sweep_does_not_record_on_fetch_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_worktrees import git_ops

    wt_dir = tmp_path / "wt-a"
    wt_dir.mkdir()
    rec = _record("wt-a", str(wt_dir), sessions_list=[])
    rec.repo = "owner/repo"
    _wire(tmp_path, monkeypatch, [rec])
    monkeypatch.setattr(sessions, "worktree_has_live_session", lambda record: False)
    monkeypatch.setattr(tracking, "is_repo_fetch_fresh", lambda repo: False)
    monkeypatch.setattr(git_ops, "git", lambda *a, **kw: _fake_git_result(1))
    recorded: list[str] = []
    monkeypatch.setattr(
        tracking, "record_repo_fetch_confirmed", lambda repo: recorded.append(repo))

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=8)
    reconciler.step()

    assert recorded == []


def test_repo_freshness_sweep_skips_missing_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import git_ops

    rec = _record("wt-a", str(tmp_path / "does-not-exist"), sessions_list=[])
    rec.repo = "owner/repo"
    _wire(tmp_path, monkeypatch, [rec])
    monkeypatch.setattr(sessions, "worktree_has_live_session", lambda record: False)
    monkeypatch.setattr(tracking, "is_repo_fetch_fresh", lambda repo: False)
    fetch_calls: list[int] = []

    def fake_git(*_args: str, **_kwargs: Any) -> Any:
        fetch_calls.append(1)
        return _fake_git_result(0)

    monkeypatch.setattr(git_ops, "git", fake_git)

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=8)
    reconciler.step()

    assert fetch_calls == []


def test_repo_freshness_sweep_runs_without_any_mux_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unlike the fsmonitor reap, the repo-freshness sweep is NOT mux-gated:
    it must still fetch even when `observe_mux` was never called this
    session (mux unavailable/not yet observed)."""
    from agent_worktrees import git_ops

    wt_dir = tmp_path / "wt-a"
    wt_dir.mkdir()
    rec = _record("wt-a", str(wt_dir), sessions_list=[])
    rec.repo = "owner/repo"
    _wire(tmp_path, monkeypatch, [rec])
    monkeypatch.setattr(sessions, "worktree_has_live_session", lambda record: False)
    monkeypatch.setattr(tracking, "is_repo_fetch_fresh", lambda repo: False)
    fetch_calls: list[int] = []

    def fake_git(*_args: str, **_kwargs: Any) -> Any:
        fetch_calls.append(1)
        return _fake_git_result(0)

    monkeypatch.setattr(git_ops, "git", fake_git)
    recorded: list[str] = []
    monkeypatch.setattr(
        tracking, "record_repo_fetch_confirmed", lambda repo: recorded.append(repo))

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=8)
    # NOTE: no reconciler.observe_mux(...) call at all.
    reconciler.step()

    assert recorded == ["owner/repo"]


def test_repo_freshness_sweep_is_per_repo_not_per_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two worktrees of the SAME repo cost one fetch per cooldown window
    total, not one per worktree."""
    from agent_worktrees import git_ops

    wt_a = tmp_path / "wt-a"
    wt_b = tmp_path / "wt-b"
    wt_a.mkdir()
    wt_b.mkdir()
    rec_a = _record("wt-a", str(wt_a), sessions_list=[])
    rec_a.repo = "owner/repo"
    rec_b = _record("wt-b", str(wt_b), sessions_list=[])
    rec_b.repo = "owner/repo"
    _wire(tmp_path, monkeypatch, [rec_a, rec_b])
    monkeypatch.setattr(sessions, "worktree_has_live_session", lambda record: False)
    monkeypatch.setattr(tracking, "is_repo_fetch_fresh", lambda repo: False)
    fetch_calls: list[int] = []

    def fake_git(*_args: str, **_kwargs: Any) -> Any:
        fetch_calls.append(1)
        return _fake_git_result(0)

    monkeypatch.setattr(git_ops, "git", fake_git)

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=8)
    reconciler.step()

    assert len(fetch_calls) == 1


def test_repo_freshness_sweep_is_cooldown_throttled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import git_ops

    wt_dir = tmp_path / "wt-a"
    wt_dir.mkdir()
    rec = _record("wt-a", str(wt_dir), sessions_list=[])
    rec.repo = "owner/repo"
    _wire(tmp_path, monkeypatch, [rec])
    monkeypatch.setattr(sessions, "worktree_has_live_session", lambda record: False)
    monkeypatch.setattr(tracking, "is_repo_fetch_fresh", lambda repo: False)
    fetch_calls: list[int] = []

    def fake_git(*_args: str, **_kwargs: Any) -> Any:
        fetch_calls.append(1)
        return _fake_git_result(0)

    monkeypatch.setattr(git_ops, "git", fake_git)
    now = {"value": 1000.0}
    monkeypatch.setattr(
        time, "monotonic", lambda: now["value"])

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=8)
    reconciler.step()
    now["value"] += 1.0  # well within the cooldown window
    reconciler.step()

    assert len(fetch_calls) == 1  # only the first tick fetched

    now["value"] += session_catalog._REPO_FRESHNESS_SWEEP_COOLDOWN_S + 1.0
    reconciler.step()

    assert len(fetch_calls) == 2  # cooldown elapsed


def test_stale_mux_observation_is_not_restamped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rec = _record("wt-mux", str(tmp_path / "wt-mux"), sessions_list=[])
    tracking_dir, _state_dir = _wire(tmp_path, monkeypatch, [rec])
    now = {"value": 100.0}
    monkeypatch.setattr(
        time, "monotonic", lambda: now["value"])
    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=8, mux_max_age=45)
    reconciler.observe_mux({"wt-wt-mux"})
    now["value"] = 200.0

    reconciler.step()

    after = tracking.load_record(tracking_dir / "wt-mux.yaml")
    assert after.mux_live is None


def test_completed_record_is_not_reactivated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rec = _record("wt-done", str(tmp_path / "wt-done"), sessions_list=[])
    rec.status = "complete"
    tracking_dir, state_dir = _wire(tmp_path, monkeypatch, [rec])
    make_session_dir(state_dir, "late", rec.worktree_path)

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8, session_budget=8)
    reconciler.step()

    after = tracking.load_record(tracking_dir / "wt-done.yaml")
    assert after.sessions == []


def test_project_index_remains_complete_until_shadow_pass_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _record("wt-a", str(tmp_path / "wt-a"), sessions_list=[])
    _tracking_dir, _state_dir = _wire(tmp_path, monkeypatch, [rec])
    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=1, session_budget=1)
    reconciler._projects = ["project-a"]
    key = session_catalog._path_key(rec.worktree_path)
    existing = ("project-a", rec.worktree_id, Path("old.yaml"), rec.worktree_path)
    reconciler._paths[key] = existing
    reconciler._project_path_keys["project-a"] = {key}

    assert reconciler._open_next_project() is True
    assert reconciler._paths[key] == existing
    reconciler._close_record_iter()


def test_record_cursor_counts_non_yaml_entries_toward_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _record("wt-a", str(tmp_path / "wt-a"), sessions_list=[])
    tracking_dir, _state_dir = _wire(tmp_path, monkeypatch, [rec])
    for index in range(5):
        (tracking_dir / f"noise-{index}.txt").write_text("x", encoding="utf-8")

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=1, session_budget=1)
    reconciler.step()

    assert reconciler._record_iter is not None


def test_dark_record_repairs_projection_with_fixed_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _record(
        "wt-a",
        str(tmp_path / "wt-a"),
        sessions_list=[
            tracking.SessionEntry("session-a", "2026-06-01T10:00:00"),
            tracking.SessionEntry("session-b", "2026-06-02T10:00:00"),
        ],
        head="session-b",
    )
    _tracking_dir, state_dir = _wire(tmp_path, monkeypatch, [rec])
    for session_id in ("session-a", "session-b"):
        make_session_dir(state_dir, session_id, rec.worktree_path)
    monkeypatch.setattr(sessions, "worktree_has_live_session", lambda record: False)

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8,
        session_budget=1,
        projection_budget=1,
    )
    reconciler.observe_mux(set())
    first = reconciler.step()
    second = reconciler.step()

    assert first["projection_checked"] == 1
    assert second["projection_checked"] == 1
    assert first["projection_written"] + second["projection_written"] == 2
    for session_id in ("session-a", "session-b"):
        projection = session_projection.read(session_id)
        assert projection is not None
        assert projection["relations"][0]["worktree_id"] == "wt-a"
    assert reconciler.step()["projection_checked"] == 0


def test_live_record_projection_repair_is_report_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _record(
        "wt-a",
        str(tmp_path / "wt-a"),
        sessions_list=[
            tracking.SessionEntry("session-a", "2026-06-01T10:00:00"),
        ],
        head="session-a",
    )
    _tracking_dir, state_dir = _wire(tmp_path, monkeypatch, [rec])
    make_session_dir(state_dir, "session-a", rec.worktree_path)
    monkeypatch.setattr(sessions, "worktree_has_live_session", lambda record: True)

    reconciler = session_catalog.ResidentSessionReconciler(
        record_budget=8,
        session_budget=1,
        projection_budget=1,
    )
    reconciler.observe_mux(set())
    report = reconciler.step()

    assert report["projection_live_conflicts"] == 1
    assert session_projection.read("session-a") is None


def test_ref_only_controller_does_not_suppress_later_projection() -> None:
    rec = _record("wt-a", "/tmp/wt-a", sessions_list=[])
    rec.controllers = [
        tracking.ControllerRelation(
            kind="worktree",
            source="explicit",
            relation_revision=1,
            created_at="2026-06-01T10:00:00",
            controller_ref="host/test/parent",
        ),
        tracking.ControllerRelation(
            kind="session",
            source="explicit",
            relation_revision=2,
            created_at="2026-06-02T10:00:00",
            controller_session_id="session-b",
        ),
    ]
    rec.controller_revision = 2
    reconciler = session_catalog.ResidentSessionReconciler(
        projection_budget=4
    )

    reconciler._queue_projection_repairs(
        "project-a",
        Path("wt-a.yaml"),
        rec,
    )

    assert ("project-a", "session-b", "controller") in (
        reconciler._projection_queue
    )
