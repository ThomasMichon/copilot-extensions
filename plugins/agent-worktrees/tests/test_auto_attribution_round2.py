"""Round 2 edge-case regression tests for automatic source+agent-worktree attribution."""

from __future__ import annotations

import base64
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from test_auto_attribution import _setup_agent_and_source_worktrees

from agent_worktrees import auto_attribution, pr_metadata, root_chain
from agent_worktrees import config as cfg
from agent_worktrees.providers.attribution_body import published_marker


def test_malformed_raw_comments_sanitized_and_concurrent_operation_cache_retained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir, _ = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)
    untracked_dir = tmp_path / "untracked"
    untracked_dir.mkdir()

    # 1. Malformed raw source comments are stripped on unresolvable public targets (including
    #    both description-edit bypasses), while Markdown literal examples stay intact.
    malformed_with_example = (
        "Summary\n"
        "- Example `<!-- agent-worktrees:source worktree=example-keep -->`\n\n"
        "<!-- agent-worktrees:source worktree=secret-wt machine=secret-host bad -->\n"
    )
    cleaned_direct = auto_attribution.stamp_body(
        malformed_with_example, "other/public-repo", cwd=untracked_dir
    )
    assert "secret-wt" not in cleaned_direct and "secret-host" not in cleaned_direct
    assert "`<!-- agent-worktrees:source worktree=example-keep -->`" in cleaned_direct

    def unattributed_remote(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"body": "Plain remote"}), "")

    for bypass_args in (
        ["pr", "edit", "9", "--repo", "other/public-repo", "--body", malformed_with_example],
        [
            "api",
            "repos/other/public-repo/pulls/9",
            "-X",
            "PATCH",
            "-f",
            f"body={malformed_with_example}",
        ],
    ):
        rewritten_args, c_paths = auto_attribution.prepare_gh_invocation(
            "gh",
            "other/public-repo",
            bypass_args,
            env={},
            cwd=untracked_dir,
            runner=unattributed_remote,
        )
        try:
            body_out = (
                Path(rewritten_args[rewritten_args.index("--body-file") + 1]).read_text("utf-8")
                if "--body-file" in rewritten_args
                else Path(
                    rewritten_args[rewritten_args.index("-F") + 1].removeprefix("body=@")
                ).read_text("utf-8")
            )
            assert "secret-wt" not in body_out and "secret-host" not in body_out
            assert "`<!-- agent-worktrees:source worktree=example-keep -->`" in body_out
        finally:
            for p in c_paths:
                p.unlink(missing_ok=True)

    # 2. Concurrent `stamp_body_for_operation` callers retain one winning body across threads
    #    and conflicting inputs never overwrite the winning receipt!
    seq = {"n": 0}

    def rand_enc(*a: object, **k: object) -> str:
        seq["n"] += 1
        return base64.b64encode(b"AWI1" + f"{seq['n']:028d}".encode("ascii")).decode("ascii")

    monkeypatch.setattr(root_chain, "_identity_field_for_marker", rand_enc)
    monkeypatch.chdir(agent_dir)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(
            pool.map(
                lambda _: auto_attribution.stamp_body_for_operation(
                    "Concurrent retry payload",
                    "example/target-repo",
                    kind="comment",
                    operation_id="op-concurrent",
                    pr_number=16286,
                ),
                range(8),
            )
        )
    assert len(set(results)) == 1
    winner_body = results[0]
    conflict_body = auto_attribution.stamp_body_for_operation(
        "Different conflicting payload",
        "example/target-repo",
        kind="comment",
        operation_id="op-concurrent",
        pr_number=16286,
    )
    assert conflict_body != winner_body
    retry_after_conflict = auto_attribution.stamp_body_for_operation(
        "Concurrent retry payload",
        "example/target-repo",
        kind="comment",
        operation_id="op-concurrent",
        pr_number=16286,
    )
    assert retry_after_conflict == winner_body


