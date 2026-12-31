"""The opt-in resident postToolUse path proves handover before commands yield."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from agent_procutil import no_window_kwargs

from agent_worktrees.hook_ipc import HookIpcServer

PLUGIN = Path(__file__).resolve().parents[1]
MODULE = PLUGIN / "extensions" / "agent-worktrees" / "resident-post-tool.mjs"
MODES = [None, "", "command", "resident", "RESIDENT", "both"]
SELECTION_KEYS = (
    "AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION",
    "AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION",
    "COPILOT_EXTENSIONS_CONTEXT",
    "COPILOT_AGENT_SESSION_ID",
    "AGENT_HOME",
)


def _node() -> str:
    node = shutil.which("node")
    assert node, "resident post-tool hooks require Node"
    return node


def _environment(**updates: str) -> dict[str, str]:
    env = os.environ.copy()
    for key in SELECTION_KEYS:
        env.pop(key, None)
    env.update(updates)
    return env


def _home(home: Path) -> dict[str, str]:
    return {"HOME": str(home), "USERPROFILE": str(home)}


def _run_hook(script: str, env: dict[str, str], *args: str) -> Any:
    result = subprocess.run(
        [_node(), "--input-type=module", "-", str(MODULE), *args],
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        env=env,
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


HOOK_SCRIPT = r"""
import { pathToFileURL } from "node:url";
const [module, inputs, fallback] = process.argv.slice(2);
const { createResidentPostToolHook } = await import(pathToFileURL(module));
const reports = [];
const hook = createResidentPostToolHook({
  report: reason => reports.push(reason),
  ...(fallback === "none" ? { localFallback: null } : { scriptsRoot: fallback }),
});
const results = [];
for (const input of JSON.parse(inputs)) {
  const started = Date.now();
  results.push({ result: await hook(input), elapsed: Date.now() - started });
}
process.stdout.write(JSON.stringify({ results, reports }));
"""


def _input(tmp_path: Path, tool: str = "edit", **extra: Any) -> dict[str, Any]:
    return {
        "sessionId": "fixture-session",
        "workingDirectory": str(tmp_path),
        "toolName": tool,
        "toolArgs": {"path": str(tmp_path / "file.txt")},
        "timestamp": 1,
        "toolResult": {"resultType": "success", "textResultForLlm": "x" * 1024},
        **extra,
    }


@pytest.fixture
def resident(
    tmp_path: Path,
) -> Iterator[tuple[HookIpcServer, list[tuple[str, dict[str, Any]]], Path]]:
    seen: list[tuple[str, dict[str, Any]]] = []

    def decide(kind: str, payload: dict[str, Any], deadline: float) -> dict[str, Any]:
        seen.append((kind, payload))
        delay = payload.get("toolArgs", {}).get("delay")
        if delay:
            time.sleep(delay)
        return {"additionalContext": "resident advisory"}

    server = HookIpcServer(decide)
    server.start()
    home = tmp_path / "home"
    (home / ".agent-worktrees").mkdir(parents=True)
    (home / ".agent-worktrees" / "status-monitor.lock").write_text(
        json.dumps({"pid": os.getpid(), **server.rendezvous()}),
        encoding="utf-8",
    )
    try:
        yield server, seen, home
    finally:
        server.close()


def test_tool_set_matches_command_matcher() -> None:
    script = r"""
