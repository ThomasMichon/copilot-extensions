"""Native exec transport preserves decisions and never replays a started client."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from agent_procutil import no_window_kwargs

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows exec transport")
PLUGIN = Path(__file__).resolve().parents[1]


def _run(
    tmp_path: Path, event: str, *, client: str | None, python: bool = True,
) -> tuple[subprocess.CompletedProcess[str], str]:
    plugin = tmp_path / "plugin with spaces"
    scripts = plugin / "scripts"
    scripts.mkdir(parents=True)
    for name in ("tool-hook.cmd", "tool-hook-fallback.ps1"):
        shutil.copyfile(PLUGIN / "scripts" / name, scripts / name)
    if client is not None:
        (scripts / "hook_client.py").write_text(client, encoding="utf-8")
    (scripts / "pre-tool-hook.ps1").write_text(
        "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)\n"
        "$reader=[IO.StreamReader]::new([Console]::OpenStandardInput(),[Text.UTF8Encoding]::new($false,$true),$false)\n"
        "try { [Console]::Out.Write($reader.ReadToEnd()) } finally { $reader.Dispose() }\n",
        encoding="utf-8",
    )
    (scripts / "post-tool-hook.ps1").write_text(
        "function Invoke-PostToolHook { param([string]$Raw) "
        "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
        "[Console]::Out.Write($Raw) }\n", encoding="utf-8",
    )
    alias = tmp_path / "WindowsApps"
    alias.mkdir()
    (alias / "python.exe").write_bytes(b"not an executable")
    (alias / "python3.exe").write_bytes(b"not an executable")
    environment = dict(os.environ)
    environment.update(
        COPILOT_PLUGIN_ROOT=str(plugin), USERPROFILE=str(tmp_path), HOME=str(tmp_path),
        PATH=(str(Path(sys.executable).parent) if python else str(alias)),
    )
    payload = json.dumps({
        "permissionDecision": "deny", "permissionDecisionReason": "fixture",
        "toolArgs": {"command": "echo \u00e9\nsecond line"},
    }, ensure_ascii=False)
    entries = json.loads((PLUGIN / "hooks.json").read_text())["hooks"][event]
    (entry,) = [item for item in entries if "exec" in item]
    result = subprocess.run(
        [str(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"), *entry["args"]],
        input=payload, text=True, encoding="utf-8", capture_output=True,
        cwd=tmp_path, env=environment, timeout=10, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    return result, payload


@pytest.mark.parametrize("event", ["preToolUse", "postToolUse"])
def test_exec_passes_stdin_and_decision_unchanged(tmp_path: Path, event: str) -> None:
    result, payload = _run(
        tmp_path, event, client="import sys\nsys.stdout.write(sys.stdin.read())\n",
    )
    assert result.stdout == payload
    assert result.stderr == ""


@pytest.mark.parametrize("event", ["preToolUse", "postToolUse"])
@pytest.mark.parametrize("missing", ["python", "client"])
def test_exec_uses_native_fallback_before_consuming_stdin(
    tmp_path: Path, event: str, missing: str,
) -> None:
    result, payload = _run(
        tmp_path, event, python=missing != "python",
        client=None if missing == "client" else "raise AssertionError('alias must be skipped')\n",
    )
    assert result.stdout == payload
    assert result.stderr == ""


@pytest.mark.parametrize("event", ["preToolUse", "postToolUse"])
def test_failed_client_is_not_replayed_or_replaced(tmp_path: Path, event: str) -> None:
    result, _ = _run(
        tmp_path, event,
        client=(
            "import sys\nsys.stdout.write('{\"additionalContext\":\"partial\"}')\n"
            "sys.exit(1)\n"
        ),
    )
    assert result.stdout == '{"additionalContext":"partial"}'
    assert "no retry was run" in result.stderr
