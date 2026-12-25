"""Intentional rewrites through the public push-changes contract."""

from collections.abc import Callable, Iterator
from dataclasses import replace
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, NoReturn, cast

import pytest

from agent_procutil import no_window_kwargs
from agent_worktrees import __main__ as cli
from agent_worktrees import config as cfg
from agent_worktrees import finalize, finalize_cli, git_ops, hooks, pr_authority, pr_ops, pr_publish, pr_rewrite, pr_state_cli, tracking
from agent_worktrees.providers.base import PullResult

pytestmark = [
    pytest.mark.contract("agent_worktrees.pr_publish.explicit_rewrite"),
    pytest.mark.timeout(120),
]

PRRepo = tuple[cfg.Config, str, Path, Path]
RebasedPRRepo = tuple[cfg.Config, str, Path, Path, str]


def git(*args: str, cwd: Path) -> str:
    if Path(cwd).name.endswith(".git"):
        args = ("--git-dir", str(cwd), *args)
    return git_ops.git(*args, cwd=str(cwd)).stdout.strip()


def record_for(wid: str) -> tracking.WorktreeRecord:
    return tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml")


def tracked_pr(record: tracking.WorktreeRecord) -> tracking.PRRecord:
    pr = record.pr
    assert pr is not None
    return pr


@pytest.mark.parametrize("native", ["active", "completed", "abandoned"])
def test_persisted_native_pr_state_remains_truthful_and_live(pr_repo: PRRepo, native: str) -> None:
    _config, wid, _wt, _remote = pr_repo
    path = cfg.tracking_dir() / f"{wid}.yaml"
    record = record_for(wid)
    record.prs = [tracking.PRRecord(state=native, branch="pr/legacy", provider="azure-devops")]
    tracking.save_record(record)
    before = path.read_bytes()
    loaded = record_for(wid)
    assert tracked_pr(loaded).state == native
    assert loaded.has_live_pr() is (native == "active")
    assert path.read_bytes() == before


