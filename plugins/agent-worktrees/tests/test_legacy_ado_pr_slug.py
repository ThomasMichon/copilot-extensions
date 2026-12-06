"""Legacy Azure DevOps PR records (empty provider, bare repo) resolve project/repo from their URL."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_worktrees import config as cfg, tracking
from agent_worktrees.finalize_open_pr_gate import assert_no_live_pr
from agent_worktrees.pr_reconcile import live_target_repo, tracked_pr_slug
from agent_worktrees.providers import PullResult

_VS = "https://org.visualstudio.com/Proj/_git/repo/pullrequest/7"


def _pr(*, url: str, repo: str = "", provider: str = "") -> tracking.PRRecord:
    return tracking.PRRecord(number=7, provider=provider, repo=repo, url=url)


def test_ado_pr_urls_name_the_project_and_repository() -> None:
    assert tracked_pr_slug(_pr(repo="repo", url=_VS)) == "Proj/repo"
    dev = "https://dev.azure.com/org/Proj/_git/repo/pullrequest/7"
    assert tracked_pr_slug(_pr(url=dev), "repo") == "Proj/repo"
    assert tracked_pr_slug(_pr(url=_VS.replace("/7", "/9")), "repo") is None  # another PR


def test_ado_pr_url_segments_are_decoded_once() -> None:
    spaced = "https://dev.azure.com/org/My%20Project/_git/my%20repo/pullrequest/7"
    assert tracked_pr_slug(_pr(url=spaced), "repo") == "My Project/my repo"


def test_live_reads_use_the_url_slug() -> None:
    prcfg = cfg.PRConfig(enabled=True, provider="azure-devops")
    assert live_target_repo(_pr(repo="repo", url=_VS), None, prcfg) == "Proj/repo"


class _AdoProvider:
    name = "azure-devops"

    def get_pull(self, repo: str, number: int, *, api_base: str = "", token: str | None = None) -> PullResult:
        if repo != "o/r":
            raise RuntimeError(f"Azure DevOps repo must be 'project/repo', got {repo!r}")
        return PullResult(number=number, state="closed", merged=True)

    def authority_endpoint(self, api_base: str = "") -> str:
        return "https://x"

    def find_pull_by_head(self, repo: str, head: str, *, api_base: str = "", token: str | None = None) -> None:
        return None


def test_a_completed_legacy_ado_pr_heals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import agent_worktrees.providers as prov

    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(tracking, "_owning_tracking_dir", lambda worktree_id, repo=None: tmp_path)
    monkeypatch.setattr(prov, "get_provider", lambda name: _AdoProvider())
    monkeypatch.setattr(prov, "account_token_for_slug", lambda slug, prcfg: "t")
    rec = tracking.WorktreeRecord(
        worktree_id="wt-ado", branch="worktree/wt-ado", worktree_path=str(tmp_path / "wt-ado"),
        repo="r", machine="m", platform="linux", started_at="2026-06-01T10:00:00",
        last_resumed_at="2026-06-01T10:00:00", resume_count=0, title=None, status="active",
        completed_at=None, sessions=None,
        prs=[tracking.PRRecord(state="open", number=7, provider="", repo="r",
                               url="https://x/o/_git/r/pullrequest/7")],
    )
    tracking.save_record(rec)
    config = cfg.Config(
        srcroot="/s", machine="m", platform="linux", repo_name="ext",
        repos={"ext": cfg.RepoConfig(
            anchor="/a", worktree_root="/w", pr=cfg.PRConfig(enabled=True, provider="azure-devops"),
        )},
    )
    assert assert_no_live_pr(rec, config, "wt-ado") is True
    active = tracking.load_record(rec.yaml_path).prs[0]
    assert active.state == "merged"
