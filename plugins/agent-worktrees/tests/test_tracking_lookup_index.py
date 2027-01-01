"""Tests for stat-validated cold tracking lookup index (#18037)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile

import pytest

from agent_worktrees import config as cfg, record_cache, tracking, tracking_lookup_index
from agent_worktrees.tracking import (
    SessionEntry,
    WorktreeRecord,
    find_worktree_id_by_cwd,
    find_worktree_id_by_session,
    load_record_by_id,
    retire_record,
    save_record,
)


def _record(
    wt_id: str,
    wt_path: str,
    *,
    status: tracking.WorktreeStatus = "active",
    sessions: list[str] | None = None,
    reaped_at: str | None = None,
) -> WorktreeRecord:
    return WorktreeRecord(
        worktree_id=wt_id,
        branch=f"worktree/{wt_id}",
        worktree_path=wt_path,
        repo="test-repo",
        machine="test-host",
        platform="windows",
        started_at="2026-12-01T10:00:00",
        last_resumed_at="2026-12-01T10:00:00",
        resume_count=0,
        title=None,
        status=status,
        completed_at="2026-12-02T10:00:00" if status in ("archived", "finalized") else None,
        reaped_at=reaped_at,
        sessions=[SessionEntry(sid, "2026-12-01T10:00:00") for sid in (sessions or ())],
    )


def test_cold_lookups_avoid_tombstone_yaml_parses_and_preserve_deepest_match_and_lineage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracking_dir = tmp_path / "proj" / "worktrees"
    tracking_dir.mkdir(parents=True)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_k: tracking_dir)
    monkeypatch.setattr(cfg, "project_dir", lambda _p=None: tmp_path / "proj")

    # Seed tombstones, active records, a nested custom-ID worktree, and an ambiguous session.
    for i in range(40):
        status: tracking.WorktreeStatus = "archived" if i < 20 else "finalized"
        save_record(
            _record(
                f"tomb-{i:03d}", f"/ws/tomb-{i:03d}",
                status=status, sessions=[f"tomb-sid-{i:03d}"], reaped_at="2026-12-03T00:00:00",
            ),
            tracking_dir / f"tomb-{i:03d}.yaml",
        )
    save_record(_record("outer-wt", "/ws/outer-wt", sessions=["sid-outer"]), tracking_dir / "outer-wt.yaml")
    save_record(
        _record("custom-nested", "/ws/outer-wt/sub/custom-dir", sessions=["sid-nested"]),
        tracking_dir / "custom-nested.yaml",
    )
    save_record(_record("dup-a", "/ws/dup-a", sessions=["sid-dup"]), tracking_dir / "dup-a.yaml")
    save_record(_record("dup-b", "/ws/dup-b", sessions=["sid-dup"]), tracking_dir / "dup-b.yaml")

    # First lookup builds the sibling index outside tracking_dir.
    record_cache.clear()
    assert find_worktree_id_by_cwd("/ws/outer-wt/sub/custom-dir/deep") == "custom-nested"
    idx_path = tracking_lookup_index.index_path_for(tracking_dir)
    assert idx_path.is_file()
    assert idx_path.parent != tracking_dir
    assert idx_path.name not in {item.name for item in tracking_dir.iterdir()}

    # Simulate a brand-new cold CLI process (empty record_cache + empty index memory cache).
    record_cache.clear()
    yaml_parse_calls: list[str] = []
    orig_uncached = tracking._load_record_uncached

    def _spy_uncached(path: Path) -> WorktreeRecord:
        yaml_parse_calls.append(path.name)
        return orig_uncached(path)

    monkeypatch.setattr(tracking, "_load_record_uncached", _spy_uncached)

    # All cold CWD and session queries hit the stat-validated index with ZERO YAML parses!
    assert find_worktree_id_by_cwd("/ws/outer-wt") == "outer-wt"
    assert find_worktree_id_by_cwd("/ws/outer-wt/other") == "outer-wt"
    assert find_worktree_id_by_cwd("/ws/outer-wt/sub/custom-dir/deep") == "custom-nested"
    assert find_worktree_id_by_cwd("/ws/tomb-005/sub") == "tomb-005"
    assert find_worktree_id_by_cwd("/ws/untracked") is None
    assert find_worktree_id_by_session("sid-nested") == "custom-nested"
    assert find_worktree_id_by_session("tomb-sid-010") == "tomb-010"
    assert find_worktree_id_by_session("sid-dup") is None
    assert find_worktree_id_by_session("sid-missing") is None
    assert yaml_parse_calls == []

    # Mutating ONE record re-parses ONLY that single YAML file on the next cold lookup!
    updated = load_record_by_id("outer-wt", tracking_path=tracking_dir)
    assert updated is not None
    updated.worktree_path = "/ws/outer-wt-moved"
    assert updated.sessions is not None
    updated.sessions.append(SessionEntry("sid-added", "2026-12-02T10:00:00"))
    yaml_parse_calls.clear()
    save_record(updated, tracking_dir / "outer-wt.yaml")
    yaml_parse_calls.clear()
    record_cache.clear()
    assert find_worktree_id_by_cwd("/ws/outer-wt-moved/a") == "outer-wt"
    assert find_worktree_id_by_session("sid-added") == "outer-wt"
    assert yaml_parse_calls == ["outer-wt.yaml"]

    # Deleting ONE record prunes it immediately without reparsing any other YAML file.
    yaml_parse_calls.clear()
    (tracking_dir / "dup-b.yaml").unlink()
    record_cache.clear()
    assert find_worktree_id_by_session("sid-dup") == "dup-a"
    assert yaml_parse_calls == []

    # Retiring an unpaired record keeps its archived tombstone & session lineage queryable!
    rec_nested = load_record_by_id("custom-nested", tracking_path=tracking_dir)
    assert rec_nested is not None
    assert retire_record(rec_nested, tracking_dir) is True
    record_cache.clear()
    assert find_worktree_id_by_session("sid-nested") == "custom-nested"
    tomb = load_record_by_id("custom-nested", tracking_path=tracking_dir)
    assert tomb is not None and tomb.status == "archived" and tomb.reaped_at is not None


def test_corrupt_oversized_malformed_and_readonly_index_degrade_safely(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracking_dir = tmp_path / "proj" / "worktrees"
    tracking_dir.mkdir(parents=True)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_k: tracking_dir)
    monkeypatch.setattr(cfg, "project_dir", lambda _p=None: tmp_path / "proj")

    save_record(_record("wt-ok", "/ws/wt-ok", sessions=["sid-ok"]), tracking_dir / "wt-ok.yaml")
    bad_file = tracking_dir / "wt-bad.yaml"
    bad_file.write_text(":::invalid: [yaml\n", encoding="utf-8")

    # 1. Corrupt index JSON (including deeply nested JSON raising RecursionError) rebuilds cleanly;
    # malformed YAML is skipped without caching failure.
    idx_path = tracking_lookup_index.index_path_for(tracking_dir)
    idx_path.write_text("[" * 5000 + "]" * 5000, encoding="utf-8")
    record_cache.clear()
    assert find_worktree_id_by_cwd("/ws/wt-ok/src") == "wt-ok"
    idx_path.write_text("{corrupt-json", encoding="utf-8")
    record_cache.clear()
    assert find_worktree_id_by_cwd("/ws/wt-ok/src") == "wt-ok"
    assert find_worktree_id_by_session("sid-ok") == "wt-ok"
    rebuilt = json.loads(idx_path.read_text(encoding="utf-8"))
    assert "wt-ok.yaml" in rebuilt["entries"] and "wt-bad.yaml" not in rebuilt["entries"]

    # 2. Repairing the previously malformed YAML is picked up immediately.
    bad_file.unlink()
    save_record(_record("wt-bad", "/ws/wt-bad", sessions=["sid-bad"]), bad_file)
    record_cache.clear()
    assert find_worktree_id_by_cwd("/ws/wt-bad") == "wt-bad"
    assert find_worktree_id_by_session("sid-bad") == "wt-bad"

    # 3. Wrong schema version or oversized index rebuilds cleanly.
    idx_path.write_text(json.dumps({"version": 999, "entries": {}}), encoding="utf-8")
    record_cache.clear()
    assert find_worktree_id_by_cwd("/ws/wt-ok") == "wt-ok"

    # 4. Read-only / unwritable index parent never breaks lookups AND retains in-memory
    # cache so repeated resident-process lookups parse unchanged YAML records ONLY ONCE!
    monkeypatch.setattr(tempfile, "mkstemp", lambda **_k: (_ for _ in ()).throw(PermissionError("ro")))
    idx_path.unlink()
    record_cache.clear()
    parse_calls: list[str] = []
    orig_uncached = tracking._load_record_uncached

    def _count_uncached(path: Path) -> WorktreeRecord:
        parse_calls.append(path.name)
        return orig_uncached(path)

    monkeypatch.setattr(tracking, "_load_record_uncached", _count_uncached)
    assert find_worktree_id_by_cwd("/ws/wt-ok") == "wt-ok"
    assert find_worktree_id_by_cwd("/ws/wt-ok/sub") == "wt-ok"
    assert find_worktree_id_by_session("sid-ok") == "wt-ok"
    assert not idx_path.exists()
    assert parse_calls == ["wt-bad.yaml", "wt-ok.yaml"]  # parsed once, never reparsed on repeated lookups!

    # 5. Monkeypatched tracking.list_records bypasses the index cleanly.
    monkeypatch.undo()
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_k: tracking_dir)
    monkeypatch.setattr(tracking, "list_records", lambda *_a, **_k: [_record("wt-mock", "/ws/mock", sessions=["sid-mock"])])
    assert find_worktree_id_by_cwd("/ws/mock/sub") == "wt-mock"
    assert find_worktree_id_by_session("sid-mock") == "wt-mock"


def test_same_size_same_mtime_replacement_and_inplace_edit_live_metadata_and_surrogate_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    tracking_dir = tmp_path / "proj" / "worktrees"
    tracking_dir.mkdir(parents=True)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_k: tracking_dir)
    monkeypatch.setattr(cfg, "project_dir", lambda _p=None: tmp_path / "proj")

    target = tracking_dir / "wt-swap.yaml"
    save_record(_record("wt-swap", "/ws/path-aaaa", sessions=["sid-aaaa"]), target)
    # Warm BOTH the lookup index AND record_cache on the old file.
    assert tracking.load_record(target).worktree_path == "/ws/path-aaaa"
    assert find_worktree_id_by_cwd("/ws/path-aaaa") == "wt-swap"
    old_st = target.stat()
    old_text = target.read_text(encoding="utf-8")

    # 1. Equal-size IN-PLACE edit that restores mtime (live OS ChangeTime / ctime catches it
    # WITHOUT manually modifying the stored index JSON!).
    time.sleep(0.02)
    inplace_text = old_text.replace("/ws/path-aaaa", "/ws/path-bbbb").replace("sid-aaaa", "sid-bbbb")
    assert len(inplace_text.encode("utf-8")) == len(old_text.encode("utf-8"))
    target.write_text(inplace_text, encoding="utf-8")
    os.utime(target, ns=(old_st.st_atime_ns, old_st.st_mtime_ns))
    tracking_lookup_index.clear_memory_cache()
    assert find_worktree_id_by_cwd("/ws/path-bbbb") == "wt-swap"
    assert find_worktree_id_by_session("sid-bbbb") == "wt-swap"
    record_cache.clear()
    assert find_worktree_id_by_cwd("/ws/path-bbbb") == "wt-swap"
    assert find_worktree_id_by_cwd("/ws/path-aaaa") is None

    # 2. Equal-size atomic os.replace that restores mtime while record_cache is WARM!
    assert tracking.load_record(target).worktree_path == "/ws/path-bbbb"
    time.sleep(0.02)
    replaced_text = inplace_text.replace("/ws/path-bbbb", "/ws/path-cccc").replace("sid-bbbb", "sid-cccc")
    assert len(replaced_text.encode("utf-8")) == len(inplace_text.encode("utf-8"))
    replacement = tracking_dir / "wt-swap.yaml.new"
    replacement.write_text(replaced_text, encoding="utf-8")
    os.utime(replacement, ns=(old_st.st_atime_ns, old_st.st_mtime_ns))
    os.replace(replacement, target)
    tracking_lookup_index.clear_memory_cache()
    assert find_worktree_id_by_cwd("/ws/path-cccc") == "wt-swap"
    assert find_worktree_id_by_session("sid-cccc") == "wt-swap"
    record_cache.clear()
    assert find_worktree_id_by_cwd("/ws/path-cccc") == "wt-swap"
    assert find_worktree_id_by_cwd("/ws/path-bbbb") is None

    # 3. Unprovable freshness stamp (None) bypasses cache instead of returning stale data.
    monkeypatch.setattr(tracking_lookup_index, "_stat_stamp", lambda *_a: None)
    assert find_worktree_id_by_cwd("/ws/path-cccc") == "wt-swap"
    monkeypatch.undo()

    # 4. Surrogate-escaped key in _save_index round-trips via ASCII escaping without raising UnicodeEncodeError.
    idx_path = tracking_lookup_index.index_path_for(tracking_dir)
    surr_entry = tracking_lookup_index.LookupEntry((1, 2, 3, 4), "wt-surr", "/ws/surr", ("sid-surr",))
    tracking_lookup_index._save_index(idx_path, {"wt-\udcff.yaml": surr_entry})
    loaded, existed = tracking_lookup_index._load_index(idx_path)
    assert existed is True and "wt-\udcff.yaml" in loaded


def test_symlink_index_is_never_followed_or_overwritten(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracking_dir = tmp_path / "proj" / "worktrees"
    tracking_dir.mkdir(parents=True)
    save_record(_record("wt-sym", "/ws/wt-sym", sessions=["sid-sym"]), tracking_dir / "wt-sym.yaml")
    victim = tmp_path / "victim.txt"
    victim.write_text("preserve-me", encoding="utf-8")
    idx_path = tracking_lookup_index.index_path_for(tracking_dir)
    try:
        os.symlink(victim, idx_path)
    except OSError:
        pytest.skip("symlinks unavailable in this environment")
    record_cache.clear()
    assert tracking_lookup_index.find_worktree_id_by_cwd(tracking_dir, "/ws/wt-sym") == "wt-sym"
    assert victim.read_text(encoding="utf-8") == "preserve-me"
