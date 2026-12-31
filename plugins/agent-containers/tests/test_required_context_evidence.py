"""Inert native refusal controls for the three required-context venue gates."""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from collections.abc import Callable
from typing import cast

import pytest

REPO = Path(__file__).resolve().parents[3]
HEADLESS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@pytest.mark.parametrize("plugin", ["agent-codespaces", "agent-containers", "agent-machines"])
@pytest.mark.parametrize("host", ["powershell", "pwsh", "bash"])
@pytest.mark.parametrize("evidence", ["retained", "missing-provider", "unsafe-directory"])
def test_native_refusal_retains_fixed_evidence(
    tmp_path: Path, plugin: str, host: str, evidence: str,
) -> None:
    if (host == "bash" and os.name == "nt") or (host == "powershell" and os.name != "nt"):
        pytest.skip("This control requires the addressed native shell")
    shell = shutil.which(host)
    if shell is None:
        pytest.skip(f"{host} unavailable")
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    payload = tmp_path / plugin
    scripts = payload / "scripts"
    native = scripts / "command-errors"
    native.mkdir(parents=True)
    builder = runpy.run_path(str(REPO / "libs/payload-invocation/command_evidence.py"))
    native_files = cast(Callable[[Path], dict[str, bytes]], builder["native_files"])
    archive = cast(Callable[[Path], bytes], builder["archive"])
    for name, content in native_files(REPO).items():
        (native / name).write_bytes(content)
    reader = scripts / "command-errors.pyz"
    reader.write_bytes(archive(REPO))
    gate = "invoke-payload-runtime" if plugin == "agent-machines" else "runtime-gate"
    suffix = "sh" if host == "bash" else "ps1"
    entry = scripts / f"{gate}.{suffix}"
    shutil.copy2(REPO / "plugins" / plugin / "scripts" / entry.name, entry)
    directory = home / ".copilot-extensions/logs/diagnostics/commands"
    if evidence == "missing-provider":
        (native / f"command-errors.{suffix}").rename(native / "provider.unavailable")
    elif evidence == "unsafe-directory":
        directory.parent.mkdir(parents=True, mode=0o700)
        directory.write_text("private-storage-canary", encoding="utf-8")
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    for name in list(env):
        if name.startswith(("AGENT_", "COPILOT_EXTENSIONS_")):
            env.pop(name)
    env[plugin.upper().replace("-", "_") + "_PAYLOAD_ROOT"] = str(payload)
    command = [shell]
    if host != "bash":
        command += ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File"]
    command += [str(entry), "private-argument-canary"]
    result = subprocess.run(
        command, env=env, cwd=tmp_path, input="private-input-canary\n",
        capture_output=True, text=True, timeout=15, creationflags=HEADLESS,
    )
    assert result.returncode == 126, result.stdout + result.stderr
    assert not result.stdout
    assert "installation-context runtime" in result.stderr
    fresh = subprocess.run(
        [sys.executable, "-I", "-B", str(reader), "recent"],
        env=env, cwd=tmp_path, capture_output=True, text=True,
        timeout=15, creationflags=HEADLESS,
    )
    assert fresh.returncode == 0, fresh.stderr
    discovery = json.loads(fresh.stdout)
    records = discovery["records"]
    supported = (
        host == "bash" and sys.platform == "linux"
        or host != "bash" and os.name == "nt"
    )
    if evidence == "retained" and supported:
        assert len(records) == 1, discovery
        assert records[0]["command"] == plugin
        assert records[0]["source"] == plugin + "-runtime-gate"
        assert records[0]["code"] == "entrypoint-unavailable"
        assert records[0]["exit_code"] == 126
    else:
        assert not records
        assert "evidence unavailable" in result.stderr
    assert "private-" not in json.dumps(records)