import { pathToFileURL } from "node:url";
const { RESIDENT_POST_TOOLS } = await import(pathToFileURL(process.argv[2]));
process.stdout.write(JSON.stringify([...RESIDENT_POST_TOOLS]));
"""
    entries = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))["hooks"][
        "postToolUse"
    ]
    matched = [tool for entry in entries for tool in entry["matcher"].split("|")]
    assert len(matched) == len(set(matched))
    assert sorted(_run_hook(script, _environment())) == sorted(matched)


def test_resident_post_forwards_invocation_and_returns_advisory(
    tmp_path: Path,
    resident: tuple[HookIpcServer, list[tuple[str, dict[str, Any]]], Path],
) -> None:
    _, seen, home = resident
    env = _environment(**_home(home), AGENT_WORKTREES_NUDGE="0")
    inputs = [_input(tmp_path), _input(tmp_path, "view"), _input(tmp_path, "bash", cwd=str(home))]
    output = _run_hook(HOOK_SCRIPT, env, json.dumps(inputs), "none")
    assert [item["result"] for item in output["results"]] == [
        {"additionalContext": "resident advisory"},
        {},
        {"additionalContext": "resident advisory"},
    ]
    assert output["reports"] == []
    assert [kind for kind, _ in seen] == ["postToolUse", "postToolUse"], (
        "unmatched tools never connect"
    )
    payload = seen[0][1]
    assert "toolResult" not in payload and payload["toolArgs"] == inputs[0]["toolArgs"]
    assert payload["cwd"] == str(tmp_path) and payload["sessionId"] == "fixture-session"
    metadata = payload["_agentWorktrees"]
    assert metadata["nativePolicy"] == 1
    assert metadata["environment"]["AGENT_WORKTREES_NUDGE"] == "0"
    assert metadata["environment"]["CROSS_REPO_GUARD"] is None
    assert seen[1][1]["cwd"] == str(home)


def test_discovery_home_mirrors_the_command_wrappers(tmp_path: Path) -> None:
    script = r"""
import { pathToFileURL } from "node:url";
const [module, home, absolute] = process.argv.slice(2);
const { resolveDiscoveryHome } = await import(pathToFileURL(module));
const cases = [{}, { AGENT_HOME: " state " }, { AGENT_HOME: absolute }];
process.stdout.write(JSON.stringify(["linux", "darwin", "win32"].map(
  platform => cases.map(environment => resolveDiscoveryHome(environment, platform, home)))));
