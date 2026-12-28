"""The actual POSIX tool hooks keep compatibility clients on the selected footprint."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "hooks.json"


def _client(path: Path, side: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "import json, sys\n"
        f"print(json.dumps(['{side}', sys.argv[1], json.load(sys.stdin)]))\n",
        encoding="utf-8",
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell hooks")
@pytest.mark.parametrize("event", ["preToolUse", "postToolUse"])
def test_tool_hook_fallback_uses_exactly_the_selected_client(tmp_path: Path, event: str) -> None:
    bash = shutil.which("bash")
    if bash is None or shutil.which("python3") is None:
        pytest.skip("requires Bash and Python")
    command = json.loads(HOOKS.read_text("utf-8"))["hooks"][event][0]["bash"]
    suite = tmp_path / ".copilot-extensions"
    selector = suite / "install-footprint"
    selected = suite / "apps" / "agent-worktrees" / "bin" / "hook_client.py"
    payload = tmp_path / "plugin"
    _client(tmp_path / ".agent-worktrees" / "bin" / "hook_client.py", "legacy")
    _client(selected, "new")
    _client(payload / "scripts" / "hook_client.py", "explicit")
    message = {"test": "input passed verbatim"}

    def launch(**bindings: str) -> object:
        result = subprocess.run(
            [bash, "-c", command], cwd=tmp_path, capture_output=True,
            input=json.dumps(message), text=True, timeout=10, check=True,
            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), **bindings},
        )
        return json.loads(result.stdout) if result.stdout else None

    assert launch() == ["legacy", event, message]
    selector.write_bytes(b"new\r\n")
    assert launch() == ["new", event, message]
    assert launch(COPILOT_PLUGIN_ROOT=str(payload)) == ["explicit", event, message]
    handover = selected.with_name("resident-handover.sh")
    handover.write_text("resident_handover_proven() { return 0; }\n", encoding="utf-8")
    assert launch(
        AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION="resident",
        AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION="resident",
    ) is None
    selector.write_bytes(b"legacy\n")
    assert launch() == ["legacy", event, message]
    unavailable = launch(COPILOT_EXTENSIONS_CONTEXT="namespaced")
    assert isinstance(unavailable, dict) if event == "preToolUse" else unavailable is None
    selector.write_bytes(b"ne\0w\n")
    assert launch() == unavailable
    selector.write_bytes(b"new\0")
    assert launch() == unavailable
    selector.unlink()
    alternate = tmp_path / "other-selector"
    alternate.write_bytes(b"new\n")
    selector.symlink_to(alternate)
    assert launch() == unavailable
    selector.unlink()
    selector.write_bytes(b"new\n")
    if hasattr(os, "getuid") and os.getuid() != 0:
        suite.chmod(0o600)
        try:
            assert launch() == unavailable
        finally:
            suite.chmod(0o700)
    selected.unlink()
    assert launch() == unavailable
