"""Windows resident pre-tool evaluation in the selected status monitor."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest

PLUGIN = Path(__file__).resolve().parents[1]


NATIVE_DRIVER = r"""
import { pathToFileURL } from "node:url";
const config = JSON.parse(process.argv[2]);
const { createPythonPolicy, createResidentPreToolHook, RESIDENT_PRE_TOOLS } =
  await import(pathToFileURL(config.module));
const environment = { ...process.env, ...config.environment };
let calls = 0;
let probes = 0;
const reports = [];
const local = config.python ?
  createPythonPolicy({ scriptsRoot: config.scriptsRoot, python: config.python, environment }) :
  async () => ({ permissionDecision: "deny", permissionDecisionReason: "local policy" });
const hook = createResidentPreToolHook({
  scriptsRoot: config.scriptsRoot, environment, platform: config.platform,
  discoveryHome: config.discoveryHome, admit: async () => true,
  report: reason => reports.push(reason),
  invokePolicy: async payload => { calls++; return local(payload); },
  probeElevation: async () => { probes++; return config.elevated; },
});
const results = [];
for (const input of config.inputs) results.push(await hook({ ...input, timestamp: new Date() }));
process.stdout.write(JSON.stringify({ results, calls, probes, reports, tools: [...RESIDENT_PRE_TOOLS] }));
"""


def _native_hook(env: dict[str, str], **config: Any) -> dict[str, Any]:
    from agent_procutil import no_window_kwargs

    node = shutil.which("node")
    assert node, "resident hook contract requires Node"
    config.setdefault("module", str(PLUGIN / "extensions" / "agent-worktrees" / "resident-pre-tool.mjs"))
    config.setdefault("platform", "win32")
    config.setdefault("elevated", False)
    config.setdefault("environment", {})
    result = subprocess.run(
        [node, "--input-type=module", "-", json.dumps(config)], input=NATIVE_DRIVER,
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=40, **no_window_kwargs(),
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    output: dict[str, Any] = json.loads(result.stdout)
    return output


@contextmanager
def _selected_resident(
    home: Path, decide: Callable[[str, dict[str, Any], float], Any], **lock: Any,
) -> Iterator[None]:
    from agent_worktrees.hook_ipc import HookIpcServer

    server = HookIpcServer(decide)
    server.start()
    path = home / ".agent-worktrees" / "status-monitor.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.write_text(json.dumps({"pid": os.getpid(), **server.rendezvous(), **lock}), encoding="utf-8")
        yield
    finally:
        server.close()
        path.unlink(missing_ok=True)


def _sdk(cwd: Path, tool: str, **args: Any) -> dict[str, Any]:
    return {"toolName": tool, "toolArgs": args, "workingDirectory": str(cwd), "sessionId": "native-fixture"}


@pytest.mark.parametrize("case", [
    "decision", "unmatched", "deny-boundary", "boundary", "refused", "stale-generation",
    "wrong-token", "no-lock", "pr-close", "escaped", "context", "apply-patch", "batch",
    "elevation-unknown", "posix", "drift", "truncated", "revision-unsupported", "unadmitted",
])
def test_resident_pretool_native_policy(case: str, tmp_path: Path) -> None:
    from agent_worktrees.hook_ipc import NATIVE_TOOL_POLICY_CAPABILITY, HookUnavailable
    from agent_worktrees.resident_hook_admission import unadmitted_reply
    from agent_worktrees.native_tool_policy import (
        POLICY_SOURCES, POLICY_SWITCHES, _bounded_result, policy_revision, unavailable,
    )

    home = tmp_path / "home"
    home.mkdir()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("hook-read-policy.json", *POLICY_SOURCES):
        shutil.copyfile(PLUGIN / "scripts" / name, scripts / name)
    if case == "drift":
        with (scripts / "cross_repo_guard.py").open("a", encoding="utf-8") as handle:
            handle.write("\n# unattested\n")
    seen: list[tuple[str, dict[str, Any]]] = []

    def decide(kind: str, payload: dict[str, Any], deadline: float) -> dict[str, Any]:
        seen.append((kind, payload))
        if case == "refused":
            raise HookUnavailable("superseded")
        if case == "unadmitted":
            # The monitor's own membership check rejects a session the caller admitted.
            return unadmitted_reply(kind, payload)
        if case == "boundary":
            return unavailable("fixture guard evaluation failed")
        if case == "truncated":
            # A long earlier warning leaves no room for the later boundary.
            result = _bounded_result({"additionalContext": "\n\n".join(
                ("earlier guard warning " * 4000, unavailable("fixture guard evaluation failed")["additionalContext"]),
            )})
            assert "Boundary:" not in result["additionalContext"]
            return result
        if case == "deny-boundary":
            return {"permissionDecision": "deny", "permissionDecisionReason": "resident policy",
                    **unavailable("fixture guard evaluation failed")}
        return {"permissionDecision": "deny", "permissionDecisionReason": "resident policy"}

    env = os.environ.copy()
    env.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    env.pop("AGENT_HOME", None)
    for name in POLICY_SWITCHES:
        env.pop(name, None)
    env.update(HOME=str(home), USERPROFILE=str(home), PRETOOL_KILLSWITCH_STATE_FILE=str(home / "absent.json"),
               ANCHOR_WRITE_GUARD_MODE="ask")
    inputs = {
        "unmatched": [_sdk(tmp_path, tool) for tool in ("sql", "read_agent", "session_artifacts", "view")],
        "drift": [_sdk(tmp_path, "sql")],
        "pr-close": [_sdk(tmp_path, "bash", command="gh pr close 5")],
        "escaped": [{**_sdk(tmp_path, "bash"), "toolArgs": '{"command": "gh pr \\u0063lose 5"}'}],
        "apply-patch": [_sdk(tmp_path, "apply_patch", input="*** Begin Patch\n*** End Patch\n")],
        "batch": [{**_sdk(tmp_path, "bash"), "toolCalls": [{"name": "bash", "args": {"command": "git status"}}]}],
    }.get(case, [_sdk(tmp_path, "bash", command="git status"), _sdk(tmp_path, "edit", path="notes.txt")])
    lock: dict[str, Any] = {"hook_generation": "stale"} if case == "stale-generation" else (
        {"hook_token": "wrong"} if case == "wrong-token" else {})
    if case == "revision-unsupported":
        lock = {"hook_capabilities": [NATIVE_TOOL_POLICY_CAPABILITY]}
    config: dict[str, Any] = {
        "scriptsRoot": str(scripts), "discoveryHome": str(home), "inputs": inputs,
        "platform": "linux" if case == "posix" else "win32",
        "elevated": None if case == "elevation-unknown" else False,
        "environment": {"COPILOT_EXTENSIONS_CONTEXT": "fixture-receipt"} if case == "context" else {},
    }
    if case == "no-lock":
        output = _native_hook(env, **config)
    else:
        with _selected_resident(home, decide, **lock):
            output = _native_hook(env, **config)

    entries = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))["hooks"]["preToolUse"]
    matched = [tool for entry in entries for tool in entry["matcher"].split("|")]
    assert len(matched) == len(set(matched))
    assert sorted(output["tools"]) == sorted(matched)
    assert output["reports"] == []
    if case == "unmatched":
        assert output["results"] == [{}] * len(inputs)
        assert (output["calls"], output["probes"], seen) == (0, 0, [])
        return
    if case in {"decision", "deny-boundary"}:
        assert [result["permissionDecisionReason"] for result in output["results"]] == ["resident policy"] * 2
        assert output["calls"] == 0
        assert [kind for kind, _ in seen] == ["preToolUse"] * 2
        payload = seen[0][1]
        assert payload["cwd"] == payload["workingDirectory"] == str(tmp_path)
        assert payload["toolArgs"] == {"command": "git status"}
        metadata = payload["_agentWorktrees"]
        assert metadata["nativePolicy"] == 1 and metadata["callerElevated"] is False
        # The caller's own sources, hashed as the resident hashes the sources it loaded.
        assert metadata["policyRevision"] == policy_revision(scripts)
        # The same switches the Windows command hook forwards for either event.
        forwarded = (*POLICY_SWITCHES, "AGENT_WORKTREES_NUDGE", "AGENT_WORKTREES_AGENDA_NUDGE",
                     "AGENT_WORKTREES_NUDGE_CALLS", "AGENT_WORKTREES_NUDGE_MINUTES")
        assert metadata["environment"] == {
            name: "ask" if name == "ANCHOR_WRITE_GUARD_MODE" else None for name in forwarded
        }
        return
    # Every other shape is evaluated by the complete local Python policy instead.
    assert [result["permissionDecisionReason"] for result in output["results"]] == ["local policy"] * len(inputs)
    assert output["calls"] == len(inputs)
    contacted = case in {"boundary", "refused", "truncated", "unadmitted"}
    assert len(seen) == (len(inputs) if contacted else 0)
    if case == "unadmitted":
        # Command-hook requests carry no revision and keep their existing empty reply.
        assert unadmitted_reply("preToolUse", {"_agentWorktrees": {"nativePolicy": 1}}) == {}


@pytest.mark.parametrize("case", ["match", "other-sources", "replaced"])
def test_resident_pretool_native_policy_matches_local_guards(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.util

    from agent_worktrees.__main__ import _ResidentHookPolicy
    from agent_worktrees.native_tool_policy import dispatch_pre
    from test_hook_pre_relevance import _pretool_recovery_fixture

    home, cwd, scripts, env = _pretool_recovery_fixture(tmp_path, "none")
    spec = importlib.util.spec_from_file_location("native_parity_client", scripts / "hook_client.py")
    assert spec and spec.loader
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    policy = _ResidentHookPolicy(client)
    caller = scripts
    if case == "other-sources":
        # A payload update the resident has not loaded: the caller's guard differs.
        caller = tmp_path / "updated-scripts"
        shutil.copytree(scripts, caller)
        with (caller / "anchor_write_guard.py").open("a", encoding="utf-8") as handle:
            handle.write("\n# updated\n")
    elif case == "replaced":
        # Identical text, but replaced after the resident recorded what it loaded.
        guard = scripts / "anchor_write_guard.py"
        guard.write_bytes(guard.read_bytes())
        os.utime(guard, ns=(guard.stat().st_atime_ns, guard.stat().st_mtime_ns + 10**9))
    # The selected resident evaluates the same guard sources in the caller's home and settings.
    for name in set(os.environ) - set(env):
        monkeypatch.delenv(name)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    seen: list[dict[str, Any]] = []

    def decide(kind: str, payload: dict[str, Any], deadline: float) -> dict[str, Any]:
        seen.append(payload)
        return dispatch_pre(policy, payload, deadline)

    protected = str(cwd / "efforts" / "active" / "fixture.md")
    inputs = [
        _sdk(cwd, "create", path=protected, file_text="x"),
        _sdk(cwd, "bash", command="git status"),
        _sdk(cwd, "edit", path=str(cwd / "src" / "module.py"), old_str="a", new_str="b"),
    ]
    with _selected_resident(home, decide):
        native = _native_hook(env, scriptsRoot=str(caller), discoveryHome=str(home), inputs=inputs)
    if case != "match":
        # The resident refuses the revision, so the caller runs its own complete policy.
        assert native["calls"] == len(seen) == len(inputs)
        assert [result["permissionDecisionReason"] for result in native["results"]] == ["local policy"] * len(inputs)
        return
    # The SDK hook admits the session itself; compare with the complete local policy it would run.
    local = []
    for event in inputs:
        result = client.decide("preToolUse", {**event, "cwd": event["workingDirectory"]}, require_policy=True)
        result.pop("_stderr", None)
        local.append(result)
    assert native["calls"] == 0 and len(seen) == len(inputs)
    assert native["results"] == local
    assert native["results"][0]["permissionDecision"] == "deny"
    assert "personal" in native["results"][0]["permissionDecisionReason"].lower()
    assert native["results"][1:] == [{}, {}]


def test_resident_pretool_elevation_probe_never_guesses() -> None:
    script = r"""
import { pathToFileURL } from "node:url";
const { createElevationProbe } = await import(pathToFileURL(process.argv[2]));
const [python] = process.argv.slice(3);
const answers = [];
for (const options of [
  { python: "python.exe", platform: "win32" }, { python, platform: "linux" },
  { python: python + ".missing", platform: "win32" },
]) {
  const probe = createElevationProbe(options);
  answers.push(await probe());
}
if (process.platform === "win32") {
  const probe = createElevationProbe({ python });
  const first = probe();
  answers.push(first === probe(), await first, await probe());
}
process.stdout.write(JSON.stringify(answers));
"""
    from agent_procutil import no_window_kwargs

    node = shutil.which("node")
    assert node
    result = subprocess.run(
        [node, "--input-type=module", "-", str(PLUGIN / "extensions" / "agent-worktrees" / "resident-pre-tool.mjs"),
         sys.executable], input=script, capture_output=True, text=True, encoding="utf-8", timeout=30,
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    answers = json.loads(result.stdout)
    assert answers[:3] == [None, None, None]
    if os.name == "nt":
        assert answers[3] is True and isinstance(answers[4], bool) and answers[5] == answers[4]
