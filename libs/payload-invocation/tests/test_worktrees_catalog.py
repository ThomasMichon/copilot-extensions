"""Contract tests for the agent-worktrees payload command catalog."""
from __future__ import annotations
from typing import Any, cast

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from test_command_binding import _catalog_environment

REPO = Path(__file__).resolve().parents[3]
PLUGIN = REPO / "plugins" / "agent-worktrees"


def _catalog(context: str) -> dict[str, Any]:
    match = re.search(r"```json\n(.*)\n```", context)
    assert match
    return cast(dict[str, Any], json.loads(match.group(1)))


@pytest.mark.skipif(os.name == "nt", reason="POSIX catalog test")
def test_posix_catalog_uses_nested_payload_command(tmp_path: Path) -> None:
    env = _catalog_environment({
        "home": tmp_path, "payload": PLUGIN,
        "environment": {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)},
    })
    result = subprocess.run(
        ["bash", str(PLUGIN / "scripts" / "emit-command-catalog.sh")],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    envelope = json.loads(result.stdout)
    command = _catalog(envelope["additionalContext"])["commands"][0]
    assert command["argv"] == [
        str(PLUGIN / "bin" / "payload" / "agent-worktrees")
    ]
    assert command["availability"] == "ready"


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh is not installed")
def test_powershell_catalog_uses_nested_payload_command(tmp_path: Path) -> None:
    pwsh = shutil.which("pwsh")
    assert pwsh
    env = _catalog_environment({
        "home": tmp_path, "payload": PLUGIN,
        "environment": {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)},
    })
    result = subprocess.run(
        [
            pwsh,
            "-NoProfile",
            "-File",
            str(PLUGIN / "scripts" / "emit-command-catalog.ps1"),
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    envelope = json.loads(result.stdout)
    command = _catalog(envelope["additionalContext"])["commands"][0]
    assert command["argv"] == [
        str(PLUGIN / "bin" / "payload" / "agent-worktrees.ps1")
    ]
    assert command["availability"] == "ready"


def test_hooks_emit_payload_command_catalog() -> None:
    hooks = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))
    session_start = hooks["hooks"]["sessionStart"]
    direct = [
        hook for hook in session_start if "emit-command-catalog" in hook["bash"]
    ]
    if direct:
        catalog = direct[0]
        assert "COPILOT_PLUGIN_ROOT" in catalog["bash"]
        assert "COPILOT_PLUGIN_ROOT" in catalog["powershell"]
        assert "printf '{}'" in catalog["bash"]
        assert "Write('{}')" in catalog["powershell"]
        return
    # Exact-session-writer wiring: hook_client.py composes the catalog
    # internally (see hook_client.py's _command_catalog_context) rather than
    # the sessionStart hook emitting it directly.
    writer = next(
        hook for hook in session_start if "hook_client.py" in hook["bash"]
    )
    assert "COPILOT_PLUGIN_ROOT" in writer["bash"]
    assert "COPILOT_PLUGIN_ROOT" in writer["powershell"]
    client = (PLUGIN / "scripts" / "hook_client.py").read_text(encoding="utf-8")
    assert any(emitter in client for emitter in (
        "emit-command-catalog", "_RUNTIME.payload_commands(",
    ))


