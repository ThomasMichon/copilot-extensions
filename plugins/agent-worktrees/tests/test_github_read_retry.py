"""Fixture tests for classified read-only GitHub CLI retries in agent-worktrees."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from agent_worktrees import git_acquisition_budget, pr_cli, pr_watch_errors
from agent_worktrees.providers import github
from agent_worktrees.providers.base import ProviderError
from agent_worktrees.providers.read_retry import (
    classify_github_cli_failure,
    run_classified_cli,
    validate_read_only_gh_metadata_args,
)


def _proc(
    returncode: int = 0, stdout: str = "", stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["gh"], returncode=returncode, stdout=stdout, stderr=stderr,
    )


class _FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_transient_failure_then_success_for_read_only_metadata() -> None:
    clock = _FakeClock()
    attempts: list[float] = []
    responses = [
        _proc(1, stderr="gh: Service Unavailable (HTTP 503)"),
        _proc(
            1,
            stderr=(
                "error connecting to api.github.com\n"
                "check your internet connection or https://githubstatus.com"
            ),
        ),
        _proc(0, stdout=json.dumps({"allow_squash_merge": True})),
    ]

    def runner(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        attempts.append(float(kw["timeout"]))
        return responses.pop(0)

    proc, failure = run_classified_cli(
        ["gh", "api", "--hostname", "github.com", "repos/octo/demo"],
        operation="gh api repos",
        read_only=True,
        timeout=30.0,
        runner=runner,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    assert failure is None
    assert proc.returncode == 0
    assert len(attempts) == 3
    assert clock.sleeps == [0.25, 0.75]
    assert attempts == [30.0, 29.75, 29.0]


def test_permanent_failures_never_retry_even_with_transient_looking_url() -> None:
    clock = _FakeClock()
    cases = [
        (
            1,
            "gh: Not Found (HTTP 404) https://api.github.com/repos/octo/deadline-timeout",
            "not_found",
        ),
        (1, "gh: Bad credentials (HTTP 401)", "authentication"),
        (
            4,
            "To get started with GitHub CLI, please run:  gh auth login",
            "authentication",
        ),
        (1, "gh: Resource not accessible by integration (HTTP 403)", "forbidden"),
        (1, "gh: Validation Failed (HTTP 422)", "invalid_request"),
    ]
    for rc, stderr, expected_kind in cases:
        calls = 0

        def runner(
            args: list[str], *, _rc: int = rc, _stderr: str = stderr, **kw: Any,
        ) -> subprocess.CompletedProcess[str]:
            nonlocal calls
            calls += 1
            return _proc(_rc, stderr=_stderr)

        proc, failure = run_classified_cli(
            ["gh", "api", "--hostname", "github.com", "repos/octo/demo"],
            operation="gh api repos",
            read_only=True,
            runner=runner,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        )
        assert calls == 1
        assert failure is not None
        assert failure.error_kind == expected_kind
        assert failure.transient is False
        assert failure.attempts == 1
        assert proc.stdout == ""
        assert f"[{expected_kind}]" in failure.one_line("gh api repos")
    assert clock.sleeps == []


def test_no_retry_on_writes_and_reject_non_allowlisted_read_only_commands() -> None:
    clock = _FakeClock()
    write_calls = 0

    def write_runner(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal write_calls
        write_calls += 1
        return _proc(1, stderr="gh: Service Unavailable (HTTP 503)")

    # Explicit write (read_only=False) executes strictly once even on transient 503.
    _, failure = run_classified_cli(
        ["gh", "api", "--hostname", "github.com", "-X", "PATCH", "repos/octo/demo/pulls/1"],
        operation="gh api patch",
        read_only=False,
        input_text='{"title":"x"}',
        runner=write_runner,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    assert write_calls == 1
    assert failure is not None
    assert failure.error_kind == "server_error"
    assert failure.transient is True
    assert clock.sleeps == []

    # Falsely claiming read_only=True on mutating or non-allowlisted commands fails closed.
    bad_invocations: list[tuple[list[str], str | None]] = [
        (["gh", "api", "--hostname", "github.com", "-X", "POST", "repos/octo/demo"], None),
        (["gh", "api", "--hostname", "github.com", "-XPOST", "repos/octo/demo"], None),
        (["gh", "api", "--hostname", "github.com", "--method=PATCH", "repos/octo/demo"], None),
        (["gh", "api", "--hostname", "github.com", "-f", "title=hi", "repos/octo/demo"], None),
        (["gh", "api", "--hostname", "github.com", "repos/octo/demo/pulls/1/merge"], None),
        (["gh", "pr", "merge", "1", "--squash"], None),
        (["gh", "api", "--hostname", "github.com", "repos/octo/demo"], '{"title":"x"}'),
    ]
    for bad_args, stdin_body in bad_invocations:
        invoked = False

        def never_runner(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            nonlocal invoked
            invoked = True
            return _proc(0)

        with pytest.raises(ValueError, match="refusing read-only retry"):
            run_classified_cli(
                bad_args,
                operation="gh api repos",
                read_only=True,
                input_text=stdin_body,
                runner=never_runner,
            )
        assert invoked is False
    validate_read_only_gh_metadata_args(
        ["gh", "api", "--hostname", "ghe.example.test", "repos/octo/demo"],
    )
    validate_read_only_gh_metadata_args(
        ["gh", "api", "--hostname", "github.com", "repos/octo/-demo"],
    )


def test_deadlines_prevent_expired_spawns_oversleep_and_preserve_last_failure() -> None:
    # 1. Already-expired acquisition budget spawns zero subprocesses.
    clock = _FakeClock(now=500.0)
    spawns = 0

    def runner(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal spawns
        spawns += 1
        return _proc(1, stderr="gh: Bad Gateway (HTTP 502)")

    with git_acquisition_budget.acquisition_budget(deadline=499.0):
        _, failure = run_classified_cli(
            ["gh", "api", "--hostname", "github.com", "repos/octo/demo"],
            operation="gh api repos",
            read_only=True,
            timeout=10.0,
            runner=runner,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        )
    assert spawns == 0
    assert failure is not None and failure.error_kind == "timeout" and failure.attempts == 0

    # 2. When next backoff >= remaining budget, do NOT sleep and preserve last real failure.
    clock2 = _FakeClock(now=200.0)
    timeouts_seen: list[float] = []

    def slow_fail(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        timeouts_seen.append(float(kw["timeout"]))
        clock2.now += 0.9  # leaves 0.1s < 0.25s backoff
        return _proc(1, stderr="gh: Bad Gateway (HTTP 502)")

    with git_acquisition_budget.acquisition_budget(deadline=201.0):
        _, failure2 = run_classified_cli(
            ["gh", "api", "--hostname", "github.com", "repos/octo/demo"],
            operation="gh api repos",
            read_only=True,
            timeout=30.0,
            runner=slow_fail,
            sleep=clock2.sleep,
            monotonic=clock2.monotonic,
        )
    assert timeouts_seen == [1.0]
    assert clock2.sleeps == []
    assert failure2 is not None
    assert failure2.error_kind == "server_error"
    assert failure2.attempts == 1


def test_rate_limit_retry_discipline() -> None:
    # 1. Rate limit without Retry-After must NOT retry on subsecond transport backoff.
    clock = _FakeClock()
    calls = 0

    def rl_no_header(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return _proc(1, stderr="gh: API rate limit exceeded (HTTP 403)")

    _, failure = run_classified_cli(
        ["gh", "api", "--hostname", "github.com", "repos/octo/demo"],
        operation="gh api repos",
        read_only=True,
        runner=rl_no_header,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    assert calls == 1 and clock.sleeps == []
    assert failure is not None and failure.error_kind == "rate_limit" and failure.transient is True

    # 2. Rate limit with fitting Retry-After sleeps exactly that delay and retries once.
    clock2 = _FakeClock()
    seq = [
        _proc(1, stderr="gh: Too Many Requests (HTTP 429) Retry-After: 2"),
        _proc(0, stdout=json.dumps({"allow_squash_merge": True})),
    ]
    proc, failure2 = run_classified_cli(
        ["gh", "api", "--hostname", "github.com", "repos/octo/demo"],
        operation="gh api repos",
        read_only=True,
        timeout=10.0,
        runner=lambda args, **kw: seq.pop(0),
        sleep=clock2.sleep,
        monotonic=clock2.monotonic,
    )
    assert failure2 is None and proc.returncode == 0
    assert clock2.sleeps == [2.0]


def test_redaction_of_explicit_and_ambient_tokens_and_pr_watch_error_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    explicit_secret = "custom-explicit-value-xyz987"
    ambient_secret = "ambient-nonstandard-cred-456"
    monkeypatch.setenv("GH_TOKEN", ambient_secret)

    # Stdout fallback with multiline secret + token field + explicit/ambient creds.
    failure = classify_github_cli_failure(
        1,
        stderr="",
        stdout=(
            f"line1 token={explicit_secret}\n"
            f"line2 leaked {ambient_secret}\n"
            "HTTP 502 Bad Gateway"
        ),
        private=(explicit_secret,),
        env={"GITHUB_TOKEN": explicit_secret},
    )
    assert failure.error_kind == "server_error"
    assert failure.transient is True
    assert "\n" not in failure.detail
    assert explicit_secret not in failure.detail
    assert ambient_secret not in failure.detail

    err = failure.to_provider_error("gh api repos")
    assert isinstance(err, ProviderError)
    fields = pr_watch_errors.error_fields(err)
    assert fields["error_kind"] == "server_error"
    assert fields["transient"] is True
    assert fields["exit_code"] == 1
    assert explicit_secret not in fields["stderr"]
    assert ambient_secret not in fields["stderr"]


def test_github_get_repo_policy_default_single_shot_and_pr_research_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import config as cfg
    from agent_worktrees import providers as prov

    # 1. Shared default get_repo_policy stays single-shot on transient error (watch/merge safe).
    default_calls = 0

    def fail_503(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal default_calls
        default_calls += 1
        return _proc(1, stderr="gh: Service Unavailable (HTTP 503)")

    monkeypatch.setattr(github, "run_cli", fail_503)
    pol = github.GitHubProvider().get_repo_policy("octo/demo", default_branch="main")
    assert default_calls == 1
    assert pol.supported is False
    assert "[server_error]" in pol.error

    # 2. Opt-in retry_transient=True retries repos/{repo} once, leaving protection untouched.
    repo_calls = 0
    prot_calls = 0

    def flaky_repo(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal repo_calls, prot_calls
        if args[-1].endswith("/protection"):
            prot_calls += 1
            return _proc(1, stderr="gh: Service Unavailable (HTTP 503)")
        repo_calls += 1
        if repo_calls == 1:
            return _proc(1, stderr="gh: Bad Gateway (HTTP 502)")
        return _proc(0, stdout=json.dumps({"allow_squash_merge": True}))

    monkeypatch.setattr(github, "run_cli", flaky_repo)
    pol_ok = github.GitHubProvider().get_repo_policy(
        "octo/demo", default_branch="main", retry_transient=True,
    )
    assert pol_ok.supported is True
    assert pol_ok.allow_squash is True
    assert repo_calls == 2
    assert prot_calls == 1  # branch protection call untouched

    # 3. pr-research CLI wires retry_transient=True for GitHubProvider.
    conf = cfg.Config(
        srcroot="/s", machine="m", platform="linux", repo_name="demo",
        repos={"demo": cfg.RepoConfig(
            anchor="/a", worktree_root="/w", default_branch="main",
            pr=cfg.PRConfig(enabled=True, provider="github"),
        )},
    )
    monkeypatch.setattr("agent_worktrees.config.load_config", lambda *a, **k: conf)
    monkeypatch.setattr(prov, "account_token_for_slug", lambda slug, prcfg: "tok")
    seen_retry_flags: list[bool] = []
    orig_get = github.GitHubProvider.get_repo_policy

    def spy_get(
        self: github.GitHubProvider, repo: str, **kw: Any,
    ) -> Any:
        seen_retry_flags.append(bool(kw.get("retry_transient", False)))
        return orig_get(self, repo, **kw)

    monkeypatch.setattr(github.GitHubProvider, "get_repo_policy", spy_get)
    repo_calls = 0
    rc = pr_cli.cmd_pr_research_dispatch(["octo/demo", "--json"])
    assert rc == 0
    assert seen_retry_flags == [True]
