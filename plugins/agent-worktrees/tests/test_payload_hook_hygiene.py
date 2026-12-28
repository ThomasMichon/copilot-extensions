"""Native hook consumers must not mutate their installed source payload."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

PLUGIN = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("native_adapter", [False, True])
def test_native_post_tool_hook_keeps_payload_content_only(tmp_path: Path, native_adapter: bool) -> None:
    shell = shutil.which("pwsh" if os.name == "nt" else "bash")
    if not shell:
        pytest.skip("Native hook shell unavailable")
    payload = tmp_path / "payload"
    scripts = payload / "scripts"
    scripts.mkdir(parents=True)
    for source in (PLUGIN / "scripts").iterdir():
        if source.is_file() and source.suffix == ".py":
            shutil.copyfile(source, scripts / source.name)
    if native_adapter:
        shutil.copyfile(PLUGIN / "scripts" / "post-tool-hook.ps1", scripts / "post-tool-hook.ps1")
        # Admission is a fixture seam; the shipped adapter and Python client run unchanged.
        (scripts / "managed-session.ps1").write_text(
            "function Test-ManagedWorktreesSession { param([string]$Raw) return $true }\n",
            encoding="utf-8",
        )
    witness = tmp_path / "import-observed"
    with (scripts / "hook_runtime.py").open("a", encoding="utf-8") as stream:
        stream.write(
            "\nfrom pathlib import Path as _WitnessPath\n"
            "import os as _witness_os\nimport sys as _witness_sys\n"
            "_WitnessPath(_witness_os.environ['HOOK_HYGIENE_WITNESS']).write_text("
            "str(_witness_sys.dont_write_bytecode), encoding='utf-8')\n"
        )
    home = tmp_path / "home"
    home.mkdir()
    before = {path.relative_to(payload): path.read_bytes()
              for path in payload.rglob("*") if path.is_file()}
    hook = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))["hooks"]["postToolUse"][0]
    command = (
        [shell, "-NoLogo", "-NoProfile", "-Command", hook["powershell"]]
        if os.name == "nt" else [shell, "-c", hook["bash"]]
    )
    environment = {
        **os.environ, "HOME": str(home), "USERPROFILE": str(home),
        "COPILOT_PLUGIN_ROOT": str(payload),
        "HOOK_HYGIENE_WITNESS": str(witness),
        "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""),
    }
    for name in ("COPILOT_EXTENSIONS_CONTEXT", "PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX"):
        environment.pop(name, None)
    for _ in range(2):
        witness.unlink(missing_ok=True)
        result = subprocess.run(
            command, input=json.dumps({"cwd": str(home), "toolName": "view"}),
            env=environment, cwd=home, capture_output=True, text=True, encoding="utf-8",
            timeout=25, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert result.returncode == 0, result.stdout + result.stderr
        expected_diagnostic = (
            "agent-worktrees postToolUse: resident request unavailable; using local advisory fallback\n"
            if native_adapter and os.name == "nt" else ""
        )
        assert result.stderr == expected_diagnostic
        assert witness.read_text(encoding="utf-8") == "True"
        assert {path.relative_to(payload): path.read_bytes()
                for path in payload.rglob("*") if path.is_file()} == before


def test_mention_guard_extension_keeps_payload_content_only(tmp_path: Path) -> None:
    node = shutil.which("node")
    assert node, "extension hygiene requires Node"
    guard = PLUGIN.parent / "copilot-extensions-maintainer"
    payload = tmp_path / "payload space's [literal]"
    extension = Path("extensions") / guard.name
    staged = payload / extension
    staged.mkdir(parents=True)
    shutil.copyfile(guard / "plugin.json", payload / "plugin.json")
    for name in ("extension.mjs", "mention-guard.mjs"):
        shutil.copyfile(guard / extension / name, staged / name)
    (staged / "sdk-compat.mjs").write_text(
        """
export async function loadExtensionSdk() {
    return {
        approveAll: () => ({kind: "approved"}),
        async joinSession({hooks: {onPreToolUse}}) {
            const commands = [
                "git status",
                'gh pr comment 1 --body "@copilot review"',
                "gh pr comment 1 --body-file missing-body.txt",
            ];
            const decisions = [];
            for (const command of commands) {
                decisions.push(await onPreToolUse({
                    toolName: "bash", workingDirectory: process.cwd(), toolArgs: {command},
                }));
            }
            process.stdout.write(JSON.stringify(decisions));
        },
    };
}
""",
        encoding="utf-8",
    )
    state = tmp_path / "pretool.json"
    state.write_text('{"active": false}', encoding="utf-8")
    workspace = tmp_path / "workspace"
    settings = workspace / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({
        "enabledPlugins": {"copilot-extensions-maintainer@fixture": True},
    }), encoding="utf-8")
    git_dir = workspace / ".git"
    repository = json.loads((payload / "plugin.json").read_text(encoding="utf-8"))["repository"]
    environment = {
        **os.environ, "PRETOOL_KILLSWITCH_STATE_FILE": str(state),
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    }
    for name in ("COPILOT_PLUGIN_ROOT", "COPILOT_EXTENSIONS_CONTEXT", "COPILOT_PROJECT_DIR",
                 "NODE_OPTIONS", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS",
                 "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
        environment.pop(name, None)
    subprocess.run(
        ["git", "init", "-q", "--template="], cwd=workspace, env=environment,
        check=True, capture_output=True, timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    with (git_dir / "config").open("a", encoding="utf-8") as stream:
        stream.write(f'\n[remote "origin"]\nurl = {repository}\n')

    before = {path.relative_to(payload): path.read_bytes()
              for path in payload.rglob("*") if path.is_file()}
    for _ in range(2):
        result = subprocess.run(
            [node, str(staged / "extension.mjs")], stdin=subprocess.DEVNULL,
            env=environment, cwd=workspace, capture_output=True, text=True, encoding="utf-8",
            timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stderr == ""
        safe, mention, unscannable = json.loads(result.stdout)
        assert safe == {}
        assert mention["permissionDecision"] == unscannable["permissionDecision"] == "deny"
        assert "an @copilot mention" in mention["permissionDecisionReason"]
        assert "fully inspect" in unscannable["permissionDecisionReason"]
        assert {path.relative_to(payload): path.read_bytes()
                for path in payload.rglob("*") if path.is_file()} == before
