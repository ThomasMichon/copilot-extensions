"""Tests for ``repos gh`` repository defaulting and PowerShell ``--json`` hints (#17697)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import __main__ as main
from agent_worktrees import config as cfg
from agent_worktrees import git_ops, repos, repos_gh_args, repos_gh_credentials
from agent_worktrees import github_account_observation as observation
from agent_worktrees.github_credentials import AccountSelection


@pytest.mark.parametrize(
    ("gh_args", "expected"),
    [
        (["pr", "view", "123"], ["pr", "view", "-R", "example/demo", "123"]),
        (
            ["pr", "list", "--state", "open"],
            ["pr", "list", "-R", "example/demo", "--state", "open"],
        ),
        (["pr", "checks", "123"], ["pr", "checks", "-R", "example/demo", "123"]),
        (["issue", "view", "42"], ["issue", "view", "-R", "example/demo", "42"]),
        (
            ["issue", "list", "--limit", "5"],
            ["issue", "list", "-R", "example/demo", "--limit", "5"],
        ),
        (["run", "list", "--limit", "3"], ["run", "list", "-R", "example/demo", "--limit", "3"]),
        (
            ["run", "view", "999", "--log-failed"],
            ["run", "view", "-R", "example/demo", "999", "--log-failed"],
        ),
        (["release", "list"], ["release", "list", "-R", "example/demo"]),
        (["release", "view", "v1.0.0"], ["release", "view", "-R", "example/demo", "v1.0.0"]),
        (["workflow", "list"], ["workflow", "list", "-R", "example/demo"]),
        (
            ["workflow", "run", "ci.yml", "-f", "env=staging"],
            ["workflow", "run", "-R", "example/demo", "ci.yml", "-f", "env=staging"],
        ),
        (["repo", "autolink", "list"], ["repo", "autolink", "list", "-R", "example/demo"]),
        (
            [
                "repo", "autolink", "create", "TICKET-",
                "https://example.com/TICKET?query=<num>",
            ],
            [
                "repo", "autolink", "create", "-R", "example/demo", "TICKET-",
                "https://example.com/TICKET?query=<num>",
            ],
        ),
        (["repo", "deploy-key", "list"], ["repo", "deploy-key", "list", "-R", "example/demo"]),
        (["repo", "read-dir", "docs"], ["repo", "read-dir", "-R", "example/demo", "docs"]),
        (
            ["repo", "read-file", "README.md"],
            ["repo", "read-file", "-R", "example/demo", "README.md"],
        ),
        (
            ["repo", "rename", "renamed-demo"],
            ["repo", "rename", "-R", "example/demo", "renamed-demo"],
        ),
        (["repo", "view", "--json", "name"], ["repo", "view", "example/demo", "--json", "name"]),
        (["repo", "view"], ["repo", "view", "example/demo"]),
        (
            [
                "issue", "create", "--title", "Check -R handling",
                "--body", "See https://github.com/other/repo/issues/1",
            ],
            [
                "issue", "create", "-R", "example/demo", "--title", "Check -R handling",
                "--body", "See https://github.com/other/repo/issues/1",
            ],
        ),
        (
            ["--no-attribution", "pr", "create", "--title", "t", "--body", "b"],
            [
                "--no-attribution", "pr", "create", "-R", "example/demo",
                "--title", "t", "--body", "b",
            ],
        ),
        (
            ["issue", "close", "42", "--duplicate-of", "https://github.com/other/repo/issues/9"],
            [
                "issue", "close", "-R", "example/demo", "42",
                "--duplicate-of", "https://github.com/other/repo/issues/9",
            ],
        ),
        (
            [
                "issue", "edit", "42",
                "--add-blocked-by", "https://github.com/other/repo/issues/9",
                "--parent", "https://github.com/other/repo/issues/1",
            ],
            [
                "issue", "edit", "-R", "example/demo", "42",
                "--add-blocked-by", "https://github.com/other/repo/issues/9",
                "--parent", "https://github.com/other/repo/issues/1",
            ],
        ),
        (
            ["issue", "artifact", "create", "42", "https://example.com/report"],
            [
                "issue", "artifact", "create", "-R", "example/demo",
                "42", "https://example.com/report",
            ],
        ),
        (
            ["issue", "transfer", "42", "https://github.com/other/dest"],
            ["issue", "transfer", "-R", "example/demo", "42", "https://github.com/other/dest"],
        ),
        (
            ["issue", "develop", "--list", "42"],
            ["issue", "develop", "-R", "example/demo", "--list", "42"],
        ),
        (
            ["issue", "develop", "42", "--branch-repo", "fork/repo"],
            ["issue", "develop", "-R", "example/demo", "42", "--branch-repo", "fork/repo"],
        ),
        (
            ["pr", "checkout", "12", "--", "--detach"],
            ["pr", "checkout", "-R", "example/demo", "12", "--", "--detach"],
        ),
    ],
)
def test_default_repo_args_injects_selected_repo_for_supported_forms(
    gh_args: list[str], expected: list[str],
) -> None:
    assert repos_gh_args.default_repo_args("example/demo", gh_args) == expected


@pytest.mark.parametrize(
    "gh_args",
    [
        ["pr", "view", "123", "-R", "other/repo"],
        ["pr", "view", "123", "--repo", "other/repo"],
        ["pr", "view", "123", "--repo=other/repo"],
        ["pr", "view", "123", "-Rother/repo"],
        ["pr", "-R", "other/repo", "view", "123"],
        ["-R", "other/repo", "pr", "view", "123"],
        ["pr", "view", "https://github.com/other/repo/pull/123"],
        ["issue", "comment", "https://github.com/other/repo/issues/7", "--body", "hi"],
        [
            "issue", "artifact", "create",
            "https://github.com/other/repo/issues/42", "https://example.com/report",
        ],
        ["issue", "develop", "--list", "--issue-repo", "other/repo", "42"],
        ["issue", "develop", "--list", "--issue-repo=other/repo", "42"],
        ["issue", "develop", "42", "-i", "other/repo", "--branch-repo", "fork/repo"],
        ["issue", "develop", "42", "-iother/repo", "--name", "feat"],
        ["issue", "develop", "-li", "other/repo", "42"],
        ["pr", "view", "-w", "https://github.com/other/repo/pull/123"],
        ["run", "list", "--repo", "other/repo"],
        ["release", "view", "v1", "-R", "other/repo"],
        ["workflow", "list", "--repo=other/repo"],
        ["repo", "autolink", "list", "-R", "other/repo"],
        ["repo", "autolink", "-R", "other/repo", "list"],
        ["repo", "deploy-key", "list", "--repo", "other/repo"],
        ["repo", "read-dir", "-R", "other/repo"],
        ["repo", "read-file", "README.md", "--repo", "other/repo"],
        ["repo", "view", "other/repo", "--json", "name"],
        ["repo", "view", "https://github.com/other/repo"],
        ["repo", "view", "--", "other/repo"],
        ["pr", "view", "--", "https://github.com/other/repo/pull/123"],
    ],
)
def test_default_repo_args_preserves_explicit_repository_selectors(gh_args: list[str]) -> None:
    assert repos_gh_args.default_repo_args("example/demo", gh_args) == gh_args


@pytest.mark.parametrize(
    "gh_args",
    [
        ["api", "repos/example/demo/issues"],
        ["api", "user"],
        ["auth", "status"],
        ["auth", "token"],
        ["repo", "list"],
        ["repo", "list", "example"],
        ["repo", "create", "new-repo"],
        ["repo", "clone", "example/demo"],
        ["repo", "gitignore", "list"],
        ["repo", "license", "list"],
        ["repo", "set-default", "--view"],
        ["repo", "edit", "--description", "updated"],
        ["search", "issues", "bug"],
        ["status"],
        ["pr"],
        ["pr", "--help"],
        ["issue", "list", "--help"],
        ["repo", "view", "--help"],
        ["repo", "autolink"],
        ["issue", "artifact"],
        ["--version"],
    ],
)
def test_default_repo_args_skips_commands_without_repository_selector_support(
    gh_args: list[str],
) -> None:
    assert repos_gh_args.default_repo_args("example/demo", gh_args) == gh_args


def test_default_repo_args_resolves_registered_repo_name_and_skips_bare_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = repos.ReposRegistry()
    registry.repos["sample"] = repos.RepoEntry(
        name="sample", remote="https://github.com/example-org/sample.git",
    )
    registry.repos["azdo"] = repos.RepoEntry(
        name="azdo", remote="https://dev.azure.com/org/proj/_git/azdo", account="work",
    )
    monkeypatch.setattr(repos, "find_repo", lambda name: registry.repos.get(name))

    assert repos_gh_args.default_repo_args("sample", ["pr", "view", "9"]) == [
        "pr", "view", "-R", "example-org/sample", "9",
    ]
    assert repos_gh_args.default_repo_args("azdo", ["pr", "view", "9"]) == ["pr", "view", "9"]
    assert repos_gh_args.default_repo_args("unregistered-owner", ["pr", "view", "9"]) == [
        "pr", "view", "9",
    ]


def test_repos_gh_implicit_and_explicit_targets_preserve_identity_and_write_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: "/fake/gh")
    monkeypatch.setattr(cfg, "load_config", lambda: object())
    monkeypatch.setattr(main, "_infer_active_github_slug", lambda _cfg: "example/inferred")
    monkeypatch.setattr(repos, "is_unresolved_registered_target", lambda _target: False)
    monkeypatch.setattr(repos, "account_for_github_slug", lambda _target, **_kw: "fixture-user")
    monkeypatch.setattr(git_ops, "gh_token_for_account", lambda _acct: "fixture-token")

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        calls.append(list(cmd))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    # Implicit target (omitted before `--`) defaults `-R` to the inferred active repo
    assert main.cmd_repos_dispatch(["gh", "--", "pr", "view", "123"]) == 0
    # Explicit target defaults `-R` to the explicit target
    assert main.cmd_repos_dispatch(["gh", "example/other", "--", "run", "list"]) == 0
    # Explicit `-R` after `--` is preserved verbatim
    assert main.cmd_repos_dispatch(
        ["gh", "example/other", "--", "pr", "view", "123", "-R", "upstream/repo"],
    ) == 0
    # `api` and `auth` receive no repository flags
    assert main.cmd_repos_dispatch(
        ["gh", "example/other", "--", "api", "repos/example/other"],
    ) == 0
    assert main.cmd_repos_dispatch(["gh", "example/other", "--", "auth", "status"]) == 0

    assert calls == [
        ["/fake/gh", "pr", "view", "-R", "example/inferred", "123"],
        ["/fake/gh", "run", "list", "-R", "example/other"],
        ["/fake/gh", "pr", "view", "123", "-R", "upstream/repo"],
        ["/fake/gh", "api", "repos/example/other"],
        ["/fake/gh", "auth", "status"],
    ]


def test_repos_gh_write_invocation_still_runs_attribution_with_defaulted_repo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import auto_attribution

    monkeypatch.setattr(shutil, "which", lambda _name: "/fake/gh")
    monkeypatch.setattr(repos, "is_unresolved_registered_target", lambda _target: False)
    monkeypatch.setattr(repos, "account_for_github_slug", lambda _target, **_kw: "fixture-user")
    monkeypatch.setattr(git_ops, "gh_token_for_account", lambda _acct: "fixture-token")

    seen_attribution: list[tuple[str, list[str]]] = []

    def fake_prepare(
        executable: str, target: str, gh_args: list[str], *, env: dict[str, str],
    ) -> tuple[list[str], list[Path]]:
        seen_attribution.append((target, list(gh_args)))
        return [*gh_args, "--attributed"], []

    monkeypatch.setattr(auto_attribution, "prepare_gh_invocation", fake_prepare)
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kw: Any) -> SimpleNamespace:
        calls.append(list(cmd))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    rc = main.cmd_repos_dispatch(
        ["gh", "example/demo", "--", "issue", "create", "--title", "Bug", "--body", "Details"],
    )
    assert rc == 0
    assert seen_attribution == [
        (
            "example/demo",
            ["issue", "create", "-R", "example/demo", "--title", "Bug", "--body", "Details"],
        ),
    ]
    assert calls == [
        [
            "/fake/gh", "issue", "create", "-R", "example/demo",
            "--title", "Bug", "--body", "Details", "--attributed",
        ],
    ]


@pytest.mark.parametrize(
    ("gh_args", "stderr_text", "exit_code"),
    [
        (
            ["issue", "list", "--json", "number", "title"],
            'unknown argument "title"; please quote all values that have spaces\n',
            1,
        ),
        (
            ["pr", "list", "--json", "number", "title", "state"],
            'unknown arguments ["title" "state"]; please quote all values that have spaces\n',
            1,
        ),
        (
            ["run", "list", "--json", "databaseId", "status"],
            'unknown command "status" for "gh run list"\n',
            1,
        ),
        (
            ["issue", "view", "17697", "--json", "field1", "field2"],
            "accepts 1 arg(s), received 2\n",
            2,
        ),
        (
            ["pr", "view", "42", "--json=field1", "field2"],
            "accepts at most 1 arg(s), received 2",
            1,
        ),
        (
            ["pr", "view", "--json", "number", "title", "main"],
            "accepts at most 1 arg(s), received 2\n",
            1,
        ),
    ],
)
def test_powershell_split_json_diagnostic_preserves_failure_and_prints_one_hint_line(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    gh_args: list[str],
    stderr_text: str,
    exit_code: int,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: "/fake/gh")
    monkeypatch.setattr(repos, "is_unresolved_registered_target", lambda _target: False)
    monkeypatch.setattr(repos, "account_for_github_slug", lambda _target, **_kw: "fixture-user")
    monkeypatch.setattr(git_ops, "gh_token_for_account", lambda _acct: "fixture-token")

    def fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        assert kwargs.get("stderr") is subprocess.PIPE
        return SimpleNamespace(returncode=exit_code, stderr=stderr_text.encode("utf-8"))

    monkeypatch.setattr(subprocess, "run", fake_run)

    rc = main.cmd_repos_dispatch(["gh", "example/demo", "--", *gh_args])

    assert rc == exit_code
    captured = capsys.readouterr()
    assert captured.out == ""
    assert stderr_text.strip() in captured.err
    hint_lines = [line for line in captured.err.splitlines() if line.startswith("Hint:")]
    assert len(hint_lines) == 1
    assert "--json 'field1,field2'" in hint_lines[0]
    assert "main" not in hint_lines[0]


@pytest.mark.parametrize(
    ("gh_args", "exit_code", "stderr_text"),
    [
        (["issue", "list", "--json", "number,title"], 1, 'unknown argument "extra"\n'),
        (["issue", "list", "--json", "number", "title"], 0, ""),
        (["issue", "list", "--json", "number", "title"], 1, "HTTP 401: Bad credentials\n"),
        (["issue", "list", "--json", "number", "title"], 1, 'Unknown JSON field: "title"\n'),
    ],
)
def test_powershell_split_json_diagnostic_stays_silent_for_non_matching_cases(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    gh_args: list[str],
    exit_code: int,
    stderr_text: str,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: "/fake/gh")
    monkeypatch.setattr(repos, "is_unresolved_registered_target", lambda _target: False)
    monkeypatch.setattr(repos, "account_for_github_slug", lambda _target, **_kw: "fixture-user")
    monkeypatch.setattr(git_ops, "gh_token_for_account", lambda _acct: "fixture-token")
    monkeypatch.setattr(
        subprocess, "run",
        lambda _cmd, **_kw: SimpleNamespace(
            returncode=exit_code, stderr=stderr_text.encode("utf-8"),
        ),
    )

    rc = main.cmd_repos_dispatch(["gh", "example/demo", "--", *gh_args])

    assert rc == exit_code
    captured = capsys.readouterr()
    assert "Hint:" not in captured.err


def test_require_account_preserves_verification_defaults_repo_and_emits_split_json_hint(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: "fixture-gh")
    monkeypatch.setattr(repos, "is_unresolved_registered_target", lambda _target: False)
    monkeypatch.setattr(
        repos_gh_credentials, "account_selection",
        lambda _target: AccountSelection("account-x", True),
    )

    def fake_obs(command: list[str], **_options: Any) -> SimpleNamespace:
        if command[1:3] == ["auth", "token"]:
            return SimpleNamespace(returncode=0, stdout="selected-fixture\n")
        return SimpleNamespace(
            returncode=0,
            stdout="HTTP/2 200\n\n" + json.dumps({"login": "account-x"}),
        )

    requests: list[list[str]] = []

    def fake_run(command: list[str], **options: Any) -> SimpleNamespace:
        requests.append(list(command))
        assert options["env"]["GH_TOKEN"] == "selected-fixture"
        assert options["stderr"] is subprocess.PIPE
        return SimpleNamespace(
            returncode=1,
            stderr=b'unknown argument "title"; please quote all values that have spaces\n',
        )

    monkeypatch.setattr(observation, "run_caller_owned", fake_obs)
    monkeypatch.setattr(subprocess, "run", fake_run)

    rc = main.cmd_repos_dispatch([
        "gh", "--require-account", "example/repository", "--",
        "issue", "list", "--json", "number", "title",
    ])

    assert rc == 1
    assert requests == [
        ["fixture-gh", "issue", "list", "-R", "example/repository", "--json", "number", "title"],
    ]
    captured = capsys.readouterr()
    assert 'unknown argument "title"' in captured.err
    assert "--json 'field1,field2'" in captured.err


def test_fast_path_subprocess_emits_split_json_hint_without_heavy_imports(tmp_path: Path) -> None:
    state_dir = tmp_path / ".agent-worktrees"
    state_dir.mkdir(parents=True)
    (state_dir / "repos.yaml").write_text(
        "schema_version: 1\naccount_map:\n  example: fixture-login\n",
        encoding="utf-8",
    )
    src = Path(__file__).resolve().parents[1] / "src"
    libs = Path(__file__).resolve().parents[3] / "libs"
    py_path = [str(src)]
    for lib in sorted(libs.iterdir()):
        candidate = lib / "src" if (lib / "src").is_dir() else lib
        if candidate.is_dir():
            py_path.append(str(candidate))
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(py_path),
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "AGENT_HOME": str(tmp_path),
        "AGENT_WORKTREES_HOME": str(state_dir),
    }
    env.pop("GH_TOKEN", None)
    code = (
        "import shutil, subprocess, sys\n"
        "from types import SimpleNamespace\n"
        "from agent_worktrees.current_roster_entry import select_repos_gh\n"
        "seen = []\n"
        "def fake_run(cmd, **kwargs):\n"
        "    seen.append(list(cmd))\n"
        "    if cmd[1:4] == ['auth', 'token', '--user']:\n"
        "        return SimpleNamespace(returncode=0, stdout='fixture-tok\\n')\n"
        "    return SimpleNamespace(returncode=1, stderr=b'accepts 1 arg(s), received 2\\n')\n"
        "shutil.which = lambda _name: '/fake/gh'\n"
        "subprocess.run = fake_run\n"
        "argv = [\n"
        "    'repos', 'gh', 'example/demo', '--',\n"
        "    'issue', 'view', '1', '--json', 'field1', 'field2',\n"
        "]\n"
        "fn = select_repos_gh(argv)\n"
        "assert fn is not None\n"
        "rc = fn()\n"
        "assert rc == 1, rc\n"
        "expected = [\n"
        "    '/fake/gh', 'issue', 'view', '-R', 'example/demo',\n"
        "    '1', '--json', 'field1', 'field2',\n"
        "]\n"
        "assert seen[1] == expected, seen\n"
        "assert 'agent_worktrees.__main__' not in sys.modules\n"
        "assert 'agent_worktrees.auto_attribution' not in sys.modules\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "accepts 1 arg(s), received 2" in proc.stderr
    assert "--json 'field1,field2'" in proc.stderr
