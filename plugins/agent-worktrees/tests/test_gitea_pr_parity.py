"""Gitea PR parity tests for claims sweep (`pr_merged`) and repository PR inventories."""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from machine_transport import LocalExecutionContext

import agent_worktrees.__main__ as m
from agent_worktrees import (
    claim_history,
    config as cfg,
    pr_config,
    providers,
    record_reporting,
    sweep,
    tracking,
    tracking_claims,
)
from agent_worktrees.providers import gitea
from agent_worktrees.providers.base import ProviderError, PullResult
from agent_worktrees.providers.gitea import GiteaProvider

GITEA_BASE = "https://gitea.example.test"


@pytest.mark.parametrize("count", ["", "invalid"])
def test_gitea_failed_curl_with_usable_json_still_requires_count_for_recovery(
    monkeypatch: pytest.MonkeyPatch, count: str,
) -> None:
    monkeypatch.setattr(gitea, "run_cli", lambda argv, **_: subprocess.CompletedProcess(
        argv, 56, f"[]\n{count}\n200", "",
    ))
    with pytest.raises(ProviderError) as error:
        GiteaProvider()._curl("GET", f"{GITEA_BASE}/api/v1/repos/example/widgets/pulls", "fixture")
    assert error.value.error_kind == "transport_failure"
    assert error.value.details["exit_code"] == 56


def test_gitea_failed_curl_recovers_a_no_content_response(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gitea, "run_cli", lambda argv, **_: subprocess.CompletedProcess(argv, 56, "\n204", ""))
    assert GiteaProvider()._curl("DELETE", f"{GITEA_BASE}/api/v1/example", "fixture") == (204, "")


def _gitea_config(
    api_base: str = GITEA_BASE,
    *,
    token_env: str = "TEST_GITEA_TOKEN",
    provider: str = "gitea",
) -> cfg.Config:
    return cfg.Config(
        srcroot="/tmp/src",
        machine="worker-a",
        platform="linux",
        repo_name="demo",
        repos={
            "demo": cfg.RepoConfig(
                anchor="/tmp/src/demo",
                worktree_root="/tmp/src/worktrees",
                pr=cfg.PRConfig(
                    enabled=True,
                    provider=provider,
                    api_base=api_base,
                    token_env=token_env,
                ),
            ),
        },
    )


def _gitea_row(
    number: int = 1,
    *,
    base_url: str = GITEA_BASE,
    repo: str = "example/widgets",
    **changes: Any,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "number": number,
        "html_url": f"{base_url}/{repo}/pulls/{number}",
        "state": "open",
        "merged": False,
        "title": f"Change {number}",
        "created_at": "2026-01-01T00:00:00Z",
        "user": {"login": "author-a"},
        "head": {"sha": "a" * 40, "ref": f"pr/change-{number}"},
        "base": {"ref": "dev", "sha": "b" * 40, "repo": {"full_name": repo}},
        "body": "",
    }
    row.update(changes)
    return row


def _mock_gitea_pages(
    monkeypatch: pytest.MonkeyPatch,
    pages: list[tuple[int, Any, int | None]],
) -> list[str]:
    calls: list[str] = []

    def invoke(argv: list[str], **_options: Any) -> subprocess.CompletedProcess[str]:
        url = next(part for part in argv if part.startswith("http"))
        calls.append(url)
        page = int(url.split("page=")[1].split("&")[0])
        status, rows, count = pages[page - 1]
        body = rows if isinstance(rows, str) else json.dumps(rows)
        footer = argv[argv.index("-w") + 1]
        if "%header{x-total-count}" in footer:
            count_text = "" if count is None else str(count)
            footer = footer.replace("%header{x-total-count}", count_text)
        footer = footer.replace("%{http_code}", str(status))
        return subprocess.CompletedProcess(argv, 0, body + footer, "")

    monkeypatch.setattr(gitea, "run_cli", invoke)
    return calls


# ── sweep.pr_merged() Gitea support ──────────────────────────────────────────

