"""Regression tests for PR cache lock deadlines, cross-process pruning, cold file reads, and best-effort diff probes."""

from __future__ import annotations

import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import protocol_file_helpers
from agent_pull_requests.dynamic_subscriptions import DynamicSubscriptionStore
from agent_pull_requests.dynamic_subscriptions_daemon import handle_dynamic_request
from agent_pull_requests.pr_state_cache import (
    PR_CACHE_DISABLE_ENV,
    PRUNE_INTERVAL_S,
    PRCacheKey,
    PRStateCache,
)
from agent_pull_requests.pr_state_cache_helpers import _thread_lock_for
from agent_pull_requests.pr_state_cache_ops import (
    cached_get_bundle,
    cached_get_checks,
    cached_get_file,
)
from agent_pull_requests.protocol_base import ProtocolError, ResolvedToken, http_request
from agent_pull_requests.protocol_gitea import GiteaProtocolDriver
from agent_pull_requests.protocol_github import GitHubProtocolDriver
from agent_pull_requests.repo_config import ResolvedRepoConfig
from agent_pull_requests.watch_contract import PRSnapshot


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


class _LoopbackHTTP:
    def __init__(self, handler_fn: Any) -> None:
        class _H(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                headers = {k.lower(): v for k, v in self.headers.items()}
                status, resp_hdrs, body = handler_fn("GET", self.path, headers, b"")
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


def test_pr_lock_single_deadline_times_out_promptly_when_tlock_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    cache = PRStateCache(state_root=tmp_path)
    key = PRCacheKey(protocol="github", api_base="", repo="octo/demo", number=201)
    tlock = _thread_lock_for(cache._lock_path(key))

    held = threading.Event()
    release = threading.Event()

    def _holder() -> None:
        with tlock:
            held.set()
            release.wait(timeout=5.0)

    t = threading.Thread(target=_holder)
    t.start()
    try:
        assert held.wait(timeout=5.0)
        start = time.monotonic()
        with cache._pr_lock(key, timeout_s=0.05) as acquired:
            elapsed = time.monotonic() - start
            assert acquired is False
        assert elapsed < 1.0
    finally:
        release.set()
        t.join(timeout=5.0)

    with cache._pr_lock(key, timeout_s=1.0) as acquired:
        assert acquired is True


def test_short_lived_cli_processes_prune_expired_artifacts_via_prune_stamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    cache_dir = tmp_path / "pr-cache"
    shard_aa = cache_dir / "shards" / "aa"
    shard_bb = cache_dir / "shards" / "bb"
    shard_aa.mkdir(parents=True, exist_ok=True)
    shard_bb.mkdir(parents=True, exist_ok=True)
    now = time.time()
    old_exp = now - 600.0

    seeder = PRStateCache(state_root=tmp_path, immutable_ttl_s=60.0)
    art1 = shard_aa / "aaaa-diff-old1.json"
    art1.write_text('{"version":1}', encoding="utf-8")
    seeder._index_entry(art1, expires_at=old_exp)

    key = PRCacheKey(protocol="github", api_base="", repo="octo/demo", number=202)
    # Process 1 (missing .prune-stamp): single write triggers bounded indexed pruning pass.
    proc1 = PRStateCache(state_root=tmp_path, immutable_ttl_s=60.0)
    assert proc1.put_facet(key, "status", {"state": "OPEN"}, head_sha="a" * 40, now=now) is True
    assert not art1.exists()
    assert (cache_dir / ".prune-stamp").is_file()

    # Process 2 (fresh .prune-stamp): single write does NOT prune immediately.
    art2 = shard_bb / "bbbb-diff-old2.json"
    art2.write_text('{"version":1}', encoding="utf-8")
    seeder._index_entry(art2, expires_at=old_exp)
    proc2 = PRStateCache(state_root=tmp_path, immutable_ttl_s=60.0)
    assert proc2.put_facet(key, "status", {"state": "OPEN"}, head_sha="a" * 40, now=now + 1.0) is True
    assert art2.exists()

    # Process 3 (stale .prune-stamp >= PRUNE_INTERVAL_S): single write prunes art2.
    stale_stamp = now - PRUNE_INTERVAL_S - 5.0
    os.utime(cache_dir / ".prune-stamp", (stale_stamp, stale_stamp))
    proc3 = PRStateCache(state_root=tmp_path, immutable_ttl_s=60.0)
    assert proc3.put_facet(key, "status", {"state": "OPEN"}, head_sha="a" * 40, now=now) is True
    assert not art2.exists()


def test_repeated_short_lived_instances_prune_past_permanent_prefix_and_refreshed_shard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests.pr_state_cache import PRUNE_CANDIDATES_PER_PASS

    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    cache_dir = tmp_path / "pr-cache"
    shard_00 = cache_dir / "shards" / "00"
    shard_ff = cache_dir / "shards" / "ff"
    shard_00.mkdir(parents=True, exist_ok=True)
    shard_ff.mkdir(parents=True, exist_ok=True)
    now = time.time()
    expired_at = now - 600.0

    seeder = PRStateCache(state_root=tmp_path, immutable_ttl_s=60.0)
    # 5,000 permanent generation/lock files (> 4,096 raw-scan cap) in cache_dir must NEVER starve pruning.
    for i in range(2500):
        (cache_dir / f"{i:06x}-gen.json").write_text('{"version":1,"generation":1}', encoding="utf-8")
        (cache_dir / f"{i:06x}.lock").write_text("1", encoding="utf-8")

    # > 256 continually refreshed fresh artifacts in prefix shard "00".
    fresh_prefix: list[Path] = []
    seed_rows: list[tuple[str, float]] = []
    for i in range(PRUNE_CANDIDATES_PER_PASS + 24):
        f = shard_00 / f"00{i:04d}-file-fresh.json"
        f.write_text('{"version":1}', encoding="utf-8")
        seed_rows.append((seeder._rel_path(f), now + 3600.0))
        fresh_prefix.append(f)

    # Expired artifacts in later shard "ff".
    expired_tail = [shard_ff / f"ff{i:04d}-diff-stale.json" for i in range(4)]
    for art in expired_tail:
        art.write_text('{"version":1}', encoding="utf-8")
        seed_rows.append((seeder._rel_path(art), expired_at))
    seeder._expiry_index.upsert_many(seed_rows)

    key = PRCacheKey(protocol="github", api_base="", repo="octo/demo", number=205)

    # Short-lived CLI run: indexed query jumps directly to expired entries with zero directory scans!
    run1 = PRStateCache(state_root=tmp_path, immutable_ttl_s=60.0)
    assert run1.put_facet(key, "status", {"state": "OPEN"}, head_sha="a" * 40, now=now) is True
    assert all(not art.exists() for art in expired_tail)
    assert all(f.exists() for f in fresh_prefix)


def test_same_shard_expired_tail_pruned_across_short_lived_instances_without_dir_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import pr_state_cache

    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(pr_state_cache, "PRUNE_CANDIDATES_PER_PASS", 2)
    shard_00 = tmp_path / "pr-cache" / "shards" / "00"
    shard_00.mkdir(parents=True, exist_ok=True)
    now = time.time()

    seeder = PRStateCache(state_root=tmp_path, immutable_ttl_s=60.0)
    # 280 fresh entries lexicographically precede 3 expired tail entries INSIDE THE SAME SHARD "00".
    fresh_prefix: list[Path] = []
    seed_rows: list[tuple[str, float]] = []
    for i in range(280):
        f = shard_00 / f"00{i:04d}-file-fresh.json"
        f.write_text('{"version":1}', encoding="utf-8")
        seed_rows.append((seeder._rel_path(f), now + 3600.0))
        fresh_prefix.append(f)

    same_shard_expired = [shard_00 / f"zz{i:04d}-diff-expired.json" for i in range(3)]
    for i, art in enumerate(same_shard_expired):
        art.write_text('{"version":1}', encoding="utf-8")
        seed_rows.append((seeder._rel_path(art), now - 600.0 + i))
    seeder._expiry_index.upsert_many(seed_rows)

    key = PRCacheKey(protocol="github", api_base="", repo="octo/demo", number=206)

    # Short-lived CLI run #1: prunes oldest 2 expired entries (bounded by PRUNE_CANDIDATES_PER_PASS=2).
    run1 = PRStateCache(state_root=tmp_path, immutable_ttl_s=60.0)
    assert run1.put_facet(key, "status", {"state": "OPEN"}, head_sha="a" * 40, now=now) is True
    assert not same_shard_expired[0].exists() and not same_shard_expired[1].exists()
    assert same_shard_expired[2].exists()

    # Keep prefix refreshed and advance past PRUNE_INTERVAL_S.
    later = now + PRUNE_INTERVAL_S + 5.0
    run2 = PRStateCache(state_root=tmp_path, immutable_ttl_s=60.0)
    assert run2.put_facet(key, "status", {"state": "OPEN"}, head_sha="a" * 40, now=later) is True
    assert not same_shard_expired[2].exists()
    assert all(f.exists() for f in fresh_prefix)


def test_cold_cached_get_file_skips_status_lookup_for_head_and_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    state_root = tmp_path / "cold-file"
    state_root.mkdir()
    watch_request = _make_daemon_request(state_root)
    cfg = ResolvedRepoConfig(repo="octo/demo", protocol="github", perspective="reviewer")
    head_sha, target_sha, mb_sha = "1" * 40, "2" * 40, "3" * 40

    class _ColdFileDriver:
        def __init__(self) -> None:
            self.status_calls = 0
            self.file_calls: list[tuple[str, str]] = []

        def get_status(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.status_calls += 1
            return {"repo": repo, "number": number, "state": "OPEN", "headRefOid": head_sha, "target_sha": target_sha}

        def get_file(
            self, repo: str, _number: int | None, rel_path: str, *, ref: str, **_kw: Any,
        ) -> dict[str, Any]:
            self.file_calls.append((ref, rel_path))
            sha = head_sha if ref == "head" else mb_sha
            out: dict[str, Any] = {"repo": repo, "path": rel_path, "ref": ref, "commit_sha": sha, "content": f"{ref}\n"}
            if ref == "base":
                out["head_sha"] = head_sha
                out["target_sha"] = target_sha
            return out

    drv = _ColdFileDriver()
    f_head = cached_get_file(
        drv, "octo/demo", 203, "src/a.py", ref="head", is_sha=False,
        start_line=None, end_line=None, max_bytes=65536,
        config=cfg, watch_request=watch_request, state_root=state_root,
    )
    f_base = cached_get_file(
        drv, "octo/demo", 203, "src/b.py", ref="base", is_sha=False,
        start_line=None, end_line=None, max_bytes=65536,
        config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert f_head["content"] == "head\n" and f_base["content"] == "base\n"
    assert drv.status_calls == 0

    # Repeat read of src/a.py hits immutable file cache without re-fetching blob.
    f_head_2 = cached_get_file(
        drv, "octo/demo", 203, "src/a.py", ref="head", is_sha=False,
        start_line=None, end_line=None, max_bytes=65536,
        config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert f_head_2["cache_hit"] is True and drv.file_calls.count(("head", "src/a.py")) == 1


def test_github_and_gitea_diff_succeed_unpinned_when_revision_probes_raise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _gh_handler(
        method: str, path: str, headers: dict[str, str], _raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        if method == "GET" and path == "/api/v3/repos/octo/demo/pulls/9" and headers.get("accept") == "application/vnd.github.v3.diff":
            return 200, {"Content-Type": "text/plain"}, b"diff --git a/a.py b/a.py\n+gh-ok\n"
        return 404, {"Content-Type": "application/json"}, b'{"message":"not found"}'

    gh_srv = _LoopbackHTTP(_gh_handler)
    try:
        gh_cfg = ResolvedRepoConfig(
            repo="octo/demo", protocol="github", perspective="reviewer",
            api_base=f"{gh_srv.base_url}/api/v3",
        )
        gh_tok = ResolvedToken(value="gh-tok", auth_kind="bearer")
        gh_drv = GitHubProtocolDriver()

        def _raise_probe(*_a: Any, **_kw: Any) -> Any:
            raise ProtocolError("probe down")

        monkeypatch.setattr(gh_drv, "_rest", _raise_probe)
        gh_res = gh_drv.get_diff("octo/demo", 9, config=gh_cfg, token=gh_tok)
        assert "+gh-ok" in gh_res["diff"] and "head_sha" not in gh_res

        # /compare raising ProtocolError falls back cleanly to plain PR diff.
        monkeypatch.setattr(
            gh_drv, "_rest",
            lambda *_a, **_kw: (200, {"head": {"sha": "a" * 40}, "base": {"sha": "b" * 40}}),
        )
        def _failing_compare(method: str, url: str, **kw: Any) -> Any:
            if "/compare/" in url:
                raise ProtocolError("compare transport failure")
            return http_request(method, url, **kw)

        monkeypatch.setattr(protocol_file_helpers, "http_request", _failing_compare)
        gh_res2 = gh_drv.get_diff("octo/demo", 9, config=gh_cfg, token=gh_tok)
        assert "+gh-ok" in gh_res2["diff"] and gh_res2.get("head_sha") == "a" * 40
    finally:
        gh_srv.close()

    def _gt_handler(
        method: str, path: str, _headers: dict[str, str], _raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        if method == "GET" and path == "/api/v1/repos/org/app/pulls/4.diff":
            return 200, {"Content-Type": "text/plain"}, b"diff --git a/x.go b/x.go\n+gt-ok\n"
        return 404, {"Content-Type": "application/json"}, b'{"message":"not found"}'

    gt_srv = _LoopbackHTTP(_gt_handler)
    try:
        gt_cfg = ResolvedRepoConfig(
            repo="org/app", protocol="gitea", perspective="reviewer", api_base=gt_srv.base_url,
        )
        gt_tok = ResolvedToken(value="gt-tok", auth_kind="token")
        gt_drv = GiteaProtocolDriver()

        def _raise_gt_probe(*_a: Any, **_kw: Any) -> Any:
            raise ProtocolError("probe down")

        monkeypatch.setattr(gt_drv, "_request", _raise_gt_probe)
        gt_res = gt_drv.get_diff("org/app", 4, config=gt_cfg, token=gt_tok)
        assert "+gt-ok" in gt_res["diff"] and "head_sha" not in gt_res
    finally:
        gt_srv.close()


def test_bundle_reconciles_warm_h1_status_and_diff_when_checks_advance_to_h2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests.policy_extensions import (
        PolicyObservationConfig,
        PolicyRule,
        ensure_checks_policy_evaluated,
    )

    monkeypatch.delenv(PR_CACHE_DISABLE_ENV, raising=False)
    state_root = tmp_path / "bundle-h1-to-h2"
    state_root.mkdir()
    watch_request = _make_daemon_request(state_root)
    policy_cfg = PolicyObservationConfig(
        rules=(PolicyRule(kind="blocking", name="ci"),),
    )
    cfg = ResolvedRepoConfig(
        repo="octo/demo",
        protocol="github",
        perspective="reviewer",
        policy_config=policy_cfg,
    )

    h1 = "1" * 40
    h2 = "2" * 40
    base = "b" * 40

    class _AdvancingDriver:
        def __init__(self) -> None:
            self.head_sha = h1
            self.calls: list[str] = []

        def get_status(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.calls.append(f"status:{self.head_sha[:4]}")
            return {
                "repo": repo, "number": number, "state": "OPEN",
                "headRefOid": self.head_sha, "target_sha": base, "provider": "github",
            }

        def get_checks(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.calls.append(f"checks:{self.head_sha[:4]}")
            return {
                "repo": repo, "number": number, "head_sha": self.head_sha,
                "state": "success",
                "checks": [{"name": "ci", "kind": "check_run", "status": "completed", "conclusion": "success"}],
            }

        def get_threads(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.calls.append("threads")
            return {"repo": repo, "number": number, "threads": []}

        def get_diff(self, repo: str, number: int, **_kw: Any) -> dict[str, Any]:
            self.calls.append(f"diff:{self.head_sha[:4]}")
            return {
                "repo": repo, "number": number, "head_sha": self.head_sha,
                "target_sha": base, "diff": f"diff@{self.head_sha[:6]}\n",
            }

    drv = _AdvancingDriver()
    # 1. Warm H1 caches for status, diff, threads, and checks.
    b1 = cached_get_bundle(
        drv, "octo/demo", 301, config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert b1["status"]["headRefOid"] == h1
    assert b1["diff"]["head_sha"] == h1
    assert b1["checks"]["head_sha"] == h1

    # 2. PR advances to H2 and a standalone checks read caches H2 checks while H1 status/diff remain warm.
    drv.head_sha = h2
    cached_get_checks(
        drv, "octo/demo", 301, config=cfg, watch_request=watch_request,
        state_root=state_root, force_refresh=True,
    )

    # 3. Bundle sees cached H1 status + H2 checks -> refreshes status to H2 and re-fetches H2 diff!
    b2 = cached_get_bundle(
        drv, "octo/demo", 301, config=cfg, watch_request=watch_request, state_root=state_root,
    )
    assert b2["status"]["headRefOid"] == h2
    assert b2["checks"]["head_sha"] == h2
    assert b2["diff"]["head_sha"] == h2
    assert b2["diff"]["diff"] == f"diff@{h2[:6]}\n"

    # 4. Policy evaluation succeeds cleanly with zero head-mismatch errors!
    evaluated = ensure_checks_policy_evaluated(
        b2["checks"], config=cfg, driver=drv, repo="octo/demo", number=301, status=b2["status"],
    )
    summary = evaluated["policy_summary"]
    assert summary["extension_errors"] == []

