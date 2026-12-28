"""Live process proof, command fallback and resident withdrawal controls."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest
from agent_procutil import no_window_kwargs
from agent_procutil._daemon_instance_identity import birth_identity

PLUGIN = Path(__file__).resolve().parents[1]
SCRIPTS = PLUGIN / "scripts"
EXTENSION = PLUGIN / "extensions" / "agent-worktrees"
SESSION = "fixture-session"


def _proof(**changes: object) -> str:
    if sys.platform.startswith("linux"):
        start = Path(f"/proc/{os.getpid()}/stat").read_text().rsplit(") ", 1)[1].split()[19]
    else:
        start = birth_identity(os.getpid()).removeprefix("windows:") if os.name == "nt" else "1"
    return json.dumps({
        "schema": "agent-worktrees.resident-handover", "version": 1,
        "sessionId": SESSION, "pid": os.getpid(), "start": start,
        "pre": True, "post": True, **changes,
    }, separators=(",", ":"))


def _environment(tmp_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    for key in ("COPILOT_EXTENSIONS_CONTEXT", "COPILOT_AGENT_SESSION_ID"):
        env.pop(key, None)
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path),
               COPILOT_HOME=str(tmp_path / ".copilot"),
               COPILOT_PLUGIN_ROOT=str(tmp_path / "plugin"),
               AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION="resident",
               AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION="resident")
    return env


def _selection() -> Any:
    spec = importlib.util.spec_from_file_location("handover_selection", SCRIPTS / "hook_resident_selection.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("kind", ["pre", "post"])
@pytest.mark.parametrize("shell_name", ["bash", "pwsh", "powershell.exe"])
def test_command_wrapper_yields_only_until_the_proof_is_stale(
    kind: str, shell_name: str, tmp_path: Path, request: pytest.FixtureRequest,
) -> None:
    if shell_name == "powershell.exe" and os.name != "nt":
        pytest.skip("Windows PowerShell requires a native Windows process")
    request.getfixturevalue("native_bash" if shell_name == "bash" else "native_powershell")
    shell = shutil.which(shell_name)
    if not shell:
        pytest.skip(f"{shell_name} unavailable")
    if shell_name == "bash" and not sys.platform.startswith("linux"):
        pytest.skip("Bash process proof is Linux-only")
    env = _environment(tmp_path)
    scripts = tmp_path / "plugin" / "scripts"
    scripts.mkdir(parents=True)
    for name in ("resident-handover.sh", "resident-handover.ps1"):
        shutil.copyfile(SCRIPTS / name, scripts / name)
    # Echoing the complete payload also catches corruption while forwarding a
    # consumed prefix to the fallback, including text after the first 200 chars.
    (scripts / "hook_client.py").write_text("import sys\nsys.stdout.write(sys.stdin.read())\n")
    native_entry = (SCRIPTS / "pre-tool-hook.ps1").read_text(encoding="utf-8")
    admission = "    $admission = "
    assert native_entry.count(admission) == 1
    (scripts / "pre-tool-hook.ps1").write_text(
        native_entry.replace(admission, "    [Console]::Out.Write($raw)\n    exit 0\n" + admission),
        encoding="utf-8",
    )
    (scripts / "post-tool-hook.ps1").write_text(
        "function Invoke-PostToolHook { param([string]$Raw) [Console]::Out.Write($Raw) }\n",
        encoding="utf-8")
    path = Path(env["COPILOT_HOME"]) / "session-state" / SESSION / "agent-worktrees-resident.json"
    path.parent.mkdir(parents=True)
    payload = json.dumps({
        "sessionId": SESSION, "toolName": "bash",
        "toolArgs": {"command": "echo '" + "x" * 250 + "\nnon-ascii-\u00e9'"},
    }, ensure_ascii=False, separators=(",", ":"))
    entry = json.loads((PLUGIN / "hooks.json").read_text())["hooks"][f"{kind}ToolUse"][0]
    command = (
        [shell, "-c", entry["bash"]] if shell_name == "bash" else
        [shell, "-NoProfile", "-NonInteractive", "-Command", entry["powershell"]]
    )
    for proof, yields in (
        (_proof(), True), (_proof(start=str(int(json.loads(_proof())["start"]) + 1)), False),
        (_proof(start="1"), False), (_proof(sessionId="other"), False),
        (_proof(**{kind: False}), False), ("{}", False), (None, False),
    ):
        if proof is None:
            path.unlink()
        else:
            path.write_text(proof, encoding="utf-8")
        result = subprocess.run(command, input=payload, capture_output=True, text=True,
                                encoding="utf-8", env=env, timeout=15, **no_window_kwargs())
        assert result.returncode == 0, result.stderr
        yields = yields and (sys.platform.startswith("linux") or sys.platform == "win32")
        assert result.stdout == ("" if yields else payload), (proof, result.stdout, result.stderr)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Python proof reader is Linux-only")
def test_python_handover_reader_rejects_unproven_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    path = tmp_path / "session-state" / SESSION / "agent-worktrees-resident.json"
    path.parent.mkdir(parents=True)
    raw = json.dumps({"sessionId": SESSION, "toolName": "edit"}, separators=(",", ":"))
    selection = _selection()
    assert not selection.proven("preToolUse", raw)
    for text in ("{}", _proof(start="1"), _proof(sessionId="other"), _proof(pid=2**31),
                 _proof(pre=False), _proof() + "\n", "x" * 1025):
        path.write_text(text, encoding="utf-8")
        assert not selection.proven("preToolUse", raw), text
    path.write_text(_proof(pre=False), encoding="utf-8")
    assert selection.proven("postToolUse", raw)
    assert not selection.proven("postToolUse", '{"toolName":"edit","sessionId":"fixture-session"}')
    target = tmp_path / "target.json"
    path.rename(target)
    path.symlink_to(target)
    assert not selection.proven("postToolUse", raw)


@pytest.mark.parametrize("reader", ["python", "bash", "pwsh"])
def test_exited_unreaped_process_does_not_prove_a_resident(
    reader: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> None:
    if not sys.platform.startswith("linux"):
        pytest.skip("unreaped Linux process control")
    shell = (
        request.getfixturevalue("native_bash" if reader == "bash" else "native_powershell")
        if reader != "python" else None
    )
    env = _environment(tmp_path)
    monkeypatch.setenv("COPILOT_HOME", env["COPILOT_HOME"])
    path = Path(env["COPILOT_HOME"]) / "session-state" / SESSION / "agent-worktrees-resident.json"
    path.parent.mkdir(parents=True)
    payload = json.dumps({"sessionId": SESSION, "toolName": "edit"}, separators=(",", ":"))
    with subprocess.Popen([sys.executable, "-c", "pass"], **no_window_kwargs()) as child:
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        fields = Path(f"/proc/{child.pid}/stat").read_text().rsplit(") ", 1)[1].split()
        assert fields[0] == "Z"
        path.write_text(_proof(pid=child.pid, start=fields[19]), encoding="utf-8")
        if reader == "python":
            assert not _selection().proven("preToolUse", payload)
        else:
            assert shell is not None
            env["HANDOVER_READER"] = str(SCRIPTS / f"resident-handover.{'sh' if reader == 'bash' else 'ps1'}")
            env["HANDOVER_INPUT"] = payload
            command = (
                [shell, "-c", '. "$HANDOVER_READER"; resident_handover_proven pre "$HANDOVER_INPUT" && exit 1; exit 0']
                if reader == "bash" else
                [shell, "-NoProfile", "-NonInteractive", "-Command",
                 ". $env:HANDOVER_READER; if (Test-ResidentHandover pre $env:HANDOVER_INPUT) { exit 1 }; exit 0"]
            )
            result = subprocess.run(command, env=env, capture_output=True, text=True,
                                    timeout=15, **no_window_kwargs())
            assert result.returncode == 0, result.stderr


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="proof publication is Linux/Windows-only")
def test_resident_confirmation_withdrawal_and_cleanup(tmp_path: Path) -> None:
    node = shutil.which("node")
    assert node, "resident handover requires Node"
    script = r"""
