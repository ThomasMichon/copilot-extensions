"""A direct-push repository confirms a manually tracked Azure DevOps PR through its own Git remote.

Such a repository configures no PR provider, so a tracked PR URL is trusted only when it
names the repository's own ``origin``; the read is then target-verified and read-only."""

from __future__ import annotations

import json
import socket
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import config as cfg, git_ops, picker_reconcile_cli, pr_authority, pr_ops, reclaim, sessions, tracking
from agent_worktrees.finalize_open_pr_gate import assert_no_live_pr, one_read_per_pr, pull_for
from agent_worktrees.pr_ado_read_binding import observation_policy, remote_snapshots, tracked_read_target
from agent_worktrees.pr_observation_persistence import persist_observation
from agent_worktrees.pr_provider_observation import observe_active_prs, persist_active_prs
from agent_worktrees.providers import azure_devops
from pr_test_helpers import _git

pytestmark = pytest.mark.usefixtures("git_only_mux")

_ORG = "https://dev.azure.com/example"
_CLASSIC = "https://example.visualstudio.com"
_REMOTE = "https://example@dev.azure.com/example/Project/_git/repo"
_URL = f"{_ORG}/Project/_git/repo/pullrequest/7"


def _pr(
    url: str = _URL, *, repo: str = "", provider: str = "azure-devops", number: int = 7,
) -> tracking.PRRecord:
    return tracking.PRRecord(state="open", number=number, provider=provider, repo=repo, url=url)


def _repo(tmp_path: Path, remote: str | None = _REMOTE, pr: cfg.PRConfig | None = None) -> cfg.RepoConfig:
    """A repository whose ``origin`` is *remote* (real Git: the binding reads the remote)."""
    anchor = tmp_path / "anchor"
    git_ops.git("init", "--template=", "-b", "main", str(anchor))
    if remote:
        git_ops.git("remote", "add", "origin", remote, cwd=str(anchor))
    return cfg.RepoConfig(
        anchor=str(anchor), worktree_root=str(tmp_path / "worktrees"), default_branch="main",
        pr=pr or cfg.PRConfig(),
    )


class _Az:
    """The ``az`` transport of the Azure DevOps provider; every PR read is recorded."""

    def __init__(
        self, status: str = "completed", target: tuple[str, str] | None = ("Project", "repo"),
        head: str = "",
    ) -> None:
        self.status, self.target, self.head = status, target, head
        self.reads: list[list[str]] = []
        self.locked: list[bool] = []  # whether a record lock was held at each read

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.reads.append(args)
        self.locked.append(bool(tracking._thread_sidecar_counts()))
        payload: dict[str, Any] = {"status": self.status, "targetRefName": "refs/heads/master"}
        if self.head:
            payload["lastMergeSourceCommit"] = {"commitId": self.head}
        if self.target:
            payload["repository"] = {"name": self.target[1], "project": {"name": self.target[0]}}
        return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

    def organizations(self) -> set[str]:
        return {args[args.index("--organization") + 1] for args in self.reads}


def _az(monkeypatch: pytest.MonkeyPatch, az: _Az | None = None) -> _Az:
    az = az or _Az()
    monkeypatch.setattr(azure_devops, "run_cli", az)
    return az


@pytest.mark.parametrize(("remote", "url", "endpoint"), [
    (_REMOTE, _URL, _ORG),
    (f"{_CLASSIC}/Project/_git/repo", f"{_CLASSIC}/Project/_git/repo/pullrequest/7", _CLASSIC),
    (
        f"{_CLASSIC}/DefaultCollection/Project/_git/repo",
        f"{_CLASSIC}/DefaultCollection/Project/_git/repo/pullrequest/7", _CLASSIC,
    ),
    ("git@ssh.dev.azure.com:v3/example/Project/repo", _URL, _ORG),
    # The remote and the PR URL may spell the organization differently.
    (_REMOTE, f"{_CLASSIC}/Project/_git/repo/pullrequest/7", _CLASSIC),
    (f"{_CLASSIC}/Project/_git/repo", _URL, _ORG),
    (
        "https://example@dev.azure.com/example/My%20Project/_git/my%20repo",
        f"{_ORG}/My%20Project/_git/my%20repo/pullrequest/7", _ORG,
    ),
])
def test_a_direct_repo_observes_a_pr_naming_its_own_remote(
    tmp_path: Path, remote: str, url: str, endpoint: str,
) -> None:
    repo = _repo(tmp_path, remote)
    policy = observation_policy(_pr(url), repo)
    assert policy is not None
    assert (policy.provider, policy.api_base, policy.enabled) == ("azure-devops", endpoint, False)
    assert repo.pr == cfg.PRConfig()  # the repository's own policy is not changed


