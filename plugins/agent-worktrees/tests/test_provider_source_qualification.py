"""L5 branch observation and qualified-create/source-push capability controls."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from agent_worktrees import config as cfg, pr_author_cli, pr_config, pr_foreign_checks
from agent_worktrees.providers import gitea
from agent_worktrees.providers.base import ProviderError

HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40


def _proc(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["curl"], returncode, stdout, stderr)


@pytest.mark.parametrize("branch,expected_encoded", [
    ("refs/heads/feature/my+branch", "feature/my%2Bbranch"),
    ("feature/#123", "feature/%23123"),
])
def test_gitea_observe_branch_returns_exact_lowercase_tip(
    monkeypatch: pytest.MonkeyPatch, branch: str, expected_encoded: str,
) -> None:
    captured: list[list[str]] = []
    expected_name = branch.removeprefix("refs/heads/")

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        _ = kwargs
        captured.append(args)
        payload = json.dumps({"name": expected_name, "commit": {"id": "A" * 40}})
        return _proc(stdout=f"{payload}\n200")

    monkeypatch.setattr(gitea, "run_cli", fake_run)
    observed = gitea.GiteaProvider().observe_branch(
        "octo/widget",
        branch,
        api_base="https://gitea.example",
        token="tok",
    )
    assert observed == {
        "repository": "octo/widget",
        "branch": expected_name,
        "head_sha": "a" * 40,
    }
    url = captured[0][captured[0].index("-X") + 2]
    assert url == f"https://gitea.example/api/v1/repos/octo/widget/branches/{expected_encoded}"


@pytest.mark.parametrize("repo,branch,token", [
    ("not-a-slug", "main", "tok"),
    ("a/b/c", "main", "tok"),
    ("octo/widget", "", "tok"),
    ("octo/widget", "refs/tags/v1", "tok"),
    ("octo/widget", "feature/../main", "tok"),
    ("octo/widget", "feature//main", "tok"),
    ("octo/widget", "feature?x=1", "tok"),
    ("octo/widget", "main", None),
])
def test_gitea_observe_branch_rejects_invalid_inputs_before_curl(
    monkeypatch: pytest.MonkeyPatch, repo: str, branch: str, token: str | None,
) -> None:
    def fail(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise AssertionError("must not invoke curl")

    monkeypatch.setattr(gitea, "run_cli", fail)
    with pytest.raises(ProviderError):
        gitea.GiteaProvider().observe_branch(
            repo, branch, api_base="https://gitea.example", token=token,
        )


@pytest.mark.parametrize("status,body", [
    (404, '{"message":"not found"}'),
    (200, "not-json"),
    (200, "[]"),
    (200, json.dumps({"name": "other", "commit": {"id": HEAD_SHA}})),
    (200, json.dumps({"name": "topic", "commit": None})),
    (200, json.dumps({"name": "topic", "commit": {"id": "0" * 40}})),
    (200, json.dumps({"name": "topic", "commit": {"id": "short"}})),
])
def test_gitea_observe_branch_rejects_bad_responses(
    monkeypatch: pytest.MonkeyPatch, status: int, body: str,
) -> None:
    monkeypatch.setattr(gitea, "run_cli", lambda args, **kw: _proc(stdout=f"{body}\n{status}"))
    with pytest.raises(ProviderError):
        gitea.GiteaProvider().observe_branch(
            "octo/widget", "topic", api_base="https://gitea.example", token="tok",
        )


def test_foreign_checks_observe_uses_gitea_observe_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = json.dumps({"name": "feature/x", "commit": {"id": HEAD_SHA}})
    monkeypatch.setattr(gitea, "run_cli", lambda args, **kw: _proc(stdout=f"{payload}\n200"))
    sha = pr_foreign_checks.observe(
        gitea.GiteaProvider(), "octo/widget", "feature/x",
        api_base="https://gitea.example", token="tok",
    )
    assert sha == HEAD_SHA


@pytest.mark.parametrize("provider,enabled,expected", [
    ("azure-devops", True, True),
    ("github", True, True),
    ("gitea", True, True),
    ("github", False, False),
    ("gitea", False, False),
])
def test_author_capabilities_advertise_qualified_create_and_source_push_for_all_real_providers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, provider: str, enabled: bool, expected: bool,
) -> None:
    target = cfg.RepoConfig(
        anchor=str(tmp_path),
        worktree_root=str(tmp_path / "worktrees"),
        pr=cfg.PRConfig(enabled=enabled, provider=provider, repository="octo/widget"),
    )
    config = cfg.Config(
        srcroot=str(tmp_path),
        machine="test",
        platform="linux",
        repo_name="caller",
        repos={"caller": target},
    )
    monkeypatch.setattr(
        pr_config,
        "resolve_repo_config_for_slug",
        lambda *a, **k: pr_config.ForeignRepoResolution(target, "octo/widget"),
    )
    caps = pr_author_cli.capabilities(config, "octo/widget")
    assert caps["operations"]["qualified-create"] is expected
    assert caps["operations"]["source-push"] is expected
    assert caps["source_adapter"] == ("reachable-workspace" if expected else None)
    # Gitea still keeps worker-policy-config False (credentials are local-only).
    assert caps["operations"]["worker-policy-config"] is (enabled and provider in ("azure-devops", "github"))


@pytest.mark.parametrize("api_base,expected_host", [
    ("https://target.ghe.example", "target.ghe.example"),
    ("https://github.com", "github.com"),
    ("https://api.github.com", "github.com"),
])
def test_github_create_pull_pins_configured_host_over_ambient_gh_host(
    monkeypatch: pytest.MonkeyPatch, api_base: str, expected_host: str,
) -> None:
    from agent_worktrees.providers import github
    from agent_worktrees.providers.base import PRScope

    monkeypatch.setenv("GH_HOST", "ambient.ghe.example")
    captured: dict[str, Any] = {}

    def fake_run(args: list[str], *, env: dict[str, str] | None = None, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        _ = kwargs
        captured["args"] = args
        captured["env"] = dict(env or {})
        return subprocess.CompletedProcess(args, 0, f"https://{expected_host}/octo/widget/pull/42\n", "")

    monkeypatch.setattr(github, "run_cli", fake_run)
    scope = PRScope(
        repo="octo/widget",
        head="feature/host-pin",
        base="main",
        title="Pin host",
        body="Body text",
        api_base=api_base,
    )
    res = github.GitHubProvider().create_pull(scope, token="tok")
    assert res.number == 42
    assert captured["env"]["GH_HOST"] == expected_host
    assert captured["env"]["GH_TOKEN"] == "tok"
    if expected_host != "github.com":
        assert captured["env"]["GH_ENTERPRISE_TOKEN"] == "tok"


def test_github_api_origin_normalizes_for_destination_matching_and_branch_observation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_worktrees import pr_worker_config
    from agent_worktrees.providers import github

    monkeypatch.setenv("GH_HOST", "ambient.ghe.example")
    pr_cfg = cfg.PRConfig(enabled=True, provider="github", api_base="https://api.github.com")
    assert github.GitHubProvider().authority_endpoint("https://api.github.com") == "github.com"
    assert pr_worker_config.matches_remote(
        "https://github.com/octo/widget.git", "octo/widget", pr_cfg, str(tmp_path),
    )

    captured: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        _ = kwargs
        captured.append(args)
        payload = json.dumps({
            "ref": "refs/heads/feature/x",
            "object": {"type": "commit", "sha": HEAD_SHA},
        })
        return subprocess.CompletedProcess(args, 0, payload, "")

    monkeypatch.setattr(github, "run_cli", fake_run)
    observed = github.GitHubProvider().observe_branch(
        "octo/widget", "feature/x", api_base="https://api.github.com", token="tok",
    )
    assert observed == {"repository": "octo/widget", "branch": "feature/x", "head_sha": HEAD_SHA}
    assert captured[0][captured[0].index("--hostname") + 1] == "github.com"
    assert captured[0][-1] == "https://api.github.com/repos/octo/widget/git/ref/heads/feature%2Fx"
