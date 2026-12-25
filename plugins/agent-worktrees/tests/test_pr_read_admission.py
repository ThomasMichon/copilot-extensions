"""Typed credential denials must stop before any provider query."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from agent_worktrees import pr_credential_command
from agent_worktrees.providers import github_batch, github_inventory


@pytest.mark.parametrize("enabled", [False, True])
def test_native_read_admission_refusal_does_not_send(
    enabled: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    decision = {
        "protocol": "agent-pull-requests.read-allowance/v1",
        "allowed": False, "reason": "allowance_burst", "retry_at": 2000000000.0,
    }

    def credential(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 2, "", json.dumps(decision))

    def no_query(*_args: object, **_kwargs: object) -> None:
        pytest.fail("native operation attempted a provider query after admission was refused")

    monkeypatch.setattr(pr_credential_command, "run_caller_owned", credential)
    monkeypatch.setattr(github_inventory, "run_cli", no_query)
    monkeypatch.setattr(github_batch, "run_cli", no_query)
    source = pr_credential_command.command_source(
        json.dumps([sys.executable]), read_admission=enabled,
    )
    batch = github_batch.snapshots("fixture/repo", (1,), credential_source=source)
    inventory = github_inventory.inventory("fixture/repo", credential_source=source)
    if enabled:
        assert batch["stop_reason"] == inventory["error"] == "local-admission-deferred"
        assert batch["read_deferral"] == inventory["read_deferral"] == decision
    else:
        assert batch["stop_reason"] == "credential-or-transport-unavailable"
        assert inventory["error"] == "no-query-launched"
        assert "read_deferral" not in batch and "read_deferral" not in inventory
    for envelope in (batch, inventory):
        assert envelope["query_attempts"] == envelope["credential_acquisitions"] == 1
        assert envelope["validated_primary_points"] == 0
