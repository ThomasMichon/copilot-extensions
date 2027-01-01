"""Trusted-container launch-auth shim tests."""

from __future__ import annotations

import os
import subprocess
import sys
import types
from pathlib import Path

import pytest
from agent_containers import container_shims


def test_git_credential_environment_is_launch_scoped_and_authoritative() -> None:
    assert container_shims.git_credential_environment() == {
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": "credential.helper",
        "GIT_CONFIG_VALUE_1": "/usr/local/bin/ado-auth-helper",
        "GIT_TERMINAL_PROMPT": "0",
    }


def test_relay_client_serves_github_from_launch_token(tmp_path: Path) -> None:
    client = tmp_path / "credential-relay-client.py"
    client.write_text(container_shims.RELAY_CLIENT, encoding="utf-8")
    token = "test-" + "github-token"
    result = subprocess.run(
        [sys.executable, str(client), "ado", "get"],
        input="protocol=https\nhost=github.com\n\n",
        capture_output=True,
        text=True,
        env={**os.environ, "GH_TOKEN": token},
        timeout=10,
        check=False,
    )

    assert result.returncode == 0
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    assert fields["username"] == "x-access-token"
    assert fields["password"] == token


def test_deploy_includes_git_credential_helper_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[str] = []
    monkeypatch.setattr(
        container_shims,
        "_docker_write",
        lambda container, path, content, mode="755": written.append(path),
    )

    container_shims.deploy("repo-1")

    assert container_shims.RELAY_CLIENT_PATH in written
    assert container_shims.AZURE_HELPER_PATH in written
    assert container_shims.ADO_HELPER_PATH in written


def test_ensure_agent_worktrees_is_noop_when_already_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(container_shims, "_agent_worktrees_ready", lambda *a, **k: True)
    monkeypatch.setattr(
        container_shims, "_agent_worktrees_payload_ready", lambda *a, **k: True
    )
    monkeypatch.setattr(container_shims, "_container_home", lambda *a, **k: "/home/vscode")
    monkeypatch.setattr(
        container_shims,
        "_agent_worktrees_payload_paths",
        lambda home: ("/home/vscode/.agent-worktrees/payload-src", "/payload-root"),
    )
    monkeypatch.setattr(
        container_shims,
        "_deploy_agent_worktrees_wrapper",
        lambda container, payload_root=None: None,
    )

    container_shims.ensure_agent_worktrees("repo-1", user="vscode")


def test_agent_worktrees_ready_requires_the_launch_script_too(monkeypatch: pytest.MonkeyPatch) -> None:
    # A live-confirmed bug: `agent-worktrees --version` succeeding is NOT
    # sufficient -- the lean `install.sh provision` mode deploys only the CLI,
    # never `scripts/launch-command.sh`, which `embody`'s own detached-launch
    # command names directly. Without it every detached launch failed with an
    # opaque not-ready-timeout (the launch command itself never ran).
    exec_calls: list[str] = []
    exists_checks: list[str] = []

    def fake_exec(
        container: str, command: str, *, user: str, env: dict[str, str] | None = None, timeout: float = 30.0,
    ) -> types.SimpleNamespace:
        exec_calls.append(command)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(container_shims, "_docker_exec", fake_exec)

    def fake_exists(container: str, path: str, *, user: str = "0", timeout: float = 30.0) -> bool:
        exists_checks.append(path)
        return "launch-command.sh" in path

    monkeypatch.setattr(container_shims, "_docker_exists", fake_exists)

    assert container_shims._agent_worktrees_ready(
        "repo-1", user="vscode", home="/home/vscode",
    ) is True
    assert any("--version" in c for c in exec_calls)
    assert "/home/vscode/.agent-worktrees/scripts/launch-command.sh" in exists_checks


def test_agent_worktrees_ready_false_when_launch_script_missing() -> None:
    exists_calls: list[tuple[object, ...]] = []

    def fake_exists(*args: object, **kwargs: object) -> bool:
        exists_calls.append(args)
        return False

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            container_shims,
            "_docker_exec",
            lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="", stderr=""),
        )
        mp.setattr(container_shims, "_docker_exists", fake_exists)
        ready = container_shims._agent_worktrees_ready(
            "repo-1", user="vscode", home="/home/vscode",
        )
    assert ready is False
    assert exists_calls  # the launch-script check actually ran


