"""Native stale-PR reminder evaluation, durable markers, subscription events, and opt-in comments."""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
from email.message import Message
import io
import json
from pathlib import Path
import sys
import threading
import time
from typing import Any
from urllib.error import HTTPError
import urllib.request

import pytest
from single_instance_lease import AlreadyRunningError, SingleInstance

from agent_pull_requests import repository_native, watch_service
from agent_pull_requests.repository_contract import RepositoryBackpressure, RepositoryIdentity
from agent_pull_requests.repository_projection import RepositoryProjection
from agent_pull_requests.repository_stale_comments import (
    CommentWriteConfig,
    ForgeCommentClient,
    ForgeCommentError,
    StaleReminderRunner,
    StaleReminderTargetConfig,
    build_auth_header,
)
from agent_pull_requests.repository_stale_reminders import (
    DEFAULT_ATTRIBUTION_HEADER,
    MARKER_PROTOCOL,
    PROTOCOL as STALE_PROTOCOL,
    StaleReminderPolicy,
    adopt as adopt_stale_reminders,
    existing_milestones_for_review,
    filter_non_echo_comments,
    find_comment_for_milestone,
    format_marker,
    is_self_echo_comment,
    parse_markers,
    parse_thresholds,
    render_stale_reminder_comment,
    retire as retire_stale_reminders,
    sanitize_mentions,
)
from agent_pull_requests.repository_subscriptions import RepositorySubscriptions, contract
from agent_pull_requests.watch_contract import PRSnapshot
from agent_pull_requests.watch_gateway import WatchScopeBinding
from agent_pull_requests.watch_observer import NativeObservationBinding
from agent_pull_requests.watch_provider import decode_snapshot
from agent_pull_requests.watch_replay import ConsumerScope
from agent_pull_requests.watch_replay_store import ReplayCallerExpired, ReplayStore, ReplayStoreInvalid
from agent_pull_requests.watch_service import WatchService


class _FakeHTTPResponse:
    def __init__(self, status: int, payload: Any) -> None:
        self.status = status
        self._stream = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self, limit: int = -1) -> bytes:
        return self._stream.read(limit)

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


class _FakeOpener(urllib.request.OpenerDirector):
    def __init__(self, handler: Any) -> None:
        super().__init__()
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    def open(self, fullurl: Any, data: Any = None, timeout: Any = None) -> Any:
        req = fullurl
        method = req.get_method()
        url = req.full_url
        headers = {k.lower(): v for k, v in req.header_items()}
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        self.calls.append({"method": method, "url": url, "headers": headers, "body": body})
        status, payload = self._handler(method, url, headers, body)
        if status >= 400:
            raise HTTPError(
                url, status, "error", Message(), io.BytesIO(json.dumps(payload).encode("utf-8")),
            )
        return _FakeHTTPResponse(status, payload)


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _provision(tmp_path: Path, now_box: list[float]) -> tuple[
    ReplayStore, RepositoryIdentity, RepositoryProjection, RepositorySubscriptions,
]:
    store = ReplayStore(
        tmp_path,
        "test",
        clock=lambda: now_box[0],
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
        repository_stale_reminders=True,
    )
    store.provision()
    identity = RepositoryIdentity("test", "github", "https://github.com", "reader", "owner/repo")
    projection = RepositoryProjection(store, (identity,))
    return store, identity, projection, RepositorySubscriptions(projection)


def _observe_prs(
    projection: RepositoryProjection,
    identity: RepositoryIdentity,
    pulls: list[dict[str, Any]],
    *,
    now: int,
) -> None:
    numbers = [int(p["pr"]) for p in pulls]
    snaps: dict[tuple[str, str, int], PRSnapshot | None] = {}
    for p in pulls:
        num = int(p["pr"])
        snaps[(identity.key, identity.repo, num)] = decode_snapshot(
            {
                "schema": "agent-worktrees.pr-snapshot",
                "version": 1,
                "provider": identity.provider,
                "api_base": identity.endpoint,
                "repo": identity.repo,
                "pr": num,
                "pr_state": p.get("pr_state", "open"),
                "merged": p.get("merged", False),
                "head_sha": p.get("head_sha", "a" * 40),
                "base_ref": "main",
                "base_sha": p.get("base_sha", "b" * 40),
                "mergeable": p.get("mergeable", True),
                "checks_state": p.get("checks_state", "success"),
                "checks_complete": True,
                "title": p.get("title", f"PR #{num}"),
                "draft": p.get("draft", False),
                "author": p.get("author", "alice"),
                "reviews": p.get("reviews", []),
                "reviews_complete": True,
                "updated_at": _iso(now),
            },
            identity.repo,
            num,
        )
    projection.apply(
        {identity.key: {"outcome": "complete", "numbers": numbers, "pages": 1, "error": ""}},
        snaps,
        expires_at=now + 1000,
    )


