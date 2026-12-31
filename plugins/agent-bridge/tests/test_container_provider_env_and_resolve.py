"""Tests for container provider_environment forwarding, --help caching, and single-pass namespace resolution."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from agent_bridge import session_lifecycle_cli
from agent_bridge.agent_registry import AgentResolver, NamespaceResolver
from agent_bridge.agent_registry_namespace import CliNamespaceResolver
from agent_bridge.container_fleet_context import container_fleet_context
from agent_bridge.core_v2.transport_builder import build_venue_transport
from agent_bridge.hosting_policy import resolve_namespace_with_plugins
from agent_bridge.session_start_models import StartSessionRequest
from agent_bridge.transport import PluginRef, SpawnTarget, prepare_command_launch


def _driver_exec_target(provider_env: dict[str, str | None] | None = None) -> SpawnTarget:
    runtime_proxy: dict[str, Any] = {
        "version": 1,
        "execution_runtime": "driver:example/fleet@abc123",
        "provider_command": [sys.executable, "-m", "agent_containers"],
    }
    if provider_env is not None:
        runtime_proxy["provider_environment"] = provider_env
    return SpawnTarget(
        type="command",
        user="vscode",
        cwd="/workspaces/example",
        spawn_command=[sys.executable, "-m", "agent_containers", "exec", "--stdio", "example-1"],
        venue={
            "provider": "agent-containers",
            "target_id": "container:example-1",
            "instance_id": "0123456789ab",
            "fleet": "example",
            "driver": "example-driver",
            "workspace_folder": "/workspaces/example",
            "transport": "driver-exec",
            "security_profile": "trusted",
            "effective_security_profile": "trusted",
            "capabilities": {"session_host": False, "driver_exec_subdir": True},
            "portable_receiving_policy": {"version": 1},
            "runtime_proxy": runtime_proxy,
        },
    )


@pytest.mark.asyncio
async def test_prepare_command_launch_forwards_container_provider_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_CONTAINERS_STATE_DIR", "/stale/state")
    monkeypatch.setenv("PYTHONPATH", "/stale/pythonpath")
    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())
    monkeypatch.setattr("agent_bridge.portable_policy.selected_context", lambda: '{"schema":"agent-bridge.receiving-policy","version":1,"marketplaceId":"test"}')
    monkeypatch.setattr("agent_bridge.venue_plugins.prepare_driver_exec_plugins", AsyncMock(return_value=[]))

    target = _driver_exec_target({
        "AGENT_CONTAINERS_HOME": "/apps/agent-containers",
        "AGENT_CONTAINERS_STATE_DIR": None,
        "AGENT_CONTAINERS_CONFIG": None,
        "AGENT_CONTAINERS_DRIVERS_DIR": "/apps/agent-containers/drivers.d",
        "AGENT_CONTAINERS_PAYLOAD_ROOT": None,
        "COPILOT_EXTENSIONS_CONTEXT": None,
    })

    _args, env = await prepare_command_launch(target)

    assert env["AGENT_CONTAINERS_HOME"] == "/apps/agent-containers"
    assert env["AGENT_CONTAINERS_DRIVERS_DIR"] == "/apps/agent-containers/drivers.d"
    assert "AGENT_CONTAINERS_STATE_DIR" not in env
    assert "PYTHONPATH" not in env


@pytest.mark.asyncio
async def test_prepare_command_launch_rejects_invalid_provider_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())
    target = _driver_exec_target({"AGENT_CONTAINERS_HOME": "/bad\x00path"})

    with pytest.raises(RuntimeError, match="Invalid bound runtime proxy installation environment"):
        await prepare_command_launch(target)


def test_core_v2_transport_builder_forwards_container_provider_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_CONTAINERS_STATE_DIR", "/inherited/state")
    monkeypatch.setenv("AGENT_CONTAINERS_CONFIG", "/inherited/config.yaml")
    monkeypatch.setenv("PYTHONPATH", "/inherited/pythonpath")
    monkeypatch.setenv("PYTHONHOME", "/inherited/pythonhome")
    monkeypatch.setattr(
        "agent_bridge.core_v2.transport_builder.supports_core_v2_target",
        lambda _target: True,
    )
    monkeypatch.setattr(
        "agent_bridge.portable_policy.selected_context",
        lambda: '{"schema":"agent-bridge.receiving-policy","version":1,"marketplaceId":"test"}',
    )
    target = _driver_exec_target({
        "AGENT_CONTAINERS_HOME": "/apps/agent-containers",
        "AGENT_CONTAINERS_STATE_DIR": None,
        "AGENT_CONTAINERS_CONFIG": None,
        "AGENT_CONTAINERS_DRIVERS_DIR": None,
        "AGENT_CONTAINERS_PAYLOAD_ROOT": None,
        "COPILOT_EXTENSIONS_CONTEXT": None,
    })
    transport = build_venue_transport(
        "sess-1",
        {"cwd": "/tmp", "target": json.loads(target.to_json()), "env_overrides": {"AGENT_CONTAINERS_STATE_DIR": "/stale"}},
    )
    final_env = transport._subprocess_env({"AGENT_CONTAINERS_CONFIG": "/caller-stale"})  # type: ignore[attr-defined]
    assert final_env["AGENT_CONTAINERS_HOME"] == "/apps/agent-containers"
    assert "AGENT_CONTAINERS_STATE_DIR" not in final_env
    assert "AGENT_CONTAINERS_CONFIG" not in final_env
    assert "PYTHONPATH" not in final_env
    assert "PYTHONHOME" not in final_env


@pytest.mark.asyncio
async def test_container_help_qualification_is_cached_across_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".git").mkdir()
    owner = tmp_path / "owner.py"
    owner.write_text(f"print({str(tmp_path)!r})\n")
    monkeypatch.setattr(session_lifecycle_cli, "_agent_worktrees_launch_prefix", lambda: [sys.executable, str(owner)])

    trace = tmp_path / "calls.jsonl"
    provider_py = tmp_path / "provider.py"
    provider_py.write_text(
        f"import json, sys\n"
        f"with open({str(trace)!r}, 'a') as f: print(json.dumps(sys.argv[1:]), file=f)\n"
        "print('  --fleet-repository PATH' if sys.argv[1:] == ['--help'] else json.dumps(sys.argv[1:]))\n"
    )
    provider = CliNamespaceResolver("container", "example", command=[sys.executable, str(provider_py)])
    request = StartSessionRequest(agent="container:one", sender_repo="controller")

    async with container_fleet_context("container:one", request):
        await provider._run(["namespace-resolve", "one"])
    async with container_fleet_context("container:one", request):
        await provider._run(["namespace-resolve", "one"])

    calls = [json.loads(line) for line in trace.read_text().splitlines()]
    assert calls.count(["--help"]) == 1


@pytest.mark.asyncio
async def test_resolve_namespace_with_plugins_avoids_redundant_calls_for_container_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve_calls = 0
    hosting_calls = 0
    target_repo_calls = 0

    async def fake_resolve(name: str) -> SpawnTarget:
        nonlocal resolve_calls
        resolve_calls += 1
        return SpawnTarget(
            type="command",
            spawn_command=["agent-containers", "exec", "--stdio", name],
            venue={
                "provider": "agent-containers",
                "transport": "driver-exec",
                "security_profile": "trusted",
                "effective_security_profile": "trusted",
                "repo": "example-repo",
            },
        )

    async def fake_target_repo(name: str) -> str | None:
        nonlocal target_repo_calls
        target_repo_calls += 1
        return "example-repo"

    async def fake_hosting(target: SpawnTarget) -> None:
        nonlocal hosting_calls
        hosting_calls += 1

    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", fake_hosting)
    monkeypatch.setattr(
        "agent_bridge.related_plugins.related_plugins_for_repo",
        lambda repo: [PluginRef(source="demo@market", enable=True)] if repo == "example-repo" else [],
    )
    owner = AgentResolver({}, {})
    resolver = SimpleNamespace(prefix="container", resolve=fake_resolve, target_repo=fake_target_repo)

    target = await resolve_namespace_with_plugins(owner, cast(NamespaceResolver, resolver), "example-1")

    assert resolve_calls == 1
    assert hosting_calls == 1
    assert target_repo_calls == 0
    assert target.venue is not None
    assert target.venue["related_plugins"] == [{"source": "demo@market", "enable": True}]