def test_ensure_agent_worktrees_persists_local_payload_and_external_uv_sources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    payload_root = repo_root / "plugins" / "agent-worktrees"
    libs_root = repo_root / "libs"
    (payload_root / "scripts").mkdir(parents=True)
    (payload_root / "scripts" / "install.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (payload_root / "pyproject.toml").write_text(
        """
[project]
name = "agent-worktrees"

[tool.uv.sources]
agent-lazy-cli-dispatch = { path = "../../libs/lazy-cli-dispatch", editable = true }
agent-procutil = { path = "libs/agent-procutil" }
""".strip(),
        encoding="utf-8",
    )
    (payload_root / "libs" / "agent-procutil").mkdir(parents=True)
    (libs_root / "lazy-cli-dispatch" / "src").mkdir(parents=True)

    ready = iter([False, True])
    exec_calls: list[tuple[str, str]] = []
    cp_calls: list[tuple[Path, str]] = []
    wrappers: list[tuple[str, str | None]] = []

    def fake_exec(
        container: str, command: str, *, user: str, env: dict[str, str] | None = None, timeout: float = 30.0,
    ) -> types.SimpleNamespace:
        exec_calls.append((user, command))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(container_shims, "_agent_worktrees_payload_root", lambda: payload_root)
    monkeypatch.setattr(container_shims, "_agent_worktrees_ready", lambda *a, **k: next(ready))
    monkeypatch.setattr(container_shims, "_container_home", lambda *a, **k: "/home/vscode")
    monkeypatch.setattr(container_shims, "_docker_exists", lambda *a, **k: False)
    monkeypatch.setattr(container_shims, "_host_uv_index", lambda: "https://feed/simple/")
    monkeypatch.setattr(container_shims, "_docker_exec", fake_exec)
    monkeypatch.setattr(
        container_shims,
        "_docker_cp",
        lambda source, container, target_dir, *, timeout=120.0: cp_calls.append(
            (source, target_dir)
        ),
    )
    monkeypatch.setattr(
        container_shims,
        "_deploy_agent_worktrees_wrapper",
        lambda container, payload_root=None: wrappers.append((container, payload_root)),
    )

    container_shims.ensure_agent_worktrees("repo-1", user="vscode")

    assert wrappers == [
        ("repo-1", "/home/vscode/.agent-worktrees/payload-src/plugins/agent-worktrees")
    ]
    payload_targets = {source: target_dir for source, target_dir in cp_calls}
    assert payload_targets[payload_root] == "/home/vscode/.agent-worktrees/payload-src/plugins"
    assert payload_targets[libs_root] == "/home/vscode/.agent-worktrees/payload-src"
    install = next(
        command for user, command in exec_calls if "bash scripts/install.sh install" in command
    )
    assert "cd '/home/vscode/.agent-worktrees/payload-src/plugins/agent-worktrees'" in install
    assert "--install-dir '/home/vscode/.agent-worktrees'" in install
    assert any(
        command.startswith("rm -rf '/home/vscode/.agent-worktrees/payload-src'")
        for _, command in exec_calls
    )
    assert any(".payload-sync-complete" in command for _, command in exec_calls)


def test_ensure_agent_worktrees_surfaces_install_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    exec_calls: list[str] = []

    monkeypatch.setattr(
        container_shims,
        "_agent_worktrees_payload_root",
        lambda: Path("/host/plugins/agent-worktrees"),
    )
    monkeypatch.setattr(
        container_shims,
        "_agent_worktrees_copy_sources",
        lambda payload_root: (Path("/host"), [Path("/host/plugins/agent-worktrees")]),
    )
    monkeypatch.setattr(container_shims, "_agent_worktrees_ready", lambda *a, **k: False)
    monkeypatch.setattr(container_shims, "_container_home", lambda *a, **k: "/home/vscode")
    monkeypatch.setattr(container_shims, "_docker_exists", lambda *a, **k: False)
    monkeypatch.setattr(container_shims, "_docker_cp", lambda *a, **k: None)
    monkeypatch.setattr(container_shims, "_deploy_agent_worktrees_wrapper", lambda *a, **k: None)

    monkeypatch.setattr(container_shims, "_host_uv_index", lambda: "https://feed/simple/")

    def fake_exec(
        container: str, command: str, *, user: str, env: dict[str, str] | None = None, timeout: float = 30.0,
    ) -> types.SimpleNamespace:
        exec_calls.append(command)
        if "bash scripts/install.sh install" in command:
            return types.SimpleNamespace(returncode=23, stdout="", stderr="network down")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(container_shims, "_docker_exec", fake_exec)

    with pytest.raises(RuntimeError, match="could not install agent-worktrees"):
        container_shims.ensure_agent_worktrees("repo-1", user="vscode")

    assert any(
        command.startswith("rm -rf '/home/vscode/.agent-worktrees/payload-src'")
        for command in exec_calls
    )