"""
    home, absolute = str(tmp_path / "home"), str(tmp_path / "abs")
    linux, darwin, windows = _run_hook(script, _environment(), home, absolute)
    # hook_client.py discovers under home regardless of AGENT_HOME.
    assert linux == darwin == [home, home, home]
    # The PowerShell wrapper starts in USERPROFILE and discovers under AGENT_HOME.
    assert windows == [home, os.path.join(home, "state"), absolute]


def test_relative_agent_home_never_resolves_against_the_workspace(
    tmp_path: Path,
    resident: tuple[HookIpcServer, list[tuple[str, dict[str, Any]]], Path],
) -> None:
    _, seen, home = resident
    if sys.platform == "win32":
        (home / "agent").mkdir()
        shutil.move(home / ".agent-worktrees", home / "agent" / ".agent-worktrees")
    workspace = tmp_path / "workspace"
    (workspace / "agent" / ".agent-worktrees").mkdir(parents=True)
    output = _run_hook(
        HOOK_SCRIPT,
        _environment(**_home(home), AGENT_HOME=" agent "),
        json.dumps([_input(workspace)]),
        "none",
    )
    assert output["reports"] == []
    assert output["results"][0]["result"] == {"additionalContext": "resident advisory"}
    assert [kind for kind, _ in seen] == ["postToolUse"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX command hooks own the local fallback")
def test_posix_fallback_matches_the_bash_wrapper_launch(tmp_path: Path, native_bash: str) -> None:
    plugin = tmp_path / "plugin"
    (plugin / "scripts").mkdir(parents=True)
    (plugin / "scripts" / "hook_client.py").write_text(
        "import json, os, sys\n"
        "json.load(sys.stdin)\n"
        "home = os.environ['AGENT_HOME']\n"
        "echo = {'cwd': os.getcwd(), 'home': home, 'root': os.path.abspath(home)}\n"
        "print(json.dumps({'additionalContext': json.dumps(echo)}))\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _environment(**_home(tmp_path / "home"), AGENT_HOME="state")
    (tmp_path / "home").mkdir()
    entry = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))["hooks"][
        "postToolUse"
    ][0]
    wrapper = subprocess.run(
        [native_bash, "-c", entry["bash"]],
        input=json.dumps({"cwd": str(workspace)}),
        capture_output=True,
        text=True,
        cwd=workspace,
        env={**env, "COPILOT_PLUGIN_ROOT": str(plugin)},
        timeout=15,
        **no_window_kwargs(),
    )
    assert wrapper.returncode == 0, wrapper.stderr
    expected = json.loads(json.loads(wrapper.stdout)["additionalContext"])
    assert Path(expected["root"]).resolve() == (tmp_path / "home" / "state").resolve()
    output = _run_hook(HOOK_SCRIPT, env, json.dumps([_input(workspace)]), str(plugin / "scripts"))
    assert output["reports"] == []
    assert json.loads(output["results"][0]["result"]["additionalContext"]) == expected


def test_windows_failures_report_once_and_never_replay(
    tmp_path: Path,
    resident: tuple[HookIpcServer, list[tuple[str, dict[str, Any]]], Path],
) -> None:
    server, seen, home = resident
    slow = _input(tmp_path, toolArgs={"delay": 0.8})
    output = _run_hook(
        HOOK_SCRIPT, _environment(**_home(home)), json.dumps([slow, slow]), "none"
    )
    assert [item["result"] for item in output["results"]] == [{}, {}]
    assert all(item["elapsed"] < 700 for item in output["results"])
    assert len(seen) <= 2, "a timed-out request is never retried"
    assert len(output["reports"]) == 1 and "resident-timeout" in output["reports"][0]
    assert "no local fallback or retry was run" in output["reports"][0]
    seen.clear()

    server.close_admission()
    output = _run_hook(
        HOOK_SCRIPT, _environment(**_home(home)), json.dumps([_input(tmp_path)]), "none"
    )
    assert output["results"][0]["result"] == {} and seen == []
    assert "resident-refused:superseded" in output["reports"][0]

    output = _run_hook(
        HOOK_SCRIPT,
        _environment(**_home(tmp_path / "absent")),
        json.dumps([_input(tmp_path), _input(tmp_path)]),
        "none",
    )
    assert [item["result"] for item in output["results"]] == [{}, {}]
    assert len(output["reports"]) == 1 and "rendezvous-unavailable" in output["reports"][0]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX command hooks own the local fallback")
def test_posix_failure_runs_the_command_local_fallback(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "hook_client.py").write_text(
        "import json, os, sys\n"
        "payload = json.load(sys.stdin)\n"
        "echo = {'argv': sys.argv[1:], 'payload': payload,"
        " 'bytecode': os.environ.get('PYTHONDONTWRITEBYTECODE'),"
        " 'home': os.environ.get('AGENT_HOME')}\n"
        "print(json.dumps({'additionalContext': json.dumps(echo)}))\n",
        encoding="utf-8",
    )
    output = _run_hook(
        HOOK_SCRIPT,
        _environment(**_home(tmp_path / "absent-home"), AGENT_HOME="absent"),
        json.dumps([_input(tmp_path)]),
        str(scripts),
    )
    assert output["reports"] == []
    fallback = json.loads(output["results"][0]["result"]["additionalContext"])
    assert fallback["argv"] == ["postToolUse", "--local-fallback"]
    assert fallback["bytecode"] == "1"
    assert fallback["home"] == "absent", "AGENT_HOME reaches the fallback unchanged"
    assert "toolResult" not in fallback["payload"] and "_agentWorktrees" not in fallback["payload"]
    assert fallback["payload"]["cwd"] == str(tmp_path)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX command hooks own the local fallback")
def test_posix_resident_timeout_and_slow_fallback_share_one_deadline(
    tmp_path: Path,
    resident: tuple[HookIpcServer, list[tuple[str, dict[str, Any]]], Path],
) -> None:
    _, _, home = resident
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    pid_file = tmp_path / "fallback.pid"
    # The fallback ignores SIGTERM, so only escalation can stop it.
    (scripts / "hook_client.py").write_text(
        "import os, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    try:
        output = _run_hook(
            HOOK_SCRIPT,
            _environment(**_home(home)),
            json.dumps([_input(tmp_path, toolArgs={"delay": 0.8})]),
            str(scripts),
        )
        assert output["results"][0]["result"] == {}
        assert output["results"][0]["elapsed"] < 2100, "IPC and fallback share one 2 s ceiling"
        assert len(output["reports"]) == 1
        assert "resident-timeout" in output["reports"][0]
        assert "local-fallback-timeout" in output["reports"][0]
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)
    finally:
        if sys.platform != "win32" and pid_file.exists():
            try:
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_lock_read_never_allocates_past_the_limit(tmp_path: Path) -> None:
    lock = tmp_path / "status-monitor.lock"
    lock.write_bytes(b"x" * (1024 * 1024))
    script = r"""