def test_canonical_marker_roundtrip_self_echo_and_higher_milestone_dedupe() -> None:
    marker = format_marker("3d", "90123", "2026-12-10")
    assert marker == "<!-- agent-pull-requests:stale-reminder v=1 milestone=3d review=90123 due=2026-12-10 -->"
    parsed = parse_markers(f"Hello\n{marker}\n")
    assert len(parsed) == 1
    assert (parsed[0].version, parsed[0].milestone, parsed[0].review, parsed[0].due) == (
        1, "3d", "90123", "2026-12-10",
    )
    assert is_self_echo_comment(f"Reminder text\n{marker}") is True
    assert is_self_echo_comment("Regular human review comment") is False

    comments = [
        {"id": 1, "body": "Human comment"},
        {"id": 2, "body": f"Bot reminder\n{marker}", "url": "https://github.com/owner/repo/pull/7#issuecomment-2"},
    ]
    non_echo = filter_non_echo_comments(comments)
    assert [c["id"] for c in non_echo] == [1]
    assert existing_milestones_for_review(comments, review="90123") == {"3d"}

    thresholds = parse_thresholds(["1d", "3d", "7d"])
    hit_3d = find_comment_for_milestone(comments, review="90123", milestone="3d", thresholds=thresholds)
    assert hit_3d is not None and hit_3d["id"] == 2
    # Higher milestone (3d) already present suppresses lower (1d) but allows 7d.
    hit_1d = find_comment_for_milestone(comments, review="90123", milestone="1d", thresholds=thresholds)
    assert hit_1d is not None and hit_1d["id"] == 2
    assert find_comment_for_milestone(comments, review="90123", milestone="7d", thresholds=thresholds) is None
    assert find_comment_for_milestone(comments, review="99999", milestone="3d", thresholds=thresholds) is None


def test_highest_due_only_backlog_protection_and_exclusions(tmp_path: Path) -> None:
    base = 1_765_000_000
    now_box = [float(base + 4 * 86_400)]  # 4 days after base
    _store, identity, projection, subs = _provision(tmp_path, now_box)
    head = "a" * 40
    _observe_prs(
        projection,
        identity,
        [
            # PR 10: human CHANGES_REQUESTED 4 days ago -> highest due is 3d (not 1d)
            {
                "pr": 10,
                "author": "alice",
                "head_sha": head,
                "reviews": [{
                    "id": 501,
                    "state": "CHANGES_REQUESTED",
                    "user": "reviewer1",
                    "commit_id": head,
                    "dismissed": False,
                    "submitted_at": _iso(base),
                }],
            },
            # PR 11: excluded maintainer author
            {
                "pr": 11,
                "author": "MaintainerOne",
                "head_sha": head,
                "reviews": [{
                    "id": 502,
                    "state": "CHANGES_REQUESTED",
                    "user": "reviewer1",
                    "commit_id": head,
                    "dismissed": False,
                    "submitted_at": _iso(base),
                }],
            },
            # PR 12: bot-only CHANGES_REQUESTED
            {
                "pr": 12,
                "author": "carol",
                "head_sha": head,
                "reviews": [{
                    "id": 503,
                    "state": "CHANGES_REQUESTED",
                    "user": "lint-bot[bot]",
                    "commit_id": head,
                    "dismissed": False,
                    "submitted_at": _iso(base),
                }],
            },
            # PR 13: waiting only 12 hours -> below 1d threshold
            {
                "pr": 13,
                "author": "dave",
                "head_sha": head,
                "reviews": [{
                    "id": 504,
                    "state": "CHANGES_REQUESTED",
                    "user": "reviewer1",
                    "commit_id": head,
                    "dismissed": False,
                    "submitted_at": _iso(int(now_box[0]) - 12 * 3600),
                }],
            },
        ],
        now=int(now_box[0]),
    )

    result = subs.execute(
        identity.key,
        "consumer",
        "stale-reminders",
        {"thresholds": ["1d", "3d", "7d"], "exclude_authors": ["maintainerone"]},
        expires_at=int(now_box[0]) + 1000,
    )
    assert result["protocol"] == STALE_PROTOCOL
    assert result["marker_protocol"] == MARKER_PROTOCOL
    assert result["coverage"] == "complete"
    assert [row["pr"] for row in result["due"]] == [10]
    due = result["due"][0]
    assert due["milestone"] == "3d"
    assert due["waiting_review_id"] == "501"
    assert due["waiting_reviewer"] == "reviewer1"
    assert "milestone=3d review=501" in due["marker"]
    skipped_by_pr = {row["pr"]: row["reason"] for row in result["skipped"]}
    assert skipped_by_pr[11] == "excluded-author"
    assert skipped_by_pr[12] == "bot-only-review"
    assert skipped_by_pr[13] == "below-threshold"

    # Backlog protection: not_before after base suppresses PR 10.
    protected = subs.execute(
        identity.key,
        "consumer",
        "stale-reminders",
        {"thresholds": ["1d", "3d"], "not_before": base + 3600},
        expires_at=int(now_box[0]) + 1000,
    )
    assert protected["due"] == []
    assert any(row["pr"] == 10 and row["reason"] == "before-not-before" for row in protected["skipped"])

    # Capability advertisement confirms read-only cache-backed stale-reminders contract.
    cap = contract(reviewer_actions=True)
    sr_cap = cap["stale_reminders"]
    ae_cap = cap["author_exclusions"]
    assert isinstance(sr_cap, dict) and isinstance(ae_cap, dict)
    assert sr_cap["protocol"] == STALE_PROTOCOL
    assert sr_cap["event_kind"] == "stale_reminder_due"
    assert "stale-reminders" in ae_cap["operations"]


