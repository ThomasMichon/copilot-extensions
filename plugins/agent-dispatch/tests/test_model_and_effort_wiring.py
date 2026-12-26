"""Tests for per-lane model and reasoning_effort wiring across registrar, CLI, and spawn paths."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from agent_dispatch import bridge, bridge_remote, session_acquisition
from agent_dispatch.pr_reviewer_loops import synthesize_pr_service_reviewer_loop
from agent_dispatch.registrar import RegistrarError, load_declaration
from agent_dispatch.registrar_reconcile import declaration_to_spec
from agent_dispatch.registrations import RegistrationError, RegistrationKind, validate_registration
from agent_dispatch.supervise_registration_cli import parse_supervisor_arguments
from agent_dispatch.supervisor_registration import _lane_flags


def test_registrar_body_model_and_effort_round_trip() -> None:
    decl = load_declaration(
        {
            "name": "review-pr",
            "labels": ["review-pr"],
            "repos": "example.com/org/repo",
            "body": {
                "type": "headless",
                "agent": "worker-host",
                "charter": "reviewer-charter",
                "model": "gpt-6.2-sol",
                "reasoning_effort": "high",
            },
        }
    )
    assert decl.body.model == "gpt-6.2-sol"
    assert decl.body.reasoning_effort == "high"

    argv = decl.to_supervise_args()
    assert "--model" in argv
    assert argv[argv.index("--model") + 1] == "gpt-6.2-sol"
    assert "--reasoning-effort" in argv
    assert argv[argv.index("--reasoning-effort") + 1] == "high"

    parsed = parse_supervisor_arguments(argv)
    assert parsed.model == "gpt-6.2-sol"
    assert parsed.reasoning_effort == "high"

    spec = declaration_to_spec(decl)
    assert spec["model"] == "gpt-6.2-sol"
    assert spec["reasoning_effort"] == "high"
    validate_registration(RegistrationKind.SUPERVISED_LANE, spec)

    flags = _lane_flags(spec)
    assert flags[flags.index("--model") + 1] == "gpt-6.2-sol"
    assert flags[flags.index("--reasoning-effort") + 1] == "high"


@pytest.mark.parametrize("field", ["model", "reasoning_effort"])
def test_registrar_and_registration_reject_blank_model_or_effort(field: str) -> None:
    with pytest.raises(RegistrarError):
        load_declaration(
            {
                "name": "lane",
                "labels": ["l1"],
                "body": {"type": "headless", field: "   "},
            }
        )
    with pytest.raises(RegistrationError):
        validate_registration(
            RegistrationKind.SUPERVISED_LANE,
            {"all_repos": True, field: ""},
        )


def test_pr_service_reviewer_loop_preserves_model_and_effort() -> None:
    merged = synthesize_pr_service_reviewer_loop(
        {
            "name": "review-pr",
            "repo": "example.com/org/repo",
            "task_label": "review-pr",
            "pr_service": {"target": "pr-target", "reviewer": "rev-1"},
            "pool": {
                "body": {
                    "type": "headless",
                    "agent": "worker-host",
                    "charter": "reviewer-charter",
                    "model": "gpt-6.2-sol",
                    "reasoning_effort": "high",
                }
            },
        }
    )
    assert merged["pool"]["body"]["model"] == "gpt-6.2-sol"
    assert merged["pool"]["body"]["reasoning_effort"] == "high"


def test_bridge_spawn_worker_passes_model_and_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr(bridge, "_agent_bridge_launch_prefix", lambda: ["agent-bridge"])
    monkeypatch.setattr(bridge, "_resolve_agent_record", lambda *a, **k: {"type": "local"})
    monkeypatch.setattr("agent_dispatch.hosting_policy.require_execution_harness", lambda **k: None)

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, '{"session_id":"s1"}', "")

    monkeypatch.setattr("agent_dispatch.bridge.subprocess.run", fake_run)
    result = bridge.spawn_worker(
        "t1",
        agent="worker-host",
        charter="reviewer",
        model="gpt-6.2-sol",
        reasoning_effort="high",
        worker_id="w1",
        prompt="do review",
        wait=False,
        json_output=True,
    )
    assert result.returncode == 0
    assert seen
    cmd = seen[0]
    assert cmd[cmd.index("--model") + 1] == "gpt-6.2-sol"
    assert cmd[cmd.index("--effort") + 1] == "high"


def test_session_acquisition_passes_model_and_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(session_acquisition, "agent_bridge_launch_prefix", lambda: ["agent-bridge"])
    monkeypatch.setattr("agent_dispatch.session_origin.acquisition", lambda *_a: (None, None))

    def fake_run(cmd: list[str], *, input: str, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append(json.loads(input))
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "version": 1,
                    "target": "worker-host",
                    "mode": "acp",
                    "task_id": "t1",
                    "task_generation": 1,
                    "worktree_id": "wt1",
                    "session_id": "s1",
                    "native_session_id": "n1",
                    "acquired": "created",
                    "delivery_id": "k1:acquire",
                }
            ),
            "",
        )

    monkeypatch.setattr("agent_dispatch.session_acquisition.subprocess.run", fake_run)
    res = session_acquisition.acquire(
        {
            "id": "t1",
            "generation": 1,
            "spawn_reservation_key": "k1",
            "spawn_worktree": "wt1",
            "spawn_worktree_ownership": "created",
            "spawn_allocation_project": "example-project",
            "spawn_worktree_path": "/tmp/wt1",
        },
        mode="acp",
        prompt="review",
        agent="worker-host",
        model="gpt-6.2-sol",
        reasoning_effort="high",
    )
    assert res.returncode == 0
    assert captured[0]["model"] == "gpt-6.2-sol"
    assert captured[0]["effort"] == "high"


def test_bridge_remote_create_session_encodes_model_and_effort_in_copilot_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = bridge_remote.LocalBridgeRemoteClient()
    captured: dict[str, Any] = {}

    def fake_request(
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        timeout: float = 30.0,
        required_protocol: int = 14,
    ) -> dict[str, Any]:
        captured["body"] = body
        captured["required_protocol"] = required_protocol
        return {"session_id": "remote-s1"}

    monkeypatch.setattr(client, "_request", fake_request)
    monkeypatch.setattr(client, "_host_path", lambda host, suffix, **_k: f"/remote/{host}{suffix}")
    client.create_session(
        "remote-host",
        agent="remote-host",
        prompt="review",
        caller_id="w1",
        timeout=60.0,
        charter="reviewer",
        model="gpt-6.2-sol",
        reasoning_effort="high",
    )
    assert captured["required_protocol"] == bridge_remote.REMOTE_SESSION_COPILOT_ARGS_PROTOCOL_VERSION
    assert captured["body"]["copilot_args"] == [
        "--agent",
        "reviewer",
        "--model",
        "gpt-6.2-sol",
        "--reasoning-effort",
        "high",
    ]
