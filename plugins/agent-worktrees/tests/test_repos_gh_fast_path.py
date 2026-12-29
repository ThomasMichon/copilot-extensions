"""Regression tests for ``repos gh`` early entry and read-only fast path (#17695)."""

from __future__ import annotations

import builtins
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_worktrees import repos_gh_entry as entry


@pytest.mark.parametrize("argv", [
    [],
    ["repos"],
    ["repos", "gh"],
    ["repos", "gh", "--help"],
    ["repos", "gh", "-h"],
    ["repos", "gh", "owner/repo", "--", "issue", "view", "--help"],
    ["repos", "list"],
    ["--unknown", "repos", "gh", "owner/repo", "--", "issue", "list"],
    ["--project", "", "repos", "gh", "owner/repo", "--", "issue", "list"],
    ["--project", "a", "--project", "b", "repos", "gh", "owner/repo", "--", "issue", "list"],
    ["repos", "gh", "--project", "sample", "owner/repo", "--", "issue", "view", "1"],
    ["repos", "gh", "-p", "sample", "owner/repo", "--", "issue", "view", "1"],
    ["repos", "gh", "--project=sample", "owner/repo", "--", "issue", "view", "1"],
    ["get", "machine"],
])
def test_unselected_forms_decline_without_imports_or_cwd(
    monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    def forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("selector performed an effect")

    with monkeypatch.context() as guarded:
        guarded.setattr(builtins, "open", forbidden)
        guarded.setattr(Path, "cwd", forbidden)
        guarded.setattr(builtins, "__import__", forbidden)
        assert entry.select_repos_gh(argv) is None


@pytest.mark.parametrize("argv", [
    ["repos", "gh", "owner/repo", "--", "issue", "view", "1"],
    ["agent-worktrees", "repos", "gh", "owner/repo", "--", "pr", "list"],
    ["repos", "gh", "--require-account", "owner/repo", "--", "issue", "list"],
    ["-p", "sample", "repos", "gh", "owner/repo", "--", "pr", "checks", "1"],
    ["--project=sample", "repos", "gh", "--", "issue", "list"],
    ["repos", "gh", "owner/repo", "--", "pr", "create", "-p", "project-board"],
])
def test_supported_forms_select_without_eager_effects(
    monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    with monkeypatch.context() as guarded:
        guarded.setattr(Path, "cwd", lambda: pytest.fail("eager cwd read"))
        guarded.setattr(builtins, "__import__", lambda *a, **k: pytest.fail("eager import"))
        selected = entry.select_repos_gh(argv)
    assert callable(selected)


@pytest.mark.parametrize(
    ("gh_args", "expected_needs", "expected_effective"),
    [
        (["issue", "view", "1", "-R", "o/r"], False, ["issue", "view", "1", "-R", "o/r"]),
        (["issue", "list", "--state", "open"], False, ["issue", "list", "--state", "open"]),
        (["pr", "view", "42", "--json", "title"], False, ["pr", "view", "42", "--json", "title"]),
        (["pr", "list", "--limit", "5"], False, ["pr", "list", "--limit", "5"]),
        (["pr", "checks", "42"], False, ["pr", "checks", "42"]),
        (["pr", "diff", "42"], False, ["pr", "diff", "42"]),
        (["run", "list", "--limit", "5"], False, ["run", "list", "--limit", "5"]),
        (["repo", "view", "o/r"], False, ["repo", "view", "o/r"]),
        (["auth", "status"], False, ["auth", "status"]),
        (["api", "repos/o/r/issues/1"], False, ["api", "repos/o/r/issues/1"]),
        (
            ["api", "-X", "GET", "repos/o/r/pulls"],
            False,
            ["api", "-X", "GET", "repos/o/r/pulls"],
        ),
        (
            ["api", "--method=GET", "repos/o/r/pulls"],
            False,
            ["api", "--method=GET", "repos/o/r/pulls"],
        ),
        (
            ["pr", "create", "--no-attribution", "--body", "hi"],
            False,
            ["pr", "create", "--body", "hi"],
        ),
        (
            ["issue", "comment", "1", "--body", "--no-attribution"],
            True,
            ["issue", "comment", "1", "--body", "--no-attribution"],
        ),
        (
            ["pr", "create", "--title", "t", "--body", "b"],
            True,
            ["pr", "create", "--title", "t", "--body", "b"],
        ),
        (["pr", "edit", "1", "--body", "b"], True, ["pr", "edit", "1", "--body", "b"]),
        (["pr", "comment", "1", "--body", "b"], True, ["pr", "comment", "1", "--body", "b"]),
        (
            ["pr", "review", "1", "--comment", "--body", "b"],
            True,
            ["pr", "review", "1", "--comment", "--body", "b"],
        ),
        (
            ["issue", "create", "--title", "t", "--body", "b"],
            True,
            ["issue", "create", "--title", "t", "--body", "b"],
        ),
        (["issue", "edit", "1", "--body", "b"], True, ["issue", "edit", "1", "--body", "b"]),
        (["issue", "comment", "1", "--body", "b"], True, ["issue", "comment", "1", "--body", "b"]),
        (
            ["api", "-X", "POST", "repos/o/r/issues/1/comments", "-f", "body=hi"],
            True,
            ["api", "-X", "POST", "repos/o/r/issues/1/comments", "-f", "body=hi"],
        ),
        (
            ["api", "-XPATCH", "repos/o/r/pulls/1"],
            True,
            ["api", "-XPATCH", "repos/o/r/pulls/1"],
        ),
        (
            ["api", "repos/o/r/issues/1/comments", "-f", "body=hi"],
            True,
            ["api", "repos/o/r/issues/1/comments", "-f", "body=hi"],
        ),
        (
            ["api", "repos/o/r/issues/1/comments", "-F", "body=@msg.md"],
            True,
            ["api", "repos/o/r/issues/1/comments", "-F", "body=@msg.md"],
        ),
        (
            ["api", "repos/o/r/issues/1/comments", "--input", "body.json"],
            True,
            ["api", "repos/o/r/issues/1/comments", "--input", "body.json"],
        ),
        (
            ["api", "repos/o/r/issues/1/comments", "-ifbody=hi"],
            True,
            ["api", "repos/o/r/issues/1/comments", "-ifbody=hi"],
        ),
    ],
)
def test_gh_args_need_attribution_classification(
    gh_args: list[str], expected_needs: bool, expected_effective: list[str],
) -> None:
    needs, effective = entry.gh_args_need_attribution(gh_args)
    assert needs is expected_needs
    assert effective == expected_effective


def _subprocess_env(tmp_path: Path) -> dict[str, str]:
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
        "AGENT_WORKTREES_HOME": str(tmp_path / ".agent-worktrees"),
    }
    env.pop("GH_TOKEN", None)
    env.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    return env


def test_readonly_repos_gh_fast_path_skips_heavy_modules_and_preserves_auth(
    tmp_path: Path,
) -> None:
    """Read-only ``repos gh`` skips ``__main__``/``installation_cli``/``auto_attribution``
    while keeping repository-scoped token injection and fail-closed auth checks.
    """
    state_dir = tmp_path / ".agent-worktrees"
    state_dir.mkdir(parents=True)
    (state_dir / "repos.yaml").write_text(
        "schema_version: 1\n"
        "account_map:\n"
        "  example: fixture-login\n"
        "repos:\n"
        "  azdo-only:\n"
        "    class: reference\n"
        "    remote: https://example.visualstudio.com/org/_git/azdo-only\n",
        encoding="utf-8",
    )
    code = (
        "import shutil, subprocess, sys\n"
        "from types import SimpleNamespace\n"
        "from agent_worktrees.current_roster_entry import select_repos_gh\n"
        "calls = []\n"
        "def fake_run(cmd, **kwargs):\n"
        "    calls.append((list(cmd), kwargs.get('env', {}).get('GH_TOKEN')))\n"
        "    if cmd[1:4] == ['auth', 'token', '--user']:\n"
        "        return SimpleNamespace(returncode=0, stdout='fixture-tok\\n')\n"
        "    return SimpleNamespace(returncode=0, stdout='')\n"
        "shutil.which = lambda name: '/fake/gh'\n"
        "subprocess.run = fake_run\n"
        "fn = select_repos_gh(['repos', 'gh', 'example/demo', '--', 'issue', 'view', '1'])\n"
        "assert fn is not None\n"
        "assert fn() == 0\n"
        "assert calls[0][0] == ['/fake/gh', 'auth', 'token', '--user', 'fixture-login']\n"
        "assert calls[1] == (\n"
        "    ['/fake/gh', 'issue', 'view', '-R', 'example/demo', '1'], 'fixture-tok'\n"
        ")\n"
        "forbidden = (\n"
        "    'agent_worktrees.__main__',\n"
        "    'agent_worktrees.installation_cli',\n"
        "    'agent_worktrees.auto_attribution',\n"
        "    'agent_worktrees.gh_auto_attribution',\n"
        "    'agent_worktrees.identity_vault',\n"
        "    'agent_worktrees.identity_marker',\n"
        ")\n"
        "loaded = [m for m in forbidden if m in sys.modules]\n"
        "assert not loaded, f'loaded heavy modules on read-only fast path: {loaded}'\n"
        # Unresolved registered target must still fail closed without invoking gh
        "fn_unres = select_repos_gh(['repos', 'gh', 'azdo-only', '--', 'issue', 'list'])\n"
        "assert fn_unres is not None and fn_unres() == 1\n"
        "assert len(calls) == 2\n"
        # Missing token for configured account must still fail closed without invoking gh
        "def fail_token(cmd, **kwargs):\n"
        "    calls.append((list(cmd), kwargs.get('env', {}).get('GH_TOKEN')))\n"
        "    return SimpleNamespace(returncode=1, stdout='')\n"
        "subprocess.run = fail_token\n"
        "fn_fail = select_repos_gh(['repos', 'gh', 'example/demo', '--', 'issue', 'view', '1'])\n"
        "assert fn_fail is not None and fn_fail() == 1\n"
        "assert len(calls) == 3\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_readonly_repos_gh_honors_explicit_project_anchor_routing(tmp_path: Path) -> None:
    """``-p <project> repos gh <target> -- <readonly>`` chdirs to the selected anchor."""
    anchor = tmp_path / "sample-anchor"
    anchor.mkdir()
    (anchor / ".git").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    state_dir = tmp_path / ".agent-worktrees"
    proj_dir = state_dir / "projects" / "sample"
    proj_dir.mkdir(parents=True)
    (state_dir / "projects.yaml").write_text(
        f"projects:\n  sample:\n    anchor: {anchor.as_posix()}\n",
        encoding="utf-8",
    )
    (state_dir / "repos.yaml").write_text(
        "schema_version: 1\n"
        "account_map:\n"
        "  example: fixture-login\n"
        "repos:\n"
        "  sample:\n"
        "    class: worktree\n"
        "    remote: https://github.com/example/sample.git\n"
        f"    windows: {anchor.as_posix()}\n"
        f"    linux: {anchor.as_posix()}\n"
        f"    wsl: {anchor.as_posix()}\n",
        encoding="utf-8",
    )
    code = (
        "import os, shutil, subprocess, sys\n"
        "from pathlib import Path\n"
        "from types import SimpleNamespace\n"
        "from agent_worktrees.current_roster_entry import select_repos_gh\n"
        "seen_cwds = []\n"
        "def fake_run(cmd, **kwargs):\n"
        "    if cmd[0] == '/fake/gh' and cmd[1:4] == ['auth', 'token', '--user']:\n"
        "        return SimpleNamespace(returncode=0, stdout='fixture-tok\\n')\n"
        "    if cmd[0] == '/fake/gh':\n"
        "        seen_cwds.append(Path.cwd().resolve())\n"
        "    return SimpleNamespace(returncode=0, stdout='')\n"
        "shutil.which = lambda name: '/fake/gh'\n"
        "subprocess.run = fake_run\n"
        "argv = ['-p', 'sample', 'repos', 'gh', 'example/sample', '--', 'issue', 'view', '1']\n"
        "fn = select_repos_gh(argv)\n"
        "assert fn is not None and fn() == 0\n"
        f"assert seen_cwds == [Path({str(anchor)!r}).resolve()], f'wrong cwd: {{seen_cwds}}'\n"
        "assert 'agent_worktrees.__main__' not in sys.modules\n"
        "assert 'agent_worktrees.auto_attribution' not in sys.modules\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=outside,
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

