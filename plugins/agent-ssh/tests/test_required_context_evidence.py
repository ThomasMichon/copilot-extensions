"""Native required-context refusals persist without admitting an application."""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[3]
HEADLESS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@pytest.mark.parametrize("plugin", [
    "agent-dispatch", "agent-logger", "agent-ssh", "agent-pull-requests",
])
@pytest.mark.parametrize("host", ["powershell", "pwsh", "bash"])
@pytest.mark.parametrize("assets", ["available", "unavailable"])
def test_native_refusal_has_private_fresh_reader_evidence(
    tmp_path: Path, plugin: str, host: str, assets: str,
) -> None:
    if host == "bash" and os.name == "nt" or host == "powershell" and os.name != "nt":
        pytest.skip("This control requires the addressed native shell")
    shell = shutil.which(host)
    if shell is None:
        pytest.skip(f"{host} unavailable")
    source = REPO / "plugins" / plugin
    payload = tmp_path / "payload" / plugin
    shutil.copytree(source / "scripts", payload / "scripts")
    for name in ("plugin.json", "payload-invocation.json"):
        shutil.copy2(source / name, payload / name)
    previous = sys.path[:]
    try:
        owner = runpy.run_path(str(REPO / "tools/materialize_payload_invocation.py"))
        changes = owner["materialize"](payload, canonical_root=REPO, source_consumer=source)
    finally:
        sys.path[:] = previous
    assert changes and not any(line.startswith("SKIP") for line in changes)
    scripts = payload / "scripts"
    if assets == "unavailable":
        (scripts / "command-errors").rename(scripts / "unavailable-evidence")
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("AGENT_", "COPILOT_", "UPDATE_DRIVER_", "BUDGET_"))
        and key not in ("PYTHONHOME", "PYTHONPATH", "BASH_ENV", "ENV")
    }
    env.update(HOME=str(home), USERPROFILE=str(home), PYTHONDONTWRITEBYTECODE="1")
    # No runtime, installer, auth, service or application is needed for this refusal.
    prefix = plugin.upper().replace("-", "_")
    env[prefix + "_PAYLOAD_ROOT"] = str(payload)
    private = "private-context-and-argument-do-not-record"
    if plugin == "agent-pull-requests":
        env["COPILOT_EXTENSIONS_CONTEXT"] = private
        entry = "invoke-payload-runtime"
    else:
        env[prefix + "_PAYLOAD_ROOT"] = str(tmp_path / private)
        entry = "runtime-gate"
    gate = scripts / (entry + (".sh" if host == "bash" else ".ps1"))
    command = [shell]
    if host != "bash":
        command += ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File"]
    result = subprocess.run(
        [*command, str(gate), private], input=private, capture_output=True,
        text=True, env=env, cwd=tmp_path, timeout=20, creationflags=HEADLESS,
    )
    expected = 1 if plugin == "agent-pull-requests" and host != "bash" else 126
    assert result.returncode == expected, result.stdout + result.stderr
    assert not result.stdout
    reader = subprocess.run(
        [sys.executable, "-I", str(scripts / "command-errors.pyz"), "recent"],
        capture_output=True, text=True, env=env, cwd=tmp_path,
        timeout=15, creationflags=HEADLESS,
    )
    assert reader.returncode == 0, reader.stderr
    discovery = json.loads(reader.stdout)
    assert not discovery["unavailable"], reader.stdout
    records = discovery["records"]
    native_supported = (
        host == "bash" and sys.platform == "linux"
        or host != "bash" and os.name == "nt"
    )
    if assets == "unavailable" or not native_supported:
        assert not records and "evidence unavailable" in result.stderr
    else:
        assert len(records) == 1, reader.stdout + result.stderr
        record = records[0]
        assert record["command"] == plugin
        assert record["source"] == plugin + "-runtime-gate"
        assert record["code"] == (
            "explicit-error" if plugin == "agent-pull-requests" and host != "bash"
            else "runtime-selection-failed" if plugin == "agent-pull-requests"
            else "entrypoint-unavailable"
        )
        assert record["exit_code"] == (None if expected == 1 else expected)
        assert record["pid"] != os.getpid()
        assert private not in json.dumps(records)
        assert str(tmp_path) not in json.dumps(records)
