"""Strictly typed tests for automatic PR/issue/comment source+agent-worktree attribution."""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
import subprocess
from pathlib import Path

import pytest

from agent_worktrees import auto_attribution, identity_marker, pr_author_cli, projects_registry, repos, tracking
from agent_worktrees import config as cfg
from agent_worktrees.providers.attribution import BranchLeakError, validate_effective_head
from agent_worktrees.providers.attribution_body import (
    published_marker,
    restore_or_preserve_description,
)


def _setup_agent_and_source_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    """Create controlling ('control-repo') and child source ('target-repo') worktrees."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("AGENT_HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    agent_wt_dir = tmp_path / "worktrees" / "control-repo" / "steady-relay-1a2b"
    source_wt_dir = tmp_path / "worktrees" / "target-repo" / "bright-sprocket-3c4d"
    agent_wt_dir.mkdir(parents=True)
    source_wt_dir.mkdir(parents=True)

    control_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="control-repo",
        repos={
            "control-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "control-anchor"),
                worktree_root=str(agent_wt_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="gitea",
                    repository="internal/control-repo",
                    source_attribution="codename",
                    source_attribution_configured=True,
                ),
            )
        },
    )
    target_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="target-repo",
        repos={
            "target-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "target-anchor"),
                worktree_root=str(source_wt_dir.parent),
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

    agent_track = tmp_path / "tracking" / "control-repo"
    source_track = tmp_path / "tracking" / "target-repo"
    agent_track.mkdir(parents=True)
    source_track.mkdir(parents=True)

    agent_rec = tracking.WorktreeRecord(
        worktree_id="steady-relay-1a2b",
        branch="worktree/steady-relay-1a2b",
        worktree_path=str(agent_wt_dir),
        repo="control-repo",
        machine="test-host",
        platform="linux",
        started_at="2026-12-12T20:00:00",
        last_resumed_at="2026-12-12T20:00:00",
        resume_count=0,
        title=None,
        status="active",
        completed_at=None,
        codename="steady-relay",
        codename_source="built-in",
        creation_nonce="1111222233334444",
    )
    agent_rec.resources.append(
        tracking.ResourceClaim(
            kind="worktree",
            ref="test-host/target-repo/bright-sprocket-3c4d",
            state="active",
        )
    )
    tracking.save_record(agent_rec, agent_track / "steady-relay-1a2b.yaml")

    source_rec = tracking.WorktreeRecord(
        worktree_id="bright-sprocket-3c4d",
        branch="worktree/bright-sprocket-3c4d",
        worktree_path=str(source_wt_dir),
        repo="target-repo",
        machine="test-host",
        platform="linux",
        started_at="2026-12-12T20:05:00",
        last_resumed_at="2026-12-12T20:05:00",
        resume_count=0,
        title=None,
        status="active",
        completed_at=None,
        codename="bright-sprocket",
        codename_source="built-in",
        creation_nonce="5555666677778888",
        owner_ref="test-host/control-repo/steady-relay-1a2b",
    )
    source_rec.prs.append(
        tracking.PRRecord(
            number=16286,
            repo="example/target-repo",
            branch="pr/fix-wheel-2e77",
            state="open",
            provider="github",
        )
    )
    tracking.save_record(source_rec, source_track / "bright-sprocket-3c4d.yaml")

    def fake_tracking_dir(project: str | None = None) -> Path:
        return source_track if project == "target-repo" else agent_track

    def fake_project_dir(project: str | None = None) -> Path:
        p = tmp_path / "proj" / (project or "control-repo")
        (p / "worktrees").mkdir(parents=True, exist_ok=True)
        src = source_track if project == "target-repo" else agent_track
        for f in src.glob("*.yaml"):
            dest = p / "worktrees" / f.name
            if not dest.exists():
                dest.write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
        return p

    def fake_load_project_cfg(project: str | None = None) -> cfg.Config:
        return target_cfg if project == "target-repo" else control_cfg

    reg = repos.ReposRegistry(
        repos={
            "target-repo": repos.RepoEntry(
                name="target-repo",
                paths={"linux": str(tmp_path / "target-anchor")},
                remote="https://github.com/example/target-repo.git",
                visibility="public",
            ),
            "control-repo": repos.RepoEntry(
                name="control-repo",
                paths={"linux": str(tmp_path / "control-anchor")},
                remote="https://git.internal.invalid/internal/control-repo.git",
                visibility="private",
            ),
        }
    )

    monkeypatch.setattr(cfg, "tracking_dir", fake_tracking_dir)
    monkeypatch.setattr(cfg, "project_dir", fake_project_dir)
    monkeypatch.setattr(cfg, "load_project_config", fake_load_project_cfg)
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: control_cfg)
    monkeypatch.setattr(repos, "read_registry", lambda **k: reg)
    return agent_wt_dir, source_wt_dir


def test_restore_or_preserve_description_repairs_omitted_and_mangled_markers() -> None:
    valid = "<!-- agent-worktrees:source codename=bright-sprocket-3c4d root=steady-relay-1a2b -->"

    # 1. Omitted marker on description rewrite puts original back automatically.
    rebuilt = restore_or_preserve_description(f"Old summary\n\n{valid}\n", "New summary")
    assert published_marker(rebuilt) == valid
    assert rebuilt.startswith("New summary\n\n")

    # 2. PowerShell-mangled / line-wrapped marker in requested body is stripped and repaired!
    mangled = (
        "New summary\n\n"
        "<!-- agent-worktrees:source codename=bright-sprocket-3c4d\n"
        "root=steady-relay-1a2b enc=MANGLED SPACE BROKEN -->\n"
    )
    repaired = restore_or_preserve_description(f"Old summary\n\n{valid}\n", mangled)
    assert published_marker(repaired) == valid
    assert "MANGLED SPACE" not in repaired

    # 3. Remote PR that already lost its marker is repaired via fallback_marker!
    recovered = restore_or_preserve_description(
        "Summary that lost attribution earlier",
        "Clean updated summary",
        fallback_marker=valid,
    )
    assert published_marker(recovered) == valid

    # 4. Literal Markdown examples in code fences and backticks are preserved intact.
    with_examples = (
        "Docs:\n"
        "- Inline `<!-- agent-worktrees:source codename=example-only -->`\n\n"
        "```markdown\n<!-- agent-worktrees:source codename=fenced-example -->\n```\n"
    )
    composed = restore_or_preserve_description(f"Before\n\n{valid}\n", with_examples)
    assert published_marker(composed) == valid
    assert "`<!-- agent-worktrees:source codename=example-only -->`" in composed
    assert "codename=fenced-example" in composed


@pytest.mark.parametrize(
    ("mode", "error"),
    [
        ("implicit", None),
        ("explicit", None),
        ("unmanaged", "no managed worktree record"),
        ("ambiguous", "no managed worktree record"),
        ("conflicting-anchor", "no managed worktree record"),
        ("conflicting-anchor-forms", "no managed worktree record"),
        ("malformed-git-marker", "no managed worktree record"),
        ("anonymous-malformed-git-marker", None),
        ("malformed-anchor", "no managed worktree record"),
        ("anonymous-malformed-anchor", None),
        ("missing-key", "no shared identity key"),
    ],
)
def test_gh_issue_create_binds_source_project_from_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, error: str | None,
) -> None:
    agent_cwd, _ = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)
    if mode == "unmanaged":
        agent_cwd = tmp_path / "unmanaged"
        agent_cwd.mkdir()
    common = tmp_path / "control-anchor" / ".git"
    git_dir = common / "worktrees" / "issuer"
    git_dir.mkdir(parents=True)
    (git_dir / "commondir").write_text("../..\n", encoding="utf-8")
    git_marker = "invalid\n" if mode.endswith("malformed-git-marker") else f"gitdir: {git_dir.as_posix()}\n"
    (agent_cwd / ".git").write_text(git_marker, encoding="utf-8")
    if mode in {"ambiguous", "conflicting-anchor-forms"}:
        registry = repos.read_registry()
        owners = ("producer-one", "producer-two") if mode == "ambiguous" else ("producer-one",)
        for owner in owners:
            registry.repos[owner] = repos.RepoEntry(name=owner, paths={"linux": str(common)})
    if mode == "conflicting-anchor":
        monkeypatch.setattr(projects_registry, "read_projects_registry", lambda *a, **k: {
            "projects": {"control-repo": {"anchor": str(tmp_path / "different-anchor")}},
        })
    if mode.endswith("malformed-anchor"):
        monkeypatch.setattr(projects_registry, "read_projects_registry", lambda *a, **k: {
            "projects": {"control-repo": {"anchor": 123}},
        })
    if mode != "explicit":
        def no_project(*args: object, **kwargs: object) -> cfg.Config:
            raise RuntimeError("no active project in repos gh")

        monkeypatch.setattr(cfg, "load_config", no_project)
    if mode.startswith("anonymous-"):
        read_project = cfg.load_project_config

        def anonymous_destination(name: str) -> cfg.Config:
            config = read_project(name)
            if name != "target-repo":
                return config
            repo = config.default_repo
            return replace(config, repos={name: replace(repo, pr=replace(repo.pr, source_attribution=False))})

        monkeypatch.setattr(cfg, "load_project_config", anonymous_destination)
    monkeypatch.setattr(cfg, "detect_platform", lambda: "linux")
    monkeypatch.setattr(identity_marker, "load_identity_key", lambda: None if mode == "missing-key" else b"k" * 32)
    monkeypatch.setenv("AGENT_WORKTREES_REQUIRE_ENCRYPTED_IDENTITY", "1")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    cwd = agent_cwd
    env = {"GH_HOST": "github.com", "GH_REPO": "example/target-repo"}
    argv = ["issue", "create", "--title=Example issue", "--body=Example body"]

    def no_gh(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        pytest.fail("issue-create preparation must not execute gh")

    if error is not None:
        with pytest.raises(ValueError, match=error):
            auto_attribution.prepare_gh_invocation("gh", "example/target-repo", argv, env=env, cwd=cwd, runner=no_gh)
        return
    prepared, files = auto_attribution.prepare_gh_invocation(
        "gh", "example/target-repo", argv, env=env, cwd=cwd, runner=no_gh,
    )
    assert prepared[:2] == ["issue", "create"]
    assert env["GH_REPO"] == "example/target-repo"
    assert len(files) == 1
    marker = published_marker(files[0].read_text(encoding="utf-8"))
    if mode.startswith("anonymous-"):
        assert marker is None
        return
    assert marker and "codename=steady-relay-1a2b" in marker and "enc=" in marker
    assert "machine=" not in marker and "worktree=" not in marker


@pytest.mark.parametrize(
    ("worktree_id", "codename", "source", "allowed"),
    [
        ("steady-relay-1a2b", "steady-relay", "built-in", True),
        ("steady-relay-1a2b", "steady-relay", "custom", False),
        ("steady-relay-1a2b", "other-alias", "built-in", False),
        ("example-host-win-20260101-120000-1a2b", "example-host-win-20260101-120000", "built-in", False),
    ],
)
def test_branch_allows_only_public_worktree_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    worktree_id: str, codename: str, source: str, allowed: bool,
) -> None:
    _setup_agent_and_source_worktrees(tmp_path, monkeypatch)
    record = tracking.load_record_by_id("steady-relay-1a2b", tracking_path=cfg.tracking_dir("control-repo"))
    assert record is not None
    record = replace(record, worktree_id=worktree_id, codename=codename, codename_source=source)

    def validate() -> None:
        validate_effective_head(
            f"pr/{worktree_id}", worktree_id=worktree_id, machine="example-host",
            source_attribution="codename", record=record,
        )

    if allowed:
        validate()
    else:
        with pytest.raises(BranchLeakError, match="raw worktree id"):
            validate()


def test_repos_gh_stamps_pr_create_edit_issue_create_edit_and_comments_from_both_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)

    remote_pr_body = (
        "Initial PR\n\n"
        "<!-- agent-worktrees:source codename=bright-sprocket-3c4d root=steady-relay-1a2b -->\n"
    )
    remote_issue_body = "Initial issue without marker"

    def fake_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[-1] == "repos/example/target-repo/pulls/16286":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"body": remote_pr_body}), "")
        if cmd[-1] == "repos/example/target-repo/issues/42":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"body": remote_issue_body}), "")
        raise AssertionError(f"Unexpected runner call: {cmd}")

    expected_both = (
        "<!-- agent-worktrees:source codename=bright-sprocket-3c4d root=steady-relay-1a2b -->"
    )
    # A. From controlling AGENT worktree (`steady-relay-1a2b`):
    # 1) Rewriting PR #16286 description (`gh pr edit`) with a mangled marker restores both!
    broken_file = tmp_path / "broken.md"
    broken_file.write_text(
        "Updated body\n\n<!-- agent-worktrees:source codename=broken enc=bad token -->\n",
        encoding="utf-8",
    )
    args_edit, cleanups = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["pr", "edit", "16286", "--repo", "example/target-repo", "--body-file", str(broken_file)],
        env={},
        cwd=agent_dir,
        runner=fake_runner,
    )
    try:
        idx = args_edit.index("--body-file")
        rewritten_text = Path(args_edit[idx + 1]).read_text(encoding="utf-8")
        assert published_marker(rewritten_text) == expected_both
        assert "enc=bad" not in rewritten_text
    finally:
        for p in cleanups:
            p.unlink(missing_ok=True)

    # 2) Body-less `gh issue create --title ...` passes through unchanged (preserving interactive
    #    prompts/templates), while explicit `--body ""` stamps `steady-relay-1a2b`!
    passthrough_issue, c_pt = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["issue", "create", "--title", "Track follow-up bug"],
        env={},
        cwd=agent_dir,
        runner=fake_runner,
    )
    assert passthrough_issue == ["issue", "create", "--title", "Track follow-up bug"]
    assert c_pt == []

    args_issue, cleanups = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["issue", "create", "--title", "Track follow-up bug", "--body", ""],
        env={},
        cwd=agent_dir,
        runner=fake_runner,
    )
    try:
        idx = args_issue.index("--body-file")
        issue_text = Path(args_issue[idx + 1]).read_text(encoding="utf-8")
        assert (
            published_marker(issue_text)
            == "<!-- agent-worktrees:source codename=steady-relay-1a2b -->"
        )
    finally:
        for p in cleanups:
            p.unlink(missing_ok=True)

    # 3) Editing an issue (`gh issue edit 42 --body ...`) puts missing attribution back!
    args_iedit, cleanups = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["issue", "edit", "42", "--body", "Refined issue scope"],
        env={},
        cwd=agent_dir,
        runner=fake_runner,
    )
    try:
        idx = args_iedit.index("--body-file")
        iedit_text = Path(args_iedit[idx + 1]).read_text(encoding="utf-8")
        assert (
            published_marker(iedit_text)
            == "<!-- agent-worktrees:source codename=steady-relay-1a2b -->"
        )
    finally:
        for p in cleanups:
            p.unlink(missing_ok=True)

    # 4) Issue comment (`gh issue comment`) and PR comment (`gh pr comment`)!
    args_ic, cleanups = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["issue", "comment", "42", "--body", "Investigating root cause."],
        env={},
        cwd=agent_dir,
        runner=fake_runner,
    )
    try:
        ic_text = Path(args_ic[args_ic.index("--body-file") + 1]).read_text(encoding="utf-8")
        assert (
            published_marker(ic_text)
            == "<!-- agent-worktrees:source codename=steady-relay-1a2b -->"
        )
    finally:
        for p in cleanups:
            p.unlink(missing_ok=True)

    args_pc, cleanups = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["pr", "comment", "16286", "--body", "Addressed review notes."],
        env={},
        cwd=agent_dir,
        runner=fake_runner,
    )
    try:
        pc_text = Path(args_pc[args_pc.index("--body-file") + 1]).read_text(encoding="utf-8")
        assert published_marker(pc_text) == expected_both
    finally:
        for p in cleanups:
            p.unlink(missing_ok=True)

    # 5) Inline PR review reply via `gh api repos/.../pulls/16286/comments/99/replies -f body=...`!
    args_api, cleanups = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "api",
            "repos/example/target-repo/pulls/16286/comments/99/replies",
            "-f",
            "body=Fixed in latest push.",
        ],
        env={},
        cwd=agent_dir,
        runner=fake_runner,
    )
    try:
        spec = args_api[args_api.index("-F") + 1]
        assert spec.startswith("body=@")
        reply_text = Path(spec[len("body=@") :]).read_text(encoding="utf-8")
        assert published_marker(reply_text) == expected_both
    finally:
        for p in cleanups:
            p.unlink(missing_ok=True)

    # B. From child SOURCE worktree (`bright-sprocket-3c4d`): `gh pr create` stamps both!
    monkeypatch.setattr(
        cfg,
        "load_config",
        lambda *a, **k: cfg.load_project_config("target-repo"),
    )
    args_create, cleanups = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["pr", "create", "--title", "Fix wheel", "--body", "Summary of fix"],
        env={},
        cwd=source_dir,
        runner=fake_runner,
    )
    try:
        pr_text = Path(args_create[args_create.index("--body-file") + 1]).read_text(
            encoding="utf-8"
        )
        assert published_marker(pr_text) == expected_both
    finally:
        for p in cleanups:
            p.unlink(missing_ok=True)


def test_native_pr_author_comment_stamps_source_and_agent_worktree_and_killswitch_reverts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_worktrees import pr_author_feedback, pr_cli

    agent_dir, _ = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)
    monkeypatch.chdir(agent_dir)
    monkeypatch.setattr(pr_cli, "require_claimant_worktree", lambda *_: ("steady-relay-1a2b", ""))

    posted_bodies: list[str] = []

    def fake_post(
        config: cfg.Config,
        repo: str,
        number: int,
        *,
        expected_head: str,
        operation_id: str,
        body: str,
    ) -> dict[str, object]:
        posted_bodies.append(body)
        return {"ok": True, "body": body}

    monkeypatch.setattr(pr_author_feedback, "post_comment", fake_post)

    ns = argparse.Namespace(
        repo="example/target-repo",
        number=16286,
        expected_head="a" * 40,
        operation_id="op-1",
        body="Ready for re-review.",
        body_file=None,
        config=None,
        json=True,
    )
    assert pr_author_cli.cmd_comment(ns) == 0
    capsys.readouterr()
    assert len(posted_bodies) == 1
    assert (
        published_marker(posted_bodies[0])
        == "<!-- agent-worktrees:source codename=bright-sprocket-3c4d root=steady-relay-1a2b -->"
    )

    # Tripping AUTO_ATTRIBUTION_GUID reverts automatic comment stamping in <1s.
    monkeypatch.setenv("CE_KILLSWITCH", auto_attribution.AUTO_ATTRIBUTION_GUID)
    assert pr_author_cli.cmd_comment(ns) == 0
    capsys.readouterr()
    assert posted_bodies[-1] == "Ready for re-review."


def test_internal_raw_mode_and_reused_open_pr_metadata_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_worktrees import pr_metadata

    agent_dir, _ = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)
    monkeypatch.chdir(agent_dir)

    # 1. Internal raw mode (`source_attribution=True` on non-public child repo):
    #    - Controller with `source_attribution="codename"` (default `control_cfg`) and a
    #      codename distinct from its raw `worktree_id` does NOT disclose `agent_worktree=`.
    #    - Controller with its own `source_attribution=True` opt-in includes `agent_worktree=`.
    for y in tmp_path.rglob("steady-relay-1a2b.yaml"):
        ctrl_rec = tracking.load_record(y)
        ctrl_rec.codename = "public-controller-alias"
        ctrl_rec.codename_source = "custom"
        tracking.save_record(ctrl_rec, y)
    internal_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="target-repo",
        repos={
            "target-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "target-anchor"),
                worktree_root=str(tmp_path / "worktrees" / "target-repo"),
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
    codename_ctrl_marker = auto_attribution.resolve_publication_marker(
        "example/target-repo",
        pr_number=16286,
        head_sha="b" * 40,
        cwd=agent_dir,
        config=internal_cfg,
        visibility="internal",
    )
    assert "worktree=bright-sprocket-3c4d" in codename_ctrl_marker
    assert "agent_worktree=" not in codename_ctrl_marker
    assert "steady-relay-1a2b" not in codename_ctrl_marker

    raw_control_cfg = cfg.Config(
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
                    repository="internal/control-repo",
                    source_attribution=True,
                    source_attribution_configured=True,
                ),
            )
        },
    )
    monkeypatch.setattr(
        cfg,
        "load_project_config",
        lambda project=None: internal_cfg if project == "target-repo" else raw_control_cfg,
    )
    raw_marker = auto_attribution.resolve_publication_marker(
        "example/target-repo",
        pr_number=16286,
        head_sha="b" * 40,
        cwd=agent_dir,
        config=internal_cfg,
        visibility="internal",
    )
    assert published_marker(raw_marker) == raw_marker
    assert "worktree=bright-sprocket-3c4d" in raw_marker
    assert "agent_worktree=steady-relay-1a2b" in raw_marker

    # 2. `sync_reused_pr_metadata` updates an already-open PR and restores attribution.
    synced: list[tuple[str, int, str | None, str | None]] = []

    def fake_update_meta(
        config: cfg.Config,
        repo: str,
        number: int,
        *,
        title: str | None = None,
        body: str | None = None,
        reviewers: tuple[str, ...] = (),
        work_items: tuple[str | int, ...] = (),
        publication_origin: str | None = None,
        publication_labels: tuple[str, ...] = (),
    ) -> dict[str, object]:
        synced.append((repo, number, title, body))
        return {"ok": True}

    monkeypatch.setattr(pr_metadata, "update_metadata", fake_update_meta)
    res_dict: dict[str, object] = {"number": 16286, "repo": "example/target-repo"}
    auto_attribution.sync_reused_pr_metadata(
        cfg.load_config(), res_dict, title="Updated title", body="Updated description"
    )
    assert synced == [("example/target-repo", 16286, "Updated title", "Updated description")]
    assert res_dict["metadata_update"] == {"ok": True}

    # Tripping AUTO_ATTRIBUTION_GUID disables sync_reused_pr_metadata immediately.
    monkeypatch.setenv("CE_KILLSWITCH", auto_attribution.AUTO_ATTRIBUTION_GUID)
    res_disabled: dict[str, object] = {"number": 16286, "repo": "example/target-repo"}
    auto_attribution.sync_reused_pr_metadata(
        cfg.load_config(), res_disabled, title="Ignored", body="Ignored"
    )
    assert "metadata_update" not in res_disabled


def test_security_and_fail_closed_invariants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import sys

    from agent_worktrees import identity_marker, providers, root_chain
    from agent_worktrees.providers import github_metadata

    agent_dir, _ = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)

    # 1. Custom non-github.com api_base on a public repo NEVER emits raw identifiers.
    pub_custom_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="target-repo",
        repos={
            "target-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "target-anchor"),
                worktree_root=str(tmp_path / "worktrees" / "target-repo"),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="gitea",
                    api_base="https://gitea.public-example.invalid",
                    repository="example/target-repo",
                    source_attribution=True,
                    source_attribution_configured=True,
                ),
            )
        },
    )
    safe_marker = auto_attribution.resolve_publication_marker(
        "example/target-repo", pr_number=16286, cwd=agent_dir, config=pub_custom_cfg
    )
    assert "codename=bright-sprocket-3c4d" in safe_marker
    assert "worktree=" not in safe_marker and "machine=" not in safe_marker

    # 2. Foreign-machine owner_ref / child claim is never resolved from local records.
    src_yaml = tmp_path / "tracking" / "target-repo" / "bright-sprocket-3c4d.yaml"
    rec = tracking.load_record(src_yaml)
    rec.owner_ref = "other-host/control-repo/steady-relay-1a2b"
    tracking.save_record(rec, src_yaml)
    foreign_marker = auto_attribution.resolve_publication_marker(
        "example/target-repo", pr_number=16286, cwd=tmp_path / "outside"
    )
    assert foreign_marker == "<!-- agent-worktrees:source codename=bright-sprocket-3c4d -->"

    # 3. Raw marker copied into a comment targeting a public repo is sanitized to codename!
    leaked_comment = (
        "Copied note\n\n"
        "<!-- agent-worktrees:source worktree=secret-wt machine=secret-host session=s1 -->\n"
    )
    sanitized = auto_attribution.stamp_body(
        leaked_comment, "example/target-repo", pr_number=16286, cwd=agent_dir
    )
    assert "secret-wt" not in sanitized and "secret-host" not in sanitized
    assert "codename=bright-sprocket-3c4d" in sanitized

    # 4. Frozen `--no-attribution` (`attribution_mode='false'`) is honored on updates!
    rec = tracking.load_record(src_yaml)
    tracking.stamp_frozen_attribution(rec.prs[0], attribution=False, explicit=True)
    tracking.save_record(rec, src_yaml)
    assert (
        auto_attribution.resolve_publication_marker(
            "example/target-repo", pr_number=16286, cwd=agent_dir
        )
        == ""
    )
    rec = tracking.load_record(src_yaml)
    tracking.stamp_frozen_attribution(rec.prs[0], attribution="codename", explicit=True)
    tracking.save_record(rec, src_yaml)

    # 5. Required encryption failure refuses new markers while preserving valid remote markers.
    monkeypatch.setattr(identity_marker, "is_encrypted_identity_required", lambda: True)
    monkeypatch.setattr(identity_marker, "identity_marker_field_for_record", lambda *a, **k: None)
    with pytest.raises(ValueError, match="Encrypted PR attribution is required"):
        auto_attribution.resolve_publication_marker(
            "example/target-repo", pr_number=16286, cwd=agent_dir
        )
    # Existing valid remote marker is preserved WITHOUT calling fallback generator!
    existing_valid = "<!-- agent-worktrees:source codename=bright-sprocket-3c4d -->"
    assert (
        restore_or_preserve_description(
            f"Before\n\n{existing_valid}\n",
            "After",
            fallback_marker=lambda: (_ for _ in ()).throw(AssertionError("must not regenerate")),
        )
        == f"After\n\n{existing_valid}\n"
    )
    monkeypatch.setattr(identity_marker, "is_encrypted_identity_required", lambda: False)

    # 6. Failed pre-read on `gh pr edit` refuses write instead of overwriting provenance!
    def failing_runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, "", "HTTP 502")

    with pytest.raises(ValueError, match="refusing write"):
        auto_attribution.prepare_gh_invocation(
            "gh",
            "example/target-repo",
            ["pr", "edit", "16286", "--body", "New text"],
            env={},
            cwd=agent_dir,
            runner=failing_runner,
        )

    # 7. Unsupported `gh api` endpoint does NOT consume `stdin` (`body=@-`), while `--input -` on
    #    supported `POST repos/.../pulls` extracts `head` and transforms `body`!
    fake_stdin = io.TextIOWrapper(
        io.BytesIO(b'{"title":"T","head":"pr/fix-wheel-2e77","body":"Hello"}'),
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "stdin", fake_stdin)
    passthru, c_empty = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["api", "repos/example/target-repo/commits/abc/comments", "-F", "body=@-"],
        env={},
        cwd=agent_dir,
    )
    assert passthru[-1] == "body=@-" and c_empty == []
    # stdin is still unread and intact for the supported `--input -` call below!
    api_in, cleanups = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["api", "repos/example/target-repo/pulls", "--input", "-"],
        env={},
        cwd=agent_dir,
    )
    try:
        transformed = json.loads(
            Path(api_in[api_in.index("--input") + 1]).read_text(encoding="utf-8")
        )
        assert "codename=bright-sprocket-3c4d" in transformed["body"]
    finally:
        for p in cleanups:
            p.unlink(missing_ok=True)

    # 8. Nested list/tab/fence/quote literal examples stay intact, and malformed remote PR marker
    #    is repaired cleanly through `github_metadata.update`!
    for ex in (
        "\t<!-- agent-worktrees:source codename=tab-code -->\n",
        "- ```\n  <!-- agent-worktrees:source codename=list-fence -->\n  ```\n",
        "1. > <!-- agent-worktrees:source codename=list-quote -->\n",
        "> - <!-- agent-worktrees:source codename=quote-list -->\n",
    ):
        kept = restore_or_preserve_description(f"Old\n\n{existing_valid}\n", ex)
        assert ex in kept and published_marker(kept) == existing_valid

    pr_state: dict[str, object] = {
        "number": 7,
        "base": {"repo": {"full_name": "example/target-repo"}},
        "state": "open",
        "merged": False,
        "draft": False,
        "title": "T",
        "body": "Broken\n\n<!-- agent-worktrees:source codename=bad enc=not base64 -->",
        "head": {"sha": "a" * 40},
    }

    def gh_meta_cli(args: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        if "PATCH" in args:
            pr_state.update(json.loads(str(kw["input_text"])))
        return subprocess.CompletedProcess(
            args, 0, "HTTP/2 200\r\n\r\n" + json.dumps(pr_state), ""
        )

    upd = github_metadata.update(
        providers.get_provider("github"),
        "example/target-repo",
        7,
        token="tok",
        description="Repaired body",
        fallback_marker=existing_valid,
        run=gh_meta_cli,
    )
    assert upd["ok"] is True
    assert published_marker(str(pr_state["body"])) == existing_valid

    # 9. `stamp_body_for_operation` reuses ciphertext across retries of same operation_id!
    counter = {"n": 0}

    def fake_enc(*a: object, **k: object) -> str:
        counter["n"] += 1
        import base64

        return base64.b64encode(b"AWI1" + f"{counter['n']:028d}".encode("ascii")).decode("ascii")

    monkeypatch.setattr(root_chain, "_identity_field_for_marker", fake_enc)
    s1 = auto_attribution.stamp_body_for_operation(
        "Comment text",
        "example/target-repo",
        kind="comment",
        operation_id="op-retry",
        pr_number=16286,
    )
    s2 = auto_attribution.stamp_body_for_operation(
        "Comment text",
        "example/target-repo",
        kind="comment",
        operation_id="op-retry",
        pr_number=16286,
    )
    assert s1 == s2 and counter["n"] == 1