@pytest.mark.parametrize("remote", [
    "https://example@dev.azure.com/example/Other/_git/repo",
    "https://example@dev.azure.com/example/Project/_git/other",
    "https://other@dev.azure.com/other/Project/_git/repo",
    "git@ssh.dev.azure.com:v3/other/Project/repo",
    "https://github.com/example/Project/repo",
    None,
])
def test_a_pr_the_origin_remote_does_not_name_is_not_observed(tmp_path: Path, remote: str | None) -> None:
    assert observation_policy(_pr(), _repo(tmp_path, remote)) is None


@pytest.mark.parametrize("url", [
    "http://dev.azure.com/example/Project/_git/repo/pullrequest/7",
    "https://example@dev.azure.com/example/Project/_git/repo/pullrequest/7",
    "https://dev.azure.com:8443/example/Project/_git/repo/pullrequest/7",
    "https://dev.azure.com.evil.example/example/Project/_git/repo/pullrequest/7",
    "https://example.visualstudio.com.evil.example/Project/_git/repo/pullrequest/7",
    "https://github.com/example/Project/pull/7",
    f"{_ORG}/Project/_git/repo/pullrequest/8",  # another PR than the tracked number
    f"{_ORG}/Project/_git/repo",
    "",
])
def test_only_a_plain_hosted_azure_devops_pr_url_is_observed(tmp_path: Path, url: str) -> None:
    assert observation_policy(_pr(url), _repo(tmp_path)) is None


def test_a_record_of_another_provider_is_not_observed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    assert observation_policy(_pr(provider="github"), repo) is None
    assert observation_policy(_pr(provider=""), repo) is not None  # a legacy record names none


@pytest.mark.parametrize(("stored", "accepted"), [
    ("", True),
    ("repo", True),  # a bare label names no project, so only the URL does
    ("my project/MY REPO", True),
    ("My%20Project/my%20repo", True),  # as Git spells it
    ("My Project/my repo", True),
    ("My%20Project/other", False),
    ("Other/my%20repo", False),
    ("My%2520Project/my%20repo", False),  # a literal percent sign is not an encoded space
])
def test_a_stored_slug_must_agree_with_the_url(tmp_path: Path, stored: str, accepted: bool) -> None:
    repo = _repo(tmp_path, "https://example@dev.azure.com/example/My%20Project/_git/my%20repo")
    pr = _pr(f"{_ORG}/My%20Project/_git/my%20repo/pullrequest/7", repo=stored)
    assert (observation_policy(pr, repo) is not None) is accepted


@pytest.mark.parametrize(("stored", "accepted"), [
    ("My%2520Project/repo", True),
    ("My%20Project/repo", False),
    ("My Project/repo", False),
])
def test_a_literal_percent_sequence_is_never_read_as_an_encoded_space(
    tmp_path: Path, stored: str, accepted: bool,
) -> None:
    repo = _repo(tmp_path, "https://example@dev.azure.com/example/My%2520Project/_git/repo")
    pr = _pr(f"{_ORG}/My%2520Project/_git/repo/pullrequest/7", repo=stored)
    assert (observation_policy(pr, repo) is not None) is accepted


@pytest.mark.parametrize("policy", [
    cfg.PRConfig(enabled=True),
    cfg.PRConfig(required=True),
    cfg.PRConfig(provider="github"),
    cfg.PRConfig(api_base=_ORG),
    cfg.PRConfig(repository="Project/repo"),
    cfg.PRConfig(token_env="PAT"),
    cfg.PRConfig(token_command="print-pat"),
])
def test_a_configured_pr_policy_is_never_replaced_by_an_observation(
    tmp_path: Path, policy: cfg.PRConfig,
) -> None:
    assert observation_policy(_pr(), _repo(tmp_path, pr=policy)) is None