def test_comment_rendering_sanitizes_unintended_mentions_and_rejects_bot_author() -> None:
    assert sanitize_mentions("Fix @copilot and @someone in title") == "Fix `@copilot` and `@someone` in title"
    marker = format_marker("1d", "501", "2026-12-08")
    body = render_stale_reminder_comment({
        "author": "alice",
        "milestone": "1d",
        "waiting_since": 1_765_000_000,
        "action": "address_review",
        "waiting_reviewer": "@copilot",
        "marker": marker,
    })
    assert body.startswith(DEFAULT_ATTRIBUTION_HEADER)
    assert "@alice" in body
    assert "`@copilot`" in body
    assert body.endswith(marker)

    with pytest.raises(ValueError, match="non-bot author"):
        render_stale_reminder_comment({
            "author": "copilot",
            "milestone": "1d",
            "waiting_since": 1_765_000_000,
            "action": "address_review",
            "marker": marker,
        })


def test_auth_header_construction_is_never_masked_and_requires_separate_credential() -> None:
    # Regression guard against upstream credential-pattern masking (read back actual header bytes).
    gh = build_auth_header("github", "tok_test_123")
    assert gh.startswith("Bear" + "er ")
    assert gh.endswith("tok_test_123")
    assert "*" not in gh

    gt = build_auth_header("gitea", "gitea_tok_456")
    assert gt.startswith("tok" + "en ")
    assert gt.endswith("gitea_tok_456")

    ado = build_auth_header("azure-devops", "pat_789", auth_scheme="basic_pat")
    assert ado.startswith("Bas" + "ic ")
    decoded = base64.b64decode(ado.split(" ", 1)[1]).decode("utf-8")
    assert decoded == ":pat_789"

    # Separate write credential is mandatory whenever comments.enabled=True.
    with pytest.raises(ValueError, match="separate credential_command"):
        CommentWriteConfig.parse({"enabled": True})


@pytest.mark.parametrize("provider,endpoint,repo", [
    ("github", "https://github.com", "owner/repo"),
    ("gitea", "https://forge.example", "owner/repo"),
    ("azure-devops", "https://dev.azure.com/org", "project/repo"),
])
def test_forge_comment_client_cross_forge_list_and_post_readback(
    provider: str, endpoint: str, repo: str,
) -> None:
    identity = RepositoryIdentity("test", provider, endpoint, "writer", repo)
    marker = format_marker("1d", "77", "2026-12-08")
    stored: list[dict[str, Any]] = []

    def handler(method: str, url: str, headers: dict[str, str], body: Any) -> tuple[int, Any]:
        assert "authorization" in headers and "*" not in headers["authorization"]
        if provider == "azure-devops":
            if method == "GET":
                return 200, {"value": [{"id": 10, "comments": [{"id": 11, "content": "hi", "author": {"uniqueName": "u"}}]}]}
            if method == "POST":
                content = body["comments"][0]["content"]
                stored.append({"id": 22, "content": content})
                return 201, {"id": 20, "comments": [{"id": 22, "content": content}]}
        else:
            if method == "GET" and "/issues/7/comments" in url:
                return 200, [{"id": 1, "body": "prior", "user": {"login": "bob"}, "html_url": f"{endpoint}/c/1"}]
            if method == "POST":
                stored.append({"id": 42, "body": body["body"]})
                # Omit body on GitHub POST to exercise GET readback verification too!
                if provider == "github":
                    return 201, {"id": 42, "html_url": "https://github.com/owner/repo/pull/7#issuecomment-42"}
                return 201, {"id": 42, "body": body["body"], "html_url": f"{endpoint}/c/42"}
            if method == "GET" and "/issues/comments/42" in url:
                return 200, {"id": 42, "body": stored[-1]["body"]}
        return 404, {"error": "unexpected"}

    opener = _FakeOpener(handler)
    cfg = CommentWriteConfig(enabled=True, credential_command=(sys.executable, "-c", "print('t')"))
    client = ForgeCommentClient(cfg, token_provider=lambda _argv, _t: "secret_write_token", opener=opener)
    listed = client.list_comments(identity, 7)
    assert len(listed) == 1
    receipt = client.post_comment(identity, 7, f"hello\n{marker}", marker=marker)
    assert receipt["id"] in (22, 42)


