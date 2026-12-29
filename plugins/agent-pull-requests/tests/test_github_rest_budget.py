"""Fixture tests for bounded GitHub REST request budgeting and conditional ETag GET caching."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from agent_pull_requests.github_rest_budget import (
    BUDGET_MAX_REQUESTS_ENV,
    BUDGET_WATCH_RESERVE_ENV,
    PROTOCOL,
    GitHubRestBudget,
    RestBudgetConfig,
    RestBudgetExceededError,
)
from agent_pull_requests.protocol_base import ProtocolError, ResolvedToken
from agent_pull_requests.protocol_drivers import (
    clear_binding_caches,
    get_protocol_driver,
    github_rest_budget_status,
    standalone_rest_poll_pull,
)
from agent_pull_requests.protocol_github import GitHubProtocolDriver
from agent_pull_requests.repo_config import ResolvedRepoConfig
from agent_pull_requests.watch_contract import PRSnapshot
from agent_pull_requests.watch_daemon import WatchDaemon

HandlerFn = Callable[[str, str, dict[str, str], bytes], tuple[int, dict[str, str], bytes]]


class _FakeClock:
    def __init__(self, wall: float = 1_800_000_000.0, mono: float = 1_000.0) -> None:
        self.wall = wall
        self.mono = mono

    def wall_time(self) -> float:
        return self.wall

    def mono_time(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds


class _LoopbackServer:
    def __init__(self, handler_fn: HandlerFn) -> None:
        self.calls: list[tuple[str, str, dict[str, str], bytes]] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                outer.calls.append((self.command, self.path, hdrs, raw))
                status, resp_hdrs, resp_body = handler_fn(self.command, self.path, hdrs, raw)
                self.send_response(status)
                for hk, hv in resp_hdrs.items():
                    self.send_header(hk, hv)
                self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                if resp_body:
                    self.wfile.write(resp_body)

            def do_GET(self) -> None:
                self._handle()

            def do_POST(self) -> None:
                self._handle()

            def do_PUT(self) -> None:
                self._handle()

            def do_PATCH(self) -> None:
                self._handle()

            def do_DELETE(self) -> None:
                self._handle()

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def _json_resp(
    status: int, obj: Any, *, headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    return status, hdrs, json.dumps(obj).encode("utf-8")


def _pr_body(
    number: int = 9, *, sha: str = "sha111", title: str = "Demo PR", merged: bool = False,
) -> dict[str, Any]:
    return {
        "number": number,
        "state": "closed" if merged else "open",
        "merged": merged,
        "draft": False,
        "title": title,
        "head": {"sha": sha},
        "base": {"sha": "base000"},
        "mergeable_state": "clean",
        "updated_at": "2026-12-29T00:00:00Z",
    }


def test_conditional_etag_200_304_update_and_identity_isolation() -> None:
    clock = _FakeClock()
    etag_val = ['"pr-v1"']
    sha_val = ["sha-v1"]
    remaining_val = [4999]

    def _handler(
        method: str, path: str, headers: dict[str, str], raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        if method == "GET" and path == "/api/v3/repos/octo/demo/pulls/9":
            if headers.get("if-none-match") == etag_val[0]:
                return 304, {
                    "ETag": etag_val[0],
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Remaining": str(remaining_val[0]),
                    "X-RateLimit-Reset": str(int(clock.wall + 3600)),
                }, b""
            remaining_val[0] -= 1
            return _json_resp(
                200,
                _pr_body(9, sha=sha_val[0]),
                headers={
                    "ETag": etag_val[0],
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Remaining": str(remaining_val[0]),
                    "X-RateLimit-Reset": str(int(clock.wall + 3600)),
                },
            )
        return _json_resp(404, {"message": "not found"})

    srv = _LoopbackServer(_handler)
    try:
        budget = GitHubRestBudget(
            RestBudgetConfig(max_requests=10, watch_reserve=3),
            wall_clock=clock.wall_time,
            monotonic_clock=clock.mono_time,
        )
        drv = GitHubProtocolDriver(rest_budget=budget)
        cfg = ResolvedRepoConfig(
            repo="octo/demo", protocol="github", perspective="author", api_base=srv.base_url,
        )
        tok_a = ResolvedToken(value="tok-alpha-secret", auth_kind="bearer", account="alice")
        tok_b = ResolvedToken(value="tok-beta-secret", auth_kind="bearer", account="bob")

        # 1. Cold 200 populates ETag cache and charges 1 local request.
        first = drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok_a)
        assert first["head_sha"] == "sha-v1"
        assert first["transport"] == "direct-github-rest"
        assert "if-none-match" not in srv.calls[0][2]

        # Mutating caller result must not corrupt cached entry.
        first["head_sha"] = "mutated-by-caller"

        # 2. Second poll sends If-None-Match and converts 304 without charging budget.
        second = drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok_a)
        assert second["head_sha"] == "sha-v1"
        assert srv.calls[1][2].get("if-none-match") == '"pr-v1"'
        snap = budget.status()
        assert snap["totals"]["requests_total"] == 2
        assert snap["totals"]["requests_charged"] == 1
        assert snap["totals"]["etag_hits"] == 1
        assert snap["totals"]["etag_misses"] == 1
        assert snap["identities"][0]["local_used"] == 1

        # 3. Different identity must NOT receive tok_a's ETag or cached payload.
        other = drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok_b)
        assert other["head_sha"] == "sha-v1"
        assert "if-none-match" not in srv.calls[2][2]
        assert budget.status()["identities_tracked"] == 2

        # 4. Upstream change returns 200 with new ETag; subsequent poll revalidates with new ETag.
        etag_val[0] = '"pr-v2"'
        sha_val[0] = "sha-v2"
        third = drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok_a)
        assert third["head_sha"] == "sha-v2"
        assert srv.calls[3][2].get("if-none-match") == '"pr-v1"'

        fourth = drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok_a)
        assert fourth["head_sha"] == "sha-v2"
        assert srv.calls[4][2].get("if-none-match") == '"pr-v2"'

        # Raw secret tokens must never appear in status JSON.
        status_json = json.dumps(budget.status())
        assert "tok-alpha-secret" not in status_json
        assert "tok-beta-secret" not in status_json
    finally:
        srv.close()


def test_watch_reserve_blocks_non_watch_reads_while_allowing_watch_polls() -> None:
    clock = _FakeClock()

    def _handler(
        method: str, path: str, headers: dict[str, str], raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        if path == "/api/v3/repos/octo/demo":
            return _json_resp(200, {"full_name": "octo/demo", "private": True})
        if path == "/api/v3/repos/octo/demo/pulls/9":
            return _json_resp(200, _pr_body(9, sha="sha-watch"))
        return _json_resp(404, {"message": "not found"})

    srv = _LoopbackServer(_handler)
    try:
        budget = GitHubRestBudget(
            RestBudgetConfig(max_requests=4, watch_reserve=2, window_seconds=60.0),
            wall_clock=clock.wall_time,
            monotonic_clock=clock.mono_time,
        )
        drv = GitHubProtocolDriver(rest_budget=budget)
        cfg = ResolvedRepoConfig(
            repo="octo/demo", protocol="github", perspective="author", api_base=srv.base_url,
        )
        tok = ResolvedToken(value="tok-reserve", auth_kind="bearer", account="svc")

        # 2 non-watch reads consume 2 of 4 slots, leaving effective_remaining == watch_reserve.
        assert drv._rest("GET", "/repos/octo/demo", config=cfg, token=tok, lane="read")[0] == 200
        assert drv._rest("GET", "/repos/octo/demo", config=cfg, token=tok, lane="read")[0] == 200
        assert len(srv.calls) == 2

        # Next non-watch read must be denied locally without touching the network.
        with pytest.raises(RestBudgetExceededError) as exc_info:
            drv._rest("GET", "/repos/octo/demo", config=cfg, token=tok, lane="read")
        assert exc_info.value.reason == "watch_reserve_protected"
        assert exc_info.value.remaining == 2
        assert exc_info.value.watch_reserve == 2
        assert len(srv.calls) == 2

        # Watch-lane polls still use the preserved reserve (2 slots remaining -> 1 -> 0).
        assert drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok)["head_sha"] == "sha-watch"
        assert drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok)["head_sha"] == "sha-watch"
        assert len(srv.calls) == 4

        # Budget now exhausted even for watch lane.
        with pytest.raises(RestBudgetExceededError) as exc_watch:
            drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok)
        assert exc_watch.value.reason == "budget_exhausted"
        assert len(srv.calls) == 4

        snap = budget.status()
        assert snap["totals"]["watch_reserve_refusals"] == 1
        assert snap["totals"]["budget_exhausted_refusals"] == 1
        assert snap["identities"][0]["watch_reserve_active"] is True

        # Rolling window expiry restores full capacity.
        clock.advance(61.0)
        assert drv._rest("GET", "/repos/octo/demo", config=cfg, token=tok, lane="read")[0] == 200
        assert len(srv.calls) == 5
    finally:
        srv.close()


def test_rate_limit_429_and_primary_vs_secondary_vs_permission_403() -> None:
    clock = _FakeClock()
    mode = {"case": "seed"}

    def _handler(
        method: str, path: str, headers: dict[str, str], raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        case = mode["case"]
        if case == "seed":
            return _json_resp(200, _pr_body(9, sha="cached-sha"), headers={"ETag": '"keep-me"'})
        if case == "429":
            return _json_resp(429, {"message": "too many requests"}, headers={"Retry-After": "45"})
        if case == "primary_403":
            # Primary exhaustion with reset 5000s away: must NOT shorten provider deadline!
            return _json_resp(
                403,
                {"message": "API rate limit exceeded"},
                headers={
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(int(clock.wall + 5000)),
                },
            )
        if case == "secondary_403":
            # Secondary rate limit with quota remaining: use Retry-After, not X-RateLimit-Reset.
            return _json_resp(
                403,
                {"message": "You have exceeded a secondary rate limit"},
                headers={
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Remaining": "4500",
                    "X-RateLimit-Reset": str(int(clock.wall + 3500)),
                    "Retry-After": "15",
                },
            )
        if case == "permission_403":
            return _json_resp(
                403,
                {"message": "Resource not accessible by integration"},
                headers={
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Remaining": "4990",
                    "X-RateLimit-Reset": str(int(clock.wall + 3500)),
                },
            )
        if case == "304_after_cooldown":
            assert headers.get("if-none-match") == '"keep-me"'
            return 304, {"ETag": '"keep-me"'}, b""
        return _json_resp(200, _pr_body(9))

    srv = _LoopbackServer(_handler)
    try:
        budget = GitHubRestBudget(
            RestBudgetConfig(max_requests=50, watch_reserve=5, max_cooldown_seconds=120.0),
            wall_clock=clock.wall_time,
            monotonic_clock=clock.mono_time,
        )
        drv = GitHubProtocolDriver(rest_budget=budget)
        cfg = ResolvedRepoConfig(
            repo="octo/demo", protocol="github", perspective="author", api_base=srv.base_url,
        )
        tok1 = ResolvedToken(value="tok-rl-1", auth_kind="bearer", account="a")
        tok2 = ResolvedToken(value="tok-rl-2", auth_kind="bearer", account="b")
        tok3 = ResolvedToken(value="tok-rl-3", auth_kind="bearer", account="c")
        tok4 = ResolvedToken(value="tok-rl-4", auth_kind="bearer", account="d")

        # Seed ETag cache for tok1, then hit 429 with Retry-After: 45.
        seed = drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok1)
        assert seed["head_sha"] == "cached-sha"
        mode["case"] = "429"
        with pytest.raises(RestBudgetExceededError) as exc_429:
            drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok1)
        assert exc_429.value.http_status == 429
        assert exc_429.value.retry_after_s == pytest.approx(45.0, abs=0.1)

        # During cooldown, local refusal fires without network call.
        calls_before = len(srv.calls)
        with pytest.raises(RestBudgetExceededError) as exc_cd:
            drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok1)
        assert exc_cd.value.reason == "rate_limit_cooldown"
        assert len(srv.calls) == calls_before
        assert budget.status()["totals"]["cooldown_refusals"] == 1

        # After cooldown expires, original cached ETag was preserved and revalidates via 304!
        clock.advance(46.0)
        mode["case"] = "304_after_cooldown"
        resumed = drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok1)
        assert resumed["head_sha"] == "cached-sha"

        # Primary 403 exhaustion honors full 5000s provider reset deadline (not clamped to 120s).
        mode["case"] = "primary_403"
        with pytest.raises(RestBudgetExceededError) as exc_p403:
            drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok2)
        assert exc_p403.value.http_status == 403
        assert exc_p403.value.retry_after_s == pytest.approx(5000.0, abs=1.0)

        # Secondary 403 with remaining quota uses Retry-After (15s), NOT 3500s X-RateLimit-Reset.
        mode["case"] = "secondary_403"
        with pytest.raises(RestBudgetExceededError) as exc_s403:
            drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok3)
        assert exc_s403.value.retry_after_s == pytest.approx(15.0, abs=0.5)

        # Plain permission 403 is NOT a rate-limit cooldown and evicts stale ETag.
        mode["case"] = "seed"
        seed4 = drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok4)
        assert seed4["head_sha"] == "cached-sha"
        mode["case"] = "permission_403"
        status_code, _ = drv._rest("GET", "/repos/octo/demo/pulls/9", config=cfg, token=tok4)
        assert status_code == 403
        tok4_entries = [i for i in budget.status()["identities"] if not i["cooldown_active"]]
        assert len(tok4_entries) >= 1
        mode["case"] = "seed"
        drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok4)
        assert "if-none-match" not in srv.calls[-1][2]
    finally:
        srv.close()


def test_mutation_invalidation_uncacheable_200_and_write_followup_safety() -> None:
    clock = _FakeClock()
    phase = {"step": "v1"}

    def _handler(
        method: str, path: str, headers: dict[str, str], raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        if method == "GET" and path == "/api/v3/repos/octo/demo/pulls/9":
            if phase["step"] == "v1":
                return _json_resp(200, _pr_body(9, sha="s1"), headers={"ETag": '"e1"'})
            if phase["step"] == "no_etag":
                return _json_resp(200, _pr_body(9, sha="s2"))
            return _json_resp(200, _pr_body(9, sha="s3"), headers={"ETag": '"e3"'})
        if method == "POST" and path == "/api/v3/repos/octo/demo/issues/9/comments":
            return _json_resp(201, {"id": 10, "html_url": "https://example.test/c/10"})
        if method == "POST" and path == "/api/v3/repos/octo/demo/pulls":
            return _json_resp(
                201,
                {
                    "number": 12, "title": "Created", "html_url": "https://example.test/p/12",
                    "head": {"sha": "abc"}, "draft": False,
                },
            )
        if method == "POST" and path == "/api/v3/repos/octo/demo/issues/12/labels":
            return _json_resp(
                429, {"message": "secondary rate limit"}, headers={"Retry-After": "10"},
            )
        if method == "PUT" and path == "/api/v3/repos/octo/demo/pulls/9/merge":
            return _json_resp(200, {"merged": True, "sha": "m1", "message": "merged"})
        if method == "DELETE" and path == "/api/v3/repos/octo/demo/git/refs/heads/feat":
            return _json_resp(422, {"message": "Reference does not exist"})
        if method == "GET" and path == "/api/v3/repos/octo/demo/git/refs/heads/feat":
            return _json_resp(404, {"message": "Not Found"})
        if method == "POST" and path == "/api/graphql":
            return _json_resp(200, {"data": {"repository": {"pullRequest": {
                "id": "PR_9", "number": 9, "title": "T", "url": "https://example.test/p/9",
                "state": "OPEN", "isDraft": False, "isCrossRepository": False,
                "headRepository": {"nameWithOwner": "octo/demo"},
                "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
                "reviewDecision": "APPROVED", "headRefName": "feat", "baseRefName": "main",
                "headRefOid": "s3", "baseRefOid": "base0", "updatedAt": "t",
                "author": {"login": "dev"}, "labels": {"nodes": []},
            }}}})
        return _json_resp(404, {"message": f"unexpected {method} {path}"})

    srv = _LoopbackServer(_handler)
    try:
        budget = GitHubRestBudget(
            RestBudgetConfig(max_requests=3, watch_reserve=1),
            wall_clock=clock.wall_time,
            monotonic_clock=clock.mono_time,
        )
        drv = GitHubProtocolDriver(rest_budget=budget)
        cfg = ResolvedRepoConfig(
            repo="octo/demo", protocol="github", perspective="author", api_base=srv.base_url,
        )
        tok = ResolvedToken(value="tok-mut", auth_kind="bearer", account="dev")

        # Seed ETag, then post comment on /issues/9/comments -> invalidates /pulls/9 ETag.
        drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok)
        drv.post_comment("octo/demo", 9, "comment", config=cfg, token=tok)
        phase["step"] = "no_etag"
        drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok)
        assert "if-none-match" not in srv.calls[-1][2]

        # Uncacheable 200 (no ETag) leaves cache empty so next poll has no If-None-Match.
        clock.advance(4000.0)
        phase["step"] = "v3"
        drv.poll_pull_rest("octo/demo", 9, config=cfg, token=tok)
        assert "if-none-match" not in srv.calls[-1][2]

        # Committed create_pull returns PR with label_error even if label POST hits 429.
        created = drv.create_pull(
            "octo/demo", head="feat", base="main", title="Created",
            labels=("enhancement",), config=cfg, token=tok,
        )
        assert created["number"] == 12
        assert "429" in created["label_error"]

        # Independent mutation during active provider cooldown must be deferred.
        calls_before_cd = len(srv.calls)
        with pytest.raises(RestBudgetExceededError) as exc_write_cd:
            drv.post_comment("octo/demo", 9, "blocked during cooldown", config=cfg, token=tok)
        assert exc_write_cd.value.reason == "rate_limit_cooldown"
        assert len(srv.calls) == calls_before_cd

        # After cooldown clears, merge_pull succeeds and its post-422 ref check never raises
        # even when local read budget is exhausted.
        clock.advance(11.0)
        merged = drv.merge_pull("octo/demo", 9, delete_branch=True, config=cfg, token=tok)
        assert merged["merged"] is True
        assert merged["branch_deleted"] is True
    finally:
        srv.close()


def test_caller_conditional_header_monotonic_server_remaining_and_stale_304_race() -> None:
    clock = _FakeClock()
    budget = GitHubRestBudget(
        RestBudgetConfig(max_requests=20, watch_reserve=5, max_cache_entries=2, max_identities=2),
        wall_clock=clock.wall_time,
        monotonic_clock=clock.mono_time,
    )
    tok = ResolvedToken(value="tok-race", auth_kind="bearer", account="dev")
    rest_base = "https://api.github.com"
    url = f"{rest_base}/repos/octo/demo/pulls/1"
    reset = str(int(clock.wall + 3600))

    # 1. Seed cache with ETag "v1" and server_limit=10 (clamps watch_reserve cleanly).
    st, data = budget.request_json(
        "GET", url, rest_base=rest_base, token=tok, headers={},
        http_call=lambda m, u, headers, json_body: (
            200, {"sha": "v1"}, {
                "etag": '"v1"',
                "x-ratelimit-limit": "10",
                "x-ratelimit-remaining": "6",
                "x-ratelimit-reset": reset,
            },
        ),
    )
    assert st == 200 and data == {"sha": "v1"}

    # 2. Caller-supplied If-None-Match: * must NOT synthesize 200 or charge local quota!
    charged_before = budget.status()["totals"]["requests_charged"]
    local_before = budget.status()["identities"][0]["local_used"]
    st_wild, data_wild = budget.request_json(
        "GET", url, rest_base=rest_base, token=tok, headers={"If-None-Match": "*"},
        http_call=lambda m, u, headers, json_body: (304, None, {}),
    )
    assert st_wild == 304 and data_wild is None
    assert budget.status()["totals"]["requests_charged"] == charged_before
    assert budget.status()["identities"][0]["local_used"] == local_before

    # 3. Late out-of-order response with higher remaining in same reset window cannot raise it.
    budget.request_json(
        "GET", url, rest_base=rest_base, token=tok, headers={}, lane="watch",
        http_call=lambda m, u, headers, json_body: (
            200, {"sha": "v1b"}, {
                "etag": '"v1b"',
                "x-ratelimit-limit": "10",
                "x-ratelimit-remaining": "3",
                "x-ratelimit-reset": reset,
            },
        ),
    )
    budget.request_json(
        "GET", url, rest_base=rest_base, token=tok, headers={}, lane="watch",
        http_call=lambda m, u, headers, json_body: (
            200, {"sha": "v1c"}, {
                "etag": '"v1c"',
                "x-ratelimit-limit": "10",
                "x-ratelimit-remaining": "8",  # stale out-of-order higher value
                "x-ratelimit-reset": reset,
            },
        ),
    )
    assert budget.status()["identities"][0]["server_remaining"] == 3

    # 4. Concurrent race: in-flight 304 for old gen must NOT clobber newer 200!
    started = threading.Event()
    release = threading.Event()

    def _slow_304(
        m: str, u: str, headers: dict[str, str], json_body: Any,
    ) -> tuple[int, Any, dict[str, str]]:
        assert headers.get("If-None-Match") == '"v1c"'
        started.set()
        release.wait(timeout=5.0)
        return 304, None, {}

    t_res: list[tuple[int, Any]] = []
    t = threading.Thread(
        target=lambda: t_res.append(
            budget.request_json(
                "GET", url, rest_base=rest_base, token=tok, headers={},
                lane="watch", http_call=_slow_304,
            )
        ),
    )
    t.start()
    assert started.wait(timeout=2.0)

    # While _slow_304 is in flight, a newer 200 updates the entry to "v2".
    budget.request_json(
        "GET", url, rest_base=rest_base, token=tok, headers={}, lane="watch",
        http_call=lambda m, u, headers, json_body: (200, {"sha": "v2"}, {"etag": '"v2"'}),
    )
    release.set()
    t.join(timeout=5.0)
    assert t_res == [(200, {"sha": "v1c"})]

    # Next GET must send "v2" (not clobbered back to "v1c").
    seen_etags: list[str] = []

    def _capture_etag(
        m: str, u: str, headers: dict[str, str], json_body: Any,
    ) -> tuple[int, Any, dict[str, str]]:
        seen_etags.append(headers.get("If-None-Match", ""))
        return 304, None, {}

    budget.request_json(
        "GET", url, rest_base=rest_base, token=tok, headers={},
        lane="watch", http_call=_capture_etag,
    )
    assert seen_etags == ['"v2"']

    # 5. Delayed 200 (initially uncached) must NOT repopulate cache after a PATCH invalidation,
    # nor overwrite a newer 200 that completed while it was in flight.
    clock.advance(3601.0)
    uncached_url = f"{rest_base}/repos/octo/demo/pulls/2"
    g1_started, g1_release = threading.Event(), threading.Event()

    def _slow_uncached_200(
        m: str, u: str, headers: dict[str, str], json_body: Any,
    ) -> tuple[int, Any, dict[str, str]]:
        g1_started.set()
        g1_release.wait(timeout=5.0)
        return 200, {"sha": "stale-200"}, {"etag": '"stale-e"'}

    t_patch = threading.Thread(
        target=lambda: budget.request_json(
            "GET", uncached_url, rest_base=rest_base, token=tok, headers={},
            lane="watch", http_call=_slow_uncached_200,
        ),
    )
    t_patch.start()
    assert g1_started.wait(timeout=2.0)
    budget.request_json(
        "PATCH", uncached_url, rest_base=rest_base, token=tok, headers={},
        http_call=lambda m, u, headers, json_body: (200, {"sha": "patched"}, {}),
    )
    g1_release.set()
    t_patch.join(timeout=5.0)
    seen_etags.clear()
    budget.request_json(
        "GET", uncached_url, rest_base=rest_base, token=tok, headers={},
        lane="watch", http_call=_capture_etag,
    )
    assert seen_etags == [""]

    g2_started, g2_release = threading.Event(), threading.Event()

    def _slow_200(
        m: str, u: str, headers: dict[str, str], json_body: Any,
    ) -> tuple[int, Any, dict[str, str]]:
        g2_started.set()
        g2_release.wait(timeout=5.0)
        return 200, {"sha": "old-200"}, {"etag": '"old-e"'}

    t_newer = threading.Thread(
        target=lambda: budget.request_json(
            "GET", uncached_url, rest_base=rest_base, token=tok, headers={},
            lane="watch", http_call=_slow_200,
        ),
    )
    t_newer.start()
    assert g2_started.wait(timeout=2.0)
    budget.request_json(
        "GET", uncached_url, rest_base=rest_base, token=tok, headers={},
        lane="watch", http_call=lambda m, u, headers, json_body: (
            200, {"sha": "new-200"}, {"etag": '"new-e"'},
        ),
    )
    g2_release.set()
    t_newer.join(timeout=5.0)
    seen_etags.clear()
    budget.request_json(
        "GET", uncached_url, rest_base=rest_base, token=tok, headers={},
        lane="watch", http_call=_capture_etag,
    )
    assert seen_etags == ['"new-e"']


def test_watch_daemon_honest_status_and_shared_standalone_rest_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_binding_caches()

    def _handler(
        method: str, path: str, headers: dict[str, str], raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        if method == "GET" and path == "/api/v3/repos/octo/demo/pulls/42":
            if headers.get("if-none-match") == '"etag-42"':
                return 304, {"ETag": '"etag-42"'}, b""
            return _json_resp(200, _pr_body(42, sha="sha-42"), headers={"ETag": '"etag-42"'})
        return _json_resp(404, {"message": "not found"})

    srv = _LoopbackServer(_handler)
    daemon = WatchDaemon(
        fetch=lambda repo, num: PRSnapshot(pr_state="open", head_sha="h1"),
        persist=False,
    )
    try:
        # Before any REST call, daemon status and health report unobserved honestly.
        initial_health = daemon.compute("health", {})
        initial_status = daemon.status()
        for report in (initial_health["github_rest_budget"], initial_status["github_rest_budget"]):
            assert report["protocol"] == PROTOCOL
            assert report["scope"] == "process-local-per-credential-rest"
            assert report["observed"] is False
            assert report["identities_tracked"] == 0
            assert report["cache_entries"] == 0

        # Watch-lane poll via standalone_rest_poll_pull updates the daemon-reported budget.
        tok = ResolvedToken(value="shared-svc-secret", auth_kind="bearer", account="svc")
        p1 = standalone_rest_poll_pull("octo/demo", 42, api_base=srv.base_url, token=tok)
        p2 = standalone_rest_poll_pull("octo/demo", 42, api_base=srv.base_url, token=tok)
        assert p1["head_sha"] == "sha-42" and p2["head_sha"] == "sha-42"

        live = daemon.compute("health", {})["github_rest_budget"]
        assert live["observed"] is True
        assert live["totals"]["requests_total"] == 2
        assert live["totals"]["requests_charged"] == 1
        assert live["totals"]["etag_hits"] == 1
        assert live["totals"]["watch_requests"] == 2
        assert live["cache_entries"] == 1
        # Unobserved GitHub server headers stay None (never fabricated).
        assert live["identities"][0]["server_limit"] is None
        assert live["identities"][0]["server_remaining"] is None
        assert live["identities"][0]["server_reset_at"] is None
        assert "shared-svc-secret" not in json.dumps(live)

        # Invalid env vars never break RestBudgetConfig.from_env().
        monkeypatch.setenv(BUDGET_MAX_REQUESTS_ENV, "not-a-number")
        monkeypatch.setenv(BUDGET_WATCH_RESERVE_ENV, "-999")
        cfg_env = RestBudgetConfig.from_env()
        assert cfg_env.max_requests == 5000 and cfg_env.watch_reserve == 500

        # Shared budget matches protocol_drivers helper and resets cleanly.
        assert github_rest_budget_status()["totals"]["etag_hits"] == 1
        assert isinstance(get_protocol_driver("github"), GitHubProtocolDriver)
        clear_binding_caches()
        assert daemon.status()["github_rest_budget"]["observed"] is False
    finally:
        daemon.close(timeout=5.0)
        srv.close()
        clear_binding_caches()


def test_rest_budget_error_is_protocol_error_and_config_validation() -> None:
    err = RestBudgetExceededError("denied", reason="watch_reserve_protected", lane="read")
    assert isinstance(err, ProtocolError)
    assert err.transient is True
    assert err.http_status == 429

    with pytest.raises(ValueError, match="max_requests"):
        RestBudgetConfig(max_requests=0)
    with pytest.raises(ValueError, match="watch_reserve"):
        RestBudgetConfig(max_requests=10, watch_reserve=10)


def test_max_identities_enforced_and_generation_records_cleaned() -> None:
    clock = _FakeClock()
    budget = GitHubRestBudget(
        RestBudgetConfig(max_requests=20, watch_reserve=2, max_cache_entries=4, max_identities=2),
        wall_clock=clock.wall_time,
        monotonic_clock=clock.mono_time,
    )
    rest_base = "https://api.github.com"
    t1 = ResolvedToken(value="tok-id-1", auth_kind="bearer", account="u1")
    t2 = ResolvedToken(value="tok-id-2", auth_kind="bearer", account="u2")
    t3 = ResolvedToken(value="tok-id-3", auth_kind="bearer", account="u3")

    # Fill both active identity slots with uncacheable 200 and 404 GETs.
    budget.request_json(
        "GET", f"{rest_base}/repos/o/r/pulls/1", rest_base=rest_base, token=t1, headers={},
        http_call=lambda m, u, headers, json_body: (200, {"id": 1}, {}),
    )
    budget.request_json(
        "GET", f"{rest_base}/repos/o/r/pulls/2", rest_base=rest_base, token=t2, headers={},
        http_call=lambda m, u, headers, json_body: (404, {"message": "not found"}, {}),
    )
    # Neither uncacheable 200 nor 404 should leave dead generation records behind.
    assert len(budget._key_generations) == 0

    # A 3rd identity must be refused while the 2 existing buckets remain active.
    with pytest.raises(RestBudgetExceededError) as exc_cap:
        budget.request_json(
            "GET", f"{rest_base}/repos/o/r/pulls/3", rest_base=rest_base, token=t3, headers={},
            http_call=lambda m, u, headers, json_body: (200, {"id": 3}, {}),
        )
    assert exc_cap.value.reason == "identity_capacity_reached"
    snap = budget.status()
    assert snap["identities_tracked"] == 2
    assert snap["totals"]["identity_capacity_refusals"] == 1

    # Once active windows expire, idle buckets are pruned and t3 is admitted.
    clock.advance(3601.0)
    st3, _ = budget.request_json(
        "GET", f"{rest_base}/repos/o/r/pulls/3", rest_base=rest_base, token=t3, headers={},
        http_call=lambda m, u, headers, json_body: (200, {"id": 3}, {}),
    )
    assert st3 == 200
    assert budget.status()["identities_tracked"] <= 2


def test_lost_response_and_headerless_requests_protect_watch_reserve() -> None:
    clock = _FakeClock()
    budget = GitHubRestBudget(
        RestBudgetConfig(max_requests=100, watch_reserve=2),
        wall_clock=clock.wall_time,
        monotonic_clock=clock.mono_time,
    )
    tok = ResolvedToken(value="tok-lost", auth_kind="bearer", account="svc")
    rest_base = "https://api.github.com"
    url = f"{rest_base}/repos/octo/demo/pulls/5"
    reset = str(int(clock.wall + 3600))

    # Observe server_remaining=4 with watch_reserve=2.
    budget.request_json(
        "GET", url, rest_base=rest_base, token=tok, headers={}, lane="read",
        http_call=lambda m, u, headers, json_body: (
            200, {"ok": True}, {
                "x-ratelimit-limit": "100",
                "x-ratelimit-remaining": "4",
                "x-ratelimit-reset": reset,
            },
        ),
    )

    # One headerless 200 + one lost-response error consume 2 conservative slots -> 2 left.
    budget.request_json(
        "GET", url, rest_base=rest_base, token=tok, headers={}, lane="read",
        http_call=lambda m, u, headers, json_body: (200, {"ok": True}, {}),
    )

    def _boom(
        m: str, u: str, headers: dict[str, str], json_body: Any,
    ) -> tuple[int, Any, dict[str, str]]:
        raise ProtocolError("network timeout", transient=True, http_status=0)

    with pytest.raises(ProtocolError, match="network timeout"):
        budget.request_json(
            "GET", url, rest_base=rest_base, token=tok, headers={}, lane="read", http_call=_boom,
        )

    # Raw server_remaining stays honestly reported as 4, while effective_remaining drops to 2.
    ident = budget.status()["identities"][0]
    assert ident["server_remaining"] == 4
    assert ident["effective_remaining"] == 2
    assert ident["watch_reserve_active"] is True

    # Non-watch read must now defer to protect the 2-slot watch reserve.
    with pytest.raises(RestBudgetExceededError) as exc_res:
        budget.request_json(
            "GET", url, rest_base=rest_base, token=tok, headers={}, lane="read",
            http_call=lambda m, u, headers, json_body: (200, {"ok": True}, {}),
        )
    assert exc_res.value.reason == "watch_reserve_protected"


def test_standalone_rest_poll_preserves_cached_credential_on_rate_limit_403(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_binding_caches()
    import agent_pull_requests.protocol_drivers as drivers_mod

    mode = {"case": "rate_limit_403"}
    token_calls: list[int] = []

    def _handler(
        method: str, path: str, headers: dict[str, str], raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        if mode["case"] == "rate_limit_403":
            return _json_resp(
                403,
                {"message": "API rate limit exceeded"},
                headers={
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Remaining": "0",
                    "Retry-After": "30",
                },
            )
        return _json_resp(403, {"message": "Resource not accessible by integration"})

    srv = _LoopbackServer(_handler)
    try:
        def _fake_resolve(config: ResolvedRepoConfig, **kwargs: Any) -> ResolvedToken:
            token_calls.append(1)
            return ResolvedToken(
                value=f"minted-tok-{len(token_calls)}", auth_kind="bearer", account="svc",
            )

        monkeypatch.setattr(drivers_mod, "resolve_driver_token", _fake_resolve)

        # 1. Rate-limited 403 preserves cached credential; retry hits cooldown with same token.
        with pytest.raises(RestBudgetExceededError) as exc1:
            standalone_rest_poll_pull("octo/demo", 7, api_base=srv.base_url)
        assert exc1.value.http_status == 403
        assert len(token_calls) == 1

        calls_before = len(srv.calls)
        with pytest.raises(RestBudgetExceededError) as exc2:
            standalone_rest_poll_pull("octo/demo", 7, api_base=srv.base_url)
        assert exc2.value.reason == "rate_limit_cooldown"
        assert len(token_calls) == 1
        assert len(srv.calls) == calls_before

        # 2. Plain permission 403 MUST still invalidate cached credential on token=None path.
        clear_binding_caches()
        token_calls.clear()
        mode["case"] = "permission_403"
        with pytest.raises(ProtocolError) as exc_perm:
            standalone_rest_poll_pull("octo/demo", 7, api_base=srv.base_url)
        assert not isinstance(exc_perm.value, RestBudgetExceededError)
        assert exc_perm.value.http_status == 403
        with pytest.raises(ProtocolError):
            standalone_rest_poll_pull("octo/demo", 7, api_base=srv.base_url)
        assert len(token_calls) == 2
    finally:
        srv.close()
        clear_binding_caches()


def test_deterministic_polling_work_count_with_etag_304() -> None:
    clock = _FakeClock()
    budget = GitHubRestBudget(
        RestBudgetConfig(max_requests=50, watch_reserve=5, max_cache_entries=16),
        wall_clock=clock.wall_time,
        monotonic_clock=clock.mono_time,
    )
    tok = ResolvedToken(value="tok-work", auth_kind="bearer", account="svc")
    rest_base = "https://api.github.com"
    url = f"{rest_base}/repos/octo/demo/pulls/100"

    def _call(
        m: str, u: str, headers: dict[str, str], json_body: Any,
    ) -> tuple[int, Any, dict[str, str]]:
        if headers.get("If-None-Match") == '"steady"':
            return 304, None, {"ETag": '"steady"'}
        return 200, _pr_body(100, sha="steady-sha"), {"ETag": '"steady"'}

    for _ in range(50):
        st, body = budget.request_json(
            "GET", url, rest_base=rest_base, token=tok, headers={}, lane="watch", http_call=_call,
        )
        assert st == 200 and body["head"]["sha"] == "steady-sha"

    snap = budget.status()
    assert snap["totals"]["requests_total"] == 50
    assert snap["totals"]["requests_charged"] == 1
    assert snap["totals"]["etag_hits"] == 49
    assert snap["cache_entries"] == 1
    assert len(budget._key_generations) == 1


def test_delayed_quota_observation_preserves_newer_unreported_charges() -> None:
    clock = _FakeClock()
    budget = GitHubRestBudget(
        RestBudgetConfig(max_requests=100, watch_reserve=2),
        wall_clock=clock.wall_time,
        monotonic_clock=clock.mono_time,
    )
    tok = ResolvedToken(value="tok-interleave", auth_kind="bearer", account="svc")
    rest_base = "https://api.github.com"
    url = f"{rest_base}/repos/octo/demo/pulls/55"
    reset = str(int(clock.wall + 3600))

    # Seed ETag + server_remaining=4 (with watch_reserve=2).
    budget.request_json(
        "GET", url, rest_base=rest_base, token=tok, headers={}, lane="read",
        http_call=lambda m, u, headers, json_body: (
            200, {"id": 55}, {
                "etag": '"e55"',
                "x-ratelimit-limit": "100",
                "x-ratelimit-remaining": "4",
                "x-ratelimit-reset": reset,
            },
        ),
    )

    # Start a conditional GET that will return a delayed 304 reporting remaining=4.
    started = threading.Event()
    release = threading.Event()

    def _delayed_304(
        m: str, u: str, headers: dict[str, str], json_body: Any,
    ) -> tuple[int, Any, dict[str, str]]:
        started.set()
        release.wait(timeout=5.0)
        return 304, None, {
            "etag": '"e55"',
            "x-ratelimit-limit": "100",
            "x-ratelimit-remaining": "4",
            "x-ratelimit-reset": reset,
        }

    t = threading.Thread(
        target=lambda: budget.request_json(
            "GET", url, rest_base=rest_base, token=tok, headers={},
            lane="watch", http_call=_delayed_304,
        ),
    )
    t.start()
    assert started.wait(timeout=2.0)

    # Complete a headerless charged GET while the older 304 is still in flight.
    budget.request_json(
        "GET", f"{rest_base}/repos/octo/demo/pulls/56",
        rest_base=rest_base, token=tok, headers={}, lane="read",
        http_call=lambda m, u, headers, json_body: (200, {"id": 56}, {}),
    )
    release.set()
    t.join(timeout=5.0)

    # The delayed 304 must NOT erase the newer headerless charge: effective_remaining stays 3.
    ident = budget.status()["identities"][0]
    assert ident["server_remaining"] == 4
    assert ident["effective_remaining"] == 3


def test_successful_last_quota_response_and_rate_limited_mutation_enforce_cooldown() -> None:
    clock = _FakeClock()
    phase = {"step": "last_quota_201"}

    def _handler(
        method: str, path: str, headers: dict[str, str], raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        if phase["step"] == "last_quota_201" and method == "POST":
            return _json_resp(
                201,
                {"id": 99, "html_url": "https://example.test/c/99"},
                headers={
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(int(clock.wall + 120)),
                },
            )
        if phase["step"] == "rl_403_mutation" and method == "POST":
            return _json_resp(
                403,
                {"message": "You have exceeded a secondary rate limit"},
                headers={"Retry-After": "30"},
            )
        return _json_resp(200, {"ok": True})

    srv = _LoopbackServer(_handler)
    try:
        budget = GitHubRestBudget(
            RestBudgetConfig(max_requests=50, watch_reserve=5),
            wall_clock=clock.wall_time,
            monotonic_clock=clock.mono_time,
        )
        drv = GitHubProtocolDriver(rest_budget=budget)
        cfg = ResolvedRepoConfig(
            repo="octo/demo", protocol="github", perspective="author", api_base=srv.base_url,
        )
        tok1 = ResolvedToken(value="tok-last-q", auth_kind="bearer", account="a")
        tok2 = ResolvedToken(value="tok-mut-403", auth_kind="bearer", account="b")

        # 1. Successful 201 consuming last quota unit returns normally AND sets cooldown.
        posted = drv.post_comment("octo/demo", 9, "last unit", config=cfg, token=tok1)
        assert posted["comment_id"] == "99"
        calls_before = len(srv.calls)
        with pytest.raises(RestBudgetExceededError) as exc_cd:
            drv.post_comment("octo/demo", 9, "after last unit", config=cfg, token=tok1)
        assert exc_cd.value.reason == "rate_limit_cooldown"
        assert exc_cd.value.retry_after_s == pytest.approx(120.0, abs=1.0)
        assert len(srv.calls) == calls_before

        # 2. Independent POST receiving rate-limit 403 raises transient RestBudgetExceededError.
        phase["step"] = "rl_403_mutation"
        with pytest.raises(RestBudgetExceededError) as exc_mut403:
            drv.post_comment("octo/demo", 9, "hit 403 rl", config=cfg, token=tok2)
        assert exc_mut403.value.transient is True
        assert exc_mut403.value.http_status == 403
        assert exc_mut403.value.retry_after_s == pytest.approx(30.0, abs=0.5)
    finally:
        srv.close()


