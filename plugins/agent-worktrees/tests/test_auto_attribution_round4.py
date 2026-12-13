"""Regression coverage for strict codename encryption and ledger-bound operation retries."""

from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path

import pytest
from test_auto_attribution import _setup_agent_and_source_worktrees

from agent_worktrees import (
    auto_attribution,
    identity_marker,
    pr_author_close,
    pr_author_feedback,
    repos,
    tracking,
)
from agent_worktrees import config as cfg
from agent_worktrees.providers import gitea_feedback, github_feedback, github_observation
from agent_worktrees.providers.attribution_body import published_marker


def test_strict_encrypted_identity_rejects_untracked_and_unpublishable_codenames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _agent_dir, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)
    untracked_dir = tmp_path / "untracked-strict"
    untracked_dir.mkdir()

    key_file = tmp_path / "identity.key"
    key_file.write_text(base64.b64encode(b"\x22" * 32).decode("ascii"), encoding="utf-8")
    monkeypatch.setenv(identity_marker.KEY_ENV_VAR, str(key_file))
    monkeypatch.setenv("AGENT_WORKTREES_REQUIRE_ENCRYPTED_IDENTITY", "1")

    # 1. Untracked checkout is rejected before the missing-record early exit!
    with pytest.raises(ValueError, match="no managed worktree record"):
        auto_attribution.resolve_publication_marker("example/target-repo", cwd=untracked_dir)
    with pytest.raises(ValueError, match="no managed worktree record"):
        auto_attribution.prepare_gh_invocation(
            "gh",
            "example/target-repo",
            ["pr", "create", "--title", "T", "--body", "Body"],
            env=dict(os.environ),
            cwd=untracked_dir,
        )

    # Caller-supplied unencrypted codename marker cannot bypass strict encryption either.
    with pytest.raises(ValueError, match="no managed worktree record"):
        auto_attribution.stamp_body(
            "Body\n\n<!-- agent-worktrees:source codename=steady-relay-1a2b -->",
            "example/target-repo",
            cwd=untracked_dir,
        )

    # 2. Managed worktree with unpublishable codename (unauthorized custom codename) fails closed!
    yaml_copies = list(tmp_path.rglob("bright-sprocket-3c4d.yaml"))
    assert yaml_copies
    for y in yaml_copies:
        rec = tracking.load_record(y)
        rec.codename = "secret-internal"
        rec.codename_source = "custom"
        tracking.save_record(rec, y)
    unconfigured_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="target-repo",
        repos={
            "target-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "target-anchor"),
                worktree_root=str(source_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="github",
                    repository="example/target-repo",
                    source_attribution="codename",
                    source_attribution_configured=False,
                ),
            )
        },
    )
    orig_load_proj = cfg.load_project_config
    monkeypatch.setattr(cfg, "load_project_config", lambda _n=None: unconfigured_cfg)
    with pytest.raises(ValueError, match="codename"):
        auto_attribution.resolve_publication_marker(
            "example/target-repo", cwd=source_dir, config=unconfigured_cfg
        )
    monkeypatch.setattr(cfg, "load_project_config", orig_load_proj)
    for y in yaml_copies:
        rec = tracking.load_record(y)
        rec.codename = "bright-sprocket"
        rec.codename_source = "built-in"
        tracking.save_record(rec, y)

    # 3. Explicit anonymous opt-outs AND permitted raw internal attribution still succeed!
    anon_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="anon-repo",
        repos={
            "anon-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "anon"),
                worktree_root=str(tmp_path / "anon-wt"),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="github",
                    repository="example/anon-repo",
                    source_attribution=False,
                    source_attribution_configured=True,
                ),
            )
        },
    )
    assert (
        auto_attribution.stamp_body(
            "Anon body", "example/anon-repo", cwd=untracked_dir, config=anon_cfg
        )
        == "Anon body"
    )

    orig_reg = repos.read_registry
    monkeypatch.setattr(
        repos,
        "read_registry",
        lambda *a, **k: repos.ReposRegistry(
            repos={
                "target-repo": repos.RepoEntry(
                    name="target-repo",
                    remote="https://git.internal.invalid/internal/priv.git",
                    visibility="private",
                )
            }
        ),
    )
    raw_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="target-repo",
        repos={
            "target-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "priv"),
                worktree_root=str(source_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="gitea",
                    api_base="https://git.internal.invalid",
                    repository="internal/priv",
                    source_attribution=True,
                    source_attribution_configured=True,
                ),
            )
        },
    )
    raw_stamped = auto_attribution.stamp_body(
        "Raw internal",
        "internal/priv",
        target_host="git.internal.invalid",
        cwd=source_dir,
        config=raw_cfg,
        visibility="internal",
    )
    assert "worktree=bright-sprocket-3c4d" in raw_stamped
    monkeypatch.setattr(repos, "read_registry", orig_reg)

    # Valid managed worktree with shared key emits `enc=` under strict encryption!
    enc_stamped = auto_attribution.stamp_body(
        "Public body", "example/target-repo", cwd=source_dir
    )
    marker = published_marker(enc_stamped)
    assert marker is not None and "enc=" in marker


