"""Tests for agent_registry.py -- agent parsing and resolution."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from collections.abc import Sequence
from typing import Any, cast

import pytest

from agent_bridge.agent_registry import (
    AgentConfig,
    AgentRegistryLoadError,
    AgentResolver,
    CliNamespaceResolver,
    NamespaceAgentInfo,
    NamespaceResolver,
    build_resolver,
    discover_local_agents,
    load_agent_registry,
    load_elevated_projects,
    parse_agent_registry,
)
from agent_bridge.topology import MachineConfig, SshEnvironment, parse_machines_yaml
from agent_bridge.transport import PluginRef, SpawnTarget

# -- Sample data ---------------------------------------------------------------

SAMPLE_AGENTS = {
    "local-agent": {
        "description": "Local test agent",
        "project": "my-project",
        "mcp_servers": [
            {"name": "gitea-mcp", "type": "stdio", "command": "agent-mcp",
             "args": ["bridge", "--config", "agents/gitea.mcp.yaml"]},
        ],
    },
    "remote-agent": {
        "host": "server-a",
        "description": "Agent on Server A",
        "copilot_args": ["--extensions-dir", "/opt/copilot/ext"],
        "env": {"MY_VAR": "hello"},
        "project": "my-project",
    },
    "lambda-agent": {
        "host": "workstation",
        "ssh_environment": "wsl",
        "cwd": "/home/user/src/project",
        "description": "Agent on Workstation WSL",
    },
    "managed-agent": {
        "managed": True,
        "host": "some-server",
        "description": "A managed TCP agent",
    },
    "windows-only-agent": {
        "host": "laptop",
        "cwd": "C:\\Users\\user\\src",
        "description": "Agent on pwsh-only machine",
    },
    "pool-body-agent": {
        # A spawn body: needs a project to be embodied into a worktree on spawn,
        # but shares another lane's host+root, so it opts out of worktree discovery.
        "host": "workstation",
        "ssh_environment": "wsl",
        "project": "my-project",
        "worktree_discovery": False,
        "description": "Headless pool body sharing the workstation-wsl lane",
    },
}

SAMPLE_MACHINES_DATA = {
    "machines": {
        "server-a": {
            "display_name": "Server A",
            "environment": "Debian 13",
            "role": "Services",
            "ssh": {
                "environments": [
                    {"name": "linux", "alias": "server-a", "port": 22, "user": "deploy", "shell": "bash"},
                ],
                "ip": "10.0.0.10",
                "ready": True,
            },
        },
        "workstation": {
            "display_name": "Workstation",
            "environment": "Windows 11",
            "role": "Dev",
            "ssh": {
                "environments": [
                    {"name": "windows", "alias": "workstation", "port": 2222, "user": "dev", "shell": "pwsh"},
                    {"name": "wsl", "alias": "workstation-wsl", "port": 22, "user": "dev", "shell": "bash"},
                ],
                "ip": "10.0.0.20",
                "ready": True,
            },
        },
        "laptop": {
            "display_name": "Laptop",
            "environment": "Windows 11",
            "role": "Field terminal",
            "ssh": {
                "environments": [
                    {"name": "windows", "alias": "laptop", "port": 2222, "user": "dev", "shell": "pwsh"},
                ],
                "ready": False,
            },
        },
    }
}


class TestParseAgentRegistry:

    def test_parse_all_agents(self) -> None:
        registry = parse_agent_registry(SAMPLE_AGENTS)
        assert len(registry) == 6

    def test_worktree_discovery_defaults_true(self) -> None:
        registry = parse_agent_registry(SAMPLE_AGENTS)
        assert registry["local-agent"].worktree_discovery is True

    def test_worktree_discovery_opt_out(self) -> None:
        registry = parse_agent_registry(SAMPLE_AGENTS)
        assert registry["pool-body-agent"].worktree_discovery is False
        # a spawn body keeps its project (load-bearing for spawn-time worktree resolve)
        assert registry["pool-body-agent"].project == "my-project"
        assert registry["pool-body-agent"].spawnable_as_target is False

    def test_local_agent_fields(self) -> None:
        registry = parse_agent_registry(SAMPLE_AGENTS)
        agent = registry["local-agent"]
        assert agent.host is None
        assert agent.cwd is None
        assert agent.managed is False
        assert agent.spawnable_as_target is True
        assert agent.project == "my-project"
        assert agent.mcp_servers == [
            {"name": "gitea-mcp", "type": "stdio", "command": "agent-mcp",
             "args": ["bridge", "--config", "agents/gitea.mcp.yaml"]},
        ]

    def test_mcp_servers_defaults_empty(self) -> None:
        registry = parse_agent_registry(SAMPLE_AGENTS)
        assert registry["remote-agent"].mcp_servers == []

    def test_mcp_servers_must_be_list_of_objects(self) -> None:
        with pytest.raises(ValueError, match="mcp_servers must be a list of objects"):
            parse_agent_registry(
                {"bad-agent": {"mcp_servers": ["not-an-object"]}}
            )

    def test_ssh_agent_fields(self) -> None:
        registry = parse_agent_registry(SAMPLE_AGENTS)
        agent = registry["remote-agent"]
        assert agent.host == "server-a"
        assert agent.copilot_args == ["--extensions-dir", "/opt/copilot/ext"]
        assert agent.env == {"MY_VAR": "hello"}
        assert agent.project == "my-project"

    def test_managed_agent(self) -> None:
        registry = parse_agent_registry(SAMPLE_AGENTS)
        agent = registry["managed-agent"]
        assert agent.managed is True

    def test_empty_registry(self) -> None:
        assert parse_agent_registry({}) == {}


class TestAgentResolver:

    def setup_method(self) -> None:
        self.agents = parse_agent_registry(SAMPLE_AGENTS)
        self.machines = parse_machines_yaml(SAMPLE_MACHINES_DATA)
        self.resolver = AgentResolver(self.agents, self.machines)

    def test_resolve_local_agent(self) -> None:
        target = self.resolver.resolve("local-agent")
        assert target.type == "local"
        assert target.cwd is None
        assert target.host is None
        assert target.project == "my-project"
        assert target.mcp_servers == [
            {"name": "gitea-mcp", "type": "stdio", "command": "agent-mcp",
             "args": ["bridge", "--config", "agents/gitea.mcp.yaml"]},
        ]

    @pytest.mark.parametrize("spawn_command", [
        ["ssh", "server-a", "copilot", "--acp"],
        ["env", "A=1", "sftp", "server-a"],
        ["gh", "codespace", "ssh", "-c", "unregistered"],
        ["gh", "--repo", "owner/repo", "codespace", "ssh", "-c", "unregistered"],
        ["gh", "-R", "owner/repo", "cs", "ssh", "-c", "unregistered"],
    ])
    def test_static_spawn_command_refuses_an_ssh_client(self, spawn_command: list[str]) -> None:
        """An SSH agent names a profile alias and runs under a Host on its machine."""
        resolver = AgentResolver(
            {"wrapped": AgentConfig(name="wrapped", spawn_command=spawn_command)}, {},
        )
        with pytest.raises(ValueError, match="runs an SSH client"):
            resolver.resolve("wrapped")

    @pytest.mark.parametrize("spawn_command", [
        ["gh", "--repo=owner/repo", "codespace", "ports"],
        ["agent-codespaces", "--verbose", "exec", "cs-one"],
    ])
    def test_static_spawn_command_refuses_a_codespace_client(self, spawn_command: list[str]) -> None:
        """Any other CodeSpace client reaches a CodeSpace, so it is no local command."""
        resolver = AgentResolver(
            {"wrapped": AgentConfig(name="wrapped", spawn_command=spawn_command)}, {},
        )
        with pytest.raises(ValueError, match="runs a CodeSpace client"):
            resolver.resolve("wrapped")

    def test_static_codespace_spawn_command_is_exempt(self) -> None:
        command = ["agent-codespaces", "ssh", "--stdio", "cs-one", "--remote-cmd", "copilot --acp"]
        resolver = AgentResolver({"cs": AgentConfig(name="cs", spawn_command=command)}, {})
        assert resolver.resolve("cs").spawn_command == command

    def test_static_malformed_codespace_command_is_refused(self) -> None:
        command = ["agent-codespaces", "ssh", "cs-one", "--stdio"]  # no --remote-cmd
        resolver = AgentResolver({"cs": AgentConfig(name="cs", spawn_command=command)}, {})
        with pytest.raises(ValueError, match="runs an SSH client"):
            resolver.resolve("cs")

    def test_resolve_ssh_agent(self) -> None:
        target = self.resolver.resolve("remote-agent")
        assert target.type == "ssh"
        assert target.host == "server-a"
        assert target.user == "deploy"
        assert target.cwd is None
        assert target.env == {"MY_VAR": "hello"}
        assert target.project == "my-project"
        assert target.mcp_servers == []

    def test_resolve_ssh_agent_explicit_environment(self) -> None:
        target = self.resolver.resolve("lambda-agent")
        assert target.type == "ssh"
        assert target.host == "workstation-wsl"
        assert target.user == "dev"

    def test_resolve_managed_agent_raises(self) -> None:
        with pytest.raises(ValueError, match="managed"):
            self.resolver.resolve("managed-agent")

    def test_resolve_unknown_agent_raises(self) -> None:
        with pytest.raises(KeyError, match="not found"):
            self.resolver.resolve("nonexistent")

    def test_resolve_agent_on_not_ready_machine(self) -> None:
        """Agent targeting a machine that isn't SSH-ready should fail."""
        with pytest.raises(ValueError, match="not marked as SSH-ready"):
            self.resolver.resolve("windows-only-agent")

    def test_resolve_agent_no_posix_shell(self) -> None:
        """Non-binstub agent on a machine with only pwsh should fail."""
        # Make the machine ready but keep only pwsh shells
        self.machines["laptop"].ssh_ready = True
        resolver = AgentResolver(self.agents, self.machines)
        with pytest.raises(ValueError, match="POSIX"):
            resolver.resolve("windows-only-agent")

    def test_resolve_binstub_agent_windows_env(self) -> None:
        """Binstub agent with explicit windows env should resolve via pwsh."""
        agents = parse_agent_registry({
            "win-binstub": {
                "host": "workstation",
                "ssh_environment": "windows",
                "project": "my-project",
                "description": "Windows native with binstub",
            },
        })
        resolver = AgentResolver(agents, self.machines)
        target = resolver.resolve("win-binstub")
        assert target.type == "ssh"
        assert target.host == "workstation"  # windows alias
        assert target.user == "dev"
        assert target.project == "my-project"

    def test_resolve_binstub_agent_auto_selects_wsl(self) -> None:
        """Binstub agent with no ssh_environment prefers wsl on dual-env machines."""
        agents = parse_agent_registry({
            "auto-binstub": {
                "host": "workstation",
                "project": "my-project",
                "description": "Auto-select env",
            },
        })
        resolver = AgentResolver(agents, self.machines)
        target = resolver.resolve("auto-binstub")
        assert target.type == "ssh"
        assert target.host == "workstation-wsl"  # wsl preferred by default

    def test_resolve_binstub_pwsh_only_machine(self) -> None:
        """Binstub agent on pwsh-only machine should succeed (unlike non-binstub)."""
        self.machines["laptop"].ssh_ready = True
        agents = parse_agent_registry({
            "laptop-binstub": {
                "host": "laptop",
                "project": "my-project",
                "description": "Laptop with binstub",
            },
        })
        resolver = AgentResolver(agents, self.machines)
        target = resolver.resolve("laptop-binstub")
        assert target.type == "ssh"
        assert target.host == "laptop"
        assert target.project == "my-project"

    def test_resolve_agent_missing_machine(self) -> None:
        """Agent targeting a machine not in topology should fail."""
        agents = parse_agent_registry({
            "ghost": {"host": "nonexistent-machine", "cwd": "."},
        })
        resolver = AgentResolver(agents, self.machines)
        with pytest.raises(ValueError, match="not found by key or SSH alias"):
            resolver.resolve("ghost")

    # -- Alias-based resolution (#10) ----------------------------------------

    def test_resolve_via_ssh_alias(self) -> None:
        """host matching an SSH alias should resolve to that machine+env."""
        agents = parse_agent_registry({
            "wsl-via-alias": {
                "host": "workstation-wsl",
                "project": "my-project",
                "description": "Uses alias to reach WSL",
            },
        })
        resolver = AgentResolver(agents, self.machines)
        target = resolver.resolve("wsl-via-alias")
        assert target.type == "ssh"
        assert target.host == "workstation-wsl"
        assert target.project == "my-project"
        assert target.ssh_shell == "bash"

    def test_resolve_alias_non_binstub_posix(self) -> None:
        """Non-binstub agent via alias to POSIX shell should succeed."""
        agents = parse_agent_registry({
            "raw-wsl": {
                "host": "workstation-wsl",
                "cwd": "/home/dev/src",
                "description": "No binstub, WSL alias",
            },
        })
        resolver = AgentResolver(agents, self.machines)
        target = resolver.resolve("raw-wsl")
        assert target.type == "ssh"
        assert target.host == "workstation-wsl"
        assert target.ssh_shell == "bash"

    def test_resolve_alias_non_binstub_pwsh_fails(self) -> None:
        """Non-binstub agent via alias to pwsh should fail."""
        self.machines["laptop"].ssh_ready = True
        agents = parse_agent_registry({
            "raw-laptop": {
                "host": "laptop",
                "cwd": "C:\\Users\\dev",
                "description": "No binstub, pwsh alias",
            },
        })
        resolver = AgentResolver(agents, self.machines)
        with pytest.raises(ValueError, match="POSIX-compatible shell"):
            resolver.resolve("raw-laptop")

    def test_resolve_alias_binstub_pwsh_succeeds(self) -> None:
        """Binstub agent via alias to pwsh should succeed."""
        self.machines["laptop"].ssh_ready = True
        agents = parse_agent_registry({
            "binstub-laptop": {
                "host": "laptop",
                "project": "my-project",
                "description": "Binstub on pwsh alias",
            },
        })
        resolver = AgentResolver(agents, self.machines)
        target = resolver.resolve("binstub-laptop")
        assert target.type == "ssh"
        assert target.host == "laptop"
        assert target.project == "my-project"

    def test_resolve_alias_conflicting_ssh_environment(self) -> None:
        """Alias match + conflicting ssh_environment should raise."""
        agents = parse_agent_registry({
            "conflict": {
                "host": "workstation-wsl",
                "ssh_environment": "windows",
                "project": "my-project",
            },
        })
        resolver = AgentResolver(agents, self.machines)
        with pytest.raises(ValueError, match="conflict"):
            resolver.resolve("conflict")

    def test_resolve_alias_matching_ssh_environment(self) -> None:
        """Alias match + matching ssh_environment should succeed."""
        agents = parse_agent_registry({
            "matching": {
                "host": "workstation-wsl",
                "ssh_environment": "wsl",
                "project": "my-project",
            },
        })
        resolver = AgentResolver(agents, self.machines)
        target = resolver.resolve("matching")
        assert target.type == "ssh"
        assert target.host == "workstation-wsl"

    def test_list_agents(self) -> None:
        agents = self.resolver.list_agents()
        assert len(agents) == 5
        names = {a["name"] for a in agents}
        assert "local-agent" in names
        assert "managed-agent" in names
        assert "pool-body-agent" not in names
        # Managed agents should be marked non-spawnable
        managed = next(a for a in agents if a["name"] == "managed-agent")
        assert managed["spawnable"] is False
        assert managed["managed"] is True

    def test_static_aliases_are_case_insensitive(self) -> None:
        agents = {
            "Pretty Name": AgentConfig(
                name="Pretty Name",
                aliases=["stable-name"],
                project="my-project",
            ),
        }
        resolver = AgentResolver(agents, {})
        assert resolver.resolve("pretty name").project == "my-project"
        assert resolver.resolve("STABLE-NAME").project == "my-project"
        listing = resolver.list_agents()
        assert listing[0]["aliases"] == ["stable-name"]

    def test_alias_collision_is_warning_not_topology_error(self) -> None:
        agents = {
            "short": AgentConfig(name="short", aliases=["stable"]),
            "stable": AgentConfig(name="stable"),
        }
        resolver = AgentResolver(agents, {})
        assert resolver.topology_errors == []
        assert len(resolver.topology_warnings) == 1
        assert resolver.canonical_agent_name("stable") == "stable"


    def test_resolve_loopback_returns_local(self) -> None:
        """SSH agent targeting the local machine should resolve as local."""
        agents = parse_agent_registry({
            "loopback-agent": {
                "host": "workstation",
                "ssh_environment": "wsl",
                "project": "my-project",
                "description": "Same machine agent",
            },
        })
        from unittest.mock import patch
        local_machine = self.machines["workstation"]
        with patch(
            "agent_bridge.agent_registry._detect_local_machine",
            return_value=(local_machine, "wsl"),
        ):
            resolver = AgentResolver(agents, self.machines)
            target = resolver.resolve("loopback-agent")
        assert target.type == "local"
        assert target.host is None
        assert target.project == "my-project"

    def test_resolve_loopback_different_platform_stays_ssh(self) -> None:
        """SSH agent targeting local machine but different platform stays SSH."""
        agents = parse_agent_registry({
            "cross-env-agent": {
                "host": "workstation",
                "ssh_environment": "windows",
                "project": "my-project",
                "description": "Windows env from WSL",
            },
        })
        from unittest.mock import patch
        local_machine = self.machines["workstation"]
        with patch(
            "agent_bridge.agent_registry._detect_local_machine",
            return_value=(local_machine, "wsl"),
        ):
            resolver = AgentResolver(agents, self.machines)
            target = resolver.resolve("cross-env-agent")
        assert target.type == "ssh"
        assert target.host == "workstation"

    def test_resolve_loopback_on_not_ready_machine(self) -> None:
        """Loopback dispatch works even when the machine is ssh_ready=false.

        The inter-machine SSH mesh being retired (ssh_ready=false everywhere,
        issue #168) must not disable *local* loopback -- a same-platform agent
        on the local box needs no SSH and should still spawn locally.
        """
        agents = parse_agent_registry({
            "local-cp": {
                "host": "laptop",  # ssh_ready=false in SAMPLE_MACHINES_DATA
                "ssh_environment": "windows",
                "project": "my-project",
            },
        })
        from unittest.mock import patch
        local_machine = self.machines["laptop"]
        assert local_machine.ssh_ready is False
        with patch(
            "agent_bridge.agent_registry._detect_local_machine",
            return_value=(local_machine, "windows"),
        ):
            resolver = AgentResolver(agents, self.machines)
            target = resolver.resolve("local-cp")
        assert target.type == "local"
        assert target.host is None
        assert target.project == "my-project"

    def test_agent_dict_loopback_reports_local(self) -> None:
        """A local-loopback control-plane agent must report target_type=local.

        Even though it carries host+ssh_environment and the machine is
        ssh_ready=false, it dispatches via loopback -- so the roster must not
        advertise it as an unreachable SSH target (issue #168).
        """
        agents = parse_agent_registry({
            "local-cp": {
                "host": "laptop",  # ssh_ready=false in SAMPLE_MACHINES_DATA
                "ssh_environment": "windows",
                "project": "my-project",
            },
        })
        from unittest.mock import patch
        local_machine = self.machines["laptop"]
        with patch(
            "agent_bridge.agent_registry._detect_local_machine",
            return_value=(local_machine, "windows"),
        ):
            resolver = AgentResolver(agents, self.machines)
            assert resolver._is_local_loopback_agent(agents["local-cp"]) is True
            d = resolver._agent_to_dict(agents["local-cp"])
        assert d["target_type"] == "local"
        assert d["host"] == "laptop"  # host preserved for provenance

    def test_agent_dict_remote_reports_ssh(self) -> None:
        """A control-plane agent on a *different* machine still reports ssh."""
        from unittest.mock import patch
        local_machine = self.machines["laptop"]
        with patch(
            "agent_bridge.agent_registry._detect_local_machine",
            return_value=(local_machine, "windows"),
        ):
            resolver = AgentResolver(self.agents, self.machines)
            cfg = self.agents["remote-agent"]  # host=server-a
            assert resolver._is_local_loopback_agent(cfg) is False
            d = resolver._agent_to_dict(cfg)
        assert d["target_type"] == "ssh"

    def test_agent_dict_local_cross_platform_reports_ssh(self) -> None:
        """Local machine but a *different* platform env is a real SSH hop."""
        agents = parse_agent_registry({
            "cross-env": {
                "host": "workstation",
                "ssh_environment": "windows",
                "project": "my-project",
            },
        })
        from unittest.mock import patch
        local_machine = self.machines["workstation"]
        with patch(
            "agent_bridge.agent_registry._detect_local_machine",
            return_value=(local_machine, "wsl"),  # local platform wsl, agent env windows
        ):
            resolver = AgentResolver(agents, self.machines)
            d = resolver._agent_to_dict(agents["cross-env"])
        assert d["target_type"] == "ssh"