def test_a_direct_repo_may_name_azure_devops_without_configuring_an_endpoint(tmp_path: Path) -> None:
    repo = _repo(tmp_path, pr=cfg.PRConfig(provider="azure-devops"))
    target = tracked_read_target(_pr(), repo)
    assert target and target[1] == "Project/repo" and target[2].api_base == _ORG


@pytest.mark.parametrize(("pr", "slug"), [
    # The classic collection prefix is part of the URL, not of the repository.
    (_pr(f"{_CLASSIC}/DefaultCollection/Project/_git/repo/pullrequest/7", repo="Project/repo"), "Project/repo"),
    # ``create_pr`` stores the slug as the Git remote spells it.
    (_pr(f"{_CLASSIC}/My%20Project/_git/repo/pullrequest/7", repo="My%20Project/repo"), "My%20Project/repo"),
    # A legacy record: no provider, and a repository name that is not a project/repo slug.
    (_pr(f"{_CLASSIC}/Project/_git/repo/pullrequest/7", provider="", repo="sample"), "Project/repo"),
])
def test_a_configured_azure_devops_repo_is_read_through_its_own_policy(
    tmp_path: Path, pr: tracking.PRRecord, slug: str,
) -> None:
    policy = cfg.PRConfig(enabled=True, provider="azure-devops", api_base=_CLASSIC)
    target = tracked_read_target(pr, _repo(tmp_path, None, policy))
    assert target and target[1:] == (slug, policy)


@pytest.mark.parametrize(("target", "proven"), [
    (("Project", "repo"), True),
    (("Other", "repo"), False),
    (("Project", "other"), False),
    (None, False),  # a response that names no repository proves nothing
])
def test_a_url_derived_read_must_prove_the_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: tuple[str, str] | None, proven: bool,
) -> None:
    az = _az(monkeypatch, _Az(target=target))
    pulled = pull_for(_pr(), _repo(tmp_path))
    assert len(az.reads) == 1 and az.organizations() == {_ORG}
    if proven:
        assert pulled and pulled[1] == "Project/repo" and pulled[4].merged
    else:
        assert pulled is None


def _tracked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worktree_id: str, prs: list[tracking.PRRecord],
) -> tracking.WorktreeRecord:
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(tracking, "_owning_tracking_dir", lambda worktree_id, repo=None: tmp_path)
    record = tracking.WorktreeRecord(
        worktree_id=worktree_id, branch=f"worktree/{worktree_id}", worktree_path=str(tmp_path / worktree_id),
        repo="local", machine="m", platform="linux", started_at="2026-06-01T10:00:00",
        last_resumed_at="2026-06-01T10:00:00", resume_count=0, title=None, status="active",
        completed_at=None, sessions=None, prs=prs,
    )
    tracking.save_record(record)
    return record


def _config(repo: cfg.RepoConfig) -> cfg.Config:
    return cfg.Config(srcroot="/s", machine="m", platform="linux", repo_name="ext", repos={"ext": repo})


@pytest.mark.parametrize("organization", [_ORG, _CLASSIC])
def test_a_completed_pr_tracked_by_url_heals_in_a_configured_organization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, organization: str,
) -> None:
    repo = _repo(tmp_path, None, cfg.PRConfig(provider="azure-devops", api_base=_ORG))
    url = f"{organization}/Project/_git/repo/pullrequest/7"
    record = _tracked(tmp_path, monkeypatch, "wt-ado", [_pr(url)])
    az = _az(monkeypatch)
    assert assert_no_live_pr(record, _config(repo), "wt-ado")
    assert az.organizations() == {_ORG}
    assert tracking.load_record(record.yaml_path).prs[0].state == "merged"


def test_a_pr_the_url_does_not_number_stays_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _repo(tmp_path, None, cfg.PRConfig(provider="azure-devops", api_base=_ORG))
    record = _tracked(tmp_path, monkeypatch, "wt-mismatch", [_pr(f"{_ORG}/Project/_git/repo/pullrequest/8")])
    az = _az(monkeypatch)
    assert not assert_no_live_pr(record, _config(repo), "wt-mismatch")
    output = capsys.readouterr()
    assert "still-open or unverified" in output.out + output.err
    assert az.reads == []


@dataclass
class _Checkout:
    config: cfg.Config
    wid: str
    head: str

    def finalize(self) -> bool:
        from agent_worktrees import finalize as fin

        return fin.validate_and_finalize(self.wid, self.config, retain_checkout=True)

    def record(self) -> tracking.WorktreeRecord:
        return tracking.load_record(cfg.tracking_dir() / f"{self.wid}.yaml")


