"""Regression tests for Python-free portable receiving-policy snapshots in driver-exec (#17851)."""

from __future__ import annotations

import base64
import json
import subprocess
from types import SimpleNamespace
from typing import Any, cast

import pytest
from repository_policy.receiving_snapshot import SNAPSHOT_HEADER

from agent_containers import hosting_policy
from agent_containers.resolver import AGENT_CONTAINERS_EXEC_POLICY_CONTEXT_ENV, LiveExecTarget


@pytest.mark.parametrize("allowed", [True, False])
def test_exec_hosting_evaluates_python_free_shell_snapshot(
    monkeypatch: pytest.MonkeyPatch, allowed: bool,
) -> None:
    peer_context = json.dumps({
        "schema": "agent-bridge.receiving-policy",
        "version": 1,
        "marketplaceId": "selected",
    })
    monkeypatch.setenv(AGENT_CONTAINERS_EXEC_POLICY_CONTEXT_ENV, peer_context)
    monkeypatch.delenv("AGENT_CONTAINERS_EXEC_SUBDIR", raising=False)
    monkeypatch.setattr("agent_containers.config._installation_owner", lambda: None)

    yaml_bytes = f"expose_agent: {str(allowed).lower()}\n".encode()
    snapshot = "\n".join([
        SNAPSHOT_HEADER,
        "ENC base64",
        "ROOT_BEGIN",
        base64.b64encode(b"/workspaces/repo").decode("ascii"),
        "ROOT_END",
        "FILE_BEGIN .copilot-extensions/agent-worktrees/config.yaml",
        base64.b64encode(yaml_bytes).decode("ascii"),
        "FILE_END .copilot-extensions/agent-worktrees/config.yaml",
        "END",
        "",
    ])
    seen: list[tuple[str, str | None]] = []

    def fake_run(
        _tgt: Any, command: str, *, input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        seen.append((command, input_text))
        assert SNAPSHOT_HEADER in command
        assert input_text is not None
        return subprocess.CompletedProcess(["docker"], 0, stdout=snapshot, stderr="")

    monkeypatch.setattr(hosting_policy, "_run", fake_run)
    exec_target = cast(
        LiveExecTarget,
        SimpleNamespace(
            container_id="c-slim",
            user="vscode",
            workspace_folder="/workspaces/repo",
            fleet=SimpleNamespace(driver="example-driver"),
            actual_profile="standard",
        ),
    )
    if allowed:
        assert hosting_policy.require_exec_hosting(exec_target) is True
    else:
        with pytest.raises(RuntimeError, match="expose_agent: false"):
            hosting_policy.require_exec_hosting(exec_target)
    assert len(seen) == 1


def test_run_discards_partial_snapshot_stdout_on_late_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    encoded_secret = base64.b64encode(b"expose_agent: true\n# SECRET_MARKER\n").decode("ascii")
    partial = "\n".join([
        SNAPSHOT_HEADER,
        "ENC base64",
        "ROOT_BEGIN",
        base64.b64encode(b"/workspaces/repo").decode("ascii"),
        "ROOT_END",
        "FILE_BEGIN .copilot-extensions/agent-worktrees/config.yaml",
        encoded_secret,
        "FILE_END .copilot-extensions/agent-worktrees/config.yaml",
        "ERR symlink_unsupported .copilot-extensions/agent-worktrees/marketplaces/selected/config.yaml",
    ])
    monkeypatch.setattr(
        "agent_containers.runtime_drivers.run_routed",
        lambda *_a, **_kw: subprocess.CompletedProcess(["docker"], 3, stdout=partial, stderr=""),
    )
    exec_target = cast(
        LiveExecTarget,
        SimpleNamespace(
            container_id="c-slim",
            user="vscode",
            workspace_folder="/workspaces/repo",
            fleet=SimpleNamespace(driver="example-driver"),
            actual_profile="standard",
        ),
    )
    with pytest.raises(RuntimeError, match="symlink_unsupported") as exc_info:
        hosting_policy._run(exec_target, "true", input_text="payload")
    assert encoded_secret not in str(exc_info.value)
    assert SNAPSHOT_HEADER not in str(exc_info.value)

