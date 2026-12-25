"""Tests for single-scandir session inspection and stat-validated caches."""

from __future__ import annotations

import builtins
import json
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import (
    claimant,
    config as cfg,
    config_cache,
    reclaim,
    session_dir_cache,
    sessions,
    sessions_messages,
    tracking,
)


def _settle(path: Path, age_seconds: float = 5.0) -> None:
    """Backdate a file's mtime past the racy-mtime guard."""
    past = time.time() - age_seconds
    os.utime(path, (past, past))


@pytest.fixture(autouse=True)
def _clean_cache() -> Iterator[None]:
    session_dir_cache.clear()
    yield
    session_dir_cache.clear()


def test_workspace_metadata_reuses_settled_file_without_reopening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "workspace.yaml"
    ws.write_text(
        "cwd: /repo/wt\nupdated_at: '2026-12-09T01:00:00Z'\nsummary: Trim monitor sweep\n",
        encoding="utf-8",
    )
    _settle(ws)

    first = session_dir_cache.read_workspace_metadata(ws)
    assert first is not None
    assert first.has_mapping is True
    assert first.cwd == "/repo/wt"
    assert first.updated_at == "2026-12-09T01:00:00Z"
    assert first.display_text == "Trim monitor sweep"

    opens = 0
    real_open = builtins.open

    def counting_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal opens
        if Path(os.fsdecode(file)) == ws:
            opens += 1
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)
    second = session_dir_cache.read_workspace_metadata(ws)
    assert second == first
    assert opens == 0


def test_workspace_metadata_caches_when_dirent_stat_lacks_inode_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "workspace.yaml"
    ws.write_text("cwd: /repo/win\nsummary: Win\n", encoding="utf-8")
    _settle(ws)
    real_st = os.stat(ws)
    win_dirent_st: Any = type("WinDirEntStat", (), {
        "st_ino": 0, "st_dev": 0, "st_size": real_st.st_size,
        "st_mtime_ns": real_st.st_mtime_ns, "st_ctime_ns": real_st.st_ctime_ns,
    })()
    monkeypatch.setattr(os, "name", "nt")
    first = session_dir_cache.read_workspace_metadata(ws, stat_result=win_dirent_st)
    assert first is not None and first.cwd == "/repo/win"

    opens = 0
    real_open = builtins.open

    def counting_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal opens
        if Path(os.fsdecode(file)) == ws:
            opens += 1
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)
    second = session_dir_cache.read_workspace_metadata(ws, stat_result=win_dirent_st)
    assert second == first
    assert opens == 0


