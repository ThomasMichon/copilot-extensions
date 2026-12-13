"""Regression coverage for source-attribution Round 9 edge cases."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from test_auto_attribution import _setup_agent_and_source_worktrees

from agent_worktrees import auto_attribution, pr_metadata, providers, repos, tracking
from agent_worktrees import config as cfg
from agent_worktrees.providers.attribution_body import published_marker


def test_round9_raw_parent_optout_unterminated_comment_typed_null_upstream_and_gitea(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)
    untracked_dir = tmp_path / "untracked-r9"
    untracked_dir.mkdir()

    # 1. Raw-mode destination honors controlling parent's `pr.source_attribution: false`!
    orig_load_proj = cfg.load_project_config

    def load_proj_parent_optout(name: str) -> cfg.Config:
        loaded = orig_load_proj(name)
        if name == "control-repo":
            return cfg.Config(
                srcroot=loaded.srcroot,
                machine=loaded.machine,
                platform=loaded.platform,
                repo_name="control-repo",
                repos={
                    "control-repo": cfg.RepoConfig(
                        anchor=loaded.default_repo.anchor,
                        worktree_root=loaded.default_repo.worktree_root,
                        pr=cfg.PRConfig(
                            enabled=True,
                            provider="gitea",
                            api_base="https://git.internal.invalid",
                            repository="internal/control-repo",
                            source_attribution=False,
                            source_attribution_configured=True,
                        ),
                    )
                },
            )
        return loaded

    monkeypatch.setattr(cfg, "load_project_config", load_proj_parent_optout)
    raw_child_cfg = cfg.Config(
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
                    source_attribution=True,
                    source_attribution_configured=True,
                ),
            )
        },
    )
    raw_m = auto_attribution.resolve_publication_marker(
        "example/target-repo",
        target_host="git.internal.invalid",
        cwd=source_dir,
        config=raw_child_cfg,
        visibility="internal",
    )
    assert "worktree=bright-sprocket-3c4d" in raw_m
    assert "agent_worktree=" not in raw_m
    monkeypatch.setattr(cfg, "load_project_config", orig_load_proj)

    # 2. Unterminated `<!-- agent-worktrees:source ...` raises during sanitization while
    #    preserving inline-code examples!
    for unterm in (
        "Body\n\n<!-- agent-worktrees:source worktree=priv-wt machine=priv-host",
        "Inline <!-- agent-worktrees:source worktree=priv-wt machine=priv-host",
    ):
        with pytest.raises(ValueError, match="unterminated"):
            auto_attribution.sanitize_unattributed_body(
                unterm, "other/public-repo", cwd=untracked_dir
            )
        with pytest.raises(ValueError, match="unterminated"):
            auto_attribution.stamp_body(unterm, "other/public-repo", cwd=untracked_dir)

    code_example = "Docs: `<!-- agent-worktrees:source worktree=example` is literal."
    assert (
        auto_attribution.sanitize_unattributed_body(
            code_example, "other/public-repo", cwd=untracked_dir
        )
        == code_example
    )

    # 3. Historical PR with frozen `--no-attribution` (`attribution_mode='false'`) does NOT
    #    suppress attribution on new issues or other PRs!
    src_yaml = tmp_path / "tracking" / "target-repo" / "bright-sprocket-3c4d.yaml"
    rec = tracking.load_record(src_yaml)
    rec.prs.append(
        tracking.PRRecord(
            number=999,
            state="closed",
            branch="pr/old-opted-out",
            url="https://github.com/example/target-repo/pull/999",
            provider="github",
            repo="example/target-repo",
            attribution_mode="false",
            attribution_explicit=True,
        )
    )
    tracking.save_record(rec, src_yaml)
    assert (
        auto_attribution.resolve_publication_marker(
            "example/target-repo", pr_number=999, cwd=source_dir
        )
        == ""
    )
    fresh_m = auto_attribution.resolve_publication_marker("example/target-repo", cwd=source_dir)
    assert "codename=bright-sprocket-3c4d" in fresh_m

    # 4. `gh api --field body=null` treats typed null as empty description, unlike `--raw-field`!
    orig_marker = "<!-- agent-worktrees:source codename=steady-relay-1a2b -->"

    def issue_get_runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"body": f"Old text\n\n{orig_marker}\n"}), ""
        )

    typed_null, c_tn = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["api", "-X", "PATCH", "repos/example/target-repo/issues/42", "--field", "body=null"],
        env={},
        cwd=agent_dir,
        runner=issue_get_runner,
    )
    try:
        tn_body = Path(
            typed_null[typed_null.index("-F") + 1].removeprefix("body=@")
        ).read_text("utf-8")
        assert tn_body == f"{orig_marker}\n"
    finally:
        for p in c_tn:
            p.unlink(missing_ok=True)

    raw_null, c_rn = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["api", "-X", "PATCH", "repos/example/target-repo/issues/42", "--raw-field", "body=null"],
        env={},
        cwd=agent_dir,
        runner=issue_get_runner,
    )
    try:
        rn_body = Path(
            raw_null[raw_null.index("-F") + 1].removeprefix("body=@")
        ).read_text("utf-8")
        assert rn_body.startswith("null\n\n") and published_marker(rn_body) == orig_marker
    finally:
        for p in c_rn:
            p.unlink(missing_ok=True)

    # 5. `--repo example/target-repo --fill` resolves base from `upstream`, not stale `origin`!
    subprocess.run(["git", "init", "-b", "main", str(source_dir)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(source_dir), "config", "user.email", "d@e.com"], check=True)
    subprocess.run(["git", "-C", str(source_dir), "config", "user.name", "D"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(source_dir),
            "remote",
            "add",
            "origin",
            "https://github.com/forker/target-repo.git",
        ],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(source_dir),
            "remote",
            "add",
            "upstream",
            "https://github.com/example/target-repo.git",
        ],
        check=True,
    )
    (source_dir / "f.txt").write_text("stale\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(source_dir), "add", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(source_dir), "commit", "-m", "Initial"], check=True)
    subprocess.run(
        ["git", "-C", str(source_dir), "update-ref", "refs/remotes/origin/main", "HEAD"],
        check=True,
    )
    (source_dir / "f.txt").write_text("upstream-tip\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(source_dir), "commit", "-am", "Already upstream commit"], check=True
    )
    subprocess.run(
        ["git", "-C", str(source_dir), "update-ref", "refs/remotes/upstream/main", "HEAD"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(source_dir), "checkout", "-b", "feat-fork"],
        check=True,
        capture_output=True,
    )
    (source_dir / "f.txt").write_text("new-fork-work\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(source_dir), "commit", "-am", "Fork contribution"], check=True
    )
    (source_dir / "f.txt").write_text("new-fork-work-2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(source_dir), "commit", "-am", "Fork polish"], check=True)

    up_args, c_up = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "pr",
            "create",
            "--repo",
            "example/target-repo",
            "--base",
            "main",
            "--fill",
            "--title",
            "Fork PR",
        ],
        env={},
        cwd=source_dir,
    )
    try:
        up_body = Path(up_args[up_args.index("--body-file") + 1]).read_text("utf-8")
        assert "Already upstream commit" not in up_body
        assert "- Fork contribution\n- Fork polish" in up_body
    finally:
        for p in c_up:
            p.unlink(missing_ok=True)

    # 6. Gitea `update_metadata` normalizes `authority_endpoint()` URL to bare hostname and
    #    recovers the tracked Gitea PR's frozen policy!
    monkeypatch.setattr(
        repos,
        "read_registry",
        lambda *a, **k: repos.ReposRegistry(
            repos={
                "target-repo": repos.RepoEntry(
                    name="target-repo",
                    remote="https://git.internal.invalid/example/target-repo.git",
                    visibility="private",
                )
            }
        ),
    )
    rec = tracking.load_record(src_yaml)
    rec.prs.append(
        tracking.PRRecord(
            number=77,
            state="open",
            branch="pr/gitea-77",
            url="https://git.internal.invalid/example/target-repo/pulls/77",
            provider="gitea",
            repo="example/target-repo",
            attribution_mode="true",
            attribution_explicit=True,
        )
    )
    tracking.save_record(rec, src_yaml)
    gitea_state: dict[str, object] = {
        "number": 77,
        "base": {"repo": {"full_name": "example/target-repo"}},
        "state": "open",
        "merged": False,
        "draft": False,
        "title": "Gitea PR",
        "body": "",
    }
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *a, **k: "gtok")
    gitea_prov = providers.get_provider("gitea")

    def fake_curl(
        method: str,
        url: str,
        token: str | None,
        *,
        payload: dict[str, str] | None = None,
        **kw: object,
    ) -> tuple[int, str]:
        if method == "PATCH" and payload is not None:
            gitea_state.update(payload)
        return 200, json.dumps(gitea_state)

    monkeypatch.setattr(gitea_prov, "_curl", fake_curl)
    monkeypatch.setattr(providers, "get_provider", lambda _name: gitea_prov)
    gitea_res = pr_metadata.update_metadata(
        raw_child_cfg, "example/target-repo", 77, body="Markerless Gitea update"
    )
    assert gitea_res["ok"] is True
    assert "worktree=bright-sprocket-3c4d" in str(gitea_state["body"])


def test_round10_repo_urls_issues_pr_patch_branch_comments_backtick_width_and_headings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)
    untracked_dir = tmp_path / "untracked-r10"
    untracked_dir.mkdir()

    # 1. Explicit `--repo https://github.com/...` URL, `GH_REPO` URL, and `-dRexample/public`
    #    never fall back to a private checkout's `remote.origin.url`!
    subprocess.run(
        ["git", "init", "-b", "main", str(agent_dir)], check=True, capture_output=True
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(agent_dir),
            "remote",
            "add",
            "origin",
            "https://git.internal.invalid/internal/control-repo.git",
        ],
        check=True,
    )
    for cli_tokens, extra_env in (
        (["pr", "comment", "5", "--repo", "https://github.com/example/target-repo", "-bHi"], {}),
        (["pr", "comment", "5", "-bHi"], {"GH_REPO": "https://github.com/example/target-repo"}),
        (["pr", "create", "-dRexample/target-repo", "-tTitle", "-bBody"], {}),
    ):
        url_args, c_url = auto_attribution.prepare_gh_invocation(
            "gh", "internal/control-repo", cli_tokens, env=extra_env, cwd=agent_dir
        )
        try:
            url_txt = Path(url_args[url_args.index("--body-file") + 1]).read_text("utf-8")
            assert "worktree=" not in url_txt and "machine=" not in url_txt
            assert "codename=steady-relay-1a2b" in url_txt
        finally:
            for p in c_url:
                p.unlink(missing_ok=True)

    # 2. `PATCH /repos/.../issues/999` and branch/cwd-selected `pr comment`/`pr review`
    #    honor PR #999's frozen `--no-attribution` (`attribution_mode='false'`)!
    src_yaml = tmp_path / "tracking" / "target-repo" / "bright-sprocket-3c4d.yaml"
    rec = tracking.load_record(src_yaml)
    rec.prs.append(
        tracking.PRRecord(
            number=999,
            state="open",
            branch="pr/anon-branch-999",
            url="https://github.com/example/target-repo/pull/999",
            provider="github",
            repo="example/target-repo",
            attribution_mode="false",
            attribution_explicit=True,
        )
    )
    tracking.save_record(rec, src_yaml)

    def markerless_runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"body": "Markerless PR"}), "")

    issues_patch, c_ip = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "api",
            "-X",
            "PATCH",
            "repos/example/target-repo/issues/999",
            "-f",
            "body=Edited via issues endpoint",
        ],
        env={},
        cwd=source_dir,
        runner=markerless_runner,
    )
    try:
        ip_txt = Path(
            issues_patch[issues_patch.index("-F") + 1].removeprefix("body=@")
        ).read_text("utf-8")
        assert ip_txt == "Edited via issues endpoint"
        assert "agent-worktrees:source" not in ip_txt
    finally:
        for p in c_ip:
            p.unlink(missing_ok=True)

    br_comment, c_bc = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["pr", "comment", "pr/anon-branch-999", "--body", "Branch-selected comment"],
        env={},
        cwd=source_dir,
        runner=markerless_runner,
    )
    try:
        bc_txt = Path(br_comment[br_comment.index("--body-file") + 1]).read_text("utf-8")
        assert bc_txt == "Branch-selected comment"
        assert "agent-worktrees:source" not in bc_txt
    finally:
        for p in c_bc:
            p.unlink(missing_ok=True)

    # 3. Mismatched backticks (` ... ``), ATX headings (`# Summary <!-- ... -->`), and 4-space
    #    paragraph continuations all strip raw private source markers on public targets!
    tricky_md = (
        "# Heading <!-- agent-worktrees:source worktree=leak-heading -->\n\n"
        "Mismatched single `tick before\n\n"
        "<!-- agent-worktrees:source worktree=leak-backtick -->\n\n"
        "and double ``ticks after.\n\n"
        "Same paragraph single `tick "
        "<!-- agent-worktrees:source worktree=leak-inline --> ``two.\n\n"
        "Open paragraph line one\n"
        "    <!-- agent-worktrees:source worktree=leak-continuation -->\n\n"
        "    <!-- agent-worktrees:source worktree=indented-code-keep -->\n"
    )
    cleaned_tricky = auto_attribution.sanitize_unattributed_body(
        tricky_md, "other/public-repo", cwd=untracked_dir
    )
    for forbidden in ("leak-heading", "leak-backtick", "leak-inline", "leak-continuation"):
        assert forbidden not in cleaned_tricky, f"Leaked {forbidden!r} in: {cleaned_tricky!r}"
    assert "indented-code-keep" in cleaned_tricky


def test_round11_marko_ast_api_github_host_comment_patch_and_review_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_worktrees import operation_attribution

    _, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)
    untracked_dir = tmp_path / "untracked-r11"
    untracked_dir.mkdir()

    # 1. `marko` AST handles escaped `\` backticks (strips unquoted marker!) AND CommonMark
    #    5-space list-relative indented fences (preserves literal marker inside fence!).
    escaped_bt = (
        "Escaped \\` backtick before <!-- agent-worktrees:source worktree=leak-escaped --> "
        "and \\` after.\n\n"
        "1. list item\n"
        "     ```\n"
        "   <!-- agent-worktrees:source worktree=keep-list-fence -->\n"
        "     ```\n"
    )
    cleaned = auto_attribution.sanitize_unattributed_body(
        escaped_bt, "other/public-repo", cwd=untracked_dir
    )
    assert "leak-escaped" not in cleaned
    assert "keep-list-fence" in cleaned

    # 2. `api_base: https://api.github.com` canonicalizes to `github.com` in both
    #    `resolve_operation_endpoint_scope` and `_prcfg_host`!
    api_gh_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="target-repo",
        repos={
            "target-repo": cfg.RepoConfig(
                anchor="/a",
                worktree_root="/w",
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="github",
                    repository="example/target-repo",
                    api_base="https://api.github.com",
                ),
            )
        },
    )
    assert operation_attribution.resolve_operation_endpoint_scope(
        "example/target-repo", api_gh_cfg
    ) == ("github", "github.com")

    # 3. `PATCH repos/.../pulls/comments/<id>` resolves parent PR #999 (`attribution_mode=false`)
    #    via bounded GET; if parent GET fails, it sanitizes instead of stamping unverified policy!
    src_yaml = tmp_path / "tracking" / "target-repo" / "bright-sprocket-3c4d.yaml"
    rec = tracking.load_record(src_yaml)
    rec.prs.append(
        tracking.PRRecord(
            number=999,
            state="open",
            branch="pr/anon-999",
            url="https://github.com/example/target-repo/pull/999",
            provider="github",
            repo="example/target-repo",
            attribution_mode="false",
            attribution_explicit=True,
        )
    )
    tracking.save_record(rec, src_yaml)

    def comment_parent_ok(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "pull_request_url": "https://api.github.com/repos/example/target-repo/pulls/999"
                }
            ),
            "",
        )

    patch_ok, c_pok = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "api",
            "-X",
            "PATCH",
            "repos/example/target-repo/pulls/comments/54321",
            "-f",
            "body=Updated inline note <!-- agent-worktrees:source worktree=raw-leak -->",
        ],
        env={},
        cwd=source_dir,
        runner=comment_parent_ok,
    )
    try:
        pok_txt = Path(patch_ok[patch_ok.index("-F") + 1].removeprefix("body=@")).read_text(
            "utf-8"
        )
        assert pok_txt == "Updated inline note"
        assert "agent-worktrees:source" not in pok_txt
    finally:
        for p in c_pok:
            p.unlink(missing_ok=True)

    def comment_parent_fail(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, "", "404 Not Found")

    patch_fail, c_pfail = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "api",
            "-X",
            "PATCH",
            "repos/example/target-repo/issues/comments/98765",
            "-f",
            "body=Edited comment <!-- agent-worktrees:source worktree=raw-leak-2 -->",
        ],
        env={},
        cwd=source_dir,
        runner=comment_parent_fail,
    )
    try:
        pfail_txt = Path(
            patch_fail[patch_fail.index("-F") + 1].removeprefix("body=@")
        ).read_text("utf-8")
        assert pfail_txt == "Edited comment"
        assert "agent-worktrees:source" not in pfail_txt
    finally:
        for p in c_pfail:
            p.unlink(missing_ok=True)

    # 4. Rewriting a public PR whose `current_body` had a leaked raw `worktree=...` marker
    #    sanitizes `current_body` and replaces it with the safe public codename marker!
    def polluted_current_runner(
        cmd: list[str], **kw: object
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "number": 55,
                    "body": "Old body\n\n<!-- agent-worktrees:source worktree=secret-wt -->\n",
                }
            ),
            "",
        )

    edit_args, c_ed = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["pr", "edit", "55", "--body", "Fresh public summary"],
        env={},
        cwd=source_dir,
        runner=polluted_current_runner,
    )
    try:
        ed_txt = Path(edit_args[edit_args.index("--body-file") + 1]).read_text("utf-8")
        assert "secret-wt" not in ed_txt
        assert "codename=bright-sprocket-3c4d" in ed_txt
    finally:
        for p in c_ed:
            p.unlink(missing_ok=True)

    # 5. `POST repos/.../pulls/<N>/reviews --input` stamps inline `comments[*].body` even
    #    when top-level `body` is omitted!
    review_in = tmp_path / "review-payload.json"
    review_in.write_text(
        json.dumps(
            {
                "event": "COMMENT",
                "comments": [
                    {"path": "a.py", "line": 3, "body": "First inline comment"},
                    {"path": "b.py", "line": 9, "body": "   "},
                ],
            }
        ),
        encoding="utf-8",
    )
    rev_args, c_rev = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["api", "repos/example/target-repo/pulls/55/reviews", "--input", str(review_in)],
        env={},
        cwd=source_dir,
    )
    try:
        out_payload = json.loads(
            Path(rev_args[rev_args.index("--input") + 1]).read_text("utf-8")
        )
        assert "body" not in out_payload
        assert "codename=bright-sprocket-3c4d" in out_payload["comments"][0]["body"]
        assert out_payload["comments"][1]["body"] == "   "
    finally:
        for p in c_rev:
            p.unlink(missing_ok=True)


def test_round12_nondefault_ports_field_reviews_last_repo_override_and_native_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_worktrees.providers import github_metadata

    _, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)

    # 1. Non-default ports (`:8443` vs `:9443`) remain isolated so a private `:8443` repo
    #    never authorizes raw worktree/machine identifiers on a `:9443` service!
    monkeypatch.setattr(
        repos,
        "read_registry",
        lambda *a, **k: repos.ReposRegistry(
            repos={
                "priv-8443": repos.RepoEntry(
                    name="priv-8443",
                    remote="https://forge.example.invalid:8443/example/target-repo.git",
                    visibility="private",
                )
            }
        ),
    )
    port_8443_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="target-repo",
        repos={
            "target-repo": cfg.RepoConfig(
                anchor="/a",
                worktree_root=str(source_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="gitea",
                    repository="example/target-repo",
                    api_base="https://forge.example.invalid:8443",
                    source_attribution=True,
                    source_attribution_configured=True,
                ),
            )
        },
    )
    port_9443_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="target-repo",
        repos={
            "target-repo": cfg.RepoConfig(
                anchor="/a",
                worktree_root=str(source_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="gitea",
                    repository="example/target-repo",
                    api_base="https://forge.example.invalid:9443",
                    source_attribution=True,
                    source_attribution_configured=True,
                ),
            )
        },
    )
    m_8443 = auto_attribution.resolve_publication_marker(
        "example/target-repo",
        target_host="forge.example.invalid:8443",
        cwd=source_dir,
        config=port_8443_cfg,
    )
    m_9443 = auto_attribution.resolve_publication_marker(
        "example/target-repo",
        target_host="forge.example.invalid:9443",
        cwd=source_dir,
        config=port_9443_cfg,
    )
    assert "worktree=bright-sprocket-3c4d" in m_8443
    assert "worktree=" not in m_9443 and "codename=bright-sprocket-3c4d" in m_9443

    # 2. Multiple `--repo` / `-R` flags honor the LAST override (`gh` precedence),
    #    `gh pr review -a -b ...` treats `-a`/`-r` as boolean flags rather than valued flags,
    #    and field-based inline reviews (`-f comments[][body]=...`) sanitize + stamp!
    monkeypatch.setattr(
        repos,
        "read_registry",
        lambda *a, **k: repos.ReposRegistry(
            repos={
                "priv-gh": repos.RepoEntry(
                    name="priv-gh",
                    remote="https://github.com/example/private-repo.git",
                    visibility="private",
                ),
                "target-repo": repos.RepoEntry(
                    name="target-repo",
                    remote="https://github.com/example/target-repo.git",
                    visibility="public",
                ),
            }
        ),
    )
    with pytest.raises(ValueError, match="--input JSON"):
        auto_attribution.prepare_gh_invocation(
            "gh",
            "example/target-repo",
            [
                "api",
                "repos/example/target-repo/pulls/55/reviews",
                "-f",
                "event=COMMENT",
                "-f",
                "comments[][body]=Inline note <!-- agent-worktrees:source worktree=raw-leak -->",
            ],
            env={},
            cwd=source_dir,
        )

    multi_repo, c_mr = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/private-repo",
        [
            "pr",
            "review",
            "55",
            "--repo",
            "example/private-repo",
            "-R",
            "example/target-repo",
            "-a",
            "-b",
            "Approved! <!-- agent-worktrees:source worktree=priv-leak -->",
        ],
        env={},
        cwd=source_dir,
    )
    try:
        mr_txt = Path(multi_repo[multi_repo.index("--body-file") + 1]).read_text("utf-8")
        assert "priv-leak" not in mr_txt and "worktree=" not in mr_txt
        assert "codename=bright-sprocket-3c4d" in mr_txt
    finally:
        for p in c_mr:
            p.unlink(missing_ok=True)

    # 4. Native `github_metadata.update` sanitizes `initial['body']` against destination and
    #    frozen anonymous policy before malformed-marker repair!
    src_yaml = tmp_path / "tracking" / "target-repo" / "bright-sprocket-3c4d.yaml"
    rec = tracking.load_record(src_yaml)
    rec.prs.append(
        tracking.PRRecord(
            number=123,
            state="open",
            branch="pr/anon-123",
            url="https://github.com/example/target-repo/pull/123",
            provider="github",
            repo="example/target-repo",
            attribution_mode="false",
            attribution_explicit=True,
        )
    )
    tracking.save_record(rec, src_yaml)

    gh_pr_state: dict[str, object] = {
        "number": 123,
        "base": {"repo": {"full_name": "example/target-repo"}},
        "state": "open",
        "merged": False,
        "draft": False,
        "title": "Anon PR",
        "body": "Old\n\n<!-- agent-worktrees:source worktree=raw-on-public -->\n",
    }

    def fake_gh_meta_run(
        args: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if "PATCH" in args and isinstance(kwargs.get("input_text"), str):
            gh_pr_state.update(json.loads(str(kwargs["input_text"])))
        raw_out = "HTTP/2.0 200 OK\r\n\r\n" + json.dumps(gh_pr_state)
        return subprocess.CompletedProcess(args, 0, raw_out, "")

    meta_res = github_metadata.update(
        providers.get_provider("github"),
        "example/target-repo",
        123,
        token="tok",
        description="Rewritten\n\n<!-- agent-worktrees:source codename=bad enc=broken -->\n",
        run=fake_gh_meta_run,
    )
    assert meta_res["ok"] is True
    assert gh_pr_state["body"] == "Rewritten"
    assert "agent-worktrees:source" not in str(gh_pr_state["body"])


def test_round13_source_optout_short_eq_issue_pr_comment_upstream_and_placeholders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)

    # 1. Cross-project raw write honors source project's `source_attribution: false` opt-out!
    monkeypatch.setattr(
        repos,
        "read_registry",
        lambda *a, **k: repos.ReposRegistry(
            repos={
                "priv-dest": repos.RepoEntry(
                    name="priv-dest",
                    remote="https://git.internal.invalid/internal/dest-repo.git",
                    visibility="private",
                ),
                "target-repo": repos.RepoEntry(
                    name="target-repo",
                    remote="https://github.com/example/target-repo.git",
                    visibility="public",
                ),
            }
        ),
    )
    orig_load_proj = cfg.load_project_config

    def load_proj_source_anon(name: str) -> cfg.Config:
        loaded = orig_load_proj(name)
        if name == "control-repo":
            return cfg.Config(
                srcroot=loaded.srcroot,
                machine=loaded.machine,
                platform=loaded.platform,
                repo_name="control-repo",
                repos={
                    "control-repo": cfg.RepoConfig(
                        anchor=loaded.default_repo.anchor,
                        worktree_root=loaded.default_repo.worktree_root,
                        pr=cfg.PRConfig(
                            enabled=True,
                            provider="gitea",
                            api_base="https://git.internal.invalid",
                            repository="internal/control-repo",
                            source_attribution=False,
                            source_attribution_configured=True,
                        ),
                    )
                },
            )
        return loaded

    monkeypatch.setattr(cfg, "load_project_config", load_proj_source_anon)
    dest_true_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="control-repo",
        repos={
            "priv-dest": cfg.RepoConfig(
                anchor="/a",
                worktree_root="/w",
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="gitea",
                    api_base="https://git.internal.invalid",
                    repository="internal/dest-repo",
                    source_attribution=True,
                    source_attribution_configured=True,
                ),
            )
        },
    )
    assert (
        auto_attribution.resolve_publication_marker(
            "internal/dest-repo",
            target_host="git.internal.invalid",
            cwd=agent_dir,
            config=dest_true_cfg,
        )
        == ""
    )
    monkeypatch.setattr(cfg, "load_project_config", orig_load_proj)

    # 2. `gh issue comment <PR#>` preserves `sel_num` so a tracked PR with frozen
    #    `attribution_mode='false'` omits attribution!
    src_yaml = tmp_path / "tracking" / "target-repo" / "bright-sprocket-3c4d.yaml"
    rec = tracking.load_record(src_yaml)
    rec.prs.append(
        tracking.PRRecord(
            number=777,
            state="open",
            branch="pr/anon-777",
            url="https://github.com/example/target-repo/pull/777",
            provider="github",
            repo="example/target-repo",
            attribution_mode="false",
            attribution_explicit=True,
        )
    )
    tracking.save_record(rec, src_yaml)

    ic_args, c_ic = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["issue", "comment", "777", "--body", "Top-level PR comment"],
        env={},
        cwd=source_dir,
    )
    try:
        ic_txt = Path(ic_args[ic_args.index("--body-file") + 1]).read_text("utf-8")
        assert ic_txt == "Top-level PR comment"
        assert "agent-worktrees:source" not in ic_txt
        assert "--repo" in ic_args
    finally:
        for p in c_ic:
            p.unlink(missing_ok=True)

    # 3. `-F=body=...` with `{owner}/{repo}` placeholder, `repos/{owner}/{repo}/issues`
    #    endpoint placeholder, and absolute `https://api.github.com/repos/...` URLs all work!
    ph_args, c_ph = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "-R",
            "example/target-repo",
            "api",
            "repos/{owner}/{repo}/issues",
            "-f=title=Bug",
            "-F=body=Follow-up for {owner}/{repo}",
        ],
        env={},
        cwd=source_dir,
    )
    try:
        assert "repos/example/target-repo/issues" in ph_args
        ph_spec = ph_args[ph_args.index("-F") + 1]
        ph_txt = Path(ph_spec.removeprefix("body=@")).read_text("utf-8")
        assert "Follow-up for example/target-repo" in ph_txt
        assert "{owner}" not in ph_txt
        assert "codename=bright-sprocket-3c4d" in ph_txt
    finally:
        for p in c_ph:
            p.unlink(missing_ok=True)

    abs_args, c_abs = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "api",
            "-X",
            "PATCH",
            "https://api.github.com/repos/example/target-repo/pulls/777",
            "-f=body=Rewritten via absolute URL <!-- agent-worktrees:source worktree=leak -->",
        ],
        env={},
        cwd=source_dir,
        runner=lambda cmd, **_k: subprocess.CompletedProcess(
            cmd, 0, json.dumps({"number": 777, "body": "Anon body"}), ""
        ),
    )
    try:
        abs_spec = abs_args[abs_args.index("-F") + 1]
        abs_txt = Path(abs_spec.removeprefix("body=@")).read_text("utf-8")
        assert abs_txt == "Rewritten via absolute URL"
        assert "agent-worktrees:source" not in abs_txt
    finally:
        for p in c_abs:
            p.unlink(missing_ok=True)

    # 4. Multi-remote fork checkout (`origin` + `upstream`) without `--repo` resolves `upstream`
    #    and pins `--repo` on the forwarded `gh` command!
    fork_wt = tmp_path / "fork-checkout"
    fork_wt.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(fork_wt)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(fork_wt),
            "remote",
            "add",
            "origin",
            "https://github.com/forker/target-repo.git",
        ],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(fork_wt),
            "remote",
            "add",
            "upstream",
            "https://github.com/example/target-repo.git",
        ],
        check=True,
    )
    up_edit, c_ue = auto_attribution.prepare_gh_invocation(
        "gh",
        "forker/target-repo",
        ["pr", "edit", "777", "--body", "Upstream edit"],
        env={},
        cwd=fork_wt,
        runner=lambda cmd, **_k: subprocess.CompletedProcess(
            cmd, 0, json.dumps({"number": 777, "body": "Anon"}), ""
        ),
    )
    try:
        r_idx = up_edit.index("--repo")
        assert up_edit[r_idx + 1] == "github.com/example/target-repo"
        ue_txt = Path(up_edit[up_edit.index("--body-file") + 1]).read_text("utf-8")
        assert ue_txt == "Upstream edit"
    finally:
        for p in c_ue:
            p.unlink(missing_ok=True)


def test_round14_supplied_optout_short_cluster_gh_host_filter_read_fastpath_and_head_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_worktrees import gh_pr_fill, operation_attribution

    agent_dir, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)

    # 1. Read-only `gh api user` never spawns `git config`!
    orig_git_out = gh_pr_fill._git_stdout
    monkeypatch.setattr(
        gh_pr_fill,
        "_git_stdout",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("git invoked on read-only api!")),
    )
    ro_args, ro_clean = auto_attribution.prepare_gh_invocation(
        "gh", "example/target-repo", ["api", "user"], env={}, cwd=source_dir
    )
    assert ro_args == ["api", "user"] and ro_clean == []
    monkeypatch.setattr(gh_pr_fill, "_git_stdout", orig_git_out)

    # 2. `-ifbody=...` short option cluster is detected as a POST write and stamped/sanitized!
    sc_args, c_sc = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "api",
            "repos/example/target-repo/issues",
            "-ftitle=ShortCluster",
            "-ifbody=Hello <!-- agent-worktrees:source worktree=raw-secret -->",
        ],
        env={},
        cwd=source_dir,
    )
    try:
        assert "-i" in sc_args and "--hostname" in sc_args
        b_tok = next(t for t in sc_args if t.startswith("body=@"))
        sc_txt = Path(b_tok.removeprefix("body=@")).read_text("utf-8")
        assert "raw-secret" not in sc_txt and "codename=bright-sprocket-3c4d" in sc_txt
    finally:
        for p in c_sc:
            p.unlink(missing_ok=True)

    # 3. Supplied marker in `stamp_body` / `sanitize_unattributed_body` is stripped when the
    #    source project sets `source_attribution: false` (even if destination enables it)!
    orig_load_proj = cfg.load_project_config

    def load_proj_source_false(name: str) -> cfg.Config:
        loaded = orig_load_proj(name)
        if name == "control-repo":
            return cfg.Config(
                srcroot=loaded.srcroot,
                machine=loaded.machine,
                platform=loaded.platform,
                repo_name="control-repo",
                repos={
                    "control-repo": cfg.RepoConfig(
                        anchor=loaded.default_repo.anchor,
                        worktree_root=loaded.default_repo.worktree_root,
                        pr=cfg.PRConfig(
                            enabled=True,
                            provider="github",
                            repository="internal/control-repo",
                            source_attribution=False,
                            source_attribution_configured=True,
                        ),
                    )
                },
            )
        return loaded

    monkeypatch.setattr(cfg, "load_project_config", load_proj_source_false)
    stamped_anon = auto_attribution.stamp_body(
        "Comment\n\n<!-- agent-worktrees:source codename=steady-relay-1a2b -->\n",
        "example/target-repo",
        cwd=agent_dir,
    )
    assert stamped_anon == "Comment" and "agent-worktrees:source" not in stamped_anon
    monkeypatch.setattr(cfg, "load_project_config", orig_load_proj)

    # 4. `operation_attribution.stamp_body_for_operation` scopes cache entries by `head_sha`!
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(tmp_path / "op-durable"))
    priv_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="target-repo",
        repos={
            "target-repo": cfg.RepoConfig(
                anchor="/a",
                worktree_root=str(source_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="gitea",
                    api_base="https://git.internal.invalid",
                    repository="example/target-repo",
                    source_attribution=True,
                    source_attribution_configured=True,
                ),
            )
        },
    )
    monkeypatch.setattr(
        repos,
        "read_registry",
        lambda *a, **k: repos.ReposRegistry(
            repos={
                "target-repo": repos.RepoEntry(
                    name="target-repo",
                    remote="https://git.internal.invalid/example/target-repo.git",
                    visibility="private",
                )
            }
        ),
    )
    monkeypatch.chdir(source_dir)
    s_sha1 = operation_attribution.stamp_body_for_operation(
        "Body",
        "example/target-repo",
        kind="pr",
        operation_id="op-head-1",
        head_sha="1111111",
        config=priv_cfg,
    )
    s_sha2 = operation_attribution.stamp_body_for_operation(
        "Body",
        "example/target-repo",
        kind="pr",
        operation_id="op-head-1",
        head_sha="2222222",
        config=priv_cfg,
    )
    assert "head=1111111" in s_sha1 and "head=2222222" in s_sha2

    # 5. `GH_HOST` filters git remote candidates strictly to that host!
    mixed_wt = tmp_path / "mixed-remotes"
    mixed_wt.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(mixed_wt)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(mixed_wt),
            "remote",
            "add",
            "upstream",
            "https://git.internal.invalid/internal/repo.git",
        ],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(mixed_wt),
            "remote",
            "add",
            "origin",
            "https://github.com/example/target-repo.git",
        ],
        check=True,
    )
    assert gh_pr_fill.infer_slug_and_host(
        "internal/repo",
        [],
        {"GH_HOST": "github.com"},
        frozenset(),
        cwd=mixed_wt,
    ) == ("example/target-repo", "github.com")
    assert gh_pr_fill.infer_slug_and_host(
        "internal/repo",
        [],
        {"GH_HOST": "unmatched.example.invalid"},
        frozenset(),
        cwd=mixed_wt,
    ) == ("", "unmatched.example.invalid")