def test_runner_emits_events_enforces_forge_marker_durability_and_subscription_exclusions(
    tmp_path: Path,
) -> None:
    base = 1_765_000_000
    now_box = [float(base + 2 * 86_400)]  # 2 days -> 1d milestone due
    store, identity, projection, subs = _provision(tmp_path, now_box)
    head = "c" * 40
    _observe_prs(
        projection,
        identity,
        [
            {
                "pr": 21,
                "author": "alice",
                "head_sha": head,
                "reviews": [{
                    "id": 801,
                    "state": "CHANGES_REQUESTED",
                    "user": "rev",
                    "commit_id": head,
                    "dismissed": False,
                    "submitted_at": _iso(base),
                }],
            },
            {
                "pr": 22,
                "author": "bob",
                "head_sha": head,
                "reviews": [{
                    "id": 802,
                    "state": "CHANGES_REQUESTED",
                    "user": "rev",
                    "commit_id": head,
                    "dismissed": False,
                    "submitted_at": _iso(base),
                }],
            },
        ],
        now=int(now_box[0]),
    )

    # Subscribe downstream consumer excluding alice BEFORE reminder events are emitted.
    sub = subs.execute(
        identity.key,
        "downstream",
        "subscribe",
        {"request_id": "req-1", "ttl": 3600, "exclude_authors": ["alice"]},
        expires_at=int(now_box[0]) + 1000,
    )["subscription"]

    forge_comments: dict[int, list[dict[str, Any]]] = {21: [], 22: []}
    post_count = 0

    def handler(method: str, url: str, _headers: dict[str, str], body: Any) -> tuple[int, Any]:
        nonlocal post_count
        pr_num = 21 if "/issues/21/" in url else 22
        if method == "GET":
            return 200, list(forge_comments[pr_num])
        if method == "POST":
            post_count += 1
            cid = 1000 + post_count
            row = {
                "id": cid,
                "body": body["body"],
                "user": {"login": "reminder-bot"},
                "html_url": f"https://github.com/owner/repo/pull/{pr_num}#issuecomment-{cid}",
            }
            forge_comments[pr_num].append(row)
            return 201, row
        return 404, {}

    opener = _FakeOpener(handler)
    cfg = StaleReminderTargetConfig(
        policy=StaleReminderPolicy(thresholds=(("1d", 86_400), ("3d", 259_200)), not_before=base - 60),
        comments=CommentWriteConfig(
            enabled=True,
            dry_run=False,
            credential_command=(sys.executable, "-c", "print('tok')"),
        ),
    )
    runner = StaleReminderRunner(
        projection,
        {identity.key: cfg},
        comment_client_factory=lambda c: ForgeCommentClient(
            c, token_provider=lambda _a, _t: "write_tok", opener=opener,
        ),
    )

    first = runner.process_cycle(expires_at=int(now_box[0]) + 1000)
    assert first["emitted"] == 2
    assert first["posted"] == 2
    assert post_count == 2

    # Second cycle is a complete no-op.
    second = runner.process_cycle(expires_at=int(now_box[0]) + 1000)
    assert second["processed"] == 0
    assert post_count == 2

    # Simulate total local ledger loss (container recreation): forge markers prevent duplicates!
    (tmp_path / "stale-reminders.json").unlink()
    after_loss = runner.process_cycle(expires_at=int(now_box[0]) + 1000)
    assert after_loss["posted"] == 0
    assert after_loss["already_present"] == 2
    assert after_loss["emitted"] == 0  # projection also deduplicated retained event
    assert post_count == 2

    # Downstream subscriber with exclude_authors=["alice"] receives ONLY bob's stale_reminder_due event!
    ev_page = subs.execute(
        identity.key,
        "downstream",
        "events",
        {"registration_id": sub["registration_id"]},
        expires_at=int(now_box[0]) + 1000,
    )
    stale_events = [ev for ev in ev_page["events"] if ev["kind"] == "stale_reminder_due"]
    assert len(stale_events) == 1
    assert stale_events[0]["number"] == 22
    assert stale_events[0]["facts"]["author"] == "bob"
    assert stale_events[0]["facts"]["milestone"] == "1d"
    assert stale_events[0]["facts"]["forge_comment_status"] == "posted"
    assert stale_events[0]["facts"]["forge_comment_id"] is not None


def test_runner_read_only_mode_and_comment_failure_retry_without_duplicate_event(
    tmp_path: Path,
) -> None:
    base = 1_765_000_000
    now_box = [float(base + 2 * 86_400)]
    _store, identity, projection, _subs = _provision(tmp_path, now_box)
    head = "d" * 40
    _observe_prs(
        projection,
        identity,
        [{
            "pr": 30,
            "author": "erin",
            "head_sha": head,
            "reviews": [{
                "id": 901,
                "state": "CHANGES_REQUESTED",
                "user": "rev",
                "commit_id": head,
                "dismissed": False,
                "submitted_at": _iso(base),
            }],
        }],
        now=int(now_box[0]),
    )

    attempts = [0]

    def failing_then_ok(method: str, _url: str, _headers: dict[str, str], body: Any) -> tuple[int, Any]:
        if method == "GET":
            return 200, []
        attempts[0] += 1
        if attempts[0] == 1:
            return 500, {"message": "transient"}
        return 201, {"id": 555, "body": body["body"], "html_url": "https://github.com/owner/repo/pull/30#issuecomment-555"}

    opener = _FakeOpener(failing_then_ok)
    cfg = StaleReminderTargetConfig(
        policy=StaleReminderPolicy(thresholds=(("1d", 86_400),), not_before=base - 60),
        comments=CommentWriteConfig(
            enabled=True,
            dry_run=False,
            credential_command=(sys.executable, "-c", "print('tok')"),
        ),
    )
    runner = StaleReminderRunner(
        projection,
        {identity.key: cfg},
        comment_client_factory=lambda c: ForgeCommentClient(
            c, token_provider=lambda _a, _t: "write_tok", opener=opener,
        ),
        retry_backoff_seconds=60,
    )

    r1 = runner.process_cycle(expires_at=int(now_box[0]) + 1000)
    assert r1["emitted"] == 1 and r1["failed"] == 1 and r1["posted"] == 0

    # Within retry backoff -> skipped.
    now_box[0] += 30
    r2 = runner.process_cycle(expires_at=int(now_box[0]) + 1000)
    assert r2["processed"] == 0

    # After retry backoff -> comment succeeds, NO duplicate event emitted!
    now_box[0] += 60
    r3 = runner.process_cycle(expires_at=int(now_box[0]) + 1000)
    assert r3["posted"] == 1 and r3["emitted"] == 0