def test_gitea_pr_url_parts_parses_valid_and_rejects_invalid() -> None:
    assert sweep._gitea_pr_url_parts(f"{GITEA_BASE}/owner/repo/pulls/123") == (
        "https", "gitea.example.test", None, "", "owner/repo", 123,
    )
    assert sweep._gitea_pr_url_parts(
        "http://gitea.example.test:3000/gitea/owner/repo/pulls/45/",
    ) == ("http", "gitea.example.test", 3000, "/gitea", "owner/repo", 45)
    assert sweep._gitea_pr_url_parts(
        tracking_claims.canonicalize_ref("pr", f"{GITEA_BASE}/owner/repo/pulls/9"),
    ) == ("https", "gitea.example.test", None, "", "owner/repo", 9)
    for bad in (
        f"issue:{GITEA_BASE}/owner/repo/pulls/9",
        f"{GITEA_BASE}/owner/repo/pull/9",
        f"{GITEA_BASE}/owner/repo/pulls/0",
        f"{GITEA_BASE}/owner/repo/pulls/9?tab=files",
        f"{GITEA_BASE}/owner/repo/pulls/9#discussion",
        "https://user:pass@gitea.example.test/owner/repo/pulls/9",
        f"{GITEA_BASE}/../repo/pulls/9",
        "owner/repo#9",
        "123",
    ):
        assert sweep._gitea_pr_url_parts(bad) is None


def test_gitea_pr_merged_tri_state_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    conf = _gitea_config()
    monkeypatch.setenv("TEST_GITEA_TOKEN", "synthetic-token")
    url = f"{GITEA_BASE}/owner/repo/pulls/123"
    seen: list[tuple[str, int, str, str | None]] = []

    class _FakeGitea:
        name = "gitea"

        def __init__(self, result: PullResult | Exception) -> None:
            self._result = result

        def get_pull(
            self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        ) -> PullResult:
            seen.append((repo, number, api_base, token))
            if isinstance(self._result, Exception):
                raise self._result
            return self._result

    monkeypatch.setattr(
        providers, "get_provider",
        lambda _name: _FakeGitea(PullResult(number=123, state="merged", merged=True)),
    )
    assert sweep.pr_merged(url, conf) is True
    assert seen == [("owner/repo", 123, GITEA_BASE, "synthetic-token")]

    monkeypatch.setattr(
        providers, "get_provider",
        lambda _name: _FakeGitea(PullResult(number=123, state="open", merged=False)),
    )
    assert sweep.pr_merged(url, conf) is None

    monkeypatch.setattr(
        providers, "get_provider",
        lambda _name: _FakeGitea(PullResult(number=123, state="closed", merged=False)),
    )
    assert sweep.pr_merged(url, conf) is None

    monkeypatch.setattr(
        providers, "get_provider",
        lambda _name: _FakeGitea(ProviderError("HTTP 500")),
    )
    assert sweep.pr_merged(url, conf) is None


def test_gitea_pr_merged_spares_unconfigured_host_and_missing_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conf = _gitea_config(api_base=f"{GITEA_BASE}/gitea")
    monkeypatch.setattr(
        pr_config, "resolve_repo_config_for_slug",
        lambda *_a, **_k: pr_config.ForeignRepoResolution(None),
    )

    def _forbidden(_name: str) -> Any:
        raise AssertionError("provider should not be called")

    monkeypatch.setattr(providers, "get_provider", _forbidden)
    assert sweep.pr_merged("https://unconfigured.example.test/owner/repo/pulls/7", conf) is None
    assert sweep.pr_merged(f"{GITEA_BASE}/owner/repo/pulls/7", conf) is None
    # Deployment prefix comparison must be case-sensitive (/Gitea != /gitea).
    assert sweep.pr_merged(f"{GITEA_BASE}/Gitea/owner/repo/pulls/7", conf) is None
    monkeypatch.delenv("TEST_GITEA_TOKEN", raising=False)
    assert sweep.pr_merged(f"{GITEA_BASE}/gitea/owner/repo/pulls/7", conf) is None