def test_operation_retries_preserve_ledger_bound_payload_across_upgrade_and_killswitch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _agent_dir, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)
    monkeypatch.chdir(source_dir)
    durable = tmp_path / "durable-home"
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    key_file = tmp_path / "identity.key"
    key_file.write_text(base64.b64encode(b"\x33" * 32).decode("ascii"), encoding="utf-8")
    monkeypatch.setenv(identity_marker.KEY_ENV_VAR, str(key_file))

    state_dir = tmp_path / "remediation-state"
    head_sha = "a" * 40

    # --- GitHub harness (uncertain first POST -> read-only reconciliation on retry) ---
    gh_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="target-repo",
        repos={
            "target-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "target-anchor"),
                worktree_root=str(source_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="github",
                    repository="example/target-repo",
                    source_attribution="codename",
                    source_attribution_configured=True,
                ),
            )
        },
    )
    stored_comments: dict[int, str] = {}
    next_id = [500]
    fail_readback = [True]

    def gh_runner(
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        input_text: str | None = None,
        **_kw: object,
    ) -> subprocess.CompletedProcess[str]:
        if "graphql" in args:
            return subprocess.CompletedProcess(
                args, 0, json.dumps({"data": {"viewer": {"login": "octocat"}}}), ""
            )
        path = args[-1]
        method = args[args.index("-X") + 1] if "-X" in args else "GET"
        if method == "GET" and path == "repos/example/target-repo/pulls/7":
            body = json.dumps(
                {
                    "number": 7,
                    "state": "open",
                    "merged": False,
                    "base": {"repo": {"id": 99, "full_name": "example/target-repo"}},
                    "head": {
                        "sha": head_sha,
                        "ref": "pr/branch",
                        "repo": {"full_name": "example/target-repo"},
                    },
                }
            )
            return subprocess.CompletedProcess(args, 0, f"HTTP/2.0 200 OK\r\n\r\n{body}", "")
        if method == "POST" and path == "repos/example/target-repo/issues/7/comments":
            assert input_text is not None
            cid = next_id[0]
            next_id[0] += 1
            stored_comments[cid] = json.loads(input_text)["body"]
            resp = json.dumps(
                {
                    "id": cid,
                    "node_id": f"IC_{cid}",
                    "html_url": f"https://github.com/example/target-repo/issues/7#issuecomment-{cid}",
                    "user": {"login": "octocat"},
                    "created_at": "2026-12-13T00:00:00Z",
                }
            )
            return subprocess.CompletedProcess(args, 0, f"HTTP/2.0 201 Created\r\n\r\n{resp}", "")
        if method == "GET" and "/issues/comments/" in path:
            if fail_readback[0]:
                return subprocess.CompletedProcess(
                    args, 0, "HTTP/2.0 502 Bad Gateway\r\n\r\n{}", ""
                )
            cid = int(path.rsplit("/", 1)[-1])
            resp = json.dumps(
                {
                    "id": cid,
                    "node_id": f"IC_{cid}",
                    "html_url": f"https://github.com/example/target-repo/issues/7#issuecomment-{cid}",
                    "issue_url": "https://api.github.com/repos/example/target-repo/issues/7",
                    "body": stored_comments[cid],
                    "user": {"login": "octocat"},
                    "created_at": "2026-12-13T00:00:00Z",
                }
            )
            return subprocess.CompletedProcess(args, 0, f"HTTP/2.0 200 OK\r\n\r\n{resp}", "")
        raise AssertionError(f"Unexpected gh call: {args}")

    from agent_worktrees import providers

    monkeypatch.setattr(providers, "account_token_for_slug", lambda *a, **k: "ghtok")
    monkeypatch.setattr(
        github_observation,
        "observe_branch",
        lambda *_a, **_k: {"head_sha": head_sha},
    )
    orig_gh_post = github_feedback.post_comment
    monkeypatch.setattr(
        github_feedback,
        "post_comment",
        lambda *a, **kw: orig_gh_post(*a, runner=gh_runner, **kw),
    )

    # 1. Pre-upgrade legacy operation: submitted directly to `pr_author_feedback.post_comment`
    #    with unstamped body (no `operation-attribution` cache!), readback fails (`502`) leaving
    #    uncertain `post_receipt`. Retrying post-upgrade through `stamp_body_for_operation`
    #    preserves the legacy unstamped body and reconciles cleanly!
    fail_readback[0] = True
    legacy_first = pr_author_feedback.post_comment(
        gh_cfg,
        "example/target-repo",
        7,
        expected_head=head_sha,
        operation_id="op-legacy-upgrade",
        body="Legacy comment text",
        state_dir=state_dir,
    )
    assert legacy_first["ok"] is False

    fail_readback[0] = False
    retry_legacy_body = auto_attribution.stamp_body_for_operation(
        "Legacy comment text",
        "example/target-repo",
        kind="comment",
        operation_id="op-legacy-upgrade",
        pr_number=7,
        head_sha=head_sha,
        config=gh_cfg,
        state_dir=state_dir,
    )
    assert retry_legacy_body == "Legacy comment text"
    legacy_reconciled = pr_author_feedback.post_comment(
        gh_cfg,
        "example/target-repo",
        7,
        expected_head=head_sha,
        operation_id="op-legacy-upgrade",
        body=retry_legacy_body,
        state_dir=state_dir,
    )
    assert legacy_reconciled["ok"] is True and legacy_reconciled["reconciled"] is True

    # 2. KillSwitch OFF -> ON toggle (with random `enc=` nonce!):
    #    Attempt 1 stamps with `enc=`, consumes in Ledger, fails readback; then KillSwitch trips;
    #    Attempt 2 preserves the exact `enc=`-stamped body and reconciles!
    fail_readback[0] = True
    ks_body_1 = auto_attribution.stamp_body_for_operation(
        "Killswitch toggle text",
        "example/target-repo",
        kind="comment",
        operation_id="op-ks-off-to-on",
        pr_number=7,
        head_sha=head_sha,
        config=gh_cfg,
        state_dir=state_dir,
    )
    assert "enc=" in ks_body_1
    ks_first = pr_author_feedback.post_comment(
        gh_cfg,
        "example/target-repo",
        7,
        expected_head=head_sha,
        operation_id="op-ks-off-to-on",
        body=ks_body_1,
        state_dir=state_dir,
    )
    assert ks_first["ok"] is False

    monkeypatch.setenv("CE_KILLSWITCH", auto_attribution.AUTO_ATTRIBUTION_GUID)
    fail_readback[0] = False
    ks_body_2 = auto_attribution.stamp_body_for_operation(
        "Killswitch toggle text",
        "example/target-repo",
        kind="comment",
        operation_id="op-ks-off-to-on",
        pr_number=7,
        head_sha=head_sha,
        config=gh_cfg,
        state_dir=state_dir,
    )
    assert ks_body_2 == ks_body_1
    ks_reconciled = pr_author_feedback.post_comment(
        gh_cfg,
        "example/target-repo",
        7,
        expected_head=head_sha,
        operation_id="op-ks-off-to-on",
        body=ks_body_2,
        state_dir=state_dir,
    )
    assert ks_reconciled["ok"] is True and ks_reconciled["reconciled"] is True

    # Genuine body mismatch under the same `operation_id` still returns `operation-conflict`!
    mismatch_body = auto_attribution.stamp_body_for_operation(
        "Completely different author text",
        "example/target-repo",
        kind="comment",
        operation_id="op-ks-off-to-on",
        pr_number=7,
        head_sha=head_sha,
        config=gh_cfg,
        state_dir=state_dir,
    )
    conflict_res = pr_author_feedback.post_comment(
        gh_cfg,
        "example/target-repo",
        7,
        expected_head=head_sha,
        operation_id="op-ks-off-to-on",
        body=mismatch_body,
        state_dir=state_dir,
    )
    assert conflict_res["reason"] == "operation-conflict"

    # 3. Gitea KillSwitch ON -> OFF toggle on `submit_review` AND `close_pull_request`!
    gt_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="target-repo",
        repos={
            "target-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "target-anchor"),
                worktree_root=str(source_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="gitea",
                    api_base="https://git.internal.invalid",
                    repository="example/target-repo",
                    source_attribution="codename",
                    source_attribution_configured=True,
                ),
            )
        },
    )
    gt_reviews: dict[int, str] = {}
    gt_fail_rb = [True]

    def gt_curl(
        method: str, url: str, _tok: str, *, payload: dict[str, object] | None = None
    ) -> tuple[int, str]:
        if method == "GET" and url.endswith("/user"):
            return 200, json.dumps({"login": "dev-user"})
        if method == "GET" and url.endswith("/repos/example/target-repo/pulls/9"):
            return 200, json.dumps(
                {
                    "number": 9,
                    "state": "open",
                    "merged": False,
                    "base": {"repo": {"id": 44, "full_name": "example/target-repo"}},
                    "head": {"sha": head_sha},
                }
            )
        if method == "POST" and url.endswith("/repos/example/target-repo/pulls/9/reviews"):
            assert payload is not None
            gt_reviews[701] = str(payload.get("body") or "")
            return 200, json.dumps(
                {
                    "id": 701,
                    "html_url": "https://git.internal.invalid/r/701",
                    "user": {"login": "dev-user"},
                    "commit_id": head_sha,
                    "state": "COMMENT",
                    "submitted_at": "2026-12-13T00:00:00Z",
                }
            )
        if method == "GET" and url.endswith("/repos/example/target-repo/pulls/9/reviews/701"):
            if gt_fail_rb[0]:
                return 502, "{}"
            return 200, json.dumps(
                {
                    "id": 701,
                    "html_url": "https://git.internal.invalid/r/701",
                    "user": {"login": "dev-user"},
                    "commit_id": head_sha,
                    "state": "COMMENT",
                    "body": gt_reviews[701],
                    "submitted_at": "2026-12-13T00:00:00Z",
                }
            )
        raise AssertionError(f"Unexpected Gitea call: {method} {url}")

    orig_gt_rev = gitea_feedback.submit_review
    monkeypatch.setattr(
        gitea_feedback,
        "submit_review",
        lambda *a, **kw: orig_gt_rev(*a, curl_runner=gt_curl, **kw),
    )

    # Attempt 1 with KillSwitch ON (attribution disabled):
    gt_body_1 = auto_attribution.stamp_body_for_operation(
        "Gitea review note",
        "example/target-repo",
        kind="review",
        operation_id="op-gt-on-to-off",
        pr_number=9,
        head_sha=head_sha,
        event="commented",
        config=gt_cfg,
        state_dir=state_dir,
    )
    assert gt_body_1 == "Gitea review note"
    gt_first = pr_author_feedback.submit_review(
        gt_cfg,
        "example/target-repo",
        9,
        expected_head=head_sha,
        operation_id="op-gt-on-to-off",
        event="commented",
        body=gt_body_1,
        state_dir=state_dir,
    )
    assert gt_first["ok"] is False

    # Clear KillSwitch (attribution enabled again) and retry:
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    gt_fail_rb[0] = False
    gt_body_2 = auto_attribution.stamp_body_for_operation(
        "Gitea review note",
        "example/target-repo",
        kind="review",
        operation_id="op-gt-on-to-off",
        pr_number=9,
        head_sha=head_sha,
        event="COMMENTED",
        config=gt_cfg,
        state_dir=state_dir,
    )
    assert gt_body_2 == "Gitea review note"
    gt_reconciled = pr_author_feedback.submit_review(
        gt_cfg,
        "example/target-repo",
        9,
        expected_head=head_sha,
        operation_id="op-gt-on-to-off",
        event="COMMENTED",
        body=gt_body_2,
        state_dir=state_dir,
    )
    assert gt_reconciled["ok"] is True and gt_reconciled["reconciled"] is True
    _ = pr_author_close