def test_ensure_agent_worktrees_repairs_old_ready_install_without_reinstall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready = iter([True, True])
    exec_calls: list[str] = []
    wrappers: list[tuple[str, str | None]] = []

    def fake_exec(
        container: str, command: str, *, user: str, env: dict[str, str] | None = None, timeout: float = 30.0,
    ) -> types.SimpleNamespace:
        exec_calls.append(command)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(container_shims, "_agent_worktrees_ready", lambda *a, **k: next(ready))
    monkeypatch.setattr(container_shims, "_agent_worktrees_payload_ready", lambda *a, **k: False)
    monkeypatch.setattr(container_shims, "_container_home", lambda *a, **k: "/home/vscode")
    monkeypatch.setattr(container_shims, "_docker_exists", lambda *a, **k: True)
    monkeypatch.setattr(
        container_shims,
        "_agent_worktrees_payload_paths",
        lambda home: ("/home/vscode/.agent-worktrees/payload-src", "/payload-root"),
    )
    monkeypatch.setattr(
        container_shims,
        "_sync_agent_worktrees_payload",
        lambda *a, **k: "/payload-root",
    )
    monkeypatch.setattr(
        container_shims,
        "_deploy_agent_worktrees_wrapper",
        lambda container, payload_root=None: wrappers.append((container, payload_root)),
    )
    monkeypatch.setattr(container_shims, "_docker_exec", fake_exec)

    container_shims.ensure_agent_worktrees("repo-1", user="vscode")

    assert wrappers == [("repo-1", "/payload-root")]
    assert not any("bash scripts/install.sh install" in command for command in exec_calls)


def test_ensure_agent_worktrees_workspace_registered_runs_idempotent_register(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, str]] = []

    def fake_exec(
        container: str, command: str, *, user: str, env: dict[str, str] | None = None, timeout: float = 30.0,
    ) -> types.SimpleNamespace:
        calls.append((container, user, command))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(container_shims, "_docker_exec", fake_exec)

    container_shims.ensure_agent_worktrees_workspace_registered(
        "repo-1",
        user="vscode",
        workspace_folder="/workspaces/example-web",
    )

    assert calls == [
        (
            "repo-1",
            "vscode",
            "set -euo pipefail; cd '/workspaces/example-web'; "
            "'/usr/local/bin/agent-worktrees' register 'example-web' --repo-dir '/workspaces/example-web' --base-repo </dev/null",
        )
    ]


def test_workspace_base_repo_reconcile_prefix_rejects_invalid_paths() -> None:
    assert container_shims.workspace_base_repo_reconcile_prefix("") == ""
    assert container_shims.workspace_base_repo_reconcile_prefix("relative/path") == ""
    assert container_shims.workspace_base_repo_reconcile_prefix("/bad\x00path") == ""


def test_workspace_base_repo_reconcile_prefix_is_posix_and_stdout_silent() -> None:
    prefix = container_shims.workspace_base_repo_reconcile_prefix("/workspaces/example-repo")
    assert prefix.startswith("{ ") and prefix.endswith("; }")
    assert '[ -n "$_aw_ctx" ] || [ -f "$_aw_root/repos.yaml" ]' in prefix
    assert "register-project-entry" in prefix
    assert "</dev/null >/dev/null 2>&1" in prefix
    assert "agent-worktrees register " not in prefix