def test_gitea_pr_merged_matches_explicit_default_port_and_rejects_mismatched_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conf = _gitea_config(api_base="https://gitea.example.test:443")
    monkeypatch.setenv("TEST_GITEA_TOKEN", "synthetic-token")

    class _FakeGitea:
        def get_pull(
            self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        ) -> PullResult:
            return PullResult(number=number, state="merged", merged=True)

    monkeypatch.setattr(providers, "get_provider", lambda _name: _FakeGitea())
    assert sweep.pr_merged("https://gitea.example.test/owner/repo/pulls/12", conf) is True
    assert sweep.pr_merged("https://gitea.example.test:443/owner/repo/pulls/12", conf) is True
    assert sweep.pr_merged("https://gitea.example.test:8443/owner/repo/pulls/12", conf) is None
    # Scheme mismatch (http vs https) must never match even on default ports.
    assert sweep.pr_merged("http://gitea.example.test/owner/repo/pulls/12", conf) is None
    assert sweep.pr_merged("http://gitea.example.test:80/owner/repo/pulls/12", conf) is None


@pytest.mark.parametrize("gitea_remote", [
    "https://forge.example.test/gitea/team/service.git",
    "git@forge.example.test:team/service.git",
    "ssh://git@forge.example.test:2222/team/service.git",
])
def test_gitea_pr_merged_disambiguates_shared_slug_across_authorities(
    monkeypatch: pytest.MonkeyPatch, gitea_remote: str,
) -> None:
    from agent_worktrees import repos as repos_mod

    github_conf = _gitea_config(api_base="", provider="github")
    gitea_foreign = cfg.Config(
        srcroot="/tmp/src",
        machine="worker-a",
        platform="linux",
        repo_name="svc-gitea",
        repos={
            "svc-gitea": cfg.RepoConfig(
                anchor="/tmp/gitea-svc",
                worktree_root="/tmp/gitea-svc-wt",
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="gitea",
                    api_base="https://forge.example.test/gitea",
                    token_env="DISAMBIG_GITEA_TOKEN",
                ),
            ),
        },
    )
    monkeypatch.setenv("DISAMBIG_GITEA_TOKEN", "gitea-tok")
    monkeypatch.setattr(repos_mod, "list_repos", lambda **_k: [
        repos_mod.RepoEntry(name="svc-gh", remote="https://github.com/team/service.git"),
        repos_mod.RepoEntry(name="svc-gitea", remote=gitea_remote),
    ])
    monkeypatch.setattr(cfg, "load_project_config", lambda name: gitea_foreign)

    class _FakeGitea:
        def get_pull(
            self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        ) -> PullResult:
            return PullResult(number=number, state="merged", merged=True)

    monkeypatch.setattr(providers, "get_provider", lambda _name: _FakeGitea())
    assert sweep.pr_merged(
        "https://forge.example.test/gitea/team/service/pulls/88", github_conf,
    ) is True
    assert sweep.pr_merged(
        "https://forge.example.test/Gitea/team/service/pulls/88", github_conf,
    ) is None

    # Two registered repos at the SAME authority remain ambiguous and are spared.
    monkeypatch.setattr(repos_mod, "list_repos", lambda **_k: [
        repos_mod.RepoEntry(name="svc-a", remote=gitea_remote),
        repos_mod.RepoEntry(name="svc-b", remote="https://forge.example.test/gitea/team/service"),
    ])
    assert sweep.pr_merged(
        "https://forge.example.test/gitea/team/service/pulls/88", github_conf,
    ) is None


