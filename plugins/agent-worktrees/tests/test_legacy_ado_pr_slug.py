"""Legacy Azure DevOps PR records (empty provider, bare repo) resolve project/repo from their URL."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import config as cfg, obligations, pr_ops, tracking
from agent_worktrees.finalize_open_pr_gate import (
    assert_no_live_pr, one_read_per_pr, pull_for, trusted_target,
)
from agent_worktrees.pr_reconcile import (
    UNTRUSTED_LIVE_TARGET, live_target_repo, require_verified_target, tracked_pr_slug,
)
from agent_worktrees.providers import ProviderError, PullResult
from agent_worktrees.providers import azure_devops
from agent_worktrees.pr_observation_config import ObservationConfig

_ORG = "https://org.visualstudio.com"
_VS = f"{_ORG}/Proj/_git/repo/pullrequest/7"


def _pr(*, url: str, repo: str = "", provider: str = "") -> tracking.PRRecord:
    return tracking.PRRecord(number=7, provider=provider, repo=repo, url=url)


def _prcfg(api_base: str = _ORG) -> cfg.PRConfig:
    return cfg.PRConfig(enabled=True, provider="azure-devops", api_base=api_base)


def test_ado_pr_urls_name_the_project_and_repository() -> None:
    assert tracked_pr_slug(_pr(repo="repo", url=_VS)) == "Proj/repo"
    dev = "https://dev.azure.com/org/Proj/_git/repo/pullrequest/7"
    assert tracked_pr_slug(_pr(url=dev), "repo") == "Proj/repo"
    assert tracked_pr_slug(_pr(url=_VS.replace("/7", "/9")), "repo") is None  # another PR


def test_ado_pr_url_segments_are_decoded_once() -> None:
    spaced = "https://dev.azure.com/org/My%20Project/_git/my%20repo/pullrequest/7"
    assert tracked_pr_slug(_pr(url=spaced), "repo") == "My Project/my repo"


def test_only_the_whole_ado_route_names_a_pr() -> None:
    dev = "https://dev.azure.com"
    collection = f"{_ORG}/DefaultCollection/Proj/_git/repo/pullrequest/7"
    assert tracked_pr_slug(_pr(url=collection), "repo") == "Proj/repo"
    for url in (
        f"{dev}/Proj/_git/repo/pullrequest/7",  # organization missing
        f"{dev}/org/extra/Proj/_git/repo/pullrequest/7",
        f"{_ORG}/extra/Proj/_git/repo/pullrequest/7",
        f"{_ORG}/Proj/_git/repo/extra/pullrequest/7",
        "https://elsewhere.example/org/Proj/_git/repo/pullrequest/7",
        f"{dev}/org/../other/Proj/_git/repo/pullrequest/7",
        f"{dev}/org/%2e%2e/_git/repo/pullrequest/7",
        f"{_ORG}/./Proj/_git/repo/pullrequest/7",
        f"{dev}/org//Proj/_git/repo/pullrequest/7",
    ):
        assert tracked_pr_slug(_pr(url=url), "repo") is None, url


def test_a_git_segment_in_a_gitea_instance_prefix_still_resolves() -> None:
    gitea = "https://forge.example/services/_git/gitea/owner/repo/pulls/7"
    assert tracked_pr_slug(_pr(url=gitea), "repo", gitea[: gitea.index("/owner")]) == "owner/repo"


def test_an_unparseable_pr_url_is_unresolvable() -> None:
    assert tracked_pr_slug(_pr(url="https://[bad/Proj/_git/repo/pullrequest/7"), "repo") is None


def test_the_effective_provider_selects_the_url_grammar() -> None:
    gh = "https://github.com/o/r/pull/7"
    assert tracked_pr_slug(_pr(url=_VS), "repo", provider="azure-devops") == "Proj/repo"
    assert tracked_pr_slug(_pr(url=gh), "repo", provider="azure-devops") is None
    for kind in ("github", "gitea"):
        assert tracked_pr_slug(_pr(url=_VS), "repo", provider=kind) is None
        assert tracked_pr_slug(_pr(url=gh), "repo", provider=kind) == "o/r"
    # A record's own provider wins over the configured one.
    assert tracked_pr_slug(_pr(url=_VS, provider="github"), "repo", provider="azure-devops") is None
    gh_cfg = cfg.PRConfig(enabled=True, provider="github", api_base="https://org.visualstudio.com")
    assert live_target_repo(_pr(repo="repo", url=_VS), None, gh_cfg) is None


def test_only_the_url_path_names_the_pr() -> None:
    assert tracked_pr_slug(_pr(url=f"{_VS}?_a=files&id=9#/pullrequest/9"), "repo") == "Proj/repo"
    assert tracked_pr_slug(_pr(url=f"{_VS}/"), "repo") == "Proj/repo"
    assert tracked_pr_slug(_pr(url=f"{_VS}//"), "repo") is None
    hidden = f"{_ORG}/Proj/_git/repo/pullrequest/9?next=/pullrequest/7"
    assert tracked_pr_slug(_pr(url=hidden), "repo") is None


def test_live_reads_use_a_trusted_url_slug() -> None:
    assert live_target_repo(_pr(repo="repo", url=_VS), None, _prcfg()) == "Proj/repo"
    assert live_target_repo(_pr(repo="o/r", url=_VS), None, _prcfg()) == "o/r"
    other_org = _prcfg("https://other.visualstudio.com")
    assert live_target_repo(_pr(repo="repo", url=_VS), None, other_org) is None


def test_untrusted_url_reports_no_live_evidence_without_a_provider_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_read(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("provider must not be queried")

    monkeypatch.setattr("agent_worktrees.pr_observation.configured_snapshot", no_read)
    config = cfg.Config(srcroot="/s", machine="m", platform="linux", repo_name="ext", repos={})
    prcfg = _prcfg("https://other.visualstudio.com")
    result = pr_ops._live_pr_state(None, _pr(repo="repo", url=_VS), config, prcfg=prcfg)
    assert result == {"live_error": UNTRUSTED_LIVE_TARGET}


@pytest.mark.parametrize(("tracked", "endpoint", "trusted"), [
    (_VS, "https://dev.azure.com/org", True),
    ("https://dev.azure.com/ORG/Proj/_git/repo/pullrequest/7", _ORG, True),
    (_VS, "https://dev.azure.com/other", False),
    ("https://dev.azure.com/org/Proj/_git/repo/pullrequest/7", "https://other.visualstudio.com", False),
    (_VS, "https://dev.azure.com", False),  # a host-only endpoint names no organization
    (_VS, "https://dev.azure.com/", False),
])
def test_ado_trust_compares_organizations_across_host_forms(
    tracked: str, endpoint: str, trusted: bool,
) -> None:
    assert bool(trusted_target(_pr(repo="repo", url=tracked), _prcfg(endpoint))) is trusted


def _az_show(monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]) -> None:
    def run_cli(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

    monkeypatch.setattr(azure_devops, "run_cli", run_cli)


def test_ado_get_pull_reports_the_response_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = azure_devops.AzureDevOpsProvider()
    target = {"name": "repo", "project": {"name": "Proj"}}
    _az_show(monkeypatch, {"status": "completed", "repository": target})
    pull = provider.get_pull("Proj/repo", 7, api_base=_ORG)
    assert (pull.target_project, pull.target_repository) == ("Proj", "repo")
    by_id = {"name": "repo", "id": "R1", "project": {"name": "Proj", "id": "P1"}}
    _az_show(monkeypatch, {"status": "completed", "repository": by_id})
    pull = provider.get_pull("P1/R1", 7, api_base=_ORG)
    assert (pull.target_project_id, pull.target_repository_id) == ("P1", "R1")
    _az_show(monkeypatch, {"status": "completed", "repository": {"name": 3}})
    with pytest.raises(ProviderError):
        provider.get_pull("Proj/repo", 7, api_base=_ORG)


@pytest.mark.parametrize(("url", "project", "name", "trusted"), [
    (_VS, "proj", "REPO", True), (_VS, "Proj", "other", False), (_VS, "Other", "repo", False),
    (_VS, "", "", False),
    # A URL can name the project and repository by ID, as live status accepts.
    (f"{_ORG}/P1/_git/R1/pullrequest/7", "Proj", "repo", True),
    (f"{_ORG}/P2/_git/R1/pullrequest/7", "Proj", "repo", False),
])
def test_a_url_derived_read_requires_the_response_to_name_its_repository(
    url: str, project: str, name: str, trusted: bool,
) -> None:
    class Provider:
        name = "azure-devops"

        def get_pull(self, repo: str, number: int, **kwargs: Any) -> PullResult:
            return PullResult(
                number=number, target_project=project, target_repository=name,
                target_project_id="P1" if project else "", target_repository_id="R1" if name else "",
            )

    slug = tracked_pr_slug(_pr(url=url), "repo")
    assert slug is not None
    guarded = require_verified_target(Provider(), _pr(repo="repo", url=url))
    if trusted:
        assert guarded.get_pull(slug, 7).number == 7
    else:
        with pytest.raises(RuntimeError):
            guarded.get_pull(slug, 7)
    assert require_verified_target(Provider(), _pr(repo="Proj/repo", url=_VS)).__class__ is Provider


class _AdoProvider:
    name = "azure-devops"

    def __init__(self, verified: bool = True) -> None:
        self.target = ("o", "r") if verified else ("", "")

    def get_pull(self, repo: str, number: int, *, api_base: str = "", token: str | None = None) -> PullResult:
        if repo != "o/r":
            raise RuntimeError(f"Azure DevOps repo must be 'project/repo', got {repo!r}")
        return PullResult(
            number=number, state="closed", merged=True,
            target_project=self.target[0], target_repository=self.target[1],
        )

    def authority_endpoint(self, api_base: str = "") -> str:
        return "https://dev.azure.com/x"

    def find_pull_by_head(self, repo: str, head: str, *, api_base: str = "", token: str | None = None) -> None:
        return None


@pytest.mark.parametrize(
    ("verified", "state", "claim"), [(True, "merged", "released"), (False, "open", "active")],
)
def test_a_completed_legacy_ado_pr_heals_only_when_its_target_is_proven(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified: bool, state: str, claim: str,
) -> None:
    import agent_worktrees.providers as prov

    url = "https://dev.azure.com/x/o/_git/r/pullrequest/7"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(tracking, "_owning_tracking_dir", lambda worktree_id, repo=None: tmp_path)
    monkeypatch.setattr(prov, "get_provider", lambda name: _AdoProvider(verified))
    monkeypatch.setattr(prov, "account_token_for_slug", lambda slug, prcfg: "t")
    rec = tracking.WorktreeRecord(
        worktree_id="wt-ado", branch="worktree/wt-ado", worktree_path=str(tmp_path / "wt-ado"),
        repo="r", machine="m", platform="linux", started_at="2026-06-01T10:00:00",
        last_resumed_at="2026-06-01T10:00:00", resume_count=0, title=None, status="active",
        completed_at=None, sessions=None,
        prs=[tracking.PRRecord(state="open", number=7, provider="", repo="r", url=url)],
        resources=[tracking.ResourceClaim(
            kind="pr", ref=url, created_at="2026-06-01T10:00:00", state=obligations.ACTIVE,
        )],
    )
    tracking.save_record(rec)
    config = cfg.Config(
        srcroot="/s", machine="m", platform="linux", repo_name="ext",
        repos={"ext": cfg.RepoConfig(
            anchor="/a", worktree_root="/w", pr=cfg.PRConfig(enabled=True, provider="azure-devops"),
        )},
    )
    # The finalize gate opens only once the response proved the target.
    assert assert_no_live_pr(rec, config, "wt-ado") is verified
    saved = tracking.load_record(rec.yaml_path)
    assert saved.prs[0].state == state
    assert [c.state for c in saved.resources if c.ref == url] == [claim]


class _SnapshotProvider:
    name = "azure-devops"

    def __init__(self, target: tuple[str, str]) -> None:
        self.target = target
        self.pulls = 0

    def get_pull(self, repo: str, number: int, **kwargs: Any) -> PullResult:
        self.pulls += 1
        return PullResult(number=number, target_project=self.target[0], target_repository=self.target[1])

    def get_snapshot(self, repo: str, number: int, **kwargs: Any) -> str:
        return "snapshot"

    def get_configured_snapshot(self, repo: str, number: int, **kwargs: Any) -> str:
        return "snapshot"

    def authority_endpoint(self, api_base: str = "") -> str:
        return _ORG


def _counting_az_show(monkeypatch: pytest.MonkeyPatch, target: dict[str, Any]) -> list[list[str]]:
    calls: list[list[str]] = []
    payload = json.dumps({"status": "completed", "repository": target})

    def run_cli(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, payload, "")

    monkeypatch.setattr(azure_devops, "run_cli", run_cli)
    return calls


@pytest.mark.parametrize("configured", [True, False])
def test_a_plain_snapshot_validates_its_own_response_in_one_read(
    monkeypatch: pytest.MonkeyPatch, configured: bool,
) -> None:
    provider = require_verified_target(azure_devops.AzureDevOpsProvider(), _pr(repo="repo", url=_VS))
    disabled = ObservationConfig(enabled=False)

    def read() -> Any:
        if configured:
            return provider.get_configured_snapshot("Proj/repo", 7, api_base=_ORG, observation=disabled)
        return provider.get_snapshot("Proj/repo", 7, api_base=_ORG)

    calls = _counting_az_show(monkeypatch, {"name": "repo", "project": {"name": "Other"}})
    with pytest.raises(ProviderError, match="project"):
        read()
    assert len(calls) == 1
    calls = _counting_az_show(monkeypatch, {"name": "R1", "id": "x", "project": {"name": "Proj"}})
    with pytest.raises(ProviderError, match="repository"):
        read()
    calls = _counting_az_show(monkeypatch, {"name": "repo", "project": {"name": "Proj"}})
    assert read().merged is True
    assert len(calls) == 1


def test_disabled_observation_status_refuses_an_unproven_target(monkeypatch: pytest.MonkeyPatch) -> None:
    import agent_worktrees.providers as prov

    monkeypatch.setattr(prov, "account_token_for_slug", lambda slug, prcfg: "t")
    calls = _counting_az_show(monkeypatch, {"name": "repo", "project": {"name": "Other"}})
    config = cfg.Config(srcroot="/s", machine="m", platform="linux", repo_name="ext", repos={})
    prcfg = cfg.PRConfig(
        enabled=True, provider="azure-devops", api_base=_ORG, observation=ObservationConfig(enabled=False),
    )
    result = pr_ops._live_pr_state(None, _pr(repo="repo", url=_VS), config, prcfg=prcfg)
    assert result is not None and "project" in str(result.get("live_error"))
    assert len(calls) == 1


def test_a_verified_read_never_reuses_an_unverified_cached_read(monkeypatch: pytest.MonkeyPatch) -> None:
    import agent_worktrees.providers as prov
    from types import SimpleNamespace

    monkeypatch.setattr(prov, "get_provider", lambda name: _SnapshotProvider(("Other", "repo")))
    monkeypatch.setattr(prov, "account_token_for_slug", lambda slug, prcfg: "t")
    repo = SimpleNamespace(pr=_prcfg())
    with one_read_per_pr():
        assert pull_for(_pr(repo="Proj/repo", url=_VS), repo)
        assert pull_for(_pr(repo="repo", url=_VS), repo) is None

def test_an_oversized_or_slash_bearing_url_is_unresolvable() -> None:
    huge = f"{_ORG}/Proj/_git/repo/pullrequest/{'9' * 5000}"
    assert tracked_pr_slug(_pr(url=huge), "repo") is None
    for url in (
        f"{_ORG}/Pro%2Fj/_git/repo/pullrequest/7",
        f"{_ORG}/Proj/_git/re%2fpo/pullrequest/7",
    ):
        assert tracked_pr_slug(_pr(url=url), "repo") is None, url


@pytest.mark.parametrize(("endpoint", "trusted"), [
    ("https://org.visualstudio.com/DefaultCollection", True),
    ("https://dev.azure.com/org/extra", False),
    ("https://dev.azure.com/org/..", False),
    ("https://dev.azure.com/org/./x", False),
    ("https://org.visualstudio.com/other", False),
    ("https://org.visualstudio.com/?x=1", False),
    ("http://dev.azure.com/org", False),
])
def test_a_configured_ado_endpoint_must_be_an_organization_root(endpoint: str, trusted: bool) -> None:
    assert bool(trusted_target(_pr(repo="repo", url=_VS), _prcfg(endpoint))) is trusted


def test_only_a_url_derived_slug_matches_across_ado_host_forms() -> None:
    alias = _prcfg("https://dev.azure.com/org")
    assert trusted_target(_pr(repo="repo", url=_VS), alias)
    # A stored ``project/repo`` is read without target proof: strict origin.
    assert trusted_target(_pr(repo="Proj/repo", url=_VS), alias) is None
    assert trusted_target(_pr(repo="Proj/repo", url=_VS), _prcfg())


_NUMERIC_URL = f"{_ORG}/7/_git/repo/pullrequest/7"
_NUMERIC_TARGET = {"name": "repo", "project": {"name": "Proj", "id": 7}}


@pytest.mark.parametrize("configured", [True, False])
def test_a_plain_snapshot_rejects_a_numeric_target_field(
    monkeypatch: pytest.MonkeyPatch, configured: bool,
) -> None:
    provider = require_verified_target(azure_devops.AzureDevOpsProvider(), _pr(repo="repo", url=_NUMERIC_URL))
    calls = _counting_az_show(monkeypatch, _NUMERIC_TARGET)
    with pytest.raises(ProviderError, match="must be a string"):
        if configured:
            provider.get_configured_snapshot(
                "7/repo", 7, api_base=_ORG, observation=ObservationConfig(enabled=False),
            )
        else:
            provider.get_snapshot("7/repo", 7, api_base=_ORG)
    assert len(calls) == 1


@pytest.mark.parametrize(("target", "error"), [
    (_NUMERIC_TARGET, "must be a string"),
    ({"name": "repo", "project": {"name": "Other"}}, "project"),
    ({"name": "repo", "project": {"name": "Proj", "id": "7"}}, None),
])
def test_a_native_snapshot_holds_its_own_response_to_strict_target_parsing(
    monkeypatch: pytest.MonkeyPatch, target: dict[str, Any], error: str | None,
) -> None:
    from agent_worktrees.providers import azure_observation_reads

    reads: list[str] = []

    class Reader:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def pr(self) -> dict[str, Any]:
            reads.append("pr")
            return {"status": "completed", "repository": target}

    monkeypatch.setattr(azure_observation_reads, "AdoReader", Reader)
    provider = require_verified_target(azure_devops.AzureDevOpsProvider(), _pr(repo="repo", url=_NUMERIC_URL))
    if error is None:
        assert provider.get_configured_snapshot("7/repo", 7, api_base=_ORG).merged is True
    else:
        with pytest.raises(ProviderError, match=error):
            provider.get_configured_snapshot("7/repo", 7, api_base=_ORG)
    assert reads == ["pr"]


def test_legacy_ado_pr_status_command_heals_and_reports_in_bounded_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_worktrees.providers as prov

    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(tracking, "_owning_tracking_dir", lambda worktree_id, repo=None: tmp_path)
    monkeypatch.setattr(prov, "account_token_for_slug", lambda slug, prcfg: "t")
    calls = _counting_az_show(monkeypatch, {"name": "repo", "project": {"name": "Proj"}})
    rec = tracking.WorktreeRecord(
        worktree_id="wt-cmd", branch="worktree/wt-cmd", worktree_path=str(tmp_path / "wt-cmd"),
        repo="ext", machine="m", platform="linux", started_at="2026-06-01T10:00:00",
        last_resumed_at="2026-06-01T10:00:00", resume_count=0, title=None, status="active",
        completed_at=None, sessions=None,
        prs=[tracking.PRRecord(state="open", number=7, provider="", repo="repo", url=_VS)],
    )
    tracking.save_record(rec)
    prcfg = cfg.PRConfig(
        enabled=True, provider="azure-devops", api_base=_ORG, observation=ObservationConfig(enabled=False),
    )
    config = cfg.Config(
        srcroot="/s", machine="m", platform="linux", repo_name="ext",
        repos={"ext": cfg.RepoConfig(anchor="/a", worktree_root="/w", pr=prcfg)},
    )
    result = pr_ops.pr_status("wt-cmd", config=config, prcfg=prcfg)
    assert result["state"] == "merged"
    assert "live_error" not in result
    # One reconciliation read and one plain snapshot read; no duplicate target read.
    assert len(calls) == 2, calls
    assert tracking.load_record(rec.yaml_path).prs[0].state == "merged"
    calls.clear()
    assert pr_ops.pr_status("wt-cmd", config=config, prcfg=prcfg)["state"] == "merged"
    # A merged PR without a live claim is no longer reconciled.
    assert len(calls) == 1, calls