import { pathToFileURL } from "node:url";
const { readBounded } = await import(pathToFileURL(process.argv[2]));
const { opened, bytes } = readBounded(process.argv[3], 16384);
process.stdout.write(JSON.stringify({ file: opened.isFile(), length: bytes.length }));
"""
    assert _run_hook(script, _environment(), str(lock)) == {"file": True, "length": 16385}


def _client() -> Any:
    spec = importlib.util.spec_from_file_location(
        "post_selection_client", PLUGIN / "scripts" / "hook_client.py"
    )
    assert spec is not None and spec.loader is not None
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    return client


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("context", [False, True])
@pytest.mark.parametrize("proven", [False, True])
def test_cached_command_entry_defers_only_to_selected_resident(
    mode: str | None,
    context: bool,
    proven: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()
    for key in SELECTION_KEYS:
        monkeypatch.delenv(key, raising=False)
    if mode is not None:
        monkeypatch.setenv("AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION", mode)
    if context:
        monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(tmp_path / "context.json"))
    calls: list[str] = []

    def record(name: str) -> dict[str, object]:
        calls.append(name)
        return {}

    monkeypatch.setattr(client, "_managed_session_admitted", lambda payload: True)
    selection = client._load_sibling("hook_resident_selection.py")
    monkeypatch.setattr(selection, "proven", lambda kind, raw: proven)
    monkeypatch.setattr(client, "decide", lambda kind, payload: record("decide"))
    monkeypatch.setattr(client, "_fallback_post", lambda payload, home: record("local"))
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    assert client.main(["postToolUse"]) == 0
    assert calls == ([] if mode == "resident" and not context and proven else ["decide"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    assert client.main(["postToolUse", "--local-fallback"]) == 0
    assert calls[-1] == "local", "the resident hook's own POSIX fallback always runs"


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("context", [False, True])
@pytest.mark.parametrize("modern", [False, True])
def test_extension_registers_post_hook_only_when_selected(
    mode: str | None,
    context: bool,
    modern: bool,
    tmp_path: Path,
) -> None:
    plugin = tmp_path / "plugin"
    extension = plugin / "extensions" / "agent-worktrees"
    shutil.copytree(PLUGIN / "extensions" / "agent-worktrees", extension)
    shutil.copyfile(
        PLUGIN.parents[1]
        / "libs"
        / "copilot-driver-core"
        / "src"
        / "agent_remote_driver"
        / "bridge_extension"
        / "sdk-compat.mjs",
        extension / "sdk-compat.mjs",
    )
    sdk = plugin / "node_modules" / ("@microsoft" if modern else "@github") / "copilot-sdk"
    sdk.mkdir(parents=True)
    (sdk / "package.json").write_text(
        '{"type":"module","exports":{".":"./mock.mjs","./extension":"./mock.mjs"}}',
        encoding="utf-8",
    )
    (sdk / "mock.mjs").write_text(
        r"""
