"""Focused regression tests for M16 sweep I/O caches and packed-refs short-circuits."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from agent_worktrees import (
    display_observation_memo,
    git_classification_memo,
    session_dir_cache,
    tracking,
    tracking_session_registry,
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
