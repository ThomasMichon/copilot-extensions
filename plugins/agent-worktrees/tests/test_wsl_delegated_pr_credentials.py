"""Regression tests for delegated Windows-to-WSL PR credential-helper resolution."""

from __future__ import annotations

import os
import stat
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import config as cfg
from agent_worktrees import git_ops, pr_ops, pr_publish, providers, tracking
from agent_worktrees.providers import ProviderError, diagnostics, token_command


def _write_synthetic_posix_runtime(
    home: Path,
    *,
    app: str = "agent-vault",
    version: str = "2.1.0",
    footprint: str = "legacy",
) -> tuple[Path, Path]:
    """Create a synthetic local POSIX runtime marker + version slot under *home*."""
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True, exist_ok=True)
    (suite / "install-footprint").write_text(f"{footprint}\n", encoding="utf-8")
    root = (suite / "apps" / app) if footprint == "new" else (home / f".{app}")
    slot = root / "versions" / version
    (slot / "bin").mkdir(parents=True, exist_ok=True)
    (root / "current-version").write_text(f"{version}\n", encoding="utf-8")
    helper = slot / "bin" / app
    helper.write_text("#!/bin/sh\necho synthetic-tok\n", encoding="utf-8")
    if os.name != "nt":
        helper.chmod(helper.stat().st_mode | stat.S_IXUSR)
    return root, helper


def test_posix_resolves_windows_runtime_marker_path_to_local_posix_slot(tmp_path: Path) -> None:
    root, _helper = _write_synthetic_posix_runtime(tmp_path, app="agent-vault", version="3.4.0", footprint="new")
    windows_cmd = (
        'v=$(cat "C:\\Users\\alice\\.copilot-extensions\\apps\\agent-vault\\current-version") && '
        '"C:\\Users\\alice\\.copilot-extensions\\apps\\agent-vault\\versions\\$v\\Scripts\\agent-vault.exe" '
        'get --entry forge/pr --field token'
    )
    resolved, child_env = token_command.resolve_helper_command(
        windows_cmd,
        env={
            "HOME": tmp_path.as_posix(),
            "USERPROFILE": r"C:\Users\alice",
            "AGENT_VAULT_HOME": r"C:\Users\alice\.copilot-extensions\apps\agent-vault",
            "AGENT_RT_ROOT": r"C:\Users\alice\.agent-vault",
            "PATH": "/usr/bin:/bin",
        },
        execution_os="posix",
        home=tmp_path,
    )
    assert "C:\\Users\\alice" not in resolved and "C:/Users/alice" not in resolved
    assert f"{root.as_posix()}/current-version" in resolved
    assert f"{root.as_posix()}/versions/$v/bin/agent-vault" in resolved
    assert "get --entry forge/pr --field token" in resolved
    assert "AGENT_VAULT_HOME" not in child_env
    assert "AGENT_RT_ROOT" not in child_env
    assert "USERPROFILE" not in child_env


def test_posix_resolves_legacy_windows_binstub_to_local_posix_binstub(tmp_path: Path) -> None:
    local_bin = tmp_path / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    binstub = local_bin / "agent-vault"
    binstub.write_text("#!/bin/sh\n", encoding="utf-8")

    windows_cmd = r'"C:\Users\alice\.local\bin\agent-vault.exe" get --entry scoped/id'
    resolved, _env = token_command.resolve_helper_command(
        windows_cmd,
        env={"HOME": tmp_path.as_posix(), "PATH": "/usr/bin"},
        execution_os="posix",
        home=tmp_path,
    )
    assert resolved == f'"{binstub.as_posix()}" get --entry scoped/id'


@pytest.mark.parametrize("bad_command", [
    r'cat "C:\Users\alice\.agent-vault\current-version"',
    r'"C:\Users\alice\.local\bin\agent-vault.cmd" get forge/token',
    r'"C:\Users\alice\.local\bin\agent-vault.ps1" get forge/token',
    r'"C:\PrivateDir\custom-helper.exe" --secret-arg=topsecret',
])
def test_posix_refuses_unreadable_windows_marker_or_helper_without_leaking_paths(
    tmp_path: Path, bad_command: str,
) -> None:
    with pytest.raises(ProviderError) as exc_info:
        token_command.resolve_helper_command(
            bad_command,
            env={"HOME": tmp_path.as_posix(), "PATH": "/usr/bin"},
            execution_os="posix",
            home=tmp_path,
        )
    err = exc_info.value
    assert err.error_kind == "token_command_context_mismatch"
    assert err.transient is False
    message = str(err)
    for private in ("C:\\", "C:/", "alice", "PrivateDir", "topsecret", tmp_path.name):
        assert private not in message


