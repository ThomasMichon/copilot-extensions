"""Verify harness_onboarding preserves subprocess stderr when onboarding_policy fails."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from worktree_manager import harness_onboarding as onboarding


def test_onboarding_policy_failure_preserves_subprocess_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert "worktree_manager.onboarding_policy" in argv
        return subprocess.CompletedProcess(
            argv,
            1,
            "",
            "Traceback:\nModuleNotFoundError: No module named 'configuration_context.footprint'\n",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(ValueError) as exc_info:
        onboarding._resolve_activation_policy(
            "agent-index", tmp_path / "root", "control", tmp_path / "anchor", None, "host-a",
        )
    message = str(exc_info.value)
    assert "agent-index activation policy could not be resolved (exit 1)" in message
    assert "No module named 'configuration_context.footprint'" in message


def test_onboarding_policy_failure_falls_back_to_stdout_and_truncates_long_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_stdout = "x" * 1500 + "TAIL_MARKER"

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 2, long_stdout, ""),
    )

    with pytest.raises(ValueError) as exc_info:
        onboarding._resolve_activation_policy(
            "agent-vault", tmp_path / "root", "control", tmp_path / "anchor", None, "host-a",
        )
    message = str(exc_info.value)
    assert "agent-vault activation policy could not be resolved (exit 2)" in message
    assert message.endswith("TAIL_MARKER")
    assert len(message) < 1150