def test_gitea_pr_merged_ignores_unreadable_unrelated_host_ssh_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import repos as repos_mod

    github_conf = _gitea_config(api_base="", provider="github")
    gitea_foreign = cfg.Config(
        srcroot="/tmp/src",
        machine="worker-a",
        platform="linux",
        repo_name="svc-gitea",
        repos={
            "svc-gitea": cfg.RepoConfig(
                anchor="/tmp/gitea-svc",
                worktree_root="/tmp/gitea-svc-wt",
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="gitea",
                    api_base="https://forge.example.test/gitea",
                    token_env="MIXED_GITEA_TOKEN",
                ),
            ),
        },
    )
    monkeypatch.setenv("MIXED_GITEA_TOKEN", "gitea-tok")
    monkeypatch.setattr(repos_mod, "list_repos", lambda **_k: [
        repos_mod.RepoEntry(name="broken-gh", remote="git@github.com:team/service.git"),
        repos_mod.RepoEntry(
            name="svc-gitea",
            remote="https://forge.example.test/gitea/team/service.git",
        ),
    ])

    def _load(name: str) -> cfg.Config:
        if name == "broken-gh":
            raise ValueError("unreadable unrelated github project config")
        return gitea_foreign

    monkeypatch.setattr(cfg, "load_project_config", _load)

    class _FakeGitea:
        def get_pull(
            self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        ) -> PullResult:
            return PullResult(number=number, state="merged", merged=True)

    monkeypatch.setattr(providers, "get_provider", lambda _name: _FakeGitea())
    assert sweep.pr_merged(
        "https://forge.example.test/gitea/team/service/pulls/88", github_conf,
    ) is True


def test_gitea_pr_merged_authorizes_split_host_ssh_remote_and_shared_slug_related_bindings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import repos as repos_mod

    github_conf = _gitea_config(api_base="", provider="github")
    split_host_foreign = cfg.Config(
        srcroot="/tmp/src",
        machine="worker-a",
        platform="linux",
        repo_name="svc-split",
        repos={
            "svc-split": cfg.RepoConfig(
                anchor="/tmp/split-svc",
                worktree_root="/tmp/split-svc-wt",
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="gitea",
                    api_base="https://forge.example.test",
                    token_env="SPLIT_HOST_GITEA_TOKEN",
                ),
            ),
        },
    )
    monkeypatch.setenv("SPLIT_HOST_GITEA_TOKEN", "split-tok")
    monkeypatch.setattr(repos_mod, "list_repos", lambda **_k: [
        repos_mod.RepoEntry(name="broken-gh", remote="git@github.com:team/service.git"),
        repos_mod.RepoEntry(name="svc-split", remote="git@ssh.forge.example.test:team/service.git"),
    ])

    def _load(name: str) -> cfg.Config:
        if name == "broken-gh":
            raise ValueError("unreadable unrelated github project config")
        return split_host_foreign

    monkeypatch.setattr(cfg, "load_project_config", _load)

    class _FakeGitea:
        def get_pull(
            self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        ) -> PullResult:
            return PullResult(number=number, state="merged", merged=True)

    monkeypatch.setattr(providers, "get_provider", lambda _name: _FakeGitea())
    assert sweep.pr_merged(
        "https://forge.example.test/team/service/pulls/91", github_conf,
    ) is True

    # Checkout-free related bindings sharing a slug across GitHub and Gitea
    # disambiguate cleanly by authority when no remote is registered.
    monkeypatch.setattr(repos_mod, "list_repos", lambda **_k: [])
    related_conf = cfg.Config(
        srcroot="/tmp/src",
        machine="worker-a",
        platform="linux",
        repo_name="demo",
        repos={
            "demo": cfg.RepoConfig(
                anchor="/tmp/src/demo",
                worktree_root="/tmp/src/worktrees",
            ),
        },
        checkout_free_pr={
            "gh-rel": cfg.PRConfig(
                enabled=True, provider="github", repository="team/service",
            ),
            "gt-rel": cfg.PRConfig(
                enabled=True,
                provider="gitea",
                api_base="https://forge.example.test",
                repository="team/service",
                token_env="SPLIT_HOST_GITEA_TOKEN",
            ),
        },
    )
    assert sweep.pr_merged(
        "https://forge.example.test/team/service/pulls/92", related_conf,
    ) is True