def test_workspace_metadata_racy_mtime_always_rereads_same_size_overwrite(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "workspace.yaml"
    ws.write_text("cwd: /repo/aaa\nsummary: aaa\n", encoding="utf-8")
    first = session_dir_cache.read_workspace_metadata(ws)
    assert first is not None and first.cwd == "/repo/aaa"

    # Immediate same-size in-place overwrite within the racy-mtime window.
    ws.write_text("cwd: /repo/bbb\nsummary: bbb\n", encoding="utf-8")
    second = session_dir_cache.read_workspace_metadata(ws)
    assert second is not None and second.cwd == "/repo/bbb"
    assert second.display_text == "bbb"


def test_workspace_metadata_invalidates_on_modify_replace_and_delete(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "workspace.yaml"
    ws.write_text("cwd: /repo/one\nsummary: one\n", encoding="utf-8")
    _settle(ws)
    assert session_dir_cache.read_workspace_metadata(ws) == session_dir_cache.WorkspaceMetadata(
        has_mapping=True, cwd="/repo/one", updated_at="", display_text="one",
        started_at_raw="", raw_summary="one",
    )

    replacement = tmp_path / "workspace.yaml.tmp"
    replacement.write_text("cwd: /repo/two-replaced\nname: fallback title\n", encoding="utf-8")
    _settle(replacement, age_seconds=4.0)
    replacement.replace(ws)
    updated = session_dir_cache.read_workspace_metadata(ws)
    assert updated is not None
    assert updated.cwd == "/repo/two-replaced"
    assert updated.display_text == "fallback title"

    ws.unlink()
    assert session_dir_cache.read_workspace_metadata(ws) is None


def test_scan_session_dir_handles_missing_regular_file_and_dangling_symlinks(
    tmp_path: Path,
) -> None:
    assert session_dir_cache.scan_session_dir(tmp_path / "missing") is None
    reg = tmp_path / "not-a-dir"
    reg.write_text("x", encoding="utf-8")
    assert session_dir_cache.scan_session_dir(reg) is None

    sdir = tmp_path / "sess-1"
    sdir.mkdir()
    try:
        (sdir / ".detached").symlink_to(tmp_path / "nonexistent-target")
        (sdir / "workspace.yaml").symlink_to(tmp_path / "nonexistent-ws")
        (sdir / "events.jsonl").symlink_to(tmp_path / "nonexistent-events")
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    listing = session_dir_cache.scan_session_dir(sdir)
    assert listing is not None
    assert listing.detached is False
    assert listing.has_workspace is False
    assert listing.has_events is False


def test_messages_cache_reuses_settled_and_invalidates_on_change(
    tmp_path: Path,
) -> None:
    events = tmp_path / "events.jsonl"
    events.write_text(
        json.dumps({"type": "user.message", "timestamp": "2026-12-09T01:00:00Z"}) + "\n",
        encoding="utf-8",
    )
    _settle(events)
    calls = 0

    def loader(entry: Path) -> tuple[int, str | None, bool]:
        nonlocal calls
        calls += 1
        return sessions_messages.read_checked(entry)

    # First read writes .aw-turns.json (unsettled); settle it to qualify cache.
    assert session_dir_cache.read_messages_cached(tmp_path, loader) == (1, "2026-12-09T01:00:00Z")
    _settle(tmp_path / ".aw-turns.json")
    assert session_dir_cache.read_messages_cached(tmp_path, loader) == (1, "2026-12-09T01:00:00Z")
    assert calls == 2

    # Warm hit: loader is not called again.
    assert session_dir_cache.read_messages_cached(tmp_path, loader) == (1, "2026-12-09T01:00:00Z")
    assert calls == 2

    # Append invalidates immediately.
    with events.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps({"type": "user.message", "timestamp": "2026-12-09T02:00:00Z"}) + "\n",
        )
    assert session_dir_cache.read_messages_cached(tmp_path, loader) == (2, "2026-12-09T02:00:00Z")
    assert calls == 3


def test_workspace_transient_open_failure_is_not_cached_and_recovers_without_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "workspace.yaml"
    ws.write_text(
        "cwd: /repo/recover\nupdated_at: '2026-12-09T01:00:00Z'\nsummary: Recovered\n",
        encoding="utf-8",
    )
    _settle(ws)

    real_open = builtins.open
    fail_once = {"remaining": 1}

    def flaky_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(os.fsdecode(file)) == ws and fail_once["remaining"] > 0:
            fail_once["remaining"] -= 1
            raise PermissionError("transient lock")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", flaky_open)
    failed = session_dir_cache.read_workspace_metadata(ws)
    assert failed is not None and failed.has_mapping is False and failed.cwd == ""

    # File is untouched; next read must recover and then cache.
    recovered = session_dir_cache.read_workspace_metadata(ws)
    assert recovered is not None
    assert recovered.has_mapping is True
    assert recovered.cwd == "/repo/recover"
    assert recovered.display_text == "Recovered"


def test_messages_transient_read_failure_is_not_cached_and_recovers_without_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pulse = tmp_path / "substatus.json"
    pulse.write_text(
        json.dumps({"messageActivityVersion": 1, "lastMessageAt": "2026-12-09T03:00:00Z"}),
        encoding="utf-8",
    )
    _settle(pulse)

    real_read_text = Path.read_text
    fail_once = {"remaining": 1}

    def flaky_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == pulse and fail_once["remaining"] > 0:
            fail_once["remaining"] -= 1
            raise PermissionError("transient lock")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read_text)
    assert session_dir_cache.read_messages_cached(tmp_path, sessions_messages.read_checked) == (0, None)
    # File is untouched; next read must recover the timestamp.
    assert session_dir_cache.read_messages_cached(
        tmp_path, sessions_messages.read_checked,
    ) == (0, "2026-12-09T03:00:00Z")


def test_scan_sessions_fast_embedded_nul_session_id_marks_unavailable_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path)
    wt_path = str(tmp_path / "wt")
    bad_rec = type(
        "Rec",
        (),
        {"worktree_path": wt_path, "sessions": [tracking.SessionEntry("bad\x00id", "2026-12-09T00:00:00Z")]},
    )()
    ctx = sessions.scan_sessions_fast([bad_rec])
    assert wt_path in ctx.unavailable_paths