@pytest.mark.parametrize("disable_yaml", [False, True])
def test_base_repo_detect_script_identifies_only_non_base_worktree_anchor(
    tmp_path: Path, disable_yaml: bool,
) -> None:
    import subprocess
    import sys

    workspace = tmp_path / "workspaces" / "example-repo"
    workspace.mkdir(parents=True)
    other = tmp_path / "workspaces" / "other-repo"
    other.mkdir(parents=True)
    reg = tmp_path / "registry"
    reg.mkdir()

    def run_detect(*, home: Path | None = None) -> str:
        script = container_shims._BASE_REPO_DETECT_SCRIPT
        if disable_yaml:
            script = "import sys; sys.modules['yaml'] = None\n" + script
        env = dict(os.environ)
        if home is not None:
            env["HOME"] = str(home)
            env["USERPROFILE"] = str(home)
        result = subprocess.run(
            [sys.executable, "-c", script, str(reg), str(workspace)],
            capture_output=True, text=True, check=True, env=env,
        )
        return result.stdout.strip()

    # 1. Missing repos.yaml -> empty
    assert run_detect() == ""

    # 2. Registered worktree-class anchor without base_repo: true -> detected
    (reg / "repos.yaml").write_text(
        f"repos:\n  example-repo:\n    class: worktree\n    linux: '{workspace}'\n"
        f"  other-repo:\n    class: worktree\n    linux: '{other}'\n",
        encoding="utf-8",
    )
    (reg / "projects.yaml").write_text(
        "schema_version: 2\nprojects:\n  example-repo:\n    expose_agent: true\n",
        encoding="utf-8",
    )
    assert run_detect() == "example-repo"

    # 2b. Home-relative path (~/workspaces/example-repo) -> detected
    (reg / "repos.yaml").write_text(
        "repos:\n  example-repo:\n    class: worktree\n    linux: ~/workspaces/example-repo\n",
        encoding="utf-8",
    )
    assert run_detect(home=tmp_path) == "example-repo"

    # 3. Once base_repo: true is set -> no-op
    (reg / "projects.yaml").write_text(
        "schema_version: 2\nprojects:\n  example-repo:\n    base_repo: true\n",
        encoding="utf-8",
    )
    assert run_detect() == ""

    # 4. Non-worktree class (reference / singleton) -> no-op
    (reg / "repos.yaml").write_text(
        f"repos:\n  example-repo:\n    class: reference\n    linux: '{workspace}'\n",
        encoding="utf-8",
    )
    (reg / "projects.yaml").write_text("schema_version: 2\nprojects: {}\n", encoding="utf-8")
    assert run_detect() == ""

    # 5. Unsafe project name with shell metacharacters -> refused
    (reg / "repos.yaml").write_text(
        f"repos:\n  'bad;name':\n    class: worktree\n    linux: '{workspace}'\n",
        encoding="utf-8",
    )
    assert run_detect() == ""


def test_acp_launch_includes_workspace_base_repo_reconcile_without_detach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse
    import subprocess as sp
    from agent_containers import __main__ as cli
    from agent_containers import copilot_process_auth as process_auth
    from agent_containers.config import ContainersConfig, FleetConfig

    captured: list[str] = []
    config = ContainersConfig(
        fleets={"demo": FleetConfig(image="demo:latest", workspace_folder="/workspaces/example-repo")},
    )
    fleet = config.fleets["demo"]
    args = argparse.Namespace(name="demo-1", stdio=False)

    def _capture_remote(cmd: str, env: str | None) -> str:
        captured.append(cmd)
        return cmd

    monkeypatch.setattr(cli, "host_gh_token", lambda: None)
    monkeypatch.setattr(cli, "container_environment", lambda *a, **k: {})
    monkeypatch.setattr(process_auth, "stage_env", lambda *a, **k: "/tmp/env")
    monkeypatch.setattr(process_auth, "prepare_launch", lambda *a, **k: None)
    monkeypatch.setattr(process_auth, "wrap_command", lambda cmd, _auth: cmd)
    monkeypatch.setattr(cli, "prepare_ssh_config", lambda *a, **k: types.SimpleNamespace(alias="demo-1"))
    monkeypatch.setattr(cli, "cleanup_remote_env", lambda *a, **k: None)
    monkeypatch.setattr(cli, "build_remote_command", _capture_remote)
    monkeypatch.setattr(cli, "build_ssh_command", lambda *a, **k: ["ssh", "demo-1"])
    monkeypatch.setattr(
        sp,
        "run",
        lambda *a, **k: types.SimpleNamespace(returncode=0),
    )
    monkeypatch.setattr(
        cli,
        "_runtime_drivers",
        lambda: types.SimpleNamespace(
            launch_plan=lambda _f, _n, _r: types.SimpleNamespace(driver=None, agent_relay=False, ssh=True),
        ),
    )

    rc = cli._launch_container_agent(
        args, config, fleet, "trusted", "vscode", "copilot --acp",
    )
    assert rc == 0
    assert len(captured) == 1
    assert "register-project-entry" in captured[0]
    assert "--base-repo </dev/null >/dev/null 2>&1" in captured[0]
    assert captured[0].endswith("repository_policy_launch")