def test_review_hardening_not_before_truncation_authority_ado_and_bot_shadowing(
    tmp_path: Path,
) -> None:
    # 1. Live comments require explicit not_before backlog protection; dry_run is permitted without it.
    with pytest.raises(ValueError, match="not_before"):
        StaleReminderTargetConfig(
            policy=StaleReminderPolicy(thresholds=(("1d", 86_400),)),
            comments=CommentWriteConfig(
                enabled=True,
                dry_run=False,
                credential_command=(sys.executable, "-c", "print('tok')"),
            ),
        )
    dry_cfg = StaleReminderTargetConfig(
        policy=StaleReminderPolicy(thresholds=(("1d", 86_400),)),
        comments=CommentWriteConfig(
            enabled=True,
            dry_run=True,
            credential_command=(sys.executable, "-c", "print('tok')"),
        ),
    )
    assert dry_cfg.comments.dry_run is True

    # 2. Truncated comment history at MAX_COMMENT_PAGES fails closed instead of allowing duplicates.
    gh_ident = RepositoryIdentity("test", "github", "https://github.com", "writer", "owner/repo")
    full_page = [{"id": i, "body": "c", "user": {"login": "u"}} for i in range(1, 101)]
    trunc_opener = _FakeOpener(lambda _m, _u, _h, _b: (200, full_page))
    client = ForgeCommentClient(
        dry_cfg.comments,
        token_provider=lambda _a, _t: "write_tok",
        opener=trunc_opener,
    )
    with pytest.raises(ForgeCommentError, match="truncated"):
        client.list_comments(gh_ident, 99)

    # 3. Expired authority refuses POST before hitting the forge.
    post_calls = [0]

    def _count_post(method: str, _u: str, _h: dict[str, str], _b: Any) -> tuple[int, Any]:
        if method == "POST":
            post_calls[0] += 1
        return 201, {"id": 1, "body": "ok"}

    budget_client = ForgeCommentClient(
        dry_cfg.comments,
        token_provider=lambda _a, _t: "write_tok",
        opener=_FakeOpener(_count_post),
    )
    marker = format_marker("1d", "77", "2026-12-08")
    with pytest.raises(ForgeCommentError, match="budget exhausted"):
        budget_client.post_comment(gh_ident, 99, f"hi\n{marker}", marker=marker, remaining_budget=lambda: 0.2)
    assert post_calls[0] == 0

    # 4. Azure DevOps GUID author renders @<GUID> instead of @GUID.
    ado_body = render_stale_reminder_comment(
        {
            "author": "12345678-1234-1234-1234-123456789abc",
            "milestone": "1d",
            "waiting_since": 1_765_000_000,
            "action": "address_review",
            "marker": marker,
        },
        provider="azure-devops",
    )
    assert "@<12345678-1234-1234-1234-123456789abc>" in ado_body

    # 5. Bot CHANGES_REQUESTED on current head does not shadow human CHANGES_REQUESTED on earlier head,
    #    and distinct conflict occurrences produce distinct waiting_review_ids.
    base = 1_765_000_000
    now_box = [float(base)]
    _store, identity, projection, subs = _provision(tmp_path, now_box)
    head1 = "1" * 40
    head2 = "2" * 40
    _observe_prs(
        projection,
        identity,
        [
            {
                "pr": 40,
                "author": "alice",
                "head_sha": head1,
                "reviews": [{
                    "id": 700,
                    "state": "CHANGES_REQUESTED",
                    "user": "human_rev",
                    "commit_id": head1,
                    "dismissed": False,
                    "submitted_at": _iso(base),
                }],
            },
            {"pr": 41, "author": "bob", "head_sha": head1, "mergeable": False},
        ],
        now=base,
    )
    now_box[0] = float(base + 2 * 86_400)
    # Advance PR 40 to head2 with a bot CHANGES_REQUESTED on head2 alongside standing human on head1.
    _observe_prs(
        projection,
        identity,
        [
            {
                "pr": 40,
                "author": "alice",
                "head_sha": head2,
                "reviews": [
                    {
                        "id": 700,
                        "state": "CHANGES_REQUESTED",
                        "user": "human_rev",
                        "commit_id": head1,
                        "dismissed": False,
                        "submitted_at": _iso(base),
                    },
                    {
                        "id": 701,
                        "state": "CHANGES_REQUESTED",
                        "user": "lint-bot[bot]",
                        "commit_id": head2,
                        "dismissed": False,
                        "submitted_at": _iso(base + 3600),
                    },
                ],
            },
            {"pr": 41, "author": "bob", "head_sha": head1, "mergeable": False},
        ],
        now=int(now_box[0]),
    )
    res1 = subs.execute(
        identity.key, "c", "stale-reminders", {"thresholds": ["1d"]},
        expires_at=int(now_box[0]) + 1000,
    )
    due_by_pr = {row["pr"]: row for row in res1["due"]}
    assert 40 in due_by_pr and due_by_pr[40]["waiting_review_id"] == "700"
    assert due_by_pr[40]["action"] == "re_request_review"
    first_conflict_id = due_by_pr[41]["waiting_review_id"]
    first_conflict_since = due_by_pr[41]["waiting_since"]
    assert first_conflict_id == f"conflict:{head1[:12]}"

    # Base-only update while conflict remains unresolved preserves waiting_since and identity!
    now_box[0] += 3600
    _observe_prs(
        projection, identity, [{"pr": 41, "author": "bob", "head_sha": head1, "base_sha": "d" * 40, "mergeable": False}],
        now=int(now_box[0]),
    )
    res_base_only = subs.execute(
        identity.key, "c", "stale-reminders", {"thresholds": ["1d"]},
        expires_at=int(now_box[0]) + 1000,
    )
    row_base_only = {row["pr"]: row for row in res_base_only["due"]}[41]
    assert row_base_only["waiting_since"] == first_conflict_since
    assert row_base_only["waiting_review_id"] == first_conflict_id

    # Simultaneous loss of BOTH cache and ledger on a later UTC day still matches the forge marker!
    forge_comments_41: list[dict[str, Any]] = []
    posts_41 = [0]

    def _conflict_forge(method: str, _u: str, _h: dict[str, str], body: Any) -> tuple[int, Any]:
        if method == "GET":
            return 200, list(forge_comments_41)
        posts_41[0] += 1
        row = {"id": 900 + posts_41[0], "body": body["body"], "user": {"login": "bot"}, "html_url": "https://github.com/owner/repo/pull/41#issuecomment-901"}
        forge_comments_41.append(row)
        return 201, row

    conflict_cfg = StaleReminderTargetConfig(
        policy=StaleReminderPolicy(thresholds=(("1d", 86_400),), actions=("rebase",), not_before=base - 60),
        comments=CommentWriteConfig(enabled=True, dry_run=False, credential_command=(sys.executable, "-c", "print('t')")),
    )
    runner_before_loss = StaleReminderRunner(
        projection,
        {identity.key: conflict_cfg},
        comment_client_factory=lambda c: ForgeCommentClient(c, token_provider=lambda _a, _t: "tok", opener=_FakeOpener(_conflict_forge)),
    )
    assert runner_before_loss.process_cycle(expires_at=int(now_box[0]) + 1000)["posted"] == 1
    assert posts_41[0] == 1

    # Wipe BOTH watch-replay.json AND stale-reminders.json and rebuild 3 UTC days later!
    rebuilt_dir = tmp_path / "rebuilt"
    rebuilt_dir.mkdir()
    now_box[0] += 3 * 86_400
    _s2, _id2, proj2, _subs2 = _provision(rebuilt_dir, now_box)
    _observe_prs(proj2, identity, [{"pr": 41, "author": "bob", "head_sha": head1, "mergeable": False}], now=int(now_box[0]))
    now_box[0] += 2 * 86_400
    _observe_prs(proj2, identity, [{"pr": 41, "author": "bob", "head_sha": head1, "mergeable": False}], now=int(now_box[0]))
    runner_after_loss = StaleReminderRunner(
        proj2,
        {identity.key: conflict_cfg},
        comment_client_factory=lambda c: ForgeCommentClient(c, token_provider=lambda _a, _t: "tok", opener=_FakeOpener(_conflict_forge)),
    )
    after_both_lost = runner_after_loss.process_cycle(expires_at=int(now_box[0]) + 1000)
    assert after_both_lost["posted"] == 0 and after_both_lost["already_present"] == 1
    assert posts_41[0] == 1