def test_scan_sessions_fast_warm_zero_workspace_opens_and_strict_invalid_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path)
    wt_path = str(tmp_path / "wt")
    sid = "sess-valid-1"
    sdir = tmp_path / sid
    sdir.mkdir()
    ws = sdir / "workspace.yaml"
    ws.write_text(
        f"cwd: {wt_path}\nupdated_at: '2026-12-09T01:00:00Z'\nsummary: Hello\n",
        encoding="utf-8",
    )
    _settle(ws)

    rec = type(
        "Rec",
        (),
        {"worktree_path": wt_path, "sessions": [tracking.SessionEntry(sid, "2026-12-09T00:00:00Z")]},
    )()
    ctx1 = sessions.scan_sessions_fast([rec])
    assert ctx1.latest_summary[wt_path] == "Hello"
    assert ctx1.session_count[wt_path] == 1

    opens = 0
    real_open = builtins.open

    def counting_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal opens
        if os.path.basename(os.fsdecode(file)) == "workspace.yaml":
            opens += 1
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)
    ctx2 = sessions.scan_sessions_fast([rec])
    assert ctx2.latest_summary[wt_path] == "Hello"
    assert ctx2.session_count[wt_path] == 1
    assert opens == 0

    # Invalid session_id pointing at an existing dir still flags unavailable_paths.
    bad_rec = type(
        "Rec",
        (),
        {"worktree_path": wt_path, "sessions": [tracking.SessionEntry("..", "2026-12-09T00:00:00Z")]},
    )()
    ctx_bad = sessions.scan_sessions_fast([bad_rec])
    assert wt_path in ctx_bad.unavailable_paths


def test_reclaim_session_cwd_uses_cache_and_allows_monkeypatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "workspace.yaml"
    ws.write_text("cwd: /repo/work\n", encoding="utf-8")
    _settle(ws)
    assert reclaim._session_cwd(tmp_path) == "/repo/work"

    monkeypatch.setattr(reclaim, "_session_cwd", lambda _p: "/override")
    assert reclaim._session_cwd(tmp_path) == "/override"


def test_claimant_detect_platform_memoized_only_inside_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def fake_platform() -> str:
        nonlocal calls
        calls += 1
        return "linux"

    monkeypatch.setattr(cfg, "detect_platform", fake_platform)
    rec = type("Rec", (), {"platform": "linux", "execution_machine": "m1"})()
    owner = type("Owner", (), {"machine": "m1", "is_qualified": True})()

    assert claimant._record_execution_conflicts(rec, owner, object()) is False
    assert claimant._record_execution_conflicts(rec, owner, object()) is False
    assert calls == 2

    with config_cache.cached_load_config_scope():
        assert claimant._record_execution_conflicts(rec, owner, object()) is False
        assert claimant._record_execution_conflicts(rec, owner, object()) is False
    assert calls == 3


def test_empty_lock_dir_cache_reuses_settled_invalidates_on_lock_and_skips_errors(
    tmp_path: Path,
) -> None:
    sdir = tmp_path / "sess-empty"
    sdir.mkdir()
    _settle(sdir)
    calls = 0

    def loader(entry: Path) -> tuple[list[int], bool]:
        nonlocal calls
        calls += 1
        return reclaim._lock_pids_checked(entry)

    assert session_dir_cache.read_lock_pids_cached(sdir, loader) == []
    assert session_dir_cache.read_lock_pids_cached(sdir, loader) == []
    assert calls == 1

    # Creating a lock file changes the directory mtime and invalidates immediately.
    (sdir / "inuse.4242.lock").write_text("x", encoding="utf-8")
    assert session_dir_cache.read_lock_pids_cached(sdir, loader) == [4242]
    assert calls == 2
    # Non-empty lock directories are never cached.
    assert session_dir_cache.read_lock_pids_cached(sdir, loader) == [4242]
    assert calls == 3

    # Transient loader failure is never cached and recovers without dir changes.
    err_dir = tmp_path / "sess-err"
    err_dir.mkdir()
    _settle(err_dir)
    fail_once = {"remaining": 1}
    err_calls = 0

    def flaky_loader(entry: Path) -> tuple[list[int], bool]:
        nonlocal err_calls
        err_calls += 1
        if fail_once["remaining"] > 0:
            fail_once["remaining"] -= 1
            return [], False
        return [], True

    assert session_dir_cache.read_lock_pids_cached(err_dir, flaky_loader) == []
    assert session_dir_cache.read_lock_pids_cached(err_dir, flaky_loader) == []
    assert session_dir_cache.read_lock_pids_cached(err_dir, flaky_loader) == []
    assert err_calls == 2


