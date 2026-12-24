"""Tests for service-backed PR state caching and incremental refresh."""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from agent_pull_requests.dynamic_subscriptions import DynamicSubscriptionStore
from agent_pull_requests.dynamic_subscriptions_daemon import handle_dynamic_request
from agent_pull_requests.pr_state_cache import (
    PR_CACHE_DISABLE_ENV,
    PRUNE_CANDIDATES_PER_PASS,
    PRCacheKey,
    PRStateCache,
    compute_threads_delta,
    merge_threads_incremental,
)
from agent_pull_requests.pr_state_cache_ops import (
    cached_get_bundle,
    cached_get_checks,
    cached_get_diff,
    cached_get_file,
    cached_get_status,
    cached_get_threads,
    invalidate_pr_state_cache,
)
from agent_pull_requests.protocol_base import ProtocolError, ResolvedToken
from agent_pull_requests.protocol_gitea import GiteaProtocolDriver
from agent_pull_requests.protocol_github import GitHubProtocolDriver
from agent_pull_requests.repo_config import ResolvedRepoConfig
from agent_pull_requests.watch_contract import PRSnapshot


class _FakeDriver:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.head_sha = "a" * 40
        self.base_sha = "b" * 40
        self.threads: list[dict[str, Any]] = [
            {
                "id": "10",
                "status": "active",
                "comments": [{"id": "1", "body": "initial", "updated_at": "2026-12-23T01:00:00Z"}],
            }
        ]

    def get_status(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
        self.calls.append("status")
        return {
            "repo": repo,
            "number": number,
            "state": "OPEN",
            "headRefOid": self.head_sha,
            "baseRefOid": self.base_sha,
            "updatedAt": "2026-12-23T01:00:00Z",
            "provider": "azure-devops",
        }

    def get_checks(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
        self.calls.append("checks")
        return {"repo": repo, "number": number, "head_sha": self.head_sha, "state": "success", "checks": []}

    def get_threads(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
        self.calls.append("threads")
        return {"repo": repo, "number": number, "head_sha": self.head_sha, "threads": list(self.threads)}

    def get_diff(self, repo: str, number: int, *, paths: tuple[str, ...] = (), **_kw: Any) -> dict[str, Any]:
        self.calls.append(f"diff:{','.join(paths)}")
        return {
            "repo": repo,
            "number": number,
            "head_sha": self.head_sha,
            "base_sha": self.base_sha,
            "diff": f"diff for {self.head_sha}",
        }

    def get_file(self, repo: str, number: int | None, rel_path: str, *, ref: str, **_kw: Any) -> dict[str, Any]:
        self.calls.append(f"file:{ref}:{rel_path}")
        return {"repo": repo, "path": rel_path, "commit_sha": self.head_sha if ref == "head" else ref, "content": "hello\n"}


def _make_daemon_request(state_root: Path) -> Any:
    store = DynamicSubscriptionStore(state_root=state_root, persist=True)

    def _watch_request(kind: str, payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        return handle_dynamic_request(
            kind,
            payload,
            store=store,
            ensure_poller=lambda _k: None,
            fetch=lambda _r, _n: PRSnapshot(pr_state="open"),
        )

    return _watch_request


def test_daemon_backed_cache_reuses_pr_facets_and_invalidates_on_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    state_root = tmp_path / "state"
    state_root.mkdir()
    watch_request = _make_daemon_request(state_root)
    cfg = ResolvedRepoConfig(
        repo="Proj/Repo",
        protocol="azure-devops",
        perspective="reviewer",
        api_base="https://dev.azure.com/example",
    )
    drv = _FakeDriver()

    # First bundle populates status, checks, threads, and diff in the daemon + disk cache.
    b1 = cached_get_bundle(drv, "Proj/Repo", 42, config=cfg, watch_request=watch_request, state_root=state_root)
    assert drv.calls.count("status") == 1
    assert drv.calls.count("checks") == 1
    assert drv.calls.count("threads") == 1
    assert drv.calls.count("diff:") == 1
    assert b1["status"].get("cache_hit") is not True

    # Repeat bundle hits cache for every single facet (zero forge calls!).
    b2 = cached_get_bundle(drv, "Proj/Repo", 42, config=cfg, watch_request=watch_request, state_root=state_root)
    assert len(drv.calls) == 4
    assert b2["status"]["cache_hit"] is True
    assert b2["checks"]["cache_hit"] is True
    assert b2["threads"]["cache_hit"] is True
    assert b2["diff"]["cache_hit"] is True

    # File fetch by explicit commit SHA caches immutably across repeat calls.
    sha = "c" * 40
    f1 = cached_get_file(
        drv, "Proj/Repo", 42, "src/app.ts", ref=sha, is_sha=True,
        start_line=None, end_line=None, max_bytes=65536,
        config=cfg, watch_request=watch_request, state_root=state_root,
    )
    f2 = cached_get_file(
        drv, "Proj/Repo", 42, "src/app.ts", ref=sha, is_sha=True,
        start_line=None, end_line=None, max_bytes=65536,
        config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert f1["content"] == "hello\n"
    assert f2["cache_hit"] is True
    assert drv.calls.count(f"file:{sha}:src/app.ts") == 1

    # Local write invalidates mutable facets (status/checks/threads) while keeping immutable diff!
    drv.threads.append({
        "id": "11",
        "status": "active",
        "comments": [{"id": "2", "body": "follow-up", "updated_at": "2026-12-23T01:05:00Z"}],
    })
    invalidate_pr_state_cache("Proj/Repo", 42, config=cfg, watch_request=watch_request, state_root=state_root)
    b3 = cached_get_bundle(drv, "Proj/Repo", 42, config=cfg, watch_request=watch_request, state_root=state_root)
    assert drv.calls.count("status") == 2
    assert drv.calls.count("checks") == 2
    assert drv.calls.count("threads") == 2
    # Same head_sha -> immutable diff STILL hits cache without refetching!
    assert drv.calls.count("diff:") == 1
    assert b3["diff"]["cache_hit"] is True

    # Moving head_sha invalidates immutable diff automatically.
    drv.head_sha = "d" * 40
    invalidate_pr_state_cache("Proj/Repo", 42, config=cfg, watch_request=watch_request, state_root=state_root)
    b4 = cached_get_bundle(drv, "Proj/Repo", 42, config=cfg, watch_request=watch_request, state_root=state_root)
    assert drv.calls.count("diff:") == 2
    assert b4["diff"]["diff"] == f"diff for {'d' * 40}"


def test_incremental_thread_delta_and_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    prev = {
        "threads": [
            {"id": "1", "status": "active", "comments": [{"id": "c1", "body": "hi", "updated_at": "2026-01-01T00:00:00Z"}]},
            {"id": "2", "status": "active", "comments": [{"id": "c2", "body": "nit", "updated_at": "2026-01-01T00:01:00Z"}]},
        ]
    }
    fresh = {
        "threads": [
            {"id": "1", "status": "active", "comments": [{"id": "c1", "body": "hi", "updated_at": "2026-01-01T00:00:00Z"}]},
            {"id": "2", "status": "fixed", "comments": [{"id": "c2", "body": "nit", "updated_at": "2026-01-01T00:01:00Z"}]},
            {"id": "3", "status": "active", "comments": [{"id": "c3", "body": "new", "updated_at": "2026-01-01T00:02:00Z"}]},
        ]
    }
    delta = compute_threads_delta(prev, fresh)
    assert delta["incremental"] is True
    assert delta["new_thread_ids"] == ["3"]
    assert delta["updated_thread_ids"] == ["2"]
    assert delta["unchanged_thread_count"] == 1

    merged = merge_threads_incremental(prev, [fresh["threads"][1], fresh["threads"][2]])
    assert [t["id"] for t in merged["threads"]] == ["1", "2", "3"]
    assert merged["threads"][1]["status"] == "fixed"
    assert merged["incremental_delta"]["new_thread_ids"] == ["3"]
    assert merged["incremental_delta"]["updated_thread_ids"] == ["2"]
    assert merged["incremental_delta"]["unchanged_thread_count"] == 1

    # Verify cross-process disk invalidation evicts in-memory cache in another PRStateCache instance.
    cache_a = PRStateCache(state_root=tmp_path)
    cache_b = PRStateCache(state_root=tmp_path)
    key = PRCacheKey(protocol="github", api_base="", repo="octo/demo", number=9)
    cache_a.put_facet(key, "status", {"state": "OPEN", "headRefOid": "a" * 40}, head_sha="a" * 40)
    assert cache_b.get_facet(key, "status") is not None
    cache_b.invalidate(key)
    assert cache_a.get_facet(key, "status") is None


def test_force_refresh_bypasses_daemon_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    state_root = tmp_path / "state"
    state_root.mkdir()
    watch_request = _make_daemon_request(state_root)
    cfg = ResolvedRepoConfig(repo="octo/demo", protocol="github", perspective="reviewer")
    drv = _FakeDriver()

    cached_get_status(drv, "octo/demo", 5, config=cfg, watch_request=watch_request, state_root=state_root)
    cached_get_checks(drv, "octo/demo", 5, config=cfg, watch_request=watch_request, state_root=state_root)
    cached_get_threads(drv, "octo/demo", 5, config=cfg, watch_request=watch_request, state_root=state_root)
    cached_get_diff(drv, "octo/demo", 5, config=cfg, watch_request=watch_request, state_root=state_root)
    assert len(drv.calls) == 4

    # Forced refresh invokes driver again and computes incremental thread delta.
    res_threads = cached_get_threads(
        drv, "octo/demo", 5, config=cfg, watch_request=watch_request, state_root=state_root, force_refresh=True,
    )
    assert res_threads["incremental_delta"]["incremental"] is True
    assert res_threads["incremental_delta"]["unchanged_thread_count"] == 1
    assert drv.calls.count("threads") == 2


def test_thread_fingerprint_detects_outdated_anchor_and_body_edits_and_generation_prevents_stale_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    base_thread: dict[str, Any] = {
        "id": "t1",
        "status": "active",
        "is_outdated": False,
        "path": "src/a.py",
        "line": 10,
        "comments": [{"id": "c1", "author": "alice", "body": "old", "updated_at": "2026-01-01T00:00:00Z"}],
    }
    # Outdated flag change with same comment count/timestamp must be detected as updated.
    outdated_delta = compute_threads_delta(
        {"threads": [base_thread]},
        {"threads": [{**base_thread, "is_outdated": True}]},
    )
    assert outdated_delta["updated_thread_ids"] == ["t1"]
    # Anchor line move must be detected as updated.
    moved_delta = compute_threads_delta(
        {"threads": [base_thread]},
        {"threads": [{**base_thread, "line": 42}]},
    )
    assert moved_delta["updated_thread_ids"] == ["t1"]
    # Comment body edit with same timestamp must be detected as updated.
    edited_delta = compute_threads_delta(
        {"threads": [base_thread]},
        {"threads": [{**base_thread, "comments": [{**base_thread["comments"][0], "body": "edited"}]}]},
    )
    assert edited_delta["updated_thread_ids"] == ["t1"]

    # Concurrent invalidation during an in-flight refresh rejects stale publication!
    state_root = tmp_path / "gen-state"
    state_root.mkdir()
    watch_request = _make_daemon_request(state_root)
    cfg = ResolvedRepoConfig(repo="octo/demo", protocol="github", perspective="reviewer")

    class _InterleavingDriver(_FakeDriver):
        def get_status(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            invalidate_pr_state_cache(repo, number, config=cfg, watch_request=watch_request, state_root=state_root)
            return super().get_status(repo, number, **_kw)

        def get_diff(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.calls.append("unpinned_diff")
            # Simulate GitHub/Gitea diff response without revision SHAs.
            return {"repo": repo, "number": number, "diff": "raw diff without sha"}

    inter_drv = _InterleavingDriver()
    cached_get_status(inter_drv, "octo/demo", 7, config=cfg, watch_request=watch_request, state_root=state_root)
    # Because invalidation bumped generation mid-flight, stale status must NOT be cached.
    rec = watch_request(
        "pr_cache_get",
        {"repo": "octo/demo", "number": 7, "protocol": "github", "api_base": "", "entry_kind": "status"},
    )
    assert rec["hit"] is False

    # Unpinned diff (missing head_sha in driver response) must NOT be cached immutably.
    d1 = cached_get_diff(
        inter_drv, "octo/demo", 7, config=cfg, watch_request=watch_request,
        state_root=state_root, expected_head_sha="a" * 40,
    )
    d2 = cached_get_diff(
        inter_drv, "octo/demo", 7, config=cfg, watch_request=watch_request,
        state_root=state_root, expected_head_sha="a" * 40,
    )
    assert d1.get("cache_hit") is not True and d2.get("cache_hit") is not True
    assert inter_drv.calls.count("unpinned_diff") == 2


def test_file_ref_base_does_not_reuse_github_target_tip_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    state_root = tmp_path / "base-vs-target"
    state_root.mkdir()
    watch_request = _make_daemon_request(state_root)
    cfg = ResolvedRepoConfig(repo="octo/demo", protocol="github", perspective="reviewer")

    head_sha = "1" * 40
    target_sha = "2" * 40
    merge_base_sha = "3" * 40

    class _GitHubLikeDriver:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def get_status(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.calls.append("status")
            # Real GitHub status emits target_sha (target branch tip), NOT merge_base_sha.
            return {
                "repo": repo,
                "number": number,
                "state": "OPEN",
                "headRefOid": head_sha,
                "target_sha": target_sha,
                "provider": "github",
            }

        def get_file(
            self, repo: str, number: int | None, rel_path: str, *, ref: str, **_kw: Any,
        ) -> dict[str, Any]:
            self.calls.append(f"file:{ref}:{rel_path}")
            if ref == "target":
                return {"repo": repo, "path": rel_path, "commit_sha": target_sha, "content": "target-tip-content\n"}
            if ref == "base":
                return {"repo": repo, "path": rel_path, "commit_sha": merge_base_sha, "content": "merge-base-content\n"}
            return {"repo": repo, "path": rel_path, "commit_sha": head_sha, "content": "head-content\n"}

    drv = _GitHubLikeDriver()
    # Cache status + target file first.
    f_target = cached_get_file(
        drv, "octo/demo", 12, "src/lib.py", ref="target", is_sha=False,
        start_line=None, end_line=None, max_bytes=65536,
        config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert f_target["commit_sha"] == target_sha
    assert f_target["content"] == "target-tip-content\n"

    # Now request ref="base": must NOT hit the cached target_sha blob!
    f_base = cached_get_file(
        drv, "octo/demo", 12, "src/lib.py", ref="base", is_sha=False,
        start_line=None, end_line=None, max_bytes=65536,
        config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert f_base["commit_sha"] == merge_base_sha
    assert f_base["content"] == "merge-base-content\n"
    assert f_base.get("cache_hit") is not True
    assert drv.calls.count("file:base:src/lib.py") == 1

    # Repeat ref="target" still hits target cache; explicit merge_base_sha hits merge-base cache.
    f_target_2 = cached_get_file(
        drv, "octo/demo", 12, "src/lib.py", ref="target", is_sha=False,
        start_line=None, end_line=None, max_bytes=65536,
        config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert f_target_2["cache_hit"] is True and f_target_2["content"] == "target-tip-content\n"
    f_mb_sha = cached_get_file(
        drv, "octo/demo", 12, "src/lib.py", ref=merge_base_sha, is_sha=True,
        start_line=None, end_line=None, max_bytes=65536,
        config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert f_mb_sha["cache_hit"] is True and f_mb_sha["content"] == "merge-base-content\n"


def test_thread_fingerprint_covers_github_and_ado_range_and_column_anchors() -> None:
    gh_thread: dict[str, Any] = {
        "id": "gh1",
        "status": "active",
        "path": "src/a.py",
        "line": 20,
        "start_line": 12,
        "side": "RIGHT",
        "comments": [{"id": "c1", "author": "alice", "body": "range", "updated_at": "2026-01-01T00:00:00Z"}],
    }
    assert compute_threads_delta({"threads": [gh_thread]}, {"threads": [gh_thread]})["unchanged_thread_count"] == 1
    gh_range_delta = compute_threads_delta(
        {"threads": [gh_thread]},
        {"threads": [{**gh_thread, "start_line": 15}]},
    )
    assert gh_range_delta["updated_thread_ids"] == ["gh1"]

    ado_thread: dict[str, Any] = {
        "id": "ado1",
        "status": "active",
        "path": "/src/b.ts",
        "line": 10,
        "side": "RIGHT",
        "right_file_start": {"line": 10, "offset": 2},
        "right_file_end": {"line": 14, "offset": 12},
        "left_file_start": None,
        "left_file_end": None,
        "comments": [{"id": "1", "author": "bob", "body": "check", "updated_at": "2026-01-01T00:00:00Z"}],
    }
    assert compute_threads_delta({"threads": [ado_thread]}, {"threads": [ado_thread]})["unchanged_thread_count"] == 1
    # Range-end line change only.
    ado_end_delta = compute_threads_delta(
        {"threads": [ado_thread]},
        {"threads": [{**ado_thread, "right_file_end": {"line": 18, "offset": 12}}]},
    )
    assert ado_end_delta["updated_thread_ids"] == ["ado1"]
    # Column-only (offset) change only.
    ado_col_delta = compute_threads_delta(
        {"threads": [ado_thread]},
        {"threads": [{**ado_thread, "right_file_start": {"line": 10, "offset": 7}}]},
    )
    assert ado_col_delta["updated_thread_ids"] == ["ado1"]
    # Left-side anchor range change only.
    ado_left_delta = compute_threads_delta(
        {"threads": [ado_thread]},
        {"threads": [{**ado_thread, "left_file_start": {"line": 8, "offset": 1}, "left_file_end": {"line": 9, "offset": 5}}]},
    )
    assert ado_left_delta["updated_thread_ids"] == ["ado1"]


def test_pruning_not_starved_by_generation_files_and_advances_across_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    cache = PRStateCache(state_root=tmp_path, immutable_ttl_s=60.0)
    cache.cache_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    expired_mtime = now - 600.0

    # Create >256 generation files (which are never deleted) with lexicographically earlier names.
    for i in range(PRUNE_CANDIDATES_PER_PASS + 40):
        gen_file = cache.cache_dir / f"0000{i:04d}-gen.json"
        gen_file.write_text('{"version":1,"generation":1}', encoding="utf-8")
        os.utime(gen_file, (expired_mtime, expired_mtime))

    shard_ff = cache.shards_dir / "ff"
    shard_ff.mkdir(parents=True, exist_ok=True)
    expired_artifacts = [
        shard_ff / f"zzzz{i:04d}-diff-deadbeef.json"
        for i in range(5)
    ]
    for art in expired_artifacts:
        art.write_text('{"version":1}', encoding="utf-8")
        os.utime(art, (expired_mtime, expired_mtime))

    removed = cache._prune_expired_pass(now=now)
    assert removed == len(expired_artifacts)
    assert all(not art.exists() for art in expired_artifacts)
    # Generation files remain intact.
    assert len(list(cache.cache_dir.glob("*-gen.json"))) == PRUNE_CANDIDATES_PER_PASS + 40

    # Also verify bounded progress across passes when >256 fresh artifacts precede expired ones.
    cache2 = PRStateCache(state_root=tmp_path / "pass2", immutable_ttl_s=60.0)
    shard_00 = cache2.shards_dir / "00"
    shard_00.mkdir(parents=True, exist_ok=True)
    shard_f0 = cache2.shards_dir / "f0"
    shard_f0.mkdir(parents=True, exist_ok=True)
    fresh_files: list[Path] = []
    for i in range(PRUNE_CANDIDATES_PER_PASS + 20):
        f = shard_00 / f"a{i:04d}-file-fresh.json"
        f.write_text('{"version":1}', encoding="utf-8")
        fresh_files.append(f)
    tail_expired = shard_f0 / "zzzz-file-expired.json"
    tail_expired.write_text('{"version":1}', encoding="utf-8")
    os.utime(tail_expired, (expired_mtime, expired_mtime))

    # Across at most 2 bounded passes, the expired artifact past the first 256 must be pruned.
    total_removed = cache2._prune_expired_pass(now=now) + cache2._prune_expired_pass(now=now)
    assert total_removed == 1
    assert not tail_expired.exists()
    assert all(f.exists() for f in fresh_files)


def test_invalidation_between_generation_check_and_write_never_exposes_stale_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    cache_a = PRStateCache(state_root=tmp_path)
    cache_b = PRStateCache(state_root=tmp_path)
    key = PRCacheKey(protocol="github", api_base="", repo="octo/demo", number=88)

    # 1. Race between cache_a's pre-lock generation check and acquiring _pr_lock/writing:
    #    cache_b invalidates right after cache_a checks generation 0 -> put_facet must abort!
    checked = threading.Event()
    invalidated = threading.Event()
    orig_cur_gen = cache_a.current_generation
    first_call = {"done": False}

    def _racy_current_generation(k: PRCacheKey) -> int:
        val = orig_cur_gen(k)
        if not first_call["done"]:
            first_call["done"] = True
            checked.set()
            assert invalidated.wait(timeout=5.0)
        return val

    monkeypatch.setattr(cache_a, "current_generation", _racy_current_generation)

    put_result: list[bool] = []

    def _writer() -> None:
        put_result.append(
            cache_a.put_facet(
                key, "status", {"state": "OPEN", "stale": True},
                head_sha="a" * 40, expected_generation=0,
            )
        )

    t = threading.Thread(target=_writer)
    t.start()
    assert checked.wait(timeout=5.0)
    cache_b.invalidate(key)
    invalidated.set()
    t.join(timeout=5.0)
    assert put_result == [False]
    assert cache_a.get_facet(key, "status") is None
    assert cache_b.get_facet(key, "status") is None

    # 2. Defense in depth: even if a stale generation-0 record lands on disk after
    #    invalidation bumped generation to 1, get_facet rejects it.
    stale_record = {
        "version": 1,
        "kind": "facet",
        "facet": "status",
        "generation": 0,
        "cached_at": time.time(),
        "payload": {"state": "OPEN", "stale": True},
    }
    cache_a._write_record(
        f"{key.digest()}:status", cache_a._record_path(key, "status"), stale_record, prune=False,
    )
    assert cache_b.get_facet(key, "status") is None
    assert cache_a.get_facet(key, "status") is None


class _LoopbackHTTP:
    def __init__(self, handler_fn: Any) -> None:
        class _H(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                self._dispatch("GET")

            def do_POST(self) -> None:
                self._dispatch("POST")

            def _dispatch(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                headers = {k.lower(): v for k, v in self.headers.items()}
                status, resp_hdrs, body = handler_fn(method, self.path, headers, raw)
                self.send_response(status)
                for k, v in resp_hdrs.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._srv = HTTPServer(("127.0.0.1", 0), _H)
        self.base_url = f"http://127.0.0.1:{self._srv.server_port}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


def test_github_and_gitea_real_diff_payloads_cache_on_repeat_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    head_sha = "a" * 40
    target_sha = "b" * 40
    mb_sha = "c" * 40

    # --- GitHub real driver repeat diff read ---
    gh_diff_hits = 0
    gh_gql_hits = 0

    def _gh_handler(
        method: str, path: str, headers: dict[str, str], _raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        nonlocal gh_diff_hits, gh_gql_hits
        parsed = urlsplit(path)
        if method == "POST" and parsed.path == "/api/graphql":
            gh_gql_hits += 1
            body = json.dumps({"data": {"repository": {"pullRequest": {
                "id": "PR_1", "number": 9, "title": "Feat", "body": "",
                "url": "https://ghe/octo/demo/pull/9", "state": "OPEN",
                "isDraft": False, "isCrossRepository": False, "headRepository": None,
                "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
                "reviewDecision": "APPROVED", "headRefName": "feat", "baseRefName": "main",
                "headRefOid": head_sha, "baseRefOid": target_sha,
                "updatedAt": "2026-12-23T01:00:00Z", "author": {"login": "dev"},
                "labels": {"nodes": []},
                "reviewRequests": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                "latestReviews": {"nodes": [], "pageInfo": {"hasNextPage": False}},
            }}}}).encode("utf-8")
            return 200, {"Content-Type": "application/json"}, body
        if method == "GET" and parsed.path == "/api/v3/repos/octo/demo/pulls/9":
            body = json.dumps({"head": {"sha": head_sha}, "base": {"sha": target_sha}}).encode("utf-8")
            return 200, {"Content-Type": "application/json"}, body
        if method == "GET" and parsed.path == f"/api/v3/repos/octo/demo/compare/{target_sha}...{head_sha}":
            assert headers.get("accept") == "application/vnd.github.v3.diff"
            gh_diff_hits += 1
            return 200, {"Content-Type": "application/vnd.github.v3.diff"}, b"diff --git a/a.py b/a.py\n+gh\n"
        return 404, {"Content-Type": "application/json"}, b'{"message":"not found"}'

    gh_srv = _LoopbackHTTP(_gh_handler)
    try:
        gh_root = tmp_path / "gh-state"
        gh_root.mkdir()
        gh_watch = _make_daemon_request(gh_root)
        gh_cfg = ResolvedRepoConfig(
            repo="octo/demo", protocol="github", perspective="reviewer",
            api_base=f"{gh_srv.base_url}/api/v3",
        )
        gh_tok = ResolvedToken(value="gh-tok", auth_kind="bearer")
        gh_drv = GitHubProtocolDriver()

        d1 = cached_get_diff(
            gh_drv, "octo/demo", 9, config=gh_cfg, watch_request=gh_watch,
            state_root=gh_root, token=gh_tok,
        )
        assert d1["head_sha"] == head_sha and d1["target_sha"] == target_sha
        assert "+gh" in d1["diff"] and d1.get("cache_hit") is not True
        assert gh_diff_hits == 1

        d2 = cached_get_diff(
            gh_drv, "octo/demo", 9, config=gh_cfg, watch_request=gh_watch,
            state_root=gh_root, token=gh_tok,
        )
        assert d2["cache_hit"] is True and "+gh" in d2["diff"]
        assert gh_diff_hits == 1
        assert gh_gql_hits == 1
    finally:
        gh_srv.close()

    # --- Gitea real driver repeat diff read + concurrent-push pinning safeguard ---
    gt_diff_hits = 0
    gt_pr_head = {"sha": head_sha}
    gt_mutate_on_diff = {"enabled": False}

    def _gt_handler(
        method: str, path: str, _headers: dict[str, str], _raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        nonlocal gt_diff_hits
        parsed = urlsplit(path)
        if method == "GET" and parsed.path == "/api/v1/repos/org/app/pulls/4":
            body = json.dumps({
                "number": 4, "title": "Fix", "html_url": "http://127.0.0.1/org/app/pulls/4",
                "state": "open", "merged": False, "mergeable": True,
                "head": {"ref": "feat", "sha": gt_pr_head["sha"]},
                "base": {"ref": "main", "sha": target_sha},
                "merge_base": mb_sha,
                "user": {"login": "dev"}, "labels": [],
                "updated_at": "2026-12-23T01:00:00Z",
            }).encode("utf-8")
            return 200, {"Content-Type": "application/json"}, body
        if method == "GET" and parsed.path.startswith("/api/v1/repos/org/app/pulls/4/reviews"):
            return 200, {"Content-Type": "application/json", "X-Total-Count": "0"}, b"[]"
        if method == "GET" and parsed.path == "/api/v1/repos/org/app/pulls/4.diff":
            gt_diff_hits += 1
            if gt_mutate_on_diff["enabled"]:
                gt_pr_head["sha"] = f"{gt_diff_hits:040x}"
            return 200, {"Content-Type": "text/plain"}, b"diff --git a/x.go b/x.go\n+gt\n"
        return 404, {"Content-Type": "application/json"}, b'{"message":"not found"}'

    gt_srv = _LoopbackHTTP(_gt_handler)
    try:
        gt_root = tmp_path / "gt-state"
        gt_root.mkdir()
        gt_watch = _make_daemon_request(gt_root)
        gt_cfg = ResolvedRepoConfig(
            repo="org/app", protocol="gitea", perspective="reviewer", api_base=gt_srv.base_url,
        )
        gt_tok = ResolvedToken(value="gt-tok", auth_kind="token")
        gt_drv = GiteaProtocolDriver()

        gd1 = cached_get_diff(
            gt_drv, "org/app", 4, config=gt_cfg, watch_request=gt_watch,
            state_root=gt_root, token=gt_tok,
        )
        assert gd1["head_sha"] == head_sha and gd1["merge_base_sha"] == mb_sha
        assert "+gt" in gd1["diff"] and gd1.get("cache_hit") is not True
        assert gt_diff_hits == 1

        gd2 = cached_get_diff(
            gt_drv, "org/app", 4, config=gt_cfg, watch_request=gt_watch,
            state_root=gt_root, token=gt_tok,
        )
        assert gd2["cache_hit"] is True and "+gt" in gd2["diff"]
        assert gt_diff_hits == 1

        # If head shifts during every diff fetch, bracket check omits head_sha so diff is not cached.
        gt_mutate_on_diff["enabled"] = True
        unpinned = gt_drv.get_diff("org/app", 4, config=gt_cfg, token=gt_tok)
        assert "head_sha" not in unpinned
    finally:
        gt_srv.close()


def test_bundle_preserves_four_way_concurrency_on_disabled_cold_and_forced_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = ResolvedRepoConfig(
        repo="Proj/Repo",
        protocol="azure-devops",
        perspective="reviewer",
        api_base="https://dev.azure.com/example",
    )

    class _BarrierDriver(_FakeDriver):
        def __init__(self, barrier: threading.Barrier) -> None:
            super().__init__()
            self._barrier = barrier

        def get_status(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self._barrier.wait()
            return super().get_status(repo, number, **_kw)

        def get_checks(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self._barrier.wait()
            return super().get_checks(repo, number, **_kw)

        def get_threads(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self._barrier.wait()
            return super().get_threads(repo, number, **_kw)

        def get_diff(self, repo: str, number: int, *, paths: tuple[str, ...] = (), **_kw: Any) -> dict[str, Any]:
            self._barrier.wait()
            return super().get_diff(repo, number, paths=paths, **_kw)

    state_root = tmp_path / "conc-state"
    state_root.mkdir()
    watch_request = _make_daemon_request(state_root)

    # 1. Disabled-cache path: all 4 sections must execute concurrently.
    monkeypatch.setenv(PR_CACHE_DISABLE_ENV, "1")
    drv_disabled = _BarrierDriver(threading.Barrier(4, timeout=5.0))
    res_disabled = cached_get_bundle(
        drv_disabled, "Proj/Repo", 101, config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert res_disabled["status"]["number"] == 101
    assert set(drv_disabled.calls) == {"status", "checks", "threads", "diff:"}

    # 2. Cold-cache path (cache enabled, no prior diff): all 4 sections execute concurrently & populate cache.
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    drv_cold = _BarrierDriver(threading.Barrier(4, timeout=5.0))
    res_cold = cached_get_bundle(
        drv_cold, "Proj/Repo", 102, config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert res_cold["status"]["number"] == 102
    assert set(drv_cold.calls) == {"status", "checks", "threads", "diff:"}

    # 3. Forced refresh path (even with warm cache): all 4 sections execute concurrently.
    drv_forced = _BarrierDriver(threading.Barrier(4, timeout=5.0))
    res_forced = cached_get_bundle(
        drv_forced, "Proj/Repo", 102, config=cfg, watch_request=watch_request,
        state_root=state_root, force_refresh=True,
    )
    assert res_forced["status"]["number"] == 102
    assert set(drv_forced.calls) == {"status", "checks", "threads", "diff:"}


def test_status_resolve_threads_invalidates_cache_after_each_successful_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import standalone_cli

    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    state_root = tmp_path / "resolve-state"
    state_root.mkdir()
    watch_request = _make_daemon_request(state_root)
    cfg = ResolvedRepoConfig(repo="octo/demo", protocol="github", perspective="reviewer")

    class _PartialResolveDriver(_FakeDriver):
        def __init__(self) -> None:
            super().__init__()
            self.threads = [
                {"id": "t1", "status": "active", "is_resolved": False, "comments": [{"id": "1", "body": "a"}]},
                {"id": "t2", "status": "active", "is_resolved": False, "comments": [{"id": "2", "body": "b"}]},
            ]

        def set_thread_resolved(
            self, repo: str, number: int, thread_id: str, *, resolved: bool, **_kw: Any,
        ) -> dict[str, Any]:
            self.calls.append(f"resolve:{thread_id}")
            if thread_id == "t1":
                self.threads[0]["is_resolved"] = resolved
                self.threads[0]["status"] = "resolved" if resolved else "active"
                return {"id": thread_id, "is_resolved": resolved}
            raise ProtocolError("simulated second thread write failure")

    drv = _PartialResolveDriver()
    monkeypatch.setattr(standalone_cli, "resolve_pr_target", lambda _a, **_kw: ("octo/demo", 55, cfg))
    monkeypatch.setattr(standalone_cli, "_refine_config_from_master", lambda _a, _r, c, **_kw: (c, None))
    monkeypatch.setattr(standalone_cli, "enroll_for_review_lifecycle", lambda *_a, **_kw: None)
    monkeypatch.setattr(standalone_cli, "observe_snapshot", lambda *_a, **_kw: None)
    monkeypatch.setattr(standalone_cli, "get_protocol_driver", lambda _p: drv)

    args = argparse.Namespace(
        all=False, repo="octo/demo", number=55, no_live=False, direct=False, refresh=False,
        threads=True, resolve_threads=True, json=True, out_format=None, master_config=None,
    )
    rc = standalone_cli.run_status(args, watch_request=watch_request, state_root=state_root)
    assert rc == 1
    assert drv.calls.count("resolve:t1") == 1
    assert drv.calls.count("resolve:t2") == 1

    # Cache must ALREADY be invalidated after t1 resolved, even though t2 failed!
    rec = watch_request(
        "pr_cache_get",
        {"repo": "octo/demo", "number": 55, "protocol": "github", "api_base": "", "entry_kind": "threads"},
    )
    assert rec["hit"] is False

    # Subsequent cached_get_threads fetches live state and sees t1 as resolved.
    fresh_threads = cached_get_threads(
        drv, "octo/demo", 55, config=cfg, watch_request=watch_request, state_root=state_root,
    )
    by_id = {t["id"]: t for t in fresh_threads["threads"]}
    assert by_id["t1"]["is_resolved"] is True
    assert by_id["t2"]["is_resolved"] is False


