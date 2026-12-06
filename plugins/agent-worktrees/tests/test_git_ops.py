"""Tests for agent_worktrees.git_ops — git wrappers and classification."""

from __future__ import annotations

import platform
import shutil
import subprocess
import typing
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import agent_procutil
import pytest
from plugin_resolve.git import resolve_git

from agent_worktrees import push_timeout
from agent_worktrees.git_errors import GitError
from agent_worktrees.git_ops import (
    WorktreeState,
    WorktreeStateInfo,
    git,
    is_cwd_inside,
    merge_squash,
    refine_state_with_session,
    resolve_to_anchor,
    worktree_suffix,
)
from agent_worktrees.github_credentials import GitAuthArgs


@dataclass
class _GitResult:
    returncode: int
    stdout: str
    stderr: str


class _GitCall(typing.TypedDict, total=False):
    args: tuple[str, ...]
    no_hooks: bool
    isolated_repository: bool
    auth_acquisition: bool
    timeout: float | None
    soft_timeout: float | None


class _ObservedTimeout(subprocess.TimeoutExpired):
    observation_started: bool = True


@pytest.fixture
def mocked_git_destination(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Supply repository metadata separately from these transport-only Git mocks."""
    from agent_worktrees import config, git_push_binding, git_push_transport, pr_publish
    def binding(refspec: str, *, cwd: str | Path, timeout: float | None) -> git_push_binding.Binding:
        source, separator, target = refspec.partition(":")
        target = target if separator else "refs/heads/" + source.removeprefix("refs/heads/")
        return git_push_binding.Binding("a" * 40 + ":" + target, "a" * 40, source)
    monkeypatch.setattr(git_push_binding, "_capture", binding)
    def metadata(*args: str, **kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
        if args == ("rev-parse", "--git-common-dir"):
            return subprocess.CompletedProcess(args, 0, str(tmp_path), "")
        assert args[:3] == ("config", "--null", "--get-regexp")
        return subprocess.CompletedProcess(args, 1, "", "")
    def snapshot(remote: str, *, cwd: str) -> tuple[subprocess.CompletedProcess[str], subprocess.CompletedProcess[str], pr_publish.PushTarget]:
        assert remote == "origin" and cwd == "."
        result = subprocess.CompletedProcess(["remote", "get-url"], 0, "https://example.com/owner/repo.git\n", "")
        return result, result, pr_publish.PushTarget(remote, "owner/repo", "example.com/owner/repo")
    monkeypatch.setattr(config, "install_dir", lambda: tmp_path / "runtime")
    monkeypatch.setattr(pr_publish, "git_ops", SimpleNamespace(git=metadata))
    monkeypatch.setattr(pr_publish, "_remote_snapshot", snapshot)
    class TransportGit:
        def git(self, *args: str, **kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
            if args == ("rev-parse", "--git-path", "hooks/pre-push"):
                return subprocess.CompletedProcess(args, 0, str(tmp_path / "absent-hook"), "")
            if args[:2] == ("rev-parse", "--verify"):
                return subprocess.CompletedProcess(args, 0, "a" * 40, "")
            assert "push" in args
            return go.git(*args, **kwargs)
        def __getattr__(self, name: str) -> typing.Any:
            if name == "_auth_config_args_for_url":
                return lambda url: go._auth_config_args("origin", cwd=".")
            return getattr(go, name)
    def refreshed(remote: str, destinations: tuple[str, ...], refspec: str, cwd: str | Path,
                  expected: str | None = None, *, published_oid: str) -> None:
        assert remote == "origin" and destinations == ("https://example.com/owner/repo.git",)
        assert published_oid == "a" * 40
    monkeypatch.setattr(git_push_transport, "git_ops", TransportGit())
    monkeypatch.setattr(git_push_transport, "_refresh_tracking", refreshed)


# ---------------------------------------------------------------------------
# git() wrapper
# ---------------------------------------------------------------------------

class TestGitWrapper:
    def test_soft_timeout_uses_the_owned_runner_and_retains_a_shorter_outer_budget(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import time
        from agent_procutil import owned_process
        from agent_worktrees import git_acquisition_budget, git_ops as go

        calls: list[dict[str, typing.Any]] = []

        def bounded(cmd: list[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
            calls.append(kwargs)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(go, "resolve_git", lambda **kwargs: str(Path("git.exe").absolute()))
        monkeypatch.setattr(owned_process, "run_owned", bounded)
        with git_acquisition_budget.acquisition_budget(time.monotonic() + 2):
            go.git("fetch", "origin", timeout=300, soft_timeout=30)
        assert len(calls) == 1
        assert 0 < calls[0]["timeout"] <= 2
        assert calls[0]["soft_timeout"] == 30
        assert calls[0]["errors"] == "replace"

    @pytest.mark.parametrize("selection", [
        "bin", "explicit",
        pytest.param("", marks=pytest.mark.skipif(os.name == "nt", reason="POSIX empty PATH entry")),
    ])
    def test_relative_path_preserves_platform_child_lookup_and_explicit_launcher(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, selection: str,
    ) -> None:
        caller, child = tmp_path / "caller", tmp_path / "child"
        name = "git.exe" if os.name == "nt" else "git"
        for root in (caller, child):
            folder = root / "bin" if selection else root
            folder.mkdir(parents=True)
            executable = folder / name
            executable.touch()
            executable.chmod(0o755)
        monkeypatch.chdir(caller)
        monkeypatch.delenv("AGENT_GIT_DISCOVERED_EXECUTABLE", raising=False)
        monkeypatch.delenv("AGENT_GIT_EXECUTABLE", raising=False)
        monkeypatch.setenv("PATH", "bin" if selection else "")
        if selection == "explicit":
            monkeypatch.setenv("AGENT_GIT_EXECUTABLE", str(Path("bin") / name))
        observed: list[list[str]] = []

        def run(cmd: list[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
            observed.append(cmd)
            assert kwargs["cwd"] == child
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        monkeypatch.setattr(subprocess, "run", run)
        assert git("status", cwd=child).stdout == "ok"
        root = caller if selection == "explicit" or os.name == "nt" else child
        expected = root / "bin" / name if selection else root / name
        assert observed == [[str(expected), "status"]]
        assert Path.cwd() == caller

    @pytest.mark.parametrize("error", [
        FileNotFoundError("missing executable"),
        NotADirectoryError("missing cwd"),
        subprocess.TimeoutExpired(["git"], 1),
    ])
    def test_launch_or_timeout_is_never_replayed(
        self, monkeypatch: pytest.MonkeyPatch, error: Exception,
    ) -> None:
        import agent_worktrees.git_ops as go
        calls = []

        def fail(*args: typing.Any, **kwargs: typing.Any) -> typing.NoReturn:
            calls.append(args)
            raise error

        monkeypatch.setattr(go, "resolve_git", lambda **kw: str(Path("git.exe").absolute()))
        monkeypatch.setattr(subprocess, "run", fail)
        with pytest.raises(type(error)):
            go.git("status")
        assert len(calls) == 1

    def test_successful_command(self, tmp_path: Path) -> None:
        """git() should capture stdout from a successful command."""
        # Use a real git command that works without a repo
        result = git("--version")
        assert result.returncode == 0
        assert "git version" in result.stdout

    def test_raises_git_error_on_failure(self, tmp_path: Path) -> None:
        """git() should raise GitError when check=True and command fails."""
        with pytest.raises(GitError) as exc_info:
            git("log", cwd=str(tmp_path))  # valid dir, not a git repo
        assert exc_info.value.returncode != 0

    def test_no_raise_when_check_false(self, tmp_path: Path) -> None:
        """git() with check=False should return result even on failure."""
        result = git("log", cwd=str(tmp_path), check=False)
        assert result.returncode != 0

    def test_binary_failure_decodes_stderr(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_run(cmd: list[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(cmd, 1, b"", b"bad\xff")

        monkeypatch.setattr(subprocess, "run", fake_run)
        with pytest.raises(GitError) as exc_info:
            git("hash-object", "--stdin", input_data=b"x")
        assert exc_info.value.stderr == "bad\ufffd"

    def test_git_error_attributes(self, tmp_path: Path) -> None:
        try:
            git("log", cwd=str(tmp_path))
        except GitError as e:
            assert e.returncode != 0
            assert isinstance(e.cmd, list)
            assert isinstance(e.stderr, str)


class TestPythonRuntimeEnvScrub:
    """#4552: a leaked PYTHONHOME/PYTHONPATH/PYTHONEXECUTABLE/VIRTUAL_ENV/
    UV_INTERNAL__PYTHONHOME/__PYVENV_LAUNCHER__ from this plugin's own
    runtime must never reach a spawned ``git`` child (or the
    ``repository_identity_env()`` probes), since that redirects any other
    interpreter the child in turn execs (e.g. a repo's pre-push hook) onto
    this plugin's version-mismatched stdlib/venv."""

    _LEAKED: typing.ClassVar[dict[str, str]] = {
        "PYTHONHOME": r"C:\fake\stale\home",
        "PYTHONPATH": r"C:\fake\stale\path",
        "PYTHONEXECUTABLE": r"C:\fake\stale\python.exe",
        "VIRTUAL_ENV": r"C:\fake\stale\venv",
        "UV_INTERNAL__PYTHONHOME": r"C:\fake\uv\internal",
        "__PYVENV_LAUNCHER__": r"C:\fake\stale\launcher.exe",
    }

    def test_git_scrubs_python_runtime_vars(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import agent_worktrees.git_ops as go
        for name, value in self._LEAKED.items():
            monkeypatch.setenv(name, value)
        captured: dict[str, dict[str, str]] = {}

        def fake_run(cmd: list[str], **kw: typing.Any) -> _GitResult:
            captured["env"] = kw["env"]
            return _GitResult(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        go.git("--version")
        for name in self._LEAKED:
            assert name not in captured["env"]

    def test_repository_identity_env_scrubs_python_runtime_vars(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import agent_worktrees.git_ops as go
        for name, value in self._LEAKED.items():
            monkeypatch.setenv(name, value)
        env = go.repository_identity_env()
        for name in self._LEAKED:
            assert name not in env

    @pytest.mark.parametrize("isolated", [False, True])
    def test_git_repository_selection_is_explicitly_isolated(
        self, monkeypatch: pytest.MonkeyPatch, isolated: bool,
    ) -> None:
        poisoned = {
            "GIT_DIR": "foreign",
            "GIT_WORK_TREE": "wrong",
            "GIT_INDEX_FILE": "foreign-index",
            "GIT_NAMESPACE": "wrong-namespace",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": "disabled",
        }
        for name, value in poisoned.items():
            monkeypatch.setenv(name, value)
        captured = {}

        def fake_run(cmd: list[str], **kw: typing.Any) -> _GitResult:
            captured.update(kw["env"])
            return _GitResult(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        go.git("--version", isolated_repository=isolated)
        for name, value in poisoned.items():
            assert captured.get(name) == (None if isolated else value)
        assert captured["GIT_TERMINAL_PROMPT"] == "0"


class TestNoHooks:
    """#3707: the plugin's mechanical git ops (squash re-commit / rebase)
    disable a repo's client-side guard hooks via ``-c core.hooksPath=`` so a
    branch-protection pre-commit/pre-rebase can't block or corrupt the flow.
    Server-side protection is unaffected (not a client hook). ``push()`` is
    NOT one of these ops (#3561): it must let a repo's real pre-push release
    guard run, so it never disables hooks -- see the ``TestPush`` class
    below."""

    def _capture(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
        import subprocess as _sp
        seen = {}

        def fake_run(cmd: list[str], **kw: typing.Any) -> subprocess.CompletedProcess[str]:
            seen["cmd"] = cmd
            return _sp.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(subprocess, "run", fake_run)
        return seen

    def test_no_hooks_prepends_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = self._capture(monkeypatch)
        go.git("commit", "-m", "x", no_hooks=True)
        assert seen["cmd"][:3] == [resolve_git(), "-c", f"core.hooksPath={go._NO_HOOKS_PATH}"]
        assert seen["cmd"][3:] == ["commit", "-m", "x"]

    def test_default_keeps_hooks_enabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = self._capture(monkeypatch)
        go.git("commit", "-m", "x")
        assert seen["cmd"] == [resolve_git(), "commit", "-m", "x"]
        assert "core.hooksPath" not in " ".join(seen["cmd"])

    def test_squash_recommit_bypasses_hooks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The squash re-commit must run with hooks disabled (the #3707 root
        # cause: a branch-guard pre-commit blocking the soft-reset re-commit).
        calls = []

        def fake_git(
            *args: str, cwd: str | Path | None = None, check: bool = True, capture: bool = True,
            timeout: float | None = None, no_hooks: bool = False,
        ) -> _GitResult:
            calls.append((args, no_hooks))
            # merge-base / rev-list --count 2 so we reach the commit path.
            if args[:1] == ("rev-list",):
                out = "2"
            elif args[:1] == ("merge-base",):
                out = "deadbeef"
            elif args[:1] == ("rev-parse",):
                out = "cafef00d"
            else:
                out = ""
            return _GitResult(returncode=0, stdout=out, stderr="")

        monkeypatch.setattr(go, "git", fake_git)
        ok, reason = go.squash_branch("origin/master", "squashed", cwd=".")
        assert ok and reason is None
        commit_calls = [c for c in calls if c[0][:1] == ("commit",)]
        assert commit_calls and all(nh for _, nh in commit_calls)

    def test_rebase_bypasses_hooks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: _GitCall = {}

        def fake_git(*args: str, no_hooks: bool = False, **kwargs: object) -> _GitResult:
            seen.update({"args": args, "no_hooks": no_hooks})
            return _GitResult(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(go, "git", fake_git)
        assert go.rebase("origin/master", cwd=".") is True
        assert seen["args"][:1] == ("rebase",)
        assert seen["no_hooks"] is True


@pytest.mark.usefixtures("mocked_git_destination")
class TestPush:
    """#3561: unlike ``TestNoHooks``'s squash/rebase plumbing, ``push()`` is
    the terminal action that actually publishes to remote -- a real pre-push
    release guard (e.g. ``check-changefile-presence.py``) must be allowed to
    run and block a non-compliant push."""

    def test_push_does_not_bypass_hooks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(go, "_auth_config_args", lambda remote, *, cwd: [])
        seen: _GitCall = {}

        def fake_git(
            *args: str, no_hooks: bool = False, isolated_repository: bool = False,
            **kwargs: object,
        ) -> _GitResult:
            seen.update({
                "args": args, "no_hooks": no_hooks,
                "isolated_repository": isolated_repository,
            })
            return _GitResult(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(go, "git", fake_git)
        assert bool(go.push("origin", "main", cwd=".")) is True
        assert "push" in seen["args"]
        assert seen["args"][seen["args"].index("push") + 1].startswith("agent-worktrees-pinned-")
        assert seen["no_hooks"] is False
        assert seen["isolated_repository"] is True

    def test_push_retry_also_does_not_bypass_hooks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The auth-fallback retry push (#900) must not bypass hooks either --
        it's still the same terminal publish action, just retried without the
        injected cross-account token."""
        monkeypatch.setattr(
            go, "_auth_config_args",
            lambda remote, *, cwd: GitAuthArgs(
                ["-c", "http.extraheader=AUTHORIZATION: basic x"], allow_ambient_retry=True,
            ),
        )
        monkeypatch.setattr(go, "_remote_url", lambda *args, **kwargs: None)
        no_hooks_seen: list[bool] = []

        def fake_git(
            *args: str, cwd: str | Path | None = None, check: bool = True, capture: bool = True,
            timeout: float | None = None, no_hooks: bool = False, kill_tree: bool = False,
            isolated_repository: bool = False,
        ) -> _GitResult:
            no_hooks_seen.append(no_hooks)
            injected = "http.extraheader=AUTHORIZATION: basic x" in args
            rc = 1 if injected else 0
            return _GitResult(returncode=rc, stdout="", stderr="")

        monkeypatch.setattr(go, "git", fake_git)
        assert bool(go.push("origin", "main", cwd=".")) is True
        assert no_hooks_seen == [False, False]  # neither the injected nor the fallback call


@pytest.mark.usefixtures("mocked_git_destination")
class TestPushTimeout:
    """A repo's pre-push hook re-invokes the full agent-worktrees binstub,
    which resolves its own runtime slot on every call and can stall for the
    same reasons a direct CLI invocation can (ThomasMichon/copilot-extensions
    #4547): a self-update racing the runtime-slot swap, or the mutex-gated
    self-provisioning path's own ~30-120s venv build. Left unbounded, that
    stall propagated into an indefinite ``push()`` hang with no diagnostic --
    exactly the failure mode that drove agents to bypass ``create-pr`` for a
    raw ``git push`` + ``gh pr create``, silently losing PR attribution."""

    def test_push_passes_default_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(go, "_auth_config_args", lambda remote, *, cwd: [])
        captured = {}

        def fake_git(
            *args: str, cwd: str | Path | None = None, check: bool = True, capture: bool = True,
            timeout: float | None = None, no_hooks: bool = False, kill_tree: bool = False,
            isolated_repository: bool = False,
        ) -> _GitResult:
            captured["timeout"] = timeout
            return _GitResult(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(go, "git", fake_git)
        assert bool(go.push("origin", "main", cwd=".")) is True
        assert captured["timeout"] == push_timeout.DEFAULT_PUSH_TIMEOUT

    def test_push_timeout_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(go, "_auth_config_args", lambda remote, *, cwd: [])
        captured = {}

        def fake_git(
            *args: str, cwd: str | Path | None = None, check: bool = True, capture: bool = True,
            timeout: float | None = None, no_hooks: bool = False, kill_tree: bool = False,
            isolated_repository: bool = False,
        ) -> _GitResult:
            captured["timeout"] = timeout
            return _GitResult(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(go, "git", fake_git)
        assert bool(go.push("origin", "main", cwd=".", timeout=5)) is True
        assert captured["timeout"] == 5

    def test_push_none_timeout_preserves_unbounded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(go, "_auth_config_args", lambda remote, *, cwd: [])
        captured = {}

        def fake_git(
            *args: str, cwd: str | Path | None = None, check: bool = True, capture: bool = True,
            timeout: float | None = None, no_hooks: bool = False, kill_tree: bool = False,
            isolated_repository: bool = False,
        ) -> _GitResult:
            captured["timeout"] = timeout
            return _GitResult(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(go, "git", fake_git)
        assert bool(go.push("origin", "main", cwd=".", timeout=None)) is True
        assert captured["timeout"] is None

    def test_push_kills_tree_on_stall(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """push() must ask git() to kill the WHOLE process tree on a stall
        (Copilot review finding on PR #4600), not just rely on the default
        (tree-preserving) behavior every other git() caller gets."""
        captured = {}

        def fake_git(
            *args: str, cwd: str | Path | None = None, check: bool = True, capture: bool = True,
            timeout: float | None = None, no_hooks: bool = False, kill_tree: bool = False,
            isolated_repository: bool = False,
        ) -> _GitResult:
            captured["kill_tree"] = kill_tree
            return _GitResult(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(go, "_auth_config_args", lambda remote, *, cwd: [])
        monkeypatch.setattr(go, "git", fake_git)
        assert bool(go.push("origin", "main", cwd=".")) is True
        assert captured["kill_tree"] is True

    def test_push_stall_becomes_result_not_hang(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A stall past the bound surfaces as a failed (falsy) PushResult the
        existing create-pr/push-changes error-reporting path already knows
        how to render -- never an unbounded hang."""
        import subprocess
        monkeypatch.setattr(go, "_auth_config_args", lambda remote, *, cwd: [])

        def fake_git(
            *args: str, cwd: str | Path | None = None, check: bool = True, capture: bool = True,
            timeout: float | None = None, no_hooks: bool = False, kill_tree: bool = False,
            isolated_repository: bool = False,
        ) -> typing.NoReturn:
            assert timeout is not None
            raise subprocess.TimeoutExpired(
                cmd=["git", *args], timeout=timeout,
                output="", stderr="[agent-worktrees] runtime not provisioned...",
            )

        monkeypatch.setattr(go, "git", fake_git)
        result = go.push("origin", "main", cwd=".")
        assert bool(result) is False
        assert "timed out after 180s" in result.stderr
        assert "#4547" in result.stderr
        # Partial hook output captured before the timeout is forwarded, not
        # discarded -- the whole point of surfacing "what it was doing".
        assert "runtime not provisioned" in result.stderr
        assert "silently skip PR attribution" in result.stderr

    def test_push_stall_forwards_stdout_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Copilot review finding on PR #4600: a hook's STDOUT (not just
        stderr) must also be forwarded -- git() captures both streams, so
        discarding stdout would silently drop diagnostic content some hook
        invocations write there instead of stderr."""
        import subprocess
        monkeypatch.setattr(go, "_auth_config_args", lambda remote, *, cwd: [])

        def fake_git(
            *args: str, cwd: str | Path | None = None, check: bool = True, capture: bool = True,
            timeout: float | None = None, no_hooks: bool = False, kill_tree: bool = False,
            isolated_repository: bool = False,
        ) -> typing.NoReturn:
            assert timeout is not None
            raise subprocess.TimeoutExpired(
                cmd=["git", *args], timeout=timeout,
                output="stdout: provisioning uv venv...",
                stderr="stderr: runtime not provisioned",
            )

        monkeypatch.setattr(go, "git", fake_git)
        result = go.push("origin", "main", cwd=".")
        assert bool(result) is False
        assert "stdout: provisioning uv venv..." in result.stderr
        assert "stderr: runtime not provisioned" in result.stderr

    def test_push_retry_stall_also_becomes_result_not_hang(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The auth-fallback retry (#900) must be bounded too -- it is still
        the same terminal publish action, just retried without the injected
        cross-account token."""
        import subprocess
        monkeypatch.setattr(
            go, "_auth_config_args",
            lambda remote, *, cwd: GitAuthArgs(
                ["-c", "http.extraheader=AUTHORIZATION: basic x"], allow_ambient_retry=True,
            ),
        )
        monkeypatch.setattr(go, "_remote_url", lambda *args, **kwargs: None)

        def fake_git(
            *args: str, cwd: str | Path | None = None, check: bool = True, capture: bool = True,
            timeout: float | None = None, no_hooks: bool = False, kill_tree: bool = False,
            isolated_repository: bool = False,
        ) -> _GitResult:
            injected = "http.extraheader=AUTHORIZATION: basic x" in args
            if injected:
                return _GitResult(returncode=1, stdout="", stderr="403")
            assert timeout is not None
            raise subprocess.TimeoutExpired(cmd=["git", *args], timeout=timeout)

        monkeypatch.setattr(go, "git", fake_git)
        result = go.push("origin", "main", cwd=".")
        assert bool(result) is False
        assert "timed out after 180s" in result.stderr


@pytest.mark.parametrize("cherry_behavior,upstream_matches,expected_state", [
    ("landed", False, WorktreeState.COMPLETED),
    ("timeout", True, WorktreeState.COMPLETED),
    ("timeout", False, WorktreeState.WIP),
])
def test_classify_bounds_git_cherry_when_far_behind_and_preserves_landed_or_tree_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    cherry_behavior: str, upstream_matches: bool, expected_state: WorktreeState,
) -> None:
    from agent_worktrees import git_ops as go

    (tmp_path / ".git").mkdir()
    calls: list[tuple[str, float | None]] = []
    base = "1" * 40
    blob = "2" * 40
    other = "3" * 40

    def fake_git(*args: str, **kwargs: typing.Any) -> _GitResult:
        cmd = args[1] if args and args[0] == "--no-pager" else (args[0] if args else "")
        calls.append((cmd, kwargs.get("timeout")))
        if cmd == "rev-parse":
            return _GitResult(0, "worktree/stale\n", "")
        if cmd == "status":
            return _GitResult(0, "", "")
        if cmd == "rev-list":
            return _GitResult(0, f"2\t{go._CHERRY_MAX_BEHIND + 50}\n", "")
        if cmd == "merge-base":
            return _GitResult(0, f"{base}\n", "")
        if cmd == "log":
            return _GitResult(0, "Old feature\n", "")
        if cmd == "cherry":
            if cherry_behavior == "timeout":
                raise subprocess.TimeoutExpired(cmd=["git", *args], timeout=go._FAR_BEHIND_CHERRY_TIMEOUT)
            return _GitResult(0, f"- {blob}\n", "")
        if cmd == "diff":
            return _GitResult(0, f":100644 100644 {base} {blob} M\0a.txt\0", "")
        if cmd == "ls-tree":
            target = blob if upstream_matches else other
            return _GitResult(0, f"100644 blob {target}\ta.txt\0", "")
        raise AssertionError(f"unexpected git call: {args}")

    monkeypatch.setattr(go, "git", fake_git)
    monkeypatch.setattr(go, "_windows_observation", lambda: False)
    info = go.classify_worktree(
        str(tmp_path), "worktree/stale", fetch=False, remote="origin", default_branch="dev",
    )
    assert info.state == expected_state
    cherry_calls = [timeout for cmd, timeout in calls if cmd == "cherry"]
    assert cherry_calls == [go._FAR_BEHIND_CHERRY_TIMEOUT]
    if cherry_behavior == "timeout":
        assert any(cmd == "diff" for cmd, _ in calls) and any(cmd == "ls-tree" for cmd, _ in calls)


def test_windows_far_behind_cherry_keeps_cleanup_deadline_and_caps_command_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time as _time
    from agent_worktrees import git_ops as go

    (tmp_path / ".git").mkdir()
    observed_cherry: list[tuple[float | None, float | None]] = []
    base = "1" * 40
    blob = "2" * 40
    deadline = _time.monotonic() + 12.0

    def fake_git(*args: str, **kwargs: typing.Any) -> _GitResult:
        cmd = args[1] if args and args[0] == "--no-pager" else (args[0] if args else "")
        if cmd == "rev-parse":
            return _GitResult(0, "worktree/stale\n", "")
        if cmd == "status":
            return _GitResult(0, "", "")
        if cmd == "rev-list":
            return _GitResult(0, f"1\t{go._CHERRY_MAX_BEHIND + 100}\n", "")
        if cmd == "merge-base":
            return _GitResult(0, f"{base}\n", "")
        if cmd == "log":
            return _GitResult(0, "Landed patch\n", "")
        if cmd == "cherry":
            observed_cherry.append((kwargs.get("timeout"), kwargs.get("observation_deadline")))
            return _GitResult(0, f"- {blob}\n", "")
        raise AssertionError(f"unexpected git call: {args}")

    monkeypatch.setattr(go, "git", fake_git)
    monkeypatch.setattr(go, "_windows_observation", lambda: True)
    info = go.classify_worktree(
        str(tmp_path), "worktree/stale", fetch=False, remote="origin",
        default_branch="dev", observation_deadline=deadline,
    )
    assert info.state == WorktreeState.COMPLETED
    assert len(observed_cherry) == 1
    assert observed_cherry[0][0] == go._FAR_BEHIND_CHERRY_TIMEOUT
    assert observed_cherry[0][1] == deadline


def test_timed_out_far_behind_cherry_is_not_memoized_so_next_call_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import git_classification_memo, git_ops as go

    (tmp_path / ".git").mkdir()
    base, blob, other = "1" * 40, "2" * 40, "3" * 40
    cherry_attempts = 0
    memo_key = ("fixture-key", str(tmp_path))

    def fake_git(*args: str, **kwargs: typing.Any) -> _GitResult:
        nonlocal cherry_attempts
        cmd = args[1] if args and args[0] == "--no-pager" else (args[0] if args else "")
        if cmd == "rev-parse":
            return _GitResult(0, "worktree/stale\n", "")
        if cmd == "status":
            return _GitResult(0, "", "")
        if cmd == "rev-list":
            return _GitResult(0, f"1\t{go._CHERRY_MAX_BEHIND + 50}\n", "")
        if cmd == "merge-base":
            return _GitResult(0, f"{base}\n", "")
        if cmd == "log":
            return _GitResult(0, "Landed patch\n", "")
        if cmd == "cherry":
            cherry_attempts += 1
            if cherry_attempts == 1:
                raise subprocess.TimeoutExpired(cmd=["git", *args], timeout=go._FAR_BEHIND_CHERRY_TIMEOUT)
            return _GitResult(0, f"- {blob}\n", "")
        if cmd == "diff":
            return _GitResult(0, f":100644 100644 {base} {blob} M\0a.txt\0", "")
        if cmd == "ls-tree":
            return _GitResult(0, f"100644 blob {other}\ta.txt\0", "")
        raise AssertionError(f"unexpected git call: {args}")

    git_classification_memo.clear()
    monkeypatch.setattr(git_classification_memo, "key", lambda *a, **k: memo_key)
    monkeypatch.setattr(go, "git", fake_git)
    monkeypatch.setattr(go, "_windows_observation", lambda: False)
    try:
        first = go.classify_worktree(
            str(tmp_path), "worktree/stale", fetch=False, remote="origin", default_branch="dev",
        )
        second = go.classify_worktree(
            str(tmp_path), "worktree/stale", fetch=False, remote="origin", default_branch="dev",
        )
        assert first.state == WorktreeState.WIP
        assert second.state == WorktreeState.COMPLETED
        assert cherry_attempts == 2
    finally:
        git_classification_memo.clear()


class TestPushTimeoutTreeKill:
    """Real-subprocess regression test (Copilot review finding on PR #4600):
    prove push_timeout.run_bounded() kills a stalled command's ENTIRE process
    tree, not just its direct child -- a monkeypatched ``git`` cannot exercise
    this since the whole point is real OS-level process/descendant lifetime.
    """

    def test_run_bounded_kills_grandchild_on_timeout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import os
        import subprocess
        import sys
        import time

        from agent_worktrees import push_timeout
        from agent_worktrees.locks import pid_alive, process_start_time

        # This test's whole point is the REAL, non-contained pgid-based
        # descendant sweep in push_timeout._kill_tree (see its own
        # docstring): that sweep is deliberately skipped whenever
        # contained_test_mode() is true, so that a test harness invoking a
        # stalled command doesn't killpg its own worker. The repository's
        # own full-suite test runner (tools/run-plugin-tests.py, via
        # tools/plugin_test_containment.py) sets
        # COPILOT_EXTENSIONS_TEST_CONTAINED=1 ambiently for the ENTIRE
        # test process to protect itself from exactly that -- which leaks
        # into this test's own call to run_bounded() and silently disables
        # the very sweep being asserted (confirmed live: the fast/PR-time
        # lane runs a bare test invocation with no such wrapper, so this
        # passed there, while every full-suite run -- including every real
        # validate-and-promote promotion attempt -- inherits the
        # containment flag and fails this assertion deterministically).
        #
        # Clearing it here is required to exercise the real sweep, but it
        # also moves the spawned tree outside plugin_test_containment.py's
        # own protection: if push_timeout._kill_tree ever regresses --
        # exactly the failure this test exists to catch -- the escaped
        # grandchild would otherwise survive its full 60s sleep unreaped
        # and excluded from the suite's own resource accounting. The
        # `finally` block below is an independent safety net -- it force-
        # kills the recorded grandchild PID directly regardless of whether
        # the assertion above it passed or failed, so this test can never
        # itself leak a live process even on its own negative path.
        monkeypatch.delenv("COPILOT_EXTENSIONS_TEST_CONTAINED", raising=False)

        ready = tmp_path / "ready"
        pidfile = tmp_path / "grandchild.pid"
        # A real script file (not an inline -c string) avoids Windows
        # quoting/escaping fragility. Outer process spawns a grandchild that
        # outlives it, then hangs -- simulating a pre-push hook (outer)
        # whose own provisioning descendant (grandchild) must not survive
        # the tree-kill either.
        grandchild_script = tmp_path / "grandchild.py"
        grandchild_script.write_text(
            f"import time\n"
            f"open({str(pidfile)!r}, 'w').write('x')\n"
            f"time.sleep(60)\n"
        )
        outer_script = tmp_path / "outer.py"
        outer_script.write_text(
            f"import subprocess, sys, time\n"
            f"p = subprocess.Popen([sys.executable, '-I', '-S', '-B', {str(grandchild_script)!r}])\n"
            f"open({str(ready)!r}, 'w').write(str(p.pid))\n"
            f"time.sleep(60)\n"
        )
        python = getattr(sys, "_base_executable", None) or sys.executable
        cmd = [python, "-I", "-S", "-B", str(outer_script)]

        original_spawn = agent_procutil.spawn_sync_in_kill_on_close_job

        def ready_spawn(
            *args: typing.Any, **kwargs: typing.Any,
        ) -> tuple[subprocess.Popen[typing.Any], agent_procutil.JobHandle | None]:
            proc, job = original_spawn(*args, **kwargs)
            try:
                # Qualify the fixture before the one-second timeout/cleanup assertion.
                deadline = time.monotonic() + 10
                while not (ready.exists() and pidfile.exists()) and proc.poll() is None:
                    if time.monotonic() >= deadline:
                        raise AssertionError("native grandchild fixture did not become ready")
                    time.sleep(0.05)
                assert ready.exists() and pidfile.exists(), "native fixture exited before readiness"
                return proc, job
            except BaseException:
                if job is not None:
                    job.close()
                else:
                    push_timeout._kill_tree(proc)
                proc.wait(timeout=5)
                raise

        monkeypatch.setattr(agent_procutil, "spawn_sync_in_kill_on_close_job", ready_spawn)
        grandchild_pid: int | None = None
        grandchild_start_time: str | None = None
        try:
            with pytest.raises(subprocess.TimeoutExpired):
                push_timeout.run_bounded(
                    cmd, cwd=str(tmp_path), env=dict(os.environ), timeout=1.0,
                )

            deadline = time.monotonic() + 10
            while not (ready.exists() and pidfile.exists()) and time.monotonic() < deadline:
                time.sleep(0.1)
            assert ready.exists() and pidfile.exists(), (
                "grandchild never started -- test setup issue, not a real assertion"
            )
            grandchild_pid = int(ready.read_text().strip())
            # Captured immediately after reading the PID, before any risk
            # of it exiting and being reused -- the finally block below
            # revalidates against this token before ever signaling the PID.
            grandchild_start_time = process_start_time(grandchild_pid)

            deadline = time.monotonic() + 10
            alive = pid_alive(grandchild_pid)
            while alive and time.monotonic() < deadline:
                time.sleep(0.2)
                alive = pid_alive(grandchild_pid)
            assert not alive, "grandchild process survived run_bounded's tree-kill"
        finally:
            # Independent safety net (see comment above): force-kill the
            # grandchild directly by PID if it's still alive, regardless of
            # the outcome above -- this test must never itself leak a live
            # process back to the (now-uncontained) suite. Revalidate the
            # start-time identity token first (agent_worktrees.locks'
            # PID-reuse-proof mechanism, already used elsewhere in this
            # module for exactly this class of race): a PID can be reaped
            # and reused by an unrelated process during the poll window
            # above, and signaling a bare PID without this check could kill
            # that unrelated process instead of our own grandchild.
            if (
                grandchild_pid is not None
                and grandchild_start_time is not None
                and pid_alive(grandchild_pid)
                and process_start_time(grandchild_pid) == grandchild_start_time
            ):
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/F", "/PID", str(grandchild_pid)],
                        capture_output=True, check=False,
                    )
                else:
                    import signal
                    try:
                        os.kill(grandchild_pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass

    def test_kill_tree_kills_root_via_handle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Copilot review finding on PR #4600: the root process must be
        terminated via its own Popen handle (``proc.kill()``), never a bare
        PID string alone -- a handle can't be confused by PID reuse, since
        the OS keeps that exact PID reserved as long as any handle to it
        stays open."""
        from agent_worktrees import push_timeout

        calls: list[str] = []
        fake_proc = Mock(
            spec=subprocess.Popen, pid=999999,
            poll=Mock(return_value=None), kill=Mock(side_effect=lambda: calls.append("kill")),
        )
        monkeypatch.setattr(agent_procutil, "contained_test_mode", lambda: True)
        push_timeout._kill_tree(fake_proc)
        assert calls == ["kill"], "root must be killed via its own Popen handle"

    def test_kill_tree_refuses_pid_sweep_for_already_exited_process(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Copilot review finding on PR #4600 ("add a direct regression
        proving a stale or mismatched identity is refused"): once
        ``proc.poll()`` shows the process has ALREADY exited on its own,
        its PID may already have been reused by an unrelated process --
        the PID-based sweep must be skipped entirely rather than risk
        acting on a now-unverifiable identity, even outside test
        containment. The handle-bound ``proc.kill()`` is still safe and
        still runs regardless (killing an already-exited process is a
        harmless no-op)."""
        from agent_worktrees import push_timeout

        monkeypatch.setattr(agent_procutil, "contained_test_mode", lambda: False)
        sweep_called = []
        monkeypatch.setattr(
            subprocess, "run",
            lambda *a, **k: sweep_called.append(True),
        )
        fake_proc = Mock(spec=subprocess.Popen, pid=999999, poll=Mock(return_value=0))
        push_timeout._kill_tree(fake_proc)
        assert sweep_called == [], "a PID whose process already exited must not be swept"

    def test_kill_tree_sweeps_pid_tree_for_still_running_process(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The complement of the above: a CONFIRMED-still-running process
        (``poll() is None``) is safe to sweep by PID, since our own open
        handle guarantees that exact PID hasn't been reused."""
        from agent_worktrees import push_timeout

        monkeypatch.setattr(agent_procutil, "contained_test_mode", lambda: False)
        monkeypatch.setattr(platform, "system", lambda: "Windows")
        sweep_called = []
        monkeypatch.setattr(
            subprocess, "run",
            lambda *a, **k: sweep_called.append(a),
        )
        fake_proc = Mock(spec=subprocess.Popen, pid=999999, poll=Mock(return_value=None))
        push_timeout._kill_tree(fake_proc)
        assert sweep_called, "a confirmed-still-running process should be swept by PID"
        assert "999999" in sweep_called[0][0]

    def test_kill_tree_skips_group_sweep_under_test_containment(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Copilot review finding on PR #4600: under
        COPILOT_EXTENSIONS_TEST_CONTAINED=1, detached_kwargs() deliberately
        leaves a POSIX child in the CALLER's own process group -- a killpg
        sweep there would kill the test harness's own worker, not just the
        stalled command's tree. The PID-based sweep must be skipped
        entirely in that mode (root-only kill via the handle is still
        performed)."""
        from agent_worktrees import push_timeout

        monkeypatch.setattr(agent_procutil, "contained_test_mode", lambda: True)
        sweep_called = []
        monkeypatch.setattr(
            subprocess, "run",
            lambda *a, **k: sweep_called.append(True),
        )
        fake_proc = Mock(spec=subprocess.Popen, pid=999999, poll=Mock(return_value=None))
        push_timeout._kill_tree(fake_proc)
        assert sweep_called == [], "PID-based sweep must not run under test containment"


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

class TestPathHelpers:
    @pytest.mark.parametrize("bare", [False, True])
    def test_anchor_discovery_uses_selected_git_under_stale_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bare: bool,
    ) -> None:
        selected = resolve_git()
        repository, linked = tmp_path / "source", tmp_path / "linked"
        git("init", "--initial-branch=main", str(repository))
        git("-C", str(repository), "-c", "user.name=Fixture",
            "-c", "user.email=fixture@example.invalid",
            "commit", "--allow-empty", "-m", "fixture")
        anchor = tmp_path / "bare.git" if bare else repository
        if bare:
            git("clone", "--bare", str(repository), str(anchor))
        prefix = ("--git-dir", str(anchor)) if bare else ("-C", str(anchor))
        git(*prefix, "worktree", "add", "--detach", str(linked))
        monkeypatch.setenv("PATH", str(tmp_path / "missing-path"))
        monkeypatch.setenv("AGENT_GIT_EXECUTABLE", selected)
        assert resolve_to_anchor(linked) == anchor

    def test_is_cwd_inside_same_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        assert is_cwd_inside(str(tmp_path)) is True

    def test_is_cwd_inside_subdir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        subdir = tmp_path / "sub"
        subdir.mkdir()
        monkeypatch.chdir(subdir)
        assert is_cwd_inside(str(tmp_path)) is True

    def test_is_cwd_outside(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        other = tmp_path / "other"
        other.mkdir()
        monkeypatch.chdir(other)
        assert is_cwd_inside(str(tmp_path / "elsewhere")) is False

    def test_resolve_to_anchor_with_git_dir(self, tmp_path: Path) -> None:
        """If .git is a directory, return path unchanged."""
        (tmp_path / ".git").mkdir()
        assert resolve_to_anchor(tmp_path) == tmp_path

    def test_resolve_to_anchor_no_git(self, tmp_path: Path) -> None:
        """If no .git at all, return path unchanged (fallback)."""
        assert resolve_to_anchor(tmp_path) == tmp_path


# ---------------------------------------------------------------------------
# Cross-account authentication (#29)
# ---------------------------------------------------------------------------

from agent_worktrees import git_ops as go  # noqa: E402


@pytest.mark.usefixtures("mocked_git_destination")
class TestCrossAccountAuth:
    @pytest.mark.parametrize("url,owner", [
        ("https://github.com/ThomasMichon/copilot-extensions.git", "ThomasMichon"),
        ("https://github.com/octo-org/repo", "octo-org"),
        ("git@github.com:ThomasMichon/copilot-extensions.git", "ThomasMichon"),
        ("ssh://git@github.com/owner/repo.git", "owner"),
        ("https://gitlab.com/owner/repo.git", None),
        ("/local/path/repo", None),
    ])
    def test_parse_github_owner(self, url: str, owner: str | None) -> None:
        assert go._parse_github_owner(url) == owner

    @pytest.mark.parametrize("url,slug", [
        ("https://host/gitea/example-user/test-chamber.git", "example-user/test-chamber"),
        ("https://github.com/owner/copilot-extensions.git", "owner/copilot-extensions"),
        ("git@github.com:owner/repo.git", "owner/repo"),
        ("ssh://git@host/owner/repo", "owner/repo"),
        ("https://host/deep/path/org/proj.git/", "org/proj"),
        # Azure DevOps https remotes: {project}/_git/{repo} -> project/repo.
        ("https://your-org.visualstudio.com/Developer/_git/example-marketplace",
         "Developer/example-marketplace"),
        ("https://dev.azure.com/your-org/Developer/_git/example-marketplace",
         "Developer/example-marketplace"),
        # Azure DevOps ssh (v3/{org}/{project}/{repo}) has no _git segment.
        ("git@ssh.dev.azure.com:v3/your-org/Developer/example-marketplace",
         "Developer/example-marketplace"),
    ])
    def test_remote_slug(self, monkeypatch: pytest.MonkeyPatch, url: str, slug: str) -> None:
        monkeypatch.setattr(go, "_remote_url", lambda remote, *, cwd: url)
        assert go.remote_slug("origin", cwd=".") == slug

    def test_remote_slug_none_when_no_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(go, "_remote_url", lambda remote, *, cwd: None)
        assert go.remote_slug("origin", cwd=".") is None

    def test_auth_args_empty_when_no_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(go, "_remote_url", lambda remote, *, cwd: "https://github.com/Owner/r.git")
        monkeypatch.setattr(go, "_active_gh_account", lambda: "DifferentUser")
        monkeypatch.setattr(go, "_gh_token_for_owner", lambda owner: None)
        assert go._auth_config_args("origin", cwd=".") == []

    def test_auth_args_empty_for_non_github(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(go, "_remote_url", lambda remote, *, cwd: "https://gitlab.com/o/r.git")
        assert go._auth_config_args("origin", cwd=".") == []

    def test_auth_args_injects_header_with_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import base64
        monkeypatch.setattr(go, "_remote_url", lambda remote, *, cwd: "https://github.com/Owner/r.git")
        # Owner differs from the active account -> cross-account: inject.
        monkeypatch.setattr(go, "_active_gh_account", lambda: "DifferentUser")
        monkeypatch.setattr(go, "gh_token_for_target", lambda selection: "ghp_secret")
        args = go._auth_config_args("origin", cwd=".")
        assert args[0] == "-c"
        expected = base64.b64encode(b"x-access-token:ghp_secret").decode()
        assert args[1] == f"http.extraheader=AUTHORIZATION: basic {expected}"

    def test_auth_args_for_url_injects_before_any_checkout_exists(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The URL-based variant backs the initial 'git clone' itself, which
        runs before any repo/remote exists for _auth_config_args's
        cwd-based remote-name lookup to resolve."""
        import base64
        monkeypatch.setattr(go, "_active_gh_account", lambda: "DifferentUser")
        monkeypatch.setattr(go, "gh_token_for_target", lambda selection: "ghp_secret")
        args = go._auth_config_args_for_url("https://github.com/Owner/r.git")
        expected = base64.b64encode(b"x-access-token:ghp_secret").decode()
        assert args == ["-c", f"http.extraheader=AUTHORIZATION: basic {expected}"]

    def test_auth_args_for_url_empty_for_non_github(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert go._auth_config_args_for_url("https://gitlab.com/o/r.git") == []

    def test_auth_args_for_url_empty_for_plain_http(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The injected header would otherwise carry the bearer token over
        an unencrypted connection for a plain http:// GitHub remote."""
        monkeypatch.setattr(go, "_active_gh_account", lambda: "DifferentUser")
        monkeypatch.setattr(go, "_gh_token_for_owner", lambda owner: "ghp_secret")
        assert go._auth_config_args_for_url("http://github.com/Owner/r.git") == []

    def test_auth_args_empty_for_plain_http_via_remote_name(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Same guarantee through the remote-name entry point used by the
        existing fetch/push paths, not only the URL-based clone path."""
        monkeypatch.setattr(go, "_remote_url", lambda remote, *, cwd: "http://github.com/Owner/r.git")
        monkeypatch.setattr(go, "_active_gh_account", lambda: "DifferentUser")
        monkeypatch.setattr(go, "_gh_token_for_owner", lambda owner: "ghp_secret")
        assert go._auth_config_args("origin", cwd=".") == []

    def test_auth_args_empty_when_owner_is_active_account(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#900: when the repo owner *is* the active gh account, skip injection
        so the working credential helper isn't overridden by a possibly
        push-scopeless OAuth token. Case-insensitive."""
        monkeypatch.setattr(go, "_remote_url", lambda remote, *, cwd: "https://github.com/Owner/r.git")
        monkeypatch.setattr(go, "_active_gh_account", lambda: "owner")  # case differs
        # Token would be available, but the gate must short-circuit before it.
        monkeypatch.setattr(go, "_gh_token_for_owner",
                            lambda owner: pytest.fail("should not be called"))
        assert go._auth_config_args("origin", cwd=".") == []

    def test_auth_args_honors_account_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An explicit repos.yaml account: overrides the derived remote owner,
        so the injected credential authenticates as the account (not the org)."""
        import base64

        from agent_worktrees import repos as repos_mod
        monkeypatch.setattr(go, "_remote_url", lambda remote, *, cwd: "https://github.com/example-org/r.git")
        # Registry maps this owner's repo to a different account login.
        registry = repos_mod.ReposRegistry(account_map={"example-org": "host-acct"})
        monkeypatch.setattr(repos_mod, "read_registry", lambda **kwargs: registry)
        monkeypatch.setattr(go, "_active_gh_account", lambda: "example-org")
        seen: list[str] = []

        def _tok(account: str) -> str:
            seen.append(account)
            return "acct_secret"

        monkeypatch.setattr(go, "_gh_token_for_owner", _tok)
        args = go._auth_config_args("origin", cwd=".")
        # Effective account (host-acct) != active (example-org) -> inject it.
        assert seen == ["host-acct"]
        expected = base64.b64encode(b"x-access-token:acct_secret").decode()
        assert args == ["-c", f"http.extraheader=AUTHORIZATION: basic {expected}"]

    def test_active_gh_account_parses_active_marker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        out = (
            "github.com\n"
            "  \u2713 Logged in to github.com account WorkAcct (keyring)\n"
            "  - Active account: false\n"
            "  \u2713 Logged in to github.com account PersonalAcct (keyring)\n"
            "  - Active account: true\n"
        )
        go._active_gh_account.cache_clear()
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
        monkeypatch.setattr(
            subprocess, "run",
            lambda *a, **k: _GitResult(returncode=0, stdout=out, stderr=""),
        )
        assert go._active_gh_account() == "PersonalAcct"
        go._active_gh_account.cache_clear()

    def test_active_gh_account_single_account_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        out = "github.com\n  \u2713 Logged in to github.com account Solo (keyring)\n"
        go._active_gh_account.cache_clear()
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
        monkeypatch.setattr(
            subprocess, "run",
            lambda *a, **k: _GitResult(returncode=0, stdout=out, stderr=""),
        )
        assert go._active_gh_account() == "Solo"
        go._active_gh_account.cache_clear()

    def test_list_gh_accounts_parses_all(self, monkeypatch: pytest.MonkeyPatch) -> None:
        out = (
            "github.com\n"
            "  \u2713 Logged in to github.com account ThomasMichon (keyring)\n"
            "  - Active account: true\n"
            "  - Token scopes: 'repo'\n"
            "  \u2713 Logged in to github.com account example-operator (keyring)\n"
            "  - Active account: false\n"
        )
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
        monkeypatch.setattr(
            subprocess, "run",
            lambda *a, **k: _GitResult(returncode=0, stdout=out, stderr=""),
        )
        # EMU logins with underscores must survive.
        assert go.list_gh_accounts() == ["ThomasMichon", "example-operator"]

    def test_list_gh_accounts_empty_without_gh(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(shutil, "which", lambda _: None)
        assert go.list_gh_accounts() == []


    def test_push_falls_back_to_plain_when_injected_auth_403s(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#900: a token-injected push that fails must retry once *without* the
        override so the default credential helper can authenticate."""
        monkeypatch.setattr(
            go, "_auth_config_args",
            lambda remote, *, cwd: GitAuthArgs(
                ["-c", "http.extraheader=AUTHORIZATION: basic x"], allow_ambient_retry=True,
            ),
        )
        monkeypatch.setattr(go, "_remote_url", lambda *args, **kwargs: None)
        calls: list[bool] = []

        def fake_git(*args: str, **kwargs: typing.Any) -> _GitResult:
            injected = "http.extraheader=AUTHORIZATION: basic x" in args
            calls.append(injected)
            # Injected push 403s; plain push (no override) succeeds.
            rc = 1 if injected else 0
            return _GitResult(returncode=rc, stdout="", stderr="")

        monkeypatch.setattr(go, "git", fake_git)
        assert bool(go.push("origin", "master", cwd=".")) is True
        assert calls == [True, False]  # injected first, then plain fallback

    def test_push_no_fallback_when_no_injected_auth(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When no override was injected, a failed push must NOT silently
        retry -- it simply returns a falsy PushResult carrying the stderr."""
        monkeypatch.setattr(go, "_auth_config_args", lambda remote, *, cwd: [])
        calls: list[int] = []

        def fake_git(*args: str, **kwargs: typing.Any) -> _GitResult:
            calls.append(1)
            return _GitResult(
                returncode=1, stdout="",
                stderr="remote: version-consistency violations\n"
                       "error: failed to push some refs")

        monkeypatch.setattr(go, "git", fake_git)
        res = go.push("origin", "master", cwd=".")
        assert bool(res) is False
        assert len(calls) == 1  # no fallback attempt
        # #993: the real git stderr is surfaced, and a hook decline is NOT a
        # fast-forward race, so it must not be retried by the caller.
        assert "version-consistency" in res.stderr
        assert res.retryable is False

    def test_push_nonff_failure_is_retryable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """#993: a non-fast-forward rejection IS a race the caller should
        fetch+rebase+retry -- classified retryable from git's stderr."""
        monkeypatch.setattr(go, "_auth_config_args", lambda remote, *, cwd: [])
        monkeypatch.setattr(go, "git", lambda *a, **k: _GitResult(
            returncode=1, stdout="",
            stderr=" ! [rejected]        master -> master (fetch first)\n"
                   "error: failed to push some refs"))
        res = go.push("origin", "master", cwd=".")
        assert bool(res) is False
        assert res.retryable is True

    def test_push_stale_info_failure_is_retryable(self) -> None:
        res = go.PushResult(
            ok=False,
            stderr=" ! [rejected]        pr/head -> pr/head (stale info)\n"
                   "error: failed to push some refs",
        )
        assert res.retryable is True

    def test_push_with_lease_expect_refuses_when_not_ancestor(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#5298 follow-up: an expected-old-object lease only checks the
        REMOTE still equals the expected SHA -- it says nothing about the
        LOCAL side being pushed. A locally rebased/reset branch could
        otherwise still satisfy the lease while silently dropping the
        commits it claims to carry forward incrementally; refuse instead."""
        monkeypatch.setattr(go, "is_commit_ancestor", lambda *a, **k: False)
        git_calls = []
        def fake_git(*args: str, **kwargs: typing.Any) -> _GitResult:
            git_calls.append(args)
            return _GitResult(returncode=1, stdout="", stderr="")

        monkeypatch.setattr(go, "git", fake_git)
        res = go.push(
            "origin", "pr/head", cwd=".", force_with_lease_expect="deadbeef",
        )
        assert bool(res) is False
        assert "deadbeef" in res.stderr
        assert "ancestor" in res.stderr
        assert git_calls == []  # refused before ever attempting the push

    def test_push_with_lease_expect_proceeds_when_ancestor(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(go, "is_commit_ancestor", lambda *a, **k: True)
        monkeypatch.setattr(go, "_auth_config_args", lambda remote, *, cwd: [])
        git_calls = []

        def fake_git(*args: str, **kwargs: typing.Any) -> _GitResult:
            git_calls.append(args)
            return _GitResult(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(go, "git", fake_git)
        res = go.push("origin", "pr/head", cwd=".", force_with_lease_expect="deadbeef")
        assert bool(res) is True
        assert any("--force-with-lease=refs/heads/pr/head:deadbeef" in a for a in git_calls[0])

    def test_push_with_lease_expect_targets_refspec_dest(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``branch`` may be a ``src:dest`` refspec -- the lease must target
        ``dest`` (what the remote actually sees) while the ancestry check
        verifies ``src`` (what's actually being pushed)."""
        seen = {}

        def fake_is_commit_ancestor(expect: str, ref: str, *, cwd: str | Path | None) -> bool:
            seen["expect"], seen["ref"] = expect, ref
            return True

        monkeypatch.setattr(go, "is_commit_ancestor", fake_is_commit_ancestor)
        monkeypatch.setattr(go, "_auth_config_args", lambda remote, *, cwd: [])
        git_calls = []
        def fake_git(*args: str, **kwargs: typing.Any) -> _GitResult:
            git_calls.append(args)
            return _GitResult(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(go, "git", fake_git)
        res = go.push(
            "origin", "worktree/x:refs/heads/pr/head", cwd=".",
            force_with_lease_expect="deadbeef",
        )
        assert bool(res) is True
        assert seen == {"expect": "deadbeef", "ref": "a" * 40}
        assert any("--force-with-lease=refs/heads/pr/head:deadbeef" in a for a in git_calls[0])

    def test_push_success_returns_truthy_no_stderr(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(go, "_auth_config_args", lambda remote, *, cwd: [])
        monkeypatch.setattr(go, "git", lambda *a, **k: _GitResult(
            returncode=0, stdout="", stderr=""))
        res = go.push("origin", "master", cwd=".")
        assert bool(res) is True
        assert res.retryable is False

    def test_push_captures_stdout_not_just_stderr(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A pre-push hook's own check output commonly lands on stdout (a
        plain print()/echo), not stderr -- only git's OWN protocol message
        does. Confirmed live: a module-size-cap violation's full `[FAIL]
        ...` detail was silently dropped across six retries because only
        stderr was ever captured into the PushResult."""
        monkeypatch.setattr(go, "_auth_config_args", lambda remote, *, cwd: [])
        monkeypatch.setattr(go, "git", lambda *a, **k: _GitResult(
            returncode=1,
            stdout="[FAIL] module size (1000-line cap, shrink-only baseline):\n"
                   "  - some/module.py: 1200 lines, exceeds its ceiling of 1000",
            stderr="error: failed to push some refs",
        ))
        res = go.push("origin", "master", cwd=".")
        assert bool(res) is False
        assert "[FAIL] module size" in res.stdout
        assert "error: failed to push some refs" in res.stderr

    def test_failure_detail_includes_both_streams(self) -> None:
        res = go.PushResult(
            ok=False,
            stdout="[FAIL] module size (1000-line cap, shrink-only baseline):\n"
                   "  - some/module.py: 1200 lines, exceeds its ceiling of 1000",
            stderr="error: failed to push some refs",
        )
        detail = res.failure_detail
        assert "[FAIL] module size" in detail
        assert "error: failed to push some refs" in detail
        # Both labeled, so a reader can tell which stream each line came from.
        assert "stdout" in detail
        assert "stderr" in detail

    def test_failure_detail_omits_empty_streams(self) -> None:
        assert go.PushResult(ok=False).failure_detail == ""
        assert go.PushResult(ok=False, stderr="   ").failure_detail == ""
        only_stdout = go.PushResult(ok=False, stdout="[FAIL] something")
        assert "stdout" in only_stdout.failure_detail
        assert "stderr" not in only_stdout.failure_detail

    def test_redact_args_strips_extraheader(self) -> None:
        cmd = ["git", "-c", "http.extraheader=AUTHORIZATION: basic c2VjcmV0", "push"]
        redacted = go._redact_args(cmd)
        assert "http.extraheader=<redacted>" in redacted
        assert not any("c2VjcmV0" in a for a in redacted)

    def test_git_error_message_redacts_token(self) -> None:
        err = GitError(
            ["git", "-c", "http.extraheader=AUTHORIZATION: basic c2VjcmV0", "push"],
            1, "denied",
        )
        assert "c2VjcmV0" not in str(err)
        assert "<redacted>" in str(err)
        assert all("c2VjcmV0" not in a for a in err.cmd)


class TestPinGitCredential:
    """A plain ``git fetch``/``pull`` run by anything other than this tool's
    own account-aware calls only ever sees whatever ``gh`` account is
    currently "active", independent of which account a repo actually needs.
    ``pin_git_credential`` persists a repo-local override so any plain git
    client resolves the correct login."""

    @pytest.fixture(autouse=True)
    def _no_active_gh_account_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Determinism guard: without this, ``pin_git_credential`` calls
        ``_active_gh_account()``, which shells out to the REAL ``gh auth
        status`` on whatever machine runs this suite. A test using a
        plausible-looking real login (e.g. the EMU-mapped
        ``operator_enterprise`` example) would then pass or fail depending on
        which account happens to be authenticated locally -- exactly the
        kind of environment-dependent flake a unit test must not have. Tests
        exercising the active-account branch explicitly override this with
        their own ``monkeypatch.setattr(go, "_active_gh_account", ...)``."""
        monkeypatch.setattr(go, "_active_gh_account", lambda: None)

    def test_noop_when_login_or_host_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
        assert go.pin_git_credential(tmp_path, "") is False
        assert go.pin_git_credential(tmp_path, "someone", host="") is False

    @pytest.mark.parametrize("login", [
        "o'neil",  # single quote breaks out of the helper's '<login>' quoting
        "a`whoami`",
        "a$(whoami)",
        "a; rm -rf /",
        "a b",
        "a\nb",
        "safelogin\n",  # a trailing newline must not slip past a "^...$" match
    ])
    def test_noop_when_login_has_unsafe_characters(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, login: str,
    ) -> None:
        """The helper is a ``!``-prefixed shell script; login/host are never
        escaped, only allowlisted -- an unsafe character must be rejected
        outright rather than risk a shell-injected credential helper."""
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
        repo = tmp_path / "repo"
        repo.mkdir()
        import subprocess as sp
        sp.run(["git", "init", "-q", str(repo)], check=True)
        assert go.pin_git_credential(repo, login) is False

    @pytest.mark.parametrize("host", [
        "gh;evil.com", "gh evil.com", "gh$(x).com", "github.com\n",
    ])
    def test_noop_when_host_has_unsafe_characters(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str,
    ) -> None:
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
        repo = tmp_path / "repo"
        repo.mkdir()
        import subprocess as sp
        sp.run(["git", "init", "-q", str(repo)], check=True)
        assert go.pin_git_credential(repo, "someone", host=host) is False

    def test_allows_underscore_login(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """EMU-mapped logins in this codebase use underscores (e.g.
        'operator_enterprise'), which is not a real GitHub username character
        but must still be allowed -- only shell metacharacters are rejected."""
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
        repo = tmp_path / "repo"
        repo.mkdir()
        import subprocess as sp
        sp.run(["git", "init", "-q", str(repo)], check=True)
        assert go.pin_git_credential(repo, "operator_enterprise") is True

    def test_skips_when_login_is_active_account(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#900's own rationale, reapplied here: when login IS the active gh
        account, the inherited default helper already authenticates
        correctly -- forcing a gh-auth-token-backed helper risks a
        scope-limited OAuth token turning a working plain push into a 403."""
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
        monkeypatch.setattr(go, "_active_gh_account", lambda: "SomeUser")
        repo = tmp_path / "repo"
        repo.mkdir()
        import subprocess as sp
        sp.run(["git", "init", "-q", str(repo)], check=True)
        # Case-insensitive match against the active account.
        assert go.pin_git_credential(repo, "someuser") is False
        result = sp.run(
            ["git", "-C", str(repo), "config", "--local",
             "credential.https://github.com.username"],
            capture_output=True, text=True,
        )
        assert result.returncode != 0  # never written

    def test_pins_when_login_differs_from_active_account(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
        monkeypatch.setattr(go, "_active_gh_account", lambda: "SomeUser")
        repo = tmp_path / "repo"
        repo.mkdir()
        import subprocess as sp
        sp.run(["git", "init", "-q", str(repo)], check=True)
        assert go.pin_git_credential(repo, "other-user") is True

    def test_clears_stale_pin_when_login_becomes_active_account(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A repo previously pinned to 'other-user', whose account_map is
        later corrected to what is now the active gh account, must not keep
        forcing the stale login -- the config must actually be cleared, not
        just left untouched, or 'the active helper already works' would be
        false for this checkout."""
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
        repo = tmp_path / "repo"
        repo.mkdir()
        import subprocess as sp
        sp.run(["git", "init", "-q", str(repo)], check=True)

        monkeypatch.setattr(go, "_active_gh_account", lambda: "SomeUser")
        assert go.pin_git_credential(repo, "other-user") is True  # establish the stale pin

        monkeypatch.setattr(go, "_active_gh_account", lambda: "other-user")
        assert go.pin_git_credential(repo, "other-user") is False  # now the active account

        result = sp.run(
            ["git", "-C", str(repo), "config", "--local",
             "credential.https://github.com.username"],
            capture_output=True, text=True,
        )
        assert result.returncode != 0  # stale username cleared
        helpers = sp.run(
            ["git", "-C", str(repo), "config", "--local", "--get-all",
             "credential.https://github.com.helper"],
            capture_output=True, text=True,
        )
        assert helpers.returncode != 0 or helpers.stdout.strip() == ""  # stale helper cleared

    def test_noop_when_gh_unavailable(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(shutil, "which", lambda _: None)
        assert go.pin_git_credential(tmp_path, "someone") is False

    def test_noop_when_path_not_a_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
        assert go.pin_git_credential(tmp_path / "does-not-exist", "someone") is False

    def test_noop_when_not_a_git_working_tree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        record_property: Callable[[str, object], None],
    ) -> None:
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
        plain_dir = tmp_path / "not-a-repo"
        plain_dir.mkdir()
        calls: list[list[str]] = []

        def absent_repository(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            assert command[-2:] == ["rev-parse", "--git-dir"]
            calls.append(command)
            return subprocess.CompletedProcess(command, 128, "", "not a repository")

        # A caller's basetemp may be inside a real checkout; this negative unit
        # must never let Git discover and modify that enclosing repository.
        monkeypatch.setattr(subprocess, "run", absent_repository)
        for name in (
            "HOME", "USERPROFILE", "AGENT_HOME", "COPILOT_HOME",
            "AGENT_WORKTREES_PROJECTS_YAML", "AGENT_WORKTREES_REPOS_YAML",
            "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GH_CONFIG_DIR",
        ):
            record_property(name, os.environ.get(name, ""))
        assert go.pin_git_credential(plain_dir, "someone") is False
        assert len(calls) == 1

    def test_pins_local_config_on_a_real_repo(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
        repo = tmp_path / "repo"
        repo.mkdir()
        import subprocess as sp
        sp.run(["git", "init", "-q", str(repo)], check=True)

        assert go.pin_git_credential(repo, "operator_enterprise") is True

        username = sp.run(
            ["git", "-C", str(repo), "config", "--local",
             "credential.https://github.com.username"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        assert username == "operator_enterprise"

        helpers = sp.run(
            ["git", "-C", str(repo), "config", "--local", "--get-all",
             "credential.https://github.com.helper"],
            capture_output=True, text=True, check=True,
        ).stdout.splitlines()
        # A leading empty entry resets any inherited (global/system) helper
        # chain for this host before the pinned helper is appended.
        assert helpers[0] == ""
        assert "operator_enterprise" in helpers[-1]
        assert "gh auth token" in helpers[-1]

    def test_idempotent_on_repeated_calls(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Re-pinning (e.g. a re-run of the backfill command) must not pile up
        duplicate helper entries."""
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
        repo = tmp_path / "repo"
        repo.mkdir()
        import subprocess as sp
        sp.run(["git", "init", "-q", str(repo)], check=True)

        assert go.pin_git_credential(repo, "operator_enterprise") is True
        assert go.pin_git_credential(repo, "operator_enterprise") is True

        helpers = sp.run(
            ["git", "-C", str(repo), "config", "--local", "--get-all",
             "credential.https://github.com.helper"],
            capture_output=True, text=True, check=True,
        ).stdout.splitlines()
        assert helpers == ["", helpers[-1]]

    def test_concurrent_pins_never_interleave(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two threads racing to pin the same checkout to different logins
        must leave a self-consistent result: the on-disk username always
        matches the login embedded in the (single) surviving helper entry,
        never a mix of one thread's username with another's helper."""
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
        monkeypatch.setattr(go, "_active_gh_account", lambda: None)
        repo = tmp_path / "repo"
        repo.mkdir()
        import subprocess as sp
        import threading
        sp.run(["git", "init", "-q", str(repo)], check=True)

        results: list[bool] = []
        lock = threading.Lock()
        # Race each pair without assuming the bounded native lock is fair.
        round_start = threading.Barrier(2, timeout=30)

        def _pin(login: str) -> None:
            for _ in range(5):
                round_start.wait()
                ok = go.pin_git_credential(repo, login)
                with lock:
                    results.append(ok)

        threads = [
            threading.Thread(target=_pin, args=("acct-a",)),
            threading.Thread(target=_pin, args=("acct-b",)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(results) == 10
        assert all(results)

        username = sp.run(
            ["git", "-C", str(repo), "config", "--local",
             "credential.https://github.com.username"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        helpers = sp.run(
            ["git", "-C", str(repo), "config", "--local", "--get-all",
             "credential.https://github.com.helper"],
            capture_output=True, text=True, check=True,
        ).stdout.splitlines()
        # Exactly the reset + one helper survive (never extra entries from an
        # interleaved unset-all/add sequence), and the surviving username and
        # helper agree on the same login.
        assert helpers == ["", helpers[-1]]
        assert username in helpers[-1]

    def test_pins_for_custom_host(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
        repo = tmp_path / "repo"
        repo.mkdir()
        import subprocess as sp
        sp.run(["git", "init", "-q", str(repo)], check=True)

        assert go.pin_git_credential(repo, "acct", host="github.example.com") is True
        username = sp.run(
            ["git", "-C", str(repo), "config", "--local",
             "credential.https://github.example.com.username"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        assert username == "acct"

    def test_pins_a_bare_repository(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A bare anchor (agent-worktrees' own pattern -- a normal ``git
        init``/``clone`` layout with ``core.bare`` forced ``true`` afterward,
        so it can never be edited directly) has no work tree to be "inside",
        but a plain fetch/pull can still run there directly (an unattended
        machine-maintenance task might do exactly this) and needs the same
        pin."""
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
        repo = tmp_path / "bare-repo"
        import subprocess as sp
        sp.run(["git", "init", "-q", str(repo)], check=True)
        sp.run(["git", "-C", str(repo), "config", "core.bare", "true"], check=True)

        assert go.pin_git_credential(repo, "operator_enterprise") is True

        username = sp.run(
            ["git", "-C", str(repo), "config", "--local",
             "credential.https://github.com.username"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        assert username == "operator_enterprise"


class TestFetchTimeout:
    """#1709: a network ``fetch`` is bounded so an unreachable remote can't
    hang push-changes / create-pr / pr-status / sync indefinitely."""

    def test_fetch_passes_default_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(go, "_auth_config_args", lambda remote, *, cwd: [])
        captured: _GitCall = {}

        def fake_git(
            *args: str, cwd: str | Path | None = None, check: bool = True, capture: bool = True,
            timeout: float | None = None, no_hooks: bool = False,
            isolated_repository: bool = False, auth_acquisition: bool = False,
            soft_timeout: float | None = None,
        ) -> _GitResult:
            captured["timeout"] = timeout
            captured["soft_timeout"] = soft_timeout
            captured["args"] = args
            captured["isolated_repository"] = isolated_repository
            captured["auth_acquisition"] = auth_acquisition
            captured["no_hooks"] = no_hooks
            return _GitResult(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(go, "git", fake_git)
        go.fetch("origin", cwd=".")
        assert captured["timeout"] == go.DEFAULT_FETCH_TIMEOUT
        assert captured["args"] == ("fetch", "origin", "--progress")
        assert captured["soft_timeout"] == 30
        assert captured["isolated_repository"] is False
        assert captured["auth_acquisition"] is True
        assert captured["no_hooks"] is False
        go.fetch("origin", cwd=".", isolated_repository=True, no_hooks=True)
        assert captured["isolated_repository"] is True
        assert captured["no_hooks"] is True

    def test_fetch_timeout_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(go, "_auth_config_args", lambda remote, *, cwd: [])
        captured = {}
        def fake_git(*args: str, timeout: float | None = None, **kwargs: typing.Any) -> _GitResult:
            captured["timeout"] = timeout
            return _GitResult(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(go, "git", fake_git)
        go.fetch("origin", cwd=".", timeout=5)
        assert captured["timeout"] == 5

    def test_fetch_stall_becomes_giterror_not_hang(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A stall past the bound surfaces as a GitError (rc 124) the
        best-effort callers already handle -- never an unbounded hang."""
        import subprocess
        monkeypatch.setattr(go, "_auth_config_args", lambda remote, *, cwd: [])

        def fake_git(
            *args: str, cwd: str | Path | None = None, check: bool = True, capture: bool = True,
            timeout: float | None = None, isolated_repository: bool = False,
            auth_acquisition: bool = False,
            soft_timeout: float | None = None,
        ) -> typing.NoReturn:
            assert timeout is not None
            raise subprocess.TimeoutExpired(cmd=["git", *args], timeout=timeout)

        monkeypatch.setattr(go, "git", fake_git)
        with pytest.raises(GitError) as exc:
            go.fetch("origin", cwd=".")
        assert exc.value.returncode == 124
        assert "hard timeout" in str(exc.value)

    @pytest.mark.parametrize("requested", [None, 900])
    def test_fetch_never_exceeds_its_hard_cap(
        self, monkeypatch: pytest.MonkeyPatch, requested: float | None,
    ) -> None:
        monkeypatch.setattr(go, "_auth_config_args", lambda remote, *, cwd: [])
        captured = {}
        def fake_git(
            *args: str, timeout: float | str | None = 'sentinel', **kwargs: typing.Any,
        ) -> _GitResult:
            captured["timeout"] = timeout
            return _GitResult(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(go, "git", fake_git)
        go.fetch("origin", cwd=".", timeout=requested)
        assert captured["timeout"] == 300


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

class TestDataModels:
    def test_worktree_state_values(self) -> None:
        assert typing.cast(str, WorktreeState.ACTIVE) == "active"
        assert typing.cast(str, WorktreeState.COMPLETED) == "completed"
        assert typing.cast(str, WorktreeState.GONE) == "gone"

    def test_worktree_state_info_defaults(self) -> None:
        info = WorktreeStateInfo(state=WorktreeState.ACTIVE)
        assert info.ahead == 0
        assert info.behind == 0
        assert info.dirty == 0
        assert info.branch_drift is False
        assert info.current_branch is None


class TestRefineStateWithSession:
    """The CONVO refinement shared by the status bar and list --classify."""

    def test_convo_is_canonical_state(self) -> None:
        # CONVO must be a first-class enum value so every surface (status bar,
        # `list --json --classify`) reports the same vocabulary.
        assert typing.cast(str, WorktreeState.CONVO) == "convo"

    def test_unused_with_turns_becomes_convo(self) -> None:
        assert (
            refine_state_with_session(WorktreeState.UNUSED, 7)
            == WorktreeState.CONVO
        )

    def test_unused_without_turns_stays_unused(self) -> None:
        assert (
            refine_state_with_session(WorktreeState.UNUSED, 0)
            == WorktreeState.UNUSED
        )

    def test_other_states_unaffected_by_turns(self) -> None:
        for st in (
            WorktreeState.DIRTY,
            WorktreeState.WIP,
            WorktreeState.COMPLETED,
            WorktreeState.ACTIVE,
            WorktreeState.ORPHAN,
            WorktreeState.GONE,
        ):
            assert refine_state_with_session(st, 12) == st


# --- classification git timeout -> honest UNKNOWN (perf hang fix) -----------


class TestClassifyGitTimeout:
    """A stalled git spawn during classification must degrade to UNKNOWN for
    that one worktree -- never a fabricated concrete state, never a raised
    timeout that hangs the picker's per-worktree loop."""

    def test_git_passes_timeout_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import subprocess

        from agent_worktrees import git_ops as go

        captured = {}

        def fake_run(cmd: list[str], **kw: typing.Any) -> subprocess.CompletedProcess[str]:
            captured.update(kw)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(subprocess, "run", fake_run)
        go.git("status", "--porcelain", timeout=7)
        assert captured["timeout"] == 7

    def test_git_default_timeout_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Callers that don't opt in keep the historical unbounded behavior."""
        import subprocess

        from agent_worktrees import git_ops as go

        captured = {}

        def fake_run(cmd: list[str], **kw: typing.Any) -> subprocess.CompletedProcess[str]:
            captured.update(kw)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(subprocess, "run", fake_run)
        go.git("status")
        assert captured["timeout"] is None

    def test_classify_worktree_timeout_reports_unknown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import subprocess

        from agent_worktrees import git_ops as go

        (tmp_path / ".git").mkdir()

        def fake_git(
            *args: str, cwd: str | Path | None = None, check: bool = True, capture: bool = True,
            timeout: float | None = None, **options: typing.Any,
        ) -> subprocess.CompletedProcess[str]:
            # Branch detection succeeds so classification reaches the git ops.
            if args[:2] == ("rev-parse", "--abbrev-ref"):
                return subprocess.CompletedProcess(
                    ["git", *args], 0, "worktree/x\n", "")
            # The first classification probe stalls past the bound.
            raise subprocess.TimeoutExpired(
                cmd=["git", *args], timeout=timeout or go._CLASSIFY_GIT_TIMEOUT)

        monkeypatch.setattr(go, "git", fake_git)

        info = go.classify_worktree(str(tmp_path), "worktree/x")
        # Honest "couldn't determine", not a confidently-wrong concrete state.
        assert info.state == go.WorktreeState.UNKNOWN
        # Branch metadata from the successful pre-git read is still reported.
        assert info.current_branch == "worktree/x"
        assert info.fetch_failed is False  # fetch=False was never requested

    def test_classify_worktree_timeout_with_fetch_reports_fetch_failed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # worktree-finality-and-obligations Phase 5 follow-up: a timeout
        # gives no confirmation the requested fetch ever completed (it may
        # have stalled on the fetch itself or a later git call) -- so
        # fetch=True must propagate fetch_failed=True through the timeout
        # path too, not just the explicit nonzero-exit fetch failure.
        import subprocess

        from agent_worktrees import git_ops as go

        (tmp_path / ".git").mkdir()

        def fake_git(
            *args: str, cwd: str | Path | None = None, check: bool = True, capture: bool = True,
            timeout: float | None = None, **options: typing.Any,
        ) -> subprocess.CompletedProcess[str]:
            if args[:2] == ("rev-parse", "--abbrev-ref"):
                return subprocess.CompletedProcess(
                    ["git", *args], 0, "worktree/x\n", "")
            error = _ObservedTimeout(
                cmd=["git", *args], timeout=timeout or go._CLASSIFY_GIT_TIMEOUT)
            raise error

        monkeypatch.setattr(go, "git", fake_git)

        info = go.classify_worktree(str(tmp_path), "worktree/x", fetch=True)
        assert info.state == go.WorktreeState.UNKNOWN
        assert info.fetch_requested is True
        assert info.fetch_failed is True


class TestClassifyGitProcessCount:
    """Classification avoids separate merge-base and rev-list count spawns."""

    @staticmethod
    def _run(
        monkeypatch: pytest.MonkeyPatch, responses: typing.Callable[[tuple[str, ...]], _GitResult],
    ) -> tuple[WorktreeStateInfo, list[tuple[str, ...]]]:
        calls = []

        def fake_git(
            *args: str, cwd: str | Path | None = None, check: bool = True, capture: bool = True,
            timeout: float | None = None, **options: typing.Any,
        ) -> _GitResult:
            calls.append(args)
            return responses(args)

        monkeypatch.setattr(go, "git", fake_git)
        info = go._classify_git_state(
            Path("."),
            "worktree/x",
            "origin/main",
            fetch=False,
            remote="origin",
            default_branch="main",
            actual_branch="worktree/x",
            drift=False,
        )
        return info, calls

    def test_dirty_ahead_path_gets_counts_without_merge_base(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def responses(args: tuple[str, ...]) -> _GitResult:
            if args[:1] == ("status",):
                return _GitResult(
                    returncode=0, stdout=" M changed.txt\n", stderr="")
            if args[:1] == ("rev-list",):
                return _GitResult(
                    returncode=0, stdout="2\t0\n", stderr="")
            if args[:2] == ("--no-pager", "log"):
                return _GitResult(
                    returncode=0, stdout="Pending work\n", stderr="")
            raise AssertionError(f"unexpected git call: {args}")

        info, calls = self._run(monkeypatch, responses)

        assert info.state == WorktreeState.DIRTY
        assert (info.ahead, info.behind, info.dirty) == (2, 0, 1)
        assert [call[0] for call in calls] == [
            "status", "rev-list", "--no-pager",
        ]
        assert calls[1] == (
            "rev-list", "--left-right", "--count",
            "worktree/x...origin/main",
        )

    def test_diverged_orphan_still_requires_failed_merge_base(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def responses(args: tuple[str, ...]) -> _GitResult:
            if args[:1] == ("status",):
                return _GitResult(
                    returncode=0, stdout="", stderr="")
            if args[:1] == ("rev-list",):
                return _GitResult(
                    returncode=0, stdout="1 4\n", stderr="")
            if args[:1] == ("merge-base",):
                return _GitResult(
                    returncode=1, stdout="", stderr="")
            raise AssertionError(f"unexpected git call: {args}")

        info, calls = self._run(monkeypatch, responses)

        assert info.state == WorktreeState.ORPHAN
        assert [call[0] for call in calls] == [
            "status", "rev-list", "merge-base",
        ]

    def test_failed_count_preserves_orphan_detection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def responses(args: tuple[str, ...]) -> _GitResult:
            if args[:1] == ("status",):
                return _GitResult(
                    returncode=0, stdout="", stderr="")
            if args[:1] == ("rev-list",):
                return _GitResult(
                    returncode=128, stdout="", stderr="bad revision")
            if args[:1] == ("merge-base",):
                return _GitResult(
                    returncode=1, stdout="", stderr="bad revision")
            raise AssertionError(f"unexpected git call: {args}")

        info, calls = self._run(monkeypatch, responses)

        assert info.state == WorktreeState.ORPHAN
        assert [call[0] for call in calls] == [
            "status", "rev-list", "merge-base",
        ]

    def test_failed_count_with_shared_history_reports_unknown_not_completed(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A transient `rev-list` failure (lock contention, a racing fetch
        from a sibling worktree of the same repo) must never be conflated
        with "genuinely zero commits ahead" -- that conflation previously
        let an actively-WIP branch with prior commit history fall into the
        squash-merge reflog heuristic and misreport COMPLETED, flapping the
        Worktree Manager between MERGED and WIP with no real state change.
        A resolvable merge-base means this isn't ORPHAN either; the honest
        answer is UNKNOWN, re-resolved by a later, uncontended pass."""
        def responses(args: tuple[str, ...]) -> _GitResult:
            if args[:1] == ("status",):
                return _GitResult(
                    returncode=0, stdout="", stderr="")
            if args[:1] == ("rev-list",):
                return _GitResult(
                    returncode=128, stdout="", stderr="fatal: lock contention")
            if args[:1] == ("merge-base",):
                return _GitResult(
                    returncode=0, stdout="deadbeef\n", stderr="")
            raise AssertionError(f"unexpected git call: {args}")

        info, calls = self._run(monkeypatch, responses)

        assert info.state == WorktreeState.UNKNOWN
        assert [call[0] for call in calls] == [
            "status", "rev-list", "merge-base",
        ]

    def test_patch_equivalent_ahead_branch_never_needs_merge_base(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def responses(args: tuple[str, ...]) -> _GitResult:
            if args[:1] == ("status",):
                stdout = ""
            elif args[:1] == ("rev-list",):
                stdout = "2 0\n"
            elif args[:2] == ("--no-pager", "log"):
                stdout = "Already landed\n"
            elif args[:1] == ("cherry",):
                stdout = "- deadbeef\n- cafef00d\n"
            else:
                raise AssertionError(f"unexpected git call: {args}")
            return _GitResult(returncode=0, stdout=stdout, stderr="")

        info, calls = self._run(monkeypatch, responses)

        assert info.state == WorktreeState.COMPLETED
        assert (info.ahead, info.behind) == (2, 0)
        assert "merge-base" not in [call[0] for call in calls]


class TestClassifyGitStateFetchFailed:
    """worktree-finality-and-obligations Phase 5 follow-up: a requested fetch
    that itself fails must be reported honestly (fetch_failed=True), not
    silently treated as refreshed evidence, even though classification still
    proceeds on the stale local refs (#discussion_r4008048471)."""

    @staticmethod
    def _run(
        monkeypatch: pytest.MonkeyPatch, *, fetch_returncode: int,
        responses: typing.Callable[[tuple[str, ...]], _GitResult],
    ) -> WorktreeStateInfo:
        def fake_git(
            *args: str, cwd: str | Path | None = None, check: bool = True, capture: bool = True,
            timeout: float | None = None, **options: typing.Any,
        ) -> _GitResult:
            if args[:1] == ("fetch",):
                return _GitResult(
                    returncode=fetch_returncode, stdout="", stderr="",
                )
            return responses(args)

        monkeypatch.setattr(go, "git", fake_git)
        return go._classify_git_state(
            Path("."),
            "worktree/x",
            "origin/main",
            fetch=True,
            remote="origin",
            default_branch="main",
            actual_branch="worktree/x",
            drift=False,
        )

    def _clean_completed_responses(self, args: tuple[str, ...]) -> _GitResult:
        if args[:1] == ("status",):
            return _GitResult(returncode=0, stdout="", stderr="")
        if args[:1] == ("rev-list",):
            return _GitResult(returncode=0, stdout="0 0\n", stderr="")
        if args[:2] == ("--no-pager", "reflog"):
            return _GitResult(
                returncode=0, stdout="commit: init\n", stderr="",
            )
        raise AssertionError(f"unexpected git call: {args}")

    def test_successful_fetch_reports_fetch_failed_false(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        info = self._run(
            monkeypatch, fetch_returncode=0,
            responses=self._clean_completed_responses,
        )
        assert info.state == WorktreeState.COMPLETED
        assert info.fetch_requested is True
        assert info.fetch_failed is False

    def test_failed_fetch_reports_fetch_failed_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
        info = self._run(
            monkeypatch, fetch_returncode=1,
            responses=self._clean_completed_responses,
        )
        # Classification still proceeds on stale local refs...
        assert info.state == WorktreeState.COMPLETED
        # ...but the caller is told the fetch itself failed.
        assert info.fetch_requested is True
        assert info.fetch_failed is True

    def test_no_fetch_requested_always_reports_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        info, _calls = TestClassifyGitProcessCount._run(
            monkeypatch, self._clean_completed_responses,
        )
        assert info.fetch_requested is False
        assert info.fetch_failed is False


# ---------------------------------------------------------------------------
# worktree_suffix / merge_squash -- never publish the raw worktree_id
# ---------------------------------------------------------------------------

class TestWorktreeSuffix:
    def test_extracts_trailing_dash_token(self) -> None:
        assert worktree_suffix("example-host-20260917-125245-3a94") == "3a94"

    def test_no_dash_id_is_not_returned_verbatim(self) -> None:
        """No trailing token to extract -- must still never publish the raw
        (potentially identifying) id verbatim."""
        wid = "nodashesatall"
        suffix = worktree_suffix(wid)
        assert suffix != wid

    def test_no_dash_id_is_deterministic(self) -> None:
        wid = "nodashesatall"
        assert worktree_suffix(wid) == worktree_suffix(wid)


class TestMergeSquash:
    def _repo(self, tmp_path: Path) -> Path:
        repo = tmp_path / "r"
        repo.mkdir()
        git("init", "-b", "master", cwd=repo)
        git("config", "user.email", "t@example.com", cwd=repo)
        git("config", "user.name", "Test", cwd=repo)
        (repo / "a.txt").write_text("one\n")
        git("add", "-A", cwd=repo)
        git("commit", "-m", "initial", cwd=repo)
        return repo

    def test_commit_message_never_contains_the_raw_worktree_id(self, tmp_path: Path) -> None:
        repo = self._repo(tmp_path)
        git("checkout", "-b", "feature", cwd=repo)
        (repo / "b.txt").write_text("two\n")
        git("add", "-A", cwd=repo)
        git("commit", "-m", "feature work", cwd=repo)
        git("checkout", "master", cwd=repo)

        worktree_id = "example-host-20260917-125245-3a94"
        assert merge_squash("feature", worktree_id, cwd=repo) is True

        subject = git("log", "-1", "--format=%s", cwd=repo).stdout.strip()
        assert worktree_id not in subject
        assert subject == "squash: merge worktree 3a94"