import assert from "node:assert/strict";
import { existsSync, mkdirSync, readFileSync, renameSync, rmdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
const [root, home] = process.argv.slice(2);
const { createHandover, startToken } = await import(pathToFileURL(join(root, "resident-handover.mjs")));
const { createResidentPreToolHook } = await import(pathToFileURL(join(root, "resident-pre-tool.mjs")));
const { createResidentPostToolHook } = await import(pathToFileURL(join(root, "resident-post-tool.mjs")));
const environment = { COPILOT_HOME: home, PRETOOL_KILLSWITCH_STATE_FILE: join(home, "stop.json") };
const exits = [];
const handover = createHandover({ environment, registerExit: handler => exits.push(handler) });
const sessionId = "fixture-session";
let startReads = 0;
const delayed = createHandover({ environment, resolveStart: () => { startReads++; return ""; } });
assert.equal(startReads, 0, "construction does no process-file read before join");
delayed.confirm("pre", sessionId);
assert.equal(startReads, 1, "process identity is read only after a successful callback");
const path = join(home, "session-state", sessionId, "agent-worktrees-resident.json");
const input = { sessionId, workingDirectory: home, toolName: "edit", toolArgs: { path: "x" } };
const read = () => JSON.parse(readFileSync(path, "utf8"));
let admitted = false;
let fail = false;
const pre = createResidentPreToolHook({
  scriptsRoot: home, environment, handover, platform: "linux", report: () => {},
  admit: async () => admitted,
  invokePolicy: async () => {
    if (fail) throw new Error("fixture");
    return { permissionDecision: "deny" };
  },
});
const post = createResidentPostToolHook({
  environment, handover, report: () => {},
  localFallback: async () => {
    if (fail) throw new Error("fixture");
    return {};
  },
});
await pre(input);
assert.equal(existsSync(path), false, "unadmitted callback is not serving proof");
admitted = true;
assert.equal((await pre(input)).permissionDecision, "deny");
await handover.confirm("pre", sessionId);
assert.equal(existsSync(path), false, "a missing session directory is not created");
mkdirSync(join(home, "session-state", sessionId), { recursive: true });
await pre(input);
assert.equal(read().pre, true, "failed publication is retried");
assert.equal(read().post, false);
assert.equal(read().start, await startToken(), "writer binds the stable native process birth");
await post(input);
assert.equal(read().post, true);
fail = true;
assert.match((await pre(input)).additionalContext, /Boundary:/);
assert.equal(read().pre, false);
assert.equal(read().post, true, "withdrawal is per kind");
await post(input);
assert.equal(existsSync(path), false, "both withdrawn removes the proof");
fail = false;
await pre(input);
assert.equal(exits.length, 1, "one exit handler across retries");
exits[0]();
assert.equal(existsSync(path), false);
await pre(input);
await post(input);
writeFileSync(path, JSON.stringify({ ...read(), pid: process.pid + 1 }));
const replacement = readFileSync(path, "utf8");
handover.withdraw("pre");
assert.equal(readFileSync(path, "utf8"), replacement, "withdrawal never rewrites another writer's proof");
handover.close();
assert.equal(readFileSync(path, "utf8"), replacement, "cleanup never removes another writer's proof");
createHandover({ environment, start: "" }).confirm("post", sessionId);
assert.equal(read().pid, process.pid + 1, "unknown process birth cannot publish");
assert.equal(startToken({ platform: "darwin" }), "");
await pre(input);
assert.equal(read().pre, true);
assert.equal(read().post, false, "replacement discarded the old writer's other-kind flag");
await post(input);
renameSync(path, path + ".saved");
mkdirSync(path);
handover.withdraw("pre");
rmdirSync(path);
renameSync(path + ".saved", path);
handover.withdraw("pre");
assert.equal(read().pre, false, "an unreadable withdrawal is retried");
assert.equal(read().post, true);
handover.close();
"""
    env = _environment(tmp_path)
    result = subprocess.run([node, "--input-type=module", "-", str(EXTENSION), str(tmp_path)],
                            input=script, capture_output=True, text=True, env=env,
                            timeout=15, **no_window_kwargs())
    assert result.returncode == 0, result.stdout + result.stderr


def test_process_birth_resolution_does_not_delay_or_resurrect_callbacks(tmp_path: Path) -> None:
    node = shutil.which("node")
    assert node, "resident handover requires Node"
    script = r"""
import assert from "node:assert/strict";
import { existsSync, mkdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
const [root, home] = process.argv.slice(2);
const { createHandover, startToken } = await import(pathToFileURL(join(root, "resident-handover.mjs")));
const environment = { COPILOT_HOME: home };
const sessionId = "fixture-session";
const path = join(home, "session-state", sessionId, "agent-worktrees-resident.json");
mkdirSync(join(home, "session-state", sessionId), { recursive: true });
for (const action of ["withdraw", "close"]) {
  let resolve;
  let calls = 0;
  const handover = createHandover({
    environment, registerExit: () => {},
    resolveStart: () => { calls++; return new Promise(done => { resolve = done; }); },
  });
  const pending = handover.confirm("pre", sessionId);
  handover.confirm("post", sessionId);
  assert.equal(calls, 1, "one process-birth query for concurrent callbacks");
  assert.equal(existsSync(path), false, "unresolved identity keeps the command fallback");
  if (action === "close") handover.close();
  else handover.withdraw("pre");
  resolve("123");
  await pending;
  if (action === "close") assert.equal(existsSync(path), false, "close cancels pending publication");
  else {
    // Nothing was published before withdrawal, so no current proof can be owned.
    assert.equal(existsSync(path), false, "late identity never resurrects withdrawn evidence");
    await handover.confirm("post", sessionId);
    const proof = JSON.parse(readFileSync(path, "utf8"));
    assert.equal(proof.pre, false);
    assert.equal(proof.post, true);
    handover.close();
  }
}
for (const [error, stdout] of [[new Error("unavailable"), ""], [null, "invalid"], [null, "123"]]) {
  let calls = 0;
  assert.equal(await startToken({
    platform: "win32", systemRoot: home,
    execute: (file, args, options, done) => {
      calls++;
      assert.equal(options.windowsHide, true);
      assert.equal(options.timeout, 1500);
      done(error, stdout);
    },
  }), error || stdout === "invalid" ? "" : "123");
  assert.equal(calls, 1);
}
"""
    result = subprocess.run(
        [node, "--input-type=module", "-", str(EXTENSION), str(tmp_path)],
        input=script, capture_output=True, text=True, env=_environment(tmp_path),
        timeout=15, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_callbacks_withdraw_after_incomplete_evaluation(tmp_path: Path) -> None:
    node = shutil.which("node")
    assert node, "resident callbacks require Node"
    script = r"""
import assert from "node:assert/strict";
import { writeFileSync } from "node:fs";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
const [root, home] = process.argv.slice(2);
const { createResidentPreToolHook } = await import(pathToFileURL(join(root, "resident-pre-tool.mjs")));
const { createResidentPostToolHook } = await import(pathToFileURL(join(root, "resident-post-tool.mjs")));
const serving = new Set();
const handover = { confirm: kind => serving.add(kind), withdraw: kind => serving.delete(kind) };
const environment = { PRETOOL_KILLSWITCH_STATE_FILE: join(home, "stop.json") };
const input = { sessionId: "fixture", workingDirectory: home, toolName: "edit" };
let admitted = true;
let result = { permissionDecision: "deny" };
const pre = createResidentPreToolHook({
  scriptsRoot: home, environment, handover, platform: "linux", report: () => {},
  admit: async () => admitted, invokePolicy: async () => result,
});
assert.deepEqual(await pre(input), result);
assert.equal(serving.has("pre"), true);
admitted = false;
assert.deepEqual(await pre(input), {});
assert.equal(serving.has("pre"), false, "lost admission withdraws serving proof");
admitted = true;
for (const incomplete of [
  { additionalContext: "[agent-worktrees pre-tool] Boundary: unavailable." },
  { permissionDecision: "ask", permissionDecisionReason: "[agent-worktrees pre-tool] Boundary: unavailable." },
  { permissionDecision: "deny", additionalContext: "[agent-worktrees pre-tool] Boundary: unavailable." },
  { additionalContext: "[agent-worktrees pre-tool] Text truncated to fit native response." },
]) {
  result = {};
  await pre(input);
  assert.equal(serving.has("pre"), true, "complete result restores serving proof");
  result = incomplete;
  assert.deepEqual(await pre(input), incomplete, "confirmed decisions and diagnostics are preserved");
  assert.equal(serving.has("pre"), false, "incomplete policy must not suppress command fallback");
}
result = {};
await pre(input);
writeFileSync(environment.PRETOOL_KILLSWITCH_STATE_FILE, JSON.stringify({ active: true }));
assert.deepEqual(await pre(input), {});
assert.equal(serving.has("pre"), false, "an active stop withdraws serving proof");
const post = createResidentPostToolHook({
  environment, handover, report: () => {}, localFallback: async () => ({}),
});
await post(input);
assert.equal(serving.has("post"), true);
await post({ ...input, workingDirectory: undefined });
assert.equal(serving.has("post"), false, "invalid SDK input withdraws delivery proof");
"""
    result = subprocess.run(
        [node, "--input-type=module", "-", str(EXTENSION), str(tmp_path)],
        input=script, capture_output=True, text=True, env=_environment(tmp_path),
        timeout=15, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
