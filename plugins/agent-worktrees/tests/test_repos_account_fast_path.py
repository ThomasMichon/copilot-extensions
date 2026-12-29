"""Regression tests for ``repos account`` and ``repos account-for`` early entry."""

from __future__ import annotations

import builtins
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_worktrees import repos_account_entry as entry


@pytest.mark.parametrize("argv", [
    [],
    ["repos"],
    ["repos", "list"],
    ["repos", "account", "--help"],
    ["repos", "account", "-h"],
    ["repos", "account", "list", "--help"],
    ["repos", "account", "list", "--unknown"],
    ["repos", "account", "default", "fixture-login"],
    ["repos", "account", "default", "--unset"],
    ["repos", "account", "default", "--help"],
    ["repos", "account", "set", "owner", "login"],
    ["repos", "account", "unset", "owner"],
    ["repos", "account", "reconcile"],
    ["repos", "account", "unknown"],
    ["repos", "account-for"],
    ["repos", "account-for", ""],
    ["repos", "account-for", "--json"],
    ["repos", "account-for", "--json", "owner/repo"],
    ["repos", "account-for", "owner/repo", "--help"],
    ["repos", "account-for", "owner/repo", "--unknown"],
    ["repos", "account-for", "owner/repo", "extra"],
    ["repos", "copilot-account-for"],
    ["repos", "copilot-account-for", ""],
    ["repos", "copilot-account-for", "--json"],
    ["repos", "copilot-account-for", "sample"],
    ["repos", "copilot-account-for", "sample", "--json"],
    ["-p", "caller", "repos", "copilot-account-for", "target"],
    ["--project=caller", "repos", "copilot-account-for", "target", "--json"],
    ["repos", "copilot-account-for", "sample", "--help"],
    ["--project", "", "repos", "account", "list"],
    ["--project", "a", "--project", "b", "repos", "account", "list"],
    ["repos", "account", "list", "--project", "sample"],
    ["repos", "account", "list", "-p", "sample"],
    ["repos", "account-for", "owner/repo", "--project=sample"],
    ["--unknown", "repos", "account", "list"],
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
        assert entry.select_repos_account_read(argv) is None


@pytest.mark.parametrize("argv", [
    ["repos", "account"],
    ["agent-worktrees", "repos", "account", "list"],
    ["repos", "account", "list", "--json"],
    ["repos", "account", "list", "--json", "--with-resolutions"],
    ["repos", "account", "list", "--with-resolutions", "--json"],
    ["repos", "account", "default"],
    ["-p", "sample", "repos", "account", "list", "--json", "--with-resolutions"],
    ["--project=sample", "repos", "account", "default"],
    ["repos", "account-for", "owner/repo"],
    ["repos", "account-for", "owner/repo", "--json"],
    ["-p", "sample", "repos", "account-for", "owner/repo"],
])
def test_supported_forms_select_without_eager_effects(
    monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    with monkeypatch.context() as guarded:
        guarded.setattr(Path, "cwd", lambda: pytest.fail("eager cwd read"))
        guarded.setattr(builtins, "__import__", lambda *a, **k: pytest.fail("eager import"))
        selected = entry.select_repos_account_read(argv)
    assert callable(selected)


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
    env.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    return env


def test_repos_account_fast_path_skips_heavy_modules_and_preserves_outputs(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / ".agent-worktrees"
    state_dir.mkdir(parents=True)
    (state_dir / "repos.yaml").write_text(
        "schema_version: 1\n"
        "account_map:\n"
        "  'github.com:*': default-login\n"
        "  example: fixture-login\n"
        "repos:\n"
        "  demo:\n"
        "    class: worktree\n"
        "    remote: https://github.com/example/demo.git\n"
        "    copilot_account: copilot-login\n",
        encoding="utf-8",
    )
    code = (
        "import io, json, sys\n"
        "from contextlib import redirect_stdout\n"
        "from agent_worktrees import output\n"
        "from agent_worktrees.current_roster_entry import select_repos_account_read\n"
        "stdio_calls = 0\n"
        "def fake_stdio():\n"
        "    global stdio_calls\n"
        "    stdio_calls += 1\n"
        "output.ensure_utf8_stdio = fake_stdio\n"
        "def run(argv):\n"
        "    fn = select_repos_account_read(argv)\n"
        "    assert fn is not None, argv\n"
        "    buf = io.StringIO()\n"
        "    orig_real = sys.__stdout__\n"
        "    sys.__stdout__ = buf\n"
        "    try:\n"
        "        with redirect_stdout(buf):\n"
        "            rc = fn()\n"
        "    finally:\n"
        "        sys.__stdout__ = orig_real\n"
        "    return rc, buf.getvalue()\n"
        "rc, out = run(['repos', 'account', 'list', '--json', '--with-resolutions'])\n"
        "assert rc == 0\n"
        "snap = json.loads(out)\n"
        "assert snap['account_map'] == {'github.com:*': 'default-login', 'example': 'fixture-login'}\n"
        "assert snap['default_account'] == 'default-login'\n"
        "assert snap['repository_accounts']['example/demo'] == 'fixture-login'\n"
        "assert snap['owner_accounts']['example'] == 'fixture-login'\n"
        "rc, out = run(['repos', 'account', 'default'])\n"
        "assert rc == 0 and out.strip() == 'default-login'\n"
        "rc, out = run(['repos', 'account-for', 'example/demo'])\n"
        "assert rc == 0 and out.strip() == 'fixture-login'\n"
        "rc, out = run(['repos', 'account-for', 'example/demo', '--json'])\n"
        "assert rc == 0 and json.loads(out) == {'version': 1, 'target': 'example/demo', 'account': 'fixture-login'}\n"
        "rc, out = run(['repos', 'account-for', 'missing-repo'])\n"
        "assert rc == 0 and out.strip() == 'default-login'\n"
        "assert stdio_calls == 5\n"
        "forbidden = (\n"
        "    'agent_worktrees.__main__',\n"
        "    'agent_worktrees.worktree_creation',\n"
        "    'agent_worktrees.handoff_cutover',\n"
        "    'agent_worktrees.prune',\n"
        "    'agent_worktrees.pr_ops',\n"
        "    'agent_worktrees.installation_cli',\n"
        "    'agent_worktrees.auto_attribution',\n"
        ")\n"
        "loaded = [m for m in forbidden if m in sys.modules]\n"
        "assert not loaded, f'loaded heavy modules: {loaded}'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_repos_account_with_resolutions_preserves_strict_error_exit_code(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / ".agent-worktrees"
    state_dir.mkdir(parents=True)
    (state_dir / "repos.yaml").write_text(":\n  - [unterminated\n", encoding="utf-8")
    code = (
        "import sys\n"
        "from agent_worktrees.current_roster_entry import select_repos_account_read\n"
        "fn = select_repos_account_read(['repos', 'account', 'list', '--json', '--with-resolutions'])\n"
        "assert fn is not None\n"
        "rc = fn()\n"
        "assert 'agent_worktrees.__main__' not in sys.modules\n"
        "sys.exit(rc)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert "error" in payload


def test_repos_account_unknown_project_emits_guard_note(tmp_path: Path) -> None:
    state_dir = tmp_path / ".agent-worktrees"
    state_dir.mkdir(parents=True)
    (state_dir / "repos.yaml").write_text("schema_version: 1\n", encoding="utf-8")
    code = (
        "import sys\n"
        "from agent_worktrees.current_roster_entry import select_repos_account_read\n"
        "fn = select_repos_account_read(['-p', 'unknown-proj', 'repos', 'account', 'list', '--json'])\n"
        "assert fn is not None\n"
        "rc = fn()\n"
        "assert 'agent_worktrees.__main__' not in sys.modules\n"
        "sys.exit(rc)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "unknown-proj" in proc.stderr
    assert json.loads(proc.stdout) == {"version": 1, "account_map": {}, "default_account": None}


def test_repos_account_for_unmapped_without_default_exits_one(tmp_path: Path) -> None:
    state_dir = tmp_path / ".agent-worktrees"
    state_dir.mkdir(parents=True)
    (state_dir / "repos.yaml").write_text("schema_version: 1\n", encoding="utf-8")
    code = (
        "import sys\n"
        "from agent_worktrees.current_roster_entry import select_repos_account_read\n"
        "fn = select_repos_account_read(['repos', 'account-for', 'unmapped/repo', '--json'])\n"
        "assert fn is not None\n"
        "rc = fn()\n"
        "assert 'agent_worktrees.__main__' not in sys.modules\n"
        "sys.exit(rc)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert json.loads(proc.stdout) == {"version": 1, "target": "unmapped/repo", "account": None}
