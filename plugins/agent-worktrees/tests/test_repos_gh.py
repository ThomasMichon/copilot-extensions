"""Tests for the ``repos gh`` token-injection env builder (``_gh_env_for_repo``).

The wrapper runs ``gh`` against a repo under the account that owns it via
``GH_TOKEN`` injection -- never ``gh auth switch`` -- so it is race-safe on a
shared box where the active gh account is global per-machine. These tests cover
the env-builder seam (the exec itself is a thin ``subprocess.run`` passthrough).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import __main__ as m
from agent_worktrees import git_ops, repos


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect ~ so the registry reads/writes under a tmp dir."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    return tmp_path


def test_injects_token_when_account_and_token_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(repos, "account_for_github_slug", lambda t, **kwargs: "acct-x")
    monkeypatch.setattr(git_ops, "gh_token_for_account", lambda a: "tok-123")

    env, login, injected = m._gh_env_for_repo("owner/name")
    assert login == "acct-x"
    assert injected is True
    assert env["GH_TOKEN"] == "tok-123"


def test_ambient_when_no_account(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setattr(repos, "account_for_github_slug", lambda t, **kwargs: None)

    minted = {"n": 0}

    def _tok(a: str) -> str:
        minted["n"] += 1
        return "should-not-be-used"

    monkeypatch.setattr(git_ops, "gh_token_for_account", _tok)

    env, login, injected = m._gh_env_for_repo("owner/name")
    assert login is None
    assert injected is False
    assert "GH_TOKEN" not in env
    assert minted["n"] == 0, "must not mint a token when no account resolves"


def test_no_inject_when_token_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setattr(
        repos, "account_for_github_slug",
        lambda t, **kwargs: None if kwargs.get("configured_only") else "acct-x",
    )
    monkeypatch.setattr(git_ops, "gh_token_for_account", lambda a: None)

    env, login, injected = m._gh_env_for_repo("owner/name")
    assert login == "acct-x"
    assert injected is False
    assert "GH_TOKEN" not in env, "no token means fall back to ambient auth"


def test_never_switches_active_account(monkeypatch: pytest.MonkeyPatch) -> None:
    """The builder must be side-effect-free: it never calls `gh auth switch`."""
    monkeypatch.setattr(repos, "account_for_github_slug", lambda t, **kwargs: "acct-x")
    monkeypatch.setattr(git_ops, "gh_token_for_account", lambda a: "tok")

    calls: list[list[str]] = []

    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **k: calls.append(list(a[0]) if a else []),
    )
    m._gh_env_for_repo("owner/name")
    # env-builder does no subprocess of its own (token mint is monkeypatched);
    # crucially it issues no `gh auth switch`.
    assert not any("switch" in c for c in calls)


def test_repos_gh_rejects_unresolved_registered_target(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    """`repos gh <registered-non-github-repo>` must hard-fail rather than run
    under ambient auth (#3032's fail-fast requirement) -- a registered repo
    with no derivable github owner is a known-but-unresolvable identity, not
    an ordinary "no preference" bare owner.
    """
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(repos, "is_unresolved_registered_target", lambda t: True)
    calls: list[list[str]] = []
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: calls.append(list(a[0]) if a else []),
    )

    rc = m.cmd_repos_dispatch(["gh", "azdo-proj", "--", "issue", "list"])

    assert rc == 1
    assert not calls, "gh must never be invoked for an unresolved registered target"
    assert "azdo-proj" in capfd.readouterr().out


@pytest.mark.parametrize("executable", ["gh", r"C:\fixture tools\gh.cmd"])
def test_repos_gh_allows_unregistered_bare_owner(
    monkeypatch: pytest.MonkeyPatch, executable: str,
) -> None:
    """An ordinary unregistered bare owner (no registry entry at all) keeps
    the existing ambient-auth fallback -- only a *registered* target with an
    unresolvable identity is rejected.
    """
    monkeypatch.setattr(shutil, "which", lambda name: executable)
    monkeypatch.setattr(repos, "is_unresolved_registered_target", lambda t: False)
    monkeypatch.setattr(repos, "account_for_github_slug", lambda t, **kwargs: None)
    calls: list[list[str]] = []

    def _run(*a: Any, **k: Any) -> SimpleNamespace:
        calls.append(list(a[0]) if a else [])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", _run)

    rc = m.cmd_repos_dispatch(["gh", "ThomasMichon", "--", "issue", "list"])

    assert rc == 0
    assert calls == [[executable, "issue", "list"]]


def test_named_token_read_uses_resolved_cli_shim_without_changing_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = r"C:\fixture tools\gh.cmd"
    monkeypatch.setattr(shutil, "which", lambda name: executable)
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="fixture-token\n")

    monkeypatch.setattr(subprocess, "run", run)
    assert git_ops._gh_token_for_owner("fixture-resolved-shim") == "fixture-token"
    assert calls == [[executable, "auth", "token", "--user", "fixture-resolved-shim"]]


# --- `repos account-for` dispatcher (command-level, #3032 follow-up) -------
#
# The original bug was specifically an incorrect *successful* `account-for`
# result (echoing an unresolved bare name back with exit 0), so exercising
# only `account_for_github_slug()` in isolation is not enough -- the
# dispatcher's own parsing/output/exit-status wiring needs its own coverage.


def test_repos_account_for_bare_dependency_prints_operator_preference(
    home: Path, capfd: pytest.CaptureFixture[str],
) -> None:
    registry = repos.read_registry()
    registry.default_account = "consumer-work"
    repos.write_registry(registry)
    repos.add_repo(
        "copilot-extensions", str(home / "src" / "copilot-extensions"),
        repo_class="reference",
        remote="https://github.com/ThomasMichon/copilot-extensions.git",
        plat="windows",
    )
    capfd.readouterr()  # drain add_repo's own registration confirmation

    rc = m.cmd_repos_dispatch(["account-for", "copilot-extensions"])

    assert rc == 0
    assert capfd.readouterr().out.strip() == "consumer-work"


def test_repos_account_for_bare_registered_repo_json(
    home: Path, capfd: pytest.CaptureFixture[str],
) -> None:
    registry = repos.read_registry()
    registry.default_account = "consumer-work"
    repos.write_registry(registry)
    repos.add_repo(
        "copilot-extensions", str(home / "src" / "copilot-extensions"),
        repo_class="reference",
        remote="https://github.com/ThomasMichon/copilot-extensions.git",
        plat="windows",
    )
    capfd.readouterr()  # drain add_repo's own registration confirmation

    rc = m.cmd_repos_dispatch(["account-for", "copilot-extensions", "--json"])

    assert rc == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["target"] == "copilot-extensions"
    assert payload["account"] == "consumer-work"


def test_repos_account_for_unresolved_registered_repo_fails(
    home: Path, capfd: pytest.CaptureFixture[str],
) -> None:
    # A registered non-GitHub repo with no explicit account: override has no
    # resolvable identity -- must print nothing and exit 1, never echo the
    # bare name back as if it were a valid login (the original #3032 bug).
    repos.add_repo(
        "azdo-proj", str(home / "src" / "azdo-proj"), repo_class="reference",
        remote="https://my-org.visualstudio.com/x/_git/azdo-proj",
        plat="windows",
    )
    capfd.readouterr()  # drain add_repo's own registration confirmation

    rc = m.cmd_repos_dispatch(["account-for", "azdo-proj"])

    assert rc == 1
    assert capfd.readouterr().out == ""


def test_repos_account_for_unregistered_publisher_does_not_invent_an_account(
    home: Path, capfd: pytest.CaptureFixture[str],
) -> None:
    rc = m.cmd_repos_dispatch(["account-for", "ThomasMichon"])

    assert rc == 1
    assert capfd.readouterr().out == ""


def test_unavailable_preferred_credential_never_uses_an_ambient_token(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = repos.read_registry()
    registry.default_account = "consumer-work"
    repos.write_registry(registry)
    monkeypatch.setenv("GH_TOKEN", "ambient-fixture")
    monkeypatch.setattr(git_ops, "gh_token_for_account", lambda login: None)
    with pytest.raises(git_ops.AccountCredentialError, match="consumer-work"):
        m._gh_env_for_repo("Publisher/dependency")


# --- omitted-target GitHub-only inference wiring (#3032 follow-up) --------
#
# `repos gh`/`account-for` with no explicit target infer the active repo via
# `_infer_active_github_slug`. A dispatcher-level test guards the actual call
# site -- a helper-level test alone would still pass if the dispatcher
# reverted to the provider-generic `_infer_active_repo_slug`.


def test_repos_gh_omitted_target_infers_github_remote(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import config as cfg

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(cfg, "load_config", lambda: object())
    monkeypatch.setattr(
        m, "_infer_active_github_slug", lambda cfg: "ThomasMichon/copilot-extensions",
    )
    monkeypatch.setattr(repos, "is_unresolved_registered_target", lambda t: False)
    monkeypatch.setattr(repos, "account_for_github_slug", lambda t, **kwargs: "ThomasMichon")
    monkeypatch.setattr(git_ops, "gh_token_for_account", lambda a: "tok")
    calls: list[list[str]] = []

    def _run(*a: Any, **k: Any) -> SimpleNamespace:
        calls.append(list(a[0]) if a else [])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", _run)

    rc = m.cmd_repos_dispatch(["gh", "--", "issue", "list"])

    assert rc == 0
    assert calls == [["/usr/bin/gh", "issue", "list", "-R", "ThomasMichon/copilot-extensions"]]


def test_repos_gh_omitted_target_refuses_non_github_active_remote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The active project's remote is non-GitHub (e.g. Azure DevOps) --
    # `_infer_active_github_slug` returns None, so with no explicit target the
    # command must refuse (never fall back to a provider-generic slug that
    # would mis-resolve as a bogus GitHub owner).
    from agent_worktrees import config as cfg

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(cfg, "load_config", lambda: object())
    monkeypatch.setattr(m, "_infer_active_github_slug", lambda cfg: None)
    calls: list[list[str]] = []
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: calls.append(list(a[0]) if a else []),
    )

    rc = m.cmd_repos_dispatch(["gh", "--", "issue", "list"])

    assert rc == 1
    assert not calls


def test_repos_account_for_omitted_target_infers_github_remote(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import config as cfg

    monkeypatch.setattr(cfg, "load_config", lambda: object())
    monkeypatch.setattr(
        m, "_infer_active_github_slug", lambda cfg: "ThomasMichon/copilot-extensions",
    )
    monkeypatch.setattr(repos, "account_for_github_slug", lambda t, **kwargs: "ThomasMichon")

    rc = m.cmd_repos_dispatch(["account-for"])

    assert rc == 0
    assert capfd.readouterr().out.strip() == "ThomasMichon"


def test_repos_account_for_omitted_target_refuses_non_github_active_remote(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import config as cfg

    monkeypatch.setattr(cfg, "load_config", lambda: object())
    monkeypatch.setattr(m, "_infer_active_github_slug", lambda cfg: None)

    rc = m.cmd_repos_dispatch(["account-for"])

    assert rc == 1
    # The usage/error message goes to stdout (via output.err) -- what matters
    # is that no *login* was printed as if it were a resolved account.
    assert "Usage:" in capfd.readouterr().out
