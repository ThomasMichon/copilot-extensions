"""Tests for direct per-repo PR config resolution and 3-tier dynamic subscriptions."""

from __future__ import annotations

import json
import os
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
        "\n".join([
            "repos:",
            "  demo-gitea:",
            "    paths:",
            f"      windows: {anchor.as_posix()}",
            f"      linux: {anchor.as_posix()}",
            f"      wsl: {anchor.as_posix()}",
            "    default_branch: registry-branch",
        ]) + "\n",
        encoding="utf-8",
    )
    (wt_home / "config.yaml").write_text(
        "default_branch: main\npr:\n  provider: github\n",
        encoding="utf-8",
    )
    proj_dir = home / ".demo-gitea"
    (proj_dir / "config.d").mkdir(parents=True)
    (proj_dir / "config.d" / "10-pr.yaml").write_text(
        "pr:\n  merge_actor: consent-gate\n  reviewer: dropin-reviewer\n",
        encoding="utf-8",
    )
    (proj_dir / "config.yaml").write_text(
        "\n".join([
            "pr:",
            "  perspective: reviewer",
            "repos:",
            "  demo-gitea:",
            "    default_branch: release",
        ]) + "\n",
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
    assert cfg.default_branch == "release"
    assert cfg.reviewer == "dropin-reviewer"
    assert cfg.review_blocking is True
    assert cfg.automerge_label == "auto-merge"
    assert cfg.hold_labels == ("do-not-merge", "wip")
    assert cfg.merge_actor == "consent-gate"
    assert cfg.source == "project"

    # Unrelated owner sharing the same repo basename must NOT inherit demo-gitea's config.
    other = resolve_repo_config(
        "other-owner/demo-gitea", home=home, worktrees_home=wt_home, cwd=tmp_path,
    )
    assert other.protocol == "github"
    assert other.api_base == ""
    assert other.source == "global"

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


def test_resolve_repo_config_follows_committed_remote_head_and_declared_branch(
    tmp_path: Path,
) -> None:
    import subprocess

    bare = tmp_path / "remote.git"
    work = tmp_path / "checkout"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "t@example.test"], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "Test"], check=True)
    subprocess.run(
        ["git", "-C", str(work), "remote", "add", "origin", str(bare)], check=True,
    )

    cfg_path = work / ".copilot-extensions" / "agent-worktrees" / "config.yaml"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(
        "default_branch: dev\npr:\n  provider: github\n  reviewer: main-reviewer\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(work), "add", "."], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "main config"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "main"], check=True, capture_output=True)

    # Create `dev` branch with different committed PR policy and push to origin.
    subprocess.run(["git", "-C", str(work), "checkout", "-b", "dev"], check=True, capture_output=True)
    cfg_path.write_text(
        "default_branch: dev\npr:\n  provider: gitea\n  api_base: https://gitea.dev.test/App\n  reviewer: dev-reviewer\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(work), "add", "."], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "dev config"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "dev"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(work), "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
        check=True,
    )

    # Switch working tree to an uncommitted feature branch with a completely different file.
    subprocess.run(["git", "-C", str(work), "checkout", "-b", "feat/stale"], check=True, capture_output=True)
    cfg_path.write_text("pr:\n  provider: azure-devops\n  reviewer: stale-feature\n", encoding="utf-8")

    home = tmp_path / "home"
    wt_home = home / ".agent-worktrees"
    wt_home.mkdir(parents=True)
    (wt_home / "repos.yaml").write_text(
        "\n".join([
            "repos:",
            "  two-hop:",
            "    remote: https://gitea.dev.test/org/two-hop.git",
            "    paths:",
            f"      windows: {work.as_posix()}",
            f"      linux: {work.as_posix()}",
            f"      wsl: {work.as_posix()}",
        ]) + "\n",
        encoding="utf-8",
    )

    # Verify foreign GIT_DIR env var does not hijack git probes.
    foreign_bare = tmp_path / "foreign.git"
    subprocess.run(["git", "init", "--bare", str(foreign_bare)], check=True, capture_output=True)
    monkeypatch_env_backup = os.environ.get("GIT_DIR")
    os.environ["GIT_DIR"] = str(foreign_bare)
    try:
        resolved = resolve_repo_config(
            "org/two-hop", home=home, worktrees_home=wt_home, cwd=tmp_path,
        )
    finally:
        if monkeypatch_env_backup is None:
            os.environ.pop("GIT_DIR", None)
        else:
            os.environ["GIT_DIR"] = monkeypatch_env_backup
    assert resolved.protocol == "gitea"
    assert resolved.api_base == "https://gitea.dev.test/App"
    assert resolved.reviewer == "dev-reviewer"
    assert resolved.source == "inrepo-committed"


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
    assert store.active_pr_targets(now=t0 + 10.0) == [
        ("org/app", 42, "gitea", "https://gitea.example.test"),
    ]

    # Same slug/number on a different provider stays isolated (never overwritten or retired together).
    gh_pr = store.ensure(
        scope="pr", repo="org/app", number=42, protocol="github",
        perspective="author", max_staleness_seconds=600, now=t0 + 15.0,
    )
    assert gh_pr["created"] is True
    assert gh_pr["subscription"]["subscription_id"] != author_pr["subscription"]["subscription_id"]
    gh_retired = store.observe_snapshot(
        "org/app", 42,
        PRSnapshot(pr_state="closed", merged=True, head_sha="gh999", provider="github"),
        protocol="github", api_base="", now=t0 + 20.0,
    )
    assert len(gh_retired) == 1 and gh_retired[0]["protocol"] == "github"
    # Gitea PR #42 remains active!
    assert store.active_pr_targets(now=t0 + 25.0) == [
        ("org/app", 42, "gitea", "https://gitea.example.test"),
    ]

    # Activity update advances staleness clock.
    retired_open = store.observe_snapshot(
        "org/app", 42,
        PRSnapshot(pr_state="open", head_sha="aaa111", updated_at="2026-12-16T10:00:00Z", provider="gitea"),
        protocol="gitea", api_base="https://gitea.example.test", now=t0 + 400.0,
    )
    assert retired_open == []
    assert store.sweep_expired(now=t0 + 800.0) == []

    # Cached snapshot serves hit strictly for matching provider binding.
    hit = store.cached_snapshot(
        "org/app", 42, protocol="gitea", api_base="https://gitea.example.test", now=t0 + 810.0,
    )
    assert hit is not None
    assert hit["snapshot"]["head_sha"] == "aaa111"
    assert store.cached_snapshot("org/app", 42, protocol="github", api_base="", now=t0 + 810.0) is None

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
    abandoned = store.abandon_pr("org/app", 77, protocol="gitea", api_base="", now=t0 + 825.0)
    assert len(abandoned) == 1 and abandoned[0]["state"] == "abandoned"

    # Observing MERGED retires both Author and Reviewer lifetime subscriptions on Gitea PR #42.
    merged_retired = store.observe_snapshot(
        "org/app", 42,
        PRSnapshot(pr_state="closed", merged=True, head_sha="aaa111", provider="gitea"),
        protocol="gitea", api_base="https://gitea.example.test", now=t0 + 830.0,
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
        subscriber_id="reviewer-emitter",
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

    # Independent store instance does not overwrite prior writes (inter-process lock + reload).
    peer_store = DynamicSubscriptionStore(state_root=tmp_path, persist=True)
    peer_sub = peer_store.ensure(
        scope="pr", repo="peer/repo", number=3, protocol="github",
        perspective="author", now=t0 + 855.0,
    )
    assert peer_sub["created"] is True
    # Original store mutating another PR preserves peer_store's subscription.
    store.ensure(
        scope="pr", repo="orig/repo", number=4, protocol="github",
        perspective="author", now=t0 + 856.0,
    )
    reloaded = DynamicSubscriptionStore(state_root=tmp_path, persist=True)
    active_ids = {s["subscription_id"] for s in reloaded.list_subscriptions(now=t0 + 860.0)}
    assert {
        repo_sub["subscription"]["subscription_id"],
        peer_sub["subscription"]["subscription_id"],
    } <= active_ids
    # Case-sensitive endpoint path must be preserved while scheme/host normalize.
    sub_upper = store.ensure(
        scope="pr", repo="org/case-app", number=5, protocol="gitea",
        perspective="author", api_base="HTTPS://FORGE.Example.Test/Gitea/", now=t0 + 857.0,
    )
    sub_lower = store.ensure(
        scope="pr", repo="org/case-app", number=5, protocol="gitea",
        perspective="author", api_base="https://forge.example.test/gitea", now=t0 + 858.0,
    )
    assert sub_upper["subscription"]["api_base"] == "https://forge.example.test/Gitea"
    assert sub_lower["subscription"]["api_base"] == "https://forge.example.test/gitea"
    assert sub_upper["subscription"]["subscription_id"] != sub_lower["subscription"]["subscription_id"]

    # Credential-bearing API URLs must be rejected before persistence or resolve-config output.
    with pytest.raises(ValueError, match="embedded credentials"):
        store.ensure(
            scope="pr", repo="org/sec", number=1, protocol="gitea",
            perspective="author", api_base="https://user:secret@forge.example.test", now=t0 + 859.0,
        )
    with pytest.raises(ValueError, match="embedded credentials"):
        resolve_repo_config(
            "org/sec", api_base="https://user:secret@forge.example.test",
            home=tmp_path, worktrees_home=tmp_path / ".agent-worktrees", cwd=tmp_path,
        )

    # Listing is read-only and respects TTL without clobbering disk.
    assert reloaded.list_subscriptions(scope="repo", now=t0 + 5000.0) == []


def test_managed_cell_and_app_footprint_config_roots_ignore_stale_legacy_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stale_home = tmp_path / "stale-home"
    (stale_home / ".demo").mkdir(parents=True)
    (stale_home / ".demo" / "config.yaml").write_text(
        "pr:\n  provider: github\n  reviewer: stale-legacy\n", encoding="utf-8",
    )

    # 1. Managed cell layout: <cell>/plugins/agent-worktrees + <cell>/repos/<id>/agent-worktrees
    cell = tmp_path / "cell"
    wt_plugin = cell / "plugins" / "agent-worktrees"
    apr_plugin = cell / "plugins" / "agent-pull-requests"
    wt_plugin.mkdir(parents=True)
    apr_plugin.mkdir(parents=True)
    (apr_plugin / "install.json").write_text("{}", encoding="utf-8")
    (wt_plugin / "repos.yaml").write_text(
        "repos:\n  demo:\n    remote: https://gitea.cell.test/org/demo.git\n",
        encoding="utf-8",
    )
    cell_proj = cell / "repos" / "repo-id-123"
    (cell_proj / "agent-worktrees").mkdir(parents=True)
    (cell_proj / "repository.json").write_text('{"project": "demo"}', encoding="utf-8")
    (cell_proj / "agent-worktrees" / "config.yaml").write_text(
        "pr:\n  provider: gitea\n  api_base: https://gitea.cell.test\n  reviewer: cell-reviewer\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(apr_plugin / "install.json"))
    monkeypatch.delenv("AGENT_WORKTREES_HOME", raising=False)
    cell_cfg = resolve_repo_config("org/demo", home=stale_home, cwd=tmp_path)
    assert cell_cfg.protocol == "gitea"
    assert cell_cfg.reviewer == "cell-reviewer"

    # 2. App-footprint layout: <suite>/apps/agent-worktrees + <suite>/repos/<name>
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    suite = tmp_path / "suite"
    app_wt = suite / "apps" / "agent-worktrees"
    app_wt.mkdir(parents=True)
    (app_wt / "repos.yaml").write_text(
        "repos:\n  demo:\n    remote: https://gitea.app.test/org/demo.git\n",
        encoding="utf-8",
    )
    app_proj = suite / "repos" / "demo"
    app_proj.mkdir(parents=True)
    (app_proj / "config.yaml").write_text(
        "pr:\n  provider: gitea\n  api_base: https://gitea.app.test\n  reviewer: app-reviewer\n",
        encoding="utf-8",
    )
    app_cfg = resolve_repo_config("org/demo", home=stale_home, worktrees_home=app_wt, cwd=tmp_path)
    assert app_cfg.protocol == "gitea"
    assert app_cfg.reviewer == "app-reviewer"


def test_watch_daemon_ownership_guards_block_revoked_dynamic_writes(tmp_path: Path) -> None:
    revoked = False

    def _guard() -> None:
        if revoked:
            raise PermissionError("writer authority revoked")

    def _fetch(repo: str, number: int) -> PRSnapshot:
        return PRSnapshot(pr_state="open", head_sha="h1", provider="github")

    daemon = WatchDaemon(
        fetch=_fetch, poll_interval=0.05, idle_exit=0.2,
        persist=True, state_root=tmp_path, effect_guard=_guard,
    )
    try:
        ok = daemon.compute("ensure_subscription", {
            "scope": "pr", "repo": "octo/guarded", "number": 1,
            "protocol": "github", "perspective": "author",
        })
        assert ok["ok"] is True

        # Revoke authority: control-plane request must refuse and write nothing new.
        revoked = True
        denied = daemon.compute("ensure_subscription", {
            "scope": "pr", "repo": "octo/guarded", "number": 2,
            "protocol": "github", "perspective": "author",
        })
        assert denied["ok"] is False
        assert "revoked" in denied["error"]

        # Poller observation must also fail closed without mutating disk when revoked.
        time.sleep(0.15)
        reloaded = DynamicSubscriptionStore(state_root=tmp_path, persist=True)
        nums = {s["number"] for s in reloaded.list_subscriptions()}
        assert nums == {1}
    finally:
        daemon.close()


def test_ledger_rolls_back_in_memory_state_on_guard_or_oserror_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_pull_requests.dynamic_subscriptions as ds_mod

    fail_guard = False

    def _guard() -> None:
        if fail_guard:
            raise PermissionError("write authority revoked")

    store = DynamicSubscriptionStore(state_root=tmp_path, persist=True, before_write=_guard)
    enrolled = store.ensure(
        scope="pr", repo="octo/atomic", number=10, protocol="github", perspective="author",
    )
    sub_id = enrolled["subscription"]["subscription_id"]

    # 1. Failed cancellation due to guard revocation keeps active_pr_targets intact in memory.
    fail_guard = True
    with pytest.raises(PermissionError):
        store.cancel(sub_id)
    assert store.active_pr_targets() == [("octo/atomic", 10, "github", "")]

    # 2. Failed terminal snapshot write due to OSError rolls back in-memory state too.
    fail_guard = False

    def _boom(_path: Path, _payload: dict[str, Any]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(ds_mod, "_atomic_write_json", _boom)
    with pytest.raises(OSError):
        store.observe_snapshot(
            "octo/atomic", 10,
            PRSnapshot(pr_state="closed", merged=True, head_sha="dead", provider="github"),
            protocol="github", api_base="",
        )
    assert store.active_pr_targets() == [("octo/atomic", 10, "github", "")]


def test_same_slug_across_forges_disambiguates_by_checkout_or_protocol_and_refuses_ambiguity(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    wt_home = home / ".agent-worktrees"
    wt_home.mkdir(parents=True)

    gh_anchor = tmp_path / "anchors" / "gh-app"
    (gh_anchor / ".git").mkdir(parents=True)
    (gh_anchor / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://github.com/org/shared.git\n', encoding="utf-8",
    )
    gt_anchor = tmp_path / "anchors" / "gt-app"
    (gt_anchor / ".git").mkdir(parents=True)
    (gt_anchor / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://gitea.example.test/org/shared.git\n', encoding="utf-8",
    )
    (wt_home / "repos.yaml").write_text(
        "\n".join([
            "repos:",
            "  gh-app:",
            "    remote: https://github.com/org/shared.git",
            f"    anchor: {gh_anchor.as_posix()}",
            "  gt-app:",
            "    remote: https://gitea.example.test/org/shared.git",
            f"    anchor: {gt_anchor.as_posix()}",
        ]) + "\n",
        encoding="utf-8",
    )

    # Bare slug from unrelated directory is ambiguous and must refuse rather than pick first.
    with pytest.raises(ValueError, match="ambiguous repository"):
        resolve_repo_config("org/shared", home=home, worktrees_home=wt_home, cwd=tmp_path)

    # Checkout remote disambiguates to Gitea cleanly.
    (gh_anchor / ".agent-worktrees.yaml").write_text(
        "pr:\n  provider: github\n  reviewer: gh-bot\n", encoding="utf-8",
    )
    (gt_anchor / ".agent-worktrees.yaml").write_text(
        "pr:\n  provider: gitea\n  api_base: https://gitea.example.test\n  reviewer: gt-bot\n",
        encoding="utf-8",
    )
    from_gitea = resolve_repo_config("org/shared", home=home, worktrees_home=wt_home, cwd=gt_anchor)
    assert from_gitea.protocol == "gitea"
    assert from_gitea.api_base == "https://gitea.example.test"
    assert from_gitea.reviewer == "gt-bot"

    # Explicit --protocol github from inside the Gitea checkout must use GitHub anchor policy,
    # NOT leak the Gitea checkout's api_base or reviewer.
    by_proto_from_gt = resolve_repo_config(
        "org/shared", protocol="github", home=home, worktrees_home=wt_home, cwd=gt_anchor,
    )
    assert by_proto_from_gt.protocol == "github"
    assert by_proto_from_gt.api_base == ""
    assert by_proto_from_gt.reviewer == "gh-bot"

    # Explicit --project targeting the matching repo disambiguates cleanly, while
    # -p gt-app targeting an unrelated foreign repo must NOT inherit gt-app's Gitea policy.
    by_proj = resolve_repo_config(
        "org/shared", project="gt-app", home=home, worktrees_home=wt_home, cwd=tmp_path,
    )
    assert by_proj.protocol == "gitea"
    assert by_proj.reviewer == "gt-bot"

    foreign_with_proj = resolve_repo_config(
        "foreign/other", project="gt-app", home=home, worktrees_home=wt_home, cwd=tmp_path,
    )
    assert foreign_with_proj.protocol == "github"
    assert foreign_with_proj.api_base == ""
    assert foreign_with_proj.reviewer == ""

    # Explicit --protocol also disambiguates cleanly from unrelated cwd.
    by_proto = resolve_repo_config(
        "org/shared", protocol="github", home=home, worktrees_home=wt_home, cwd=tmp_path,
    )
    assert by_proto.protocol == "github"
    assert by_proto.api_base == ""


def test_bound_fetch_routes_unmastered_forges_standalone_and_isolates_master_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import master_cli, protocol_drivers
    from agent_pull_requests.master_cli import wrap_daemon_bound_fetch
    from agent_pull_requests.master_federation import _TargetBinding

    def _wrong_provider_fetch(repo: str, number: int) -> PRSnapshot:
        return PRSnapshot(pr_state="closed", merged=True, head_sha="wrong", provider="gitea")

    bound = wrap_daemon_bound_fetch(_wrong_provider_fetch, state_root=tmp_path)
    with pytest.raises(ValueError, match="provider mismatch"):
        bound("octo/demo", 1, "github", "")

    daemon = WatchDaemon(
        fetch=_wrong_provider_fetch, bound_fetch=bound,
        poll_interval=60.0, idle_exit=60.0, persist=True, state_root=tmp_path,
    )
    try:
        # Gitea subscription without api_base is still rejected fail-closed at enrollment.
        gitea_missing_base = daemon.compute("ensure_subscription", {
            "scope": "pr", "repo": "org/unmastered", "number": 1,
            "protocol": "gitea", "api_base": "",
            "perspective": "author",
        })
        assert gitea_missing_base["ok"] is False
        assert "unsupported provider binding" in gitea_missing_base["error"]

        res = daemon.compute("cached_snapshot", {
            "repo": "octo/demo", "number": 1, "ensure_temp": True, "protocol": "github",
        })
        assert res["ok"] is False
        assert "provider mismatch" in res["error"]
        # Subscription must NOT have been retired by the mismatched Gitea snapshot.
        listed = daemon.compute("list_subscriptions", {"repo": "octo/demo"})
        assert len(listed["subscriptions"]) == 1
        assert listed["subscriptions"][0]["state"] == "active"
    finally:
        daemon.close()

    # Master serving Gitea forge A must serve forge A, while forge B routes to standalone driver
    # (never leaking forge A's master snapshot into forge B).
    class _FakeMaster:
        def resolve_target(self, repo: str) -> str | None:
            return "forge-a" if repo.casefold() == "org/app" else None

        def _binding(self, target: str) -> _TargetBinding:
            return _TargetBinding(
                protocol="agent-pull-requests.repository-cache/v1",
                namespace="ns", repository_key="k", target=target,
                repo="org/app", provider="gitea", endpoint="https://forge-a.example.test",
            )

        def fetch_pr(self, repo: str, number: int, *, expected_provider: str | None = None) -> tuple[PRSnapshot, dict[str, Any]]:
            return PRSnapshot(pr_state="open", head_sha="a1", provider="gitea"), {}

    standalone_calls: list[tuple[str, int, str, str]] = []

    def _fake_standalone(repo: str, number: int, protocol: str, api_base: str = "") -> PRSnapshot:
        standalone_calls.append((repo, number, protocol, api_base))
        return PRSnapshot(pr_state="open", head_sha="b2-standalone", provider=protocol)

    monkeypatch.setattr(master_cli, "resolve_client", lambda **_kw: _FakeMaster())
    monkeypatch.setattr(protocol_drivers, "standalone_bound_fetch", _fake_standalone)
    master_bound = wrap_daemon_bound_fetch(_wrong_provider_fetch, state_root=tmp_path)
    supports = getattr(master_bound, "supports_binding")
    assert supports("org/app", "gitea", "https://forge-a.example.test") is True
    assert supports("org/app", "gitea", "https://forge-b.example.test") is True
    assert supports("org/app", "gitea", "") is False
    assert master_bound("org/app", 1, "gitea", "https://forge-a.example.test").head_sha == "a1"
    assert master_bound("org/app", 1, "gitea", "https://forge-b.example.test").head_sha == "b2-standalone"
    assert standalone_calls == [("org/app", 1, "gitea", "https://forge-b.example.test")]
    with pytest.raises(ValueError, match="unsupported provider binding"):
        master_bound("org/app", 1, "gitea", "")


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

    # 1. Isolate synchronous cache hit check from background polling (long poll_interval)
    # and verify unsupported non-GitHub bindings refuse when no bound_fetch is wired.
    cache_dir = tmp_path / "cache-only"
    cache_daemon = WatchDaemon(
        fetch=_fetch, poll_interval=60.0, idle_exit=60.0, persist=True, state_root=cache_dir,
    )
    try:
        refused = cache_daemon.compute("ensure_subscription", {
            "scope": "pr", "repo": "org/gitea-app", "number": 1,
            "protocol": "gitea", "api_base": "https://gitea.example.test",
            "perspective": "author",
        })
        assert refused["ok"] is False
        assert "unsupported provider binding" in refused["error"]

        miss = cache_daemon.compute("cached_snapshot", {
            "repo": "octo/demo", "number": 7, "ensure_temp": True,
            "protocol": "github", "perspective": "author",
        })
        assert miss["ok"] is True and miss["enrolled"] is True
        assert miss["snapshot"]["head_sha"] == "aaa111"
        calls_after_miss = calls
        t_before_hit = time.time()
        hit = cache_daemon.compute("cached_snapshot", {
            "repo": "octo/demo", "number": 7, "protocol": "github", "ensure_temp": True,
        })
        assert hit["ok"] is True and hit["hit"] is True
        assert hit["snapshot"]["head_sha"] == "aaa111"
        assert calls == calls_after_miss
        # Cache hit refreshed the temp subscription's last_accessed_at.
        listed_temp = cache_daemon.compute("list_subscriptions", {"repo": "octo/demo", "scope": "temp"})
        assert listed_temp["subscriptions"][0]["last_accessed_at"] >= t_before_hit
    finally:
        cache_daemon.close()

    # 1b. Transient initial fetch failure on ensure_temp still schedules background retries,
    # and a legacy WatchKey (no protocol) coexists safely with a provider-bound Gitea subscription.
    retry_dir = tmp_path / "retry-and-coexist"
    flaky_attempts = 0
    gitea_polled = threading.Event()

    def _flaky_gh(repo: str, number: int) -> PRSnapshot:
        nonlocal flaky_attempts
        if repo == "flaky/repo" and number == 9:
            flaky_attempts += 1
            if flaky_attempts == 1:
                raise RuntimeError("transient provider outage")
            return PRSnapshot(pr_state="open", head_sha="recovered1", provider="github")
        # Legacy GitHub watcher returns MERGED for org/coexist#1.
        return PRSnapshot(pr_state="closed", merged=True, head_sha="gh-merged", provider="github")

    def _coexist_bound(repo: str, number: int, protocol: str, api_base: str) -> PRSnapshot:
        if protocol == "gitea":
            gitea_polled.set()
            return PRSnapshot(pr_state="open", head_sha="gitea-open", provider="gitea")
        return _flaky_gh(repo, number)

    retry_daemon = WatchDaemon(
        fetch=_flaky_gh, bound_fetch=_coexist_bound, poll_interval=0.05, idle_exit=0.2,
        persist=True, state_root=retry_dir,
    )
    try:
        failed_miss = retry_daemon.compute("cached_snapshot", {
            "repo": "flaky/repo", "number": 9, "ensure_temp": True, "protocol": "github",
        })
        assert failed_miss["ok"] is False and failed_miss["enrolled"] is True
        deadline = time.monotonic() + 3.0
        recovered: dict[str, Any] = {}
        while time.monotonic() < deadline:
            recovered = retry_daemon.compute("cached_snapshot", {
                "repo": "flaky/repo", "number": 9, "protocol": "github",
            })
            if recovered.get("hit"):
                break
            time.sleep(0.05)
        assert recovered.get("hit") is True
        assert recovered["snapshot"]["head_sha"] == "recovered1"

        # Enroll Gitea PR subscription + classic legacy GitHub watcher on same slug/number.
        gitea_enr = retry_daemon.compute("ensure_subscription", {
            "scope": "pr", "repo": "org/coexist", "number": 1,
            "protocol": "gitea", "api_base": "https://gitea.example.test",
            "perspective": "author",
        })
        assert gitea_enr["ok"] is True
        assert gitea_polled.wait(3.0)
        legacy_reg = retry_daemon.compute("register", {
            "repo": "org/coexist", "number": 1, "subscriber_id": "legacy-gh",
            "until": ["merged"], "notify": {"argv": ["true"]},
        })
        assert legacy_reg.get("registered") is True
        time.sleep(0.2)
        # Legacy GitHub MERGED snapshot must NOT retire the provider-bound Gitea subscription!
        still_active = retry_daemon.compute("list_subscriptions", {
            "repo": "org/coexist", "protocol": "gitea", "api_base": "https://gitea.example.test",
        })
        assert len(still_active["subscriptions"]) == 1
        assert still_active["subscriptions"][0]["state"] == "active"
    finally:
        retry_daemon.close()

    # 2. Fast-polling daemon retires Author PR subscription on MERGED and resumes via
    # governed reload_state() + resume_effects() across cutover.
    live_dir = tmp_path / "live"
    bound_seen: list[tuple[str, int, str, str]] = []

    def _bound_fetch(repo: str, number: int, protocol: str, api_base: str) -> PRSnapshot:
        bound_seen.append((repo, number, protocol, api_base))
        snap = _fetch(repo, number)
        return PRSnapshot(
            pr_state=snap.pr_state, merged=snap.merged, head_sha=snap.head_sha,
            review_decision=snap.review_decision, checks_state=snap.checks_state,
            provider=protocol,
        )

    daemon = WatchDaemon(
        fetch=_fetch, bound_fetch=_bound_fetch, poll_interval=0.05, idle_exit=0.1,
        persist=True, state_root=live_dir,
    )
    try:
        enrolled = daemon.compute("ensure_subscription", {
            "scope": "pr", "repo": "octo/demo", "number": 7,
            "protocol": "gitea", "api_base": "https://gitea.example.test",
            "perspective": "author",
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
        assert ("octo/demo", 7, "gitea", "https://gitea.example.test") in bound_seen

        # Persist a fresh active PR subscription for governed reload_state + resume_effects.
        merged_gate.clear()
        enrolled2 = daemon.compute("ensure_subscription", {
            "scope": "pr", "repo": "octo/demo", "number": 8,
            "protocol": "gitea", "api_base": "https://gitea.example.test",
            "perspective": "reviewer",
        })
        assert enrolled2["ok"] is True
    finally:
        daemon.close()

    resumed_seen = threading.Event()

    def _bound_resumed(repo: str, number: int, protocol: str, api_base: str) -> PRSnapshot:
        if (repo, number, protocol, api_base) == ("octo/demo", 8, "gitea", "https://gitea.example.test"):
            resumed_seen.set()
        return PRSnapshot(pr_state="open", head_sha="ccc333", provider=protocol)

    # Simulate governed WatchWriter cutover: constructed with active=False, activated via
    # reload_state() + resume_effects().
    daemon2 = WatchDaemon(
        fetch=_fetch, bound_fetch=_bound_resumed, poll_interval=0.05, idle_exit=0.1,
        persist=True, active=False, state_root=live_dir,
    )
    try:
        daemon2.reload_state(read_state=lambda: [])
        daemon2.resume_effects()
        assert resumed_seen.wait(3.0), "governed reload_state/resume_effects did not resume dynamic PR poller"
    finally:
        daemon2.close()


def test_cli_subscribe_and_subscriptions_commands_local_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setenv("AGENT_HOME", str(empty_home))
    monkeypatch.delenv("AGENT_WORKTREES_HOME", raising=False)
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(tmp_path / "apr-state"))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.chdir(tmp_path)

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
