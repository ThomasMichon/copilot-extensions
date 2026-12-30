"""Tests for the container `namespace-*` CLI seam (dotfiles #892 Increment 3b)."""

from __future__ import annotations

import json
import argparse
import subprocess
import types
from typing import Any, cast
from unittest.mock import patch

import pytest
from ssh_manager import SSHConfig

from agent_containers.__main__ import main
from agent_containers.config import ContainersConfig, FleetConfig


@pytest.mark.parametrize("detached", [False, True])
def test_no_plugin_flags_keep_empty_preparation_selection(detached: bool) -> None:
    from agent_containers.copilot_venue import add_copilot_subparser
    from agent_containers.plugin_preparation import prepare_plugins

    parser = argparse.ArgumentParser()
    add_copilot_subparser(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["copilot", "synthetic", *(["--detach"] if detached else [])])
    assert args.stage_plugins == []
    target = types.SimpleNamespace(actual_profile="trusted", workspace_folder="/workspaces/example")
    assert prepare_plugins(
        args, target, run_input=lambda *a, **k: (0, "__VENUE_PLUGINS__{}", ""),
    ) == []


@pytest.mark.parametrize("available", [True, False])
def test_namespace_list_empty_inventory_is_not_a_failed_query(
    capsys: pytest.CaptureFixture[str], available: bool,
) -> None:
    with (
        patch("agent_containers.resolver.load_config", return_value=ContainersConfig()),
        patch(
            "agent_containers.lifecycle._docker",
            return_value=subprocess.CompletedProcess(
                ["docker", "ps"], 0 if available else 1, "", "" if available else "access denied"
            ),
        ) as docker,
    ):
        assert main(["namespace-list"]) == (0 if available else 1)
    captured = capsys.readouterr()
    assert docker.call_count == 1
    assert docker.call_args.args[0][0] == "ps"
    if available:
        assert json.loads(captured.out) == []
        assert captured.err == ""
    else:
        assert captured.out == ""
        assert "docker ps failed: access denied" in captured.err
        assert "daemon is running and accessible" in captured.err