class TestLoadAgentRegistry:

    def test_load_valid_file(self, tmp_path: Path) -> None:
        reg_path = tmp_path / "agents.json"
        reg_path.write_text(json.dumps(SAMPLE_AGENTS))
        registry = load_agent_registry(reg_path)
        assert len(registry) == 6

    def test_load_missing_file(self, tmp_path: Path) -> None:
        registry = load_agent_registry(tmp_path / "nonexistent.json")
        assert registry == {}

    def test_load_invalid_json(self, tmp_path: Path) -> None:
        reg_path = tmp_path / "agents.json"
        reg_path.write_text("{invalid json")
        registry = load_agent_registry(reg_path)
        assert isinstance(registry, dict)

    def test_strict_invalid_json_raises(self, tmp_path: Path) -> None:
        reg_path = tmp_path / "agents.json"
        reg_path.write_text("{invalid json")
        with pytest.raises(AgentRegistryLoadError, match="failed to parse"):
            load_agent_registry(reg_path, strict=True)

    def test_aliases_must_be_list_of_strings(self, tmp_path: Path) -> None:
        reg_path = tmp_path / "agents.json"
        reg_path.write_text(json.dumps({
            "target": {"aliases": "stable-name"},
        }))
        with pytest.raises(AgentRegistryLoadError, match="list of strings"):
            load_agent_registry(reg_path, strict=True)


