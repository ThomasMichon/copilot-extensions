"""Tests for direct per-repo PR config resolution and 3-tier dynamic subscriptions."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import __main__ as apr_main
from agent_pull_requests.dynamic_subscriptions import (
    DynamicSubscriptionStore,
)
from agent_pull_requests.repo_config import (
    parse_remote_slug_and_protocol,
    resolve_perspective,
    resolve_repo_config,
)
from agent_pull_requests.watch_contract import PRSnapshot
from agent_pull_requests.watch_daemon import WatchDaemon


def test_parse_remote_slug_and_protocol_covers_github_gitea_and_ado() -> None:
    assert parse_remote_slug_and_protocol("https://github.com/octo/demo.git") == (
        "octo/demo", "github", "",
    )
    assert parse_remote_slug_and_protocol("git@github.com:octo/demo.git") == (
        "octo/demo", "github", "",
    )
    assert parse_remote_slug_and_protocol("https://gitea.example.test/team/app.git") == (
        "team/app", "gitea", "https://gitea.example.test",
    )
    assert parse_remote_slug_and_protocol(
        "https://dev.azure.com/myorg/MyProj/_git/my-repo",
    ) == ("MyProj/my-repo", "azure-devops", "https://dev.azure.com/myorg")
    assert parse_remote_slug_and_protocol(
        "git@ssh.dev.azure.com:v3/myorg/MyProj/my-repo",
    ) == ("MyProj/my-repo", "azure-devops", "https://dev.azure.com/myorg")
    assert parse_remote_slug_and_protocol(
        "https://myorg.visualstudio.com/MyProj/_git/my-repo",
    ) == ("MyProj/my-repo", "azure-devops", "https://dev.azure.com/myorg")


def test_resolve_repo_config_layers_global_inrepo_and_project_overrides(tmp_path: Path) -> None:
    home = tmp_path / "home"
    wt_home = home / ".agent-worktrees"
    wt_home.mkdir(parents=True)
    anchor = tmp_path / "anchors" / "demo-gitea"
    (anchor / ".git").mkdir(parents=True)
    (anchor / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://gitea.internal.test/org/demo-gitea.git\n',
        encoding="utf-8",
    )
    (anchor / ".copilot-extensions" / "agent-worktrees").mkdir(parents=True)
    (anchor / ".copilot-extensions" / "agent-worktrees" / "config.yaml").write_text(
        "\n".join([
            "default_branch: master",
            "pr:",
            "  provider: gitea",
            "  api_base: https://gitea.internal.test",
            "  token_command: vault get gitea-token",
            "  reviewer: bot-reviewer",
            "  review_blocking: true",
            "  automerge_label: auto-merge",
            "  hold_labels: [do-not-merge, wip]",
        ]) + "\n",
        encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        f"repos:\n  demo-gitea:\n    anchor: {anchor.as_posix()}\n",
        encoding="utf-8",
    )
    (wt_home / "config.yaml").write_text(
        "default_branch: main\npr:\n  provider: github\n",
        encoding="utf-8",
    )
    proj_dir = home / ".demo-gitea"
    proj_dir.mkdir(parents=True)
    (proj_dir / "config.yaml").write_text(
        "pr:\n  perspective: reviewer\n  merge_actor: consent-gate\n",
        encoding="utf-8",
    )

    cfg = resolve_repo_config(
        "org/demo-gitea", home=home, worktrees_home=wt_home, cwd=tmp_path,
    )
    assert cfg.repo == "org/demo-gitea"
    assert cfg.protocol == "gitea"
    assert cfg.perspective == "reviewer"
    assert cfg.api_base == "https://gitea.internal.test"
    assert cfg.token_command == "vault get gitea-token"
    assert cfg.default_branch == "master"
    assert cfg.reviewer == "bot-reviewer"
    assert cfg.review_blocking is True
    assert cfg.automerge_label == "auto-merge"
    assert cfg.hold_labels == ("do-not-merge", "wip")
    assert cfg.merge_actor == "consent-gate"
    assert cfg.source == "project"

    # Secret-free subscription descriptor must never expose credential commands or env vars.
    descriptor = cfg.subscription_descriptor()
    assert "token_command" not in descriptor
    assert "token_env" not in descriptor
    assert descriptor["protocol"] == "gitea"
    assert descriptor["perspective"] == "reviewer"


def test_resolve_repo_config_infers_arbitrary_unregistered_repo_and_verb_perspective(
    tmp_path: Path,
) -> None:
    home = tmp_path / "empty-home"
    home.mkdir()
    cfg_author = resolve_repo_config(
        "arbitrary/project", verb="create", home=home, worktrees_home=home / ".agent-worktrees",
        cwd=tmp_path,
    )
    assert cfg_author.protocol == "github"
    assert cfg_author.perspective == "author"
    assert cfg_author.source == "inferred"

    cfg_reviewer = resolve_repo_config(
        "arbitrary/project", verb="review", home=home, worktrees_home=home / ".agent-worktrees",
        cwd=tmp_path,
    )
    assert cfg_reviewer.perspective == "reviewer"
    assert resolve_perspective(explicit="author", verb="review") == "author"
    assert resolve_perspective(verb="threads") == "reviewer"
    assert resolve_perspective(verb="merge") == "author"


def test_dynamic_subscriptions_three_tiers_lifecycle_and_persistence(tmp_path: Path) -> None:
    store = DynamicSubscriptionStore(state_root=tmp_path, persist=True)
    t0 = 1_700_000_000.0

    # 1. Temporary ad-hoc subscription for arbitrary one-off repo expires after idle TTL.
    temp_res = store.ensure(
        scope="temp", repo="oneoff/repo", number=12, protocol="github",
        perspective="author", idle_ttl_seconds=120, now=t0,
    )
    assert temp_res["created"] is True
    # Repeat access refreshes idle TTL rather than duplicating.
    temp_refresh = store.ensure(
        scope="temp", repo="oneoff/repo", number=12, protocol="github",
        perspective="author", idle_ttl_seconds=120, now=t0 + 100.0,
    )
    assert temp_refresh["created"] is False
    assert temp_refresh["subscription"]["subscription_id"] == temp_res["subscription"]["subscription_id"]
    assert store.sweep_expired(now=t0 + 150.0) == []
    expired = store.sweep_expired(now=t0 + 225.0)
    assert len(expired) == 1 and expired[0]["state"] == "expired"

    # 2. Single-PR Author & Reviewer lifetime subscriptions survive until merge/close/abandon/staleness.
    author_pr = store.ensure(
        scope="pr", repo="org/app", number=42, protocol="gitea",
        perspective="author", api_base="https://gitea.example.test",
        max_staleness_seconds=600, now=t0,
    )
    reviewer_pr = store.ensure(
        scope="pr", repo="org/app", number=42, protocol="gitea",
        perspective="reviewer", api_base="https://gitea.example.test",
        max_staleness_seconds=600, now=t0,
    )
    assert author_pr["created"] is True and reviewer_pr["created"] is True
    assert store.active_pr_targets(now=t0 + 10.0) == [("org/app", 42)]

    # Activity update advances staleness clock.
    retired_open = store.observe_snapshot(
        "org/app", 42,
        PRSnapshot(pr_state="open", head_sha="aaa111", updated_at="2026-12-16T10:00:00Z", provider="gitea"),
        now=t0 + 400.0,
    )
    assert retired_open == []
    assert store.sweep_expired(now=t0 + 800.0) == []

    # Cached snapshot serves hit.
    hit = store.cached_snapshot("org/app", 42, now=t0 + 810.0)
    assert hit is not None
    assert hit["snapshot"]["head_sha"] == "aaa111"

    # Exceeding max_staleness_seconds without PR update retires as stale.
    stale_pr = store.ensure(
        scope="pr", repo="org/app", number=99, protocol="gitea",
        perspective="author", max_staleness_seconds=300, now=t0,
    )
    assert stale_pr["created"] is True
    stale_retired = store.sweep_expired(now=t0 + 305.0)
    assert any(r["number"] == 99 and r["state"] == "stale" for r in stale_retired)

    # Explicit abandon retires single PR cleanly.
    abandoned_pr = store.ensure(
        scope="pr", repo="org/app", number=77, protocol="gitea",
        perspective="author", now=t0 + 820.0,
    )
    assert abandoned_pr["created"] is True
    abandoned = store.abandon_pr("org/app", 77, now=t0 + 825.0)
    assert len(abandoned) == 1 and abandoned[0]["state"] == "abandoned"

    # Observing MERGED retires both Author and Reviewer lifetime subscriptions on PR #42.
    merged_retired = store.observe_snapshot(
        "org/app", 42,
        PRSnapshot(pr_state="closed", merged=True, head_sha="aaa111", provider="gitea"),
        now=t0 + 830.0,
    )
    assert len(merged_retired) == 2
    assert all(r["state"] == "merged" for r in merged_retired)
    assert store.active_pr_targets(now=t0 + 831.0) == []

    # 3. Whole-repo filter-intent subscription validates pr_filters and persists across reload.
    with pytest.raises(ValueError):
        store.ensure(
            scope="repo", repo="org/app", protocol="gitea", perspective="reviewer",
            filter_intent={"bogus": ["x"]}, now=t0 + 835.0,
        )
    valid_filter: dict[str, Any] = {
        "protocol": "agent-pull-requests.filters/v1",
        "where": {"from": {"users": ["alice", "bob"]}},
    }
    repo_sub = store.ensure(
        scope="repo", repo="org/app", protocol="gitea", perspective="reviewer",
        subscriber_id="wheatley-emitter",
        filter_intent=valid_filter,
        ttl_seconds=3600,
        now=t0 + 840.0,
    )
    assert repo_sub["created"] is True
    assert repo_sub["subscription"]["filter_revision"]
    targets = store.active_repo_targets(now=t0 + 850.0)
    assert len(targets) == 1
    assert targets[0]["repo"] == "org/app"
    assert targets[0]["perspectives"] == ["reviewer"]
    assert targets[0]["filters"] == [valid_filter]

    # Reload from disk into a fresh store instance.
    reloaded = DynamicSubscriptionStore(state_root=tmp_path, persist=True)
    active = reloaded.list_subscriptions(now=t0 + 860.0)
    assert len(active) == 1
    assert active[0]["subscription_id"] == repo_sub["subscription"]["subscription_id"]
    # Expires after TTL.
    assert reloaded.list_subscriptions(now=t0 + 5000.0) == []


def test_watch_daemon_polls_and_retires_dynamic_pr_subscriptions(tmp_path: Path) -> None:
    calls = 0
    merged_gate = threading.Event()

    def _fetch(repo: str, number: int) -> PRSnapshot:
        nonlocal calls
        calls += 1
        if merged_gate.is_set():
            return PRSnapshot(
                pr_state="closed", merged=True, head_sha="bbb222",
                review_decision="APPROVED", checks_state="success", provider="github",
            )
        return PRSnapshot(
            pr_state="open", merged=False, head_sha="aaa111",
            review_decision="REVIEW_REQUIRED", checks_state="pending", provider="github",
        )

    daemon = WatchDaemon(
        fetch=_fetch, poll_interval=0.05, idle_exit=0.1, persist=True, state_root=tmp_path,
    )
    try:
        # One-off cached_snapshot with ensure_temp auto-enrolls + fetches once + starts poller.
        miss = daemon.compute("cached_snapshot", {
            "repo": "octo/demo", "number": 7, "ensure_temp": True,
            "protocol": "github", "perspective": "author",
        })
        assert miss["ok"] is True and miss["enrolled"] is True
        assert miss["snapshot"]["head_sha"] == "aaa111"

        # Immediate second read hits cache without another fetch.
        calls_before_hit = calls
        hit = daemon.compute("cached_snapshot", {"repo": "octo/demo", "number": 7})
        assert hit["ok"] is True and hit["hit"] is True
        assert hit["snapshot"]["head_sha"] == "aaa111"
        assert calls == calls_before_hit

        # Enroll Author lifetime PR subscription and verify poller retires it on MERGED.
        enrolled = daemon.compute("ensure_subscription", {
            "scope": "pr", "repo": "octo/demo", "number": 7,
            "protocol": "github", "perspective": "author",
        })
        assert enrolled["ok"] is True
        merged_gate.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            listed = daemon.compute("list_subscriptions", {"repo": "octo/demo"})
            if not listed["subscriptions"]:
                break
            time.sleep(0.05)
        listed = daemon.compute("list_subscriptions", {"repo": "octo/demo", "include_retired": True})
        assert all(sub["state"] == "merged" for sub in listed["subscriptions"])

        # Persisted active dynamic PR subscription resumes polling across daemon restart
        # even when classic watch-subscriptions.json is empty.
        merged_gate.clear()
        enrolled2 = daemon.compute("ensure_subscription", {
            "scope": "pr", "repo": "octo/demo", "number": 8,
            "protocol": "github", "perspective": "reviewer",
        })
        assert enrolled2["ok"] is True
    finally:
        daemon.close()

    resumed_seen = threading.Event()

    def _fetch_resumed(repo: str, number: int) -> PRSnapshot:
        if repo == "octo/demo" and number == 8:
            resumed_seen.set()
        return PRSnapshot(pr_state="open", head_sha="ccc333", provider="github")

    daemon2 = WatchDaemon(
        fetch=_fetch_resumed, poll_interval=0.05, idle_exit=0.1, persist=True, state_root=tmp_path,
    )
    try:
        assert resumed_seen.wait(3.0), "persisted dynamic PR subscription did not resume polling"
    finally:
        daemon2.close()


def test_cli_subscribe_and_subscriptions_commands_local_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(tmp_path))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    filter_arg = json.dumps({
        "protocol": "agent-pull-requests.filters/v1",
        "where": {"from": {"users": ["alice"]}},
    })
    rc = apr_main.main([
        "subscribe", "--repo", "octo/demo", "--perspective", "reviewer",
        "--filter", filter_arg, "--subscriber-id", "emitter-1",
        "--local-only", "--json",
    ])
    assert rc == 0
    sub_out = json.loads(capsys.readouterr().out)
    assert sub_out["ok"] is True
    assert sub_out["subscription"]["scope"] == "repo"
    assert sub_out["subscription"]["perspective"] == "reviewer"
    sub_id = sub_out["subscription"]["subscription_id"]

    rc_pr = apr_main.main([
        "subscribe", "--repo", "octo/demo", "--number", "55",
        "--perspective", "author", "--local-only", "--json",
    ])
    assert rc_pr == 0
    pr_out = json.loads(capsys.readouterr().out)
    assert pr_out["subscription"]["scope"] == "pr"
    assert pr_out["subscription"]["number"] == 55

    rc_list = apr_main.main(["subscriptions", "list", "--local-only", "--json"])
    assert rc_list == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed["subscriptions"]) == 2

    rc_abandon = apr_main.main([
        "subscriptions", "abandon", "--repo", "octo/demo", "--number", "55",
        "--local-only", "--json",
    ])
    assert rc_abandon == 0
    assert json.loads(capsys.readouterr().out)["retired"][0]["state"] == "abandoned"

    rc_cancel = apr_main.main([
        "subscriptions", "cancel", sub_id, "--local-only", "--json",
    ])
    assert rc_cancel == 0
    assert json.loads(capsys.readouterr().out)["retired"][0]["state"] == "cancelled"

    rc_cfg = apr_main.main([
        "subscriptions", "resolve-config", "--repo", "octo/demo", "--verb", "review", "--json",
    ])
    assert rc_cfg == 0
    cfg_out = json.loads(capsys.readouterr().out)
    assert cfg_out["ok"] is True
    assert cfg_out["protocol"] == "github"
    assert cfg_out["perspective"] == "reviewer"