def test_gitea_pr_merged_fails_closed_when_owning_config_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import repos as repos_mod

    # Active project happens to share the same Gitea host; unreadable foreign
    # project config must NOT silently fall back to the active project's token.
    active_same_host = _gitea_config(api_base="https://forge.example.test/gitea")
    monkeypatch.setenv("TEST_GITEA_TOKEN", "active-project-token")
    monkeypatch.setattr(repos_mod, "list_repos", lambda **_k: [
        repos_mod.RepoEntry(
            name="broken-foreign",
            remote="https://forge.example.test/gitea/team/broken.git",
        ),
    ])

    def _boom(_name: str) -> cfg.Config:
        raise ValueError("malformed config yaml")

    monkeypatch.setattr(cfg, "load_project_config", _boom)

    def _forbidden(_name: str) -> Any:
        raise AssertionError("active project credentials must not be used when owner config fails")

    monkeypatch.setattr(providers, "get_provider", _forbidden)
    assert sweep.pr_merged(
        "https://forge.example.test/gitea/team/broken/pulls/5", active_same_host,
    ) is None

    # Same fail-closed rule when resolve_repo_config_for_slug reports an error.
    monkeypatch.setattr(repos_mod, "list_repos", lambda **_k: [])
    monkeypatch.setattr(
        pr_config, "resolve_repo_config_for_slug",
        lambda *_a, **_k: pr_config.ForeignRepoResolution(
            None, "broken-foreign", error="Could not load registered project",
        ),
    )
    assert sweep.pr_merged(
        "https://forge.example.test/gitea/team/broken/pulls/5", active_same_host,
    ) is None


def test_gitea_pr_merged_uses_foreign_registered_repo_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github_conf = _gitea_config(api_base="", provider="github")
    foreign_repo = cfg.RepoConfig(
        anchor="/tmp/foreign",
        worktree_root="/tmp/foreign-wt",
        pr=cfg.PRConfig(
            enabled=True,
            provider="gitea",
            api_base="https://forge.example.test",
            token_env="FOREIGN_GITEA_TOKEN",
        ),
    )
    monkeypatch.setenv("FOREIGN_GITEA_TOKEN", "foreign-token")
    monkeypatch.setattr(
        pr_config, "resolve_repo_config_for_slug",
        lambda _cfg, slug, **_k: pr_config.ForeignRepoResolution(foreign_repo, "foreign")
        if slug == "team/service" else pr_config.ForeignRepoResolution(None),
    )
    calls: list[tuple[str, int, str, str | None]] = []

    class _FakeGitea:
        def get_pull(
            self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        ) -> PullResult:
            calls.append((repo, number, api_base, token))
            return PullResult(number=number, state="merged", merged=True)

    monkeypatch.setattr(providers, "get_provider", lambda _name: _FakeGitea())
    assert sweep.pr_merged("https://forge.example.test/team/service/pulls/88", github_conf) is True
    assert calls == [("team/service", 88, "https://forge.example.test", "foreign-token")]