def test_read_bridge_lock_cached_caches_settled_absence_and_invalidates_on_create(
    tmp_path: Path,
) -> None:
    sdir = tmp_path / "sess-bridge"
    sdir.mkdir()
    _settle(sdir)
    reader_calls = 0

    def reader(lock_path: Path) -> dict[str, object] | None:
        nonlocal reader_calls
        reader_calls += 1
        return {"worktree_id": "wt-1", "path": str(lock_path)}

    # Absent bridge.lock in settled dir: cached after first miss, 0 reader calls.
    assert session_dir_cache.read_bridge_lock_cached(sdir, reader) is None
    assert reader_calls == 0
    # Cached hit skips even statting bridge.lock; creating bridge.lock updates dir mtime.
    assert session_dir_cache.read_bridge_lock_cached(sdir, reader) is None
    assert reader_calls == 0

    (sdir / "bridge.lock").write_text('{"worktree_id": "wt-1"}', encoding="utf-8")
    hit = session_dir_cache.read_bridge_lock_cached(sdir, reader)
    assert hit is not None and hit["worktree_id"] == "wt-1"
    assert reader_calls == 1
    # Unsettled bridge.lock is not yet cached; once settled, payload is reused and copied.
    hit2 = session_dir_cache.read_bridge_lock_cached(sdir, reader)
    assert hit2 is not None and hit2["worktree_id"] == "wt-1"
    assert reader_calls == 2

    lock_file = sdir / "bridge.lock"
    _settle(lock_file)
    hit3 = session_dir_cache.read_bridge_lock_cached(str(sdir), reader)
    assert hit3 is not None and hit3["worktree_id"] == "wt-1"
    assert reader_calls == 3
    hit3["worktree_id"] = "mutated-by-caller"
    hit4 = session_dir_cache.read_bridge_lock_cached(str(sdir), reader)
    assert hit4 is not None and hit4["worktree_id"] == "wt-1"
    assert reader_calls == 3  # cache hit on settled bridge.lock via str path

    # Updating or unlinking bridge.lock invalidates the payload cache immediately.
    lock_file.write_text('{"worktree_id": "wt-2", "extra": true}', encoding="utf-8")
    hit5 = session_dir_cache.read_bridge_lock_cached(str(sdir), reader)
    assert hit5 is not None
    assert reader_calls == 4
    lock_file.unlink()
    assert session_dir_cache.read_bridge_lock_cached(str(sdir), reader) is None

    # Transient read failure (None) on a settled bridge.lock must never be cached.
    flaky_dir = tmp_path / "sess-bridge-flaky"
    flaky_dir.mkdir()
    flaky_lock = flaky_dir / "bridge.lock"
    flaky_lock.write_text('{"worktree_id": "wt-live"}', encoding="utf-8")
    _settle(flaky_dir)
    _settle(flaky_lock)
    flaky_calls = 0

    def fail_once_reader(_lock_path: Path) -> dict[str, object] | None:
        nonlocal flaky_calls
        flaky_calls += 1
        return None if flaky_calls == 1 else {"worktree_id": "wt-live"}

    assert session_dir_cache.read_bridge_lock_cached(str(flaky_dir), fail_once_reader) is None
    recovered = session_dir_cache.read_bridge_lock_cached(str(flaky_dir), fail_once_reader)
    assert recovered == {"worktree_id": "wt-live"}
    assert flaky_calls == 2
    # Subsequent settled read reuses the successful payload.
    assert session_dir_cache.read_bridge_lock_cached(str(flaky_dir), fail_once_reader) == {
        "worktree_id": "wt-live"
    }
    assert flaky_calls == 2


def test_repo_freshness_scope_reads_once_per_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime
    from agent_worktrees import tracking, tracking_session_registry as reg

    ledger = tmp_path / "repo-freshness.json"
    monkeypatch.setattr(tracking, "_repo_freshness_path", lambda: ledger)
    now_str = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    reg.record_repo_fetch_confirmed("owner/repo", at=now_str)

    orig_read = reg._read_repo_freshness_cached
    read_calls = 0

    def counting_read(p: Path) -> dict[str, object]:
        nonlocal read_calls
        read_calls += 1
        return orig_read(p)

    monkeypatch.setattr(reg, "_read_repo_freshness_cached", counting_read)
    with reg.repo_freshness_scope():
        for _ in range(10):
            assert reg.is_repo_fetch_fresh("owner/repo") is True
            assert reg.is_repo_fetch_fresh("owner/other") is False
        assert reg.is_repo_fetch_fresh(
            "owner/repo", max_age_seconds=1, now="2099-01-01T00:00:00",
        ) is False
    assert read_calls == 1



