"""Regression tests for SSH dependency-budget forwarding in update_runtime (#2445)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import update_runtime, update_runtime_plan


@pytest.mark.parametrize(
    ("raw_budget", "expected_timeout"),
    [
        (None, 3600.0),
        ("", 3600.0),
        ("invalid", 3600.0),
        ("0", 3600.0),
        ("7201", 3600.0),
        ("300", 330.0),
        ("3600", 3630.0),
        ("7200", 7230.0),
    ],
)
def test_execute_runtime_step_aligns_outer_timeout_without_breaking_old_ssh_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raw_budget: str | None,
    expected_timeout: float,
) -> None:
    artifact = tmp_path / "agent-ssh-payload"
    script = artifact / "scripts" / "maintain-driver-dependencies.py"
    script.parent.mkdir(parents=True)
    script.write_text("# AGENT_SSH_DRIVER_DEPENDENCIES_BUDGET_SEC\n", encoding="utf-8")
    project = tmp_path / "repo"
    project.mkdir()

    env: dict[str, str] = {}
    if raw_budget is not None:
        env["AGENT_SSH_DRIVER_DEPENDENCIES_BUDGET_SEC"] = raw_budget

    step = update_runtime_plan.RuntimeUpdateStep(
        name="agent-ssh",
        phase="reconcile",
        payload=artifact,
        environment=env,
        required=True,
        project_root=project,
        repository_contexts=(project,),
    )

    observed: dict[str, Any] = {}

    def _run_owned(
        argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float, **_kwargs: Any,
    ) -> SimpleNamespace:
        observed["argv"] = list(argv)
        observed["env"] = dict(env)
        observed["timeout"] = timeout
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({
                "schema": "agent-ssh.driver-result",
                "version": 1,
                "state": "ready",
                "detail": "ok",
            }),
        )

    monkeypatch.setattr(update_runtime, "_execute_runtime_installer_step", lambda _step: "SKIPPED (current)")
    monkeypatch.setattr("agent_procutil.owned_process.run_caller_owned", _run_owned)

    status = update_runtime._execute_runtime_step(step)
    assert status == "SKIPPED (current)"
    assert observed["timeout"] == expected_timeout
    # Never inject --budget-seconds into argv so older SSH runtimes never exit 2 without JSON.
    assert "--budget-seconds" not in observed["argv"]
    if raw_budget is not None:
        assert observed["env"]["AGENT_SSH_DRIVER_DEPENDENCIES_BUDGET_SEC"] == raw_budget


def test_execute_runtime_step_refuses_budget_for_legacy_ssh_payload_without_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = tmp_path / "legacy-ssh-payload"
    script = artifact / "scripts" / "maintain-driver-dependencies.py"
    script.parent.mkdir(parents=True)
    script.write_text("# legacy script without budget support\n", encoding="utf-8")
    project = tmp_path / "repo"
    project.mkdir()

    step = update_runtime_plan.RuntimeUpdateStep(
        name="agent-ssh",
        phase="reconcile",
        payload=artifact,
        environment={"AGENT_SSH_DRIVER_DEPENDENCIES_BUDGET_SEC": "60"},
        required=True,
        project_root=project,
        repository_contexts=(project,),
    )
    called: list[Any] = []
    monkeypatch.setattr(update_runtime, "_execute_runtime_installer_step", lambda _step: "SKIPPED (current)")
    monkeypatch.setattr(
        "agent_procutil.owned_process.run_caller_owned",
        lambda *args, **kwargs: called.append((args, kwargs)),
    )

    status = update_runtime._execute_runtime_step(step)
    assert "does not support AGENT_SSH_DRIVER_DEPENDENCIES_BUDGET_SEC" in status
    assert called == []
