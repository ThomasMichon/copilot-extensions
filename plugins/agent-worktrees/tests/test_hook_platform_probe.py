"""Hook entry points must not query platform/uname, which runs WMI on Windows."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from agent_procutil import no_window_kwargs

pytestmark = pytest.mark.guard

_PROBE = """
import platform, runpy, sys
class UnexpectedDiscovery(BaseException):
    pass
def forbidden(*_args, **_kwargs):
    raise UnexpectedDiscovery("hook queried platform/uname/WMI")
platform.system = forbidden
platform.uname = forbidden
sys.argv = [sys.argv[1], sys.argv[2]]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
except SystemExit:
    pass
"""


@pytest.mark.parametrize("event", ["sessionStart", "preToolUse", "postToolUse"])
def test_hook_client_never_queries_platform(tmp_path: Path, event: str) -> None:
    # platform.system() runs a WMI query on Windows (~95 ms per hook event).
    home = tmp_path / "home"
    home.mkdir()
    plugin = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    for name in ("AGENT_HOME", "COPILOT_EXTENSIONS_CONTEXT", "AGENT_WORKTREES_PAYLOAD_ROOT",
                 "AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION",
                 "AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION"):
        env.pop(name, None)
    env.update(HOME=str(home), USERPROFILE=str(home), COPILOT_PLUGIN_ROOT=str(plugin))
    payload = json.dumps({
        "sessionId": "fixture", "timestamp": 1, "cwd": str(tmp_path), "source": "new",
        "toolName": "bash", "toolArgs": json.dumps({"command": "echo fixture"}),
    })
    completed = subprocess.run(
        [sys.executable, "-S", "-c", _PROBE, str(plugin / "scripts" / "hook_client.py"), event],
        input=payload, cwd=tmp_path, env=env, capture_output=True, text=True,
        timeout=20, **no_window_kwargs(),
    )
    assert "UnexpectedDiscovery" not in completed.stderr, completed.stderr
    assert completed.returncode == 0, completed.stderr