def test_claims_sweep_dry_run_and_apply_release_merged_gitea_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    tdir = tmp_path / ".demo" / "worktrees"
    tdir.mkdir(parents=True)
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_path / f".{name}")
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tdir)
    platform = cfg.detect_platform()
    reporter = LocalExecutionContext("worker-a", "worker-a", platform, "worker-a", None)
    monkeypatch.setattr(record_reporting, "local_context", lambda *_a, **_k: reporter)
    conf = cfg.Config(
        srcroot=str(tmp_path),
        machine="worker-a",
        platform=platform,
        repo_name="demo",
        repos={
            "demo": cfg.RepoConfig(
                anchor=str(tmp_path),
                worktree_root=str(tmp_path / ".demo"),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="gitea",
                    api_base=GITEA_BASE,
                    token_env="TEST_GITEA_TOKEN",
                ),
            ),
        },
    )
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: conf)
    monkeypatch.setenv("TEST_GITEA_TOKEN", "synthetic-token")

    merged_url = f"{GITEA_BASE}/owner/repo/pulls/10"
    open_url = f"{GITEA_BASE}/owner/repo/pulls/11"
    rec = tracking.create_new_record(
        "wt-gitea", "worktree/wt-gitea", str(tmp_path / ".demo" / "wt-gitea"), "demo",
        "worker-a", platform, tdir,
    )
    for url in (merged_url, open_url):
        tracking.add_resource_claim(
            rec,
            tracking.ResourceClaim(
                kind="pr", ref=url, created_at=tracking._now_iso(), state="active",
            ),
            save=False,
        )
    tracking.save_record(rec, tdir / "wt-gitea.yaml")

    query_counts: dict[int, int] = {}

    class _FakeGitea:
        def get_pull(
            self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        ) -> PullResult:
            query_counts[number] = query_counts.get(number, 0) + 1
            if number == 10:
                return PullResult(number=10, state="merged", merged=True)
            return PullResult(number=11, state="open", merged=False)

    monkeypatch.setattr(providers, "get_provider", lambda _name: _FakeGitea())

    rc = m.cmd_claims(argparse.Namespace(target=["sweep"], apply=False, json=True))
    assert rc == 0
    dry = json.loads(capfd.readouterr().out)
    assert dry["applied"] is False and dry["count"] == 1
    assert dry["reclaimed"][0] == {"owner": "wt-gitea", "kind": "pr", "ref": merged_url}
    assert query_counts == {10: 1, 11: 1}
    still_active = tracking.load_record(tdir / "wt-gitea.yaml")
    assert [c.state for c in still_active.resources] == ["active", "active"]

    rc = m.cmd_claims(argparse.Namespace(target=["sweep"], apply=True, json=True))
    assert rc == 0
    applied = json.loads(capfd.readouterr().out)
    assert applied["applied"] is True and applied["count"] == 1
    updated = tracking.load_record(tdir / "wt-gitea.yaml")
    assert [c.state for c in updated.resources] == ["released", "active"]
    events = claim_history.history_for_ref(merged_url)
    assert [e["event"] for e in events] == ["released"]
    assert events[0]["note"] == "merged"


# ── GiteaProvider.list_open_pull_records() ───────────────────────────────────

def test_gitea_inventory_paginates_with_total_count_and_parses_attribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _mock_gitea_pages(monkeypatch, [
        (200, [
            _gitea_row(
                1, body="Details\n<!-- agent-worktrees:source codename=mint-otter-1a2b -->\n",
            ),
            _gitea_row(2),
        ], 3),
        (200, [_gitea_row(3)], 3),
    ])
    result = GiteaProvider().list_open_pull_records(
        "example/widgets", api_base=GITEA_BASE, token="tok",
    )
    assert [r["number"] for r in result] == [1, 2, 3]
    assert len(calls) == 2
    assert result[0]["source_attribution"] == {"codename": "mint-otter-1a2b", "has_enc": False}
    assert result[0]["author"] == "author-a"
    assert result[0]["head_ref"] == "pr/change-1"
    assert result[0]["base_ref"] == "dev"
    assert result[0]["metadata_unknown"] == []


def test_gitea_inventory_handles_clamped_pages_without_total_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _mock_gitea_pages(monkeypatch, [
        (200, [_gitea_row(1)], None),
        (200, [_gitea_row(2)], None),
        (200, [], None),
    ])
    result = GiteaProvider().list_open_pull_records(
        "example/widgets", api_base=GITEA_BASE, token="tok",
    )
    assert [r["number"] for r in result] == [1, 2]
    assert len(calls) == 3


