"""Regression tests for resident sweep and status-segment render hot-path optimizations."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import __main__ as monitor
from agent_worktrees import (
    config as cfg,
    record_cache,
    repos_registry_reader,
    status_bar_cli,
    status_monitor_presentation as presentation,
    tracking,
)
from agent_worktrees.worktrees_runtime import WorktreesRuntime


def _make_record(worktree_id: str, worktree_path: Path, *, project: str = "proj") -> tracking.WorktreeRecord:
    return tracking.WorktreeRecord(
        worktree_id=worktree_id,
        branch=f"worktree/{worktree_id}",
        worktree_path=str(worktree_path),
        repo=project,
        machine="host",
        platform="linux",
        started_at="2026-12-11T00:00:00",
        last_resumed_at="2026-12-11T00:00:00",
        resume_count=0,
        title=None,
        status="active",
        completed_at=None,
    )


def test_passive_presentation_snapshot_uses_in_memory_cache_and_falls_back_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    presentation.clear_presentation_cache()
    db_path = tmp_path / "worktrees-current.sqlite3"
    now = [100.0]
    runtime = WorktreesRuntime(db_path, now=lambda: now[0], freshness_bound=60.0)
    runtime.activate()

    wt_path = tmp_path / "wt-alpha"
    wt_path.mkdir()
    row = {"id": "alpha", "path": str(wt_path), "state": "wip", "title": "Alpha"}
    runtime.publish("proj", [row], observed_at=100.0, collected_from=100.0)
    rev = runtime.store.current_revision("proj")
    assert rev is not None

    # Populate matching incremental snapshot as the resident producer does.
    snap = SimpleNamespace(
        generation=runtime.store.generation,
        revision=rev,
        wire_platform=runtime.store.wire_platform,
        rows={"alpha": row},
        record_heads={},
    )
    runtime.incremental.put("proj", snap)  # type: ignore[arg-type]

    handle_calls: list[dict[str, Any]] = []
    orig_handle = runtime.handle

    def _spy_handle(payload: dict[str, Any]) -> dict[str, Any]:
        handle_calls.append(payload)
        return orig_handle(payload)

    monkeypatch.setattr(runtime, "handle", _spy_handle)

    first = presentation.passive_presentation_snapshot(runtime, "proj")
    second = presentation.passive_presentation_snapshot(runtime, "proj")
    assert isinstance(first, presentation._ComputedProject)
    assert first is second
    assert first.current is True
    assert first.by_id["alpha"] == row
    assert handle_calls == []
    assert len(presentation._presentation_cache) == 1

    # Advancing a project's revision must evict its obsolete cached snapshot.
    row_v2 = {**row, "title": "Alpha v2"}
    runtime.publish("proj", [row_v2], observed_at=101.0, collected_from=101.0)
    rev2 = runtime.store.current_revision("proj")
    assert rev2 is not None and rev2 != rev
    snap2 = SimpleNamespace(
        generation=runtime.store.generation,
        revision=rev2,
        wire_platform=runtime.store.wire_platform,
        rows={"alpha": row_v2},
        record_heads={},
    )
    runtime.incremental.put("proj", snap2)  # type: ignore[arg-type]
    third = presentation.passive_presentation_snapshot(runtime, "proj")
    assert isinstance(third, presentation._ComputedProject)
    assert third is not first
    assert third.by_id["alpha"]["title"] == "Alpha v2"
    assert len(presentation._presentation_cache) == 1
    assert handle_calls == []

    # Freshness expiry must fall back to runtime.handle rather than serving stale current=True.
    now[0] = 200.0
    fallback = presentation.passive_presentation_snapshot(runtime, "proj")
    assert isinstance(fallback, dict)
    assert len(handle_calls) == 1

    # Publication error must also fall back.
    now[0] = 110.0
    runtime.publication_failed("proj", RuntimeError("boom"))
    fallback_err = presentation.passive_presentation_snapshot(runtime, "proj")
    assert isinstance(fallback_err, dict)
    assert len(handle_calls) == 2


def test_find_record_for_path_uses_direct_lookup_without_listing_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracking_dir = tmp_path / "worktrees"
    tracking_dir.mkdir()
    wt_dir = tmp_path / "repos" / "alpha-1234"
    wt_dir.mkdir(parents=True)
    rec = _make_record("alpha-1234", wt_dir)
    tracking.save_record(rec, tracking_dir / "alpha-1234.yaml")
    other = _make_record("beta-5678", tmp_path / "repos" / "beta-5678")
    tracking.save_record(other, tracking_dir / "beta-5678.yaml")

    monkeypatch.setattr(cfg, "tracking_dir", lambda *a, **k: tracking_dir)
    scandir_calls = 0
    orig_list = record_cache.list_yaml_entries

    def _spy_entries(path: Path) -> list[tuple[Path, Any]]:
        nonlocal scandir_calls
        scandir_calls += 1
        return orig_list(path)

    monkeypatch.setattr(record_cache, "list_yaml_entries", _spy_entries)

    found = status_bar_cli._find_record_for_path(str(wt_dir))
    assert found is not None
    assert found.worktree_id == "alpha-1234"
    assert scandir_calls == 0

    # Non-matching directory basename falls back to the full directory scan.
    custom_dir = tmp_path / "repos" / "custom-alias"
    custom_dir.mkdir()
    custom_rec = _make_record("gamma-9999", custom_dir)
    tracking.save_record(custom_rec, tracking_dir / "gamma-9999.yaml")

    found_custom = status_bar_cli._find_record_for_path(str(custom_dir))
    assert found_custom is not None
    assert found_custom.worktree_id == "gamma-9999"
    assert scandir_calls == 1


def test_monitor_sweep_pending_handoff_uses_live_mux_map_without_spawning_has_mux_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracking_dir = tmp_path / "worktrees"
    tracking_dir.mkdir()
    wt_dead = tmp_path / "dead-1111"
    wt_live = tmp_path / "live-2222"
    wt_dead.mkdir()
    wt_live.mkdir()

    rec_dead = _make_record("dead-1111", wt_dead)
    rec_dead.handoffs = [
        tracking.SessionHandoff(
            ordinal=1, token="tok-dead", predecessor="s1", state="pending",
            opened_at="2026-12-11T00:00:00", live_cutover=True,
        ),
    ]
    tracking.save_record(rec_dead, tracking_dir / "dead-1111.yaml")

    rec_live = _make_record("live-2222", wt_live)
    rec_live.handoffs = [
        tracking.SessionHandoff(
            ordinal=1, token="tok-live", predecessor="s2", state="pending",
            opened_at="2026-12-11T00:00:00", live_cutover=True,
        ),
    ]
    tracking.save_record(rec_live, tracking_dir / "live-2222.yaml")

    monkeypatch.setattr(monitor, "_monitor_registry_dir", lambda: tmp_path / "registry")
    monkeypatch.setattr(monitor, "_monitor_list_sessions", lambda *a, **k: {"wt-live-2222": (1, "$1:100")})
    monkeypatch.setattr(monitor, "_status_monitor_recheck", lambda *a, **k: None)
    monkeypatch.setattr(monitor, "_wait_for_lifecycle_priority", lambda *a, **k: None)
    monkeypatch.setattr(cfg, "active_project", lambda: "proj")
    monkeypatch.setattr(cfg, "set_active_project", lambda *a, **k: None)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *a, **k: tracking_dir)
    monkeypatch.setattr(
        monitor, "_monitor_maybe_process_handoff_record",
        lambda rec, **k: processed.append(rec.worktree_id),
    )

    import subprocess

    orig_run = subprocess.run

    def _forbid_tmux_has_session(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, (list, tuple)) and len(cmd) >= 2 and cmd[1] == "has-session":
            pytest.fail("must not spawn tmux has-session when live mux listing is present")
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _forbid_tmux_has_session)
    processed: list[str] = []

    monitor._monitor_sweep(
        "tmux", "tok", "pref", set(),
        picker_projects=set(),
        roster_publisher=lambda: 0,
    )
    assert processed == ["live-2222"]


def test_repos_registry_reader_strict_duplicate_key_with_fast_loader(tmp_path: Path) -> None:
    dup_yaml = tmp_path / "repos.yaml"
    dup_yaml.write_text("schema_version: 1\nrepos:\n  a:\n    url: https://example.com/a\n  a:\n    url: https://example.com/b\n", encoding="utf-8")
    with pytest.raises(repos_registry_reader.RepositoryResolutionError, match="duplicate key"):
        repos_registry_reader.read_registry(dup_yaml, strict=True)

    valid_yaml = tmp_path / "valid.yaml"
    valid_yaml.write_text("schema_version: 1\nrepos:\n  demo:\n    url: https://example.com/demo\n", encoding="utf-8")
    reg = repos_registry_reader.read_registry(valid_yaml, strict=False)
    assert "demo" in reg.repos


def test_list_yaml_entries_case_sensitivity_by_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "a.yaml").write_text("worktree_id: a\n", encoding="utf-8")
    (tmp_path / "b.YAML").write_text("worktree_id: b\n", encoding="utf-8")
    (tmp_path / "c.Yaml").write_text("worktree_id: c\n", encoding="utf-8")
    (tmp_path / "ignore.txt").write_text("x\n", encoding="utf-8")

    monkeypatch.setattr(record_cache, "_is_windows", lambda: False)
    posix_names = [p.name for p, _st in record_cache.list_yaml_entries(tmp_path)]
    assert posix_names == ["a.yaml"]

    monkeypatch.setattr(record_cache, "_is_windows", lambda: True)
    nt_entries = record_cache.list_yaml_entries(tmp_path)
    assert [p.name for p, _st in nt_entries] == ["a.yaml", "b.YAML", "c.Yaml"]
    assert all(st is None for _p, st in nt_entries)