def test_gh_host_override_metadata_exceptions_rest_create_opt_out_delim_and_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)

    # 3. Explicit `--hostname github.com` / github.com URL passes `--hostname github.com`
    #    on pre-read even when `GH_HOST` points to an enterprise server!
    seen_cmds: list[list[str]] = []

    def host_checking_runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "body": (
                        "Public PR\n\n"
                        "<!-- agent-worktrees:source codename=bright-sprocket-3c4d -->\n"
                    )
                }
            ),
            "",
        )

    _, c_host = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "api",
            "--hostname",
            "github.com",
            "repos/example/target-repo/pulls/16286",
            "-X",
            "PATCH",
            "-f",
            "body=Updated on github.com",
        ],
        env={"GH_HOST": "ghe.enterprise.invalid"},
        cwd=agent_dir,
        runner=host_checking_runner,
    )
    for p in c_host:
        p.unlink(missing_ok=True)
    assert seen_cmds[-1][:4] == ["gh", "api", "--hostname", "github.com"]

    _, c_url = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["pr", "edit", "https://github.com/example/target-repo/pull/16286", "--body", "Via URL"],
        env={"GH_HOST": "ghe.enterprise.invalid"},
        cwd=agent_dir,
        runner=host_checking_runner,
    )
    for p in c_url:
        p.unlink(missing_ok=True)
    assert seen_cmds[-1][:4] == ["gh", "api", "--hostname", "github.com"]

    # 4. `sync_reused_pr_metadata` captures raised exceptions in `metadata_update` and warns
    #    without discarding the publication result!
    warnings_seen: list[str] = []

    def raising_update(*a: object, **k: object) -> dict[str, object]:
        raise RuntimeError("token acquisition failed")

    monkeypatch.setattr(pr_metadata, "update_metadata", raising_update)
    pub_res: dict[str, object] = {
        "number": 16286,
        "url": "https://github.com/example/target-repo/pull/16286",
        "repo": "example/target-repo",
    }
    auto_attribution.sync_reused_pr_metadata(
        cfg.load_config(), pub_res, title="T", body="B", warn=warnings_seen.append
    )
    assert pub_res["number"] == 16286
    assert pub_res["metadata_update"] == {"ok": False, "error": "token acquisition failed"}
    assert len(warnings_seen) == 1 and "token acquisition failed" in warnings_seen[0]

    # 5. POST creation without `body` synthesizes attribution (`-f title=...` & `--input`),
    #    while title-only PATCH stays untouched!
    post_no_body, c_post = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["api", "repos/example/target-repo/issues", "-f", "title=Filed via REST"],
        env={},
        cwd=agent_dir,
    )
    try:
        spec = post_no_body[post_no_body.index("-F") + 1]
        synth_text = Path(spec[len("body=@") :]).read_text("utf-8")
        assert (
            published_marker(synth_text)
            == "<!-- agent-worktrees:source codename=steady-relay-1a2b -->"
        )
    finally:
        for p in c_post:
            p.unlink(missing_ok=True)

    json_title_only = tmp_path / "issue-title.json"
    json_title_only.write_text(json.dumps({"title": "JSON issue"}), encoding="utf-8")
    post_json, c_jpost = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["api", "repos/example/target-repo/issues", "--input", str(json_title_only)],
        env={},
        cwd=agent_dir,
    )
    try:
        out_payload = json.loads(
            Path(post_json[post_json.index("--input") + 1]).read_text("utf-8")
        )
        assert (
            published_marker(out_payload["body"])
            == "<!-- agent-worktrees:source codename=steady-relay-1a2b -->"
        )
    finally:
        for p in c_jpost:
            p.unlink(missing_ok=True)

    patch_title_only, c_patch = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["api", "-X", "PATCH", "repos/example/target-repo/issues/42", "-f", "title=Rename only"],
        env={},
        cwd=agent_dir,
    )
    assert patch_title_only == [
        "api",
        "-X",
        "PATCH",
        "repos/example/target-repo/issues/42",
        "-f",
        "title=Rename only",
    ]
    assert c_patch == []

    # 6. `--no-attribution` inside `--body` value is posted and attributed, not stripped!
    val_args, c_val = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["pr", "comment", "16286", "--body", "--no-attribution"],
        env={},
        cwd=agent_dir,
    )
    try:
        bf_idx = val_args.index("--body-file")
        posted_val = Path(val_args[bf_idx + 1]).read_text("utf-8")
        assert posted_val.startswith("--no-attribution\n\n")
        assert "codename=bright-sprocket-3c4d" in posted_val
    finally:
        for p in c_val:
            p.unlink(missing_ok=True)

    opt_args, c_opt = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["pr", "comment", "--no-attribution", "16286", "--body", "Opted out"],
        env={},
        cwd=agent_dir,
    )
    assert opt_args == ["pr", "comment", "16286", "--body", "Opted out"] and c_opt == []

    # 7. `--body-file` is inserted BEFORE a preserved `--` delimiter!
    delim_edit, c_delim = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["pr", "edit", "--body", "Updated text", "--", "16286"],
        env={},
        cwd=agent_dir,
        runner=host_checking_runner,
    )
    try:
        assert delim_edit.index("--body-file") < delim_edit.index("--")
        assert delim_edit[-2:] == ["--", "16286"]
    finally:
        for p in c_delim:
            p.unlink(missing_ok=True)

    delim_issue, c_di = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["issue", "create", "--title", "Bug", "--body", "", "--"],
        env={},
        cwd=agent_dir,
    )
    try:
        assert delim_issue.index("--body-file") < delim_issue.index("--")
    finally:
        for p in c_di:
            p.unlink(missing_ok=True)

    # 8. `gh pr create --fill` / `--fill-first` / `--fill-verbose` composes commit descriptions
    #    and stamps attribution!
    subprocess.run(["git", "init", "-b", "main", str(source_dir)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(source_dir), "config", "user.email", "dev@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(source_dir), "config", "user.name", "Dev"], check=True)
    (source_dir / "f.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(source_dir), "add", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(source_dir), "commit", "-m", "Base commit"], check=True)
    subprocess.run(
        ["git", "-C", str(source_dir), "checkout", "-b", "pr/fix-wheel-2e77"],
        check=True,
        capture_output=True,
    )
    (source_dir / "f.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(
        [
            "git",
            "-C",
            str(source_dir),
            "commit",
            "-am",
            "First feature\n\nDetailed rationale for first commit.",
        ],
        check=True,
    )
    (source_dir / "f.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(source_dir), "commit", "-am", "Second polish\n\nFollow-up cleanup."],
        check=True,
    )
    monkeypatch.setattr(
        cfg, "load_config", lambda *a, **k: cfg.load_project_config("target-repo")
    )
    for flag, expected_substr, expected_flag in (
        ("--fill", "- First feature\n- Second polish", "--fill"),
        ("--fill-first", "Detailed rationale for first commit.", "--fill-first"),
        ("--fill-verbose", "  Follow-up cleanup.", "--fill"),
    ):
        fill_args, c_fill = auto_attribution.prepare_gh_invocation(
            "gh",
            "example/target-repo",
            ["pr", "create", "--base", "main", flag],
            env={},
            cwd=source_dir,
        )
        try:
            assert expected_flag in fill_args
            assert "--fill-verbose" not in fill_args
            filled_text = Path(fill_args[fill_args.index("--body-file") + 1]).read_text("utf-8")
            assert expected_substr in filled_text
            expected_m = (
                "<!-- agent-worktrees:source codename=bright-sprocket-3c4d "
                "root=steady-relay-1a2b -->"
            )
            assert published_marker(filled_text) == expected_m
        finally:
            for p in c_fill:
                p.unlink(missing_ok=True)


def test_round3_joined_fields_null_patch_multi_issue_backticks_and_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)
    untracked_dir = tmp_path / "untracked2"
    untracked_dir.mkdir()

    # 1. Backticks inside a malformed HTML comment do NOT prevent stripping private fields!
    backtick_comment = (
        "Summary\n"
        "- Keep `<!-- agent-worktrees:source worktree=literal-ok -->`\n\n"
        "<!-- agent-worktrees:source worktree=secret-wt machine=secret-host session=`s1` bad -->\n"
    )
    san = auto_attribution.stamp_body(backtick_comment, "other/public-repo", cwd=untracked_dir)
    assert "secret-wt" not in san and "secret-host" not in san and "`s1`" not in san
    assert "`<!-- agent-worktrees:source worktree=literal-ok -->`" in san

    # 2. Joined `--raw-field=body=...` on POST and PATCH is normalized in place!
    joined_post, c_jp = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "api",
            "repos/example/target-repo/issues",
            "-f",
            "title=Bug",
            "--raw-field=body=Authored",
        ],
        env={},
        cwd=agent_dir,
    )
    try:
        assert sum(1 for t in joined_post if t == "-F") == 1
        assert not any(t.startswith("--raw-field=body=") for t in joined_post)
        jp_text = Path(joined_post[joined_post.index("-F") + 1].removeprefix("body=@")).read_text(
            "utf-8"
        )
        assert jp_text.startswith("Authored\n\n")
        assert "codename=steady-relay-1a2b" in jp_text
    finally:
        for p in c_jp:
            p.unlink(missing_ok=True)

    # 3. Explicit `"body": null` in PATCH restores original attribution instead of clearing it!
    existing_issue = "Issue body\n\n<!-- agent-worktrees:source codename=steady-relay-1a2b -->\n"

    def issue_runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"body": existing_issue}), "")

    null_json = tmp_path / "patch-null.json"
    null_json.write_text(json.dumps({"body": None}), encoding="utf-8")
    patched_null, c_np = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["api", "-X", "PATCH", "repos/example/target-repo/issues/42", "--input", str(null_json)],
        env={},
        cwd=agent_dir,
        runner=issue_runner,
    )
    try:
        np_obj = json.loads(
            Path(patched_null[patched_null.index("--input") + 1]).read_text("utf-8")
        )
        assert (
            published_marker(np_obj["body"])
            == "<!-- agent-worktrees:source codename=steady-relay-1a2b -->"
        )
    finally:
        for p in c_np:
            p.unlink(missing_ok=True)

    # 4. Multi-issue description edits (`gh issue edit 41 42 --body ...`) fail closed!
    with pytest.raises(ValueError, match="multi-issue description edit"):
        auto_attribution.prepare_gh_invocation(
            "gh",
            "example/target-repo",
            ["issue", "edit", "41", "42", "--body", "Shared overwrite"],
            env={},
            cwd=agent_dir,
            runner=issue_runner,
        )

    # 5. Private slug on internal host never authorizes raw identifiers on github.com!
    cross_host_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="control-repo",
        repos={
            "control-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "control-anchor"),
                worktree_root=str(agent_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="github",
                    repository="internal/control-repo",
                    source_attribution=True,
                    source_attribution_configured=True,
                ),
            )
        },
    )
    pub_marker = auto_attribution.resolve_publication_marker(
        "internal/control-repo",
        target_host="github.com",
        cwd=agent_dir,
        config=cross_host_cfg,
    )
    assert "worktree=" not in pub_marker and "codename=steady-relay-1a2b" in pub_marker

    # 6. `AUTO_ATTRIBUTION_GUID` is registered in both killswitch registry files!
    repo_root = Path(__file__).resolve().parents[3]
    for rel in (
        "schemas/killswitch-registry.json",
        "worktree-manager/src/worktree_manager/data/killswitches.json",
    ):
        reg_doc = json.loads((repo_root / rel).read_text(encoding="utf-8"))
        guids = {entry["guid"] for entry in reg_doc["guids"]}
        assert auto_attribution.AUTO_ATTRIBUTION_GUID in guids

    # 7. Round 4: `-XPATCH`, `--input` priority over `-f` query params, global `-R` + `GH_REPO`,
    #    and provider-level anonymous (`attribution_mode='false'`) description update!
    from agent_worktrees import providers, tracking
    from agent_worktrees.providers import github_metadata

    pr_marker = (
        "<!-- agent-worktrees:source codename=bright-sprocket-3c4d root=steady-relay-1a2b -->"
    )

    def pr_runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"body": f"Orig\n\n{pr_marker}\n"}), ""
        )

    # 7a. `-XPATCH` joined method flag + `--input` prioritized over `-f body=query`!
    in_patch = tmp_path / "in-patch.json"
    in_patch.write_text(json.dumps({"body": "Updated via JSON input"}), encoding="utf-8")
    xpatch_args, c_xp = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "api",
            "repos/example/target-repo/pulls/16286",
            "-XPATCH",
            "-f",
            "body=query-param-untouched",
            "--input",
            str(in_patch),
        ],
        env={},
        cwd=agent_dir,
        runner=pr_runner,
    )
    try:
        assert "-f" in xpatch_args and "body=query-param-untouched" in xpatch_args
        xp_payload = json.loads(
            Path(xpatch_args[xpatch_args.index("--input") + 1]).read_text("utf-8")
        )
        assert published_marker(xp_payload["body"]) == pr_marker
    finally:
        for p in c_xp:
            p.unlink(missing_ok=True)

    # 7b. Global `-R` before subcommand and `GH_REPO` override credential target!
    glob_args, c_gl = auto_attribution.prepare_gh_invocation(
        "gh",
        "internal/control-repo",
        ["-R", "example/target-repo", "pr", "edit", "16286", "--body", "Via global -R"],
        env={},
        cwd=agent_dir,
        runner=pr_runner,
    )
    try:
        assert glob_args[:4] == ["-R", "example/target-repo", "pr", "edit"]
        gl_text = Path(glob_args[glob_args.index("--body-file") + 1]).read_text("utf-8")
        assert published_marker(gl_text) == pr_marker
    finally:
        for p in c_gl:
            p.unlink(missing_ok=True)

    gh_repo_args, c_gr = auto_attribution.prepare_gh_invocation(
        "gh",
        "internal/control-repo",
        ["pr", "comment", "16286", "--body", "Via GH_REPO"],
        env={"GH_REPO": "example/target-repo"},
        cwd=agent_dir,
    )
    try:
        gr_text = Path(gh_repo_args[gh_repo_args.index("--body-file") + 1]).read_text("utf-8")
        assert published_marker(gr_text) == pr_marker
    finally:
        for p in c_gr:
            p.unlink(missing_ok=True)

    # 7c. Provider-level anonymous PR (`attribution_mode='false'`) updates cleanly without marker!
    src_yaml = tmp_path / "tracking" / "target-repo" / "bright-sprocket-3c4d.yaml"
    rec = tracking.load_record(src_yaml)
    tracking.stamp_frozen_attribution(rec.prs[0], attribution=False, explicit=True)
    tracking.save_record(rec, src_yaml)
    assert (
        auto_attribution.resolve_fallback_marker("example/target-repo", pr_number=16286) is None
    )
    anon_pr: dict[str, object] = {
        "number": 16286,
        "base": {"repo": {"full_name": "example/target-repo"}},
        "state": "open",
        "merged": False,
        "draft": False,
        "title": "Anon PR",
        "body": "Initial anonymous body",
        "head": {"sha": "a" * 40},
    }

    def anon_gh_cli(args: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        if "PATCH" in args:
            anon_pr.update(json.loads(str(kw["input_text"])))
        return subprocess.CompletedProcess(
            args, 0, "HTTP/2 200\r\n\r\n" + json.dumps(anon_pr), ""
        )

    anon_upd = github_metadata.update(
        providers.get_provider("github"),
        "example/target-repo",
        16286,
        token="tok",
        description="Updated anonymous body",
        fallback_marker=lambda: auto_attribution.resolve_fallback_marker(
            "example/target-repo", pr_number=16286
        ),
        run=anon_gh_cli,
    )
    assert anon_upd["ok"] is True
    assert anon_pr["body"] == "Updated anonymous body"
    assert published_marker(str(anon_pr["body"])) is None

    # 8. Endpoint-scoped operation cache never leaks raw private attribution onto public hosts,
    #    and `cwd=None` (ordinary `run_repos_gh` calls, including bare-owner targets) discovers
    #    the local checkout's `remote.origin.url`!
    priv_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="control-repo",
        repos={
            "control-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "control-anchor"),
                worktree_root=str(agent_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="gitea",
                    api_base="https://git.internal.invalid",
                    repository="internal/control-repo",
                    source_attribution=True,
                    source_attribution_configured=True,
                ),
            )
        },
    )
    pub_same_slug_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="control-repo",
        repos={
            "control-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "control-anchor"),
                worktree_root=str(agent_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="github",
                    repository="internal/control-repo",
                    source_attribution=True,
                    source_attribution_configured=True,
                ),
            )
        },
    )
    monkeypatch.chdir(agent_dir)
    priv_stamped = auto_attribution.stamp_body_for_operation(
        "Cross-host retry test",
        "internal/control-repo",
        kind="comment",
        operation_id="op-cross-host",
        pr_number=1,
        config=priv_cfg,
    )
    assert "worktree=steady-relay-1a2b" in priv_stamped
    pub_stamped = auto_attribution.stamp_body_for_operation(
        "Cross-host retry test",
        "internal/control-repo",
        kind="comment",
        operation_id="op-cross-host",
        pr_number=1,
        config=pub_same_slug_cfg,
    )
    assert "worktree=" not in pub_stamped and "codename=steady-relay-1a2b" in pub_stamped

    subprocess.run(["git", "init", "-b", "main", str(source_dir)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(source_dir),
            "remote",
            "add",
            "origin",
            "https://github.com/example/target-repo.git",
        ],
        check=True,
    )
    rec = tracking.load_record(src_yaml)
    tracking.stamp_frozen_attribution(rec.prs[0], attribution="codename", explicit=True)
    tracking.save_record(rec, src_yaml)
    monkeypatch.chdir(source_dir)
    bare_owner_args, c_bo = auto_attribution.prepare_gh_invocation(
        "gh",
        "example",
        ["pr", "comment", "16286", "--body", "Bare owner from git cwd"],
        env={},
    )
    try:
        bo_path = Path(bare_owner_args[bare_owner_args.index("--body-file") + 1])
        bo_text = bo_path.read_text("utf-8")
        assert published_marker(bo_text) == pr_marker
    finally:
        for p in c_bo:
            p.unlink(missing_ok=True)