def _checkout(
    pr_repo: tuple[cfg.Config, str, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    remote_repo: str,
) -> _Checkout:
    """A finished worktree of a direct-push repository whose ``origin`` is on Azure DevOps,
    with a manually tracked PR on the classic host form of the same organization."""
    from agent_worktrees import finalize as fin

    monkeypatch.setattr(fin, "_warn_of_codespace_claims_for_worktree", lambda *a: None)
    monkeypatch.setattr(fin, "_warn_of_dev_slot_claims_for_worktree", lambda *a: None)
    config, wid, checkout, _ = pr_repo
    repo = replace(config.default_repo, pr=cfg.PRConfig())
    config = replace(
        config, repos={config.repo_name: repo}, platform=cfg.detect_platform(), machine=socket.gethostname(),
    )
    project = tmp_path / "receiving"
    ledger = project / "worktrees"
    ledger.mkdir(parents=True)
    (cfg.tracking_dir() / f"{wid}.yaml").rename(ledger / f"{wid}.yaml")
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: project)
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: ledger)
    monkeypatch.setattr(cfg, "load_project_config", lambda *a, **k: config)
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: config)
    head = _git("rev-parse", "HEAD", cwd=checkout)
    _git("push", "origin", "HEAD:master", cwd=checkout)
    _git("fetch", "origin", cwd=checkout)
    _git("remote", "set-url", "origin", f"https://example@dev.azure.com/example/{remote_repo}", cwd=checkout)
    monkeypatch.setattr(git_ops, "fetch", lambda *a, **k: True)  # already fetched above
    tracked = pr_ops.set_pr(
        wid, url=f"{_CLASSIC}/Project/_git/repo/pullrequest/7", number=7, provider="azure-devops",
        branch=f"worktree/{wid}", state="open",
    )
    assert tracked["success"]
    return _Checkout(config, wid, head)