def test_storage_compatibility_adoption_rollback_trickle_deadline_and_expiry_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Explicit storage-compatibility boundary & rollback with real preceding/current readers.
    base = 1_765_000_000
    now_box = [float(base + 2 * 86_400)]
    legacy_store = ReplayStore(
        tmp_path,
        "test",
        clock=lambda: now_box[0],
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
        repository_stale_reminders=False,
    )
    legacy_store.provision()
    identity = RepositoryIdentity("test", "github", "https://github.com", "reader", "owner/repo")
    head = "a" * 40
    _observe_prs(
        RepositoryProjection(legacy_store, (identity,)),
        identity,
        [{
            "pr": 50,
            "author": "alice",
            "head_sha": head,
            "reviews": [{
                "id": 950,
                "state": "CHANGES_REQUESTED",
                "user": "rev",
                "commit_id": head,
                "dismissed": False,
                "submitted_at": _iso(base),
            }],
        }],
        now=int(now_box[0]),
    )

    # New reader explicitly adopts repository_stale_reminders_version:1; legacy reader then refuses.
    new_store = ReplayStore(
        tmp_path,
        "test",
        clock=lambda: now_box[0],
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
        repository_stale_reminders=True,
    )
    assert adopt_stale_reminders(
        new_store, lifecycle_checkpoint=lambda: None, expires_at=int(now_box[0]) + 1000,
    )["status"] == "adopted"
    with pytest.raises(ReplayStoreInvalid, match="stale-reminders"):
        RepositoryProjection(legacy_store, (identity,)).query(identity.key, expires_at=int(now_box[0]) + 1000)

    # Emit one stale_reminder_due event while an active subscriber has not acknowledged it yet.
    proj = RepositoryProjection(new_store, (identity,))
    subs = RepositorySubscriptions(proj)
    sub = subs.execute(
        identity.key, "c", "subscribe", {"request_id": "r-rb", "ttl": 3600},
        expires_at=int(now_box[0]) + 1000,
    )["subscription"]
    cfg = StaleReminderTargetConfig(policy=StaleReminderPolicy(thresholds=(("1d", 86_400),)))
    runner = StaleReminderRunner(proj, {identity.key: cfg})
    assert runner.process_cycle(expires_at=int(now_box[0]) + 1000)["emitted"] == 1

    # Rollback refuses while the active subscriber protects the unacknowledged reminder event.
    with pytest.raises(RepositoryBackpressure, match="unacknowledged stale_reminder_due"):
        retire_stale_reminders(
            new_store, lifecycle_checkpoint=lambda: None, expires_at=int(now_box[0]) + 1000,
        )

    # After subscriber delivers & acknowledges, rollback succeeds and legacy reader reads cleanly!
    evs = subs.execute(
        identity.key, "c", "events", {"registration_id": sub["registration_id"]},
        expires_at=int(now_box[0]) + 1000,
    )["events"]
    subs.execute(
        identity.key, "c", "acknowledge",
        {"registration_id": sub["registration_id"], "event_id": evs[-1]["event_id"]},
        expires_at=int(now_box[0]) + 1000,
    )
    # Dry-run preview verifies constraints and reports proposed removals without changing disk state.
    before_dry = new_store.path.read_bytes()
    preview = retire_stale_reminders(
        new_store, lifecycle_checkpoint=lambda: None, expires_at=int(now_box[0]) + 1000, dry_run=True,
    )
    assert preview == {"status": "dry_run", "would_retire": True, "removed_events": 1}
    assert new_store.path.read_bytes() == before_dry

    retired = retire_stale_reminders(
        new_store, lifecycle_checkpoint=lambda: None, expires_at=int(now_box[0]) + 1000,
    )
    assert retired == {"status": "retired", "removed_events": 1}
    assert RepositoryProjection(legacy_store, (identity,)).query(
        identity.key, expires_at=int(now_box[0]) + 1000,
    )["pulls"][0]["number"] == 50

    # 2. Slow-trickling forge response hits absolute monotonic deadline in _read_bounded.
    mono = [100.0]

    class _TrickleResponse:
        status = 200

        def read(self, _n: int = -1) -> bytes:
            mono[0] += 0.6
            return b"x"

        def __enter__(self) -> _TrickleResponse:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    class _TrickleOpener(urllib.request.OpenerDirector):
        def open(self, fullurl: Any, data: Any = None, timeout: Any = None) -> Any:
            return _TrickleResponse()

    monkeypatch.setattr(time, "monotonic", lambda: mono[0])
    trickle_client = ForgeCommentClient(
        CommentWriteConfig(
            enabled=True,
            timeout_seconds=1.0,
            credential_command=(sys.executable, "-c", "print('t')"),
        ),
        token_provider=lambda _a, _t: "write_tok",
        opener=_TrickleOpener(),
    )
    with pytest.raises(ForgeCommentError, match="deadline expired"):
        trickle_client.list_comments(identity, 50)

    # 3. Completed comment delivery is persisted to ledger even if emit_stale_reminder expires.
    assert adopt_stale_reminders(
        new_store, lifecycle_checkpoint=lambda: None, expires_at=int(now_box[0]) + 1000,
    )["status"] == "adopted"
    (tmp_path / "stale-reminders.json").unlink(missing_ok=True)
    live_cfg = StaleReminderTargetConfig(
        policy=StaleReminderPolicy(thresholds=(("1d", 86_400),), not_before=base - 60),
        comments=CommentWriteConfig(
            enabled=True,
            dry_run=False,
            credential_command=(sys.executable, "-c", "print('t')"),
        ),
    )
    expires = int(now_box[0]) + 10

    def post_then_expire(method: str, _u: str, _h: dict[str, str], body: Any) -> tuple[int, Any]:
        if method == "GET":
            return 200, []
        # Advance clock past expires_at right as POST completes!
        now_box[0] = float(expires + 1)
        return 201, {"id": 777, "body": body["body"], "html_url": "https://github.com/owner/repo/pull/50#issuecomment-777"}

    exp_runner = StaleReminderRunner(
        proj,
        {identity.key: live_cfg},
        comment_client_factory=lambda c: ForgeCommentClient(
            c, token_provider=lambda _a, _t: "write_tok", opener=_FakeOpener(post_then_expire),
        ),
    )
    with pytest.raises(ReplayCallerExpired):
        exp_runner.process_cycle(expires_at=expires)
    saved = json.loads((tmp_path / "stale-reminders.json").read_text(encoding="utf-8"))["entries"]
    assert any(
        row["pr"] == 50 and row["comment_status"] == "posted" and row["comment_id"] == 777
        for row in saved.values()
    )