def test_round8_backtick_blocks_host_authority_short_opts_merge_base_and_withholding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_worktrees import pr_metadata, providers, root_chain, tracking

    agent_dir, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)
    untracked_dir = tmp_path / "untracked-r8"
    untracked_dir.mkdir()

    # 1. Unmatched backticks in separate paragraphs never protect a standalone raw marker!
    for sep in ("\n\n", "\n"):
        unmatched_paras = (
            f"Paragraph one with unmatched `backtick.{sep}"
            f"<!-- agent-worktrees:source worktree=secret-wt machine=secret-host -->{sep}"
            "Paragraph two with another `backtick.\n"
        )
        stamped_pub = auto_attribution.stamp_body(
            unmatched_paras, "other/public-repo", cwd=untracked_dir
        )
        assert "secret-wt" not in stamped_pub and "secret-host" not in stamped_pub
        assert "Paragraph one with unmatched `backtick." in stamped_pub
        assert "Paragraph two with another `backtick." in stamped_pub

    # 2. Internal/public slug+PR# collision via `pr_metadata.update_metadata` honors target host!
    src_yaml = tmp_path / "tracking" / "target-repo" / "bright-sprocket-3c4d.yaml"
    rec = tracking.load_record(src_yaml)
    rec.prs.append(
        tracking.PRRecord(
            number=42,
            state="open",
            branch="pr/internal-42",
            url="https://git.internal.invalid/shared/repo/pulls/42",
            provider="gitea",
            repo="shared/repo",
            attribution_mode="true",
            attribution_explicit=True,
        )
    )
    tracking.save_record(rec, src_yaml)
    pub_pr_state: dict[str, object] = {
        "number": 42,
        "base": {"repo": {"full_name": "shared/repo"}},
        "state": "open",
        "merged": False,
        "draft": False,
        "title": "Public PR",
        "body": "Unattributed public body",
        "head": {"sha": "b" * 40},
    }
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *a, **k: "tok")

    def capture_gh_meta(args: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        if "PATCH" in args:
            pub_pr_state.update(json.loads(str(kw["input_text"])))
        return subprocess.CompletedProcess(
            args, 0, "HTTP/2 200\r\n\r\n" + json.dumps(pub_pr_state), ""
        )

    monkeypatch.setattr(providers, "run_cli", capture_gh_meta)
    pub_only_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="target-repo",
        repos={
            "target-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "control-anchor"),
                worktree_root=str(source_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="gitea",
                    api_base="https://git.internal.invalid",
                    repository="internal/control-repo",
                    source_attribution=True,
                    source_attribution_configured=True,
                ),
            ),
            "public-github": cfg.RepoConfig(
                anchor=str(tmp_path / "pub-anchor"),
                worktree_root=str(source_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="github",
                    repository="shared/repo",
                    source_attribution="codename",
                    source_attribution_configured=True,
                ),
            ),
        },
    )
    monkeypatch.chdir(source_dir)
    upd_res = pr_metadata.update_metadata(
        pub_only_cfg, "shared/repo", 42, body="Rewritten public description"
    )
    assert upd_res["ok"] is True
    rewritten_pub = str(pub_pr_state["body"])
    assert "worktree=" not in rewritten_pub and "machine=" not in rewritten_pub
    assert "codename=bright-sprocket-3c4d" in rewritten_pub

    # 3. Joined short options (`-bUpdated`, `-Fbody.md`, `-b<raw>` comment) + API `--cache`/`-p`!
    expected_m = (
        "<!-- agent-worktrees:source codename=bright-sprocket-3c4d root=steady-relay-1a2b -->"
    )

    def edit_runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"body": f"Initial\n\n{expected_m}\n"}), ""
        )

    jb_args, c_jb = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["pr", "edit", "-bUpdated inline", "--", "16286"],
        env={},
        cwd=agent_dir,
        runner=edit_runner,
    )
    try:
        assert "-bUpdated inline" not in jb_args
        assert jb_args.index("--body-file") < jb_args.index("--")
        jb_txt = Path(jb_args[jb_args.index("--body-file") + 1]).read_text("utf-8")
        assert jb_txt.startswith("Updated inline\n\n") and published_marker(jb_txt) == expected_m
    finally:
        for p in c_jb:
            p.unlink(missing_ok=True)

    f_body = tmp_path / "joined-file.md"
    f_body.write_text("From joined -F file", encoding="utf-8")
    jf_args, c_jf = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["pr", "edit", "16286", f"-F{f_body}"],
        env={},
        cwd=agent_dir,
        runner=edit_runner,
    )
    try:
        assert f"-F{f_body}" not in jf_args
        jf_txt = Path(jf_args[jf_args.index("--body-file") + 1]).read_text("utf-8")
        assert jf_txt.startswith("From joined -F file\n\n")
        assert published_marker(jf_txt) == expected_m
    finally:
        for p in c_jf:
            p.unlink(missing_ok=True)

    jc_args, c_jc = auto_attribution.prepare_gh_invocation(
        "gh",
        "other/public-repo",
        ["pr", "comment", "9", "-bHi\n\n<!-- agent-worktrees:source worktree=leak -->"],
        env={},
        cwd=untracked_dir,
    )
    try:
        jc_txt = Path(jc_args[jc_args.index("--body-file") + 1]).read_text("utf-8")
        assert "worktree=leak" not in jc_txt
    finally:
        for p in c_jc:
            p.unlink(missing_ok=True)

    api_flag_args, c_af = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "api",
            "--cache",
            "1h",
            "-pmercy",
            "repos/example/target-repo/issues/16286/comments",
            "-f",
            "body=API comment",
        ],
        env={},
        cwd=agent_dir,
    )
    try:
        af_txt = Path(
            api_flag_args[api_flag_args.index("-F") + 1].removeprefix("body=@")
        ).read_text("utf-8")
        assert published_marker(af_txt) == expected_m
    finally:
        for p in c_af:
            p.unlink(missing_ok=True)

    # 4. Explicit `--head` unavailable locally refuses autofill; `branch.<cur>.gh-merge-base`
    #    is honored over `origin/HEAD`!
    fill_repo = source_dir
    subprocess.run(["git", "init", "-b", "main", str(fill_repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(fill_repo), "config", "user.email", "d@e.com"], check=True)
    subprocess.run(["git", "-C", str(fill_repo), "config", "user.name", "D"], check=True)
    (fill_repo / "a.txt").write_text("main\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(fill_repo), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(fill_repo), "commit", "-m", "Main base"], check=True)
    subprocess.run(
        ["git", "-C", str(fill_repo), "update-ref", "refs/remotes/origin/main", "HEAD"], check=True
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(fill_repo),
            "symbolic-ref",
            "refs/remotes/origin/HEAD",
            "refs/remotes/origin/main",
        ],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(fill_repo), "checkout", "-b", "dev"], check=True, capture_output=True
    )
    (fill_repo / "a.txt").write_text("dev\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(fill_repo), "commit", "-am", "Unrelated dev commit"], check=True
    )
    subprocess.run(
        ["git", "-C", str(fill_repo), "update-ref", "refs/remotes/origin/dev", "HEAD"], check=True
    )
    subprocess.run(
        ["git", "-C", str(fill_repo), "checkout", "-b", "feat-mb"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(fill_repo), "config", "branch.feat-mb.gh-merge-base", "dev"], check=True
    )
    (fill_repo / "a.txt").write_text("feat1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(fill_repo), "commit", "-am", "Feature one"], check=True)
    (fill_repo / "a.txt").write_text("feat2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(fill_repo), "commit", "-am", "Feature two"], check=True)

    rec = tracking.load_record(src_yaml)
    rec.worktree_path = str(fill_repo)
    tracking.save_record(rec, src_yaml)

    mb_args, c_mb = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["pr", "create", "--fill", "--title", "MB Title"],
        env={},
        cwd=fill_repo,
    )
    try:
        mb_body = Path(mb_args[mb_args.index("--body-file") + 1]).read_text("utf-8")
        assert "Unrelated dev commit" not in mb_body
        assert "- Feature one\n- Feature two" in mb_body
    finally:
        for p in c_mb:
            p.unlink(missing_ok=True)

    with pytest.raises(ValueError, match="unavailable locally"):
        auto_attribution.prepare_gh_invocation(
            "gh",
            "example/target-repo",
            ["pr", "create", "--fill", "--title", "Bad Head", "--head", "missing-remote-branch"],
            env={},
            cwd=fill_repo,
        )

    # 5. Frozen root withholding (`root_codename: null`) is never overridden by `agent_rec`
    #    fallback after a policy change!
    monkeypatch.setattr(root_chain, "resolve_root_codename", lambda *a, **k: None)
    withheld_root_marker = auto_attribution.resolve_publication_marker(
        "example/target-repo", cwd=fill_repo
    )
    assert "codename=bright-sprocket-3c4d" in withheld_root_marker
    assert "root=" not in withheld_root_marker




