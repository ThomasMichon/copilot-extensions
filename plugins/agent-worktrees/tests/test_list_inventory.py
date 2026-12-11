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
    ("--all-projects", "--codename", "foo-bar"),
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