def test_posix_refuses_windows_copilot_extensions_context_fail_closed(tmp_path: Path) -> None:
    with pytest.raises(ProviderError) as exc_info:
        token_command.resolve_helper_command(
            "agent-vault get forge/token",
            env={
                "HOME": tmp_path.as_posix(),
                "COPILOT_EXTENSIONS_CONTEXT": r"C:\Users\alice\.copilot-extensions\cell\install.json",
            },
            execution_os="posix",
            home=tmp_path,
        )
    err = exc_info.value
    assert err.error_kind == "token_command_context_mismatch"
    assert "alice" not in str(err) and "C:\\" not in str(err)


def test_stderr_tail_redacts_windows_and_posix_paths_and_credentials() -> None:
    raw_stderr = (
        r"cat: C:\Users\alice\.agent-vault\current-version: No such file or directory" "\n"
        r'cat: "C:\Users\Alice Smith\.agent-vault\current-version": No such file' "\n"
        r"failed reading \\wsl$\Ubuntu\home\alice\.agent-vault\current-version" "\n"
        "helper /home/alice/.agent-vault/versions/1.0/bin/helper failed\n"
        "helper /mnt/c/Users/alice/.local/bin/agent-vault failed\n"
        'helper "/srv/private project/secret file" failed\n'
        "helper /srv/private-project/credentials failed\n"
        "endpoint https://forge.example/org/repo/pulls/1 failed\n"
        "Authorization: token secret_value_999\n"
    )
    tail = diagnostics.stderr_tail(raw_stderr, "secret_value_999")
    for leaked in (
        "alice", "Alice Smith", "C:\\", "\\\\wsl$", "/home/", "/mnt/c",
        "/srv/", "private project", "private-project", "secret file", "secret_value_999",
    ):
        assert leaked not in tail
    assert "<path>" in tail
    assert "https://forge.example/org/repo/pulls/1" in tail
    assert "Authorization: ***" in tail


def test_posix_preserves_quoted_spaced_windows_paths_and_unquoted_var_expansion(
    tmp_path: Path,
) -> None:
    spaced_home = tmp_path / "wsl user"
    root, _helper = _write_synthetic_posix_runtime(spaced_home, app="agent-vault", version="4.0.0", footprint="legacy")
    cmd = (
        'v=$(cat "C:\\Users\\O\'Connor\\.agent-vault\\current-version") && '
        "C:/Users/alice/.agent-vault/versions/$v/Scripts/agent-vault.exe get --entry scoped/id"
    )
    resolved, _env = token_command.resolve_helper_command(
        cmd,
        env={"HOME": "/home/wsl-user", "PATH": "/usr/bin"},
        execution_os="posix",
        home=spaced_home,
    )
    assert "O'Connor" not in resolved and "C:\\" not in resolved and "C:/" not in resolved
    assert f'"{root.as_posix()}/current-version"' in resolved
    # Literal prefix is safely quoted while $v remains expandable (double-quoted, not inside single quotes).
    assert '"$v"' in resolved
    assert "'$v'" not in resolved
    assert "get --entry scoped/id" in resolved