export const calls = [];
export const approveAll = () => {};
export async function joinSession(options) {
  calls.push(options);
  return { sessionId: "fixture-session", on: () => {} };
}
""",
        encoding="utf-8",
    )
    script = r"""
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
const [entry, sdk, expected] = process.argv.slice(2);
const { calls } = await import(pathToFileURL(sdk));
await import(pathToFileURL(entry));
assert.equal(calls.length, 1);
const hooks = calls[0].hooks?.handlers ?? calls[0].hooks;
assert.equal(Boolean(hooks?.onPreToolUse), false);
assert.equal(Boolean(hooks?.onPostToolUse), expected === "resident");
if (hooks?.onPostToolUse) assert.deepEqual(await hooks.onPostToolUse({
  sessionId: "fixture-session", workingDirectory: process.cwd(), toolName: "view",
}), {});
"""
    env = _environment(AGENT_HOME=str(tmp_path / "absent-home"))
    if mode is not None:
        env["AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION"] = mode
    if context:
        env["COPILOT_EXTENSIONS_CONTEXT"] = str(tmp_path / "context.json")
    expected = "resident" if mode == "resident" and not context else "command"
    result = subprocess.run(
        [
            _node(),
            "--input-type=module",
            "-",
            str(extension / "extension.mjs"),
            str(sdk / "mock.mjs"),
            expected,
        ],
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        **no_window_kwargs(),
        env=env,
        cwd=tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    if mode not in (None, "", "command", "resident"):
        assert "invalid-implementation; command hook retained" in result.stderr


@pytest.mark.parametrize("context", [False, True])
@pytest.mark.parametrize("shell_name", ["powershell.exe", "pwsh"])
def test_powershell_wrapper_keeps_command_without_handover(
    context: bool,
    shell_name: str,
    tmp_path: Path,
    native_powershell: str,
) -> None:
    if shell_name == "powershell.exe" and os.name != "nt":
        pytest.skip("Windows PowerShell requires a native Windows process")
    shell = shutil.which(shell_name)
    if shell is None:
        pytest.skip(f"{shell_name} is unavailable")
    scripts = tmp_path / "plugin" / "scripts"
    scripts.mkdir(parents=True)
    marker = tmp_path / "command-ran"
    (scripts / "post-tool-hook.ps1").write_text(
        "function Invoke-PostToolHook { param($Raw)\n"
        "  [IO.File]::WriteAllText($env:SELECTION_MARKER, 'command') }\n",
        encoding="utf-8",
    )
    entry = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))["hooks"][
        "postToolUse"
    ][0]
    for mode in ("command", "resident"):
        marker.unlink(missing_ok=True)
        env = _environment(
            COPILOT_PLUGIN_ROOT=str(scripts.parent),
            SELECTION_MARKER=str(marker),
            AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION=mode,
        )
        if context:
            env["COPILOT_EXTENSIONS_CONTEXT"] = str(tmp_path / "context.json")
        result = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", entry["powershell"]],
            input="{}",
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
            **no_window_kwargs(),
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.exists(), mode


def test_cached_powershell_entry_does_not_claim_handover_without_proof(
    tmp_path: Path, native_powershell: str
) -> None:
    env = _environment(
        AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION="resident",
        USERPROFILE=str(tmp_path / "absent-home"),
    )
    command = (
        f". '{PLUGIN / 'scripts' / 'post-tool-hook.ps1'}'; "
        'Invoke-PostToolHook -Raw \'{"toolName":"edit"}\''
    )
    result = subprocess.run(
        [native_powershell, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert "completion is unconfirmed" in result.stderr


@pytest.mark.parametrize("context", [False, True])
def test_posix_wrapper_keeps_command_without_handover(
    context: bool,
    tmp_path: Path,
    native_bash: str,
) -> None:
    scripts = tmp_path / "plugin" / "scripts"
    scripts.mkdir(parents=True)
    marker = tmp_path / "command-ran"
    (scripts / "hook_client.py").write_text(
        "import os, pathlib\npathlib.Path(os.environ['SELECTION_MARKER']).write_text('command')\n",
        encoding="utf-8",
    )
    entry = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))["hooks"][
        "postToolUse"
    ][0]
    env = _environment(
        AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION="resident",
        HOME=str(tmp_path / "absent-home"),
        COPILOT_PLUGIN_ROOT=str(scripts.parent),
        SELECTION_MARKER=str(marker),
    )
    if context:
        env["COPILOT_EXTENSIONS_CONTEXT"] = str(tmp_path / "context.json")
    result = subprocess.run(
        [native_bash, "-c", entry["bash"]],
        input="{}",
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    assert marker.exists(), "selection alone cannot suppress the command hook"