@pytest.mark.parametrize(
    "stderr",
    [
        "error during connect: open //./pipe/docker_engine: The system cannot find the file specified.",
        'error during connect: Get "http://%2F%2F.%2Fpipe%2Fdocker_engine/v1.47/containers/json?all=1": '
        "open //./pipe/docker_engine: The system cannot find the file specified.",
        r"error during connect: open \\.\pipe\docker_engine: The system cannot find the file specified.",
        "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?",
        'error during connect: Get "http://%2Fvar%2Frun%2Fdocker.sock/v1.47/containers/json?all=1": '
        "dial unix /var/run/docker.sock: connect: no such file or directory",
    ],
)
@pytest.mark.parametrize(
    "config",
    [
        ContainersConfig(),
        ContainersConfig(
            fleets={
                "external-cli": FleetConfig(
                    copilot_auth_mode="host-copilot",
                    copilot_cli_account="example_user",
                )
            }
        ),
    ],
    ids=["empty-config", "auth-only-fleet-override"],
)
def test_namespace_list_tolerates_absent_docker_daemon_without_explicit_docker_fleets(
    capsys: pytest.CaptureFixture[str], stderr: str, config: ContainersConfig,
) -> None:
    with (
        patch("agent_containers.resolver.load_config", return_value=config),
        patch(
            "agent_containers.lifecycle._docker",
            return_value=subprocess.CompletedProcess(["docker", "ps"], 1, "", stderr),
        ),
    ):
        assert main(["namespace-list"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == []
    assert captured.err == ""


def test_namespace_list_fails_closed_when_docker_daemon_absent_for_explicit_docker_fleet(
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = ContainersConfig(
        fleets={"web": FleetConfig(image="ubuntu:24.04")},
    )
    stderr = "error during connect: open //./pipe/docker_engine: The system cannot find the file specified."
    with (
        patch("agent_containers.resolver.load_config", return_value=config),
        patch(
            "agent_containers.lifecycle._docker",
            return_value=subprocess.CompletedProcess(["docker", "ps"], 1, "", stderr),
        ),
    ):
        assert main(["namespace-list"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "docker_engine" in captured.err


@pytest.mark.parametrize(
    "stderr",
    [
        "Cannot connect to the Docker daemon at tcp://10.0.0.5:2375. Is the docker daemon running?",
        'error during connect: Get "http://10.0.0.5:2375/v1.47/containers/json?all=1": '
        "dial tcp 10.0.0.5:2375: connect: connection refused",
        "Cannot connect to the Docker daemon at unix:///var/run/docker.sock: permission denied",
        "error during connect: open //./pipe/docker_engine: Access is denied.",
    ],
    ids=["remote-tcp", "remote-http", "unix-permission-denied", "windows-pipe-access-denied"],
)
def test_namespace_list_propagates_remote_and_permission_docker_failures(
    capsys: pytest.CaptureFixture[str], stderr: str,
) -> None:
    with (
        patch("agent_containers.resolver.load_config", return_value=ContainersConfig()),
        patch(
            "agent_containers.lifecycle._docker",
            return_value=subprocess.CompletedProcess(["docker", "ps"], 1, "", stderr),
        ),
    ):
        assert main(["namespace-list"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "docker ps failed:" in captured.err


def test_namespace_list_json(capsys: pytest.CaptureFixture[str]) -> None:
    async def _list_specs(self: object) -> list[dict[str, str]]:
        return [{"name": "example-web-1", "display_name": "example-web-1 (example-web)",
                 "description": "Local dev container", "icon": "container",
                 "state": "running"}]

    with patch("agent_containers.resolver.ContainerResolver.list_specs", _list_specs):
        rc = main(["namespace-list"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)[0]["name"] == "example-web-1"


def test_namespace_resolve_json(capsys: pytest.CaptureFixture[str]) -> None:
    async def _spec(self: object, name: str) -> dict[str, Any]:
        return {
            "type": "command",
            "spawn_command": ["docker", "exec", name],
            "user": "node",
            "venue": {
                "schema_version": 1,
                "provider": "agent-containers",
                "target_id": f"container:{name}",
            },
        }

    with patch("agent_containers.resolver.ContainerResolver.resolve_spec", _spec):
        rc = main(["namespace-resolve", "example-web-1"])
    assert rc == 0
    d = json.loads(capsys.readouterr().out)
    assert d["spawn_command"] == ["docker", "exec", "example-web-1"] and d["user"] == "node"
    assert d["venue"]["target_id"] == "container:example-web-1"


def test_namespace_resolve_not_found_exit3(capsys: pytest.CaptureFixture[str]) -> None:
    async def _spec(self: object, name: str) -> dict[str, Any]:
        raise KeyError(name)

    with patch("agent_containers.resolver.ContainerResolver.resolve_spec", _spec):
        assert main(["namespace-resolve", "nope"]) == 3


def test_namespace_target_repo_is_empty(capsys: pytest.CaptureFixture[str]) -> None:
    with patch("agent_containers.resolver.ContainerResolver.target_repo", return_value=None):
        assert main(["namespace-target-repo", "example-web-1"]) == 0
    assert capsys.readouterr().out.strip() == ""


def test_namespace_target_repo_exposes_provider_owned_selection_identity(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with patch("agent_containers.resolver.ContainerResolver.target_repo", return_value="example/project"):
        assert main(["namespace-target-repo", "synthetic"]) == 0
    assert capsys.readouterr().out.strip() == "example/project"


def test_namespace_resolve_carries_related_sources_over_the_process_boundary(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with patch("agent_containers.resolver.ContainerResolver.resolve_spec", return_value={
        "type": "command", "spawn_command": ["provider"], "container": {"name": "synthetic"},
    }):
        assert main(["namespace-resolve", "synthetic", "--stage-plugin", "sample@synthetic"]) == 0
    assert json.loads(capsys.readouterr().out)["container"]["related_plugins"] == [
        {"source": "sample@synthetic", "enable": True},
    ]


def test_namespace_resolve_preserves_disabled_and_literal_sources(capsys: pytest.CaptureFixture[str]) -> None:
    with patch("agent_containers.resolver.ContainerResolver.resolve_spec", return_value={
        "type": "command", "spawn_command": ["provider"], "container": {"name": "synthetic"},
    }):
        assert main([
            "namespace-resolve", "synthetic", "--stage-plugin-disabled", "sample@synthetic",
            "--stage-plugin", "/plain source=false",
            "--stage-plugin-spec", '{"source":"retired@local","allow_missing":true}',
        ]) == 0
    assert json.loads(capsys.readouterr().out)["container"]["related_plugins"] == [
        {"source": "sample@synthetic", "enable": False},
        {"source": "/plain source=false", "enable": True},
        {"source": "retired@local", "enable": True, "allow_missing": True},
    ]


def test_namespace_resolve_stages_related_plugins_on_trusted_driver_exec_venue(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with patch("agent_containers.resolver.ContainerResolver.resolve_spec", return_value={
        "type": "command",
        "spawn_command": ["provider", "exec", "--stdio", "driver-1"],
        "security_profile": "trusted",
        "venue": {
            "transport": "driver-exec",
            "driver": "example-driver",
            "security_profile": "trusted",
            "configured_security_profile": "trusted",
            "observed_security_profile": "trusted",
            "effective_security_profile": "trusted",
        },
    }):
        assert main(["namespace-resolve", "driver-1", "--stage-plugin", "sample@synthetic"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "container" not in payload
    assert payload["venue"]["related_plugins"] == [
        {"source": "sample@synthetic", "enable": True},
    ]


def test_namespace_resolve_refuses_staging_on_restricted_container(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with patch("agent_containers.resolver.ContainerResolver.resolve_spec", return_value={
        "type": "command",
        "spawn_command": ["provider", "exec", "--stdio", "restricted-1"],
        "security_profile": "restricted",
        "venue": {
            "transport": "provider-exec",
            "security_profile": "restricted",
            "configured_security_profile": "restricted",
            "observed_security_profile": "restricted",
            "effective_security_profile": "restricted",
        },
    }):
        assert main(["namespace-resolve", "restricted-1", "--stage-plugin", "sample@synthetic"]) == 1
    assert "Restricted containers cannot receive host plugin projection" in capsys.readouterr().err


def test_namespace_ensure_ready_ok_and_fail(capsys: pytest.CaptureFixture[str]) -> None:
    async def _ok(self: object, name: str) -> None:
        return None

    with patch("agent_containers.resolver.ContainerResolver.ensure_ready", _ok):
        assert main(["namespace-ensure-ready", "example-web-1"]) == 0

    async def _fail(self: object, name: str) -> None:
        raise RuntimeError("not found")

    with patch("agent_containers.resolver.ContainerResolver.ensure_ready", _fail):
        assert main(["namespace-ensure-ready", "example-web-1"]) == 1


def test_namespace_recreate_emits_identity_change(capsys: pytest.CaptureFixture[str]) -> None:
    result = {
        "name": "example-web-1",
        "old_container_id": "a" * 64,
        "new_container_id": "b" * 64,
        "running": True,
        "identity_changed": True,
    }
    with patch(
        "agent_containers.fleet.recreate_member",
        return_value=result,
    ) as recreate:
        assert main([
            "namespace-recreate",
            "example-web-1",
            "--expected-container-id",
            "a" * 64,
        ]) == 0

    assert json.loads(capsys.readouterr().out) == result
    recreate.assert_called_once()


def test_namespace_recreate_reports_post_removal_failure(capsys: pytest.CaptureFixture[str]) -> None:
    from agent_containers.fleet_results import RecreateMemberError

    with patch(
        "agent_containers.fleet.recreate_member",
        side_effect=RecreateMemberError(
            "replacement failed",
            old_container_removed=True,
        ),
    ):
        assert main([
            "namespace-recreate",
            "example-web-1",
            "--expected-container-id",
            "a" * 64,
        ]) == 2

    assert json.loads(capsys.readouterr().out) == {
        "name": "example-web-1",
        "old_container_removed": True,
        "error": "replacement failed",
    }


@pytest.mark.parametrize("wrapper", [False, True])
def test_session_host_prepare_returns_only_env_backed_launch_data(
    capsys: pytest.CaptureFixture[str], wrapper: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_containers.hosting_policy.require_container_hosting", lambda *a, **k: None)
    from agent_containers.session_host_context import TrustedContext

    command = ("{{target_preference_launcher}} " if wrapper else "") + "copilot --acp --stdio"
    config = types.SimpleNamespace(
        relay_port=9857,
        credentials_for=lambda fleet: (True, True),
        acp_command_for=lambda fleet: command,
        copilot_cli_account_for=lambda fleet: None,
        copilot_auth_mode="legacy",
    )
    fleet = types.SimpleNamespace(security_profile="trusted")
    ssh = SSHConfig(
        host_alias="agent-container-example",
        user="vscode",
        identity_file="/keys/id_ed25519",
        config_file="/ssh/example.config",
    )
    with (
        patch(
            "agent_containers.__main__._trusted_session_host_context",
            return_value=TrustedContext(
                cast(ContainersConfig, config), cast(FleetConfig, fleet),
                "vscode", "/workspaces/example", "instance-fixture",
            ),
        ),
        patch("agent_containers.__main__.prepare_ssh_config", return_value=ssh),
        patch("agent_containers.__main__.cleanup_remote_envs"),
        patch(
            "agent_containers.__main__.container_environment",
            return_value={"PATH": "/usr/bin"},
        ),
        patch("agent_containers.__main__.host_gh_token", return_value="github-secret"),
        patch("agent_containers.__main__._relay_healthy", return_value=True),
        patch(
            "agent_containers.__main__.write_remote_env",
            return_value="/tmp/agent-containers/env-123",
        ) as write_env,
        patch(
            "agent_containers.__main__.build_remote_command",
            return_value="source /tmp/agent-containers/env-123 && exec copilot",
        ),
        patch("agent_containers.container_shims.deploy") as deploy,
        patch("agent_containers.relay_provider.token_for", return_value="relay-secret"),
    ):
        rc = main([
            "session-host-prepare",
            "example-web-1",
            "--expected-instance",
            "instance-fixture",
            "--host-relay-port",
            "61234",
        ])

    assert rc == 0
    result = json.loads(capsys.readouterr().out)
    assert result["reverse_forwards"] == ["9857:127.0.0.1:61234"]
    assert result["remote_command"].startswith("source /tmp/")
    assert command in result["acp_command"]
    assert result["acp_command"].endswith("repository_policy_launch")
    assert result["execution_instance"] == "instance-fixture"
    assert write_env.call_args.args[0] == "instance-fixture"
    assert result["preference_wrapper"] == (
        {"version": 1, "launcher": "{{target_preference_launcher}}"} if wrapper else None
    )
    assert "github-secret" not in json.dumps(result)
    assert "relay-secret" not in json.dumps(result)
    staged = write_env.call_args.args[2]
    assert staged["GH_TOKEN"] == "github-secret"
    assert staged["LC_GIT_CREDENTIAL_RELAY_TOKEN"] == "relay-secret"
    assert staged["GIT_CONFIG_COUNT"] == "2"
    assert staged["GIT_CONFIG_VALUE_1"] == "/usr/local/bin/ado-auth-helper"
    assert staged["GIT_TERMINAL_PROMPT"] == "0"
    deploy.assert_called_once_with("instance-fixture", ado=True)


def test_session_host_prepare_uses_process_auth_not_host_environment(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_containers.hosting_policy.require_container_hosting", lambda *a, **k: None)
    from agent_containers.session_host_context import TrustedContext

    config = types.SimpleNamespace(
        relay_port=9857,
        credentials_for=lambda fleet: (True, True),
        acp_command_for=lambda fleet: "copilot --acp --stdio",
        copilot_cli_account_for=lambda fleet: "inference-user",
    )
    fleet = types.SimpleNamespace(security_profile="trusted")
    ssh = SSHConfig(
        host_alias="agent-container-example",
        user="vscode",
        identity_file="/keys/id_ed25519",
        config_file="/ssh/example.config",
    )
    with (
        patch(
            "agent_containers.__main__._trusted_session_host_context",
            return_value=TrustedContext(
                cast(ContainersConfig, config), cast(FleetConfig, fleet),
                "vscode", "/workspaces/example", "instance-fixture",
            ),
        ),
        patch("agent_containers.__main__.prepare_ssh_config", return_value=ssh),
        patch("agent_containers.__main__.cleanup_remote_envs"),
        patch(
            "agent_containers.__main__.container_environment",
            return_value={"PATH": "/usr/bin"},
        ),
        patch("agent_containers.__main__.host_gh_token", return_value="github-secret"),
        patch(
            "agent_containers.resolver.host_copilot_cli_token",
            return_value="copilot-secret",
        ),
        patch(
            "agent_containers.copilot_process_auth.prepare_launch",
            return_value="/launch/auth.env",
        ) as auth,
        patch("agent_containers.__main__._relay_healthy", return_value=True),
        patch(
            "agent_containers.__main__.write_remote_env",
            return_value="/tmp/agent-containers/env-123",
        ) as write_env,
        patch(
            "agent_containers.__main__.build_remote_command",
            return_value="source /tmp/agent-containers/env-123 && exec copilot",
        ),
        patch("agent_containers.container_shims.deploy"),
        patch("agent_containers.relay_provider.token_for", return_value="relay-secret"),
    ):
        rc = main([
            "session-host-prepare",
            "example-web-1",
            "--expected-instance",
            "instance-fixture",
            "--host-relay-port",
            "61234",
        ])

    assert rc == 0
    result = json.loads(capsys.readouterr().out)
    assert "copilot-secret" not in json.dumps(result)
    staged = write_env.call_args.args[2]
    assert staged["GH_TOKEN"] == "github-secret"
    assert "COPILOT_GITHUB_TOKEN" not in staged
    assert "copilot_auth_env" not in result
    assert "/launch/auth.env.d" in result["acp_command"]
    auth.assert_called_once_with(
        config, fleet, "instance-fixture", "vscode",
        cleanup_owner="/tmp/agent-containers/env-123",
    )


def test_session_host_prepare_fails_closed_with_no_matching_copilot_cli_login(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_containers.hosting_policy.require_container_hosting", lambda *a, **k: None)
    """A configured copilot_cli_account with no live host login must abort
    the launch entirely -- never silently fall back to GH_TOKEN's identity."""
    from agent_containers.session_host_context import TrustedContext

    config = types.SimpleNamespace(
        relay_port=9857,
        credentials_for=lambda fleet: (True, False),
        acp_command_for=lambda fleet: "copilot --acp --stdio",
        copilot_cli_account_for=lambda fleet: "inference-user",
    )
    fleet = types.SimpleNamespace(security_profile="trusted")
    ssh = SSHConfig(
        host_alias="agent-container-example",
        user="vscode",
        identity_file="/keys/id_ed25519",
        config_file="/ssh/example.config",
    )
    with (
        patch(
            "agent_containers.__main__._trusted_session_host_context",
            return_value=TrustedContext(
                cast(ContainersConfig, config), cast(FleetConfig, fleet),
                "vscode", "/workspaces/example", "instance-fixture",
            ),
        ),
        patch("agent_containers.__main__.prepare_ssh_config", return_value=ssh),
        patch("agent_containers.__main__.cleanup_remote_envs"),
        patch(
            "agent_containers.__main__.container_environment",
            return_value={"PATH": "/usr/bin"},
        ),
        patch("agent_containers.__main__.host_gh_token", return_value="github-secret"),
        patch("agent_containers.resolver.host_copilot_cli_token", return_value=None),
        patch("agent_containers.__main__.write_remote_env", return_value=None),
    ):
        rc = main([
            "session-host-prepare",
            "example-web-1",
            "--expected-instance",
            "instance-fixture",
            "--host-relay-port",
            "61234",
        ])

    assert rc == 1
    assert "copilot-login" in capsys.readouterr().err


def test_session_host_state_is_non_waking(capsys: pytest.CaptureFixture[str]) -> None:
    with (
        patch(
            "agent_containers.lifecycle.inspect_container",
            return_value={
                "Id": "abc123",
                "State": {"Status": "running", "StartedAt": "now"},
            },
        ),
        patch("agent_containers.session_host_state._engine_id", return_value="ENGINE-1"),
    ):
        assert main(["session-host-state", "example-web-1"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "name": "example-web-1",
        "state": "running",
        "running": True,
        "container_id": "abc123",
        "started_at": "now",
        "status": "running",
        "pid_mode": None,
    }


@pytest.mark.parametrize("live_profile", [None, "unexpected", "restricted"])
def test_session_host_context_requires_exact_trusted_live_profile(
    monkeypatch: pytest.MonkeyPatch, live_profile: str | None,
) -> None:
    from agent_containers import __main__ as cli
    import agent_containers.lifecycle as lifecycle

    config = ContainersConfig()
    config.fleets["repo"] = FleetConfig(security_profile="trusted")
    monkeypatch.setattr(cli, "load_config", lambda: config)
    monkeypatch.setattr(
        lifecycle,
        "get_container",
        lambda cfg, name: types.SimpleNamespace(
            fleet="repo",
            state="running",
        ),
    )
    labels: dict[str, str] = {}
    if live_profile is not None:
        labels["agent-containers.security-profile"] = live_profile
    monkeypatch.setattr(
        lifecycle,
        "inspect_container",
        lambda name: {"Config": {"Labels": labels}},
    )

    with pytest.raises(RuntimeError, match="exact trusted/trusted posture"):
        cli._trusted_session_host_context("repo-1")
