"""Regression tests for resident sweep and status-segment render hot-path optimizations."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import loop_governance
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
    monkeypatch.setattr(loop_governance, "recheck_status_monitor", lambda *a, **k: None)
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
    assert all(st is not None for _p, st in nt_entries)


def _git_init_commit(repo: Path, branch: str = "main") -> str:
    import subprocess as _sp

    def _run(*args: str) -> str:
        res = _sp.run(
            ["git", "-c", "user.email=t@example.com", "-c", "user.name=Test", *args],
            cwd=str(repo), check=True, capture_output=True, text=True,
        )
        return res.stdout.strip()

    repo.mkdir(parents=True, exist_ok=True)
    _run("init", "-b", branch)
    _run("commit", "--allow-empty", "-m", "init")
    return _run("rev-parse", "HEAD")


def test_packed_refs_stat_cache_and_replace_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import time as _time
    from agent_worktrees import git_classification_memo as memo

    memo.clear()
    common = tmp_path / "common"
    common.mkdir()
    oid = "a" * 40
    packed_path = common / "packed-refs"
    packed_path.write_text(f"# pack-refs\n{oid} refs/heads/main\n", encoding="utf-8")
    real_time_ns = _time.time_ns
    future_ns = real_time_ns() + 10_000_000_000
    monkeypatch.setattr(_time, "time_ns", lambda: future_ns)

    entry1 = memo._packed_refs_entry(common)
    assert entry1 is not None
    refs1, has_replace1 = entry1
    assert refs1.get("refs/heads/main") == oid
    assert has_replace1 is False

    # On POSIX, settled cache hit must not reopen packed-refs.
    if os.name != "nt":
        real_open = open
        opens: list[str] = []

        def _spy_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            if os.fspath(file).endswith("packed-refs"):
                opens.append(os.fspath(file))
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr("builtins.open", _spy_open)
        entry2 = memo._packed_refs_entry(common)
        assert entry2 is not None and entry2[0] is refs1 and entry2[1] is False
        assert opens == []
        monkeypatch.setattr("builtins.open", real_open)

    # Modifying packed-refs with a refs/replace/ entry invalidates cache and sets has_replace.
    packed_path.write_text(
        f"{oid} refs/heads/main\n{oid} refs/replace/{oid}\n", encoding="utf-8",
    )
    future_ns = real_time_ns() + 20_000_000_000
    entry3 = memo._packed_refs_entry(common)
    assert entry3 is not None and entry3[1] is True

    # Deleting packed-refs evicts cache and returns empty mapping.
    packed_path.unlink()
    entry4 = memo._packed_refs_entry(common)
    assert entry4 is not None and len(entry4[0]) == 0 and entry4[1] is False


def test_current_branch_file_probe_skips_git_spawn_and_handles_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess as _sp
    from agent_worktrees import git_classification_memo as memo, git_ops

    memo.clear()
    repo = tmp_path / "repo"
    oid = _git_init_commit(repo, branch="feature/fast")

    spawns: list[Any] = []
    orig_run = _sp.run

    def _forbid_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        spawns.append(cmd)
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(_sp, "run", _forbid_run)
    assert git_ops._get_current_branch_safe(repo) == "feature/fast"
    assert spawns == []

    # Detached HEAD also resolves without spawning git.
    (repo / ".git" / "HEAD").write_text(f"{oid}\n", encoding="utf-8")
    assert git_ops._get_current_branch_safe(repo) is None
    assert spawns == []

    # Unborn branch falls back to git rev-parse (returning None cleanly).
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    orig_run(["git", "init", "-b", "unborn-branch"], cwd=str(unborn), check=True, capture_output=True)
    assert git_ops._get_current_branch_safe(unborn) is None
    assert len(spawns) == 1

    # GIT_DIR override disables the file probe and falls back to git.
    spawns.clear()
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/feature/fast\n", encoding="utf-8")
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    assert git_ops._get_current_branch_safe(repo) == "feature/fast"
    assert len(spawns) == 1
    monkeypatch.delenv("GIT_DIR")

    # Branch/tag name collisions (loose and packed) must defer to git ("heads/release").
    colliding = tmp_path / "colliding"
    c_oid = _git_init_commit(colliding, branch="release")
    (colliding / ".git" / "refs" / "tags" / "release").write_text(f"{c_oid}\n", encoding="utf-8")
    assert memo.read_current_branch(colliding) == (False, None)
    spawns.clear()
    assert git_ops._get_current_branch_safe(colliding) == "heads/release"
    assert len(spawns) == 1

    # Packed tag collision: remove loose tag and place it in packed-refs.
    (colliding / ".git" / "refs" / "tags" / "release").unlink()
    (colliding / ".git" / "packed-refs").write_text(f"{c_oid} refs/tags/release\n", encoding="utf-8")
    memo.clear()
    assert memo.read_current_branch(colliding) == (False, None)
    spawns.clear()
    assert git_ops._get_current_branch_safe(colliding) == "heads/release"
    assert len(spawns) == 1

    # Ref-prefix directory (branch "release" + tag "release/v1") is not a collision:
    # refs/tags/release is a directory, so read_current_branch still resolves locally.
    (colliding / ".git" / "packed-refs").unlink()
    tag_prefix = colliding / ".git" / "refs" / "tags" / "release"
    tag_prefix.mkdir()
    (tag_prefix / "v1").write_text(f"{c_oid}\n", encoding="utf-8")
    memo.clear()
    spawns.clear()
    assert memo.read_current_branch(colliding) == (True, "release")
    assert git_ops._get_current_branch_safe(colliding) == "release"
    assert spawns == []

    # Filesystem-symlink HEAD (core.preferSymlinkRefs) must defer to git, never report detached.
    import os as _os

    if _os.name != "nt":
        sym_repo = tmp_path / "sym-head"
        _git_init_commit(sym_repo, branch="feature/sym")
        head_file = sym_repo / ".git" / "HEAD"
        head_file.unlink()
        _os.symlink("refs/heads/feature/sym", head_file)
        assert memo.read_current_branch(sym_repo) == (False, None)
        spawns.clear()
        assert git_ops._get_current_branch_safe(sym_repo) == "feature/sym"
        assert len(spawns) == 1

        # Symlinked branch target shadowed by a stale packed ref must defer to git,
        # never fall through to the packed entry and return the alias name.
        sym_target_repo = tmp_path / "sym-branch-target"
        s_oid = _git_init_commit(sym_target_repo, branch="main")
        (sym_target_repo / ".git" / "packed-refs").write_text(
            f"{s_oid} refs/heads/alias\n", encoding="utf-8",
        )
        alias_ref = sym_target_repo / ".git" / "refs" / "heads" / "alias"
        _os.symlink("refs/heads/main", alias_ref)
        (sym_target_repo / ".git" / "HEAD").write_text(
            "ref: refs/heads/alias\n", encoding="utf-8",
        )
        memo.clear()
        assert memo.read_current_branch(sym_target_repo) == (False, None)
        spawns.clear()
        assert git_ops._get_current_branch_safe(sym_target_repo) == "main"
        assert len(spawns) == 1


def test_resolve_remote_default_branch_local_avoids_git_spawn_and_preserves_allow_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess as _sp
    from agent_worktrees import git_classification_memo as memo

    memo.clear()
    repo = tmp_path / "repo"
    oid = _git_init_commit(repo, branch="main")
    remotes_dir = repo / ".git" / "refs" / "remotes" / "origin"
    remotes_dir.mkdir(parents=True)
    (remotes_dir / "master").write_text(f"{oid}\n", encoding="utf-8")
    (remotes_dir / "HEAD").write_text("ref: refs/remotes/origin/master\n", encoding="utf-8")

    spawns: list[Any] = []
    orig_run = _sp.run

    def _spy_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        spawns.append(cmd)
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(_sp, "run", _spy_run)
    assert status_bar_cli._resolve_remote_default_branch(
        str(repo), "origin", config_default="master", allow_remote=False,
    ) == "master"
    assert status_bar_cli._resolve_remote_default_branch(
        str(repo), "origin", config_default=None, allow_remote=False,
    ) == "master"
    assert spawns == []

    # Without origin/HEAD, allow_remote=False uses local main/master without git;
    # allow_remote=True must NOT short-circuit before ls-remote.
    (remotes_dir / "HEAD").unlink()
    assert status_bar_cli._resolve_remote_default_branch(
        str(repo), "origin", config_default=None, allow_remote=False,
    ) == "master"
    assert spawns == []

    # Exercise wrapper end-to-end with allow_remote=True, origin/HEAD absent,
    # a local conventional candidate (origin/master), and remote default "trunk".
    remote_bare = tmp_path / "remote-trunk.git"
    orig_run(["git", "init", "--bare", "-b", "trunk", str(remote_bare)], check=True, capture_output=True)
    seed = tmp_path / "seed-trunk"
    _git_init_commit(seed, branch="trunk")
    orig_run(["git", "remote", "add", "origin", str(remote_bare)], cwd=str(seed), check=True, capture_output=True)
    orig_run(["git", "push", "origin", "trunk"], cwd=str(seed), check=True, capture_output=True)
    orig_run(["git", "branch", "master"], cwd=str(seed), check=True, capture_output=True)
    orig_run(["git", "push", "origin", "master"], cwd=str(seed), check=True, capture_output=True)
    clone = tmp_path / "clone-trunk"
    orig_run(["git", "clone", str(remote_bare), str(clone)], check=True, capture_output=True)
    orig_run(["git", "symbolic-ref", "--delete", "refs/remotes/origin/HEAD"], cwd=str(clone), check=True, capture_output=True)
    memo.clear()
    spawns.clear()
    assert status_bar_cli._resolve_remote_default_branch(
        str(clone), "origin", config_default=None, allow_remote=True,
    ) == "trunk"
    assert any(
        isinstance(cmd, (list, tuple)) and "ls-remote" in cmd for cmd in spawns
    ), spawns

    # Chained symbolic ref (origin/HEAD -> origin/alias -> origin/main) must defer to git.
    (remotes_dir / "main").write_text(f"{oid}\n", encoding="utf-8")
    (remotes_dir / "alias").write_text("ref: refs/remotes/origin/main\n", encoding="utf-8")
    (remotes_dir / "HEAD").write_text("ref: refs/remotes/origin/alias\n", encoding="utf-8")
    assert memo.resolve_remote_default_branch_local(
        repo, "origin", config_default=None, check_candidates=True,
    ) == (False, None)
    spawns.clear()
    assert status_bar_cli._resolve_remote_default_branch(
        str(repo), "origin", config_default=None, allow_remote=False,
    ) == "main"
    assert len(spawns) >= 1

    # Filesystem-symlink origin/HEAD must also defer to git.
    import os as _os

    if _os.name != "nt":
        (remotes_dir / "HEAD").unlink()
        _os.symlink("main", remotes_dir / "HEAD")
        assert memo.resolve_remote_default_branch_local(
            repo, "origin", config_default=None, check_candidates=True,
        ) == (False, None)


def test_find_record_for_path_zero_copy_and_persist_title_does_not_mutate_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import copy as _copy
    from agent_worktrees import sessions

    tracking_dir = tmp_path / "worktrees"
    tracking_dir.mkdir()
    wt_dir = tmp_path / "repos" / "zeta-4242"
    wt_dir.mkdir(parents=True)
    rec = _make_record("zeta-4242", wt_dir)
    yaml_path = tracking_dir / "zeta-4242.yaml"
    tracking.save_record(rec, yaml_path)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *a, **k: tracking_dir)

    # Warm the record cache once.
    warm = status_bar_cli._find_record_for_path(str(wt_dir), copy_result=False)
    assert warm is not None

    deepcopy_calls = 0
    orig_deepcopy = _copy.deepcopy

    def _spy_deepcopy(x: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal deepcopy_calls
        deepcopy_calls += 1
        return orig_deepcopy(x, *args, **kwargs)

    monkeypatch.setattr(_copy, "deepcopy", _spy_deepcopy)
    ro1 = status_bar_cli._find_record_for_path(str(wt_dir), copy_result=False)
    assert ro1 is not None
    assert deepcopy_calls == 0

    ctx = sessions.SessionContext(
        latest_summary={sessions._normalize_path(str(wt_dir)): "Persisted Title"},
    )
    status_bar_cli._persist_segment_title(ro1, str(wt_dir), ctx)
    # Cached read-only record passed in must not have been mutated in place.
    assert ro1.title is None
    reloaded = tracking.load_record(yaml_path)
    assert reloaded.title == "Persisted Title"

    # Replacing the YAML with a successor worktree incarnation (new creation_nonce)
    # between observation and persistence must not overwrite the successor's title.
    successor = _make_record("zeta-4242", wt_dir)
    successor.creation_nonce = "successor-nonce-999"
    successor.title = "Successor Title"
    tracking.save_record(successor, yaml_path)
    stale_ctx = sessions.SessionContext(
        latest_summary={sessions._normalize_path(str(wt_dir)): "Stale Predecessor Summary"},
    )
    status_bar_cli._persist_segment_title(ro1, str(wt_dir), stale_ctx)
    assert tracking.load_record(yaml_path).title == "Successor Title"

