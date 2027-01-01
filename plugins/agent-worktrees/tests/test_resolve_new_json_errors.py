"""Regression tests for structured JSON error envelopes in ``resolve --new --json``."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, cast

import pytest
from agent_procutil.owned_process import OwnedCleanupError

from agent_worktrees import creation_failures, resolve_cli
from agent_worktrees.git_errors import GitError


def _fake_config(tmp_path: Path) -> Any:
    anchor = tmp_path / "anchor"
    anchor.mkdir(exist_ok=True)
    wt_root = tmp_path / "worktrees"
    wt_root.mkdir(exist_ok=True)
    repo = SimpleNamespace(
        name="example-repo",
        anchor=str(anchor),
        worktree_root=str(wt_root),
        remote="origin",
        default_branch="main",
    )
    return SimpleNamespace(repo_name="example-repo", default_repo=repo)


def _stub_new_resolve(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, exc: BaseException,
) -> argparse.Namespace:
    from test_resolve_seed_delivery import _args

    resolver_args = cast(Callable[..., argparse.Namespace], _args)
    config = _fake_config(tmp_path)
    monkeypatch.setattr(resolve_cli.ResolveCommandState, "load_config", lambda self: config)
    monkeypatch.setattr(resolve_cli, "_select_target", lambda state, c: (c, True))
    monkeypatch.setattr(resolve_cli, "_validate_profile_assignment_config", lambda c: None)
    monkeypatch.setattr(resolve_cli, "_resolve_profile", lambda c, a: None)

    def _boom(*_a: Any, **_k: Any) -> dict[str, object]:
        raise exc

    monkeypatch.setattr(resolve_cli, "_create_worktree_core", _boom)
    return resolver_args(new_worktree=True, worktree_id=None, json=True)


def test_resolve_new_json_emits_sanitized_json_for_git_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    exc = GitError(
        [
            "git", "-C", str(tmp_path), "-c", "core.longpaths=true",
            "worktree", "add", "https://user:secret-url-pass@example.com/repo.git",
        ],
        128,
        "fatal: cannot create worktree TOKEN=leaked-token https://u:pw@example.com/r",
    )
    args = _stub_new_resolve(monkeypatch, tmp_path, exc)
    rc = resolve_cli.cmd_resolve(args)
    assert rc == 1
    payload = json.loads(capfd.readouterr().out)
    message = payload["error"]
    assert "Worktree creation failed" in message
    assert "git worktree failed (exit 128)" in message
    assert "cannot create worktree" in message
    assert "secret-url-pass" not in message
    assert "leaked-token" not in message
    assert "u:pw@" not in message
    assert "core.longpaths" not in message


def test_resolve_new_json_preserves_error_line_after_unquoted_and_multiline_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("EXAMPLE_MULTILINE_SECRET", "env-line-one\nenv-line-two")
    exc = GitError(
        ["git", "worktree", "add", str(tmp_path / "wt")],
        128,
        (
            "TOKEN=synthetic-token\n"
            'PASSWORD="quoted-secret-one\nquoted-secret-two"\n'
            "env-line-one\nenv-line-two\n"
            "fatal: cannot create worktree"
        ),
    )
    args = _stub_new_resolve(monkeypatch, tmp_path, exc)
    rc = resolve_cli.cmd_resolve(args)
    assert rc == 1
    payload = json.loads(capfd.readouterr().out)
    message = payload["error"]
    assert "git worktree failed (exit 128)" in message
    assert "fatal: cannot create worktree" in message
    for secret in (
        "synthetic-token",
        "quoted-secret-one",
        "quoted-secret-two",
        "env-line-one",
        "env-line-two",
    ):
        assert secret not in message
    assert "[REDACTED]" in message


def test_resolve_new_json_preserves_trailing_fatal_after_long_git_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    warnings = "\n".join(
        f"warning: long checkout status message line {i} " + ("w" * 30)
        for i in range(15)
    )
    exc = GitError(
        ["git", "worktree", "add", str(tmp_path / "wt")],
        128,
        warnings + "\nfatal: worktree destination already exists",
    )
    args = _stub_new_resolve(monkeypatch, tmp_path, exc)
    rc = resolve_cli.cmd_resolve(args)
    assert rc == 1
    payload = json.loads(capfd.readouterr().out)
    message = payload["error"]
    assert "git worktree failed (exit 128)" in message
    assert "warning: long checkout status message line 0" in message
    assert " ... " in message
    assert "fatal: worktree destination already exists" in message
    assert len(message) < 400


def test_resolve_new_json_redacts_unterminated_quotes_and_multiline_env_assignments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("EXAMPLE_MULTILINE_TOKEN", "alpha-line\nbeta-line")

    unterminated = GitError(
        ["git", "worktree", "add", str(tmp_path / "wt")],
        128,
        'TOKEN="unclosed-first\nunclosed-second\nfatal: trailing',
    )
    args = _stub_new_resolve(monkeypatch, tmp_path, unterminated)
    assert resolve_cli.cmd_resolve(args) == 1
    msg1 = json.loads(capfd.readouterr().out)["error"]
    assert "unclosed-first" not in msg1
    assert "unclosed-second" not in msg1
    assert "[REDACTED]" in msg1

    for raw_bs in ('TOKEN="bs-first\nbs-second\\', "TOKEN='bs-first\nbs-second\\"):
        trailing_bs = GitError(
            ["git", "worktree", "add", str(tmp_path / "wt")],
            128,
            raw_bs,
        )
        args_bs = _stub_new_resolve(monkeypatch, tmp_path, trailing_bs)
        assert resolve_cli.cmd_resolve(args_bs) == 1
        msg_bs = json.loads(capfd.readouterr().out)["error"]
        assert "bs-first" not in msg_bs
        assert "bs-second" not in msg_bs
        assert "[REDACTED]" in msg_bs

    assigned = GitError(
        ["git", "worktree", "add", str(tmp_path / "wt")],
        128,
        "EXAMPLE_MULTILINE_TOKEN=alpha-line\nbeta-line\nfatal: failed",
    )
    args2 = _stub_new_resolve(monkeypatch, tmp_path, assigned)
    assert resolve_cli.cmd_resolve(args2) == 1
    msg2 = json.loads(capfd.readouterr().out)["error"]
    assert "alpha-line" not in msg2
    assert "beta-line" not in msg2
    assert "[REDACTED]" in msg2
    assert "fatal: failed" in msg2


def test_resolve_new_json_redacts_escaped_newline_quotes_and_wrapped_env_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("EXAMPLE_SECRET", "synthetic-alpha synthetic-beta")
    monkeypatch.setenv("EXAMPLE_NBSP_TOKEN", "nbsp-alpha\u00a0nbsp-beta")
    exc = GitError(
        ["git", "worktree", "add", str(tmp_path / "wt")],
        128,
        (
            'TOKEN="double-first\\\ndouble-second"\n'
            "PASSWORD='single-first\\\nsingle-second'\n"
            "synthetic-alpha\nsynthetic-beta\n"
            "nbsp-alpha\u00a0nbsp-beta\n"
            "fatal: worktree lock busy"
        ),
    )
    args = _stub_new_resolve(monkeypatch, tmp_path, exc)
    assert resolve_cli.cmd_resolve(args) == 1
    message = json.loads(capfd.readouterr().out)["error"]
    for secret in (
        "double-first", "double-second", "single-first", "single-second",
        "synthetic-alpha", "synthetic-beta", "nbsp-alpha", "nbsp-beta",
    ):
        assert secret not in message
    assert "[REDACTED]" in message
    assert "fatal: worktree lock busy" in message


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (OSError(13, "Permission denied"), "PermissionError: Permission denied"),
        (subprocess.TimeoutExpired(["git", "fetch", "secret-arg"], 30), "subprocess timed out"),
        (subprocess.CalledProcessError(2, ["git", "status", "secret-arg"]), "subprocess failed (exit 2)"),
    ],
)
def test_resolve_new_json_emits_bounded_json_for_os_and_subprocess_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    exc: Exception,
    expected: str,
) -> None:
    args = _stub_new_resolve(monkeypatch, tmp_path, exc)
    rc = resolve_cli.cmd_resolve(args)
    assert rc == 1
    payload = json.loads(capfd.readouterr().out)
    assert expected in payload["error"]
    assert "secret-arg" not in payload["error"]


def test_resolve_new_json_reraises_owned_cleanup_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = _stub_new_resolve(monkeypatch, tmp_path, OwnedCleanupError(None, phase="create"))
    with pytest.raises(OwnedCleanupError):
        resolve_cli.cmd_resolve(args)


def test_launch_seed_staging_failure_places_recovery_before_bounded_cause() -> None:
    long_path = "/tmp/" + ("deep-segment/" * 60) + "calm-bolt-1234"
    record = SimpleNamespace(
        worktree_id="calm-bolt-1234",
        worktree_path=long_path,
        branch="worktree/calm-bolt-1234",
        repo="example-repo",
    )
    huge_git_error = GitError(
        ["git", "worktree", "add", "https://u:topsecret@example.com/repo.git"],
        128,
        "TOKEN=secret-value " + "x" * 2000,
    )
    failure = creation_failures.LaunchSeedStagingFailure(record, "seed-1", huge_git_error)
    message = str(failure)
    recovery_idx = message.index("Do not retry --new; recover this existing --worktree-id calm-bolt-1234")
    path_idx = message.index("(path: ")
    cause_idx = message.index("Cause: ")
    assert recovery_idx < path_idx < cause_idx
    assert recovery_idx < 200
    assert "topsecret" not in message
    assert "secret-value" not in message
    assert len(message) < 800
    assert failure.payload()["worktree"]["path"] == long_path
    assert failure.payload()["recovery"]["repeat_new"] is False