@pytest.mark.parametrize(("remote_repo", "status", "finalized"), [
    ("Project/_git/repo", "completed", True),
    ("Project/_git/repo", "active", False),
    ("Other/_git/repo", "completed", False),
])
def test_finalize_confirms_a_manually_tracked_pr_of_the_origin_remote(
    pr_repo: tuple[cfg.Config, str, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    remote_repo: str, status: str, finalized: bool,
) -> None:
    checkout = _checkout(pr_repo, tmp_path, monkeypatch, remote_repo)
    az = _az(monkeypatch, _Az(status, head=checkout.head))
    assert checkout.finalize() is finalized
    assert (checkout.record().status == "finalized") is finalized
    # A PR of another repository is never read.
    assert az.organizations() == ({_CLASSIC} if remote_repo.startswith("Project") else set())


def test_a_pr_that_completes_after_a_refused_finalize_lets_the_retry_succeed(
    pr_repo: tuple[cfg.Config, str, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = _checkout(pr_repo, tmp_path, monkeypatch, "Project/_git/repo")
    az = _az(monkeypatch, _Az("active", head=checkout.head))
    assert checkout.finalize() is False
    assert checkout.record().status != "finalized"
    az.status = "completed"
    assert checkout.finalize() is True
    assert checkout.record().status == "finalized"


def test_finalize_reads_the_provider_outside_the_record_lock_and_persists_inside_it(
    pr_repo: tuple[cfg.Config, str, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = _checkout(pr_repo, tmp_path, monkeypatch, "Project/_git/repo")
    az = _az(monkeypatch, _Az(head=checkout.head))
    persisted: list[bool] = []

    def recording(*args: Any, **kwargs: Any) -> None:
        persisted.append(bool(tracking._thread_sidecar_counts()))
        persist_observation(*args, **kwargs)

    monkeypatch.setattr(pr_ops, "_persist_pr_observation", recording)
    assert checkout.finalize() is True
    assert az.locked and not any(az.locked)
    assert persisted == [True]


def test_a_busy_publication_authority_is_never_waited_for_under_a_record_lock(
    pr_repo: tuple[cfg.Config, str, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = _checkout(pr_repo, tmp_path, monkeypatch, "Project/_git/repo")
    _az(monkeypatch, _Az(head=checkout.head))
    attempts: list[tuple[float | None, bool]] = []

    @contextmanager
    def busy(*, timeout: float | None = None) -> Iterator[None]:
        attempts.append((timeout, bool(tracking._thread_sidecar_counts())))
        raise pr_authority.PublicationAuthorityBusy()
        yield

    monkeypatch.setattr(pr_authority, "guard", busy)
    assert checkout.finalize() is False
    assert checkout.record().status != "finalized"
    assert any(locked for _, locked in attempts)
    assert all(timeout == 0 for timeout, locked in attempts if locked)


@pytest.mark.parametrize("changed", [False, True])
def test_an_observation_is_persisted_only_against_the_authority_it_was_read_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: bool,
) -> None:
    record = _tracked(tmp_path, monkeypatch, "wt-authority", [_pr()])
    _az(monkeypatch)
    observed = observe_active_prs(record, _config(_repo(tmp_path)))
    assert len(observed) == 1
    if changed:  # the tracked PR was updated after it was read
        moved = tracking.load_record(record.yaml_path)
        moved.prs[0].head_sha = "b" * 40
        tracking.save_record(moved)
    persist_active_prs(tracking.load_record(record.yaml_path), observed)
    stored = tracking.load_record(record.yaml_path).prs[0]
    assert (stored.state, stored.head_sha) == (("open", "b" * 40) if changed else ("merged", ""))


def _remote_reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Every ``git remote get-url`` launched from now on."""
    launched: list[tuple[str, ...]] = []
    git = git_ops.git

    def counting(*args: str, **kwargs: Any) -> Any:
        if args[:2] == ("remote", "get-url"):
            launched.append(args)
        return git(*args, **kwargs)

    monkeypatch.setattr(git_ops, "git", counting)
    return launched


def test_a_batch_reads_the_remote_once_and_the_next_decision_reads_it_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    launched = _remote_reads(monkeypatch)
    with remote_snapshots():
        assert all(observation_policy(_pr(), repo) is not None for _ in range(3))
    assert len(launched) == 1
    assert observation_policy(_pr(), repo) is not None and len(launched) == 2
    git_ops.git(
        "remote", "set-url", "origin", "https://example@dev.azure.com/example/Other/_git/repo", cwd=repo.anchor,
    )
    assert observation_policy(_pr(), repo) is None


def test_a_decision_reads_the_remote_once_even_when_its_provider_answer_is_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    az, launched = _az(monkeypatch), _remote_reads(monkeypatch)
    with one_read_per_pr():
        assert pull_for(_pr(), repo) and pull_for(_pr(), repo)
    assert len(az.reads) == 1 and len(launched) == 1


def test_every_pr_of_a_record_is_reconciled_with_one_remote_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    prs = [_pr(f"{_ORG}/Project/_git/repo/pullrequest/{number}", number=number) for number in (7, 8)]
    record = _tracked(tmp_path, monkeypatch, "wt-two", prs)
    az, launched = _az(monkeypatch), _remote_reads(monkeypatch)
    pr_ops._reconcile_active_pr(record, _config(_repo(tmp_path)))
    assert len(az.reads) == 2 and len(launched) == 1
    assert [pr.state for pr in tracking.load_record(record.yaml_path).prs] == ["merged", "merged"]


def test_the_picker_batch_reads_the_remote_once_for_every_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = [
        _tracked(
            tmp_path, monkeypatch, f"wt-picker-{number}",
            [_pr(f"{_ORG}/Project/_git/repo/pullrequest/{number}", number=number)],
        )
        for number in (7, 8)
    ]
    config = _config(_repo(tmp_path))
    monkeypatch.setattr(cfg, "detect_platform", lambda: "linux")
    monkeypatch.setattr(cfg, "load_config", lambda: config)
    monkeypatch.setattr(tracking, "list_records", lambda *a, **k: records)
    monkeypatch.setattr(reclaim, "resolve_bound_copilots", lambda: [])
    monkeypatch.setattr(sessions, "mux_status_many", lambda ids: {})
    monkeypatch.setattr(sessions, "worktree_session_lock_state", lambda rec: (False, []))
    az, launched = _az(monkeypatch), _remote_reads(monkeypatch)
    payload = picker_reconcile_cli.build_payload()
    assert payload["summary"]["pr_terminal_count"] == 2
    assert len(az.reads) == 2 and len(launched) == 1
