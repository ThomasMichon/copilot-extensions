"""Strict scoped execution never issues a request with an ambient identity."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import __main__ as main
from agent_worktrees import config, fork_pr, github_credentials
from agent_worktrees import github_account_observation as observation
from agent_worktrees import repos, repos_gh_credentials
from agent_worktrees.github_credentials import AccountSelection
from agent_worktrees.providers import base as provider_base


@pytest.mark.parametrize("outcome", ["selected", "unmapped", "unavailable", "mismatch"])
def test_strict_repos_gh_refuses_before_the_requested_operation(
    monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    monkeypatch.setenv("GH_TOKEN", "ambient-fixture")
    monkeypatch.setenv("GITHUB_TOKEN", "other-ambient-fixture")
    monkeypatch.setenv("GH_HOST", "unrelated.invalid")
    monkeypatch.setattr(shutil, "which", lambda _name: "fixture-gh")
    monkeypatch.setattr(repos, "is_unresolved_registered_target", lambda _target: False)
    monkeypatch.setattr(
        repos_gh_credentials, "account_selection",
        lambda _target: AccountSelection(None, False) if outcome == "unmapped"
        else AccountSelection("account-x", True),
    )
    reads: list[list[str]] = []
    requests: list[list[str]] = []

    def capture(command: list[str], **options: Any) -> SimpleNamespace:
        reads.append(command)
        environment = options["env"]
        assert "GITHUB_TOKEN" not in environment and "GH_HOST" not in environment
        if command[1:3] == ["auth", "token"]:
            assert command == ["fixture-gh", "auth", "token", "--hostname", "github.com", "--user", "account-x"]
            assert "GH_TOKEN" not in environment
            return SimpleNamespace(
                returncode=1 if outcome == "unavailable" else 0,
                stdout="" if outcome == "unavailable" else "selected-fixture\n",
            )
        assert command == [
            "fixture-gh", "api", "--hostname", "github.com", "--include", "https://api.github.com/user",
        ]
        assert environment["GH_TOKEN"] == "selected-fixture"
        return SimpleNamespace(
            returncode=0,
            stdout="HTTP/2 200\n\n" + json.dumps({
                "login": "unrelated-account" if outcome == "mismatch" else "account-x",
            }),
        )

    def request(command: list[str], **options: Any) -> SimpleNamespace:
        requests.append(command)
        assert options["env"]["GH_TOKEN"] == "selected-fixture"
        assert "GITHUB_TOKEN" not in options["env"] and "GH_HOST" not in options["env"]
        assert options["stdout"] is sys.stdout.buffer and options["stderr"] is sys.stderr.buffer
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(observation, "run_caller_owned", capture)
    monkeypatch.setattr(subprocess, "run", request)
    result = main.cmd_repos_dispatch([
        "gh", "--require-account", "example/repository", "--", "api", "repos/example/repository",
    ])
    assert result == (0 if outcome == "selected" else 1)
    assert requests == (
        [["fixture-gh", "api", "repos/example/repository"]] if outcome == "selected" else []
    )
    assert len(reads) == {"selected": 2, "unmapped": 0, "unavailable": 1, "mismatch": 2}[outcome]
    assert os.environ["GH_TOKEN"] == "ambient-fixture"


@pytest.mark.parametrize("target", ["example-owner", "registered-repository"])
def test_strict_repos_gh_rejects_non_slug_targets_before_credential_reads(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], target: str,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: "fixture-gh")
    monkeypatch.setattr(repos, "is_unresolved_registered_target", lambda _target: False)
    selections: list[str] = []

    def selection(value: str) -> AccountSelection:
        selections.append(value)
        return AccountSelection("account-x", True)

    monkeypatch.setattr(repos_gh_credentials, "account_selection", selection)
    monkeypatch.setattr(
        observation, "run_caller_owned",
        lambda *_args, **_options: pytest.fail("invalid strict target read credentials"),
    )
    monkeypatch.setattr(
        subprocess, "run",
        lambda *_args, **_options: pytest.fail("invalid strict target executed gh"),
    )
    assert main.cmd_repos_dispatch(["gh", "--require-account", target, "--", "api", "user"]) == 1
    output = capsys.readouterr()
    assert "owner/repository target" in output.out + output.err
    assert selections == []


@pytest.mark.parametrize(
    "case",
    ["conflicting-repo-accounts", "explicit-vs-unpinned-repo", "duplicate-owner-map-case"],
)
def test_strict_repos_gh_refuses_ambiguous_account_configuration_before_credential_reads(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str,
) -> None:
    registry = repos.ReposRegistry()
    if case == "conflicting-repo-accounts":
        registry.repos["clone-a"] = repos.RepoEntry(
            name="clone-a", remote="https://github.com/Example/Repository.git", account="acct-a",
        )
        registry.repos["clone-b"] = repos.RepoEntry(
            name="clone-b", remote="https://github.com/example/repository", account="acct-b",
        )
    elif case == "explicit-vs-unpinned-repo":
        registry.repos["clone-a"] = repos.RepoEntry(
            name="clone-a", remote="https://github.com/Example/Repository.git", account="acct-a",
        )
        registry.repos["clone-b"] = repos.RepoEntry(
            name="clone-b", remote="https://github.com/example/repository.git", account="",
        )
    else:
        registry.account_map["Example"] = "acct-a"
        registry.account_map["example"] = "acct-b"

    monkeypatch.setattr(shutil, "which", lambda _name: "fixture-gh")
    monkeypatch.setattr(repos, "read_registry", lambda **_kwargs: registry)
    monkeypatch.setattr(repos, "find_repo", lambda name: registry.repos.get(name))
    monkeypatch.setattr(
        observation, "run_caller_owned",
        lambda *_args, **_options: pytest.fail("ambiguous account must not read credentials"),
    )
    monkeypatch.setattr(
        subprocess, "run",
        lambda *_args, **_options: pytest.fail("ambiguous account must not execute gh"),
    )

    rc = main.cmd_repos_dispatch([
        "gh", "--require-account", "example/repository", "--", "api", "repos/example/repository",
    ])
    assert rc == 1
    combined = capsys.readouterr()
    assert "ambiguous" in (combined.out + combined.err).lower()


def test_strict_repos_gh_allows_duplicate_slug_registrations_with_consistent_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = repos.ReposRegistry()
    registry.repos["clone-a"] = repos.RepoEntry(
        name="clone-a", remote="https://github.com/Example/Repository.git", account="acct-a",
    )
    registry.repos["clone-b"] = repos.RepoEntry(
        name="clone-b", remote="https://github.com/example/repository", account="ACCT-A",
    )
    monkeypatch.setattr(repos, "read_registry", lambda **_kwargs: registry)

    selection = github_credentials.account_selection("example/repository")
    assert selection == AccountSelection("acct-a", True)


def test_provider_and_fork_adapters_translate_ambiguous_account_to_provider_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = repos.ReposRegistry()
    registry.repos["clone-a"] = repos.RepoEntry(
        name="clone-a", remote="https://github.com/Example/Repository.git", account="acct-a",
    )
    registry.repos["clone-b"] = repos.RepoEntry(
        name="clone-b", remote="https://github.com/example/repository.git", account="acct-b",
    )
    monkeypatch.setattr(repos, "read_registry", lambda **_kwargs: registry)
    monkeypatch.setattr(
        subprocess, "run", lambda *_args, **_kwargs: pytest.fail("must not execute"),
    )
    prcfg = config.PRConfig(provider="github")

    with pytest.raises(provider_base.ProviderError, match="ambiguous"):
        provider_base.account_token_for_slug("example/repository", prcfg)
    with pytest.raises(provider_base.ProviderError, match="ambiguous"):
        fork_pr._resolve_fork_credential("example/repository", prcfg)


def test_repos_gh_credentials_environment_honors_45s_budget_and_5s_cleanup_reserve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(shutil, "which", lambda _name: "fixture-gh")
    monkeypatch.setattr(
        repos_gh_credentials, "account_selection",
        lambda _target: AccountSelection("account-x", True),
    )

    observed_timeouts: list[float] = []
    observed_reserves: list[float] = []

    def capture_slow(command: list[str], **options: Any) -> SimpleNamespace:
        budget = options["budget"]
        observed_timeouts.append(options["timeout"])
        observed_reserves.append(round(budget.deadline - budget.execution_deadline, 6))
        if command[1:3] == ["auth", "token"]:
            # Exceeds former 18s budget (16s execution) but stays inside new 40s execution window.
            now[0] += 22.0
            return SimpleNamespace(returncode=0, stdout="tok-45s\n")
        return SimpleNamespace(returncode=0, stdout="HTTP/2 200\n\n" + json.dumps({"login": "account-x"}))

    monkeypatch.setattr(observation, "run_caller_owned", capture_slow)
    env = repos_gh_credentials.environment("example/repository")
    assert env["GH_TOKEN"] == "tok-45s"
    assert observed_timeouts == [40.0, 18.0]
    assert observed_reserves == [5.0, 5.0]

    # Reaching the 40s execution deadline refuses identity capture while preserving the 5s reserve.
    now[0] = 2000.0
    identity_called = False

    def capture_expired(command: list[str], **_options: Any) -> SimpleNamespace:
        nonlocal identity_called
        if command[1:3] == ["auth", "token"]:
            now[0] += 40.0
            return SimpleNamespace(returncode=0, stdout="tok-45s\n")
        identity_called = True
        return SimpleNamespace(returncode=0, stdout="HTTP/2 200\n\n" + json.dumps({"login": "account-x"}))

    monkeypatch.setattr(observation, "run_caller_owned", capture_expired)
    with pytest.raises(github_credentials.CredentialObservationError) as excinfo:
        repos_gh_credentials.environment("example/repository")
    assert excinfo.value.stage == "identity"
    assert excinfo.value.code == "timeout"
    assert not identity_called


