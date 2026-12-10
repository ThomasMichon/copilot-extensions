"""Focused regression tests for M16 sweep I/O caches and packed-refs short-circuits."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from agent_worktrees import (
    __main__ as core,
    activity,
    charter_metadata,
    config as cfg,
    config_cache,
    display_observation_memo,
    git_classification_memo,
    handoff_trace,
    locks,
    reclaim,
    reclaim_binding,
    session_catalog,
    session_dir_cache,
    sessions,
    tracking,
    tracking_session_registry,
    worktrees_incremental,
)


def _settle(path: Path, age_s: float = 10.0) -> None:
    past = time.time() - age_s
    os.utime(path, (past, past))


def test_session_dir_cache_reuses_settled_context_substatus_and_events_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_dir_cache.clear()
    entry = tmp_path / "sess-1"
    entry.mkdir()
    ctx = entry / "context.json"
    sub = entry / "substatus.json"
    ev = entry / "events.jsonl"

    ctx.write_text(json.dumps({"utilizationPct": 42}), encoding="utf-8")
    sub.write_text(
        json.dumps({"intent": "Working", "updatedAt": "2026-12-10T00:00:00Z", "idle": False, "rest": "busy", "restAt": "2026-12-10T00:00:00Z"}),
        encoding="utf-8",
    )
    ev.write_text('{"type":"assistant.turn_end"}\n', encoding="utf-8")

    # Fresh (<1s) files must NOT be cached (re-read live).
    ctx_calls = 0
    sub_calls = 0
    ev_calls = 0
    orig_ctx = session_dir_cache._load_context_pct
    orig_sub = session_dir_cache._load_substatus
    orig_ev = session_dir_cache._load_rest_from_events

    def spy_ctx(path: Path) -> tuple[int | None, bool]:
        nonlocal ctx_calls
        ctx_calls += 1
        return orig_ctx(path)

    def spy_sub(path: Path) -> tuple[tuple[str, str, bool, str | None, str] | None, bool]:
        nonlocal sub_calls
        sub_calls += 1
        return orig_sub(path)

    def spy_ev(path: Path) -> tuple[str | None, bool]:
        nonlocal ev_calls
        ev_calls += 1
        return orig_ev(path)

    monkeypatch.setattr(session_dir_cache, "_load_context_pct", spy_ctx)
    monkeypatch.setattr(session_dir_cache, "_load_substatus", spy_sub)
    monkeypatch.setattr(session_dir_cache, "_load_rest_from_events", spy_ev)

    assert session_dir_cache._read_context_pct(entry) == 42
    assert session_dir_cache._read_context_pct(entry) == 42
    assert ctx_calls == 2  # unsettled -> not cached yet

    # Once settled, repeated reads must reuse cached results without re-opening files.
    for path in (ctx, sub, ev):
        _settle(path)
    ctx_calls = sub_calls = ev_calls = 0

    assert session_dir_cache._read_context_pct(entry) == 42
    assert session_dir_cache._read_context_pct(entry) == 42
    assert ctx_calls == 1

    expected_sub = ("Working", "2026-12-10T00:00:00Z", False, "busy", "2026-12-10T00:00:00Z")
    assert session_dir_cache._read_substatus(entry) == expected_sub
    assert session_dir_cache._read_substatus(entry) == expected_sub
    assert sub_calls == 1

    assert session_dir_cache._infer_rest_from_events(entry) == "idle"
    assert session_dir_cache._infer_rest_from_events(entry) == "idle"
    assert ev_calls == 1

    # Modifying files invalidates immediately and serves new content.
    ctx.write_text(json.dumps({"utilizationPct": 77}), encoding="utf-8")
    ev.write_text('{"type":"assistant.turn_start"}\n', encoding="utf-8")
    assert session_dir_cache._read_context_pct(entry) == 77
    assert session_dir_cache._infer_rest_from_events(entry) == "busy"
    assert ctx_calls == 2 and ev_calls == 2

    # Deleting files evicts cache and returns None without calling loaders.
    ctx.unlink()
    sub.unlink()
    ev.unlink()
    assert session_dir_cache._read_context_pct(entry) is None
    assert session_dir_cache._read_substatus(entry) is None
    assert session_dir_cache._infer_rest_from_events(entry) is None
    assert ctx_calls == 2 and sub_calls == 1 and ev_calls == 2
    session_dir_cache.clear()


def test_repo_freshness_reuses_settled_file_and_invalidates_on_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracking_session_registry._clear_repo_freshness_cache()
    fresh_path = tmp_path / "repo-freshness.json"
    fresh_path.write_text(
        json.dumps({"owner/repo": {"confirmed_at": "2026-12-10T01:00:00"}}),
        encoding="utf-8",
    )
    _settle(fresh_path)
    monkeypatch.setattr(tracking, "_repo_freshness_path", lambda: fresh_path)

    reads = 0
    orig_read_text = Path.read_text

    def spy_read_text(self: Path, encoding: str | None = None, errors: str | None = None) -> str:
        nonlocal reads
        if self == fresh_path:
            reads += 1
        return orig_read_text(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", spy_read_text)

    for _ in range(5):
        assert tracking_session_registry.repo_fetch_confirmed_at("owner/repo") == "2026-12-10T01:00:00"
    assert reads == 1

    tracking_session_registry.record_repo_fetch_confirmed("owner/repo", at="2026-12-10T02:00:00")
    assert tracking_session_registry.repo_fetch_confirmed_at("owner/repo") == "2026-12-10T02:00:00"
    tracking_session_registry._clear_repo_freshness_cache()


def test_missing_or_detached_head_skips_packed_refs_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    common = tmp_path / "repo" / ".git"
    common.mkdir(parents=True)
    (common / "packed-refs").write_text("a" * 40 + " refs/heads/main\n", encoding="utf-8")

    # 1. Linked worktree pointing at a pruned gitdir (HEAD missing).
    broken_wt = tmp_path / "broken-wt"
    broken_wt.mkdir()
    missing_gitdir = common / "worktrees" / "pruned-wt"
    (broken_wt / ".git").write_text(f"gitdir: {missing_gitdir}\n", encoding="utf-8")

    # 2. Detached HEAD worktree (valid gitdir, non-symbolic HEAD).
    detached_wt = tmp_path / "detached-wt"
    detached_wt.mkdir()
    detached_gitdir = common / "worktrees" / "detached-wt"
    detached_gitdir.mkdir(parents=True)
    (detached_gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    (detached_gitdir / "HEAD").write_text("b" * 40 + "\n", encoding="utf-8")
    (detached_wt / ".git").write_text(f"gitdir: {detached_gitdir}\n", encoding="utf-8")

    monkeypatch.setattr(
        git_classification_memo,
        "_packed_refs",
        lambda _common: pytest.fail("packed-refs must not be read when HEAD is missing or detached"),
    )

    assert display_observation_memo._layout(broken_wt) is None
    assert display_observation_memo._classify_stamp(detached_wt, False, "origin/main") is None
    assert git_classification_memo.key(broken_wt, "main", "origin/main", False) is None
    assert git_classification_memo.key(detached_wt, "main", "origin/main", False) is None

    # Detached snapshot memoization remains intact (it does read packed-refs).
    monkeypatch.undo()
    (common / "config").write_text("[core]\n", encoding="utf-8")
    snapshot_stamp = display_observation_memo._snapshot_stamp(detached_wt)
    assert snapshot_stamp is not None and snapshot_stamp.short is None

    # Detached classify stamp with an explicit resolvable branch + upstream models cleanly.
    (common / "refs" / "heads").mkdir(parents=True, exist_ok=True)
    (common / "refs" / "remotes" / "origin").mkdir(parents=True, exist_ok=True)
    (common / "refs" / "heads" / "wt-branch").write_text("c" * 40 + "\n", encoding="utf-8")
    (common / "refs" / "remotes" / "origin" / "main").write_text("d" * 40 + "\n", encoding="utf-8")
    detached_stamp = display_observation_memo._classify_stamp(
        detached_wt, False, "origin/main", branch="wt-branch",
    )
    assert detached_stamp is not None and detached_stamp.short is None
    assert display_observation_memo._classify_stamp(
        detached_wt, False, "origin/main", branch="missing-branch",
    ) is None


def test_resolve_bound_copilots_loads_tracking_records_once_across_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracking_dir = tmp_path / "tracking"
    tracking_dir.mkdir()
    wt_a = tmp_path / "wt-a"
    wt_a.mkdir()
    rec_a = tracking.WorktreeRecord(
        worktree_id="wt-a",
        branch="worktree/wt-a",
        worktree_path=str(wt_a),
        repo="proj",
        machine="host",
        platform="linux",
        started_at="2026-01-01T00:00:00",
        last_resumed_at="2026-01-01T00:00:00",
        resume_count=0,
        title="A",
        status="active",
        completed_at=None,
    )
    rec_b = tracking.WorktreeRecord(
        worktree_id="wt-b",
        branch="worktree/wt-b",
        worktree_path=str(tmp_path / "wt-b"),
        repo="proj",
        machine="host",
        platform="linux",
        started_at="2026-01-01T00:00:00",
        last_resumed_at="2026-01-01T00:00:00",
        resume_count=0,
        title="B",
        status="active",
        completed_at=None,
        sessions=[tracking.SessionEntry(session_id="sess-2", started_at="2026-01-01T00:00:00")],
    )
    tracking.save_record(rec_a, tracking_dir / "wt-a.yaml")
    tracking.save_record(rec_b, tracking_dir / "wt-b.yaml")

    state_dir = tmp_path / "session-state"
    for sid in ("sess-1", "sess-2", "sess-3"):
        (state_dir / sid).mkdir(parents=True)

    list_calls = 0
    orig_list = tracking.list_records

    def spy_list(path: Path, **kwargs: object) -> list[tracking.WorktreeRecord]:
        nonlocal list_calls
        list_calls += 1
        return orig_list(path, copy_records=bool(kwargs.get("copy_records", True)))

    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_kw: tracking_dir)
    monkeypatch.setattr(tracking, "list_records", spy_list)
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: state_dir)
    monkeypatch.setattr(reclaim, "_lock_pids", lambda entry: [100 + int(entry.name[-1])])
    monkeypatch.setattr(sessions, "_is_process_alive", lambda _pid: True)
    monkeypatch.setattr(sessions, "_is_copilot_process", lambda _pid: True)
    monkeypatch.setattr(sessions, "_is_detached_session", lambda _entry: False)
    cwds = {"sess-1": str(wt_a), "sess-2": str(tmp_path / "elsewhere"), "sess-3": str(tmp_path / "unmatched")}
    monkeypatch.setattr(reclaim, "_session_cwd", lambda entry: cwds[entry.name])
    monkeypatch.setattr(reclaim, "homing_of", lambda _pid, _table: "mux")
    monkeypatch.setattr(locks, "process_start_time", lambda _pid: None)

    rows = reclaim_binding.resolve_bound_copilots(table={})
    assert list_calls == 1
    by_sid = {row["session_id"]: row["worktree_id"] for row in rows}
    assert by_sid == {"sess-1": "wt-a", "sess-2": "wt-b", "sess-3": None}


def test_charter_path_skips_resolve_for_absent_sidecar_but_blocks_symlink_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracking_dir = tmp_path / "worktrees"
    tracking_dir.mkdir()
    outside = tmp_path / "outside.charter"
    outside.write_text("charter_kind: standing\n", encoding="utf-8")

    resolves = 0
    orig_resolve = Path.resolve

    def spy_resolve(self: Path, strict: bool = False) -> Path:
        nonlocal resolves
        resolves += 1
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", spy_resolve)
    with config_cache.cached_load_config_scope():
        for idx in range(5):
            path = charter_metadata.charter_path(tracking_dir, f"wt-{idx}")
            assert path.name == f"wt-{idx}.charter"
    # Only tracking_dir itself resolved once inside the config-cache scope.
    assert resolves == 1

    # Existing symlink escaping tracking_dir must still be rejected.
    escape_link = tracking_dir / "wt-escape.charter"
    try:
        escape_link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable in this environment")
    with pytest.raises(ValueError, match="escaped"):
        charter_metadata.charter_path(tracking_dir, "wt-escape")


def test_update_reverse_maps_matches_full_rebuild_and_preserves_previous_snapshot() -> None:
    def _rec(
        wid: str,
        *,
        claims: tuple[str, ...] = (),
        caller: str | None = None,
        pair_id: str | None = None,
        owner_ref: str | None = None,
    ) -> tracking.WorktreeRecord:
        return tracking.WorktreeRecord(
            worktree_id=wid,
            branch=f"worktree/{wid}",
            worktree_path=f"/wt/{wid}",
            repo="proj",
            machine="m",
            platform="linux",
            started_at="2026-01-01T00:00:00",
            last_resumed_at="2026-01-01T00:00:00",
            resume_count=0,
            title=wid,
            status="active",
            completed_at=None,
            caller_worktree=caller,
            pair_id=pair_id,
            owner_ref=owner_ref,
            resources=[
                tracking.ResourceClaim(kind="worktree", ref=f"m/proj/{target}", state="active")
                for target in claims
            ],
        )

    initial = [
        _rec("wt-a", claims=("wt-b",), pair_id="p1"),
        _rec("wt-b", caller="wt-a", pair_id="p1", owner_ref="m/proj/wt-a"),
        _rec("wt-c", claims=("wt-b",)),
    ]
    repo = cfg.RepoConfig(anchor="/anchor", worktree_root="/wt", default_branch="main", remote="origin")
    snap = worktrees_incremental.build_snapshot(
        project="proj",
        generation="g1",
        revision=1,
        wire_platform="linux",
        repo=repo,
        records=initial,
        rows=[{"id": r.worktree_id} for r in initial],
        selection_rows={},
        state_map={},
        mux_map={},
        mux_observed=True,
        unobserved_mux_ids=set(),
        bare_orphan_wts=set(),
        bare_orphan_sessions={},
        bridge_live_wts=set(),
        bridge_live_locks={},
        session_state_dir_mtime_ns=None,
        known_bridge_dirs=frozenset(),
        active_claims_by_id={},
        claim_deps_by_id={},
        active_worktree_ids=set(),
        content_path_by_id={},
        record_heads={},
    )
    prior_claim_parents_b = set(snap.claim_parents["wt-b"])

    updated_records = {
        "wt-a": _rec("wt-a", claims=("wt-d",), pair_id="p1"),
        "wt-b": initial[1],
        "wt-d": _rec("wt-d", caller="wt-b", owner_ref="m/proj/wt-b"),
    }
    patched = worktrees_incremental._update_reverse_maps(
        "proj", snap, updated_records, frozenset({"wt-a", "wt-d"}), frozenset({"wt-c"}),
    )
    rebuilt = worktrees_incremental._rebuild_reverse_maps("proj", updated_records)
    assert patched == rebuilt
    # Previous snapshot's set was not mutated in place.
    assert snap.claim_parents["wt-b"] == prior_claim_parents_b


def test_pending_handoff_retire_requests_skips_logs_without_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbidden(*_a: object, **_kw: object) -> object:
        raise AssertionError("must not read handoff_trace or activity.jsonl without handoff candidates")

    monkeypatch.setattr(handoff_trace, "read_trace", _forbidden)
    monkeypatch.setattr(activity, "read_events", _forbidden)

    base = tracking.WorktreeRecord(
        worktree_id="wt-none",
        branch="worktree/wt-none",
        worktree_path="/wt/wt-none",
        repo="proj",
        machine="m",
        platform="linux",
        started_at="2026-01-01T00:00:00",
        last_resumed_at="2026-01-01T00:00:00",
        resume_count=0,
        title="No handoffs",
        status="finalized",
        completed_at="2026-01-02T00:00:00",
        handoffs=[
            tracking.SessionHandoff(
                ordinal=1, predecessor="s1", token="tok-1",
                opened_at="2026-01-01T00:00:00", state="cancelled", successor="s2",
            ),
            tracking.SessionHandoff(
                ordinal=2, predecessor="s1", token="tok-2",
                opened_at="2026-01-01T00:00:00", state="pending",
            ),
        ],
    )
    assert core._pending_handoff_retire_requests(base) == []


def test_session_catalog_uses_settled_session_dir_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_dir_cache.clear()
    entry = tmp_path / "sess-cat-1"
    entry.mkdir()
    (entry / "events.jsonl").write_text("", encoding="utf-8")
    ws = entry / "workspace.yaml"
    ws.write_text(
        "cwd: /repo/wt-1\nsummary: Untitled\ncreated_at: 2026-06-01T10:00:00Z\n",
        encoding="utf-8",
    )
    _settle(ws)
    _settle(entry)

    ws_parses = 0
    orig_parse = session_dir_cache._parse_workspace_yaml

    def spy_parse(path: Path) -> tuple[session_dir_cache.WorkspaceMetadata, bool]:
        nonlocal ws_parses
        ws_parses += 1
        return orig_parse(path)

    lock_scans = 0
    orig_locks = session_catalog._read_lock_pids_checked

    def spy_locks(path: Path) -> tuple[list[int], bool]:
        nonlocal lock_scans
        lock_scans += 1
        return orig_locks(path)

    monkeypatch.setattr(session_dir_cache, "_parse_workspace_yaml", spy_parse)
    monkeypatch.setattr(session_catalog, "_read_lock_pids_checked", spy_locks)

    obs1 = session_catalog._session_observation(entry)
    obs2 = session_catalog._session_observation(entry)
    assert obs1 == obs2 and obs1 is not None
    assert obs1["cwd"] == "/repo/wt-1"
    assert obs1["summary"] == "Untitled"
    assert ws_parses == 1

    assert session_catalog._session_live_pid(entry) is None
    assert session_catalog._session_live_pid(entry) is None
    assert lock_scans == 1
    session_dir_cache.clear()
