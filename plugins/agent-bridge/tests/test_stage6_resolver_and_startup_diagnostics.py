"""Regression tests for stage-6 resolver diagnostics and startup-flag exit-69 guidance."""

from __future__ import annotations

import argparse
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from agent_bridge import startup_observation as observation
from agent_bridge.local_launch_preparation import LocalLaunchPreparationError, prepare
from agent_bridge.resolver_diagnostics import resolver_failure_detail
from agent_bridge.routes._start_refusals import start_refusal
from agent_bridge.send_outcome import SEND_UNAVAILABLE_EXIT, SendRefused
from agent_bridge.transport import SpawnTarget


@pytest.mark.contract("agent_bridge.transport.resolver_diagnostics")
def test_stderr_only_failure_preserves_head_and_tail_after_progress_noise() -> None:
    progress = "\n".join([
        "Fetching latest from origin for repository...",
        *[
            f"[launch] Synchronizing repository source: still working ({n}s elapsed)"
            for n in range(10, 220, 10)
        ],
        "fatal: worktree path collision on target branch",
    ])
    assert len(progress) > 1000
    detail = resolver_failure_detail("", progress)
    assert len(detail) <= 800
    assert "Fetching latest from origin for repository..." in detail
    assert " ... " in detail
    assert "fatal: worktree path collision on target branch" in detail


@pytest.mark.contract("agent_bridge.transport.resolver_diagnostics")
def test_structured_error_with_long_stderr_preserves_tail_within_budget() -> None:
    stdout = json.dumps(
        {"error": "stage failed: " + "a" * 900, "stage": "worktree", "code": "create_failed"}
    )
    stderr = (
        "Fetching latest from origin for repository...\n"
        + "progress-line " * 80
        + "\nRuntimeError: trailing root cause"
    )
    detail = resolver_failure_detail(stdout, stderr)
    assert len(detail) < 1400
    assert "Fetching latest from origin" in detail
    assert "RuntimeError: trailing root cause" in detail


@pytest.mark.contract("agent_bridge.transport.resolver_diagnostics")
def test_oversized_stderr_emits_omission_notice_without_leaking_secret_tail() -> None:
    oversized = "TOKEN=" + ("s" * 70000) + " trailing-secret-fragment"
    detail = resolver_failure_detail("", oversized)
    assert "trailing-secret-fragment" not in detail
    assert "ssssss" not in detail
    assert "exceeded diagnostic size limit" in detail


@pytest.mark.contract("agent_bridge.transport.resolver_diagnostics")
def test_unquoted_credential_line_redaction_preserves_subsequent_error_line() -> None:
    stderr = "TOKEN=leaked-session-token\nfatal: worktree index locked"
    detail = resolver_failure_detail("", stderr)
    assert "leaked-session-token" not in detail
    assert "[REDACTED]" in detail
    assert "fatal: worktree index locked" in detail


@pytest.mark.contract("agent_bridge.transport.resolver_diagnostics")
def test_multiline_quoted_and_env_credentials_are_redacted_while_preserving_error() -> None:
    stderr = (
        'TOKEN="first-secret-line\nsecond-secret-line"\n'
        "env-secret-alpha\nenv-secret-beta\n"
        "fatal: worktree creation aborted"
    )
    detail = resolver_failure_detail(
        "",
        stderr,
        environment={"EXAMPLE_MULTILINE_TOKEN": "env-secret-alpha\nenv-secret-beta"},
    )
    for secret in ("first-secret-line", "second-secret-line", "env-secret-alpha", "env-secret-beta"):
        assert secret not in detail
    assert "[REDACTED]" in detail
    assert "fatal: worktree creation aborted" in detail


@pytest.mark.contract("agent_bridge.transport.resolver_diagnostics")
def test_unterminated_quoted_credential_and_multiline_env_assignment_are_redacted() -> None:
    unterminated = 'TOKEN="unclosed-first\nunclosed-second\nfatal: leaked'
    unterminated_detail = resolver_failure_detail("", unterminated)
    assert "unclosed-first" not in unterminated_detail
    assert "unclosed-second" not in unterminated_detail
    assert "[REDACTED]" in unterminated_detail

    for trailing_bs in ('TOKEN="bs-first\nbs-second\\', "TOKEN='bs-first\nbs-second\\"):
        trailing_bs_detail = resolver_failure_detail("", trailing_bs)
        assert "bs-first" not in trailing_bs_detail
        assert "bs-second" not in trailing_bs_detail
        assert "[REDACTED]" in trailing_bs_detail

    assigned = "EXAMPLE_MULTILINE_TOKEN=alpha-line\nbeta-line\nfatal: failed"
    assigned_detail = resolver_failure_detail(
        "",
        assigned,
        environment={"EXAMPLE_MULTILINE_TOKEN": "alpha-line\nbeta-line"},
    )
    assert "alpha-line" not in assigned_detail
    assert "beta-line" not in assigned_detail
    assert "[REDACTED]" in assigned_detail
    assert "fatal: failed" in assigned_detail


