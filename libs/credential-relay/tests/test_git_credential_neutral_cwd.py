"""Regression tests verifying GitCredentialSource runs in a neutral non-repo Git context."""

from __future__ import annotations

import asyncio
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from credential_relay.sources import git_credential as gc
from credential_relay.sources.git_credential import GitCredentialSource


@pytest.fixture(autouse=True)
def _disable_wsl_powershell_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep direct-path and real-Git tests deterministic even when run under WSL."""
    monkeypatch.setattr(gc, "_IS_WSL", False)
    monkeypatch.setattr(gc, "_powershell", lambda: None)


class _FakeProc:
    def __init__(self, returncode: int, stdout: bytes = b"", stderr: bytes = b"") -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
        return self._stdout, self._stderr

    def kill(self) -> None:
        pass

    async def wait(self) -> int:
        return self.returncode


def test_run_directly_uses_neutral_cwd_and_strips_repo_git_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "caller-repo"
    repo_dir.mkdir()
    (repo_dir / ".git").mkdir()
    neutral_home = tmp_path / "neutral-home"
    neutral_home.mkdir()

    captured: dict[str, Any] = {}

    async def fake_exec(*args: str, **kwargs: Any) -> _FakeProc:
        captured["args"] = args
        captured["cwd"] = kwargs.get("cwd")
        captured["env"] = dict(kwargs["env"]) if isinstance(kwargs.get("env"), dict) else None
        return _FakeProc(
            0, b"protocol=https\nhost=github.com\nusername=alice\npassword=tok\n\n",
        )

    monkeypatch.chdir(repo_dir)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: neutral_home))
    monkeypatch.setenv("GIT_DIR", str(repo_dir / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo_dir))
    monkeypatch.setenv("GIT_COMMON_DIR", str(repo_dir / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(repo_dir / ".git" / "index"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(neutral_home / ".gitconfig"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    src = GitCredentialSource(github_username="alice")
    # Preserve exact attribute set required by relay_runtime._source_state().
    assert set(vars(src)) == {
        "_cache_ttl", "_github_username", "_username_resolver", "_github_hosts",
        "_cache", "_inflight", "_lock",
    }
    out = asyncio.run(src.resolve("get", {"protocol": "https", "host": "github.com"}))
    assert out is not None and "password=tok" in out
    assert captured["args"] == ("git", "credential", "fill")
    assert captured["cwd"] == str(neutral_home)
    env = captured["env"]
    assert env is not None
    assert "GIT_DIR" not in env
    assert "GIT_WORK_TREE" not in env
    assert "GIT_COMMON_DIR" not in env
    assert "GIT_INDEX_FILE" not in env
    assert env["GIT_CONFIG_GLOBAL"] == str(neutral_home / ".gitconfig")
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GCM_INTERACTIVE"] == "never"


def test_neutral_cwd_falls_back_to_tempdir_when_home_is_a_git_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    git_home = tmp_path / "git-home"
    git_home.mkdir()
    (git_home / ".git").mkdir()
    clean_tmp = tmp_path / "clean-tmp"
    clean_tmp.mkdir()

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: git_home))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(clean_tmp))

    assert gc._neutral_git_cwd() == str(clean_tmp)


def test_neutral_cwd_rejects_bare_repository_root_and_descendants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bare_repo = tmp_path / "bare-home"
    bare_repo.mkdir()
    (bare_repo / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (bare_repo / "objects").mkdir()
    (bare_repo / "refs").mkdir()
    nested_dir = bare_repo / "subdir"
    nested_dir.mkdir()
    clean_tmp = tmp_path / "clean-tmp"
    clean_tmp.mkdir()

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: nested_dir))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(clean_tmp))

    assert gc._is_inside_git_repo(bare_repo) is True
    assert gc._is_inside_git_repo(nested_dir) is True
    assert gc._neutral_git_cwd() == str(clean_tmp)


def test_neutral_cwd_refuses_repository_scoped_home_and_temp_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    git_home = tmp_path / "git-home"
    git_home.mkdir()
    (git_home / ".git").mkdir()
    nested_tmp = git_home / "tmp"
    nested_tmp.mkdir()

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: git_home))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(nested_tmp))
    # Simulate all filesystem candidates (including root) being inside a Git repo.
    monkeypatch.setattr(gc, "_is_inside_git_repo", lambda _p: True)

    assert gc._neutral_git_cwd() is None

    async def unexpected_exec(*_args: str, **_kwargs: Any) -> _FakeProc:
        raise AssertionError("must not invoke git when no neutral CWD is available")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", unexpected_exec)
    src = GitCredentialSource()
    assert asyncio.run(src._run_directly("fill", "protocol=https\nhost=github.com\n")) is None

    monkeypatch.setattr(gc, "_powershell", lambda: "powershell.exe")
    assert asyncio.run(src._run_via_powershell("protocol=https\nhost=github.com\n")) is None


def test_run_via_powershell_sets_neutral_location_and_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    neutral_home = tmp_path / "neutral-home"
    neutral_home.mkdir()
    captured: dict[str, Any] = {}

    async def fake_exec(*args: str, **kwargs: Any) -> _FakeProc:
        captured["args"] = args
        captured["cwd"] = kwargs.get("cwd")
        return _FakeProc(0, b"protocol=https\nhost=github.com\npassword=tok\n\n")

    monkeypatch.setattr(gc, "_powershell", lambda: "powershell.exe")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: neutral_home))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    src = GitCredentialSource()
    out = asyncio.run(
        src._run_via_powershell("protocol=https\nhost=github.com\n", timeout=5.0),
    )
    assert out is not None and "password=tok" in out
    assert captured["cwd"] == str(neutral_home)
    ps_cmd = captured["args"][3]
    assert "Split-Path -Parent" in ps_cmd
    assert "Join-Path $c 'HEAD'" in ps_cmd
    assert "Join-Path $c 'objects'" in ps_cmd
    assert "Join-Path $c 'refs'" in ps_cmd
    assert "if (-not $neutral) { exit 1 }" in ps_cmd
    assert "Set-Location -LiteralPath $neutral" in ps_cmd
    assert "| git credential fill" in ps_cmd


def test_real_git_ignores_caller_repo_local_credential_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end real-Git check: a repo-local credential helper must NOT make
    GitCredentialSource succeed when called from inside that repository."""
    repo_dir = tmp_path / "caller-repo"
    repo_dir.mkdir()
    neutral_home = tmp_path / "neutral-home"
    neutral_home.mkdir()
    empty_global_cfg = neutral_home / "empty.gitconfig"
    empty_global_cfg.write_text("[credential]\n\thelper =\n", encoding="utf-8")

    helper_script = tmp_path / "repo helper.py"
    helper_script.write_text(
        "import sys\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'get':\n"
        "    print('username=repo-only-user')\n"
        "    print('password=repo-only-token')\n",
        encoding="utf-8",
    )
    helper_cmd = (
        f"!{shlex.quote(Path(sys.executable).as_posix())} "
        f"{shlex.quote(helper_script.as_posix())}"
    )

    repo_selectors = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"}
    base_env = {
        key: value for key, value in os.environ.items()
        if key.upper() not in repo_selectors
    }
    base_env.update({
        "GIT_CONFIG_GLOBAL": str(empty_global_cfg),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
    })
    subprocess.run(
        ["git", "init", str(repo_dir)],
        check=True, capture_output=True, text=True, env=base_env,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "--local", "credential.helper", helper_cmd],
        check=True, capture_output=True, text=True, env=base_env,
    )

    # Control: plain `git credential fill` inside caller-repo resolves the repo-local helper.
    control = subprocess.run(
        ["git", "credential", "fill"],
        cwd=str(repo_dir),
        input="protocol=https\nhost=github.com\n\n",
        capture_output=True,
        text=True,
        env=base_env,
    )
    assert control.returncode == 0
    assert "password=repo-only-token" in control.stdout

    # Subject: GitCredentialSource invoked while CWD is inside caller-repo must run
    # from the neutral directory and NOT inherit caller-repo's local credential.helper.
    monkeypatch.chdir(repo_dir)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: neutral_home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty_global_cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_DIR", str(repo_dir / ".git"))

    src = GitCredentialSource()
    result = asyncio.run(src.resolve("get", {"protocol": "https", "host": "github.com"}))
    assert result is None