def test_attached_launch_reconciles_after_sourcing_remote_env_and_preserves_manager_args() -> None:
    import shlex
    from agent_containers import copilot_process_auth as process_auth
    from agent_containers.plugin_preparation import attached_launch_command

    workspace = "/workspaces/example-repo"
    base_cmd = attached_launch_command("bash -lc 'agent-worktrees copilot --anchor'", workspace)
    reconcile = container_shims.workspace_base_repo_reconcile_prefix(workspace)
    words = shlex.split(base_cmd)
    assert len(words) == 3 and words[:2] == ["bash", "-lc"]
    combined = f"bash -lc {shlex.quote(f'{reconcile} && {words[2]}')}"
    wrapped = process_auth.wrap_manager_shell(combined, "/tmp/auth-dir/auth.env", "/tmp/remote.env")
    # Preparation gates the single exec bash -lc wrapper, remote_env is sourced
    # BEFORE reconciliation runs, and manager args stay appended at the end.
    final = 'bash "/tmp/prep.sh" >&2 && ' + wrapped
    assert final.startswith('bash "/tmp/prep.sh" >&2 && exec bash -lc ')
    inner = shlex.split(wrapped)[3]
    assert inner.index(". /tmp/remote.env") < inner.index("register-project-entry")
    assert inner.index("register-project-entry") < inner.index("agent-worktrees copilot --anchor")
    assert inner.index("agent-worktrees copilot --anchor") < inner.index("--launch-result-file=")
    assert "--copilot-process-launcher=" in inner


def test_base_repo_detect_script_uses_context_selected_registry_without_legacy_fallback(
    tmp_path: Path,
) -> None:
    import json

    workspace = tmp_path / "workspaces" / "example-repo"
    workspace.mkdir(parents=True)
    legacy_reg = tmp_path / "legacy-empty"
    legacy_reg.mkdir()
    cell_plugin_root = tmp_path / "cells" / "c1" / "plugins" / "agent-worktrees"
    cell_plugin_root.mkdir(parents=True)
    ctx_file = cell_plugin_root / "install.json"
    ctx_file.write_text(json.dumps({"pluginRoot": str(cell_plugin_root)}), encoding="utf-8")
    (cell_plugin_root / "repos.yaml").write_text(
        f"repos:\n  example-repo:\n    class: worktree\n    linux: '{workspace}'\n",
        encoding="utf-8",
    )
    (cell_plugin_root / "projects.yaml").write_text(
        "schema_version: 2\nprojects:\n  example-repo:\n    expose_agent: true\n",
        encoding="utf-8",
    )

    env = {**os.environ, "COPILOT_EXTENSIONS_CONTEXT": str(ctx_file)}
    result = subprocess.run(
        [sys.executable, "-c", container_shims._BASE_REPO_DETECT_SCRIPT, str(legacy_reg), str(workspace)],
        capture_output=True, text=True, check=True, env=env,
    )
    assert result.stdout.strip() == "example-repo"

    # Invalid/mismatched pluginRoot in context must fail closed and never fall back to legacy.
    (legacy_reg / "repos.yaml").write_text(
        f"repos:\n  legacy-repo:\n    class: worktree\n    linux: '{workspace}'\n",
        encoding="utf-8",
    )
    bad_ctx = tmp_path / "bad-install.json"
    bad_ctx.write_text(json.dumps({"pluginRoot": str(legacy_reg)}), encoding="utf-8")
    bad_env = {**os.environ, "COPILOT_EXTENSIONS_CONTEXT": str(bad_ctx)}
    bad_result = subprocess.run(
        [sys.executable, "-c", container_shims._BASE_REPO_DETECT_SCRIPT, str(legacy_reg), str(workspace)],
        capture_output=True, text=True, check=True, env=bad_env,
    )
    assert bad_result.stdout.strip() == ""