def test_watch_service_reminder_worker_isolation_non_overlap_and_timed_out_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeConnector:
        def __init__(self, **_kwargs: Any) -> None:
            self.connected = asyncio.Event()

        async def run(self, stop: asyncio.Event) -> None:
            self.connected.set()
            try:
                await stop.wait()
            finally:
                self.connected.clear()

    monkeypatch.setattr(watch_service, "ServiceConnector", _FakeConnector)
    monkeypatch.setattr(repository_native, "qualify", lambda *_a, **_kw: None)

    # Start WatchService directly on an existing activity-only state root (no stale_reminders_version).
    activity_only_store = ReplayStore(
        tmp_path.resolve(),
        "test",
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
        repository_stale_reminders=False,
    )
    activity_only_store.provision()
    store = ReplayStore(
        tmp_path.resolve(),
        "test",
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
        repository_stale_reminders=True,
    )
    identity = RepositoryIdentity("test", "github", "https://github.com", "reader", "owner/repo")
    scope = ConsumerScope("consumer-a", identity.key, identity.repo)
    native_cfg = tmp_path / "native.yaml"
    native_cfg.write_text("repos: {}\n", encoding="utf-8")

    entered = threading.Event()
    release = threading.Event()
    counter_lock = threading.Lock()
    active_workers = [0]
    max_concurrent = [0]
    obs_cycles = [0]

    async def access() -> str:
        return "synthetic"

    service = WatchService(
        store,
        fleet="fleet-a",
        gateway="gateway-a",
        slot="service-a",
        bindings=(WatchScopeBinding("caller-a", "project", scope),),
        observations=(
            NativeObservationBinding(
                identity.key,
                identity.repo,
                sys.executable,
                (sys.executable,),
                (sys.executable, "-c", "print('t')"),
                identity,
                str(native_cfg.resolve()),
            ),
        ),
        gateway_origin="https://gateway.invalid",
        access_token_callback=access,
        proof_key=object(),
        authority=lambda: int(time.time()) + 60,
        checkpoint=lambda: None,
        interval=0.01,
        stale_reminders={
            identity.key: StaleReminderTargetConfig(
                policy=StaleReminderPolicy(thresholds=(("1d", 86_400),)),
            ),
        },
    )

    def fake_obs_cycle(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        with counter_lock:
            obs_cycles[0] += 1
        return {"status": "observed", "observed": 0, "unavailable": 0, "unbound": 0}

    def blocked_reminders(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        with counter_lock:
            active_workers[0] += 1
            if active_workers[0] > max_concurrent[0]:
                max_concurrent[0] = active_workers[0]
        entered.set()
        try:
            assert release.wait(5)
            return {"status": "processed", "processed": 0}
        finally:
            with counter_lock:
                active_workers[0] -= 1

    monkeypatch.setattr(service.observer, "cycle", fake_obs_cycle)
    monkeypatch.setattr(service._stale_reminders, "process_cycle", blocked_reminders)

    async def scenario() -> None:
        await service.start()
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            # Observation cycles continue while the reminder worker is blocked.
            deadline = time.monotonic() + 3.0
            while obs_cycles[0] < 4 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert obs_cycles[0] >= 4
            assert max_concurrent[0] == 1
            # Timed-out close must retain the singleton lease until the worker settles.
            with pytest.raises(TimeoutError):
                await service.close(timeout=0.02)
            assert service.status()["writer_held"]
            with pytest.raises(AlreadyRunningError):
                SingleInstance(store.root, service="agent-pull-requests-watch").acquire()
        finally:
            release.set()
            await service.close(timeout=3)
        assert service.status()["closed"] and not service.status()["writer_held"]
        with SingleInstance(store.root, service="agent-pull-requests-watch"):
            pass

    asyncio.run(scenario())


def test_recheck_skips_closed_pr_during_comment_fetch_and_backoff_holds_on_unemitted(
    tmp_path: Path,
) -> None:
    base = 1_765_000_000
    now_box = [float(base + 2 * 86_400)]
    _store, identity, projection, _subs = _provision(tmp_path, now_box)
    head = "a" * 40
    _observe_prs(
        projection,
        identity,
        [{
            "pr": 60,
            "author": "alice",
            "head_sha": head,
            "reviews": [{
                "id": 960,
                "state": "CHANGES_REQUESTED",
                "user": "rev",
                "commit_id": head,
                "dismissed": False,
                "submitted_at": _iso(base),
            }],
        }],
        now=int(now_box[0]),
    )

    posts = [0]

    def close_during_list(method: str, _u: str, _h: dict[str, str], _b: Any) -> tuple[int, Any]:
        if method == "GET":
            # PR closes while comment history is being fetched!
            _observe_prs(
                projection,
                identity,
                [{"pr": 60, "author": "alice", "head_sha": head, "pr_state": "closed"}],
                now=int(now_box[0]),
            )
            return 200, []
        posts[0] += 1
        return 201, {"id": 1, "body": "should not post"}

    cfg = StaleReminderTargetConfig(
        policy=StaleReminderPolicy(thresholds=(("1d", 86_400),), not_before=base - 60),
        comments=CommentWriteConfig(
            enabled=True,
            dry_run=False,
            credential_command=(sys.executable, "-c", "print('t')"),
        ),
    )
    runner = StaleReminderRunner(
        projection,
        {identity.key: cfg},
        comment_client_factory=lambda c: ForgeCommentClient(
            c, token_provider=lambda _a, _t: "write_tok", opener=_FakeOpener(close_during_list),
        ),
    )
    res = runner.process_cycle(expires_at=int(now_box[0]) + 1000)
    assert posts[0] == 0
    assert res["posted"] == 0 and res["emitted"] == 0
