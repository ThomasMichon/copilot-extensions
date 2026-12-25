"""Command policy yields only to a selected, serving resident."""
from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

from agent_procutil import no_window_kwargs
import pytest

PLUGIN = Path(__file__).resolve().parents[1]
MODES = [None, "", "command", "resident", "RESIDENT", "both"]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("proven", [False, True])
@pytest.mark.parametrize("native_transport", [False, True], ids=["portable", "windows"])
def test_cached_command_entry_selects_only_command_policy(
    mode: str | None, proven: bool, native_transport: bool,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    spec = importlib.util.spec_from_file_location("selection_client", PLUGIN / "scripts" / "hook_client.py")
    assert spec is not None and spec.loader is not None
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    if mode is None:
        monkeypatch.delenv("AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION", raising=False)
    else:
        monkeypatch.setenv("AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION", mode)
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def decide(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args, kwargs))
        return {}

    monkeypatch.delenv("AGENT_HOME", raising=False)
    monkeypatch.setattr(client, "_native_tool_transport", lambda: native_transport)
    monkeypatch.setattr(client, "_managed_session_admitted", lambda payload: True)
    selection = client._load_sibling("hook_resident_selection.py")
    killswitch = client._load_sibling("pretool_killswitch.py")
    monkeypatch.setattr(selection, "proven", lambda kind, raw: proven)
    monkeypatch.setattr(killswitch, "is_active", lambda: False)
    monkeypatch.setattr(client, "decide", decide)
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    assert client.main(["preToolUse"]) == 0
    assert len(calls) == (0 if mode == "resident" and proven else 1)
    if mode == "resident":
        calls.clear()
        monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
        assert client.main(["preToolUseStrict"]) == 0
        assert len(calls) == 1
        assert calls[0][1] == {"require_policy": True}
        assert json.loads(capsys.readouterr().out) == {}