@pytest.mark.skipif(os.name == "nt", reason="POSIX payload command test")
def test_posix_nested_payload_command_resolves_plugin_root(tmp_path: Path) -> None:
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(tmp_path),
            "COPILOT_PLUGIN_ROOT": str(PLUGIN),
            "AGENT_WORKTREES_NO_SELFPROVISION": "1",
        }
    )
    result = subprocess.run(
        [str(PLUGIN / "bin" / "payload" / "agent-worktrees"), "status"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "payload context mismatch" not in result.stderr
    assert "runtime not provisioned" in result.stderr


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh is not installed")
def test_powershell_nested_payload_command_resolves_plugin_root(
    tmp_path: Path,
) -> None:
    pwsh = shutil.which("pwsh")
    assert pwsh
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "COPILOT_PLUGIN_ROOT": str(PLUGIN),
            "AGENT_WORKTREES_NO_SELFPROVISION": "1",
        }
    )
    result = subprocess.run(
        [
            pwsh,
            "-NoProfile",
            "-File",
            str(PLUGIN / "bin" / "payload" / "agent-worktrees.ps1"),
            "status",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "payload context mismatch" not in result.stderr
    assert "runtime not provisioned" in result.stderr


@pytest.mark.parametrize("host", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize("route", ["dispatcher", "app", "old-slot", "readiness", "inherited", "native-stdin"])
def test_worktrees_powershell_launcher_preserves_object_input(
    tmp_path: Path, host: str, route: str,
) -> None:
    executable = shutil.which(host)
    if executable is None:
        pytest.skip(f"{host} unavailable")

    def quote(value: str | Path) -> str:
        return "'" + str(value).replace("'", "''") + "'"

    payload = tmp_path / "payload"
    home = tmp_path / "home"
    scripts = payload / "scripts"
    scripts.mkdir(parents=True)
    home.mkdir()
    shim = payload / "bin" / "payload" / "agent-worktrees.ps1"
    shim.parent.mkdir(parents=True)
    shutil.copy2(PLUGIN / "bin/payload/agent-worktrees.ps1", shim)
    shutil.copy2(PLUGIN / "plugin.json", payload)
    terminal = payload / "bin/terminal-launch.ps1"
    if route in ("inherited", "native-stdin"):
        shutil.copy2(REPO / "worktree-manager/bin/terminal-launch.ps1", terminal)
        (scripts / "daemon_instances.ps1").write_text(
            "function Invoke-DaemonInstanceRequest {\n"
            "    return @{returncode=0; stderr=''; stdout='"
            '{"package":"agent_worktrees","capability":"ce-terminal-launch-v1"}'
            "'}\n}\n", encoding="ascii",
        )
    else:
        terminal.write_text("throw 'must not query terminal'\n", encoding="ascii")

    reader = (
        "import json,sys\n"
        "print(json.dumps({'lines':sys.stdin.read().splitlines(),'args':sys.argv[1:]}))\n"
        "raise SystemExit(17)\n"
    )
    (scripts / "versioned_runtime_probe.py").write_text(reader, encoding="ascii")
    (scripts / "command-errors.pyz").write_text(reader, encoding="ascii")
    source = (PLUGIN / "scripts/invoke-payload-runtime.ps1").read_text(encoding="utf-8")
    capture = source[source.index("$hasPipelineInput ="):source.index("$payloadRoot =")]
    dispatch = source[source.index("function ConvertTo-WorktreesNativeArguments"):source.index(
        "$python = Resolve-AgentWorktreesRuntime",
    )]
    (scripts / "invoke-payload-runtime.ps1").write_text(
        "$ErrorActionPreference = 'Stop'\n$forwardArgs = @($args)\n"
        + capture + f"$readinessEntry = ${str(route == 'readiness').lower()}\n"
        + "$context = $null\n$scriptDir = $PSScriptRoot\n"
        + f"$payloadRoot = {quote(payload)}\n$runtimeRoot = {quote(home)}\n"
        + "function Exit-WorktreesEntry { exit $args[0] }\n"
        + dispatch + f"\nInvoke-AgentWorktreesRuntime {quote(sys.executable)}\n",
        encoding="utf-8",
    )
    if route in ("app", "old-slot"):
        suite = home / ".copilot-extensions"
        app = suite / "apps/agent-worktrees"
        slot = app / "versions/1.0"
        slot.mkdir(parents=True)
        (suite / "install-footprint").write_text("new\n", encoding="ascii")
        (app / "current-version").write_text("1.0\n", encoding="ascii")
        (slot / shim.name).write_text(
            ("# launcher-capability: pipeline-input/v1\n" if route == "app" else "")
            + "$OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
            + f"(Get-Variable input -ValueOnly) | & {quote(sys.executable)} "
            + f"{quote(scripts / 'command-errors.pyz')} @args\nexit $LASTEXITCODE\n",
            encoding="utf-8",
        )
    environment = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(("AGENT_", "COPILOT_", "CE_TERMINAL_"))
    }
    environment.update(HOME=str(home), USERPROFILE=str(home))
    if route == "inherited":
        request = tmp_path / "request.json"
        request.write_text(json.dumps({"version": 1, "nonce": "a" * 32, "host_pid": os.getpid()}), encoding="ascii")
        environment["CE_TERMINAL_LAUNCH"] = str(request)
    invocation = (
        ["-File", str(shim), "argument with spaces"]
        if route == "native-stdin" else
        ["-Command", f"'a value', ('caf' + [char]233) | & {quote(shim)} 'argument with spaces'; exit $LASTEXITCODE"]
    )
    result = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", *invocation],
        input="a value\ncaf\u00e9\n" if route == "native-stdin" else None, encoding="utf-8",
        cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=25,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 17, result.stdout + result.stderr
    payload_output = json.loads(result.stdout)
    assert payload_output["lines"] == ["a value", "caf\u00e9"]
    assert payload_output["args"][-1] == "argument with spaces"
    assert (len(payload_output["args"]) == 1) is (route == "app")