def test_create_pr_preflight_refuses_before_push_on_mismatched_wsl_helper(
    pr_repo: tuple[cfg.Config, str, Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, wid, wt, remote = pr_repo
    mismatched_cmd = r'cat "C:\Users\alice\.agent-vault\current-version" && echo never-runs'
    config = replace(config, repos={
        config.repo_name: replace(
            config.default_repo,
            pr=replace(
                config.default_repo.pr,
                provider="gitea",
                api_base="https://forge.example/gitea",
                auto_open=True,
                token_command=mismatched_cmd,
            ),
        ),
    })
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: config)
    monkeypatch.setattr(git_ops, "remote_slug", lambda *a, **k: "example/repo")
    # Simulate POSIX/WSL execution environment with no matching local agent-vault slot.
    empty_home = wt.parent / "empty-wsl-home"
    empty_home.mkdir()
    real_resolve = token_command.resolve_helper_command
    monkeypatch.setattr(
        token_command,
        "resolve_helper_command",
        lambda cmd, **kw: real_resolve(
            cmd, env={"HOME": empty_home.as_posix()}, execution_os="posix", home=empty_home,
        ),
    )

    pushed_calls: list[Any] = []
    monkeypatch.setattr(pr_publish, "push_checked", lambda *a, **k: pushed_calls.append((a, k)))

    result = pr_ops.create_pr(wid, config, title="Delegated WSL feature", open_pr=True)
    assert result["success"] is False
    assert "Windows-form" in result["error"]
    assert "alice" not in result["error"] and "C:\\" not in result["error"]
    # Refused BEFORE pushing or creating any remote branch / publishing record.
    assert not pushed_calls
    remote_branches = git_ops.git("--git-dir", str(remote), "for-each-ref", "--format=%(refname:short)", "refs/heads").stdout.splitlines()
    assert remote_branches == [config.default_repo.default_branch]
    rec = tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml")
    assert rec.prs == []


def test_create_pr_succeeds_when_delegated_windows_helper_resolves_in_posix_env(
    pr_repo: tuple[cfg.Config, str, Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    config, wid, wt, _remote = pr_repo
    posix_home = tmp_path / "wsl-home"
    root, _helper = _write_synthetic_posix_runtime(posix_home, app="agent-vault", version="1.2.3", footprint="legacy")
    # Synthetic credential helper executed via the current Python interpreter after path resolution.
    windows_cmd = r'cat "C:\Users\alice\.agent-vault\current-version"'
    config = replace(config, repos={
        config.repo_name: replace(
            config.default_repo,
            pr=replace(
                config.default_repo.pr,
                provider="gitea",
                api_base="https://forge.example/gitea",
                auto_open=True,
                token_command=windows_cmd,
            ),
        ),
    })
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: config)
    monkeypatch.setattr(git_ops, "remote_slug", lambda *a, **k: "example/repo")

    real_resolve = token_command.resolve_helper_command
    resolved_commands: list[str] = []

    def resolve_as_wsl(cmd: str, **kw: Any) -> tuple[str, dict[str, str]]:
        res_cmd, res_env = real_resolve(
            cmd,
            env={"HOME": posix_home.as_posix(), "AGENT_VAULT_HOME": r"C:\Users\alice\.agent-vault"},
            execution_os="posix",
            home=posix_home,
        )
        resolved_commands.append(res_cmd)
        return res_cmd, res_env

    monkeypatch.setattr(token_command, "resolve_helper_command", resolve_as_wsl)

    helper_calls = 0

    def fake_subprocess_run(cmd: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal helper_calls
        if isinstance(cmd, str) and f"{root.as_posix()}/current-version" in cmd:
            helper_calls += 1
            assert helper_calls == 1, "preflighted token must be reused without re-running helper"
            assert "AGENT_VAULT_HOME" not in kwargs.get("env", {})
            # Read the actual resolved local marker file to verify end-to-end resolution.
            ver = (root / "current-version").read_text(encoding="utf-8").strip()
            return subprocess.CompletedProcess(cmd, 0, f"scoped-token-{ver}\n", "")
        return real_subprocess_run(cmd, **kwargs)

    real_subprocess_run = subprocess.run
    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)

    observed_tokens: list[str | None] = []

    def _create_pull(scope: Any, *, token: str | None = None) -> providers.PullResult:
        observed_tokens.append(token)
        return providers.PullResult(
            url="https://forge.example/gitea/example/repo/pulls/77",
            number=77,
            state="open",
            head_sha=git_ops.git("rev-parse", "HEAD", cwd=str(wt)).stdout.strip(),
        )

    controlled_provider = SimpleNamespace(
        name="gitea",
        authority_endpoint=lambda api_base="": (api_base or "").rstrip("/"),
        create_pull=_create_pull,
        observe_head=lambda repo, number, **kw: providers.PullResult(
            url="https://forge.example/gitea/example/repo/pulls/77",
            number=77,
            state="open",
            head_sha=git_ops.git("rev-parse", "HEAD", cwd=str(wt)).stdout.strip(),
            observed_at="2026-12-25T12:00:00Z",
        ),
        get_repo_policy=lambda *a, **k: SimpleNamespace(supported=False),
    )
    monkeypatch.setattr(providers, "get_provider", lambda _name: controlled_provider)

    result = pr_ops.create_pr(wid, config, title="Delegated WSL feature", open_pr=True)
    assert result["success"] is True, result
    assert result["pr_opened"] is True
    assert result["number"] == 77
    assert observed_tokens == ["scoped-token-1.2.3"]
    assert helper_calls == 1
    assert resolved_commands and f"{root.as_posix()}/current-version" in resolved_commands[0]
