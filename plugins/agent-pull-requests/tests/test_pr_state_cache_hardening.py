"""Regression tests for PR state cache hardening follow-ups."""

from __future__ import annotations

import argparse
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli_main
from agent_pull_requests import pr_state_cache, standalone_cli, standalone_mutations
from agent_pull_requests.dynamic_subscriptions import DynamicSubscriptionStore
from agent_pull_requests.dynamic_subscriptions_daemon import handle_dynamic_request
from agent_pull_requests.pr_state_cache import (
    PR_CACHE_DISABLE_ENV,
    PR_CACHE_TTL_ENV,
    PRCacheKey,
    PRStateCache,
    get_pr_state_cache,
    handle_daemon_cache_request,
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
from agent_pull_requests.protocol_base import ProtocolError
from agent_pull_requests.repo_config import ResolvedRepoConfig
from agent_pull_requests.watch_contract import PRSnapshot


def _make_daemon_request(
    state_root: Path,
) -> tuple[DynamicSubscriptionStore, Any]:
    store = DynamicSubscriptionStore(state_root=state_root, persist=True)

    def _watch_request(kind: str, payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        return handle_dynamic_request(
            kind,
            payload,
            store=store,
            ensure_poller=lambda _k: None,
            fetch=lambda _r, _n: PRSnapshot(pr_state="open"),
        )

    return store, _watch_request


def test_unbound_facet_cache_entry_misses_when_expected_head_sha_is_supplied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    cache = PRStateCache(state_root=tmp_path)
    key = PRCacheKey(protocol="github", api_base="", repo="octo/demo", number=19)

    # Store an unbound threads facet (head_sha="" as emitted by real GitHub/ADO/Gitea drivers).
    assert cache.put_facet(key, "threads", {"threads": [{"id": "old"}]}, head_sha="") is True
    # Without expected_head_sha, the unbound entry hits.
    assert cache.get_facet(key, "threads") is not None
    # Strict default (allow_unbound=False): an unbound entry MUST miss when expected_head_sha is supplied.
    assert cache.get_facet(key, "threads", expected_head_sha="a" * 40) is None
    # Opt-in allow_unbound=True hits unbound records within TTL, but still rejects mismatched head_sha!
    assert cache.get_facet(key, "threads", expected_head_sha="a" * 40, allow_unbound=True) is not None
    assert cache.put_facet(key, "threads", {"threads": [{"id": "h1"}]}, head_sha="a" * 40) is True
    assert cache.get_facet(key, "threads", expected_head_sha="b" * 40, allow_unbound=True) is None

    # End-to-end via cached_get_bundle:
    # 1. Consecutive bundles with real-driver-shaped unbound threads HIT within TTL.
    # 2. Unbound checks still strictly MISS when status carries a head_sha.
    # 3. Bound threads for H1 still MISS when status advances to H2.
    state_root = tmp_path / "bundle-unbound"
    state_root.mkdir()
    _, watch_request = _make_daemon_request(state_root)
    cfg = ResolvedRepoConfig(repo="octo/demo", protocol="github", perspective="reviewer")

    class _RealShapeDriver:
        def __init__(self) -> None:
            self.calls: list[str] = []
            self.head_sha = "a" * 40
            self.thread_id = "t-1"
            self.emit_thread_head = False

        def get_status(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.calls.append("status")
            return {"repo": repo, "number": number, "state": "OPEN", "headRefOid": self.head_sha}

        def get_checks(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.calls.append("checks")
            return {"repo": repo, "number": number, "state": "success", "checks": []}

        def get_threads(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.calls.append("threads")
            out: dict[str, Any] = {"repo": repo, "number": number, "threads": [{"id": self.thread_id}]}
            if self.emit_thread_head:
                out["head_sha"] = self.head_sha
            return out

    drv = _RealShapeDriver()
    b1 = cached_get_bundle(
        drv, "octo/demo", 19, config=cfg,
        include_checks=False, include_diff=False, include_threads=True,
        watch_request=watch_request, state_root=state_root,
    )
    assert b1["threads"]["threads"] == [{"id": "t-1"}]
    b2 = cached_get_bundle(
        drv, "octo/demo", 19, config=cfg,
        include_checks=False, include_diff=False, include_threads=True,
        watch_request=watch_request, state_root=state_root,
    )
    assert b2["status"]["cache_hit"] is True
    assert b2["threads"]["cache_hit"] is True
    assert drv.calls.count("threads") == 1

    # Unbound checks record still misses when status carries H1.
    cached_get_checks(
        drv, "octo/demo", 19, config=cfg, watch_request=watch_request, state_root=state_root,
    )
    b3 = cached_get_bundle(
        drv, "octo/demo", 19, config=cfg,
        include_checks=True, include_diff=False, include_threads=False,
        watch_request=watch_request, state_root=state_root,
    )
    assert b3["checks"].get("cache_hit") is not True

    # Bound threads for H1 MUST miss when status advances to H2.
    drv.emit_thread_head = True
    cached_get_threads(
        drv, "octo/demo", 19, config=cfg, watch_request=watch_request,
        state_root=state_root, force_refresh=True,
    )
    drv.head_sha = "b" * 40
    drv.thread_id = "t-2"
    cached_get_status(
        drv, "octo/demo", 19, config=cfg, watch_request=watch_request,
        state_root=state_root, force_refresh=True,
    )
    b4 = cached_get_bundle(
        drv, "octo/demo", 19, config=cfg,
        include_checks=False, include_diff=False, include_threads=True,
        watch_request=watch_request, state_root=state_root,
    )
    assert b4["status"]["cache_hit"] is True
    assert b4["threads"].get("cache_hit") is not True
    assert b4["threads"]["threads"] == [{"id": "t-2"}]


def test_cached_status_hit_does_not_overwrite_newer_observed_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    state_root = tmp_path / "snapshot-guard"
    state_root.mkdir()
    _, watch_request = _make_daemon_request(state_root)
    cfg = ResolvedRepoConfig(repo="octo/demo", protocol="github", perspective="reviewer")

    h1 = "1" * 40
    h2 = "2" * 40

    class _StatusDriver:
        def __init__(self) -> None:
            self.calls = 0

        def get_status(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.calls += 1
            return {
                "repo": repo,
                "number": number,
                "state": "OPEN",
                "headRefOid": h1,
                "updatedAt": "2026-12-23T01:00:00Z",
                "provider": "github",
            }

    drv = _StatusDriver()
    monkeypatch.setattr(standalone_cli, "resolve_pr_target", lambda _a, **_kw: ("octo/demo", 31, cfg))
    monkeypatch.setattr(standalone_cli, "_refine_config_from_master", lambda _a, _r, c, **_kw: (c, None))
    monkeypatch.setattr(standalone_cli, "get_protocol_driver", lambda _p: drv)

    args = argparse.Namespace(
        all=False, repo="octo/demo", number=31, no_live=False, direct=False, refresh=False,
        threads=False, resolve_threads=False, json=True, out_format=None, master_config=None,
    )
    # 1. Live status fetch populates PR cache with H1 and records snapshot H1.
    assert standalone_cli.run_status(args, watch_request=watch_request, state_root=state_root) == 0
    assert drv.calls == 1
    snap1 = DynamicSubscriptionStore(state_root=state_root, persist=True).cached_snapshot(
        "octo/demo", 31, protocol="github",
    )
    assert snap1 is not None and snap1["snapshot"]["head_sha"] == h1

    # 2. Poller observes a newer snapshot with H2 directly in the subscription store.
    DynamicSubscriptionStore(state_root=state_root, persist=True).observe_snapshot(
        "octo/demo", 31,
        PRSnapshot(pr_state="open", head_sha=h2, updated_at="2026-12-23T01:01:00Z", provider="github"),
        protocol="github",
    )
    snap2 = DynamicSubscriptionStore(state_root=state_root, persist=True).cached_snapshot(
        "octo/demo", 31, protocol="github",
    )
    assert snap2 is not None and snap2["snapshot"]["head_sha"] == h2

    # 3. Second status call hits PR cache (returning H1 with cache_hit=True):
    #    it must NOT overwrite the newer H2 snapshot in the store!
    assert standalone_cli.run_status(args, watch_request=watch_request, state_root=state_root) == 0
    assert drv.calls == 1
    snap_after = DynamicSubscriptionStore(state_root=state_root, persist=True).cached_snapshot(
        "octo/demo", 31, protocol="github",
    )
    assert snap_after is not None and snap_after["snapshot"]["head_sha"] == h2


def test_pruning_resumes_scandir_iterator_with_strict_per_pass_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    per_pass_limit = 40
    monkeypatch.setattr(pr_state_cache, "PRUNE_CANDIDATES_PER_PASS", per_pass_limit)

    cache = PRStateCache(state_root=tmp_path, immutable_ttl_s=60.0)
    cache.cache_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    expired_mtime = now - 600.0

    gen_count = 260
    for i in range(gen_count):
        gf = cache.cache_dir / f"0000{i:04d}-gen.json"
        gf.write_text('{"version":1,"generation":1}', encoding="utf-8")
        os.utime(gf, (expired_mtime, expired_mtime))

    # Place fresh artifacts in earlier shards and expired artifacts in a later shard.
    for shard_hex in ("00", "01", "02"):
        sd = cache.shards_dir / shard_hex
        sd.mkdir(parents=True, exist_ok=True)
        for i in range(30):
            (sd / f"fresh{i:03d}-diff-ok.json").write_text('{"version":1}', encoding="utf-8")
    tail_shard = cache.shards_dir / "ff"
    tail_shard.mkdir(parents=True, exist_ok=True)
    expired = [tail_shard / f"zzzz{i:04d}-diff-deadbeef.json" for i in range(5)]
    for art in expired:
        art.write_text('{"version":1}', encoding="utf-8")
        os.utime(art, (expired_mtime, expired_mtime))

    pass_stat_counts: list[int] = []
    cur_stats = {"n": 0}
    real_scandir = os.scandir

    class _TrackingEntry:
        def __init__(self, inner: os.DirEntry[str]) -> None:
            self._inner = inner
            self.name = inner.name
            self.path = inner.path

        def is_symlink(self) -> bool:
            return self._inner.is_symlink()

        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            return self._inner.is_dir(follow_symlinks=follow_symlinks)

        def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
            cur_stats["n"] += 1
            return self._inner.stat(follow_symlinks=follow_symlinks)

    class _CountingIter:
        def __init__(self, inner: Any, track_stats: bool) -> None:
            self._inner = inner
            self._track = track_stats
            self.closed = False

        def __iter__(self) -> _CountingIter:
            return self

        def __next__(self) -> Any:
            item = next(self._inner)
            return _TrackingEntry(item) if self._track else item

        def close(self) -> None:
            self.closed = True
            self._inner.close()

        def __enter__(self) -> _CountingIter:
            return self

        def __exit__(self, *_exc: Any) -> None:
            self.close()

    holders: list[_CountingIter] = []

    def _wrapped_scandir(path: Any) -> Any:
        is_shard_dir = Path(path).parent == cache.shards_dir
        wrapped = _CountingIter(real_scandir(path), track_stats=is_shard_dir)
        holders.append(wrapped)
        return wrapped

    monkeypatch.setattr(os, "scandir", _wrapped_scandir)

    total_removed = 0
    for _ in range(10):
        cur_stats["n"] = 0
        total_removed += cache._prune_expired_pass(now=now)
        pass_stat_counts.append(cur_stats["n"])
        if all(not art.exists() for art in expired):
            break
    monkeypatch.setattr(os, "scandir", real_scandir)

    assert total_removed == len(expired)
    assert all(not art.exists() for art in expired)
    assert len(list(cache.cache_dir.glob("*-gen.json"))) == gen_count
    assert all(h.closed for h in holders)
    # Every pass stayed strictly bounded at per_pass_limit candidate stat calls.
    assert all(c <= per_pass_limit for c in pass_stat_counts)
    assert len(pass_stat_counts) >= 3
    cache.close()


def test_cached_file_hit_rebinds_requested_ref_without_mutating_cached_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    state_root = tmp_path / "file-ref-rebind"
    state_root.mkdir()
    _, watch_request = _make_daemon_request(state_root)
    cfg = ResolvedRepoConfig(repo="octo/demo", protocol="github", perspective="reviewer")

    head_sha = "a" * 40
    shared_base_sha = "b" * 40

    class _FileDriver:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def get_status(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.calls.append("status")
            return {
                "repo": repo, "number": number, "state": "OPEN",
                "headRefOid": head_sha, "target_sha": shared_base_sha,
                "merge_base_sha": shared_base_sha,
            }

        def get_file(
            self, repo: str, number: int | None, rel_path: str, *, ref: str, **_kw: Any,
        ) -> dict[str, Any]:
            self.calls.append(f"file:{ref}")
            sha = head_sha if ref in {"head", head_sha} else shared_base_sha
            return {"repo": repo, "path": rel_path, "ref": ref, "commit_sha": sha, "content": f"blob@{sha[:6]}\n"}

    drv = _FileDriver()
    # 1. Fetch by named ref "head", then by explicit head_sha, then by "head" again.
    f_head = cached_get_file(
        drv, "octo/demo", 8, "src/app.py", ref="head", is_sha=False,
        start_line=None, end_line=None, max_bytes=65536,
        config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert f_head["ref"] == "head" and f_head.get("cache_hit") is not True

    f_sha = cached_get_file(
        drv, "octo/demo", 8, "src/app.py", ref=head_sha, is_sha=True,
        start_line=None, end_line=None, max_bytes=65536,
        config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert f_sha["cache_hit"] is True and f_sha["ref"] == head_sha

    f_head_2 = cached_get_file(
        drv, "octo/demo", 8, "src/app.py", ref="head", is_sha=False,
        start_line=None, end_line=None, max_bytes=65536,
        config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert f_head_2["cache_hit"] is True and f_head_2["ref"] == "head"
    assert drv.calls.count("file:head") == 1

    # 2. Fetch by "target", then by "base" when both resolve to shared_base_sha.
    f_target = cached_get_file(
        drv, "octo/demo", 8, "src/app.py", ref="target", is_sha=False,
        start_line=None, end_line=None, max_bytes=65536,
        config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert f_target["ref"] == "target"
    f_base = cached_get_file(
        drv, "octo/demo", 8, "src/app.py", ref="base", is_sha=False,
        start_line=None, end_line=None, max_bytes=65536,
        config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert f_base["cache_hit"] is True and f_base["ref"] == "base"
    assert drv.calls.count("file:target") == 1 and drv.calls.count("file:base") == 0


def test_run_push_and_partial_run_update_invalidate_pr_cache_at_confirmed_write_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    state_root = tmp_path / "mutation-invalidation"
    state_root.mkdir()
    _, watch_request = _make_daemon_request(state_root)
    cfg = ResolvedRepoConfig(repo="octo/demo", protocol="github", perspective="author")

    class _MutatingDriver:
        def __init__(self) -> None:
            self.head_sha = "1" * 40
            self.title = "Old Title"
            self.status_calls = 0
            self.fail_update = False
            self.fail_reviewer = False

        def get_status(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.status_calls += 1
            return {
                "repo": repo, "number": number, "state": "OPEN",
                "title": self.title, "body": "",
                "headRefName": "feat/x", "headRefOid": self.head_sha,
                "provider": "github",
            }

        def update_pull(
            self, repo: str, number: int, *, title: str | None = None, **_kw: Any,
        ) -> dict[str, Any]:
            if self.fail_update:
                raise ProtocolError("simulated update_pull failure")
            if title is not None:
                self.title = title
            return {"repo": repo, "number": number, "title": self.title}

        def request_review(self, _repo: str, _number: int, **_kw: Any) -> dict[str, Any]:
            if self.fail_reviewer:
                raise ProtocolError("simulated request_review failure")
            return {"requested": True}

    drv = _MutatingDriver()
    monkeypatch.setattr(standalone_mutations, "get_protocol_driver", lambda _p: drv)
    monkeypatch.setattr(standalone_mutations, "validate_checkout_push_binding", lambda *_a, **_kw: None)
    monkeypatch.setattr(standalone_mutations, "resolve_cwd", lambda _a: tmp_path)
    monkeypatch.setattr(standalone_mutations, "resolve_project", lambda _a: None)
    monkeypatch.setattr(standalone_mutations, "enroll_for_read", lambda *_a, **_kw: None)

    # --- Part 1: run_push invalidates cached PR status for tracked PR #77 ---
    s1 = cached_get_status(
        drv, "octo/demo", 77, config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert s1["headRefOid"] == "1" * 40 and drv.status_calls == 1

    def _fake_push(branch: str, **_kw: Any) -> dict[str, Any]:
        drv.head_sha = "2" * 40
        return {"pushed": True, "branch": branch, "head_sha": drv.head_sha}

    monkeypatch.setattr(standalone_mutations, "git_push_branch", _fake_push)
    monkeypatch.setattr(
        standalone_mutations,
        "resolve_active_tracked_pr_entry",
        lambda *_a, **_kw: {"repo": "octo/demo", "number": 77, "branch": "feat/x", "state": "open"},
    )
    monkeypatch.setattr(
        standalone_mutations,
        "resolve_target",
        lambda *_a, **_kw: ("octo/demo", None, cfg),
    )

    push_args = argparse.Namespace(
        command="push", repo=None, number=None, protocol=None, api_base=None,
        head=None, workspace=str(tmp_path), title=None, credential_command=None,
        dry_run=False, expected_head=None, expected_remote_head=None, json=True,
    )
    assert standalone_mutations.run_push(push_args, watch_request=watch_request, state_root=state_root) == 0

    s2 = cached_get_status(
        drv, "octo/demo", 77, config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert s2.get("cache_hit") is not True
    assert s2["headRefOid"] == "2" * 40 and drv.status_calls == 2

    # --- Part 2: partial-success run_update (--title succeeds, --reviewer fails) ---
    monkeypatch.setattr(
        standalone_mutations,
        "resolve_pr_target_with_master",
        lambda *_a, **_kw: ("octo/demo", 77, cfg, None),
    )
    drv.fail_reviewer = True
    upd_args = argparse.Namespace(
        command="update", repo="octo/demo", number=77, push=False,
        title="New Title", body=None, body_file=None, reviewer=["bob"],
        allow_mentions=False, work_item=None, dry_run=False, json=True, master_config=None,
    )
    assert standalone_mutations.run_update(upd_args, watch_request=watch_request, state_root=state_root) == 1

    # Even though reviewer request failed, confirmed update_pull already invalidated the cache!
    s3 = cached_get_status(
        drv, "octo/demo", 77, config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert s3.get("cache_hit") is not True
    assert s3["title"] == "New Title" and drv.status_calls == 3

    # --- Part 3: partial-success run_update (--push succeeds, --title fails) ---
    drv.fail_reviewer = False
    drv.fail_update = True

    def _fake_push_3(branch: str, **_kw: Any) -> dict[str, Any]:
        drv.head_sha = "3" * 40
        return {"pushed": True, "branch": branch, "head_sha": drv.head_sha}

    monkeypatch.setattr(standalone_mutations, "git_push_branch", _fake_push_3)
    upd_push_args = argparse.Namespace(
        command="update", repo="octo/demo", number=77, push=True,
        title="Fails", body=None, body_file=None, reviewer=[],
        allow_mentions=False, work_item=None, dry_run=False, json=True, master_config=None,
    )
    assert standalone_mutations.run_update(upd_push_args, watch_request=watch_request, state_root=state_root) == 1

    # Confirmed push already invalidated the cache before update_pull raised!
    s4 = cached_get_status(
        drv, "octo/demo", 77, config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert s4.get("cache_hit") is not True
    assert s4["headRefOid"] == "3" * 40 and drv.status_calls == 5


def test_bundle_leaves_parallel_threads_without_own_head_sha_unbound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    state_root = tmp_path / "parallel-threads-unbound"
    state_root.mkdir()
    _, watch_request = _make_daemon_request(state_root)
    cfg = ResolvedRepoConfig(repo="octo/demo", protocol="github", perspective="reviewer")
    head_sha = "a" * 40

    class _GitHubBundleDriver:
        def get_status(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            return {
                "repo": repo, "number": number, "state": "OPEN",
                "headRefOid": head_sha, "provider": "github",
            }

        def get_threads(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            # Real GitHub threads payload has no head_sha revision field.
            return {
                "repo": repo, "number": number, "provider": "github",
                "threads": [{"id": "PRRT_1", "is_resolved": False, "comments": []}],
            }

    drv = _GitHubBundleDriver()
    res = cached_get_bundle(
        drv, "octo/demo", 61, config=cfg,
        include_checks=False, include_diff=False, include_threads=True,
        watch_request=watch_request, state_root=state_root,
    )
    assert res["status"]["headRefOid"] == head_sha
    assert res["threads"]["threads"][0]["id"] == "PRRT_1"

    key = PRCacheKey(protocol="github", api_base="", repo="octo/demo", number=61)
    cache = get_pr_state_cache(state_root=state_root)
    stored = cache.get_facet(key, "threads")
    assert stored is not None
    assert stored["head_sha"] == ""
    assert cache.get_facet(key, "threads", expected_head_sha=head_sha) is None


def test_daemon_mutable_facets_honor_caller_ttl_including_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    state_root = tmp_path / "ttl-forwarding"
    state_root.mkdir()
    # Configure the daemon's cache with a generous 10s TTL.
    daemon_cache = PRStateCache(state_root=state_root, mutable_ttl_s=10.0)
    monkeypatch.setattr(pr_state_cache, "get_pr_state_cache", lambda state_root=None: daemon_cache)
    _, watch_request = _make_daemon_request(state_root)
    cfg = ResolvedRepoConfig(repo="octo/demo", protocol="github", perspective="reviewer")

    class _CountingDriver:
        def __init__(self) -> None:
            self.status_calls = 0
            self.checks_calls = 0
            self.threads_calls = 0

        def get_status(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.status_calls += 1
            return {"repo": repo, "number": number, "state": "OPEN", "seq": self.status_calls, "headRefOid": "a" * 40}

        def get_checks(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.checks_calls += 1
            return {"repo": repo, "number": number, "head_sha": "a" * 40, "seq": self.checks_calls, "checks": []}

        def get_threads(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.threads_calls += 1
            return {"repo": repo, "number": number, "head_sha": "a" * 40, "seq": self.threads_calls, "threads": []}

    drv = _CountingDriver()
    # Seed daemon cache under 10s caller TTL.
    monkeypatch.setenv(PR_CACHE_TTL_ENV, "10")
    cached_get_status(drv, "octo/demo", 62, config=cfg, watch_request=watch_request, state_root=state_root)
    cached_get_checks(drv, "octo/demo", 62, config=cfg, watch_request=watch_request, state_root=state_root)
    cached_get_threads(drv, "octo/demo", 62, config=cfg, watch_request=watch_request, state_root=state_root)
    assert (drv.status_calls, drv.checks_calls, drv.threads_calls) == (1, 1, 1)

    # Caller with TTL=0 must NEVER receive cached entries even though daemon TTL is 10s!
    monkeypatch.setenv(PR_CACHE_TTL_ENV, "0")
    st_live = cached_get_status(drv, "octo/demo", 62, config=cfg, watch_request=watch_request, state_root=state_root)
    ck_live = cached_get_checks(drv, "octo/demo", 62, config=cfg, watch_request=watch_request, state_root=state_root)
    th_live = cached_get_threads(drv, "octo/demo", 62, config=cfg, watch_request=watch_request, state_root=state_root)
    assert st_live.get("cache_hit") is not True and st_live["seq"] == 2
    assert ck_live.get("cache_hit") is not True and ck_live["seq"] == 2
    assert th_live.get("cache_hit") is not True and th_live["seq"] == 2

    # Caller with TTL=10 hits the fresh daemon cache entries.
    monkeypatch.setenv(PR_CACHE_TTL_ENV, "10")
    st_hit = cached_get_status(drv, "octo/demo", 62, config=cfg, watch_request=watch_request, state_root=state_root)
    assert st_hit["cache_hit"] is True and st_hit["seq"] == 2
    assert drv.status_calls == 2


def test_github_named_base_file_reads_cache_resolved_merge_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    state_root = tmp_path / "merge-base-cache"
    state_root.mkdir()
    _, watch_request = _make_daemon_request(state_root)
    cfg = ResolvedRepoConfig(repo="octo/demo", protocol="github", perspective="reviewer")

    class _GitHubBaseDriver:
        def __init__(self) -> None:
            self.head_sha = "1" * 40
            self.target_sha = "2" * 40
            self.merge_base_sha = "3" * 40
            self.file_calls = 0

        def get_status(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            # GitHub status exposes headRefOid and target_sha, not merge_base_sha.
            return {
                "repo": repo, "number": number, "state": "OPEN",
                "headRefOid": self.head_sha, "target_sha": self.target_sha,
                "provider": "github",
            }

        def get_file(
            self, repo: str, number: int | None, rel_path: str, *, ref: str, **_kw: Any,
        ) -> dict[str, Any]:
            self.file_calls += 1
            sha = self.merge_base_sha if ref == "base" else self.target_sha
            payload: dict[str, Any] = {
                "repo": repo, "path": rel_path, "ref": ref,
                "commit_sha": sha, "content": f"content@{sha[:6]}\n",
            }
            if ref == "base":
                payload["head_sha"] = self.head_sha
                payload["target_sha"] = self.target_sha
            return payload

    drv = _GitHubBaseDriver()
    # First --ref base call resolves merge base via driver and caches (head, target) -> merge_base + blob.
    b1 = cached_get_file(
        drv, "octo/demo", 63, "src/a.py", ref="base", is_sha=False,
        start_line=None, end_line=None, max_bytes=65536,
        config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert b1["commit_sha"] == "3" * 40 and b1["ref"] == "base"
    assert b1.get("cache_hit") is not True and drv.file_calls == 1

    # Second --ref base call for the same (head, target) hits merge-base cache + immutable blob cache!
    b2 = cached_get_file(
        drv, "octo/demo", 63, "src/a.py", ref="base", is_sha=False,
        start_line=None, end_line=None, max_bytes=65536,
        config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert b2["cache_hit"] is True and b2["ref"] == "base"
    assert b2["commit_sha"] == "3" * 40 and b2["content"] == f"content@{'3' * 6}\n"
    assert drv.file_calls == 1

    # Advancing head_sha misses the old (head, target) merge-base entry and resolves the new merge base.
    drv.head_sha = "4" * 40
    drv.merge_base_sha = "5" * 40
    invalidate_pr_state_cache("octo/demo", 63, config=cfg, watch_request=watch_request, state_root=state_root)
    b3 = cached_get_file(
        drv, "octo/demo", 63, "src/a.py", ref="base", is_sha=False,
        start_line=None, end_line=None, max_bytes=65536,
        config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert b3.get("cache_hit") is not True and b3["commit_sha"] == "5" * 40
    assert drv.file_calls == 2


def test_status_resolve_threads_forces_live_thread_read_past_cached_empty_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    state_root = tmp_path / "resolve-force-live"
    state_root.mkdir()
    _, watch_request = _make_daemon_request(state_root)
    cfg = ResolvedRepoConfig(repo="octo/demo", protocol="github", perspective="reviewer")

    class _DynamicThreadsDriver:
        def __init__(self) -> None:
            self.threads: list[dict[str, Any]] = []
            self.thread_reads = 0
            self.resolved: list[str] = []

        def get_status(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            return {"repo": repo, "number": number, "state": "OPEN", "headRefOid": "a" * 40, "provider": "github"}

        def get_threads(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.thread_reads += 1
            return {"repo": repo, "number": number, "threads": list(self.threads)}

        def set_thread_resolved(
            self, _repo: str, _number: int, thread_id: str, *, resolved: bool, **_kw: Any,
        ) -> dict[str, Any]:
            self.resolved.append(thread_id)
            for t in self.threads:
                if t["id"] == thread_id:
                    t["is_resolved"] = resolved
            return {"id": thread_id, "is_resolved": resolved}

    drv = _DynamicThreadsDriver()
    # Populate thread cache with an empty list.
    cached_get_threads(drv, "octo/demo", 64, config=cfg, watch_request=watch_request, state_root=state_root)
    assert drv.thread_reads == 1

    # A new unresolved thread arrives on the forge while the empty list is still within TTL.
    drv.threads.append({"id": "t-new", "is_resolved": False, "comments": [{"id": "c1", "body": "fix"}]})
    monkeypatch.setattr(standalone_cli, "resolve_pr_target", lambda _a, **_kw: ("octo/demo", 64, cfg))
    monkeypatch.setattr(standalone_cli, "_refine_config_from_master", lambda _a, _r, c, **_kw: (c, None))
    monkeypatch.setattr(standalone_cli, "enroll_for_review_lifecycle", lambda *_a, **_kw: None)
    monkeypatch.setattr(standalone_cli, "observe_snapshot", lambda *_a, **_kw: None)
    monkeypatch.setattr(standalone_cli, "get_protocol_driver", lambda _p: drv)

    args = argparse.Namespace(
        all=False, repo="octo/demo", number=64, no_live=False, direct=False, refresh=False,
        threads=False, resolve_threads=True, json=True, out_format=None, master_config=None,
    )
    assert standalone_cli.run_status(args, watch_request=watch_request, state_root=state_root) == 0
    assert drv.thread_reads == 2
    assert drv.resolved == ["t-new"]


def test_review_and_close_invalidate_cache_on_partial_failure_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    state_root = tmp_path / "exceptional-invalidation"
    state_root.mkdir()
    _, watch_request = _make_daemon_request(state_root)
    cfg = ResolvedRepoConfig(repo="octo/demo", protocol="github", perspective="reviewer")

    class _PartialFailureDriver:
        def __init__(self) -> None:
            self.threads: list[dict[str, Any]] = []
            self.thread_reads = 0

        def get_status(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            return {"repo": repo, "number": number, "state": "OPEN", "headRefOid": "a" * 40, "provider": "github"}

        def get_threads(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.thread_reads += 1
            return {"repo": repo, "number": number, "threads": list(self.threads)}

        def submit_review(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            # Simulate posting inline review comments before vote submission fails.
            self.threads.append({"id": "partial-review-comment", "is_resolved": False, "comments": []})
            raise ProtocolError("simulated vote submission failure after comments posted")

        def close_pull(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            # Simulate posting closing comment before state transition fails.
            self.threads.append({"id": "partial-close-comment", "is_resolved": False, "comments": []})
            raise ProtocolError("simulated close transition failure after comment posted")

    drv = _PartialFailureDriver()
    monkeypatch.setattr(standalone_mutations, "get_protocol_driver", lambda _p: drv)
    monkeypatch.setattr(
        standalone_mutations,
        "resolve_pr_target_with_master",
        lambda *_a, **_kw: ("octo/demo", 65, cfg, None),
    )

    # 1. Partial failure in run_review must still invalidate cached threads!
    cached_get_threads(drv, "octo/demo", 65, config=cfg, watch_request=watch_request, state_root=state_root)
    assert drv.thread_reads == 1

    rev_args = argparse.Namespace(
        command="review", repo="octo/demo", number=65, event="approve", body="looks good",
        body_file=None, comments_file=None, allow_mentions=False, expected_head=None,
        operation_id=None, dry_run=False, json=True, master_config=None,
    )
    assert standalone_mutations.run_review(rev_args, watch_request=watch_request, state_root=state_root) == 1
    after_rev = cached_get_threads(
        drv, "octo/demo", 65, config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert after_rev.get("cache_hit") is not True
    assert any(t["id"] == "partial-review-comment" for t in after_rev["threads"])

    # 2. Partial failure in run_close_or_abandon must still invalidate cached threads!
    close_args = argparse.Namespace(
        command="close", repo="octo/demo", number=65, confirm=True, comment="closing now",
        comment_file=None, expected_head=None, operation_id=None, dry_run=False,
        json=True, master_config=None,
    )
    assert standalone_mutations.run_close_or_abandon(close_args, watch_request=watch_request, state_root=state_root) == 1
    after_close = cached_get_threads(
        drv, "octo/demo", 65, config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert after_close.get("cache_hit") is not True
    assert any(t["id"] == "partial-close-comment" for t in after_close["threads"])


def test_pr_lock_failure_refuses_unlocked_invalidate_and_put(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    cache = PRStateCache(state_root=tmp_path)
    key = PRCacheKey(protocol="github", api_base="", repo="octo/demo", number=91)
    assert cache.put_facet(key, "status", {"state": "OPEN"}, head_sha="a" * 40) is True
    assert cache.current_generation(key) == 0

    @contextmanager
    def _failed_lock(_k: PRCacheKey) -> Any:
        yield False

    monkeypatch.setattr(cache, "_pr_lock", _failed_lock)
    monkeypatch.setattr(pr_state_cache, "get_pr_state_cache", lambda state_root=None: cache)

    # Unlocked invalidate must NOT bump generation or delete records.
    assert cache.invalidate(key) < 0
    assert cache.current_generation(key) == 0
    assert cache.get_facet(key, "status") is not None

    daemon_resp = handle_daemon_cache_request(
        "pr_cache_invalidate",
        {"repo": "octo/demo", "number": 91, "protocol": "github", "api_base": ""},
        state_root=tmp_path,
    )
    assert daemon_resp["ok"] is False
    assert cache.current_generation(key) == 0
    assert cache.get_facet(key, "status") is not None

    # Unlocked put_facet must also return False without mutating state.
    assert cache.put_facet(key, "checks", {"state": "success"}, head_sha="a" * 40) is False
    assert cache.get_facet(key, "checks") is None


def test_cold_cached_get_diff_skips_status_lookup_and_caches_for_repeat_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    state_root = tmp_path / "cold-diff"
    state_root.mkdir()
    _, watch_request = _make_daemon_request(state_root)
    cfg = ResolvedRepoConfig(repo="octo/demo", protocol="github", perspective="reviewer")

    class _ColdDiffDriver:
        def __init__(self) -> None:
            self.status_calls = 0
            self.diff_calls = 0
            self.head_sha = "a" * 40
            self.target_sha = "b" * 40

        def get_status(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.status_calls += 1
            return {
                "repo": repo, "number": number, "state": "OPEN",
                "headRefOid": self.head_sha, "target_sha": self.target_sha,
            }

        def get_diff(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.diff_calls += 1
            return {
                "repo": repo, "number": number,
                "head_sha": self.head_sha, "target_sha": self.target_sha,
                "diff": "diff --git a/x.py b/x.py\n+ok\n",
            }

    drv = _ColdDiffDriver()
    # Cold read: no cached diff exists -> MUST call get_diff directly with ZERO get_status calls!
    d1 = cached_get_diff(
        drv, "octo/demo", 92, config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert d1.get("cache_hit") is not True
    assert drv.status_calls == 0 and drv.diff_calls == 1

    # Repeat read: cached diff exists -> resolves revision via status and hits immutable diff cache!
    d2 = cached_get_diff(
        drv, "octo/demo", 92, config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert d2["cache_hit"] is True and drv.diff_calls == 1


def test_merge_base_cache_binds_to_live_file_pair_not_stale_cached_status_on_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    state_root = tmp_path / "mb-push-race"
    state_root.mkdir()
    _, watch_request = _make_daemon_request(state_root)
    cfg = ResolvedRepoConfig(repo="octo/demo", protocol="github", perspective="reviewer")

    h1, t1 = "1" * 40, "2" * 40
    h2, t2, mb2 = "4" * 40, "2" * 40, "5" * 40

    class _PushRaceDriver:
        def get_status(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            return {"repo": repo, "number": number, "state": "OPEN", "headRefOid": h1, "target_sha": t1}

        def get_file(
            self, repo: str, _number: int | None, rel_path: str, *, ref: str, **_kw: Any,
        ) -> dict[str, Any]:
            # PR advanced to (h2, t2) with merge base mb2 between status read and get_file(ref="base").
            return {
                "repo": repo, "path": rel_path, "ref": ref,
                "commit_sha": mb2, "head_sha": h2, "target_sha": t2,
                "content": "mb2-content\n",
            }

    drv = _PushRaceDriver()
    # Seed cached status at (h1, t1).
    cached_get_status(drv, "octo/demo", 93, config=cfg, watch_request=watch_request, state_root=state_root)
    # Fetch --ref base: live get_file resolves (h2, t2) -> mb2.
    res = cached_get_file(
        drv, "octo/demo", 93, "src/a.py", ref="base", is_sha=False,
        start_line=None, end_line=None, max_bytes=65536,
        config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert res["commit_sha"] == mb2
    key = PRCacheKey(protocol="github", api_base="", repo="octo/demo", number=93)
    cache = get_pr_state_cache(state_root=state_root)
    # Stale status pair (h1, t1) MUST NOT be poisoned with mb2; exact live pair (h2, t2) IS cached!
    assert cache.get_merge_base(key, head_sha=h1, target_sha=t1) == ""
    assert cache.get_merge_base(key, head_sha=h2, target_sha=t2) == mb2


def test_bundle_and_file_cli_parsers_accept_refresh_flag() -> None:
    parser = cli_main.build_parser()
    b_default = parser.parse_args(["bundle", "--repo", "octo/demo", "--number", "1"])
    b_refresh = parser.parse_args(["bundle", "--repo", "octo/demo", "--number", "1", "--refresh"])
    assert b_default.refresh is False
    assert b_refresh.refresh is True

    f_default = parser.parse_args(["file", "--repo", "octo/demo", "--number", "1", "--path", "src/a.py"])
    f_refresh = parser.parse_args(["file", "--repo", "octo/demo", "--number", "1", "--path", "src/a.py", "--refresh"])
    assert f_default.refresh is False
    assert f_refresh.refresh is True


def test_non_persistent_watch_daemon_refuses_pr_cache_requests_with_zero_fs_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests.watch_daemon import WatchDaemon

    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    # Point default state_dir() at an isolated sentinel root with an existing cache record
    # so any accidental disk read/write/delete would be caught immediately.
    sentinel_root = tmp_path / "real-runtime-state"
    sentinel_root.mkdir()
    monkeypatch.setattr(pr_state_cache, "state_dir", lambda: sentinel_root)
    sentinel_cache = PRStateCache(state_root=sentinel_root)
    key = PRCacheKey(protocol="github", api_base="", repo="octo/demo", number=99)
    assert sentinel_cache.put_facet(key, "status", {"state": "OPEN"}, head_sha="a" * 40) is True
    before_files = {
        str(p.relative_to(sentinel_cache.cache_dir)): p.read_bytes()
        for p in sentinel_cache.cache_dir.rglob("*")
        if p.is_file()
    }

    daemon = WatchDaemon(fetch=lambda _r, _n: PRSnapshot(pr_state="open"), persist=False)
    explicit_dir = tmp_path / "non-persist-explicit"
    daemon_explicit = WatchDaemon(
        fetch=lambda _r, _n: PRSnapshot(pr_state="open"), persist=False, state_root=explicit_dir,
    )
    req_base: dict[str, Any] = {
        "repo": "octo/demo", "number": 99, "protocol": "github", "api_base": "", "entry_kind": "status",
    }
    for d in (daemon, daemon_explicit):
        r_get = d.compute("pr_cache_get", dict(req_base))
        r_put = d.compute("pr_cache_put", {**req_base, "data": {"state": "CLOSED"}})
        r_inv = d.compute("pr_cache_invalidate", dict(req_base))
        assert r_get["ok"] is False and "non-persistent" in str(r_get.get("error", ""))
        assert r_put["ok"] is False and "non-persistent" in str(r_put.get("error", ""))
        assert r_inv["ok"] is False and "non-persistent" in str(r_inv.get("error", ""))

    # Zero filesystem effects on either the default runtime state root or explicit state_root.
    after_files = {
        str(p.relative_to(sentinel_cache.cache_dir)): p.read_bytes()
        for p in sentinel_cache.cache_dir.rglob("*")
        if p.is_file()
    }
    assert after_files == before_files
    assert not explicit_dir.exists()