def test_gitea_inventory_supports_path_prefixed_api_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prefixed = f"{GITEA_BASE}/gitea"
    calls = _mock_gitea_pages(monkeypatch, [
        (200, [_gitea_row(5, base_url=prefixed)], 1),
    ])
    result = GiteaProvider().list_open_pull_records(
        "example/widgets", api_base=prefixed, token="tok",
    )
    assert len(result) == 1 and result[0]["url"] == f"{prefixed}/example/widgets/pulls/5"
    assert calls[0].startswith(f"{prefixed}/api/v1/repos/example/widgets/pulls?")

    # Deployment prefix validation is case-sensitive (/Gitea != /gitea).
    _mock_gitea_pages(monkeypatch, [
        (200, [_gitea_row(5, base_url=f"{GITEA_BASE}/Gitea")], 1),
    ])
    with pytest.raises(ProviderError, match="address"):
        GiteaProvider().list_open_pull_records(
            "example/widgets", api_base=prefixed, token="tok",
        )


def test_gitea_inventory_empty_is_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_gitea_pages(monkeypatch, [(200, [], 0)])
    assert GiteaProvider().list_open_pull_records(
        "example/widgets", api_base=GITEA_BASE, token="tok",
    ) == ()


def test_gitea_inventory_preserves_nullable_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_gitea_pages(monkeypatch, [
        (200, [_gitea_row(1, title=None, user=None, head={"sha": None, "ref": "pr/x"})], 1),
    ])
    result = GiteaProvider().list_open_pull_records(
        "example/widgets", api_base=GITEA_BASE, token="tok",
    )
    assert (
        result[0]["author"] is None
        and result[0]["title"] is None
        and result[0]["head_sha"] is None
    )
    assert set(result[0]["metadata_unknown"]) == {"title", "author", "head_sha"}


def test_gitea_inventory_requires_token_and_api_base() -> None:
    with pytest.raises(ProviderError, match="token"):
        GiteaProvider().list_open_pull_records("example/widgets", api_base=GITEA_BASE, token=None)
    with pytest.raises(ProviderError, match="api_base"):
        GiteaProvider().list_open_pull_records("example/widgets", api_base="", token="tok")


def test_gitea_inventory_later_page_error_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    _mock_gitea_pages(monkeypatch, [
        (200, [_gitea_row(1)], 2),
        (500, "boom", 2),
    ])
    with pytest.raises(ProviderError, match="HTTP 500") as ei:
        GiteaProvider().list_open_pull_records("example/widgets", api_base=GITEA_BASE, token="tok")
    assert ei.value.transient is True


@pytest.mark.parametrize("pages", [
    [(200, [_gitea_row(1)], 2), (200, [_gitea_row(2)], 3)],
    [(200, [_gitea_row(1)], 2), (200, [], 2)],
    [(200, [_gitea_row(1), _gitea_row(2)], 1)],
    [(200, [_gitea_row(1)], 2), (200, [_gitea_row(1)], 2)],
])
def test_gitea_inventory_count_mismatch_or_duplicate_refuses(
    monkeypatch: pytest.MonkeyPatch,
    pages: list[tuple[int, Any, int | None]],
) -> None:
    _mock_gitea_pages(monkeypatch, pages)
    with pytest.raises(ProviderError):
        GiteaProvider().list_open_pull_records("example/widgets", api_base=GITEA_BASE, token="tok")


@pytest.mark.parametrize("payload", [
    {},
    [None],
    [_gitea_row(number=True)],
    [_gitea_row(state="closed")],
    [_gitea_row(merged=True)],
    [_gitea_row(html_url="https://foreign.example/example/widgets/pulls/1")],
    [_gitea_row(html_url=f"{GITEA_BASE}/example/other/pulls/1")],
    [_gitea_row(base={"ref": "dev", "sha": "b" * 40, "repo": {"full_name": "example/other"}})],
    [_gitea_row(created_at="not-time")],
    [_gitea_row(created_at="2026-01-01T00:00:00")],
])
def test_gitea_inventory_rejects_malformed_or_foreign_rows(
    monkeypatch: pytest.MonkeyPatch, payload: Any,
) -> None:
    _mock_gitea_pages(monkeypatch, [(200, payload, 1)])
    with pytest.raises(ProviderError):
        GiteaProvider().list_open_pull_records("example/widgets", api_base=GITEA_BASE, token="tok")