def test_existing_active_pr_can_refresh_ownership_and_rewrite(
    pr_repo: PRRepo, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, wid, wt, remote = pr_repo
    assert pr_ops.create_pr(wid, config, title="Legacy publication")["success"]
    record = record_for(wid)
    pr = tracked_pr(record)
    old = pr.head_sha
    pr.state = "active"
    pr.provider = ""
    pr.rewrite_owner = ""
    tracking.save_record(record)
    assert record_for(wid).has_live_pr()
    result = pr_ops.create_pr(wid, config, title="Legacy publication")
    assert result["success"] and result["rerun"]
    record = record_for(wid)
    pr = tracked_pr(record)
    assert pr.provider == config.default_repo.pr.provider
    pr.number = 42
    tracking.save_record(record)
    monkeypatch.setattr(pr_rewrite, "observe_pr", lambda *a: PullResult(head_sha=old))
    monkeypatch.setattr(pr_ops, "refresh_head_observation", lambda *a: "")
    monkeypatch.setattr(pr_ops, "refresh_source_attribution", lambda *a: "")
    (wt / "feedback.txt").write_text("legacy PR feedback\n")
    git("add", "feedback.txt", cwd=wt)
    git("commit", "-m", "legacy feedback", cwd=wt)
    assert finalize.push_changes(wid, config, rewrite_pr=True)
    assert git("rev-parse", pr.branch, cwd=remote) == git("rev-parse", "HEAD", cwd=wt)


def test_explicit_rewrite_threads_configured_lock_deadlines(
    rebased_refspec_pr_repo: RebasedPRRepo, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import publication_deadline

    config, wid, wt, _remote, _old = rebased_refspec_pr_repo
    repo = replace(config.default_repo, pr=replace(config.default_repo.pr, push_timeout_seconds=600))
    config = replace(config, repos={config.repo_name: repo})
    calls: list[tuple[str, dict[str, object]]] = []

    @contextlib.contextmanager
    def authority(**kwargs: object) -> Iterator[None]:
        calls.append(("authority", kwargs))
        yield

    @contextlib.contextmanager
    def publish(cwd: str, **kwargs: object) -> Iterator[None]:
        calls.append(("publish", kwargs))
        yield

    @contextlib.contextmanager
    def metadata(worktree_id: str, **kwargs: object) -> Iterator[None]:
        calls.append(("metadata", kwargs))
        yield

    monkeypatch.setattr(pr_authority, "guard", authority)
    monkeypatch.setattr(pr_publish, "publish_lock", publish)
    monkeypatch.setattr(pr_publish, "metadata_lock", metadata)
    assert finalize.push_changes(wid, config, rewrite_pr=True, dry_run=True)
    wait = publication_deadline.lock_wait(600)
    assert ("authority", {"timeout": wait}) in calls
    assert ("publish", {"push_timeout_seconds": 600}) in calls
    assert ("metadata", {"project": config.repo_name, "timeout": wait}) in calls


def test_create_pr_cli_reports_authority_timeout_as_json(
    pr_repo: PRRepo, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    config, wid, wt, _remote = pr_repo
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: config)
    monkeypatch.chdir(wt)

    def timeout(*args: object, **kwargs: object) -> NoReturn:
        raise TimeoutError("Timed out waiting for PR rewrite authority")

    monkeypatch.setattr(pr_ops, "create_pr", timeout)
    args = cli.build_parser().parse_args(["create-pr", wid, "--title", "Example", "--json"])
    assert finalize_cli.cmd_create_pr(args) != 0
    payload = json.loads(capfd.readouterr().out)
    assert "PR rewrite authority" in payload["error"]


def publish_and_rebase(
    pr_repo: PRRepo, scheme: str, *, before_rebase: Callable[[Path, tracking.PRRecord], None] | None = None,
) -> RebasedPRRepo:
    config, wid, wt, remote = pr_repo
    repo = config.default_repo
    config = replace(config, repos={"ext": replace(repo, pr=replace(repo.pr, head_scheme=scheme))})
    result = pr_ops.create_pr(wid, config, title="Add feature")
    assert result["success"], result
    pr = tracked_pr(record_for(wid))
    old = pr.head_sha
    if before_rebase is not None:
        before_rebase(wt, pr)
    anchor = Path(repo.anchor)
    git("checkout", "master", cwd=anchor)
    (anchor / "upstream.txt").write_text("advance\n")
    git("add", "-A", cwd=anchor)
    git("commit", "-m", "upstream advance", cwd=anchor)
    git("push", "origin", "master", cwd=anchor)
    git("fetch", "origin", cwd=wt)
    git("rebase", "origin/master", cwd=wt)
    assert git("rev-parse", "HEAD", cwd=wt) != old
    assert not git_ops.is_commit_ancestor(old, "HEAD", cwd=str(wt))
    return config, wid, wt, remote, old


@pytest.mark.parametrize("scheme", ["snapshot", "refspec"])
def test_explicit_rewrite_public_cli_real_rebase(
    pr_repo: PRRepo, scheme: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def author_push(wt: Path, pr: tracking.PRRecord) -> None:
        (wt / "author.txt").write_text("author update\n")
        git("add", "author.txt", cwd=wt)
        git("commit", "-m", "author update", cwd=wt)
        git("push", "origin", f"HEAD:refs/heads/{pr.branch}", cwd=wt)

    config, wid, wt, remote, old = publish_and_rebase(pr_repo, scheme, before_rebase=author_push)
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: config)
    rec = record_for(wid)
    pr = tracked_pr(rec)
    pr.number = 42
    tracking.save_record(rec)
    target = f"refs/heads/{pr.branch}"
    tracked = f"refs/remotes/origin/{pr.branch}"
    author_head = git("rev-parse", target, cwd=remote)
    assert author_head != old and git("rev-parse", tracked, cwd=wt) == author_head
    monkeypatch.setattr(pr_rewrite, "observe_pr", lambda *a: PullResult(
        number=42, head_sha=author_head, head_ref=pr.branch, head_url=str(remote),
    ))
    attribution: list[str] = []

    def record_attribution(
        worktree_id: str, config: cfg.Config, record: tracking.WorktreeRecord,
        target_pr: tracking.PRRecord | None, head_sha: str,
    ) -> str:
        attribution.append(head_sha)
        return ""

    monkeypatch.setattr(pr_ops, "refresh_head_observation", lambda *a: "")
    monkeypatch.setattr(pr_ops, "refresh_source_attribution", record_attribution)
    monkeypatch.chdir(wt)
    (wt / "squash.txt").write_text("intentional squash\n")
    git("add", "-A", cwd=wt)
    git("commit", "-m", "prepare intentional squash", cwd=wt)
    squashed, reason = git_ops.squash_branch("origin/master", "intentional squash", cwd=str(wt))
    assert squashed, reason
    assert not git_ops.is_commit_ancestor(author_head, "HEAD", cwd=str(wt))
    pushes: list[tuple[str, ...]] = []
    real_git = git_ops.git

    def capture_push(*args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "push" in args:
            pushes.append(args[args.index("push") + 2:])
        return real_git(*args, **kwargs)

    monkeypatch.setattr(git_ops, "git", capture_push)
    assert not finalize.push_changes(wid, config)
    assert tracked_pr(record_for(wid)).head_sha == old
    assert git("rev-parse", target, cwd=remote) == author_head
    assert all("--force" not in args for args in pushes)
    pushes.clear()
    before_record = rec.yaml_path.read_bytes()
    with monkeypatch.context() as rewrite:
        def unexpected_lease_probe(*args: object, **kwargs: object) -> NoReturn:
            pytest.fail("Explicit owner rewrite must not probe for a lease.")

        rewrite.setattr(pr_publish, "_tip", unexpected_lease_probe)
        cli_args = cli.build_parser().parse_args(["push-changes", wid, "--rewrite-pr", "--dry-run"])
        assert finalize_cli.cmd_push_changes(cli_args) == 0
        assert "without a lease" in capsys.readouterr().out
        assert not pushes
        assert git("rev-parse", target, cwd=remote) == author_head
        assert git("rev-parse", tracked, cwd=wt) == author_head
        assert rec.yaml_path.read_bytes() == before_record
        assert not attribution
        before = git("rev-parse", "HEAD", cwd=wt)
        cli_args = cli.build_parser().parse_args(["push-changes", wid, "--rewrite-pr"])
        assert finalize_cli.cmd_push_changes(cli_args) == 0
        assert pushes == [(f"{before}:{target}", "--force", "--quiet")]
    pr = tracked_pr(record_for(wid))
    assert pr.head_sha == before
    assert attribution == [before]
    assert git("rev-parse", target, cwd=remote) == before
    assert git("rev-parse", tracked, cwd=wt) == before
    if scheme == "snapshot":
        assert git("rev-parse", pr.branch, cwd=wt) == before
    assert git("rev-parse", "HEAD", cwd=wt) == before
    assert git("branch", "--show-current", cwd=wt) == f"worktree/{wid}"
    assert git("rev-parse", "master", cwd=remote) == git("rev-parse", "origin/master", cwd=wt)
    # Ordinary follow-up publication still fast-forwards from the rewritten tip.
    (wt / "feedback.txt").write_text("feedback\n")
    git("add", "-A", cwd=wt)
    git("commit", "-m", "feedback", cwd=wt)
    assert finalize.push_changes(wid, config)
    assert git_ops.is_branch_merged(before, tracked_pr(record_for(wid)).head_sha, cwd=str(wt))


@pytest.mark.parametrize("scheme", ["snapshot", "refspec"])
def test_explicit_rewrite_accepts_remote_tip_moved_before_transport(
    rebased_pr_repo: RebasedPRRepo, scheme: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, wid, wt, remote, old = rebased_pr_repo
    pr = tracked_pr(record_for(wid))
    moved = git("rev-parse", "origin/master", cwd=wt)
    real_push = git_ops.push

    def raced_push(*args: Any, **kwargs: Any) -> git_ops.PushResult:
        git("update-ref", f"refs/heads/{pr.branch}", moved, old, cwd=remote)
        return real_push(*args, **kwargs)

    monkeypatch.setattr(git_ops, "push", raced_push)
    assert finalize.push_changes(wid, config, rewrite_pr=True)
    head = git("rev-parse", "HEAD", cwd=wt)
    assert git("rev-parse", f"refs/heads/{pr.branch}", cwd=remote) == head
    assert git("rev-parse", f"refs/remotes/origin/{pr.branch}", cwd=wt) == head
    assert tracked_pr(record_for(wid)).head_sha == head


@pytest.mark.parametrize("defect", [
    "wrong-branch", "wrong-path", "wrong-record-branch", "missing-owner", "foreign-owner",
    "missing-identity", "shared-head", "feature/shared", "master", "main", "dev", "release/1.0",
    "configured-protected", "closed", "untracked", "pushurl", "wrong-repo",
    "wrong-provider-number", "wrong-provider-head-ref", "wrong-provider-head-url",
    "closed-provider-pr", "merged-provider-pr",
])
def test_explicit_rewrite_ownership_and_destination_guards(
    rebased_refspec_pr_repo: RebasedPRRepo, defect: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, wid, wt, remote, old = rebased_refspec_pr_repo
    rec = record_for(wid)
    pr = tracked_pr(rec)
    feature = pr.branch
    if defect == "wrong-branch":
        git("checkout", "-b", "unrelated", cwd=wt)
    elif defect == "wrong-path":
        rec.worktree_path = str(remote)
    elif defect == "wrong-record-branch":
        rec.branch = "worktree/other"
    elif defect == "missing-owner":
        pr.rewrite_owner = pr.rewrite_identity = ""
    elif defect == "foreign-owner":
        pr.rewrite_owner = f"other:{feature}"
    elif defect == "missing-identity":
        pr.rewrite_identity = ""
    elif defect == "shared-head":
        other = tracking.create_new_record(
            "other", "worktree/other", str(wt.parent / "other"),
            rec.repo, "test", "linux", cfg.tracking_dir(),
        )
        other.prs = [replace(pr)]
        tracking.save_record(other)
    elif defect in ("feature/shared", "master", "main", "dev", "release/1.0"):
        pr.branch = defect
        pr.rewrite_owner = f"{wid}:{defect}"
    elif defect == "configured-protected":
        monkeypatch.setattr(hooks, "_protected_branches", lambda cwd: [feature])
    elif defect == "closed":
        pr.state = "closed"
    elif defect == "untracked":
        rec.prs = []
    elif defect == "pushurl":
        git("config", "remote.origin.pushurl", str(remote.parent / "wrong.git"), cwd=wt)
    elif defect == "wrong-repo":
        pr.repo = "other/project"
    elif defect.startswith("wrong-provider-") or defect.endswith("-provider-pr"):
        pr.number = 42
        observed = PullResult(
            number=99 if defect == "wrong-provider-number" else 42,
            head_ref="pr/other-aaaa" if defect == "wrong-provider-head-ref" else feature,
            head_url=str(remote.parent / "other.git") if defect == "wrong-provider-head-url" else str(remote),
            head_sha=old, state="closed" if defect == "closed-provider-pr" else "open",
            merged=defect == "merged-provider-pr",
        )
        monkeypatch.setattr(pr_rewrite, "observe_pr", lambda *a: observed)
    if defect == "untracked":
        (cfg.tracking_dir() / f"{wid}.yaml").unlink()
    else:
        pr.pr_revision += 1
        tracking.save_record(rec)
    refs = git("for-each-ref", "refs/heads", cwd=remote)
    assert not finalize.push_changes(wid, config, rewrite_pr=True)
    assert git("for-each-ref", "refs/heads", cwd=remote) == refs


@pytest.mark.parametrize("attested", [True, False], ids=["exclusive", "legacy"])
def test_explicit_rewrite_without_saved_head(
    rebased_refspec_pr_repo: RebasedPRRepo, attested: bool, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, wid, wt, remote, old = rebased_refspec_pr_repo
    rec = record_for(wid)
    pr = tracked_pr(rec)
    pr.number = 42
    pr.head_sha = ""
    if not attested:
        pr.head_identity = pr.rewrite_identity
        pr.url = "https://forge.example/project/repo/pulls/42"
        pr.rewrite_owner = pr.rewrite_identity = ""
    pr.pr_revision += 1
    tracking.save_record(rec)
    assert not tracked_pr(record_for(wid)).head_sha
    monkeypatch.setattr(pr_rewrite, "observe_pr", lambda *a: PullResult(head_sha=old))
    monkeypatch.setattr(pr_ops, "refresh_head_observation", lambda *a: "")
    monkeypatch.setattr(pr_ops, "refresh_source_attribution", lambda *a: "")
    assert finalize.push_changes(wid, config, rewrite_pr=True) is attested
    if not attested:
        assert "previously recorded full expected-head SHA" in capsys.readouterr().out
    expected = git("rev-parse", "HEAD", cwd=wt) if attested else old
    assert git("rev-parse", f"refs/heads/{pr.branch}", cwd=remote) == expected
    assert tracked_pr(record_for(wid)).head_sha == (expected if attested else "")


@pytest.mark.parametrize(("remote_url", "api_base", "expected"), [
    ("ssh://git@ssh.github.com:443/example/project.git", "", True),
    ("ssh://git@ssh.github.com:443/example/project.git", "https://ghe.example.test/api/v3", False),
    ("https://ssh.github.com/example/project.git", "", False),
    ("ssh://git@ssh.github.com:2222/example/project.git", "", False),
])
def test_explicit_rewrite_github_ssh_443_alias_normalization(
    rebased_refspec_pr_repo: RebasedPRRepo, remote_url: str, api_base: str, expected: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, wid, wt, _remote, _old = rebased_refspec_pr_repo
    repo = replace(
        config.default_repo,
        pr=replace(config.default_repo.pr, provider="github", api_base=api_base),
    )
    config = replace(config, repos={config.repo_name: repo})
    identity = pr_publish._identity(remote_url, str(wt))
    rec = record_for(wid)
    pr = tracked_pr(rec)
    pr.provider = "github"
    pr.repo = "example/project"
    pr.number = 42
    pr.remote = "origin"
    pr.head_repo = "example/project"
    pr.head_identity = identity
    pr.rewrite_identity = identity
    pr.pr_revision += 1
    tracking.save_record(rec)
    url_proc = subprocess.CompletedProcess(["git"], 0, stdout=remote_url + "\n", stderr="")
    target = pr_publish.PushTarget("origin", "example/project", identity)
    monkeypatch.setattr(git_ops, "remote_slug", lambda *a, **k: "example/project")
    monkeypatch.setattr(pr_publish, "push_target", lambda *a, **k: target)
    monkeypatch.setattr(pr_publish, "_remote_snapshot", lambda *a, **k: (url_proc, url_proc, target))
    monkeypatch.setattr(pr_rewrite, "observe_pr", lambda *a: PullResult(
        number=42, head_sha="b" * 40, head_ref=pr.branch,
        head_url="https://github.com/example/project.git",
    ))
    pushes: list[tuple[str, bool]] = []

    def fake_push(_rec: object, _rem: str, refspec: str, **kw: object) -> git_ops.PushResult:
        pushes.append((refspec, bool(kw.get("force"))))
        return git_ops.PushResult(ok=True)

    monkeypatch.setattr(pr_publish, "push_checked", fake_push)
    monkeypatch.setattr(pr_ops, "refresh_head_observation", lambda *a: "")
    monkeypatch.setattr(pr_ops, "refresh_source_attribution", lambda *a: "")
    assert finalize.push_changes(wid, config, rewrite_pr=True, dry_run=True) is expected
    assert not pushes
    assert finalize.push_changes(wid, config, rewrite_pr=True) is expected
    head = git("rev-parse", "HEAD", cwd=wt)
    if expected:
        assert pushes == [(f"{head}:refs/heads/{pr.branch}", True)]
        assert tracked_pr(record_for(wid)).head_sha == head
    else:
        assert not pushes


@pytest.mark.parametrize(("caller_url", "peer_identity"), [
    ("ssh://git@ssh.github.com:443/example/project.git", "github.com/example/project"),
    ("https://github.com/example/project.git", "ssh.github.com:443/example/project"),
], ids=["ssh443-caller-https-peer", "https-caller-ssh443-peer"])
def test_explicit_rewrite_refuses_cross_ledger_github_ssh_https_alias(
    rebased_refspec_pr_repo: RebasedPRRepo, caller_url: str, peer_identity: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import installer

    config, wid, wt, _remote, _old = rebased_refspec_pr_repo
    repo = replace(
        config.default_repo,
        pr=replace(config.default_repo.pr, provider="github", api_base=""),
    )
    config = replace(config, repos={config.repo_name: repo})
    caller_identity = pr_publish._identity(caller_url, str(wt))
    ledger = cfg.tracking_dir()
    root = ledger.parent / "runtime-alias"
    root.mkdir()
    registry = root / "projects.yaml"
    registry.write_text("projects:\n  ext: {}\n  alias: {}\n", encoding="utf-8")
    other_ledger = ledger.parent / "alias-ledger"
    other_ledger.mkdir()
    monkeypatch.setattr(cfg, "install_dir", lambda: root)
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: other_ledger if name == "alias" else ledger)
    monkeypatch.setattr(installer, "projects_yaml_path", lambda: registry)
    rec = record_for(wid)
    pr = tracked_pr(rec)
    pr.provider = "github"
    pr.repo = "example/project"
    pr.number = 42
    pr.remote = "origin"
    pr.head_repo = "example/project"
    pr.head_identity = caller_identity
    pr.rewrite_identity = caller_identity
    pr.head_sha = ""
    pr.pr_revision += 1
    tracking.save_record(rec)
    peer = tracking.create_new_record(
        "peer-wt", "worktree/peer-wt", str(wt.parent / "peer-wt"),
        "alias", "test", "linux", other_ledger,
    )
    peer.prs = [replace(
        pr, pr_id="peer-pr", head_identity=peer_identity, rewrite_identity=peer_identity,
        rewrite_owner=f"peer-wt:{pr.branch}", state="open",
    )]
    tracking.save_record(peer)
    url_proc = subprocess.CompletedProcess(["git"], 0, stdout=caller_url + "\n", stderr="")
    target = pr_publish.PushTarget("origin", "example/project", caller_identity)
    monkeypatch.setattr(git_ops, "remote_slug", lambda *a, **k: "example/project")
    monkeypatch.setattr(pr_publish, "push_target", lambda *a, **k: target)
    monkeypatch.setattr(pr_publish, "_remote_snapshot", lambda *a, **k: (url_proc, url_proc, target))
    monkeypatch.setattr(pr_rewrite, "observe_pr", lambda *a: PullResult(
        number=42, head_sha="b" * 40, head_ref=pr.branch,
        head_url="https://github.com/example/project.git",
    ))
    pushes: list[tuple[str, bool]] = []

    def fake_push(_rec: object, _rem: str, refspec: str, **kw: object) -> git_ops.PushResult:
        pushes.append((refspec, bool(kw.get("force"))))
        return git_ops.PushResult(ok=True)

    monkeypatch.setattr(pr_publish, "push_checked", fake_push)
    monkeypatch.setattr(pr_ops, "refresh_head_observation", lambda *a: "")
    monkeypatch.setattr(pr_ops, "refresh_source_attribution", lambda *a: "")
    assert not finalize.push_changes(wid, config, rewrite_pr=True, dry_run=True)
    assert not finalize.push_changes(wid, config, rewrite_pr=True)
    assert not pushes
    peer.prs[0].state = "merged"
    tracking.save_record(peer)
    assert finalize.push_changes(wid, config, rewrite_pr=True)
    head = git("rev-parse", "HEAD", cwd=wt)
    assert pushes == [(f"{head}:refs/heads/{pr.branch}", True)]
    assert tracked_pr(tracking.load_record(ledger / f"{wid}.yaml")).head_sha == head


@pytest.mark.parametrize(("remote_url", "ssh_url", "expected"), [
    ("git@forge.invalid:example/project.git", "git@forge.invalid:example/project.git", True),
    ("git@forge.invalid:example/project.git", "", False),
    ("https://forge.invalid/example/project.git", "git@forge.invalid:example/project.git", False),
    ("git@forge.invalid:other/project.git", "git@forge.invalid:example/project.git", False),
], ids=["declared-ssh-binding", "undeclared-ssh", "https-non-ssh-remote", "other-repo"])
def test_explicit_rewrite_gitea_declared_ssh_binding(
    rebased_refspec_pr_repo: RebasedPRRepo, remote_url: str, ssh_url: str, expected: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees.pr_publication_config import PublicationChecksConfig

    config, wid, wt, _remote, _old = rebased_refspec_pr_repo
    policy = PublicationChecksConfig(self_review=False, scope_report=False, ssh_url=ssh_url) if ssh_url else None
    repo = replace(
        config.default_repo,
        pr=replace(
            config.default_repo.pr, provider="gitea",
            api_base="https://forge.invalid/gitea", publication_checks=policy,
        ),
    )
    config = replace(config, repos={config.repo_name: repo})
    identity = pr_publish._identity(remote_url, str(wt))
    rec = record_for(wid)
    pr = tracked_pr(rec)
    pr.provider = "gitea"
    pr.repo = "example/project"
    pr.number = 42
    pr.remote = "origin"
    pr.head_repo = "example/project"
    pr.head_identity = identity
    pr.rewrite_identity = identity
    pr.pr_revision += 1
    tracking.save_record(rec)
    url_proc = subprocess.CompletedProcess(["git"], 0, stdout=remote_url + "\n", stderr="")
    target = pr_publish.PushTarget("origin", "example/project", identity)
    monkeypatch.setattr(git_ops, "remote_slug", lambda *a, **k: "example/project")
    monkeypatch.setattr(pr_publish, "push_target", lambda *a, **k: target)
    monkeypatch.setattr(pr_publish, "_remote_snapshot", lambda *a, **k: (url_proc, url_proc, target))
    monkeypatch.setattr(pr_rewrite, "observe_pr", lambda *a: PullResult(
        number=42, head_sha="b" * 40, head_ref=pr.branch,
        head_url="https://forge.invalid/gitea/example/project.git",
    ))
    pushes: list[tuple[str, bool]] = []

    def fake_push(_rec: object, _rem: str, refspec: str, **kw: object) -> git_ops.PushResult:
        pushes.append((refspec, bool(kw.get("force"))))
        return git_ops.PushResult(ok=True)

    monkeypatch.setattr(pr_publish, "push_checked", fake_push)
    monkeypatch.setattr(pr_ops, "refresh_head_observation", lambda *a: "")
    monkeypatch.setattr(pr_ops, "refresh_source_attribution", lambda *a: "")
    assert finalize.push_changes(wid, config, rewrite_pr=True, dry_run=True) is expected
    assert not pushes
    assert finalize.push_changes(wid, config, rewrite_pr=True) is expected
    head = git("rev-parse", "HEAD", cwd=wt)
    if expected:
        assert pushes == [(f"{head}:refs/heads/{pr.branch}", True)]
        assert tracked_pr(record_for(wid)).head_sha == head
    else:
        assert not pushes


@pytest.mark.parametrize(("caller_url", "caller_ssh", "peer_url", "peer_ssh", "peer_repo", "expect_conflict"), [
    (
        "https://forge.invalid/gitea/example/project.git",
        "",
        "git@forge.invalid:example/project.git",
        "git@forge.invalid:example/project.git",
        "example/project",
        True,
    ),
    (
        "git@forge.invalid:example/project.git",
        "git@forge.invalid:example/project.git",
        "https://forge.invalid/gitea/example/project.git",
        "",
        "example/project",
        True,
    ),
    (
        "git@ssh1.forge.invalid:example/project.git",
        "git@ssh1.forge.invalid:example/project.git",
        "git@ssh2.forge.invalid:example/project.git",
        "git@ssh2.forge.invalid:example/project.git",
        "example/project",
        True,
    ),
    (
        "https://forge.invalid/gitea/example/project.git",
        "",
        "git@forge.invalid:example/other-project.git",
        "git@forge.invalid:example/other-project.git",
        "example/other-project",
        False,
    ),
], ids=[
    "https-caller-inrepo-only-peer-ssh-binding",
    "ssh-caller-https-peer",
    "different-ssh-aliases-same-repo",
    "peer-ssh-binding-different-repo-no-false-collision",
])
def test_explicit_rewrite_refuses_cross_ledger_gitea_declared_ssh_binding(
    rebased_refspec_pr_repo: RebasedPRRepo, caller_url: str, caller_ssh: str,
    peer_url: str, peer_ssh: str, peer_repo: str, expect_conflict: bool,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import installer
    from agent_worktrees.pr_publication_config import PublicationChecksConfig

    config, wid, wt, _remote, _old = rebased_refspec_pr_repo
    caller_policy = (
        PublicationChecksConfig(self_review=False, scope_report=False, ssh_url=caller_ssh)
        if caller_ssh else None
    )
    repo = replace(
        config.default_repo,
        pr=replace(
            config.default_repo.pr, provider="gitea",
            api_base="https://forge.invalid/gitea", publication_checks=caller_policy,
        ),
    )
    config = replace(config, repos={config.repo_name: repo})
    caller_identity = pr_publish._identity(caller_url, str(wt))
    peer_identity = pr_publish._identity(peer_url, str(wt))
    ledger = cfg.tracking_dir()
    root = ledger.parent / "runtime-gitea-alias"
    root.mkdir()
    registry = root / "projects.yaml"
    registry.write_text("projects:\n  ext: {}\n  alias: {}\n", encoding="utf-8")
    other_ledger = ledger.parent / "gitea-alias-ledger"
    other_ledger.mkdir()
    absent_peer_project_dir = ledger.parent / "absent-alias-project-dir"
    assert not (absent_peer_project_dir / "config.yaml").exists()
    peer_policy = (
        PublicationChecksConfig(self_review=False, scope_report=False, ssh_url=peer_ssh)
        if peer_ssh else None
    )
    peer_loaded = replace(
        config,
        repo_name="alias",
        repos={"alias": replace(
            config.default_repo,
            pr=replace(
                config.default_repo.pr, provider="gitea",
                api_base="https://forge.invalid/gitea", publication_checks=peer_policy,
            ),
        )},
    )
    load_calls: list[dict[str, object]] = []

    def fake_load_project_config(name: str, **kwargs: object) -> cfg.Config:
        load_calls.append({"name": name, **kwargs})
        return peer_loaded if name == "alias" else config

    monkeypatch.setattr(cfg, "install_dir", lambda: root)
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: other_ledger if name == "alias" else ledger)
    monkeypatch.setattr(cfg, "project_dir", lambda name: absent_peer_project_dir if name == "alias" else root)
    monkeypatch.setattr(cfg, "load_project_config", fake_load_project_config)
    monkeypatch.setattr(installer, "projects_yaml_path", lambda: registry)
    rec = record_for(wid)
    pr = tracked_pr(rec)
    pr.provider = "gitea"
    pr.repo = "example/project"
    pr.number = 42
    pr.remote = "origin"
    pr.head_repo = "example/project"
    pr.head_identity = caller_identity
    pr.rewrite_identity = caller_identity
    pr.head_sha = ""
    pr.pr_revision += 1
    tracking.save_record(rec)
    peer = tracking.create_new_record(
        "peer-wt", "worktree/peer-wt", str(wt.parent / "peer-wt"),
        "alias", "test", "linux", other_ledger,
    )
    peer.prs = [replace(
        pr, pr_id="peer-pr", repo=peer_repo, head_repo=peer_repo,
        head_identity=peer_identity, rewrite_identity=peer_identity,
        rewrite_owner=f"peer-wt:{pr.branch}", state="open",
    )]
    tracking.save_record(peer)
    url_proc = subprocess.CompletedProcess(["git"], 0, stdout=caller_url + "\n", stderr="")
    target = pr_publish.PushTarget("origin", "example/project", caller_identity)
    monkeypatch.setattr(git_ops, "remote_slug", lambda *a, **k: "example/project")
    monkeypatch.setattr(pr_publish, "push_target", lambda *a, **k: target)
    monkeypatch.setattr(pr_publish, "_remote_snapshot", lambda *a, **k: (url_proc, url_proc, target))
    monkeypatch.setattr(pr_rewrite, "observe_pr", lambda *a: PullResult(
        number=42, head_sha="b" * 40, head_ref=pr.branch,
        head_url="https://forge.invalid/gitea/example/project.git",
    ))
    pushes: list[tuple[str, bool]] = []

    def fake_push(_rec: object, _rem: str, refspec: str, **kw: object) -> git_ops.PushResult:
        pushes.append((refspec, bool(kw.get("force"))))
        return git_ops.PushResult(ok=True)

    monkeypatch.setattr(pr_publish, "push_checked", fake_push)
    monkeypatch.setattr(pr_ops, "refresh_head_observation", lambda *a: "")
    monkeypatch.setattr(pr_ops, "refresh_source_attribution", lambda *a: "")
    assert finalize.push_changes(wid, config, rewrite_pr=True, dry_run=True) is (not expect_conflict)
    assert load_calls and all(call.get("include_control_plane_related_pr", True) is True for call in load_calls)
    if expect_conflict:
        assert "Another worktree tracks this PR head" in capsys.readouterr().out
    assert finalize.push_changes(wid, config, rewrite_pr=True) is (not expect_conflict)
    head = git("rev-parse", "HEAD", cwd=wt)
    if expect_conflict:
        assert "Another worktree tracks this PR head" in capsys.readouterr().out
        assert not pushes
        peer.prs[0].state = "merged"
        tracking.save_record(peer)
        assert finalize.push_changes(wid, config, rewrite_pr=True)
    assert pushes == [(f"{head}:refs/heads/{pr.branch}", True)]
    assert tracked_pr(tracking.load_record(ledger / f"{wid}.yaml")).head_sha == head


def test_explicit_rewrite_gitea_peer_config_failure_and_fork_head_repo(
    rebased_refspec_pr_repo: RebasedPRRepo, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import installer, pr_authority
    from agent_worktrees.pr_publication_config import PublicationChecksConfig

    config, wid, wt, _remote, _old = rebased_refspec_pr_repo
    fork_ssh = "git@forge.invalid:contributor/project.git"
    fork_http = "https://forge.invalid/gitea/contributor/project.git"
    policy = PublicationChecksConfig(self_review=False, scope_report=False, ssh_url=fork_ssh)
    repo = replace(
        config.default_repo,
        pr=replace(
            config.default_repo.pr, provider="gitea",
            api_base="https://forge.invalid/gitea", publication_checks=policy,
        ),
    )
    config = replace(config, repos={config.repo_name: repo})
    caller_identity = pr_publish._identity(fork_ssh, str(wt))
    peer_identity = pr_publish._identity(fork_http, str(wt))
    ledger = cfg.tracking_dir()
    root = ledger.parent / "runtime-gitea-fork"
    root.mkdir()
    registry = root / "projects.yaml"
    registry.write_text("projects:\n  ext: {}\n  alias: {}\n", encoding="utf-8")
    other_ledger = ledger.parent / "gitea-fork-ledger"
    other_ledger.mkdir()
    monkeypatch.setattr(cfg, "install_dir", lambda: root)
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: other_ledger if name == "alias" else ledger)
    monkeypatch.setattr(cfg, "project_dir", lambda name: root / f"absent-{name}")
    monkeypatch.setattr(installer, "projects_yaml_path", lambda: registry)
    rec = record_for(wid)
    pr = tracked_pr(rec)
    pr.provider = "gitea"
    pr.repo = "upstream/project"
    pr.number = 42
    pr.remote = "fork"
    pr.head_repo = "contributor/project"
    pr.head_identity = caller_identity
    pr.rewrite_identity = caller_identity
    pr.head_sha = ""
    pr.pr_revision += 1
    tracking.save_record(rec)
    peer = tracking.create_new_record(
        "peer-wt", "worktree/peer-wt", str(wt.parent / "peer-wt"),
        "alias", "test", "linux", other_ledger,
    )
    peer.prs = [replace(
        pr, pr_id="peer-pr", number=99, repo="upstream/project", head_repo="contributor/project",
        head_identity=peer_identity, rewrite_identity=peer_identity,
        rewrite_owner=f"peer-wt:{pr.branch}", state="open",
    )]
    tracking.save_record(peer)
    url_proc = subprocess.CompletedProcess(["git"], 0, stdout=fork_ssh + "\n", stderr="")
    target = pr_publish.PushTarget("fork", "contributor/project", caller_identity)
    monkeypatch.setattr(git_ops, "remote_slug", lambda *a, **k: "upstream/project")
    monkeypatch.setattr(pr_publish, "push_target", lambda *a, **k: target)
    monkeypatch.setattr(pr_publish, "_remote_snapshot", lambda *a, **k: (url_proc, url_proc, target))
    monkeypatch.setattr(pr_rewrite, "observe_pr", lambda *a: PullResult(
        number=42, head_sha="b" * 40, head_ref=pr.branch, head_url=fork_http,
    ))
    pushes: list[tuple[str, bool]] = []

    def fake_push(_rec: object, _rem: str, refspec: str, **kw: object) -> git_ops.PushResult:
        pushes.append((refspec, bool(kw.get("force"))))
        return git_ops.PushResult(ok=True)

    monkeypatch.setattr(pr_publish, "push_checked", fake_push)
    monkeypatch.setattr(pr_ops, "refresh_head_observation", lambda *a: "")
    monkeypatch.setattr(pr_ops, "refresh_source_attribution", lambda *a: "")

    # 1. Peer config load failure fails closed on normal rewrite and records a waiver in recovery.
    def broken_peer_config(name: str, **kwargs: object) -> cfg.Config:
        raise OSError("layered peer config unreadable")

    monkeypatch.setattr(cfg, "load_project_config", broken_peer_config)
    assert not finalize.push_changes(wid, config, rewrite_pr=True)
    assert "Cannot resolve another project's PR destination" in capsys.readouterr().out
    assert not pushes
    https_caller_config = replace(
        config,
        repos={config.repo_name: replace(
            config.default_repo,
            pr=replace(config.default_repo.pr, publication_checks=None),
        )},
    )
    peer.prs[0].head_identity = peer.prs[0].rewrite_identity = caller_identity
    tracking.save_record(peer)
    with pr_authority.guard():
        waived = pr_authority.assert_exclusive(
            https_caller_config, record_for(wid), tracked_pr(record_for(wid)),
            recovery=True, destination_identity=peer_identity,
        )
    assert any("Historical project destination unavailable" in item for item in waived)
    peer.prs[0].head_identity = peer.prs[0].rewrite_identity = peer_identity
    tracking.save_record(peer)

    # 2. Fork-headed PR collides across ledgers when peer tracks the same fork over HTTPS.
    peer_loaded = replace(
        config,
        repo_name="alias",
        repos={"alias": replace(
            config.default_repo,
            pr=replace(
                config.default_repo.pr, provider="gitea",
                api_base="https://forge.invalid/gitea", publication_checks=None,
            ),
        )},
    )
    monkeypatch.setattr(cfg, "load_project_config", lambda name, **k: peer_loaded if name == "alias" else config)
    assert not finalize.push_changes(wid, config, rewrite_pr=True)
    assert "Another worktree tracks this PR head" in capsys.readouterr().out
    assert not pushes

    # 3. Once the peer PR is terminal, the numbered fork-headed rewrite succeeds without a lease.
    peer.prs[0].state = "merged"
    tracking.save_record(peer)
    assert finalize.push_changes(wid, config, rewrite_pr=True, dry_run=True)
    assert finalize.push_changes(wid, config, rewrite_pr=True)
    head = git("rev-parse", "HEAD", cwd=wt)
    assert pushes == [(f"{head}:refs/heads/{pr.branch}", True)]
    assert tracked_pr(tracking.load_record(ledger / f"{wid}.yaml")).head_sha == head


def test_explicit_rewrite_real_layered_loader_rejects_malformed_peer_policy(
    rebased_refspec_pr_repo: RebasedPRRepo, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import installer, pr_authority, registry_paths, repos, repos_registry_writer

    config, wid, wt, _remote, _old = rebased_refspec_pr_repo
    https_url = "https://forge.invalid/gitea/example/project.git"
    ssh_url = "git@forge.invalid:example/project.git"
    repo = replace(
        config.default_repo,
        pr=replace(
            config.default_repo.pr, provider="gitea",
            api_base="https://forge.invalid/gitea", publication_checks=None,
        ),
    )
    config = replace(config, repos={config.repo_name: repo})
    caller_identity = pr_publish._identity(https_url, str(wt))
    peer_identity = pr_publish._identity(ssh_url, str(wt))
    ledger = cfg.tracking_dir()
    root = ledger.parent / "runtime-real-layered"
    root.mkdir()
    registry = root / "projects.yaml"
    registry.write_text("projects:\n  ext: {}\n  alias: {}\n", encoding="utf-8")
    other_ledger = ledger.parent / "real-layered-alias-ledger"
    other_ledger.mkdir()
    peer_anchor = root / "peer-anchor"
    peer_inrepo = peer_anchor / ".copilot-extensions" / "agent-worktrees" / "config.yaml"
    peer_inrepo.parent.mkdir(parents=True)
    valid_inrepo = (
        "pr:\n"
        "  enabled: true\n"
        "  provider: gitea\n"
        "  api_base: https://forge.invalid/gitea\n"
        "  publication_checks:\n"
        "    ssh_url: git@forge.invalid:example/project.git\n"
    )
    peer_inrepo.write_text(valid_inrepo, encoding="utf-8")
    reg = repos.ReposRegistry(
        srcroot={"windows": root.as_posix(), "linux": root.as_posix(), "macos": root.as_posix()},
        repos={"alias": repos.RepoEntry(
            name="alias",
            remote="https://forge.invalid/gitea/example/project.git",
            repo_class="worktree",
            paths={"windows": peer_anchor.as_posix(), "linux": peer_anchor.as_posix(), "macos": peer_anchor.as_posix()},
        )},
    )
    (root / "repos.yaml").write_text(repos_registry_writer.render_registry(reg), encoding="utf-8")
    global_cfg = root / "global-config.yaml"
    global_cfg.write_text(f"srcroot: {root.as_posix()}\n", encoding="utf-8")
    absent_peer_project = root / "absent-alias-project"
    assert not (absent_peer_project / "config.yaml").exists()
    monkeypatch.setattr(cfg, "load_project_config", pr_authority._REAL_LOAD_PROJECT_CONFIG)
    monkeypatch.setattr(cfg, "load_config", pr_authority._REAL_LOAD_CONFIG)
    monkeypatch.setattr(cfg, "install_dir", lambda: root)
    monkeypatch.setattr(cfg, "global_config_path", lambda: global_cfg)
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: other_ledger if name == "alias" else ledger)
    monkeypatch.setattr(cfg, "project_dir", lambda name: absent_peer_project if name == "alias" else root / name)
    monkeypatch.setattr(registry_paths, "registry_path", lambda name, **k: root / name)
    monkeypatch.setattr(installer, "projects_yaml_path", lambda: registry)
    rec = record_for(wid)
    pr = tracked_pr(rec)
    pr.provider = "gitea"
    pr.repo = "example/project"
    pr.number = 42
    pr.remote = "origin"
    pr.head_repo = "example/project"
    pr.head_identity = caller_identity
    pr.rewrite_identity = caller_identity
    pr.head_sha = ""
    pr.pr_revision += 1
    tracking.save_record(rec)
    peer = tracking.create_new_record(
        "peer-wt", "worktree/peer-wt", str(wt.parent / "peer-wt"),
        "alias", "test", "linux", other_ledger,
    )
    peer.prs = [replace(
        pr, pr_id="peer-pr", number=99,
        head_identity=peer_identity, rewrite_identity=peer_identity,
        rewrite_owner=f"peer-wt:{pr.branch}", state="open",
    )]
    tracking.save_record(peer)
    url_proc = subprocess.CompletedProcess(["git"], 0, stdout=https_url + "\n", stderr="")
    target = pr_publish.PushTarget("origin", "example/project", caller_identity)
    monkeypatch.setattr(git_ops, "remote_slug", lambda *a, **k: "example/project")
    monkeypatch.setattr(pr_publish, "push_target", lambda *a, **k: target)
    monkeypatch.setattr(pr_publish, "_remote_snapshot", lambda *a, **k: (url_proc, url_proc, target))
    monkeypatch.setattr(pr_rewrite, "observe_pr", lambda *a: PullResult(
        number=42, head_sha="b" * 40, head_ref=pr.branch, head_url=https_url,
    ))
    pushes: list[tuple[str, bool]] = []

    def fake_push(_rec: object, _rem: str, refspec: str, **kw: object) -> git_ops.PushResult:
        pushes.append((refspec, bool(kw.get("force"))))
        return git_ops.PushResult(ok=True)

    monkeypatch.setattr(pr_publish, "push_checked", fake_push)
    monkeypatch.setattr(pr_ops, "refresh_head_observation", lambda *a: "")
    monkeypatch.setattr(pr_ops, "refresh_source_attribution", lambda *a: "")

    # 1. Valid in-repo peer SSH binding (no machine-local config.yaml) detects shared destination.
    assert not finalize.push_changes(wid, config, rewrite_pr=True)
    assert "Another worktree tracks this PR head" in capsys.readouterr().out
    assert not pushes

    # 2. Malformed in-repo peer policy is rejected fail-closed (normal refuses, recovery waives).
    peer_inrepo.write_text("pr: [unclosed\n", encoding="utf-8")
    assert not finalize.push_changes(wid, config, rewrite_pr=True)
    assert "Cannot resolve another project's PR destination" in capsys.readouterr().out
    assert not pushes
    with pr_authority.guard():
        waived = pr_authority.assert_exclusive(
            config, record_for(wid), tracked_pr(record_for(wid)),
            recovery=True, destination_identity=caller_identity,
        )
    assert any("Historical project destination unavailable" in item for item in waived)

    # 3. Malformed peer config.d drop-in (dropped by load_config rather than raising) is also rejected.
    peer_inrepo.write_text(
        "pr:\n  enabled: true\n  provider: gitea\n  api_base: https://forge.invalid/gitea\n",
        encoding="utf-8",
    )
    dropin = absent_peer_project / "config.d" / "01-ssh-binding.yaml"
    dropin.parent.mkdir(parents=True)
    dropin.write_text("pr: [unclosed\n", encoding="utf-8")
    assert not finalize.push_changes(wid, config, rewrite_pr=True)
    assert "Cannot resolve another project's PR destination" in capsys.readouterr().out
    assert not pushes


def test_explicit_rewrite_preserves_hook_rejection_and_dry_run(
    rebased_snapshot_pr_repo: RebasedPRRepo, capsys: pytest.CaptureFixture[str],
) -> None:
    config, wid, wt, remote, old = rebased_snapshot_pr_repo
    rec = record_for(wid)
    assert finalize.push_changes(wid, config, rewrite_pr=True, dry_run=True)
    assert tracked_pr(record_for(wid)).head_sha == old
    hookdir = wt.parent / "hooks"
    hookdir.mkdir()
    hook = hookdir / "pre-push"
    hook.write_text("#!/bin/sh\necho 'explicit rewrite hook rejection' >&2\nexit 1\n")
    hook.chmod(0o755)
    git("config", "core.hooksPath", str(hookdir), cwd=wt)
    assert not finalize.push_changes(wid, config, rewrite_pr=True)
    captured = capsys.readouterr()
    assert "explicit rewrite hook rejection" in captured.out + captured.err
    assert git("rev-parse", f"refs/heads/{tracked_pr(rec).branch}", cwd=remote) == old
    assert tracked_pr(record_for(wid)).head_sha == old


def test_explicit_rewrite_uses_one_fresh_destination_snapshot(
    rebased_refspec_pr_repo: RebasedPRRepo, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, wid, wt, remote, old = rebased_refspec_pr_repo
    record = record_for(wid)
    before = record.yaml_path.read_bytes()
    other = remote.parent / "repointed.git"
    git("clone", "--bare", str(remote), str(other), cwd=wt)
    original = pr_publish._remote_snapshot
    snapshots: list[pr_publish.PushTarget] = []
    repoint = False

    def observed(
        name: str, *, cwd: str,
    ) -> tuple[subprocess.CompletedProcess[str], subprocess.CompletedProcess[str], pr_publish.PushTarget]:
        result = original(name, cwd=cwd)
        snapshots.append(result[2])
        if repoint and len(snapshots) == 3:
            git("remote", "set-url", name, str(other), cwd=wt)
        return result

    monkeypatch.setattr(pr_publish, "_remote_snapshot", observed)
    assert finalize.push_changes(wid, config, rewrite_pr=True, dry_run=True)
    assert len(snapshots) == 2
    assert snapshots[0] == snapshots[1]
    repoint = True
    assert not finalize.push_changes(wid, config, rewrite_pr=True, dry_run=True)
    assert len(snapshots) == 4
    assert snapshots[2].head_identity != snapshots[3].head_identity
    assert "publication destination changed" in capsys.readouterr().out
    assert record.yaml_path.read_bytes() == before
    for repository in (remote, other):
        assert git("rev-parse", f"refs/heads/{tracked_pr(record).branch}", cwd=repository) == old


def test_low_level_rewrite_requires_exact_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(git_ops, "git", lambda *a, **k: calls.append(a))
    assert not git_ops.push("origin", "pr/x", cwd=".", allow_history_rewrite=True)
    assert calls == []


@pytest.mark.parametrize("scheme", ["snapshot", "refspec"])
def test_explicit_rewrite_recorded_fork_and_repoint_refusal(rebased_pr_repo: RebasedPRRepo, scheme: str) -> None:
    config, wid, wt, remote, old = rebased_pr_repo
    rec = record_for(wid)
    pr = tracked_pr(rec)
    feature = pr.branch
    fork = remote.parent / "fork.git"
    git("init", "--bare", str(fork), cwd=wt)
    git("remote", "add", "fork", str(fork), cwd=wt)
    git("push", "fork", f"{old}:refs/heads/{feature}", cwd=wt)
    pr.remote = "fork"
    slug = pr_publish.push_slug("fork", cwd=str(wt))
    assert slug is not None
    pr.head_repo = slug
    pr.head_identity = pr_publish.push_identity("fork", cwd=str(wt))
    pr.rewrite_identity = pr.head_identity
    tracking.save_record(rec)
    assert finalize.push_changes(wid, config, rewrite_pr=True)
    assert pr_publish._tip("fork", feature, str(wt)) == git("rev-parse", "HEAD", cwd=wt)
    assert git("rev-parse", f"refs/heads/{feature}", cwd=remote) == old
    git("remote", "set-url", "fork", str(remote), cwd=wt)
    assert not finalize.push_changes(wid, config, rewrite_pr=True)
    assert git("rev-parse", f"refs/heads/{feature}", cwd=remote) == old


def test_explicit_rewrite_serializes_set_pr_and_pins_owned_branch(
    rebased_refspec_pr_repo: RebasedPRRepo, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, wid, wt, remote, old = rebased_refspec_pr_repo
    rec = record_for(wid)
    rec.repo = rec.repo.upper()
    pr = tracked_pr(rec)
    pr.repo = pr.repo.upper()
    pr.number = 42
    tracking.save_record(rec)
    source = git("rev-parse", f"refs/heads/worktree/{wid}", cwd=wt)
    feature = pr.branch
    script = (
        "import json,sys; from pathlib import Path;"
        "from agent_worktrees import config as cfg,pr_ops,pr_publish;"
        "cfg.tracking_dir=lambda *a:Path(sys.argv[1]);"
        "pr_publish.PUBLISH_LOCK_ACQUIRE_TIMEOUT_S=0.2;"
        "print(json.dumps(pr_ops.set_pr(sys.argv[2],branch='feature/corrected-aaaa')))"
    )

    def set_pr_process() -> dict[str, Any]:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(pr_ops.__file__).parent.parent) + os.pathsep + env.get("PYTHONPATH", "")
        result = subprocess.run(
            [sys.executable, "-c", script, str(cfg.tracking_dir()), wid],
            cwd=wt, env=env, capture_output=True, text=True, timeout=20,
            **no_window_kwargs(),
        )
        assert result.returncode == 0, result.stderr
        return cast(dict[str, Any], json.loads(result.stdout))

    def provider_probe(config: cfg.Config, pr: tracking.PRRecord) -> PullResult:
        blocked = set_pr_process()
        assert not blocked["success"]
        assert "timed out" in blocked["error"].lower()
        git("checkout", "-b", "unrelated", "origin/master", cwd=wt)
        assert git("rev-parse", "HEAD", cwd=wt) != source
        return PullResult(head_sha=old)

    monkeypatch.setattr(pr_rewrite, "observe_pr", provider_probe)
    monkeypatch.setattr(pr_ops, "refresh_head_observation", lambda *a: "")
    monkeypatch.setattr(pr_ops, "refresh_source_attribution", lambda *a: "")
    assert finalize.push_changes(wid, config, rewrite_pr=True)
    assert git("rev-parse", f"refs/heads/{feature}", cwd=remote) == source
    assert tracked_pr(record_for(wid)).head_sha == source
    assert set_pr_process()["success"]
    corrected = tracked_pr(record_for(wid))
    assert corrected.branch == "feature/corrected-aaaa"
    assert corrected.head_sha == source


def test_explicit_rewrite_configured_project_not_ambient(
    rebased_refspec_pr_repo: RebasedPRRepo, monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    config, wid, wt, remote, old = rebased_refspec_pr_repo
    ledger = cfg.tracking_dir()
    ambient = ledger.parent / "ambient"
    ambient.mkdir()
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: ledger if name == "ext" else ambient)
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: config)
    monkeypatch.chdir(ambient)
    capfd.readouterr()
    args = cli.build_parser().parse_args([
        "push-changes", git_ops.worktree_suffix(wid), "--rewrite-pr", "--config", "selected-project.yaml", "--json",
    ])
    assert finalize_cli.cmd_push_changes(args) == 0
    rec = tracking.load_record(ledger / f"{wid}.yaml")
    response = json.loads(capfd.readouterr().out)
    assert response["status"] == rec.status
    pr = tracked_pr(rec)
    assert pr.head_sha != old
    assert git("rev-parse", f"refs/heads/{pr.branch}", cwd=remote) == pr.head_sha
    assert (ledger / f"{wid}.pr-authority.lock").exists()
    assert not (ambient / f"{wid}.pr-authority.lock").exists()
    assert pr_ops.set_pr(wid, config=config, state="open")["success"]
    assert not (ambient / f"{wid}.yaml").exists()
    pr.number = 42
    tracking.save_record(rec)
    observed: list[str] = []

    def record_observation(
        config: cfg.Config, record: tracking.WorktreeRecord | None,
        target_pr: tracking.PRRecord | None, head_sha: str,
    ) -> str:
        assert record is not None
        observed.append(record.worktree_path)
        return ""

    monkeypatch.setattr(pr_ops, "refresh_head_observation", record_observation)
    args = cli.build_parser().parse_args([
        "set-pr", git_ops.worktree_suffix(wid), "--state", "open", "--config", "selected-project.yaml", "--json",
    ])
    assert pr_state_cli.cmd_set_pr(args) == 0
    response = json.loads(capfd.readouterr().out)
    assert "head_observation_error" not in response
    assert observed == [str(wt)]


def test_explicit_rewrite_refuses_manual_same_suffix_association_and_stale_save(
    rebased_refspec_pr_repo: RebasedPRRepo,
) -> None:
    config, wid, wt, remote, old = rebased_refspec_pr_repo
    stale = record_for(wid)
    published = tracked_pr(stale).branch
    manual = "manual/name-" + git_ops.worktree_suffix(wid)
    git("push", "origin", f"{old}:refs/heads/{manual}", cwd=wt)
    assert pr_ops.set_pr(wid, branch=manual, config=config)["success"]
    rec = record_for(wid)
    pr = tracked_pr(rec)
    assert pr.head_sha == old
    assert not pr.rewrite_owner
    # A stale publisher cannot resurrect the previous ownership or branch.
    tracking.save_record(stale)
    rec = record_for(wid)
    pr = tracked_pr(rec)
    assert pr.branch == manual
    assert not pr.rewrite_owner
    pr_ops._finish_auto_open(
        {"success": True, "branch": published}, config, rec, pr,
        title="Add feature", body=None, worktree_id=wid, head_sha=old,
        open_pr=False, draft=False, attribution=None, prcfg=config.default_repo.pr,
    )
    assert not tracked_pr(record_for(wid)).rewrite_owner
    assert not finalize.push_changes(wid, config, rewrite_pr=True)
    assert git("rev-parse", f"refs/heads/{manual}", cwd=remote) == old


def test_explicit_rewrite_legacy_ownership_refresh_preserves_published_history(pr_repo: PRRepo) -> None:
    config, wid, wt, remote = pr_repo
    assert pr_ops.create_pr(wid, config, title="Add feature")["success"]
    rec = record_for(wid)
    pr = tracked_pr(rec)
    old = pr.head_sha
    pr.rewrite_owner = ""
    tracking.save_record(rec)
    assert not finalize.push_changes(wid, config, rewrite_pr=True)
    rerun = pr_ops.create_pr(wid, config, title="Add feature")
    assert rerun["success"] and rerun["rerun"]
    pr = tracked_pr(record_for(wid))
    assert pr.head_sha == old
    assert pr.rewrite_owner == f"{wid}:{pr.branch}"
    config, wid, wt, remote, before_rebase = publish_and_rebase(pr_repo, "snapshot")
    assert before_rebase == old
    assert finalize.push_changes(wid, config, rewrite_pr=True)


@pytest.mark.parametrize("wid", ["test-wt-123456", "nodashid"])
def test_explicit_rewrite_uses_canonical_creation_suffix(pr_repo: PRRepo, wid: str) -> None:
    config, previous_id, wt, remote = pr_repo
    new_path = wt.parent / wid
    git("branch", "-m", f"worktree/{wid}", cwd=wt)
    git("worktree", "move", str(wt), str(new_path), cwd=Path(config.default_repo.anchor))
    tracking.create_new_record(
        wid, f"worktree/{wid}", str(new_path), "ext", "test", "linux", cfg.tracking_dir(),
    )
    config, wid, wt, remote, old = publish_and_rebase((config, wid, new_path, remote), "refspec")
    assert tracked_pr(record_for(wid)).branch.endswith("-" + git_ops.worktree_suffix(wid))
    assert finalize.push_changes(wid, config, rewrite_pr=True)


def test_explicit_rewrite_ownership_generation_survives_stale_save(
    pr_repo: PRRepo, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, wid, wt, remote = pr_repo
    original = pr_publish.record_rewrite_ownership
    snapshots: list[tracking.WorktreeRecord] = []

    def capture_before_stamp(
        config: cfg.Config, record: tracking.WorktreeRecord, pr: tracking.PRRecord,
        branch: str, sha: str, identity: str,
    ) -> str:
        snapshots.append(record_for(wid))
        return original(config, record, pr, branch, sha, identity)

    monkeypatch.setattr(pr_publish, "record_rewrite_ownership", capture_before_stamp)
    assert pr_ops.create_pr(wid, config, title="Add feature")["success"]
    stale = snapshots[0]
    pr = tracked_pr(stale)
    assert not pr.rewrite_owner
    old_generation = pr.pr_revision
    stale.title = "unrelated record update"
    tracking.save_record(stale)
    pr = tracked_pr(record_for(wid))
    assert pr.pr_revision > old_generation
    assert pr.rewrite_owner == f"{wid}:{pr.branch}"


def test_explicit_rewrite_rejects_same_record_sibling_head(rebased_refspec_pr_repo: RebasedPRRepo) -> None:
    config, wid, wt, remote, old = rebased_refspec_pr_repo
    rec = record_for(wid)
    pr = tracked_pr(rec)
    feature = pr.branch
    rec.prs.append(replace(pr, pr_id="sibling", rewrite_owner="", opened_at="2000-01-01T00:00:00"))
    tracking.save_record(rec)
    assert not finalize.push_changes(wid, config, rewrite_pr=True)
    assert git("rev-parse", f"refs/heads/{feature}", cwd=remote) == old


def test_explicit_rewrite_selected_moved_path_with_ambient_same_id(
    rebased_refspec_pr_repo: RebasedPRRepo, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, wid, wt, remote, old = rebased_refspec_pr_repo
    ledger = cfg.tracking_dir()
    relocated = wt.parent.parent / "relocated"
    git("worktree", "move", str(wt), str(relocated), cwd=Path(config.default_repo.anchor))
    rec = record_for(wid)
    rec.worktree_path = str(relocated)
    tracking.save_record(rec)
    ambient = ledger.parent / "ambient"
    ambient.mkdir()
    other = tracking.create_new_record(
        wid, f"worktree/{wid}", str(ambient), "ambient", "test", "linux", ambient,
    )
    other.status = "orphaned"
    tracking.save_record(other)
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: ledger if name == "ext" else ambient)
    assert finalize.push_changes(wid, config, rewrite_pr=True)
    updated = tracked_pr(tracking.load_record(ledger / f"{wid}.yaml"))
    assert updated.head_sha != old
    assert git("rev-parse", f"refs/heads/{updated.branch}", cwd=remote) == updated.head_sha
    assert tracking.load_record(ambient / f"{wid}.yaml").status == "orphaned"


def test_explicit_rewrite_rejects_repointed_origin_with_same_slug_and_head(pr_repo: PRRepo) -> None:
    config, wid, wt, remote = pr_repo
    git("remote", "set-url", "origin", remote.as_uri(), cwd=wt)
    config, wid, wt, remote, old = publish_and_rebase(pr_repo, "refspec")
    rec = record_for(wid)
    pr = tracked_pr(rec)
    mirror = remote.parent / "mirror" / remote.parent.name / remote.name
    mirror.parent.mkdir(parents=True)
    git("clone", "--bare", str(remote), str(mirror), cwd=wt)
    git("remote", "set-url", "origin", mirror.as_uri(), cwd=wt)
    slug = pr_publish.push_slug("origin", cwd=str(wt))
    assert slug is not None and slug.lower() == pr.repo.lower()
    assert pr_publish._tip("origin", pr.branch, str(wt)) == old
    assert not finalize.push_changes(wid, config, rewrite_pr=True)
    # Ordinary publication must not silently redirect a previously attested head either.
    result = pr_publish.push_checked(
        rec, "origin", f"{old}:refs/heads/{pr.branch}", cwd=str(wt),
        force_with_lease_expect=old,
    )
    assert not result and result.stderr == pr_publish.REPOINTED
    assert git("rev-parse", f"refs/heads/{pr.branch}", cwd=mirror) == old


def test_explicit_rewrite_cross_project_process_race_and_lease_generation(
    rebased_refspec_pr_repo: RebasedPRRepo, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_pr_authority import run_writer
    from agent_worktrees import installer

    config, wid, wt, remote, old = rebased_refspec_pr_repo
    rec = record_for(wid)
    ledger = cfg.tracking_dir()
    root = ledger.parent / "runtime"
    root.mkdir()
    registry = root / "projects.yaml"
    registry.write_text("projects:\n  ext: {}\n  alias: {}\n")
    other_ledger = ledger.parent / "alias"
    other_ledger.mkdir()
    monkeypatch.setattr(cfg, "install_dir", lambda: root)
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: other_ledger if name == "alias" else ledger)
    monkeypatch.setattr(installer, "projects_yaml_path", lambda: registry)
    other = tracking.create_new_record(
        "other", "worktree/other", str(wt), "alias", "test", "linux", other_ledger,
    )
    other.prs = [replace(tracked_pr(rec), branch="pr/unrelated-aaaa", pr_id="other-pr")]
    tracking.save_record(other)
    snapshots: list[tracking.WorktreeRecord] = []
    actual_push = git_ops.push
    write_as_peer: Callable[[Path, Path, str, str], dict[str, Any]] = run_writer

    def racing_push(*args: Any, **kwargs: Any) -> git_ops.PushResult:
        # Executed after exclusivity authorization, immediately before real CAS.
        blocked = write_as_peer(root, other_ledger, "other", "save")
        assert not blocked["success"]
        snapshots.append(record_for(wid))
        return actual_push(*args, **kwargs)

    monkeypatch.setattr(git_ops, "push", racing_push)
    assert finalize.push_changes(wid, config, rewrite_pr=True)
    current = tracked_pr(record_for(wid))
    assert current.head_sha != old
    assert current.pr_revision > tracked_pr(snapshots[-1]).pr_revision
    tracking.save_record(snapshots[-1])
    assert tracked_pr(record_for(wid)).head_sha == current.head_sha
    # Ordinary incremental publication and create-pr reruns have the same CAS.
    monkeypatch.setattr(git_ops, "push", actual_push)
    for publish in (lambda: finalize.push_changes(wid, config),
                    lambda: pr_ops.create_pr(wid, config, title="Add feature")["success"]):
        stale = record_for(wid)
        stale_pr = tracked_pr(stale)
        (wt / "feedback.txt").write_text(str(stale_pr.pr_revision))
        git("add", "-A", cwd=wt)
        git("commit", "-m", "feedback", cwd=wt)
        assert publish()
        updated = tracked_pr(record_for(wid))
        assert updated.head_sha != stale_pr.head_sha
        assert updated.pr_revision > stale_pr.pr_revision
        tracking.save_record(stale)
        assert tracked_pr(record_for(wid)).head_sha == updated.head_sha