def test_round11_live_pr_branch_enterprise_hosts_delimiter_boolean_and_cache_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)
    key_file = tmp_path / "identity.key"
    key_file.write_text(base64.b64encode(b"\x44" * 32).decode("ascii"), encoding="utf-8")

    # 1. Non-terminal PR association wins over earlier closed PR on the same branch!
    yaml_copies = list(tmp_path.rglob("bright-sprocket-3c4d.yaml"))
    for y in yaml_copies:
        rec = tracking.load_record(y)
        rec.prs = [
            tracking.PRRecord(
                number=10,
                repo="example/target-repo",
                branch="pr/reused-branch",
                state="closed",
                closed_at="2026-12-12T00:00:00Z",
                provider="github",
                attribution_mode="codename",
                attribution_explicit=True,
            ),
            tracking.PRRecord(
                number=11,
                repo="example/target-repo",
                branch="pr/reused-branch",
                state="open",
                provider="github",
                attribution_mode="false",
                attribution_explicit=True,
            ),
        ]
        tracking.save_record(rec, y)

    br_args, br_clean = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["pr", "comment", "pr/reused-branch", "--body", "Comment on live opted-out PR"],
        env={},
        cwd=source_dir,
    )
    try:
        br_txt = Path(br_args[br_args.index("--body-file") + 1]).read_text("utf-8")
        assert br_txt == "Comment on live opted-out PR"
    finally:
        for p in br_clean:
            p.unlink(missing_ok=True)

    # 2. `-i=false` on `gh api` is preserved verbatim without enabling response headers!
    ro_args, ro_clean = auto_attribution.prepare_gh_invocation(
        "gh", "example/target-repo", ["api", "user", "-i=false"], env={}, cwd=agent_dir
    )
    assert ro_args == ["api", "user", "-i=false"] and ro_clean == []

    # 3. Value-aware delimiter scan: `--title --` keeps `--` attached to `--title`!
    delim_args, delim_clean = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["issue", "create", "--title", "--", "--body", "Issue body"],
        env={},
        cwd=agent_dir,
    )
    try:
        t_idx = delim_args.index("--title")
        assert delim_args[t_idx + 1] == "--"
    finally:
        for p in delim_clean:
            p.unlink(missing_ok=True)

    # 4. Enterprise-only `hosts.yml` (with `GH_HOST` unset) uses that enterprise host for
    #    both `gh api` pre-reads and forwarded `--hostname`!
    gh_cfg_dir = tmp_path / "gh-enterprise-cfg"
    gh_cfg_dir.mkdir()
    (gh_cfg_dir / "hosts.yml").write_text(
        "ghe.corp.example.com:\n    oauth_token: gho_fake\n    user: dev-user\n",
        encoding="utf-8",
    )
    seen_gh_cmds: list[list[str]] = []

    def ghe_read_runner(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        seen_gh_cmds.append(list(cmd))
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"body": "Existing GHE body"}), ""
        )

    ghe_args, ghe_clean = auto_attribution.prepare_gh_invocation(
        "gh",
        "corp/service",
        ["api", "-X", "PATCH", "repos/corp/service/issues/5", "-f", "body=Updated GHE"],
        env={"GH_CONFIG_DIR": str(gh_cfg_dir)},
        cwd=agent_dir,
        runner=ghe_read_runner,
    )
    try:
        assert seen_gh_cmds and "--hostname" in seen_gh_cmds[0]
        assert seen_gh_cmds[0][seen_gh_cmds[0].index("--hostname") + 1] == "ghe.corp.example.com"
        assert ghe_args[ghe_args.index("--hostname") + 1] == "ghe.corp.example.com"
    finally:
        for p in ghe_clean:
            p.unlink(missing_ok=True)

    # 5. Non-GitHub `upstream` remote (`gitlab.com`) is skipped in favor of GitHub `origin`
    #    when `GH_HOST` is unset!
    git_dir = tmp_path / "mixed-remotes"
    git_dir.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(git_dir)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(git_dir), "remote", "add", "upstream", "https://gitlab.com/ext/mirror.git"],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(git_dir),
            "remote",
            "add",
            "origin",
            "https://github.com/example/target-repo.git",
        ],
        check=True,
    )
    mix_args, mix_clean = auto_attribution.prepare_gh_invocation(
        "gh",
        "fallback/unused",
        ["issue", "create", "--title", "Bug", "--body", "Details"],
        env={"GH_CONFIG_DIR": str(tmp_path / "empty-gh-cfg")},
        cwd=git_dir,
    )
    try:
        assert mix_args[mix_args.index("--repo") + 1] == "github.com/example/target-repo"
    finally:
        for p in mix_clean:
            p.unlink(missing_ok=True)

    # 6. Unconsumed cached codename-only payload is revalidated when strict encryption is
    #    enabled before retry, refusing dispatch unless re-keyed with a new operation_id!
    monkeypatch.chdir(source_dir)
    durable = tmp_path / "durable-r11"
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.delenv("AGENT_WORKTREES_REQUIRE_ENCRYPTED_IDENTITY", raising=False)
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    monkeypatch.setenv("OneDrive", str(tmp_path / "no-onedrive"))

    unconsumed_1 = auto_attribution.stamp_body_for_operation(
        "Pre-strict comment",
        "example/target-repo",
        kind="comment",
        operation_id="op-unconsumed-strict",
        pr_number=99,
        head_sha="b" * 40,
    )
    assert "codename=" in unconsumed_1 and "enc=" not in unconsumed_1

    monkeypatch.setenv(identity_marker.KEY_ENV_VAR, str(key_file))
    monkeypatch.setenv("AGENT_WORKTREES_REQUIRE_ENCRYPTED_IDENTITY", "1")
    with pytest.raises(ValueError, match="no longer satisfies current attribution policy"):
        auto_attribution.stamp_body_for_operation(
            "Pre-strict comment",
            "example/target-repo",
            kind="comment",
            operation_id="op-unconsumed-strict",
            pr_number=99,
            head_sha="b" * 40,
        )

    # 7. Cache retention failure refuses before dispatch instead of returning unpersisted `enc=`!
    from agent_worktrees import operation_attribution

    monkeypatch.setattr(
        operation_attribution,
        "_atomic_retain_operation_cache",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(ValueError, match="Failed to persist operation attribution payload"):
        auto_attribution.stamp_body_for_operation(
            "Must not dispatch unpersisted nonce",
            "example/target-repo",
            kind="comment",
            operation_id="op-disk-full",
            pr_number=99,
            head_sha="b" * 40,
        )


def test_native_operation_scope_matches_github_provider_authority_not_hosts_yml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enterprise-only `hosts.yml` without `pr.api_base` or `GH_HOST` targets `github.com`."""
    _agent_dir, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)
    monkeypatch.chdir(source_dir)
    durable = tmp_path / "durable-hosts-authority"
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    gh_cfg_dir = tmp_path / "gh-ent-only"
    gh_cfg_dir.mkdir()
    (gh_cfg_dir / "hosts.yml").write_text(
        "ghe.corp.example.com:\n    oauth_token: gho_fake\n    user: dev-user\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GH_CONFIG_DIR", str(gh_cfg_dir))
    monkeypatch.delenv("GH_HOST", raising=False)

    # Record a frozen private-enterprise PR (`source_attribution="true"`) on `ghe.corp.example.com`
    # sharing the same slug (`example/target-repo`) and PR number (`42`).
    for y in tmp_path.rglob("bright-sprocket-3c4d.yaml"):
        rec = tracking.load_record(y)
        rec.prs = [
            tracking.PRRecord(
                number=42,
                repo="example/target-repo",
                branch="pr/ent-42",
                state="open",
                url="https://ghe.corp.example.com/example/target-repo/pull/42",
                provider="github",
                attribution_mode="true",
                attribution_explicit=True,
            )
        ]
        tracking.save_record(rec, y)

    native_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="target-repo",
        repos={
            "target-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "target-anchor"),
                worktree_root=str(source_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="github",
                    api_base="",
                    repository="example/target-repo",
                    source_attribution=True,
                    source_attribution_configured=True,
                ),
            )
        },
    )
    from agent_worktrees import operation_attribution

    prov_name, host = operation_attribution.resolve_operation_endpoint_scope(
        "example/target-repo", native_cfg
    )
    assert (prov_name, host) == ("github", "github.com")

    stamped = auto_attribution.stamp_body_for_operation(
        "Comment posted via GitHubProvider",
        "example/target-repo",
        kind="comment",
        operation_id="op-ent-hosts-mismatch",
        pr_number=42,
        head_sha="c" * 40,
        config=native_cfg,
    )
    assert "worktree=" not in stamped
    assert "machine=" not in stamped
    assert "session=" not in stamped
    assert "codename=" in stamped


def test_false_boolean_flags_do_not_bypass_sanitization_and_reused_foreign_opt_out_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--web=false`/`-w=false` still sanitize; reused foreign `--no-attribution` stays clean."""
    agent_dir, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)
    raw_leak = (
        "Comment text\n\n"
        "<!-- agent-worktrees:source worktree=secret-wt machine=secret-box session=s1 -->"
    )
    for flag_seq in (
        ["--web=false"],
        ["-w=false"],
        ["--editor=false"],
        ["--help=false"],
        ["-dw=false"],
        ["-w", "--web=false"],
    ):
        prep_args, prep_clean = auto_attribution.prepare_gh_invocation(
            "gh",
            "public-org/public-repo",
            ["pr", "comment", "42", "--body", raw_leak, *flag_seq],
            env={},
            cwd=source_dir,
        )
        try:
            assert "--body-file" in prep_args, f"Expected sanitization for {flag_seq}"
            sanitized_txt = Path(prep_args[prep_args.index("--body-file") + 1]).read_text("utf-8")
            assert "worktree=" not in sanitized_txt
            assert "machine=" not in sanitized_txt
        finally:
            for p in prep_clean:
                p.unlink(missing_ok=True)

    # Conversely, `--web=false -w` (effective web=True) still bypasses interactive web open:
    byp_args, byp_clean = auto_attribution.prepare_gh_invocation(
        "gh",
        "public-org/public-repo",
        ["pr", "comment", "42", "--body", "Plain", "--web=false", "-w"],
        env={},
        cwd=source_dir,
    )
    assert "--body-file" not in byp_args and byp_clean == []

    # Reused anonymous foreign PR with `create-pr --no-attribution --body ...` updates title/body
    # WITHOUT adding a source marker!
    monkeypatch.chdir(agent_dir)
    foreign_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="agent-repo",
        repos={
            "agent-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "agent-anchor"),
                worktree_root=str(agent_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="github",
                    repository="example/agent-repo",
                ),
            ),
            "foreign-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "foreign-anchor"),
                worktree_root=str(tmp_path / "foreign-wts"),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="github",
                    repository="public-org/foreign-repo",
                    source_attribution="codename",
                    source_attribution_configured=True,
                ),
            ),
        },
    )
    remote_state = {"title": "Initial title", "body": "Anonymous foreign body"}

    def gh_meta_runner(
        cmd: list[str], *, input_text: str | None = None, **_kw: object
    ) -> subprocess.CompletedProcess[str]:
        method = cmd[cmd.index("-X") + 1] if "-X" in cmd else "GET"
        if method == "GET":
            payload = {
                "number": 88,
                "state": "open",
                "merged": False,
                "draft": False,
                "title": remote_state["title"],
                "body": remote_state["body"],
                "base": {"repo": {"full_name": "public-org/foreign-repo"}},
            }
            return subprocess.CompletedProcess(
                cmd, 0, f"HTTP/2.0 200 OK\r\n\r\n{json.dumps(payload)}", ""
            )
        assert method == "PATCH" and input_text is not None
        patch_data = json.loads(input_text)
        remote_state.update(patch_data)
        payload = {
            "number": 88,
            "state": "open",
            "merged": False,
            "draft": False,
            "title": remote_state["title"],
            "body": remote_state["body"],
            "base": {"repo": {"full_name": "public-org/foreign-repo"}},
        }
        return subprocess.CompletedProcess(
            cmd, 0, f"HTTP/2.0 200 OK\r\n\r\n{json.dumps(payload)}", ""
        )

    from types import SimpleNamespace

    from agent_worktrees import providers as prov_mod

    monkeypatch.setattr(prov_mod, "account_token_for_slug", lambda *_a, **_k: "tok")
    monkeypatch.setattr(prov_mod, "run_cli", gh_meta_runner)

    reused_res: dict[str, object] = {
        "reused": True,
        "number": 88,
        "repo": "public-org/foreign-repo",
    }
    fake_cli_args = SimpleNamespace(dry_run=False, no_open=False, no_attribution=True, json=True)
    auto_attribution.sync_reused_pr_metadata(
        foreign_cfg,
        reused_res,
        args=fake_cli_args,
        repo="public-org/foreign-repo",
        title="Updated title",
        body="Updated anonymous body",
    )
    assert remote_state["title"] == "Updated title"
    assert remote_state["body"] == "Updated anonymous body"
    assert "agent-worktrees:source" not in remote_state["body"]

    # Named source project whose config fails to load must NOT borrow controlling project's
    # codename opt-in to publish a custom source codename!
    for y in tmp_path.rglob("bright-sprocket-3c4d.yaml"):
        rec = tracking.load_record(y)
        rec.codename = "private-custom-alias"
        rec.codename_source = "custom"
        tracking.save_record(rec, y)
    monkeypatch.setattr(
        cfg,
        "load_project_config",
        lambda name: (_ for _ in ()).throw(RuntimeError(f"broken config for {name}")),
    )
    controlling_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="agent-repo",
        repos={
            "agent-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "agent-anchor"),
                worktree_root=str(agent_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="github",
                    repository="example/agent-repo",
                    source_attribution="codename",
                    source_attribution_configured=True,
                ),
            )
        },
    )
    stamped_cross = auto_attribution.stamp_body(
        "Cross-project note",
        "public-org/unconfigured-target",
        cwd=source_dir,
        config=controlling_cfg,
    )
    assert "private-custom-alias" not in stamped_cross

    # Creating a new PR from a reused branch whose only prior PR is `closed` must NOT
    # inherit the closed PR's frozen attribution policy over current `source_attribution: false`!
    for y in tmp_path.rglob("bright-sprocket-3c4d.yaml"):
        rec = tracking.load_record(y)
        rec.codename = "bright-sprocket-3c4d"
        rec.codename_source = "built-in"
        rec.prs = [
            tracking.PRRecord(
                number=12,
                repo="example/target-repo",
                branch="pr/closed-reused",
                state="closed",
                closed_at="2026-12-12T00:00:00Z",
                provider="github",
                attribution_mode="codename",
                attribution_explicit=True,
            )
        ]
        tracking.save_record(rec, y)
    opted_out_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="target-repo",
        repos={
            "target-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "target-anchor"),
                worktree_root=str(source_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="github",
                    repository="example/target-repo",
                    source_attribution=False,
                    source_attribution_configured=True,
                ),
            )
        },
    )
    monkeypatch.setattr(cfg, "load_project_config", lambda _name: opted_out_cfg)
    new_pr_stamped = auto_attribution.stamp_body(
        "New PR on reused branch",
        "example/target-repo",
        head_branch="pr/closed-reused",
        cwd=source_dir,
        config=opted_out_cfg,
    )
    assert new_pr_stamped == "New PR on reused branch"
    assert "agent-worktrees:source" not in new_pr_stamped