def _extension_fixture(tmp_path: Path, modern: bool) -> tuple[Path, Path]:
    plugin = tmp_path / "plugin"
    extension = plugin / "extensions" / "agent-worktrees"
    shutil.copytree(PLUGIN / "extensions" / "agent-worktrees", extension)
    shutil.copyfile(
        PLUGIN.parents[1] / "libs" / "copilot-driver-core" / "src"
        / "agent_remote_driver" / "bridge_extension" / "sdk-compat.mjs",
        extension / "sdk-compat.mjs",
    )
    sdk = plugin / "node_modules" / ("@microsoft" if modern else "@github") / "copilot-sdk"
    sdk.mkdir(parents=True)
    (sdk / "package.json").write_text(
        '{"type":"module","exports":{".":"./mock.mjs","./extension":"./mock.mjs"}}',
        encoding="utf-8",
    )
    (sdk / "mock.mjs").write_text(r"""
export const calls = [];
export const approveAll = () => {};
export async function joinSession(options) {
  calls.push(options);
  return { sessionId: "fixture-session", on: () => {} };
}
""", encoding="utf-8")
    return extension, sdk


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("modern", [False, True])
def test_extension_registers_only_selected_policy(mode: str | None, modern: bool, tmp_path: Path) -> None:
    node = shutil.which("node")
    assert node, "resident selection requires Node"
    extension, sdk = _extension_fixture(tmp_path, modern)
    script = r"""
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
const [entry, sdk] = process.argv.slice(2);
const { calls } = await import(pathToFileURL(sdk));
await import(pathToFileURL(entry));
assert.equal(calls.length, 1);
assert.equal(typeof (calls[0].permissions?.onRequest ?? calls[0].onPermissionRequest), "function");
const resident = process.env.AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION === "resident";
const hooks = calls[0].hooks?.handlers ?? calls[0].hooks;
assert.equal(Boolean(hooks?.onPreToolUse), resident);
if (resident) assert.deepEqual(await hooks.onPreToolUse({
  sessionId: "fixture-session", workingDirectory: process.cwd(), toolName: "edit",
}), {}, "unadmitted sessions never activate policy");
"""
    env = os.environ.copy()
    env.pop("AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION", None)
    env["AGENT_WORKTREES_RESIDENT_PRE_TOOL_PYTHON"] = str(tmp_path / "absent-python")
    if mode is not None:
        env["AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION"] = mode
    result = subprocess.run(
        [node, "--input-type=module", "-", str(extension / "extension.mjs"), str(sdk / "mock.mjs")],
        input=script, capture_output=True, text=True, encoding="utf-8", timeout=15,
        **no_window_kwargs(), env=env, cwd=tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def _slot(root: Path, version: str, *, venv: bool = True, slot: Path | None = None) -> Path:
    slot = slot or root / "versions" / version
    environment = slot / ".venv" if venv else slot
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\n", encoding="utf-8")
    python.chmod(0o755)
    (slot / ".install-complete.json").write_text(
        f'{{"version": "{version}", "completed_at": "2026-01-01T00:00:00Z", "pid": 1}}\n',
        encoding="utf-8")
    return python


def _resolve(environment: dict[str, str]) -> str | None:
    node = shutil.which("node")
    assert node, "resident selection requires Node"
    script = r"""
import { pathToFileURL } from "node:url";
const [module, environment] = process.argv.slice(2);
const { resolveResidentPython } = await import(pathToFileURL(module));
console.log(JSON.stringify(resolveResidentPython({ environment: JSON.parse(environment) }) ?? null));
"""
    module = PLUGIN / "extensions" / "agent-worktrees" / "runtime-python.mjs"
    result = subprocess.run(
        [node, "--input-type=module", "-", str(module), json.dumps(environment)],
        input=script, capture_output=True, text=True, encoding="utf-8", timeout=15,
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    resolved: object = json.loads(result.stdout)
    assert resolved is None or isinstance(resolved, str)
    return resolved


def _home(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    home = tmp_path.resolve() / "home"
    root = home / ".agent-worktrees"
    root.mkdir(parents=True)
    return root, {"HOME": str(home), "USERPROFILE": str(home)}


def test_resident_python_resolves_current_then_last_known_good(tmp_path: Path) -> None:
    root, environment = _home(tmp_path)
    current = _slot(root, "2.0.0")
    previous = _slot(root, "1.0.0", venv=False)
    (root / "current-version").write_text("2.0.0\n", encoding="utf-8")
    (root / "last-known-good").write_text("1.0.0\n", encoding="utf-8")
    assert _resolve(environment) == str(current)
    (root / "versions" / "2.0.0" / ".install-complete.json").unlink()
    assert _resolve(environment) == str(previous)
    (root / "versions" / "2.0.0" / ".install-complete.json").write_text(
        '{"version": "9.9.9", "completed_at": "2026-01-01T00:00:00Z", "pid": 1}', encoding="utf-8")
    assert _resolve(environment) == str(previous)
    assert _resolve({**environment, "AGENT_WORKTREES_RESIDENT_PRE_TOOL_PYTHON": "explicit"}) == "explicit"


def test_resident_python_never_guesses_or_escapes_the_runtime(tmp_path: Path) -> None:
    root, environment = _home(tmp_path)
    _slot(root, "1.0.0")
    assert _resolve(environment) is None, "an unselected slot is never the newest guess"
    escape = "../../../elsewhere"
    _slot(root, escape, slot=tmp_path.resolve() / "elsewhere")
    (root / "current-version").write_text(escape, encoding="utf-8")
    assert _resolve(environment) is None, "a selector never leaves the runtime's versions"
    (root / "current-version").write_text("1.0.0", encoding="utf-8")
    assert _resolve({**environment, "COPILOT_EXTENSIONS_CONTEXT": "relative/install.json"}) is None
    assert _resolve({**environment, "COPILOT_EXTENSIONS_CONTEXT": str(tmp_path / "context.json")}) is None


def test_resident_python_uses_the_context_pointer_runtime(tmp_path: Path) -> None:
    _, environment = _home(tmp_path)
    root = tmp_path.resolve() / "context" / "plugins" / "agent-worktrees"
    python = _slot(root, "3.0.0")
    (root / "current-version").write_text("3.0.0", encoding="utf-8")
    (root / "install.json").write_text("{}", encoding="utf-8")
    pointer = str(root / "install.json")
    assert _resolve({**environment, "COPILOT_EXTENSIONS_CONTEXT": pointer}) == str(python)
    (root / "install.json").unlink()
    assert _resolve({**environment, "COPILOT_EXTENSIONS_CONTEXT": pointer}) is None, \
        "a missing pointer is not an installation"
    (root / "install.json").mkdir()
    assert _resolve({**environment, "COPILOT_EXTENSIONS_CONTEXT": pointer}) is None, \
        "a directory pointer is not an installation"


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs privilege on Windows")
def test_resident_python_refuses_a_linked_environment(tmp_path: Path) -> None:
    root, environment = _home(tmp_path)
    target = _slot(tmp_path / "target", "1.0.0").parents[1]
    slot = root / "versions" / "1.0.0"
    slot.mkdir(parents=True)
    (slot / ".venv").symlink_to(target, target_is_directory=True)
    (slot / ".install-complete.json").write_text(
        '{"version": "1.0.0", "completed_at": "2026-01-01T00:00:00Z", "pid": 1}', encoding="utf-8")
    (root / "current-version").write_text("1.0.0", encoding="utf-8")
    assert _resolve(environment) is None


@pytest.mark.skipif(os.name == "nt", reason="the fixture interpreter is a POSIX shell script")
def test_resident_mode_resolves_the_slot_interpreter_after_join(tmp_path: Path) -> None:
    node = shutil.which("node")
    assert node, "resident selection requires Node"
    extension, sdk = _extension_fixture(tmp_path, True)
    root, environment = _home(tmp_path)
    python = _slot(root, "1.0.0")
    marker = tmp_path / "resolved-interpreter-ran"
    python.write_text(f"#!/bin/sh\n: > '{marker}'\necho '{{\"admitted\": false, \"inputs\": {{}}}}'\n",
                      encoding="utf-8")
    # The selector appears only during joinSession(), so an interpreter resolved
    # before the readiness handshake would miss the slot.
    (sdk / "mock.mjs").write_text(f"""
import {{ writeFileSync }} from "node:fs";
export const calls = [];
export const approveAll = () => {{}};
export async function joinSession(options) {{
  writeFileSync({json.dumps(str(root / "current-version"))}, "1.0.0");
  calls.push(options);
  return {{ sessionId: "fixture-session", on: () => {{}} }};
}}
""", encoding="utf-8")
    script = r"""
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
const [entry, sdk] = process.argv.slice(2);
const { calls } = await import(pathToFileURL(sdk));
await import(pathToFileURL(entry));
const hooks = calls[0].hooks?.handlers ?? calls[0].hooks;
assert.deepEqual(await hooks.onPreToolUse({
  sessionId: "fixture-session", workingDirectory: process.cwd(), toolName: "edit",
}), {});
"""
    env = {**os.environ, **environment, "AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION": "resident"}
    for name in ("AGENT_WORKTREES_RESIDENT_PRE_TOOL_PYTHON", "COPILOT_EXTENSIONS_CONTEXT"):
        env.pop(name, None)
    result = subprocess.run(
        [node, "--input-type=module", "-", str(extension / "extension.mjs"), str(sdk / "mock.mjs")],
        input=script, capture_output=True, text=True, encoding="utf-8", timeout=15,
        **no_window_kwargs(), env=env, cwd=tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.exists(), "admission must resolve the owning slot interpreter after joinSession()"


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("shell_name", ["powershell.exe", "pwsh"])
def test_powershell_wrapper_keeps_command_without_handover(
    mode: str | None, shell_name: str, tmp_path: Path, native_powershell: str,
) -> None:
    if shell_name == "powershell.exe" and os.name != "nt":
        pytest.skip("Windows PowerShell requires a native Windows process")
    shell = shutil.which(shell_name)
    if shell is None:
        pytest.skip(f"{shell_name} is unavailable")
    root = tmp_path / "plugin"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    marker = tmp_path / "command-ran"
    (scripts / "pre-tool-hook.ps1").write_text(
        "[IO.File]::WriteAllText($env:SELECTION_MARKER, 'command')\n", encoding="utf-8"
    )
    entry = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))["hooks"]["preToolUse"][0]
    env = os.environ.copy()
    env.update(COPILOT_EXTENSIONS_CONTEXT=str(tmp_path / "context.json"),
               COPILOT_PLUGIN_ROOT=str(root), SELECTION_MARKER=str(marker))
    env.pop("AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION", None)
    if mode is not None:
        env["AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION"] = mode
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-Command", entry["powershell"]],
        input="{}", capture_output=True, text=True, timeout=15, env=env,
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.exists(), "selection alone cannot suppress command policy"


def test_direct_entries_handle_malformed_input_without_admitting_policy(
    tmp_path: Path, native_powershell: str,
) -> None:
    env = os.environ.copy()
    env["AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION"] = "resident"
    home = tmp_path / "absent-home"
    env.update(HOME=str(home), USERPROFILE=str(home), COPILOT_HOME=str(home / ".copilot"))
    for index, command in enumerate((
        [native_powershell, "-NoProfile", "-NonInteractive", "-File", str(PLUGIN / "scripts" / "pre-tool-hook.ps1")],
        [sys.executable, "-B", str(PLUGIN / "scripts" / "hook_client.py"), "preToolUse"],
    )):
        result = subprocess.run(command, input="not-json", capture_output=True, text=True,
                                env=env, timeout=15, **no_window_kwargs())
        assert result.returncode == 0, result.stderr
        if index == 0:
            assert result.stderr == "agent-worktrees preToolUse: event JSON unavailable\n"
            response = json.loads(result.stdout)
            assert "Boundary: event JSON" in response["additionalContext"]
            assert "permissionDecision" not in response
        else:
            assert result.stdout == "" and result.stderr == ""
    for name in (".agent-worktrees", ".copilot-extensions", ".copilot"):
        assert not (home / name).exists()


def test_posix_wrapper_reports_missing_command_without_handover(tmp_path: Path, native_bash: str) -> None:
    entry = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))["hooks"]["preToolUse"][0]
    env = os.environ.copy()
    env.update(AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION="resident",
               HOME=str(tmp_path / "absent-home"), COPILOT_PLUGIN_ROOT=str(tmp_path / "absent-plugin"))
    result = subprocess.run([native_bash, "-c", entry["bash"]], input="not-json",
                            capture_output=True, text=True, env=env, timeout=15,
                            **no_window_kwargs())
    assert result.returncode == 0, result.stderr
    assert "command entry unavailable" in json.loads(result.stdout)["additionalContext"]
    assert result.stderr == ""