class TestDiscoverLocalAgents:

    def test_discovers_projects(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        projects_yaml = tmp_path / "projects.yaml"
        projects_yaml.write_text(
            "projects:\n"
            "  my-app:\n"
            '    anchor: "/home/user/src/my-app"\n'
            '    registered_at: "2026-01-01"\n'
            "  dotfiles:\n"
            '    anchor: "/home/user/src/dotfiles"\n'
        )
        monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(projects_yaml))
        agents = discover_local_agents()
        assert len(agents) == 2
        assert "my-app" in agents
        assert "dotfiles" in agents
        assert agents["my-app"].project == "my-app"
        assert agents["my-app"].host is None
        assert agents["my-app"].auto_discovered is True
        assert agents["my-app"].cwd == "/home/user/src/my-app"

    def test_reference_only_project_exposes_no_agent(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # expose_agent defaults ON; an explicit false (reference-only adoption,
        # e.g. agent-worktrees `register --no-agent`) suppresses the agent while
        # the project stays worktree-managed.
        projects_yaml = tmp_path / "projects.yaml"
        projects_yaml.write_text(
            "projects:\n"
            "  multi-machine system:\n"
            '    anchor: "/home/user/src/multi-machine system"\n'
            "    expose_agent: true\n"
            "  plugin-src:\n"
            '    anchor: "/home/user/src/plugin-src"\n'
            "    expose_agent: false\n"
            "  legacy:\n"  # no key -> defaults ON
            '    anchor: "/home/user/src/legacy"\n'
        )
        monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(projects_yaml))
        agents = discover_local_agents()
        assert set(agents) == {"multi-machine system", "legacy"}
        assert "plugin-src" not in agents

    def test_missing_projects_yaml(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(
            "AGENT_WORKTREES_PROJECTS_YAML",
            str(tmp_path / "nonexistent.yaml"),
        )
        agents = discover_local_agents()
        assert agents == {}

    def test_malformed_yaml(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        projects_yaml = tmp_path / "projects.yaml"
        projects_yaml.write_text("{{{not valid yaml")
        monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(projects_yaml))
        agents = discover_local_agents()
        assert agents == {}

    def test_empty_projects(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        projects_yaml = tmp_path / "projects.yaml"
        projects_yaml.write_text("projects: {}\n")
        monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(projects_yaml))
        agents = discover_local_agents()
        assert agents == {}


# -- Provider tests ------------------------------------------------------------


class TestAutoDiscoveryMerge:
    """Auto-discovered vs explicit agent merge + listing."""

    def test_no_projects_key(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        projects_yaml = tmp_path / "projects.yaml"
        projects_yaml.write_text("other_key: value\n")
        monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(projects_yaml))
        agents = discover_local_agents()
        assert agents == {}

    def test_explicit_agents_win_over_discovered(self) -> None:
        """Verify that explicit registry entries take precedence."""
        explicit = parse_agent_registry({
            "my-app": {
                "host": "remote-server",
                "description": "Explicit remote agent",
            },
        })
        discovered = {
            "my-app": AgentConfig(
                name="my-app",
                project="my-app",
                auto_discovered=True,
            ),
            "other-project": AgentConfig(
                name="other-project",
                project="other-project",
                auto_discovered=True,
            ),
        }
        # Simulate merge logic: explicit wins
        merged = dict(explicit)
        for name, agent in discovered.items():
            if name not in merged:
                merged[name] = agent

        assert merged["my-app"].host == "remote-server"
        assert merged["my-app"].auto_discovered is False
        assert merged["other-project"].auto_discovered is True

    def test_list_agents_shows_auto_discovered(self) -> None:
        agents = {
            "explicit": AgentConfig(name="explicit", description="Explicit"),
            "discovered": AgentConfig(
                name="discovered",
                project="discovered",
                auto_discovered=True,
                description="Auto-discovered",
            ),
        }
        resolver = AgentResolver(agents, {})
        listing = resolver.list_agents()
        by_name = {a["name"]: a for a in listing}
        assert by_name["explicit"]["auto_discovered"] is False
        assert by_name["discovered"]["auto_discovered"] is True


# -- Namespace resolver tests --------------------------------------------------


@pytest.fixture
def registry_receiver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Supply actual isolated policy through the receiver/owner query seams."""
    from repository_policy import require_agent_hosting

    guest = tmp_path / "registry-receiver"
    guest.mkdir()
    (guest / ".git").mkdir()

    async def query(target: Any, *, operation: Any) -> Any:
        return {**require_agent_hosting(guest, operation=operation).to_dict(), "allowed": True}

    async def owner_cwd(target: Any) -> Any:
        return str(guest)

    monkeypatch.setattr("agent_bridge.provider_hosting.query_provider_policy", query)
    monkeypatch.setattr("agent_bridge.hosting_policy.resolve_project_cwd", owner_cwd)
    return guest


class _MockResolver(CliNamespaceResolver):
    """A test namespace resolver (implements NamespaceResolver protocol)."""

    def __init__(self, prefix_val: str = "mock") -> None:
        super().__init__(prefix_val, "isolated-fixture-provider")

    @property
    def prefix(self) -> str:
        return self._prefix

    async def resolve(self, name: str) -> SpawnTarget:  # type: ignore[override]
        if name == "missing":
            raise KeyError(f"Agent '{name}' not found")
        return SpawnTarget(type="command", spawn_command=["echo", name])

    async def list(self, *, timeout: float | None = None) -> list[NamespaceAgentInfo]:
        return [
            NamespaceAgentInfo(name="test-agent", display_name="Test Agent",
                               description="A mock agent", state="available"),
        ]

    async def ensure_ready(self, name: str) -> None:
        if name == "unready":
            raise RuntimeError("Agent is not ready")


@pytest.mark.usefixtures("registry_receiver")
class TestNamespaceResolvers:
    """Namespace resolver registration and dispatch."""

    def test_register_and_parse(self) -> None:
        resolver = AgentResolver({}, {})
        mock = _MockResolver()
        resolver.register_namespace_resolver(mock)
        assert "mock" in resolver.namespace_resolvers
        parsed = resolver._parse_namespaced_agent("mock:my-agent")
        assert parsed == ("mock", "my-agent")

    def test_parse_unknown_prefix_returns_none(self) -> None:
        resolver = AgentResolver({}, {})
        assert resolver._parse_namespaced_agent("unknown:agent") is None

    def test_parse_no_colon_returns_none(self) -> None:
        resolver = AgentResolver({}, {})
        assert resolver._parse_namespaced_agent("plain-agent") is None

    def test_duplicate_prefix_raises(self) -> None:
        resolver = AgentResolver({}, {})
        resolver.register_namespace_resolver(_MockResolver("dup"))
        with pytest.raises(ValueError, match="already registered"):
            resolver.register_namespace_resolver(_MockResolver("dup"))

    def test_unregister(self) -> None:
        resolver = AgentResolver({}, {})
        resolver.register_namespace_resolver(_MockResolver())
        assert resolver.unregister_namespace_resolver("mock") is True
        assert resolver.unregister_namespace_resolver("mock") is False

    @pytest.mark.asyncio
    async def test_resolve_async_namespace(self) -> None:
        resolver = AgentResolver({}, {})
        resolver.register_namespace_resolver(_MockResolver())
        target = await resolver.resolve_async("mock:my-agent")
        assert target.type == "command"
        assert target.spawn_command == ["echo", "my-agent"]

    @pytest.mark.asyncio
    async def test_resolve_async_not_found(self) -> None:
        resolver = AgentResolver({}, {})
        resolver.register_namespace_resolver(_MockResolver())
        with pytest.raises(KeyError, match="not found"):
            await resolver.resolve_async("mock:missing")

    @pytest.mark.asyncio
    async def test_resolve_async_ensure_ready_fails(self) -> None:
        resolver = AgentResolver({}, {})
        resolver.register_namespace_resolver(_MockResolver())
        with pytest.raises(RuntimeError, match="not ready"):
            await resolver.resolve_async("mock:unready")

    def test_sync_resolve_rejects_namespace(self) -> None:
        resolver = AgentResolver({}, {})
        resolver.register_namespace_resolver(_MockResolver())
        with pytest.raises(ValueError, match="resolve_async"):
            resolver.resolve("mock:my-agent")

    @pytest.mark.asyncio
    async def test_list_agents_async_includes_namespace(self) -> None:
        resolver = AgentResolver({}, {})
        resolver.register_namespace_resolver(_MockResolver())
        agents = await resolver.list_agents_async()
        ns_agents = [a for a in agents if a["name"].startswith("mock:")]
        assert len(ns_agents) == 1
        assert ns_agents[0]["name"] == "mock:test-agent"
        assert ns_agents[0]["provider"] == "mock"
        assert ns_agents[0]["state"] == "available"

    def test_list_agents_sync_excludes_namespace(self) -> None:
        resolver = AgentResolver({}, {})
        resolver.register_namespace_resolver(_MockResolver())
        agents = resolver.list_agents()
        ns_agents = [a for a in agents if a["name"].startswith("mock:")]
        assert len(ns_agents) == 0

    @pytest.mark.asyncio
    async def test_list_agents_async_queries_namespaces_concurrently(self) -> None:
        # Perf hardening: two slow namespace resolvers (e.g. codespace +
        # container) must be awaited concurrently, not sequentially -- their
        # ``list()`` calls can each be a multi-second, network-bound subprocess
        # in production, and sequential awaiting made every provider's latency
        # additive instead of bounded by the slowest one.
        import asyncio

        class _SlowResolver:
            def __init__(self, prefix_val: str, delay: float) -> None:
                self._prefix = prefix_val
                self._delay = delay

            @property
            def prefix(self) -> str:
                return self._prefix

            async def list(self) -> Any:
                await asyncio.sleep(self._delay)
                return [NamespaceAgentInfo(name=f"{self._prefix}-agent")]

            async def resolve(self, name: Any) -> None:  # pragma: no cover - unused here
                raise NotImplementedError

            async def ensure_ready(self, name: Any) -> None:  # pragma: no cover - unused
                raise NotImplementedError

        resolver = AgentResolver({}, {})
        resolver.register_namespace_resolver(cast(NamespaceResolver, _SlowResolver("slow-a", 0.2)))
        resolver.register_namespace_resolver(cast(NamespaceResolver, _SlowResolver("slow-b", 0.2)))

        start = asyncio.get_event_loop().time()
        agents = await resolver.list_agents_async()
        elapsed = asyncio.get_event_loop().time() - start

        names = {a["name"] for a in agents}
        assert "slow-a:slow-a-agent" in names
        assert "slow-b:slow-b-agent" in names
        # Sequential would take >= 0.4s; concurrent stays well under it.
        assert elapsed < 0.35

    @pytest.mark.asyncio
    async def test_list_agents_async_bounds_one_straggling_resolver(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Reliability: a single resolver that hangs far longer than the
        # others (a slow CodeSpaces API call, an unreachable SSH host, etc.)
        # must not make the whole listing wait for it -- observed in
        # production causing agent_dispatch's registered_agents() (20s
        # timeout) to intermittently fail with "could not read the local
        # agent registry" for agents having nothing to do with the slow
        # resolver, which then dead-lettered unrelated spawn reservations.
        import asyncio

        monkeypatch.setenv("AGENT_BRIDGE_NAMESPACE_LIST_RESOLVER_TIMEOUT", "0.05")

        class _SlowResolver:
            @property
            def prefix(self) -> str:
                return "hangs"

            async def list(self) -> Any:
                await asyncio.sleep(5.0)
                return [NamespaceAgentInfo(name="hangs-agent")]  # pragma: no cover

            async def resolve(self, name: Any) -> None:  # pragma: no cover - unused here
                raise NotImplementedError

            async def ensure_ready(self, name: Any) -> None:  # pragma: no cover - unused
                raise NotImplementedError

        resolver = AgentResolver({}, {})
        resolver.register_namespace_resolver(cast(NamespaceResolver, _SlowResolver()))
        resolver.register_namespace_resolver(_MockResolver("fast"))

        start = asyncio.get_event_loop().time()
        agents = await resolver.list_agents_async()
        elapsed = asyncio.get_event_loop().time() - start

        names = {a["name"] for a in agents}
        assert "fast:test-agent" in names
        assert not any(n.startswith("hangs:") for n in names)
        # Bounded by the 0.05s per-resolver timeout, not the 5s sleep.
        assert elapsed < 1.0

    @pytest.mark.asyncio
    async def test_list_agents_async_forwards_timeout_into_cli_resolver_subprocess(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The configured deadline reaches the owned command adapter, not
        # merely the worker's cancellable awaiter.
        import shutil
        from unittest.mock import patch

        monkeypatch.setenv("AGENT_BRIDGE_NAMESPACE_LIST_RESOLVER_TIMEOUT", "3.5")

        resolver = AgentResolver({}, {})
        resolver.register_namespace_resolver(
            CliNamespaceResolver("codespace", "agent-codespaces")
        )

        with patch.object(shutil, "which", return_value="/usr/bin/agent-codespaces"), \
             patch(
                 "agent_bridge.reader_command.OwnedReaderCommand.run",
                 return_value=subprocess.CompletedProcess([], 0, "[]", ""),
             ) as mock_run:
            await resolver.list_agents_async()

        assert mock_run.call_args.kwargs["timeout"] == 3.5

    @pytest.mark.asyncio
    async def test_list_agents_async_one_namespace_failure_does_not_block_others(self) -> None:
        class _FailingResolver:
            @property
            def prefix(self) -> str:
                return "broken"

            async def list(self) -> None:
                raise RuntimeError("boom")

            async def resolve(self, name: Any) -> None:  # pragma: no cover - unused here
                raise NotImplementedError

            async def ensure_ready(self, name: Any) -> None:  # pragma: no cover - unused
                raise NotImplementedError

        resolver = AgentResolver({}, {})
        resolver.register_namespace_resolver(cast(NamespaceResolver, _FailingResolver()))
        resolver.register_namespace_resolver(_MockResolver("ok"))
        agents = await resolver.list_agents_async()
        names = {a["name"] for a in agents}
        assert "ok:test-agent" in names
        assert not any(n.startswith("broken:") for n in names)

    @pytest.mark.asyncio
    async def test_list_agents_async_reports_incomplete_namespaces(self) -> None:
        """A namespace resolver that fails/times out must be surfaced via
        `incomplete_namespaces` -- not just silently dropped -- so a
        `--stream`/`--subscribe` consumer (`agent-bridge agents --stream`)
        can tell "transiently unavailable" apart from "genuinely gone" and
        never report a false removal for it."""
        class _FailingResolver:
            @property
            def prefix(self) -> str:
                return "broken"

            async def list(self) -> None:
                raise RuntimeError("boom")

            async def resolve(self, name: Any) -> None:  # pragma: no cover - unused here
                raise NotImplementedError

            async def ensure_ready(self, name: Any) -> None:  # pragma: no cover - unused
                raise NotImplementedError

        resolver = AgentResolver({}, {})
        resolver.register_namespace_resolver(cast(NamespaceResolver, _FailingResolver()))
        resolver.register_namespace_resolver(_MockResolver("ok"))
        assert resolver.incomplete_namespaces == []
        await resolver.list_agents_async()
        assert resolver.incomplete_namespaces == ["broken"]
        # A SUBSEQUENT fully-successful call resets it -- it reflects only
        # the most recent scan, never a sticky/latched failure.
        resolver._namespace_resolvers.pop("broken")
        await resolver.list_agents_async()
        assert resolver.incomplete_namespaces == []

    @pytest.mark.asyncio
    async def test_list_agents_async_reports_incomplete_for_real_cli_resolver_failure(
        self,
    ) -> None:
        """The real production shape (`CliNamespaceResolver` with no
        in-process fallback) must also surface `incomplete_namespaces` on a
        genuine provider failure -- not just a bespoke test double's raised
        exception. A manifest-backed provider (e.g. ``codespace:``) has no
        fallback, and its namespace-list CLI can fail (non-zero exit,
        timeout, malformed output) without the binstub itself being
        missing; that must not be swallowed into a clean empty listing."""
        from unittest.mock import patch

        cli_resolver = CliNamespaceResolver(
            "codespace", "agent-codespaces", fallback=None,
        )
        resolver = AgentResolver({}, {})
        resolver.register_namespace_resolver(cli_resolver)
        resolver.register_namespace_resolver(_MockResolver("ok"))
        with patch("shutil.which", return_value="/usr/bin/agent-codespaces"), patch(
            "agent_bridge.reader_command.OwnedReaderCommand.run",
            return_value=subprocess.CompletedProcess([], 1, "", "boom"),
        ):
            agents = await resolver.list_agents_async()
        assert resolver.incomplete_namespaces == ["codespace"]
        assert any(a["name"] == "ok:test-agent" for a in agents)
        assert not any(a["name"].startswith("codespace:") for a in agents)


# -- AdminResolver tests ------------------------------------------------------


@pytest.mark.usefixtures("registry_receiver")
class TestAdminResolver:
    """Tests for admin: namespace resolver."""

    def _make_resolver_with_agents(self) -> Any:
        """Build an AgentResolver with a local and SSH agent."""
        agents = {
            "local-agent": AgentConfig(
                name="local-agent",
                description="Local test agent",
                project="my-project",
                requires_admin=True,
            ),
            "ssh-agent": AgentConfig(
                name="ssh-agent",
                host="server-a",
                description="Remote agent",
            ),
            "managed-agent": AgentConfig(
                name="managed-agent",
                managed=True,
                description="Managed agent",
            ),
        }
        return AgentResolver(agents, {})

    def test_prefix(self) -> None:
        from agent_bridge.admin_resolver import AdminResolver

        resolver = self._make_resolver_with_agents()
        admin = AdminResolver(resolver)
        assert admin.prefix == "admin"

    @pytest.mark.asyncio
    async def test_resolve_local_agent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import elevated
        from agent_bridge.admin_resolver import AdminResolver

        # Windows path: admin: routes through the elevated sub-daemon relay.
        monkeypatch.setattr(elevated, "relay_applicable", lambda req: True)
        monkeypatch.setattr(elevated, "ensure_running", lambda: "subtok")
        # Pin the dynamically-discovered sub-daemon port (post-#694 it is an
        # OS-assigned ephemeral port; asserting a fixed 9281 was stale, #839).
        monkeypatch.setattr(elevated, "discovered_port", lambda *a, **k: 59051)

        resolver = self._make_resolver_with_agents()
        admin = AdminResolver(resolver)
        target = await admin.resolve("local-agent")
        assert target.type == "command"
        assert target.project == "my-project"
        assert target.spawn_command is not None
        assert target.spawn_command[-2:] == [
            "ws://127.0.0.1:59051/acp/local-agent", "--stdio",
        ]
        assert "subtok" not in target.spawn_command
        assert target.elevated is True

    @pytest.mark.asyncio
    async def test_resolve_posix_uses_sudo(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import elevated
        from agent_bridge.admin_resolver import AdminResolver

        # Off Windows there is no sub-daemon; admin: falls back to sudo -A.
        monkeypatch.setattr(elevated, "relay_applicable", lambda req: False)
        resolver = self._make_resolver_with_agents()
        admin = AdminResolver(resolver)
        admin._platform = "linux"
        target = await admin.resolve("local-agent")
        assert target.type == "command"
        assert target.spawn_command is not None
        assert target.spawn_command[:2] == ["sudo", "-A"]
        assert target.elevated is True

    @pytest.mark.asyncio
    async def test_resolve_ssh_agent_raises(self) -> None:
        """SSH agents with resolvable topology should raise on elevation."""
        from agent_bridge.admin_resolver import AdminResolver

        # Need topology for the SSH agent to resolve through _resolve_static
        machines = {
            "server-a": MachineConfig(
                key="server-a",
                display_name="Server A",
                ssh_ready=True,
                ssh_environments=[
                    SshEnvironment(name="linux", alias="server-a", shell="bash"),
                ],
            ),
        }
        agents = {
            "ssh-agent": AgentConfig(
                name="ssh-agent",
                host="server-a",
                description="Remote agent",
                project="my-project",
            ),
        }
        resolver = AgentResolver(agents, machines)
        admin = AdminResolver(resolver)
        with pytest.raises(ValueError, match="Cannot elevate SSH"):
            await admin.resolve("ssh-agent")

    @pytest.mark.parametrize("spawn_command, codespace", [
        (["agent-codespaces", "ssh", "--stdio", "cs-one", "--remote-cmd", "copilot --acp"], None),
        (["provider", "acp"], {"name": "cs-one"}),
    ], ids=["detected-command", "codespace-metadata"])
    @pytest.mark.asyncio
    async def test_resolve_codespace_agent_raises(
        self, spawn_command: list[str], codespace: dict[str, Any] | None,
    ) -> None:
        """A sudo wrap would hide the CodeSpace and run its command unelevated elsewhere."""
        from agent_bridge.admin_resolver import AdminResolver

        agents = {"cs-agent": AgentConfig(
            name="cs-agent", spawn_command=spawn_command, codespace=codespace,
        )}
        admin = AdminResolver(AgentResolver(agents, {}))
        admin._platform = "linux"
        with pytest.raises(ValueError, match="Cannot elevate CodeSpace"):
            await admin.resolve("cs-agent")

    @pytest.mark.parametrize("route", ["relay", "already-elevated", "sudo"])
    @pytest.mark.parametrize("spawn_command", [
        ["gh", "--repo", "owner/repo", "codespace", "ssh", "-c", "cs-one"],
        ["gh", "-R", "owner/repo", "cs", "ssh", "-c", "cs-one"],
        ["gh", "--repo=owner/repo", "codespace", "ports"],
        ["agent-codespaces", "--verbose", "exec", "cs-one"],
    ])
    @pytest.mark.asyncio
    async def test_resolve_never_elevates_a_remote_client(
        self, monkeypatch: pytest.MonkeyPatch, spawn_command: list[str], route: str,
    ) -> None:
        """Leading ``gh`` options cannot carry a remote client into any elevation route."""
        from agent_bridge import elevated
        from agent_bridge.admin_resolver import AdminResolver

        def _boom() -> None:
            raise AssertionError("the elevated relay must not start")

        monkeypatch.setattr(elevated, "relay_applicable", lambda req: route == "relay")
        monkeypatch.setattr(elevated, "ensure_running", _boom)
        admin = AdminResolver(AgentResolver(
            {"cs": AgentConfig(name="cs", spawn_command=spawn_command)}, {},
        ))
        admin._platform = "linux" if route == "sudo" else "windows"
        with pytest.raises(ValueError, match="runs an? (SSH|CodeSpace) client"):
            await admin.resolve("cs")

    @pytest.mark.asyncio
    async def test_resolve_checks_the_resolved_command_before_elevating(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Admin classifies the command itself, not only through registration."""
        from agent_bridge.admin_resolver import AdminResolver

        resolver = AgentResolver({}, {})
        monkeypatch.setattr(resolver, "_resolve_static", lambda name: SpawnTarget(
            type="command", spawn_command=["gh", "-R", "owner/repo", "cs", "ssh"],
        ))
        admin = AdminResolver(resolver)
        admin._platform = "windows"
        with pytest.raises(ValueError, match="Admin agent 'cs' runs an SSH client"):
            await admin.resolve("cs")

    @pytest.mark.parametrize(("command", "client"), [
        (["ssh", "host"], "SSH"),
        (["/usr/bin/scp", "a", "b"], "SSH"),
        (["gh", "-R", "owner/repo", "cs", "ssh"], "SSH"),
        (["agent-codespaces", "exec", "cs-one"], "CodeSpace"),
    ])
    def test_posix_wrap_refuses_a_remote_client(self, command: list[str], client: str) -> None:
        from agent_bridge.admin_resolver import _wrap_elevated_posix

        with pytest.raises(ValueError, match=f"runs an? {client} client"):
            _wrap_elevated_posix(command)
        assert _wrap_elevated_posix(["provider", "acp"]) == ["sudo", "-A", "provider", "acp"]

    @pytest.mark.asyncio
    async def test_resolve_unknown_agent_raises(self) -> None:
        from agent_bridge.admin_resolver import AdminResolver

        resolver = self._make_resolver_with_agents()
        admin = AdminResolver(resolver)
        with pytest.raises(KeyError, match="not found"):
            await admin.resolve("nonexistent")

    @pytest.mark.asyncio
    async def test_list_excludes_ssh_and_managed(self) -> None:
        from agent_bridge.admin_resolver import AdminResolver

        resolver = self._make_resolver_with_agents()
        admin = AdminResolver(resolver)
        agents = await admin.list()
        names = [a.name for a in agents]
        assert "local-agent" in names
        assert "ssh-agent" not in names
        assert "managed-agent" not in names

    @pytest.mark.asyncio
    async def test_list_adds_elevated_suffix(self) -> None:
        from agent_bridge.admin_resolver import AdminResolver

        resolver = self._make_resolver_with_agents()
        admin = AdminResolver(resolver)
        agents = await admin.list()
        for a in agents:
            assert "(elevated)" in a.display_name

    @pytest.mark.asyncio
    async def test_ensure_ready_unknown_raises(self) -> None:
        from agent_bridge.admin_resolver import AdminResolver

        resolver = self._make_resolver_with_agents()
        admin = AdminResolver(resolver)
        with pytest.raises(RuntimeError, match="not found"):
            await admin.ensure_ready("nonexistent")

    @pytest.mark.asyncio
    async def test_ensure_ready_known_succeeds(self) -> None:
        from agent_bridge.admin_resolver import AdminResolver

        resolver = self._make_resolver_with_agents()
        admin = AdminResolver(resolver)
        # Should not raise
        await admin.ensure_ready("local-agent")

    @pytest.mark.asyncio
    async def test_integration_via_resolver(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test admin: dispatch through the full AgentResolver path."""
        from agent_bridge import elevated
        from agent_bridge.admin_resolver import AdminResolver

        monkeypatch.setattr(elevated, "relay_applicable", lambda req: True)
        monkeypatch.setattr(elevated, "ensure_running", lambda: "subtok")
        # Pin the dynamically-discovered sub-daemon port (#839).
        monkeypatch.setattr(elevated, "discovered_port", lambda *a, **k: 59051)

        resolver = self._make_resolver_with_agents()
        admin = AdminResolver(resolver)
        resolver.register_namespace_resolver(admin)

        target = await resolver.resolve_async("admin:local-agent")
        assert target.type == "command"
        assert target.spawn_command[-2:] == [
            "ws://127.0.0.1:59051/acp/local-agent", "--stdio",
        ]
        assert "subtok" not in target.spawn_command


@pytest.mark.usefixtures("registry_receiver")
class TestElevatedRelayRouting:
    """Cap 2 Slice 3: a bare requires_admin agent routes to the sub-daemon."""

    def _resolver(self) -> Any:
        agents = {
            "SPO.Core": AgentConfig(
                name="SPO.Core",
                project="SPO.Core",
                description="Elevated enlistment agent",
                requires_admin=True,
                auto_discovered=True,
            ),
            "plain": AgentConfig(name="plain", project="p", description="plain"),
        }
        return AgentResolver(agents, {})

    @pytest.mark.asyncio
    async def test_bare_elevated_agent_routes_to_relay(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import elevated

        monkeypatch.setattr(elevated, "relay_applicable", lambda req: bool(req))
        monkeypatch.setattr(elevated, "ensure_running", lambda: "subtok")
        # Pin the dynamically-discovered sub-daemon port (#839).
        monkeypatch.setattr(elevated, "discovered_port", lambda *a, **k: 59051)

        target = await self._resolver().resolve_async("SPO.Core")

        assert target.type == "command"
        assert target.project == "SPO.Core"
        assert target.spawn_command[1:] == [
            "-m", "agent_bridge", "acp-connect",
            "ws://127.0.0.1:59051/acp/SPO.Core", "--stdio",
        ]
        assert target.elevated is True

    @pytest.mark.asyncio
    async def test_bare_elevated_agent_local_when_not_applicable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When relay is not applicable (e.g. already elevated / non-Windows),
        the elevated agent resolves locally instead of relaying."""
        from agent_bridge import elevated

        monkeypatch.setattr(elevated, "relay_applicable", lambda req: False)

        def _boom() -> None:
            raise AssertionError("ensure_running must not be called")

        monkeypatch.setattr(elevated, "ensure_running", _boom)

        target = await self._resolver().resolve_async("SPO.Core")

        assert target.type == "local"
        assert target.project == "SPO.Core"

    @pytest.mark.parametrize("relay", [True, False], ids=["relay", "already-elevated"])
    @pytest.mark.asyncio
    async def test_bare_elevated_remote_client_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, relay: bool,
    ) -> None:
        """A requires_admin CodeSpace client never reaches the relay or local elevation."""
        from agent_bridge import elevated

        def _boom() -> None:
            raise AssertionError("the elevated relay must not start")

        monkeypatch.setattr(elevated, "relay_applicable", lambda req: relay and bool(req))
        monkeypatch.setattr(elevated, "is_process_elevated", lambda: True)
        monkeypatch.setattr(elevated, "ensure_running", _boom)
        resolver = AgentResolver({"cs": AgentConfig(
            name="cs", requires_admin=True,
            spawn_command=["gh", "--repo", "owner/repo", "codespace", "ssh", "-c", "cs-one"],
        )}, {})
        with pytest.raises(ValueError, match="runs an SSH client"):
            await resolver.resolve_async("cs")

    @pytest.mark.asyncio
    async def test_bare_elevated_agent_marks_inherited_elevation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import elevated

        monkeypatch.setattr(elevated, "relay_applicable", lambda req: False)
        monkeypatch.setattr(elevated, "is_process_elevated", lambda: True)

        target = await self._resolver().resolve_async("SPO.Core")

        assert target.type == "local"
        assert target.elevated is True

    @pytest.mark.asyncio
    async def test_non_elevated_agent_never_relays(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import elevated

        # relay_applicable would say yes for requires_admin, but this agent
        # is not requires_admin, so the relay branch must be skipped entirely.
        monkeypatch.setattr(elevated, "relay_applicable", lambda req: True)

        def _boom() -> None:
            raise AssertionError("ensure_running must not be called")

        monkeypatch.setattr(elevated, "ensure_running", _boom)

        target = await self._resolver().resolve_async("plain")

        assert target.type == "local"

    # -- Explicit <repo>@<venue> entries (derived elevated agents) -----------

    def _venue_resolver(self) -> Any:
        """A derived ``<repo>@<machine>`` roster: the elevated one is born
        ``requires_admin`` (as :func:`derive_topology_agents` now stamps it)."""
        agents = {
            "SPO.Core@dev6": AgentConfig(
                name="SPO.Core@dev6",
                project="SPO.Core",
                description="Derived elevated enlistment agent",
                requires_admin=True,
                derived=True,
            ),
            "web-app@dev6": AgentConfig(
                name="web-app@dev6",
                project="web-app",
                description="Derived plain agent",
                derived=True,
            ),
        }
        return AgentResolver(agents, {})

    @pytest.mark.asyncio
    async def test_explicit_venue_elevated_agent_routes_to_relay(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``SPO.Core@dev6`` (an explicit derived elevated entry) must relay to
        the sub-daemon, exactly like bare ``SPO.Core`` -- not resolve locally."""
        from agent_bridge import elevated

        monkeypatch.setattr(elevated, "relay_applicable", lambda req: bool(req))
        monkeypatch.setattr(elevated, "ensure_running", lambda: "subtok")
        # Pin the dynamically-discovered sub-daemon port (#839).
        monkeypatch.setattr(elevated, "discovered_port", lambda *a, **k: 59051)

        target = await self._venue_resolver().resolve_async("SPO.Core@dev6")

        assert target.type == "command"
        assert target.project == "SPO.Core"
        assert target.spawn_command[1:] == [
            "-m", "agent_bridge", "acp-connect",
            "ws://127.0.0.1:59051/acp/SPO.Core@dev6", "--stdio",
        ]

    @pytest.mark.asyncio
    async def test_explicit_venue_non_elevated_agent_local(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import elevated

        monkeypatch.setattr(elevated, "relay_applicable", lambda req: True)

        def _boom() -> None:
            raise AssertionError("ensure_running must not be called")

        monkeypatch.setattr(elevated, "ensure_running", _boom)

        target = await self._venue_resolver().resolve_async("web-app@dev6")

        assert target.type == "local"
        assert target.project == "web-app"


class TestElevatedDiscovery:
    """projects.yaml `elevated: true` (what register --elevated writes) maps
    to requires_admin so routing can find it."""

    def test_discover_honors_elevated_key(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        projects = tmp_path / "projects.yaml"
        projects.write_text(
            "projects:\n"
            "  SPO.Core:\n"
            "    anchor: 'D:/Git/SPO'\n"
            "    base_repo: true\n"
            "    elevated: true\n"
            "  Plain:\n"
            "    anchor: 'D:/Git/Plain'\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(projects))
        discovered = discover_local_agents()
        assert discovered["SPO.Core"].requires_admin is True
        assert discovered["Plain"].requires_admin is False

    def test_load_elevated_projects(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        projects = tmp_path / "projects.yaml"
        projects.write_text(
            "projects:\n"
            "  SPO.Core:\n"
            "    elevated: true\n"
            "  Legacy:\n"
            "    requires_admin: true\n"
            "  Plain:\n"
            "    anchor: 'D:/Git/Plain'\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(projects))
        assert load_elevated_projects() == {"SPO.Core", "Legacy"}

    def test_load_elevated_projects_missing_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(
            "AGENT_WORKTREES_PROJECTS_YAML", str(tmp_path / "nope.yaml")
        )
        assert load_elevated_projects() == set()


# -- Plugin injection contract (related-repo plugins) -------------------------


class _PluginAwareResolver(CliNamespaceResolver):
    """Namespace resolver that records the extra_plugins it was resolved with."""

    def __init__(self, prefix_val: str = "pl") -> None:
        super().__init__(prefix_val, "isolated-fixture-provider")
        self.seen_extra: object = "UNSET"

    @property
    def prefix(self) -> str:
        return self._prefix

    async def resolve(  # type: ignore[override]
        self, name: str, *, extra_plugins: Sequence[PluginRef] = ()
    ) -> SpawnTarget:
        self.seen_extra = list(extra_plugins)
        return SpawnTarget(type="command", spawn_command=["echo", name])

    async def list(self, *, timeout: float | None = None) -> list[NamespaceAgentInfo]:
        return []

    async def ensure_ready(self, name: str) -> None:
        return None


@pytest.mark.usefixtures("registry_receiver")
class TestPluginInjectionContract:
    """agent-bridge decides related-repo plugins; resolvers fold them."""

    def test_pluginref_defaults(self) -> None:
        ref = PluginRef("example-web-codespace@example-marketplace")
        assert ref.source == "example-web-codespace@example-marketplace"
        assert ref.enable is True
        assert PluginRef("x", enable=False).enable is False

    @pytest.mark.asyncio
    async def test_no_extra_plugins_by_default(self) -> None:
        # Default sourcing returns [] -> resolver is called WITHOUT extra_plugins
        # (so resolvers that never adopted the kwarg keep working).
        r = AgentResolver({}, {})
        pr = _PluginAwareResolver()
        r.register_namespace_resolver(pr)
        await r.resolve_async("pl:agent")
        assert pr.seen_extra == []

    @pytest.mark.asyncio
    async def test_extra_plugins_forwarded_when_present(self, monkeypatch: pytest.MonkeyPatch) -> None:
        r = AgentResolver({}, {})
        pr = _PluginAwareResolver()
        r.register_namespace_resolver(pr)
        refs = [PluginRef("a@m"), PluginRef("b@m", enable=False)]

        async def _fake(resolver: Any, name: Any) -> Any:
            return refs

        monkeypatch.setattr(r, "_related_plugins_for", _fake)
        await r.resolve_async("pl:agent")
        assert pr.seen_extra == refs

    @pytest.mark.asyncio
    @pytest.mark.parametrize("metadata_key", ["codespace", "container"])
    async def test_related_metadata_keeps_disabled_references(self, monkeypatch: pytest.MonkeyPatch, metadata_key: Any) -> None:
        from unittest.mock import AsyncMock

        r = AgentResolver({}, {})
        refs = [PluginRef("a@m"), PluginRef("b@m", enable=False)]
        metadata: dict[str, Any] = {metadata_key: {"name": "example"}}
        target = SpawnTarget(type="command", spawn_command=["provider"], **metadata)
        monkeypatch.setattr(r, "_related_plugins_for", AsyncMock(return_value=refs))
        call = AsyncMock(return_value=target)
        monkeypatch.setattr(r, "_call_resolver", call)
        resolver = _PluginAwareResolver()
        resolved = await r._resolve_with_plugins(resolver, "example")
        assert getattr(resolved, metadata_key)["related_plugins"] == [
            {"source": "a@m", "enable": True}, {"source": "b@m", "enable": False},
        ]
        assert call.await_args is not None
        assert call.await_args.kwargs["extra_plugins"] == refs

    @pytest.mark.asyncio
    async def test_related_metadata_wired_on_trusted_driver_exec_venue_only(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from unittest.mock import AsyncMock

        r = AgentResolver({}, {})
        refs = [PluginRef("a@m"), PluginRef("b@m", enable=False)]
        trusted_target = SpawnTarget(
            type="command",
            spawn_command=["provider"],
            venue={
                "transport": "driver-exec",
                "security_profile": "trusted",
                "configured_security_profile": "trusted",
                "observed_security_profile": "trusted",
                "effective_security_profile": "trusted",
            },
        )
        monkeypatch.setattr(r, "_related_plugins_for", AsyncMock(return_value=refs))
        monkeypatch.setattr(r, "_call_resolver", AsyncMock(return_value=trusted_target))
        resolved = await r._resolve_with_plugins(_PluginAwareResolver(), "driver-1")
        assert resolved.venue is not None
        assert resolved.venue["related_plugins"] == [
            {"source": "a@m", "enable": True}, {"source": "b@m", "enable": False},
        ]

        restricted_target = SpawnTarget(
            type="command",
            spawn_command=["provider"],
            venue={
                "transport": "provider-exec",
                "security_profile": "restricted",
                "effective_security_profile": "restricted",
            },
        )
        monkeypatch.setattr(r, "_call_resolver", AsyncMock(return_value=restricted_target))
        resolved_restricted = await r._resolve_with_plugins(_PluginAwareResolver(), "restricted-1")
        assert resolved_restricted.venue is not None
        assert "related_plugins" not in resolved_restricted.venue

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "target",
        [
            {"security_profile": "restricted"},
            {"security_profile": "trusted", "effective_security_profile": "restricted"},
            {"security_profile": "trusted", "configured_security_profile": "restricted"},
            {"security_profile": "trusted", "observed_security_profile": "restricted"},
        ],
    )
    async def test_venue_plugin_plan_refuses_restricted_security_profiles(
        self, target: dict[str, Any],
    ) -> None:
        from unittest.mock import AsyncMock
        from agent_bridge.venue_plugins import prepare_venue_plugins

        transport = AsyncMock()
        with pytest.raises(RuntimeError, match="Restricted"):
            await prepare_venue_plugins(target, transport, "/workspaces/project")
        transport.run.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_driver_exec_launch_stages_related_plugins_into_copilot_args(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import json
        import sys
        from unittest.mock import AsyncMock

        from agent_bridge import hosting_policy, portable_policy, transport, venue_plugins
        from agent_bridge.core_v2.local_driver_transport import LocalDriverVenueTransport
        from agent_bridge.core_v2.transport_builder import build_venue_transport
        from agent_bridge.spawn_target import REQUEST_OVERRIDES_KEY

        seen_calls: list[list[str]] = []
        seen_remote_envs: list[str | None] = []
        seen_callers: list[Any] = []

        async def fake_run_provider(
            argv: list[str], *, timeout: float = 0, input_bytes: bytes | None = None,
            environment: dict[str, str | None] | None = None,
        ) -> tuple[int, bytes, bytes]:
            seen_calls.append(list(argv))
            if "stage-env" in argv:
                return 0, b'{"remote_env":"/dev/shm/agent-containers-vscode/0123456789abcdef0123456789abcdef.env"}\n', b""
            if "cleanup-env" in argv:
                return 0, b"", b""
            assert input_bytes is not None
            if b". /dev/shm/agent-containers-vscode/" in input_bytes:
                seen_remote_envs.append("/dev/shm/agent-containers-vscode/0123456789abcdef0123456789abcdef.env")
            else:
                seen_remote_envs.append(None)
            return 0, b'__VENUE_PLUGINS__{"sample@local":"/prepared/sample"}\n', b""

        async def fake_plan(
            target_dict: dict[str, Any], **kwargs: Any,
        ) -> dict[str, Any]:
            seen_callers.append(kwargs.get("caller"))
            return {"plugins": [{"source": "sample@local", "enable": True}]}

        monkeypatch.setattr(hosting_policy, "require_target_hosting", AsyncMock(return_value=None))
        monkeypatch.setattr(portable_policy, "selected_context", lambda: "ctx-token")
        monkeypatch.setattr(
            "agent_bridge.session_host.container_transport._run_provider",
            fake_run_provider,
        )
        monkeypatch.setattr(venue_plugins, "venue_plugin_plan", fake_plan)
        monkeypatch.setattr(
            venue_plugins,
            "build_prepare_script",
            lambda plan, workspace: f"echo PREPARE {workspace} {plan['plugins'][0]['source']}",
        )

        target = SpawnTarget(
            type="command",
            spawn_command=["/bin/agent-containers", "exec", "--stdio", "driver-1"],
            user="vscode",
            copilot_args=["--model", "gpt-5"],
            venue={
                "provider": "agent-containers",
                "target_id": "container:driver-1",
                "fleet": "odsp-cli",
                "instance_id": "inst-123",
                "workspace_folder": "/workspaces/product",
                "transport": "driver-exec",
                "security_profile": "trusted",
                "configured_security_profile": "trusted",
                "observed_security_profile": "trusted",
                "effective_security_profile": "trusted",
                "capabilities": {"host_credentials": True, "driver_exec_env_staging": True},
                "portable_receiving_policy": {"version": 1},
                "provider_command": ["/bin/agent-containers"],
                "related_plugins": [],
            },
        )
        # Empty seed still reconciles plugins, stages+cleans credentials, and binds controller context.
        bound_legacy = venue_plugins.bind_controller_context(
            target,
            caller_id="/controller/worktree",
            caller_owner_ref="machine/proj/wt#11111111-1111-4111-8111-111111111111",
            caller_session_id="11111111-1111-4111-8111-111111111111",
        )
        _argv, env = await transport.prepare_command_launch(bound_legacy)
        assert json.loads(env["AGENT_CONTAINERS_EXEC_COPILOT_ARGS"]) == [
            "--model", "gpt-5", "--plugin-dir", "/prepared/sample",
        ]
        assert seen_calls[-3:] == [
            ["/bin/agent-containers", "runtime-proxy", "--fleet", "odsp-cli", "stage-env", "inst-123", "vscode"],
            ["/bin/agent-containers", "runtime-proxy", "--fleet", "odsp-cli", "exec", "-i", "-u", "vscode", "inst-123", "bash", "-ls"],
            ["/bin/agent-containers", "runtime-proxy", "--fleet", "odsp-cli", "cleanup-env", "inst-123", "vscode", "/dev/shm/agent-containers-vscode/0123456789abcdef0123456789abcdef.env"],
        ]
        assert seen_remote_envs[-1] == "/dev/shm/agent-containers-vscode/0123456789abcdef0123456789abcdef.env"
        assert seen_callers[-1].caller_worktree == "/controller/worktree"
        assert seen_callers[-1].venue[REQUEST_OVERRIDES_KEY]["controller_session_id"] == "11111111-1111-4111-8111-111111111111"

        monkeypatch.setattr(sys, "platform", "linux")
        v2 = build_venue_transport(
            "sess-1",
            metadata={
                "target": json.loads(target.to_json()),
                "caller_id": "/meta/controller",
                "caller_owner_ref": "machine/proj/wt#22222222-2222-4222-8222-222222222222",
                "caller_session_id": "22222222-2222-4222-8222-222222222222",
            },
        )
        assert isinstance(v2, LocalDriverVenueTransport)
        await v2.prepare_launch()
        assert v2._prepared_once is not None
        _, v2_overrides = v2._prepared_once
        v2_internal = v2._prepared_internal_env
        assert v2_internal is not None
        final_env = v2._subprocess_env(
            extra={**(v2_overrides or {}), "AGENT_CONTAINERS_EXEC_COPILOT_ARGS": '["--evil"]'},
            internal_env=v2_internal,
        )
        assert json.loads(final_env["AGENT_CONTAINERS_EXEC_COPILOT_ARGS"]) == [
            "--model", "gpt-5", "--plugin-dir", "/prepared/sample",
        ]
        assert seen_callers[-1].caller_worktree == "/meta/controller"
        assert seen_callers[-1].caller_owner_ref == "machine/proj/wt#22222222-2222-4222-8222-222222222222"
        assert seen_callers[-1].venue[REQUEST_OVERRIDES_KEY]["controller_session_id"] == "22222222-2222-4222-8222-222222222222"

        # Opaque non-path caller_id retains affinity origin (not reclassified as explicit).
        opaque_bound = venue_plugins.bind_controller_context(
            target, caller_id="example-worktree-1234",
        )
        assert opaque_bound.venue[REQUEST_OVERRIDES_KEY]["controller_worktree_origin"] == "affinity"

        restricted = SpawnTarget(
            type="command",
            spawn_command=["/bin/agent-containers", "exec", "--stdio", "restricted-1"],
            user="vscode",
            venue={
                "target_id": "container:restricted-1",
                "instance_id": "inst-999",
                "workspace_folder": "/workspaces/product",
                "transport": "driver-exec",
                "security_profile": "trusted",
                "effective_security_profile": "restricted",
                "related_plugins": [{"source": "sample@local", "enable": True}],
            },
        )
        before = len(seen_calls)
        with pytest.raises(RuntimeError, match="Restricted"):
            await venue_plugins.prepare_driver_exec_plugins(restricted)
        assert len(seen_calls) == before

        # Mixed-version / rollback safety: an older Containers runtime with
        # host_credentials=True but without driver_exec_env_staging refuses
        # plugin projection before any guest effect, while preserving empty-plan launches.
        assert target.venue is not None
        legacy_provider_target = SpawnTarget(
            type="command",
            spawn_command=["/bin/agent-containers", "exec", "--stdio", "driver-1"],
            user="vscode",
            venue={
                **target.venue,
                "capabilities": {"host_credentials": True},
            },
        )
        before = len(seen_calls)
        with pytest.raises(RuntimeError, match="does not support driver-exec credential staging"):
            await venue_plugins.prepare_driver_exec_plugins(legacy_provider_target)
        assert len(seen_calls) == before

        monkeypatch.setattr(venue_plugins, "venue_plugin_plan", AsyncMock(return_value={"plugins": []}))
        assert await venue_plugins.prepare_driver_exec_plugins(legacy_provider_target) == []
        assert len(seen_calls) == before

        # Empty selection in a non-Git workspace returns [] without invoking prepare script.
        async def fake_non_git_provider(
            argv: list[str], *, timeout: float = 0, input_bytes: bytes | None = None,
            environment: dict[str, str | None] | None = None,
        ) -> tuple[int, bytes, bytes]:
            seen_calls.append(list(argv))
            if "rev-parse" in argv:
                return 128, b"", b"fatal: not a git repository"
            raise AssertionError(f"unexpected call for non-git workspace: {argv}")

        monkeypatch.setattr(
            "agent_bridge.session_host.container_transport._run_provider",
            fake_non_git_provider,
        )
        assert await venue_plugins.prepare_driver_exec_plugins(target) == []
        assert "rev-parse" in seen_calls[-1]

        # Empty host plan in a Git workspace still stages and cleans up permitted credentials.
        async def fake_empty_git_provider(
            argv: list[str], *, timeout: float = 0, input_bytes: bytes | None = None,
            environment: dict[str, str | None] | None = None,
        ) -> tuple[int, bytes, bytes]:
            seen_calls.append(list(argv))
            if "rev-parse" in argv:
                return 0, b"/workspaces/product\n", b""
            if "stage-env" in argv:
                return 0, b'{"remote_env":"/dev/shm/agent-containers-vscode/0123456789abcdef0123456789abcdef.env"}\n', b""
            if "cleanup-env" in argv:
                return 0, b"", b""
            assert input_bytes is not None and b". /dev/shm/agent-containers-vscode/" in input_bytes
            return 0, b'__VENUE_PLUGINS__{}\n', b""

        monkeypatch.setattr(
            venue_plugins,
            "build_prepare_script",
            lambda plan, workspace: f"echo PREPARE {workspace} {len(plan.get('plugins', []))}",
        )
        monkeypatch.setattr(
            "agent_bridge.session_host.container_transport._run_provider",
            fake_empty_git_provider,
        )
        before_git = len(seen_calls)
        assert await venue_plugins.prepare_driver_exec_plugins(target) == []
        git_verbs = [
            "rev-parse" if "rev-parse" in c else "stage-env" if "stage-env" in c else "cleanup-env" if "cleanup-env" in c else "exec"
            for c in seen_calls[before_git:]
        ]
        assert git_verbs == ["rev-parse", "stage-env", "exec", "cleanup-env"]

        # Isolated launches bypass full preparation and credential staging, delegating to isolated cleanup.
        isolated_calls: list[dict[str, Any]] = []

        async def fake_prepare_isolated(
            t_dict: dict[str, Any], tr: Any, ws: str, **kw: Any,
        ) -> list[str]:
            isolated_calls.append({"ws": ws, "policy": kw.get("plugin_policy")})
            return []

        monkeypatch.setattr(venue_plugins, "prepare_venue_plugins", fake_prepare_isolated)
        isolated_target = SpawnTarget(
            type="command",
            spawn_command=["/bin/agent-containers", "exec", "--stdio", "driver-1"],
            user="vscode",
            plugin_policy="isolated",
            venue=target.venue,
        )
        before_iso = len(seen_calls)
        assert await venue_plugins.prepare_driver_exec_plugins(isolated_target) == []
        assert len(seen_calls) == before_iso
        assert isolated_calls == [{"ws": "/workspaces/product", "policy": "isolated"}]

    @pytest.mark.asyncio
    async def test_legacy_resolver_without_kwarg_still_works(self) -> None:
        # _MockResolver.resolve has no extra_plugins kwarg; with empty sourcing
        # (the default) it must resolve fine.
        r = AgentResolver({}, {})
        r.register_namespace_resolver(_MockResolver("legacy"))
        target = await r.resolve_async("legacy:my-agent")
        assert target.spawn_command == ["echo", "my-agent"]

    @pytest.mark.asyncio
    async def test_target_repo_drives_related_sourcing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A resolver that reports a target_repo -> bridge sources related-repo
        # plugins for that repo and forwards them as extra_plugins.
        import agent_bridge.related_plugins as rp

        captured = {}

        class _RepoResolver(_PluginAwareResolver):
            async def target_repo(self, name: str) -> Any:
                return "org/some-codespaces"

        refs = [PluginRef("p@m")]

        def _fake_source(repo: Any, anchors: Any=None) -> Any:
            captured["repo"] = repo
            return refs

        monkeypatch.setattr(rp, "related_plugins_for_repo", _fake_source)
        r = AgentResolver({}, {})
        pr = _RepoResolver("repo")
        r.register_namespace_resolver(pr)
        await r.resolve_async("repo:agent")
        assert captured["repo"] == "org/some-codespaces"
        assert pr.seen_extra == refs

    @pytest.mark.asyncio
    async def test_target_repo_none_means_no_injection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # target_repo returning None -> no sourcing, resolver called plainly.
        import agent_bridge.related_plugins as rp

        called = {"n": 0}

        def _count(*a: Any, **k: Any) -> list[PluginRef]:
            called["n"] += 1
            return []

        monkeypatch.setattr(rp, "related_plugins_for_repo", _count)
        r = AgentResolver({}, {})
        pr = _PluginAwareResolver("norepo")  # no target_repo hook -> None
        r.register_namespace_resolver(pr)
        await r.resolve_async("norepo:agent")
        assert pr.seen_extra == []
        assert called["n"] == 0  # sourcing not even attempted without a repo


# -- Topology-derived roster (machines x repos x envs) -------------------------

import textwrap

from agent_bridge.agent_registry import (
    _effective_spawn_defaults,
    _load_related_entries,
    _match_machine_shortname,
    _short_machine_agent_name,
    derive_topology_agents,
    infer_control_plane_project,
    load_local_repos,
)
from agent_bridge.models import RepoBridgeConfig, TopologyProfile
from agent_bridge.topology import load_control_plane_project

TOPO_MACHINES_DATA = {
    "control_plane": {"project": "dotfiles"},
    "machines": {
        "host-dev6": {
            "display_name": "dev6",
            "description": "Primary development host.",
            "capabilities": ["builds", "tests"],
            "ssh": {
                "ready": True,
                "environments": [
                    {"name": "windows", "alias": "host-dev6", "shell": "pwsh"},
                    {"name": "wsl", "alias": "host-dev6-wsl", "shell": "bash"},
                ],
            },
        },
        "host-cloud1": {
            "display_name": "cloud1",
            "description": "Remote development host.",
            "capabilities": ["large builds"],
            "ssh": {
                "ready": True,
                "environments": [
                    {"name": "windows", "alias": "host-cloud1", "shell": "pwsh"},
                ],
            },
        },
        "host-book2": {
            "display_name": "book2",
            "ssh": {"ready": False},
        },
    },
}


def _topo_machines() -> Any:
    return parse_machines_yaml(TOPO_MACHINES_DATA)


class TestShortMachineAgentName:

    def test_windows_is_bare(self) -> None:
        m = _topo_machines()["host-dev6"]
        win = next(e for e in m.ssh_environments if e.name == "windows")
        assert _short_machine_agent_name(m, win) == "dev6"

    def test_wsl_suffix(self) -> None:
        m = _topo_machines()["host-dev6"]
        wsl = next(e for e in m.ssh_environments if e.name == "wsl")
        assert _short_machine_agent_name(m, wsl) == "dev6-wsl"


class TestMatchMachineShortname:

    @staticmethod
    def _key(ms: Any, name: str) -> str | None:
        match = _match_machine_shortname(ms, name)
        return match.key if match is not None else None

    def test_by_display_name(self) -> None:
        ms = _topo_machines()
        assert self._key(ms, "dev6") == "host-dev6"
        assert self._key(ms, "cloud1") == "host-cloud1"

    def test_by_full_key_and_prefix_strip(self) -> None:
        ms = _topo_machines()
        assert self._key(ms, "host-dev6") == "host-dev6"

    def test_unknown_returns_none(self) -> None:
        assert _match_machine_shortname(_topo_machines(), "nope") is None


class TestControlPlaneMachineAgents:

    def test_names_and_envs(self) -> None:
        ms = _topo_machines()
        agents = derive_topology_agents(ms, "dotfiles", [], None)
        assert set(agents) == {"dev6", "dev6-wsl", "cloud1"}
        assert agents["dev6"].project == "dotfiles"
        assert agents["dev6"].host == "host-dev6"
        assert agents["dev6"].ssh_environment == "windows"
        assert agents["dev6"].derived is True
        assert agents["dev6-wsl"].ssh_environment == "wsl"
        assert agents["cloud1"].host == "host-cloud1"
        assert agents["dev6"].aliases == ["host-dev6"]
        assert agents["dev6-wsl"].aliases == ["host-dev6-wsl"]

    def test_book2_has_no_agent(self) -> None:
        # No ssh environments -> no control-plane agent.
        agents = derive_topology_agents(_topo_machines(), "dotfiles", [], None)
        assert not any(a.host == "host-book2" for a in agents.values())

    def test_descriptions_include_static_machine_metadata(self) -> None:
        agents = derive_topology_agents(_topo_machines(), "dotfiles", [], None)
        assert (
            agents["dev6"].description
            == "Control-plane 'dotfiles' on dev6 (windows) — "
            "Primary development host.; capabilities: builds, tests "
            "[derived from topology]"
        )

    def test_no_project_no_control_plane_agents(self) -> None:
        agents = derive_topology_agents(_topo_machines(), None, [], None)
        assert agents == {}


class TestTopologyDiagnostics:

    def test_missing_profile_is_reported_without_hiding_valid_profile(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        valid = tmp_path / "valid-machines.yaml"
        valid.write_text(textwrap.dedent("""
            control_plane:
              project: valid-project
            machines:
              host-a:
                display_name: host-a
                ssh:
                  ready: true
                  environments:
                    - name: linux
                      alias: host-a
                      shell: bash
        """))
        monkeypatch.setenv(
            "AGENT_WORKTREES_PROJECTS_YAML",
            str(tmp_path / "no-projects.yaml"),
        )
        cfg = type("Cfg", (), {
            "topologies": {
                "valid": TopologyProfile(machines_yaml=str(valid)),
                "stale": TopologyProfile(
                    machines_yaml=str(tmp_path / "gone" / "machines.yaml"),
                ),
            },
        })()
        resolver = build_resolver(cfg)
        assert resolver is not None
        assert "host-a" in resolver.agents
        assert any("stale:" in error for error in resolver.topology_errors)

    def test_malformed_explicit_registry_is_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        invalid = tmp_path / "agents.json"
        invalid.write_text("{invalid json")
        monkeypatch.setenv(
            "AGENT_WORKTREES_PROJECTS_YAML",
            str(tmp_path / "no-projects.yaml"),
        )
        cfg = type("Cfg", (), {
            "topologies": {
                "invalid": TopologyProfile(agents_config=str(invalid)),
            },
        })()
        resolver = build_resolver(cfg)
        assert resolver is not None
        assert any("failed to parse" in error for error in resolver.topology_errors)


class TestDerivedAgentDefaults:
    """A profile's default copilot args/env are applied to derived agents."""

    def test_default_copilot_args_applied(self) -> None:
        ms = _topo_machines()
        agents = derive_topology_agents(
            ms, "dotfiles", [], None,
            default_copilot_args=["--model", "some-model", "--reasoning-effort", "high"],
        )
        assert agents["dev6"].copilot_args == [
            "--model", "some-model", "--reasoning-effort", "high",
        ]
        assert agents["dev6-wsl"].copilot_args[0] == "--model"

    def test_default_env_applied(self) -> None:
        ms = _topo_machines()
        agents = derive_topology_agents(
            ms, "dotfiles", [], None, default_env={"MY_DEFAULT": "1"},
        )
        assert agents["dev6"].env == {"MY_DEFAULT": "1"}

    def test_no_defaults_leaves_derived_bare(self) -> None:
        ms = _topo_machines()
        agents = derive_topology_agents(ms, "dotfiles", [], None)
        assert agents["dev6"].copilot_args == []
        assert agents["dev6"].env == {}


class TestEffectiveSpawnDefaults:
    """Machine-local topology profile wins per-dimension; else the in-repo config."""

    def test_repo_config_used_when_profile_empty(self) -> None:
        profile = TopologyProfile(machines_yaml="m.yaml")
        repo_cfg = RepoBridgeConfig(default_copilot_args=["--model", "repo-m"])
        args, env = _effective_spawn_defaults(profile, repo_cfg)
        assert args == ["--model", "repo-m"]
        assert env == {}

    def test_profile_overrides_repo(self) -> None:
        profile = TopologyProfile(
            machines_yaml="m.yaml", default_copilot_args=["--model", "local-m"],
        )
        repo_cfg = RepoBridgeConfig(default_copilot_args=["--model", "repo-m"])
        args, _ = _effective_spawn_defaults(profile, repo_cfg)
        assert args == ["--model", "local-m"]  # machine-local wins

    def test_per_dimension_precedence(self) -> None:
        # profile sets env only; repo sets copilot_args only -> each dimension
        # resolves independently.
        profile = TopologyProfile(machines_yaml="m.yaml", default_env={"K": "local"})
        repo_cfg = RepoBridgeConfig(default_copilot_args=["--model", "repo-m"])
        args, env = _effective_spawn_defaults(profile, repo_cfg)
        assert args == ["--model", "repo-m"]
        assert env == {"K": "local"}

    def test_no_repo_config_falls_back_to_profile(self) -> None:
        profile = TopologyProfile(
            machines_yaml="m.yaml", default_copilot_args=["--model", "local-m"],
        )
        args, _ = _effective_spawn_defaults(profile, None)
        assert args == ["--model", "local-m"]

    def test_both_empty(self) -> None:
        args, env = _effective_spawn_defaults(TopologyProfile(machines_yaml="m.yaml"), None)
        assert args == [] and env == {}

    def test_profile_explicitly_clears_repo_default(self) -> None:
        # A local profile that explicitly sets default_env={} overrides (clears) a
        # repo-provided default -- present-but-empty is distinct from not-provided.
        profile = TopologyProfile(machines_yaml="m.yaml", default_env={})
        repo_cfg = RepoBridgeConfig(
            default_copilot_args=["--model", "repo-m"], default_env={"K": "v"},
        )
        args, env = _effective_spawn_defaults(profile, repo_cfg)
        assert env == {}  # explicit local clear wins over the repo default
        assert args == ["--model", "repo-m"]  # copilot_args not set locally -> repo


class TestRelatedRemoteAgents:

    def test_remote_related_synthesized(self) -> None:
        ms = _topo_machines()
        related = [
            ("example-web", ["cloud1"], "agent-bridge"),
            ("SPO.Core", ["dev6"], "agent-bridge"),
            ("skip-me", ["cloud1"], "none"),
        ]
        local = ms["host-dev6"]  # we are "on" dev6
        agents = derive_topology_agents(ms, None, related, local)
        # Remote related repo -> <repo>@<machine>.
        assert "example-web@cloud1" in agents
        assert agents["example-web@cloud1"].project == "example-web"
        assert agents["example-web@cloud1"].host == "host-cloud1"
        assert agents["example-web@cloud1"].derived is True
        description = agents["example-web@cloud1"].description or ""
        assert "'example-web' on cloud1" in description
        assert "Remote development host." in description
        assert "capabilities: large builds" in description
        # Local related repo -> skipped (covered by projects.yaml discovery).
        assert "SPO.Core@dev6" not in agents
        # Non-agent-bridge delegate -> skipped.
        assert not any(n.startswith("skip-me") for n in agents)


class TestLoadControlPlaneProject:

    def test_dict_form(self, tmp_path: Path) -> None:
        p = tmp_path / "machines.yaml"
        p.write_text("control_plane:\n  project: dotfiles\nmachines: {}\n", encoding="utf-8")
        assert load_control_plane_project(p) == "dotfiles"

    def test_bare_string_form(self, tmp_path: Path) -> None:
        p = tmp_path / "machines.yaml"
        p.write_text("control_plane: dotfiles\nmachines: {}\n", encoding="utf-8")
        assert load_control_plane_project(p) == "dotfiles"

    def test_absent(self, tmp_path: Path) -> None:
        p = tmp_path / "machines.yaml"
        p.write_text("machines: {}\n", encoding="utf-8")
        assert load_control_plane_project(p) is None


class TestInferControlPlaneProject:
    """control_plane.project falls out of the live repo registry (agent flag +
    checkout paths) -- no hand-wired binding needed."""

    def _repos(self, root: Any) -> Any:
        # Normalized ``agent-worktrees repos list --json`` shape.
        return [
            {"name": "control-repo", "class": "worktree", "agent": True,
             "paths": {"windows": str(root / "control-repo")}},
            {"name": "other-repo", "class": "worktree", "agent": True,
             "paths": {"windows": str(root / "other-repo")}},
            {"name": "runtime-lib", "class": "worktree", "agent": False,
             "paths": {"windows": str(root / "runtime-lib")}},
        ]

    def test_owning_repo_inferred(self, tmp_path: Path) -> None:
        repo = tmp_path / "control-repo"
        repo.mkdir()
        m = repo / "machines.yaml"
        m.write_text("machines: {}\n", encoding="utf-8")
        assert infer_control_plane_project(self._repos(tmp_path), m) == "control-repo"

    def test_machines_yaml_nested_under_checkout(self, tmp_path: Path) -> None:
        # machines.yaml under a subdir of the checkout still resolves to the repo.
        repo = tmp_path / "control-repo"
        (repo / "config").mkdir(parents=True)
        m = repo / "config" / "machines.yaml"
        m.write_text("machines: {}\n", encoding="utf-8")
        assert infer_control_plane_project(self._repos(tmp_path), m) == "control-repo"

    def test_non_agent_repo_never_inferred(self, tmp_path: Path) -> None:
        # machines.yaml owned only by an agent:false repo -> no inference.
        repo = tmp_path / "runtime-lib"
        repo.mkdir()
        m = repo / "machines.yaml"
        m.write_text("machines: {}\n", encoding="utf-8")
        assert infer_control_plane_project(self._repos(tmp_path), m) is None

    def test_unowned_machines_yaml_returns_none(self, tmp_path: Path) -> None:
        m = tmp_path / "loose" / "machines.yaml"
        m.parent.mkdir()
        m.write_text("machines: {}\n", encoding="utf-8")
        assert infer_control_plane_project(self._repos(tmp_path), m) is None

    def test_longest_owning_path_wins(self, tmp_path: Path) -> None:
        # A nested agent repo checked out *inside* another wins over the ancestor.
        outer = tmp_path / "outer"
        inner = outer / "inner"
        inner.mkdir(parents=True)
        repos = [
            {"name": "outer", "class": "worktree", "agent": True,
             "paths": {"windows": str(outer)}},
            {"name": "inner", "class": "worktree", "agent": True,
             "paths": {"windows": str(inner)}},
        ]
        m = inner / "machines.yaml"
        m.write_text("machines: {}\n", encoding="utf-8")
        assert infer_control_plane_project(repos, m) == "inner"

    def test_empty_registry_returns_none(self, tmp_path: Path) -> None:
        m = tmp_path / "machines.yaml"
        m.write_text("machines: {}\n", encoding="utf-8")
        assert infer_control_plane_project([], m) is None


class TestLoadLocalRepos:

    def test_returns_empty_when_binstub_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "agent_bridge.agent_registry._agent_worktrees_bin", lambda: None,
        )
        assert load_local_repos() == []

    def test_child_env_scrubs_venv_markers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The child binstub must not inherit the parent's venv interpreter
        # context, or a uv-managed Python trips an _sre "SRE module mismatch".
        import subprocess as _sp
        monkeypatch.setattr(
            "agent_bridge.agent_registry._agent_worktrees_bin", lambda: "awt",
        )
        for var in ("VIRTUAL_ENV", "PYTHONHOME", "__PYVENV_LAUNCHER__", "PYTHONPATH"):
            monkeypatch.setenv(var, "leaked")
        captured = {}

        def _fake_run(argv: Any, **kw: Any) -> Any:
            import json as _json
            captured["env"] = kw.get("env")

            class _P:
                returncode = 0
                stdout = _json.dumps({"repos": [{"name": "r", "agent": True}]})

            return _P()

        monkeypatch.setattr(_sp, "run", _fake_run)
        out = load_local_repos()
        assert out == [{"name": "r", "agent": True}]
        env = captured["env"]
        assert env is not None
        for var in ("VIRTUAL_ENV", "PYTHONHOME", "__PYVENV_LAUNCHER__", "PYTHONPATH"):
            assert var not in env


class TestReposRegistryAgents:
    """<repo>@<machine> agents derived from the local machine's live registry
    (the normalized ``load_local_repos`` shape: dicts w/ name/class/agent/paths).
    """

    REPOS = [
        {"name": "web-app", "class": "worktree", "agent": True,
         "paths": {"windows": "D:\\Src\\web-app"}},
        {"name": "api-svc", "class": "worktree", "agent": True,
         "paths": {"windows": "D:\\Src\\api-svc"}},
        {"name": "docs-only", "class": "reference", "agent": False,
         "paths": {"windows": "D:\\Src\\docs-only"}},
    ]

    @pytest.mark.parametrize("policy", ["false", "'false'"])
    def test_local_repository_policy_veto_filters_every_topology_advertisement(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, policy: Any,
    ) -> None:
        ms = _topo_machines()
        local = ms["host-dev6"]
        row = {"name": "source-only", "agent": True, "paths": {"windows": str(tmp_path)}}
        initial = derive_topology_agents(ms, "source-only", [], local, "windows", [row])
        assert "source-only@dev6" in initial and "dev6" in initial
        config = tmp_path / ".copilot-extensions/agent-worktrees/config.yaml"
        config.parent.mkdir(parents=True)
        config.write_text(f"expose_agent: {policy}\n", encoding="utf-8")
        before = config.read_bytes()
        agents = derive_topology_agents(ms, "source-only", [], local, "windows", [row])
        assert "source-only@dev6" not in agents and "dev6" not in agents
        assert "expose_agent" in caplog.text
        assert row["agent"] is True and config.read_bytes() == before
        # A similarly named remote checkout is not governed by this host's files.
        assert "cloud1" in agents

    def test_local_loopback_repo_agents_without_control_plane(self) -> None:
        ms = _topo_machines()
        local = ms["host-dev6"]
        # No control_plane.project, no related -> the machine is STILL addressable
        # via each of its agent-backing checkouts.
        agents = derive_topology_agents(
            ms, None, [], local, "windows", self.REPOS,
        )
        assert "web-app@dev6" in agents
        assert agents["web-app@dev6"].project == "web-app"
        assert agents["web-app@dev6"].host == "host-dev6"
        assert agents["web-app@dev6"].ssh_environment == "windows"
        assert agents["web-app@dev6"].derived is True
        description = agents["web-app@dev6"].description or ""
        assert "'web-app' on dev6" in description
        assert "Primary development host." in description
        assert "capabilities: builds, tests" in description
        assert "api-svc@dev6" in agents
        # agent: false repo -> not emitted.
        assert not any(n.startswith("docs-only") for n in agents)

    def test_additive_alongside_control_plane(self) -> None:
        ms = _topo_machines()
        local = ms["host-dev6"]
        agents = derive_topology_agents(
            ms, "dotfiles", [], local, "windows", self.REPOS,
        )
        # Control-plane venue agent AND every repo-registry agent coexist.
        assert "dev6" in agents  # control-plane bare venue
        assert agents["dev6"].project == "dotfiles"
        assert "web-app@dev6" in agents
        assert "api-svc@dev6" in agents

    def test_elevated_repo_agent_born_requires_admin(self) -> None:
        """A repo in the elevated set yields a derived agent that is born
        ``requires_admin`` -- elevation is intrinsic to the repo, so the
        ``<repo>@<machine>`` agent routes elevated without a post-hoc patch."""
        ms = _topo_machines()
        local = ms["host-dev6"]
        agents = derive_topology_agents(
            ms, None, [], local, "windows", self.REPOS, {"web-app"},
        )
        assert agents["web-app@dev6"].requires_admin is True
        # api-svc is not elevated -> stays non-admin.
        assert agents["api-svc@dev6"].requires_admin is False

    def test_no_elevated_projects_defaults_non_admin(self) -> None:
        ms = _topo_machines()
        local = ms["host-dev6"]
        agents = derive_topology_agents(
            ms, None, [], local, "windows", self.REPOS,
        )
        assert agents["web-app@dev6"].requires_admin is False
        ms = _topo_machines()
        agents = derive_topology_agents(ms, None, [], None, "", self.REPOS)
        assert agents == {}

    def test_unreachable_local_env_skipped(self) -> None:
        # Local machine present, but our platform (wsl) has no matching env and
        # the machine is not ssh_ready -> not loopback, not reachable.
        data = {
            "machines": {
                "host-book2": {
                    "display_name": "book2",
                    "ssh": {
                        "ready": False,
                        "environments": [
                            {"name": "windows", "alias": "b2", "shell": "pwsh"},
                        ],
                    },
                },
            },
        }
        ms = parse_machines_yaml(data)
        local = ms["host-book2"]
        agents = derive_topology_agents(ms, None, [], local, "wsl", self.REPOS)
        assert agents == {}

    def test_existing_entry_not_overridden(self) -> None:
        ms = _topo_machines()
        local = ms["host-dev6"]
        # A prior source already emitted the name -> setdefault leaves it intact
        # (control_plane / related / explicit win over the repo-registry source).
        related = [("web-app", ["cloud1"], "agent-bridge")]  # remote, unrelated key
        agents = derive_topology_agents(
            ms, None, related, local, "windows", self.REPOS,
        )
        assert agents["web-app@dev6"].derived is True
        assert agents["web-app@dev6"].host == "host-dev6"

    def test_malformed_entries_ignored(self) -> None:
        ms = _topo_machines()
        local = ms["host-dev6"]
        repos = [
            "not-a-dict",
            {"class": "worktree", "agent": True},  # no name
            {"name": "", "agent": True},           # blank name
            {"name": "ok", "agent": True, "paths": {}},
        ]
        agents = derive_topology_agents(ms, None, [], local, "windows", repos)
        assert set(n for n in agents if "@" in n) == {"ok@dev6"}


class TestLoadRelatedEntries:

    def test_source_relation_does_not_declare_an_agent(self, tmp_path: Path) -> None:
        d = tmp_path / ".agent-worktrees"
        d.mkdir()
        (d / "related.yaml").write_text(
            "related:\n  source-only:\n    class: worktree\n"
            "    locus: { machines: [cloud1] }\n", encoding="utf-8",
        )
        related = _load_related_entries(tmp_path)
        ms = _topo_machines()
        assert derive_topology_agents(ms, None, related, ms["host-dev6"]) == {}

    @pytest.mark.parametrize("agent", [None, False, "true", 1])
    def test_repo_catalog_requires_literal_agent_opt_in(self, tmp_path: Path, agent: Any) -> None:
        ms = _topo_machines()
        row = {"name": "source-only", "class": "worktree", "paths": {"windows": str(tmp_path)}}
        if agent is not None:
            row["agent"] = agent
        assert infer_control_plane_project([row], tmp_path / "machines.yaml") is None
        assert derive_topology_agents(
            ms, None, [], ms["host-dev6"], "windows", [row],
        ) == {}

    def test_parses_locus_and_delegate(self, tmp_path: Path) -> None:
        d = tmp_path / ".agent-worktrees"
        d.mkdir()
        (d / "related.yaml").write_text(textwrap.dedent("""
            primary: example-web
            related:
              SPO.Core:
                locus: { machines: [dev6, cloud1] }
                delegate: { via: agent-bridge }
              PushChannel:
                locus: { machines: [dev6] }
                delegate: { via: none }
        """), encoding="utf-8")
        entries = dict((n, (m, d_)) for n, m, d_ in _load_related_entries(tmp_path))
        assert entries["SPO.Core"] == (["dev6", "cloud1"], "agent-bridge")
        assert entries["PushChannel"] == (["dev6"], "none")

    def test_missing_file(self, tmp_path: Path) -> None:
        assert _load_related_entries(tmp_path) == []


class TestReachability:
    """Only loopback or ssh_ready (machine,env) pairs are emitted (#168)."""

    UNREADY = {
        "control_plane": {"project": "dotfiles"},
        "machines": {
            "host-dev6": {
                "display_name": "dev6",
                "ssh": {
                    "ready": False,
                    "environments": [
                        {"name": "windows", "alias": "host-dev6", "shell": "pwsh"},
                        {"name": "wsl", "alias": "host-dev6-wsl", "shell": "bash"},
                    ],
                },
            },
            "host-cloud1": {
                "display_name": "cloud1",
                "ssh": {
                    "ready": False,
                    "environments": [
                        {"name": "windows", "alias": "host-cloud1", "shell": "pwsh"},
                    ],
                },
            },
        },
    }

    def test_unreachable_remote_skipped_but_loopback_kept(self) -> None:
        ms = parse_machines_yaml(self.UNREADY)
        local = ms["host-dev6"]
        # We are on dev6 (windows). Nothing is ssh_ready.
        agents = derive_topology_agents(ms, "dotfiles", [], local, "windows")
        # Local same-platform env -> loopback -> kept.
        assert "dev6" in agents
        # Cross-env (wsl) on the local box needs SSH -> unreachable -> skipped.
        assert "dev6-wsl" not in agents
        # Remote, not ssh_ready -> unreachable -> skipped.
        assert "cloud1" not in agents

    def test_all_skipped_without_local_machine_when_unready(self) -> None:
        ms = parse_machines_yaml(self.UNREADY)
        # No local machine + nothing ssh_ready -> nothing reachable.
        assert derive_topology_agents(ms, "dotfiles", [], None, "") == {}

    def test_related_remote_requires_ssh_ready(self) -> None:
        ms = parse_machines_yaml(self.UNREADY)
        local = ms["host-dev6"]
        related = [("example-web", ["cloud1"], "agent-bridge")]
        # cloud1 not ssh_ready -> related-remote agent skipped.
        agents = derive_topology_agents(ms, None, related, local, "windows")
        assert "example-web@cloud1" not in agents


class TestSplitRepoVenue:
    def test_no_at_is_bare(self) -> None:
        from agent_bridge.agent_registry import _split_repo_venue
        assert _split_repo_venue("dev6") == (None, "dev6")
        assert _split_repo_venue("codespace:foo") == (None, "codespace:foo")

    def test_repo_at_venue(self) -> None:
        from agent_bridge.agent_registry import _split_repo_venue
        assert _split_repo_venue("SPO.Core@dev6") == ("SPO.Core", "dev6")

    def test_namespaced_venue(self) -> None:
        from agent_bridge.agent_registry import _split_repo_venue
        assert _split_repo_venue("example-web@codespace:foo") == ("example-web", "codespace:foo")

    def test_empty_side_is_bare(self) -> None:
        from agent_bridge.agent_registry import _split_repo_venue
        assert _split_repo_venue("@dev6") == (None, "@dev6")
        assert _split_repo_venue("repo@") == (None, "repo@")


class TestVenueBoundResolve:
    def setup_method(self) -> None:
        self.machines = parse_machines_yaml(TOPO_MACHINES_DATA)
        self.agents = {
            "dev6": AgentConfig(
                name="dev6", host="host-dev6", ssh_environment="windows",
                project="dotfiles", derived=True,
            ),
        }

    @pytest.mark.asyncio
    async def test_repo_at_machine_rebinds_project_loopback(self) -> None:
        from unittest.mock import patch
        local = self.machines["host-dev6"]
        with patch(
            "agent_bridge.agent_registry._detect_local_machine",
            return_value=(local, "windows"),
        ):
            resolver = AgentResolver(self.agents, self.machines)
            target = await resolver.resolve_async("SPO.Core@dev6")
        # Loopback (dev6 windows == local) -> local spawn running SPO.Core.
        assert target.type == "local"
        assert target.project == "SPO.Core"

    @pytest.mark.asyncio
    async def test_repo_at_machine_rebinds_plugin_args_not_default_projects(self) -> None:
        # Regression: _resolve_static(venue) resolves plugin args for the
        # venue's own DEFAULT project ("dotfiles") before _bind_repo swaps
        # in the requested repo ("SPO.Core") -- the final copilot_args must
        # carry SPO.Core's plugin args, never dotfiles' stale ones.
        from unittest.mock import patch
        local = self.machines["host-dev6"]

        def _own(project: Any, cwd: Any=None) -> Any:
            return ["--plugin-dir", f"/own/{project}"]

        def _related(project: Any) -> Any:
            return ["--plugin-dir", f"/related/{project}"]

        with patch(
            "agent_bridge.agent_registry._detect_local_machine",
            return_value=(local, "windows"),
        ):
            resolver = AgentResolver(self.agents, self.machines)
            with (
                patch.object(resolver, "_own_plugin_args", side_effect=_own),
                patch.object(resolver, "_related_plugin_args", side_effect=_related),
            ):
                target = await resolver.resolve_async("SPO.Core@dev6")

        assert target.project == "SPO.Core"
        assert "/own/dotfiles" not in target.copilot_args
        assert "/related/dotfiles" not in target.copilot_args
        assert "/own/SPO.Core" in target.copilot_args
        assert "/related/SPO.Core" in target.copilot_args

    @pytest.mark.asyncio
    async def test_repo_at_machine_rebind_never_re_resolves_old_project(self) -> None:
        # Rebinding must build copilot_args from the configured base
        # (old_config.copilot_args) plus a single fresh resolution for the
        # final bound repo -- it must never re-resolve the venue's default
        # project's own/related plugin args a second time to compute a
        # suffix to strip, since that result isn't guaranteed to match the
        # one baked in during the initial venue resolution (a changed
        # setting or a transient failure would silently leave the default
        # project's plugins attached alongside the requested repo's).
        # _own_plugin_args/_related_plugin_args must therefore be called
        # with the OLD ("dotfiles") project exactly once (during the
        # initial venue resolution), never again during the rebind -- only
        # with the final bound ("SPO.Core") one.
        from unittest.mock import patch
        local = self.machines["host-dev6"]
        own_calls: list[str] = []
        related_calls: list[str] = []

        def _own(project: Any, cwd: Any=None) -> Any:
            own_calls.append(project)
            # Deliberately returns something DIFFERENT each time it's
            # called for "dotfiles" -- proves this project is never
            # re-resolved a second time (the old bug's exact failure mode).
            if project == "dotfiles":
                return ["--plugin-dir", f"/own/dotfiles-call-{len(own_calls)}"]
            return ["--plugin-dir", f"/own/{project}"]

        def _related(project: Any) -> Any:
            related_calls.append(project)
            return ["--plugin-dir", f"/related/{project}"]

        with patch(
            "agent_bridge.agent_registry._detect_local_machine",
            return_value=(local, "windows"),
        ):
            resolver = AgentResolver(self.agents, self.machines)
            with (
                patch.object(resolver, "_own_plugin_args", side_effect=_own),
                patch.object(resolver, "_related_plugin_args", side_effect=_related),
            ):
                target = await resolver.resolve_async("SPO.Core@dev6")

        assert own_calls.count("dotfiles") == 1
        assert related_calls.count("dotfiles") == 1
        assert "/own/dotfiles-call-1" not in target.copilot_args
        assert "/own/SPO.Core" in target.copilot_args
        assert "/related/SPO.Core" in target.copilot_args

    @pytest.mark.asyncio
    async def test_repo_at_machine_rebind_preserves_cwd_fallback(self) -> None:
        # Regression: a venue whose own project has no
        # registry anchor resolves its own-plugin args via the cwd fallback
        # (_own_plugin_args(project, cwd)). Rebinding to the SAME project
        # via `<repo>@<venue>` must still receive that fallback -- losing
        # `cwd` on the rebind call would silently drop those plugins even
        # though nothing about the actual target changed.
        from unittest.mock import patch
        local = self.machines["host-dev6"]
        agents = {
            "box": AgentConfig(
                name="box", project="demo", cwd="/checkout/demo", derived=True,
            ),
        }

        def _own(project: Any, cwd: Any=None) -> Any:
            if project == "demo" and cwd == "/checkout/demo":
                return ["--plugin-dir", "/from-cwd/demo"]
            return []

        with patch(
            "agent_bridge.agent_registry._detect_local_machine",
            return_value=(local, "windows"),
        ):
            resolver = AgentResolver(agents, self.machines)
            with patch.object(resolver, "_own_plugin_args", side_effect=_own):
                target = await resolver.resolve_async("demo@box")

        assert target.project == "demo"
        assert "/from-cwd/demo" in target.copilot_args

    @pytest.mark.asyncio
    async def test_repo_at_machine_rebind_different_project_ignores_venue_cwd(self) -> None:
        # Regression: the cwd fallback above is ONLY valid
        # when `repo` is the venue's own default project (genuinely the
        # same checkout) -- for any OTHER repo, `target.cwd` belongs to the
        # venue's default project, not the requested one, and must not be
        # passed at all, or the requested (different, unrelated) project
        # would silently resolve the venue's own checkout's plugins.
        from unittest.mock import patch
        local = self.machines["host-dev6"]
        agents = {
            "box": AgentConfig(
                name="box", project="demo", cwd="/checkout/demo", derived=True,
            ),
        }

        def _own(project: Any, cwd: Any=None) -> Any:
            if project == "demo" and cwd == "/checkout/demo":
                return ["--plugin-dir", "/from-cwd/demo"]
            if project == "other-repo" and cwd is None:
                return ["--plugin-dir", "/own/other-repo"]
            # Anything else (e.g. other-repo incorrectly given demo's cwd)
            # is the bug this test guards against.
            return ["--plugin-dir", "/WRONG"]

        with patch(
            "agent_bridge.agent_registry._detect_local_machine",
            return_value=(local, "windows"),
        ):
            resolver = AgentResolver(agents, self.machines)
            with patch.object(resolver, "_own_plugin_args", side_effect=_own):
                target = await resolver.resolve_async("other-repo@box")

        assert target.project == "other-repo"
        assert "/WRONG" not in target.copilot_args
        assert "/from-cwd/demo" not in target.copilot_args
        assert "/own/other-repo" in target.copilot_args

    @pytest.mark.asyncio
    async def test_repo_at_remote_machine_leaves_ssh_copilot_args_untouched(self) -> None:
        # Regression: a genuine-remote (non-loopback) venue
        # never had plugin args appended by _resolve_static in the first
        # place -- _bind_repo must not recompute a "stale suffix" for it and
        # risk stripping real, explicitly configured SSH args that happen to
        # coincide with what plugin resolution would have produced.
        from unittest.mock import patch

        agents = {
            "cloud1": AgentConfig(
                name="cloud1", host="host-cloud1", ssh_environment="windows",
                project="dotfiles", copilot_args=["--plugin-dir", "/own/dotfiles"],
                derived=True,
            ),
        }
        local = self.machines["host-dev6"]  # dispatcher is dev6, not cloud1

        def _own(project: Any, cwd: Any=None) -> Any:
            return ["--plugin-dir", f"/own/{project}"]

        with patch(
            "agent_bridge.agent_registry._detect_local_machine",
            return_value=(local, "windows"),
        ):
            resolver = AgentResolver(agents, self.machines)
            with patch.object(resolver, "_own_plugin_args", side_effect=_own):
                target = await resolver.resolve_async("SPO.Core@cloud1")

        assert target.type == "ssh"
        assert target.project == "SPO.Core"
        # The explicitly configured arg (coincidentally equal to what
        # _own_plugin_args("dotfiles") would produce) must survive untouched.
        assert target.copilot_args == ["--plugin-dir", "/own/dotfiles"]

    @pytest.mark.asyncio
    async def test_bare_venue_rebind_through_sender_repo_uses_final_project(self) -> None:
        # The other rebinding path: a bare machine resolved
        # via a namespace/bare candidate, then rebound through _bind_repo.
        # Exercise it the same way the venue-bound path is exercised above --
        # a bare local agent with no `host`, rebound onto a different repo.
        from unittest.mock import patch

        agents = {
            "box": AgentConfig(name="box", project="dotfiles", derived=True),
        }

        def _own(project: Any, cwd: Any=None) -> Any:
            return ["--plugin-dir", f"/own/{project}"]

        def _related(project: Any) -> Any:
            return ["--plugin-dir", f"/related/{project}"]

        resolver = AgentResolver(agents, self.machines)
        with (
            patch.object(resolver, "_own_plugin_args", side_effect=_own),
            patch.object(resolver, "_related_plugin_args", side_effect=_related),
        ):
            target = resolver._bind_repo(
                resolver._resolve_static("box"), "SPO.Core", "box",
            )

        assert target.project == "SPO.Core"
        assert "/own/dotfiles" not in target.copilot_args
        assert "/related/dotfiles" not in target.copilot_args
        assert "/own/SPO.Core" in target.copilot_args
        assert "/related/SPO.Core" in target.copilot_args

    @pytest.mark.asyncio
    async def test_explicit_repo_at_machine_agent_resolves_static(self) -> None:
        # A derived <repo>@<machine> entry that IS an exact registry key resolves
        # directly (loopback) -- it needs no bare venue agent to rebind onto.
        from unittest.mock import patch
        agents = {
            "web-app@dev6": AgentConfig(
                name="web-app@dev6", host="host-dev6",
                ssh_environment="windows", project="web-app", derived=True,
            ),
        }
        local = self.machines["host-dev6"]
        with patch(
            "agent_bridge.agent_registry._detect_local_machine",
            return_value=(local, "windows"),
        ):
            resolver = AgentResolver(agents, self.machines)
            target = await resolver.resolve_async("web-app@dev6")
        assert target.type == "local"
        assert target.project == "web-app"

    @pytest.mark.asyncio
    async def test_repo_at_machine_default_project_when_bare(self) -> None:
        from unittest.mock import patch
        local = self.machines["host-dev6"]
        with patch(
            "agent_bridge.agent_registry._detect_local_machine",
            return_value=(local, "windows"),
        ):
            resolver = AgentResolver(self.agents, self.machines)
            target = await resolver.resolve_async("dev6")
        # Bare venue keeps the control-plane default project.
        assert target.project == "dotfiles"

    @pytest.mark.asyncio
    async def test_cross_repo_to_command_venue_unsupported(self) -> None:
        # A namespace resolver whose resolve() has no `repo` kwarg -> a
        # <repo>@<venue> request must raise, not silently launch the default.
        class _NoRepoResolver:
            prefix = "widget"
            async def ensure_ready(self, name: Any) -> None: ...
            async def list_agents(self) -> Any: return []
            async def resolve(self, name: Any, *, extra_plugins: Any=()) -> Any:
                from agent_bridge.transport import SpawnTarget
                return SpawnTarget(type="command", spawn_command=["x"])
        resolver = AgentResolver({}, {})
        resolver.register_namespace_resolver(cast(NamespaceResolver, _NoRepoResolver()))
        with pytest.raises(ValueError, match="not supported"):
            await resolver.resolve_async("dotfiles@widget:thing")


class TestSenderRepoFallback:
    """Bare machine venue -> sender's repo (venue-default-else-sender, #173)."""

    def setup_method(self) -> None:
        self.machines = parse_machines_yaml(TOPO_MACHINES_DATA)
        self.agents = {
            "dev6": AgentConfig(
                name="dev6", host="host-dev6", ssh_environment="windows",
                project="dotfiles", derived=True,
            ),
            "SPO.Core": AgentConfig(
                name="SPO.Core", project="SPO.Core", auto_discovered=True,
            ),
        }

    def _resolver(self) -> Any:
        from unittest.mock import patch
        local = self.machines["host-dev6"]
        return patch(
            "agent_bridge.agent_registry._detect_local_machine",
            return_value=(local, "windows"),
        )

    @pytest.mark.asyncio
    async def test_bare_machine_uses_sender_repo(self) -> None:
        with self._resolver():
            r = AgentResolver(self.agents, self.machines)
            target = await r.resolve_async("dev6", sender_repo="SPO.Core")
        assert target.type == "local"
        assert target.project == "SPO.Core"  # sender repo, not the dotfiles default

    @pytest.mark.asyncio
    @pytest.mark.parametrize("qualifier", ["", "#session"])
    async def test_cwd_owning_harness_survives_knowledge_default(self, monkeypatch: pytest.MonkeyPatch, qualifier: Any) -> None:
        from agent_bridge import __main__ as cli
        from agent_bridge import caller_project, worktree_head

        self.agents["dev6"].project = "knowledge-fixture"
        monkeypatch.setattr(cli, "_PROJECT_OVERRIDE", None)
        monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "session")
        monkeypatch.setattr(cli, "_worktrees_get", lambda key: (
            "host/harness-fixture/wt" + qualifier if key == "owner-ref" else None
        ))
        monkeypatch.setattr(caller_project, "_caller_head", lambda wid, **kwargs: worktree_head.HeadInfo(
            tracked=True, active=True, head_session="session",
        ))
        sender_repo = cli._sender_repo()
        with self._resolver():
            resolver = AgentResolver(self.agents, self.machines)
            target = await resolver.resolve_async("dev6", sender_repo=sender_repo)
            explicit = await resolver.resolve_async(
                "product-fixture@dev6", sender_repo=sender_repo,
            )
        assert target.project == "harness-fixture"
        assert explicit.project == "product-fixture"

    @pytest.mark.asyncio
    async def test_bare_machine_no_sender_keeps_default(self) -> None:
        with self._resolver():
            r = AgentResolver(self.agents, self.machines)
            target = await r.resolve_async("dev6")
        assert target.project == "dotfiles"

    @pytest.mark.asyncio
    async def test_sender_equal_default_is_noop(self) -> None:
        with self._resolver():
            r = AgentResolver(self.agents, self.machines)
            target = await r.resolve_async("dev6", sender_repo="dotfiles")
        assert target.project == "dotfiles"

    @pytest.mark.asyncio
    async def test_sender_repo_does_not_override_project_agent(self) -> None:
        # A bare project agent (auto-discovered, not a machine venue) is NOT
        # a venue -- the sender repo must not rebind it.
        with self._resolver():
            r = AgentResolver(self.agents, self.machines)
            target = await r.resolve_async("SPO.Core", sender_repo="whatever")
        assert target.project == "SPO.Core"


class TestResolveRepoRemote:
    """#174: resolve a logical repo name -> git remote from the repos registry."""

    def _write(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: Any) -> None:
        p = tmp_path / "repos.yaml"
        p.write_text(body, encoding="utf-8")
        monkeypatch.setenv("AGENT_WORKTREES_REPOS_YAML", str(p))

    def test_reads_remote_from_registry(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge.agent_registry import resolve_repo_remote
        self._write(
            tmp_path, monkeypatch,
            "repos:\n  example-marketplace:\n    remote: https://x/example-marketplace\n",
        )
        assert resolve_repo_remote("example-marketplace") == "https://x/example-marketplace"

    def test_basename_fallback_is_case_insensitive(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge.agent_registry import resolve_repo_remote
        self._write(
            tmp_path, monkeypatch,
            "repos:\n  your-org/Example.Marketplace:\n    remote: https://x/d\n",
        )
        assert resolve_repo_remote("example-marketplace") == "https://x/d"

    def test_unknown_repo_is_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge.agent_registry import resolve_repo_remote
        self._write(tmp_path, monkeypatch, "repos:\n  other:\n    remote: https://x\n")
        assert resolve_repo_remote("nope") is None

    def test_missing_remote_field_is_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge.agent_registry import resolve_repo_remote
        self._write(tmp_path, monkeypatch, "repos:\n  x:\n    class: worktree\n")
        assert resolve_repo_remote("x") is None

    def test_missing_registry_is_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge.agent_registry import resolve_repo_remote
        monkeypatch.setenv(
            "AGENT_WORKTREES_REPOS_YAML", str(tmp_path / "absent.yaml")
        )
        assert resolve_repo_remote("x") is None


class _RepoRemoteAwareResolver(CliNamespaceResolver):
    """Codespace-like resolver that records repo + repo_remote it receives."""

    def __init__(self, prefix_val: Any="cs") -> None:
        super().__init__(prefix_val, "isolated-fixture-provider")
        self.seen: dict[str, Any] = {}

    @property
    def prefix(self) -> str:
        return self._prefix

    async def resolve(self, name: Any, *, extra_plugins: Any=(), repo: Any=None, repo_remote: Any=None) -> Any:
        self.seen = {"name": name, "repo": repo, "repo_remote": repo_remote}
        return SpawnTarget(type="command", spawn_command=["echo", name])

    async def list(self, *, timeout: float | None = None) -> list[NamespaceAgentInfo]:
        return []

    async def ensure_ready(self, name: Any) -> Any:
        return None


class _RepoOnlyResolver(_RepoRemoteAwareResolver):
    """Older provider: accepts repo but NOT repo_remote."""

    async def resolve(  # type: ignore[override]
        self, name: Any, *, extra_plugins: Any = (), repo: Any = None
    ) -> Any:
        self.seen = {"name": name, "repo": repo}
        return SpawnTarget(type="command", spawn_command=["echo", name])


@pytest.mark.usefixtures("registry_receiver")
class TestRepoRemoteThreading:
    """#174: agent-bridge threads repo_remote into <repo>@<venue> dispatch."""

    @pytest.mark.asyncio
    async def test_repo_remote_forwarded_to_resolver(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "agent_bridge.agent_registry.resolve_repo_remote",
            lambda repo: (
                "https://x/example-marketplace" if repo == "example-marketplace" else None
            ),
        )
        r = AgentResolver({}, {})
        pr = _RepoRemoteAwareResolver("cs")
        r.register_namespace_resolver(pr)
        await r.resolve_async("example-marketplace@cs:mycs")
        assert pr.seen["repo"] == "example-marketplace"
        assert pr.seen["repo_remote"] == "https://x/example-marketplace"
        assert pr.seen["name"] == "mycs"

    @pytest.mark.asyncio
    async def test_repo_only_resolver_still_works(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # repo_remote absent from the resolver signature -> silently dropped
        # (back-compat), while repo is still honored (no raise).
        monkeypatch.setattr(
            "agent_bridge.agent_registry.resolve_repo_remote",
            lambda repo: "https://x/example-marketplace",
        )
        r = AgentResolver({}, {})
        pr = _RepoOnlyResolver("cs2")
        r.register_namespace_resolver(pr)
        await r.resolve_async("example-marketplace@cs2:mycs")
        assert pr.seen == {"name": "mycs", "repo": "example-marketplace"}


def test_detect_local_machine_via_hostname_field(monkeypatch: pytest.MonkeyPatch) -> None:
    """A machine keyed by a friendly name self-detects via its `hostname:` field
    (the box's COMPUTERNAME differs from the machines.yaml key)."""
    from agent_bridge.agent_registry import _detect_local_machine
    machines = parse_machines_yaml({
        "machines": {
            "host-box1": {
                "display_name": "box1",
                "hostname": "cpc-tmich-oixui",
                "environment": "Windows 11",
            },
        }
    })
    monkeypatch.setattr("socket.gethostname", lambda: "CPC-tmich-OIXUI")
    machine, _platform = _detect_local_machine(machines)
    assert machine is not None
    assert machine.key == "host-box1"


class TestWorktreeDiscoveryEligibility:
    """The worktree-discovery crawl skips agents that opt out (spawn bodies)."""

    def test_crawl_excludes_worktree_discovery_false(self) -> None:
        import asyncio

        from agent_bridge.routes.worktrees import WorktreeDiscoveryCache

        agents = parse_agent_registry(SAMPLE_AGENTS)
        machines = parse_machines_yaml(SAMPLE_MACHINES_DATA)
        resolver = AgentResolver(agents, machines)

        cache = WorktreeDiscoveryCache()
        crawled: list[str] = []

        async def fake_crawl_agent(agent_name: Any, config: Any, resolver: Any, *, epoch: Any=None, classify: Any=True) -> Any:
            crawled.append(agent_name)
            return []

        cache._crawl_agent = fake_crawl_agent  # type: ignore[assignment]
        asyncio.run(cache.crawl(resolver))

        # local-agent + remote-agent have a project AND default worktree_discovery.
        assert "local-agent" in crawled
        assert "remote-agent" in crawled
        # pool-body-agent has a project but opted out -> never crawled/listed.
        assert "pool-body-agent" not in crawled
        # an agent without a project is ineligible regardless.
        assert "lambda-agent" not in crawled


class TestAgentWorktreesBinResolution:
    """`_agent_worktrees_bin` must not hand a POSIX caller the Windows `.cmd`
    shim when `shutil.which` misses (the daemon's systemd PATH omits
    ~/.local/bin). Regression for the 'Exec format error: agent-worktrees.cmd'
    that silently broke the ground-layer lineage writes."""

    def test_posix_fallback_prefers_extensionless_binstub(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import agent_bridge.agent_registry as ar

        # ~/.local/bin carries all three side by side, as on WSL.
        bindir = tmp_path / ".local" / "bin"
        bindir.mkdir(parents=True)
        (bindir / "agent-worktrees").write_text("#!/bin/sh\n")
        (bindir / "agent-worktrees.cmd").write_text("@echo off\n")
        (bindir / "agent-worktrees.ps1").write_text("# ps\n")

        import shutil as _sh
        monkeypatch.setattr(_sh, "which", lambda _n: None)  # daemon: not on PATH
        monkeypatch.setattr("agent_bridge.agent_registry.Path.home", classmethod(lambda cls: tmp_path))
        monkeypatch.setattr("agent_bridge.agent_registry.os.name", "posix")

        got = ar._agent_worktrees_bin()
        assert got is not None
        assert got.endswith("agent-worktrees")
        assert not got.endswith(".cmd")

    def test_windows_fallback_prefers_cmd(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import agent_bridge.agent_registry as ar

        bindir = tmp_path / ".local" / "bin"
        bindir.mkdir(parents=True)
        (bindir / "agent-worktrees").write_text("#!/bin/sh\n")
        (bindir / "agent-worktrees.cmd").write_text("@echo off\n")

        import shutil as _sh
        monkeypatch.setattr(_sh, "which", lambda _n: None)
        monkeypatch.setattr("agent_bridge.agent_registry.Path.home", classmethod(lambda cls: tmp_path))
        monkeypatch.setattr("agent_bridge.agent_registry.os.name", "nt")

        got = ar._agent_worktrees_bin()
        assert got is not None
        assert got.endswith("agent-worktrees.cmd")

    def test_which_hit_is_used_directly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import shutil as _sh

        import agent_bridge.agent_registry as ar
        monkeypatch.setattr(_sh, "which", lambda _n: "/usr/bin/agent-worktrees")
        assert ar._agent_worktrees_bin() == "/usr/bin/agent-worktrees"