@pytest.mark.contract("agent_bridge.transport.resolver_diagnostics")
def test_escaped_newline_quotes_and_wrapped_env_secrets_are_redacted() -> None:
    stderr = (
        'TOKEN="double-first\\\ndouble-second"\n'
        "PASSWORD='single-first\\\nsingle-second'\n"
        "synthetic-alpha\nsynthetic-beta\n"
        "nbsp-alpha\u00a0nbsp-beta\n"
        "fatal: worktree lock busy"
    )
    detail = resolver_failure_detail(
        "",
        stderr,
        environment={
            "EXAMPLE_SECRET": "synthetic-alpha synthetic-beta",
            "EXAMPLE_NBSP_TOKEN": "nbsp-alpha\u00a0nbsp-beta",
        },
    )
    for secret in (
        "double-first", "double-second", "single-first", "single-second",
        "synthetic-alpha", "synthetic-beta", "nbsp-alpha", "nbsp-beta",
    ):
        assert secret not in detail
    assert "[REDACTED]" in detail
    assert "fatal: worktree lock busy" in detail


@pytest.mark.asyncio
@pytest.mark.contract("agent_bridge.transport.resolver_diagnostics")
async def test_local_launch_preparation_maps_stage6_tail_cause_to_typed_422() -> None:
    stderr = (
        "Fetching latest from origin for repository...\n"
        + "\n".join(
            f"[launch] Preparing worktree source: still working ({n}s elapsed)"
            for n in range(10, 200, 10)
        )
        + "\nGitError: fatal: index file locked"
    )
    process = SimpleNamespace(
        returncode=1,
        communicate=AsyncMock(return_value=(b"", stderr.encode())),
    )
    with patch("agent_bridge.transport._agent_worktrees_launch_prefix", return_value=["owner-command"]), \
            patch("agent_bridge.hosting_policy.require_target_hosting", AsyncMock()), \
            patch("asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
        with pytest.raises(LocalLaunchPreparationError) as raised:
            await prepare(SpawnTarget(type="local", project="project"), "sess-1")
    http_exc = start_refusal(
        raised.value, agent_name="project", target_dir=None, log=logging.getLogger("test"),
    )
    assert http_exc.status_code == 422
    assert isinstance(http_exc.detail, dict)
    assert http_exc.detail["code"] == "local_launch_preparation_failed"
    assert http_exc.detail["effect"] == "not_started"
    assert "[stage 6/WORKTREE]" in http_exc.detail["message"]
    assert "GitError: fatal: index file locked" in http_exc.detail["message"]


@pytest.mark.parametrize(
    ("comm", "proc", "expected_flags", "unexpected_flags"),
    [
        (30, None, ("--startup-communication-timeout",), ("--startup-process-timeout",)),
        (None, 300, ("--startup-process-timeout",), ("--startup-communication-timeout",)),
        (30, 300, ("--startup-communication-timeout", "--startup-process-timeout"), ()),
    ],
)
def test_refuse_missing_names_passed_startup_flags_and_exits_69(
    comm: int | None,
    proc: int | None,
    expected_flags: tuple[str, ...],
    unexpected_flags: tuple[str, ...],
) -> None:
    args = argparse.Namespace(
        target="example-repo",
        startup_communication_timeout=comm,
        startup_process_timeout=proc,
    )
    with observation.observing_send(args):
        with pytest.raises(SendRefused) as raised:
            observation.refuse_missing("example-repo")
    refused = raised.value
    assert refused.outcome == "refused_unavailable"
    assert refused.reason == "not_found"
    assert refused.exit_code == SEND_UNAVAILABLE_EXIT == 69
    for flag in expected_flags:
        assert flag in refused.error
    for flag in unexpected_flags:
        assert flag not in refused.error
    assert "existing ordinary hosted session ID" in refused.error


def test_validate_options_and_refuse_live_target_name_passed_startup_flags() -> None:
    args = argparse.Namespace(
        target="sess-1",
        force=True,
        startup_communication_timeout=30,
        startup_process_timeout=None,
    )
    with observation.observing_send(args):
        with pytest.raises(SendRefused) as invalid_opt:
            observation.validate_options(args)
        with pytest.raises(SendRefused) as live_refused:
            observation.refuse_live_target({"session_id": "live-1"}, None, "live-1")
    assert invalid_opt.value.reason == "startup_options"
    assert "--startup-communication-timeout" in invalid_opt.value.error
    assert "--startup-process-timeout" not in invalid_opt.value.error
    assert live_refused.value.reason == "startup_target"
    assert "--startup-communication-timeout" in live_refused.value.error
    assert "existing ordinary hosted session ID" in live_refused.value.error
