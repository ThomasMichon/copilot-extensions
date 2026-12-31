"""Tests for cross-project list inventory, binding annotation, and composable filters (#16128)."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from typing import Any

import pytest

from agent_worktrees import __main__ as m
from agent_worktrees import (
    config as cfg,
    current_roster_entry,
    list_cli,
    list_inventory,
    project_routing,
    repos,
    worktrees_client,
)
from agent_worktrees.worktrees_projection_index import ProjectionUnavailable


def _parse_list(*argv: str) -> Any:
    return m.build_parser().parse_args(["list", *argv])


def _sample_row(
    wid: str,
    *,
    repo: str = "alpha",
    started_at: str = "2026-09-01T10:00:00",
    binding_state: str = "bound-here",
    session_id: str | None = "sess-1",
    status: str = "active",
    closure_label: str = "MERGED",
    display_label: str | None = None,
    fresh_final: bool = False,
    state: str = "completed",
) -> dict[str, Any]:
    binding: dict[str, Any] = {"state": binding_state}
    if session_id is not None:
        binding["session_id"] = session_id
    return {
        "id": wid,
        "repo": repo,
        "status": status,
        "state": state,
        "started_at": started_at,
        "title": f"title-{wid}",
        "reciprocal_relation": {"version": 1, "binding": binding},
        "closure": {
            "label": closure_label,
            "closure": {"final": fresh_final},
            "display": {"label": display_label or closure_label},
        },
    }


def test_annotate_row_derives_agent_bound_and_head_session_id() -> None:
    bound = list_inventory.annotate_row(_sample_row("w1", binding_state="bound-here", session_id="s-1"))
    assert bound["agent_bound"] is True and bound["head_session_id"] == "s-1"

    handed = list_inventory.annotate_row(_sample_row("w2", binding_state="handed-off", session_id="s-old"))
    assert handed["agent_bound"] is True and handed["head_session_id"] == "s-old"

    unbound = list_inventory.annotate_row(_sample_row("w3", binding_state="unbound", session_id=None))
    assert unbound["agent_bound"] is False and unbound["head_session_id"] is None

    terminal = list_inventory.annotate_row(_sample_row("w4", binding_state="terminal", session_id="s-dead"))
    assert terminal["agent_bound"] is False and terminal["head_session_id"] is None

    bare = list_inventory.annotate_row({"id": "w5"})
    assert bare["agent_bound"] is False and bare["head_session_id"] is None


def test_composable_filters_and_chronological_sort_oldest_and_newest() -> None:
    rows = [
        _sample_row("w-active", started_at="2026-08-01T10:00:00", closure_label="ACTIVE", state="active"),
        _sample_row("w-final", started_at="2026-08-02T10:00:00", status="finalized", closure_label="FINAL", fresh_final=True),
        _sample_row("w-display-final", started_at="2026-08-03T10:00:00", status="finalized", closure_label="MERGED", display_label="FINAL"),
        # status=finalized yet closure=MERGED (e.g. held claims) MUST survive --not-final.
        _sample_row("w-fin-merged", started_at="2026-09-10T10:00:00+02:00", status="finalized", closure_label="MERGED"),
        _sample_row("w-older-tz", started_at="2026-09-10T07:30:00+00:00", closure_label="WIP", state="wip"),
        _sample_row("w-headless", started_at="2026-07-01T10:00:00", binding_state="unbound", session_id=None, closure_label="MERGED"),
        _sample_row("w-no-ts", started_at="", closure_label="CONVO", state="convo"),
    ]

    args_bound = _parse_list("--agent-bound", "--not-active", "--not-final", "--sort", "oldest", "--json")
    out_bound = list_inventory.apply_filters_and_sort(rows, args_bound)
    assert [r["id"] for r in out_bound] == ["w-older-tz", "w-fin-merged", "w-no-ts"]
    assert all(r["agent_bound"] is True for r in out_bound)

    args_newest = _parse_list("--agent-bound", "--not-active", "--not-final", "--sort", "newest", "--json")
    out_newest = list_inventory.apply_filters_and_sort(rows, args_newest)
    assert [r["id"] for r in out_newest] == ["w-fin-merged", "w-older-tz", "w-no-ts"]

    args_headless = _parse_list("--headless", "--not-active", "--not-final", "--json")
    out_headless = list_inventory.apply_filters_and_sort(rows, args_headless)
    assert [r["id"] for r in out_headless] == ["w-headless"]
    assert out_headless[0]["agent_bound"] is False


@pytest.mark.parametrize("argv", [
    ("--agent-bound", "--headless", "--json"),
    ("--follow", "--all-projects"),
    ("--follow", "--agent-bound"),
    ("--all-projects", "--stream"),
    ("--all-projects", "--refresh"),
    ("--all-projects", "--glance"),
    ("--glance", "--headless"),
    ("--glance", "--sort", "oldest"),
    ("--all-projects", "--codename", "foo-bar"),
    ("--all-projects", "--current", "--json"),
    ("--all-projects", "--passive", "--json"),
])
def test_invalid_inventory_flag_combinations_fail_closed(
    argv: tuple[str, ...], capfd: pytest.CaptureFixture[str],
) -> None:
    rc = list_cli.cmd_list(_parse_list(*argv))
    assert rc != 0
    capfd.readouterr()


def test_current_feed_early_entry_declines_inventory_flags() -> None:
    assert current_roster_entry.select_current_feed(
        ["--project", "alpha", "list", "--follow", "--agent-bound"]
    ) is None
    assert current_roster_entry.select_current_feed(
        ["--project", "alpha", "list", "--follow", "--all-projects"]
    ) is None


def test_project_routing_allows_list_all_projects_without_active_project() -> None:
    assert project_routing._is_no_project_invocation(["list", "--all-projects", "--json"]) is True
    assert project_routing._is_no_project_invocation(["list", "--json"]) is False


def test_all_projects_discovers_worktree_repos_combines_rows_and_isolates_errors(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    registry = repos.ReposRegistry(repos={
        "alpha": repos.RepoEntry(name="alpha", repo_class="worktree"),
        "beta-knowledge": repos.RepoEntry(name="beta-knowledge", repo_class="knowledge"),
        "ref-only": repos.RepoEntry(name="ref-only", repo_class="reference"),
        "single": repos.RepoEntry(name="single", repo_class="singleton"),
    })
    monkeypatch.setattr(repos, "read_registry", lambda **kw: registry)
    monkeypatch.setattr(repos, "_adopted_project_names", lambda: {"gamma"})

    assert list_inventory.discover_worktree_projects() == ["alpha", "beta-knowledge", "gamma"]

    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", "prior-proj")

    def _fake_read_current(request: dict[str, Any], *, recover: bool = False, **kw: Any) -> dict[str, Any]:
        proj = request["project"]
        if proj == "alpha":
            return {
                "projection": {"quality": "current"},
                "worktrees": [
                    _sample_row("a-new", repo="alpha", started_at="2026-09-05T10:00:00"),
                    _sample_row("a-final", repo="alpha", started_at="2026-08-01T10:00:00", closure_label="FINAL", fresh_final=True),
                ],
            }
        if proj == "beta-knowledge":
            raise ProjectionUnavailable("no saved roster")
        raise RuntimeError("boom-gamma")

    monkeypatch.setattr(worktrees_client, "read_current", _fake_read_current)
    monkeypatch.setattr(
        list_inventory,
        "_rows_from_tracking_fallback",
        lambda project, args: (
            [_sample_row("b-old", repo="beta-knowledge", started_at="2026-07-15T10:00:00")]
            if project == "beta-knowledge"
            else (_ for _ in ()).throw(RuntimeError("fallback-gamma"))
        ),
    )

    rc = list_cli.cmd_list(
        _parse_list("--all-projects", "--agent-bound", "--not-active", "--not-final", "--sort", "oldest", "--json")
    )
    assert rc == 0
    assert cfg.active_project() == "prior-proj"
    payload = json.loads(capfd.readouterr().out)
    assert payload["count"] == 2
    assert [w["id"] for w in payload["worktrees"]] == ["b-old", "a-new"]
    by_proj = {p["project"]: p for p in payload["projects"]}
    assert by_proj["alpha"] == {"project": "alpha", "status": "ok", "source": "resident", "count": 1, "total_count": 2}
    assert by_proj["beta-knowledge"] == {"project": "beta-knowledge", "status": "ok", "source": "tracking", "count": 1, "total_count": 1}
    assert by_proj["gamma"]["status"] == "error"

    # Text mode also renders cleanly without crashing.
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc_text = list_cli.cmd_list(
            _parse_list("--all-projects", "--agent-bound", "--not-active", "--not-final", "--sort", "oldest")
        )
    assert rc_text == 0
    text = buf.getvalue()
    assert "beta-knowledge" in text and "b-old" in text and "agent-bound" in text


def test_unclassified_session_lock_live_excluded_by_not_active() -> None:
    rows = [
        {
            "id": "w-live-unclassified",
            "session_lock_live": True,
            "reciprocal_relation": {"version": 1, "binding": {"state": "bound-here", "session_id": "s1"}},
        },
        {
            "id": "w-idle-unclassified",
            "session_lock_live": False,
            "reciprocal_relation": {"version": 1, "binding": {"state": "bound-here", "session_id": "s2"}},
        },
    ]
    out = list_inventory.apply_filters_and_sort(rows, _parse_list("--not-active", "--json"))
    assert [r["id"] for r in out] == ["w-idle-unclassified"]


def test_text_and_local_closure_align_for_dirty_finalized_and_settled_session_final(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import finalized_checkout, tracking, tracking_claims

    monkeypatch.setattr(finalized_checkout, "matches", lambda rec: rec.worktree_id == "wt-settled-final")

    # 1. Finalized record whose checkout became DIRTY -> NOT final (must survive --not-final).
    dirty_fin = tracking.WorktreeRecord(
        worktree_id="wt-dirty-fin", branch="worktree/wt-dirty-fin", worktree_path="/tmp/dirty",
        repo="p", machine="m", platform="wsl", started_at="2026-09-01T10:00:00",
        last_resumed_at="2026-09-01T10:00:00", resume_count=0, title=None,
        status="finalized", completed_at="2026-09-01T11:00:00", git_state="dirty",
    )
    # 2. Finalized record with current finalized_checkout and settled at-rest session claim -> display FINAL (excluded by --not-final).
    settled_fin = tracking.WorktreeRecord(
        worktree_id="wt-settled-final", branch="worktree/wt-settled-final", worktree_path="/tmp/fin",
        repo="p", machine="m", platform="wsl", started_at="2026-09-02T10:00:00",
        last_resumed_at="2026-09-02T10:00:00", resume_count=0, title=None,
        status="finalized", completed_at="2026-09-02T11:00:00", git_state="completed",
        finalized_checkout={"head": "a" * 40, "branch": "worktree/wt-settled-final"},
        resources=[
            tracking_claims.ResourceClaim(kind="session", ref="m/p/wt-settled-final#s1", state="at-rest"),
        ],
    )

    text_kept = list_inventory.filter_and_sort_records(
        [dirty_fin, settled_fin], _parse_list("--not-final"),
    )
    assert [r.worktree_id for r in text_kept] == ["wt-dirty-fin"]

    # Local closure attachment for JSON fallback produces the exact same verdict.
    row_dirty: dict[str, Any] = {"id": "wt-dirty-fin", "state": "dirty", "dirty": 1}
    row_settled: dict[str, Any] = {"id": "wt-settled-final", "state": "completed", "dirty": 0}
    list_inventory.attach_local_closure(row_dirty, dirty_fin)
    list_inventory.attach_local_closure(row_settled, settled_fin)
    json_kept = list_inventory.apply_filters_and_sort(
        [row_dirty, row_settled], _parse_list("--not-final", "--json"),
    )
    assert [r["id"] for r in json_kept] == ["wt-dirty-fin"]


def test_legacy_stream_rejects_inventory_transforms(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(list_cli, "_status_monitor_enabled", lambda: False)
    monkeypatch.setattr(list_cli, "_list_records_for_args", lambda args: [])
    rc = list_cli.cmd_list(_parse_list("--stream", "--profile-assignment-history", "--agent-bound"))
    assert rc != 0
    assert "legacy --stream" in capfd.readouterr().out


def test_all_projects_text_reports_failed_projects_and_fails_when_all_fail(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(list_inventory, "discover_worktree_projects", lambda: ["p1", "p2"])
    monkeypatch.setattr(
        list_inventory,
        "_read_project_rows",
        lambda project, args: (_ for _ in ()).throw(RuntimeError(f"cannot read {project}")),
    )
    rc = list_cli.cmd_list(_parse_list("--all-projects"))
    assert rc == 1
    captured = capfd.readouterr()
    combined = captured.out + captured.err
    assert "cannot read p1" in combined and "cannot read p2" in combined
    assert "All project reads failed" in combined


def test_cached_not_final_bypasses_closureless_cache_avoids_live_git_and_expires_bound_live(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import finalized_checkout, list_cache, tracking

    # 1. allow_git_probe=False must never call finalized_checkout.matches (no live git status).
    monkeypatch.setattr(
        finalized_checkout, "matches",
        lambda _rec: pytest.fail("cache-only path must not invoke live git status"),
    )
    stamped_fin = tracking.WorktreeRecord(
        worktree_id="wt-fin", branch="worktree/wt-fin", worktree_path="/tmp/fin",
        repo="p", machine="m", platform="wsl", started_at="2026-09-01T10:00:00",
        last_resumed_at="2026-09-01T10:00:00", resume_count=0, title=None,
        status="finalized", completed_at="2026-09-01T11:00:00", git_state="completed",
        finalized_checkout={"head": "a" * 40, "branch": "worktree/wt-fin"},
    )
    row_cached: dict[str, Any] = {"id": "wt-fin", "state": "completed", "dirty": 0}
    list_inventory.attach_local_closure(row_cached, stamped_fin, allow_git_probe=False)
    assert list_inventory.apply_filters_and_sort([row_cached], _parse_list("--not-final", "--json")) == []

    # 2. Text --not-active honors 600s freshness on bound_live (expired positive hint is retained).
    stale_rec = tracking.WorktreeRecord(
        worktree_id="wt-stale-hint", branch="worktree/wt-stale-hint", worktree_path="/tmp/stale",
        repo="p", machine="m", platform="wsl", started_at="2026-09-01T10:00:00",
        last_resumed_at="2026-09-01T10:00:00", resume_count=0, title=None,
        status="active", completed_at=None, git_state="completed",
        bound_live=True, bound_live_at="2020-01-01T00:00:00",
    )
    kept = list_inventory.filter_and_sort_records([stale_rec], _parse_list("--not-active"))
    assert [r.worktree_id for r in kept] == ["wt-stale-hint"]

    # 3. Consecutive --not-final calls bypass a closure-less cache entry instead of leaking FINAL rows.
    monkeypatch.setattr(list_cli, "_status_monitor_enabled", lambda: False)
    monkeypatch.setattr(cfg, "project_name", lambda: "p")
    monkeypatch.setattr(list_cache, "note_demand", lambda *a, **k: None)
    monkeypatch.setattr(list_cache, "write", lambda *a, **k: None)
    monkeypatch.setattr(list_cache, "read_fresh", lambda _k: {"worktrees": [{"id": "wt-fin", "status": "finalized"}]})
    monkeypatch.setattr(list_cli, "_list_records_for_args", lambda _a: [stamped_fin])
    monkeypatch.setattr(
        list_cli, "_build_list_json_payload",
        lambda _a, _r: {"worktrees": [{"id": "wt-fin", "status": "finalized", "state": "completed", "dirty": 0}]},
    )
    monkeypatch.setattr(finalized_checkout, "matches", lambda _rec: True)
    args = _parse_list("--json", "--profile-assignment-history", "--not-final")
    assert list_cli.cmd_list(args) == 0
    assert json.loads(capfd.readouterr().out)["worktrees"] == []
    assert list_cli.cmd_list(args) == 0
    assert json.loads(capfd.readouterr().out)["worktrees"] == []


def test_emit_current_json_and_stream_rows_round_trip_through_validate_result(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import list_cache, worktrees_client, worktrees_projection, worktrees_runtime
    from agent_worktrees.worktrees_projection_index import ProjectionUnavailable

    platform = cfg.detect_platform()
    raw_rows = [
        {
            "id": "wt-bound",
            "platform": platform,
            "checkout_present": True,
            "status": "active",
            "reciprocal_relation": {
                "binding": {"state": "bound-here", "session_id": "sid-bound-1"},
            },
        },
        {
            "id": "wt-headless",
            "platform": platform,
            "checkout_present": True,
            "status": "active",
            "reciprocal_relation": {
                "binding": {"state": "unbound"},
            },
        },
    ]
    projection_head: dict[str, Any] = {
        "quality": "current",
        "schema_version": worktrees_projection.SCHEMA_VERSION,
        "generation": "a" * 32,
        "revision": 3,
        "observed_at": 1700000000.0,
        "roster_count": len(raw_rows),
        "selected_count": len(raw_rows),
    }
    base_result: dict[str, Any] = {
        "ok": True,
        "contract_version": worktrees_runtime.CONTRACT_VERSION,
        "projection": projection_head,
        "worktrees": raw_rows,
    }
    captured_requests: list[dict[str, Any]] = []

    def fake_read_current(request: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        captured_requests.append(dict(request))
        return {
            **base_result,
            "projection": dict(projection_head),
            "worktrees": [dict(r) for r in raw_rows],
        }

    monkeypatch.setattr(cfg, "project_name", lambda: "proj-a")
    monkeypatch.setattr(list_cache, "note_demand", lambda *a, **k: None)
    monkeypatch.setattr(worktrees_client, "read_current", fake_read_current)

    # 1. list --current --json round-trip
    json_args = _parse_list("--current", "--json")
    assert worktrees_client.emit_current(json_args) == 0
    emitted_json = json.loads(capfd.readouterr().out)
    validated_json = worktrees_client.validate_result(emitted_json, captured_requests[-1])
    assert [(r["id"], r["agent_bound"], r["head_session_id"]) for r in validated_json["worktrees"]] == [
        ("wt-bound", True, "sid-bound-1"),
        ("wt-headless", False, None),
    ]

    # 2. one-shot list --current --stream round-trip
    stream_args = _parse_list("--current", "--stream")
    assert worktrees_client.emit_current(stream_args) == 0
    frames = [json.loads(line) for line in capfd.readouterr().out.splitlines() if line.strip()]
    begin_frame = frames[0]
    row_frames = [frame["wt"] for frame in frames if frame.get("type") == "worktree"]
    done_frame = frames[-1]
    assert begin_frame["type"] == "begin" and done_frame["type"] == "done"
    for row in row_frames:
        worktrees_projection._encode_row(row)
    reconstructed = {
        "ok": True,
        "contract_version": begin_frame["contract_version"],
        "projection": done_frame["projection"],
        "worktrees": row_frames,
    }
    validated_stream = worktrees_client.validate_result(reconstructed, captured_requests[-1])
    assert [(r["id"], r["agent_bound"], r["head_session_id"]) for r in validated_stream["worktrees"]] == [
        ("wt-bound", True, "sid-bound-1"),
        ("wt-headless", False, None),
    ]

    # 3. Filtered full-roster list --current --all --include-other-platforms --agent-bound --json
    filtered_json_args = _parse_list(
        "--current", "--all", "--include-other-platforms", "--agent-bound", "--json",
    )
    assert worktrees_client.emit_current(filtered_json_args) == 0
    emitted_filtered = json.loads(capfd.readouterr().out)
    assert emitted_filtered["projection"]["roster_count"] == 2
    assert emitted_filtered["projection"]["selected_count"] == 1
    assert emitted_filtered["inventory_selection"] == {
        "agent_bound": True,
        "headless": False,
        "not_active": False,
        "not_final": False,
        "sort": None,
    }
    # Resident-style unfiltered request rejects unexpected inventory_selection.
    with pytest.raises(ProjectionUnavailable, match="inventory_selection"):
        worktrees_client.validate_result(emitted_filtered, captured_requests[-1])
    validated_filtered = worktrees_client.validate_result(
        emitted_filtered,
        captured_requests[-1],
        inventory_selection=emitted_filtered["inventory_selection"],
    )
    assert [r["id"] for r in validated_filtered["worktrees"]] == ["wt-bound"]

    # 4. Filtered full-roster one-shot --stream round-trip
    filtered_stream_args = _parse_list(
        "--current", "--all", "--include-other-platforms", "--agent-bound", "--stream",
    )
    assert worktrees_client.emit_current(filtered_stream_args) == 0
    filtered_frames = [
        json.loads(line) for line in capfd.readouterr().out.splitlines() if line.strip()
    ]
    f_begin = filtered_frames[0]
    f_rows = [frame["wt"] for frame in filtered_frames if frame.get("type") == "worktree"]
    f_done = filtered_frames[-1]
    assert f_begin["inventory_selection"] == emitted_filtered["inventory_selection"]
    reconstructed_filtered = {
        "ok": True,
        "contract_version": f_begin["contract_version"],
        "projection": f_done["projection"],
        "inventory_selection": f_begin["inventory_selection"],
        "worktrees": f_rows,
    }
    validated_f_stream = worktrees_client.validate_result(
        reconstructed_filtered,
        captured_requests[-1],
        inventory_selection=f_begin["inventory_selection"],
    )
    assert [r["id"] for r in validated_f_stream["worktrees"]] == ["wt-bound"]

