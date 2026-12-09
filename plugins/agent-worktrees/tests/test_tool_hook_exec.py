"""Reconstructive tests for the Windows ``exec`` tool-hook launcher.

``scripts/tool-hook-exec.cmd`` runs the installed slot Python hook client
directly; the client asks the canonical ``versioned_runtime.is_complete`` about
its slot before it reads stdin and exits 78 when the slot is incomplete, so the
launcher can try ``last-known-good`` and then the PowerShell hook with stdin
still unread. Every context the Python client does not model (prepared
installation context, ``AGENT_HOME``, resident mode) goes straight to the
PowerShell hook. Every path exits 0 so a launcher failure never denies a tool.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import types
import venv
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe launcher")

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
LAUNCHER = SCRIPTS / "tool-hook-exec.cmd"
PAYLOAD = '{"toolName":"powershell","toolArgs":{"command":"echo \\u00e9"}}'
# Runs the real slot check (real hook_client.py and versioned_runtime.py under
# -S -B) before stdin, then reports what the launcher handed over.
FAKE_CLIENT = (
    "import importlib.util, json, os, sys\n"
    "if '--require-slot' in sys.argv:\n"
    "    spec = importlib.util.spec_from_file_location('real_client', os.environ['REAL_HOOK_CLIENT'])\n"
    "    real = importlib.util.module_from_spec(spec)\n"
    "    spec.loader.exec_module(real)\n"
    "    if not real._slot_complete(sys.argv[sys.argv.index('--require-slot') + 1]):\n"
    "        sys.exit(78)\n"
    "raw = sys.stdin.read()\n"
    "print(json.dumps({'client': sys.argv[1], 'args': sys.argv[2:], 'raw': raw, 'no_site': sys.flags.no_site,\n"
    "                  'cwd': os.getcwd(), 'exe': sys.executable}))\n"
    "sys.exit(int(os.environ.get('FAKE_CLIENT_EXIT', '0')))\n"
)
FAKE_PRE = (
    "param([string]$Raw)\n"
    "if (-not $PSBoundParameters.ContainsKey('Raw')) { $Raw = [Console]::In.ReadToEnd() }\n"
    "[Console]::Out.Write('PS-PRE:' + $Raw)\n"
    "exit [int]$env:FAKE_PS_EXIT\n"
)
FAKE_POST = (
    "function Invoke-PostToolHook { param([string]$Raw)\n"
    "  [IO.File]::WriteAllText($env:POST_SIDE_EFFECT, $Raw) }\n"
)
FAKE_HANDOVER = (
    "function Test-ResidentHandover { param($Kind, $Raw)\n"
    "  [IO.File]::WriteAllText($env:HANDOVER_MARK, $Kind + '|' + $Raw); return $false }\n"
)
PRE_COMPAT = "[agent-worktrees pre-tool] Boundary: compatibility entry failed."
PRE_UNAVAILABLE = "[agent-worktrees pre-tool] Boundary: command entry unavailable."
POST_UNAVAILABLE = "agent-worktrees postToolUse: native hook unavailable"
POST_UNCONFIRMED = "advisory/accounting completion is unconfirmed"


@pytest.fixture(scope="module")
def base_venv(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("venv") / "env"
    venv.create(path, with_pip=False)
    return path


@pytest.fixture
def layout(tmp_path: Path, base_venv: Path) -> dict:
    # Spaces and parentheses in every path prove the launcher quotes cleanly.
    root = tmp_path / "Program Files (x86)"
    plugin = root / "plugin (dev)"
    scripts = plugin / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy2(LAUNCHER, scripts / LAUNCHER.name)
    (scripts / "hook_client.py").write_text(FAKE_CLIENT, encoding="utf-8")
    (scripts / "pre-tool-hook.ps1").write_text(FAKE_PRE, encoding="utf-8")
    (scripts / "post-tool-hook.ps1").write_text(FAKE_POST, encoding="utf-8")
    (scripts / "resident-handover.ps1").write_text(FAKE_HANDOVER, encoding="utf-8")
    home = root / "user (home)"
    (home / ".agent-worktrees" / "versions").mkdir(parents=True)
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith(
        ("AGENT_WORKTREES_", "COPILOT_", "PYTHON"))}
    env.pop("AGENT_HOME", None)
    env.update(USERPROFILE=str(home), COPILOT_PLUGIN_ROOT=str(plugin),
               REAL_HOOK_CLIENT=str(SCRIPTS / "hook_client.py"),
               POST_SIDE_EFFECT=str(tmp_path / "post.txt"), HANDOVER_MARK=str(tmp_path / "handover.txt"))
    return {"home": home, "scripts": scripts, "env": env, "tmp": tmp_path, "venv": base_venv}


def _versions(layout: dict) -> Path:
    return layout["home"] / ".agent-worktrees" / "versions"


def _slot(layout: dict, version: str, interpreter: str = ".venv", payload_hash: str | None = None) -> Path:
    slot = _versions(layout) / version
    env_dir = slot / ".venv" if interpreter == ".venv" else slot
    (env_dir / "Scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy2(layout["venv"] / "Scripts" / "python.exe", env_dir / "Scripts" / "python.exe")
    shutil.copy2(layout["venv"] / "pyvenv.cfg", env_dir / "pyvenv.cfg")
    marker = {"version": version, "completed_at": "2026-01-01T00:00:00Z", "pid": 1}
    if payload_hash is not None:
        marker["payload_hash"] = payload_hash
    (slot / ".install-complete.json").write_text(json.dumps(marker), encoding="utf-8")
    return slot


def _select(layout: dict, marker: str, version: str) -> None:
    (layout["home"] / ".agent-worktrees" / marker).write_text(version + "\n", encoding="utf-8")


def _run(layout: dict, kind: str, **env: str) -> subprocess.CompletedProcess[str]:
    script = layout["scripts"] / LAUNCHER.name
    return subprocess.run(
        ["cmd.exe", "/d", "/c", str(script), kind], input=PAYLOAD, capture_output=True,
        encoding="utf-8", env={**layout["env"], **env}, timeout=60, check=False,
    )


def _client(result: subprocess.CompletedProcess[str], layout: dict, version: str) -> dict:
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["exe"].startswith(str(_versions(layout) / version))
    assert out["raw"] == PAYLOAD
    return out


@pytest.mark.parametrize("kind", ["preToolUse", "postToolUse"])
@pytest.mark.parametrize("interpreter", [".venv", "Scripts"])
@pytest.mark.parametrize("payload_hash", [None, "abc123"])
def test_complete_slot_runs_the_python_client_directly(
    layout: dict, kind: str, interpreter: str, payload_hash: str | None,
) -> None:
    _select(layout, "current-version", "1.0.0")
    _slot(layout, "1.0.0", interpreter, payload_hash)
    result = _run(layout, kind)
    out = _client(result, layout, "1.0.0")
    args = ["--no-local-fallback", "--require-slot", "1.0.0"]
    assert (out["client"], out["args"], out["no_site"], out["cwd"]) == (kind, args, 1, str(layout["home"]))
    assert result.stderr == ""


@pytest.mark.parametrize("current", [None, "missing", "..", "a\\b", "a/b", ""])
def test_last_known_good_slot_is_used_when_current_is_unusable(layout: dict, current: str | None) -> None:
    if current is not None:
        _select(layout, "current-version", current)
    _select(layout, "last-known-good", "0.9.0")
    _slot(layout, "0.9.0")
    assert _client(_run(layout, "preToolUse"), layout, "0.9.0")["client"] == "preToolUse"


@pytest.mark.parametrize("body", [
    "", "{}", '{"version": "9.9.9", "completed_at": "2026-01-01T00:00:00Z", "pid": 1}', '{"version": "1.0.0"}',
])
def test_incomplete_marker_falls_back_with_stdin_unread(layout: dict, body: str) -> None:
    _select(layout, "current-version", "1.0.0")
    slot = _slot(layout, "1.0.0")
    (slot / ".install-complete.json").write_text(body, encoding="utf-8")
    # No last-known-good: the PowerShell hook still receives the whole payload.
    assert _run(layout, "preToolUse").stdout == "PS-PRE:" + PAYLOAD
    post = _run(layout, "postToolUse")
    assert (post.returncode, post.stdout, post.stderr) == (0, "", "")
    assert (layout["tmp"] / "post.txt").read_text(encoding="utf-8") == PAYLOAD
    # A complete last-known-good slot is used next, again with the whole payload.
    _select(layout, "last-known-good", "0.9.0")
    _slot(layout, "0.9.0")
    _client(_run(layout, "preToolUse"), layout, "0.9.0")


def test_real_client_rejects_an_incomplete_slot_before_stdin(layout: dict) -> None:
    slot = _slot(layout, "1.0.0")
    (slot / ".install-complete.json").write_text('{"version": "1.0.0"}', encoding="utf-8")
    python = slot / ".venv" / "Scripts" / "python.exe"
    command = [str(python), "-S", "-B", str(SCRIPTS / "hook_client.py"), "postToolUse", "--require-slot", "1.0.0"]
    result = subprocess.run(command, input=PAYLOAD, capture_output=True, encoding="utf-8",
                            env=layout["env"], timeout=60, check=False)
    assert (result.returncode, result.stdout) == (78, ""), result.stderr


@pytest.mark.parametrize("env", [
    {"AGENT_HOME": "C:\\agent-home"},
    {"COPILOT_EXTENSIONS_CONTEXT": "prepared"},
    {"AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION": "resident"},
])
def test_pre_contexts_outside_the_client_delegate_to_powershell(layout: dict, env: dict) -> None:
    _select(layout, "current-version", "1.0.0")
    _slot(layout, "1.0.0")
    result = _run(layout, "preToolUse", **env)
    assert result.returncode == 0
    assert result.stdout == "PS-PRE:" + PAYLOAD
    handover = layout["tmp"] / "handover.txt"
    if "AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION" in env:
        assert handover.read_text(encoding="utf-8") == "pre|" + PAYLOAD
    else:
        assert not handover.exists()


@pytest.mark.parametrize("env", [
    {"AGENT_HOME": "C:\\agent-home"},
    {"COPILOT_EXTENSIONS_CONTEXT": "prepared"},
    {"AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION": "resident"},
])
def test_post_contexts_outside_the_client_delegate_to_powershell(layout: dict, env: dict) -> None:
    _select(layout, "current-version", "1.0.0")
    _slot(layout, "1.0.0")
    result = _run(layout, "postToolUse", **env)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert (layout["tmp"] / "post.txt").read_text(encoding="utf-8") == PAYLOAD
    handover = layout["tmp"] / "handover.txt"
    if "AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION" in env:
        assert handover.read_text(encoding="utf-8") == "post|" + PAYLOAD
    else:
        assert not handover.exists()


@pytest.mark.parametrize("slot_state", ["none", "no-marker", "no-interpreter"])
def test_missing_slot_falls_back_to_powershell_with_stdin(layout: dict, slot_state: str) -> None:
    if slot_state != "none":
        _select(layout, "current-version", "1.0.0")
        slot = _slot(layout, "1.0.0")
        if slot_state == "no-marker":
            (slot / ".install-complete.json").unlink()
        else:
            shutil.rmtree(slot / ".venv")
    pre = _run(layout, "preToolUse")
    assert (pre.returncode, pre.stdout) == (0, "PS-PRE:" + PAYLOAD)
    post = _run(layout, "postToolUse")
    assert (post.returncode, post.stdout, post.stderr) == (0, "", "")
    assert (layout["tmp"] / "post.txt").read_text(encoding="utf-8") == PAYLOAD


def test_failed_python_client_reports_boundary_without_replacement_json(layout: dict) -> None:
    _select(layout, "current-version", "1.0.0")
    _slot(layout, "1.0.0")
    result = _run(layout, "preToolUse", FAKE_CLIENT_EXIT="3")
    assert result.returncode == 0
    assert json.loads(result.stdout)["client"] == "preToolUse"
    assert "additionalContext" not in result.stdout
    assert result.stderr.startswith(PRE_COMPAT)
    post = _run(layout, "postToolUse", FAKE_CLIENT_EXIT="3")
    assert post.returncode == 0 and "postToolUse: compatibility hook failed" in post.stderr


def test_failed_powershell_hook_reports_boundary_and_exits_zero(layout: dict) -> None:
    result = _run(layout, "preToolUse", FAKE_PS_EXIT="5")
    assert result.returncode == 0
    assert "Boundary: native entry failed." in result.stderr


def test_unresolvable_root_emits_the_unavailable_boundary(layout: dict) -> None:
    env = {**layout["env"], "COPILOT_EXTENSIONS_CONTEXT": "prepared"}
    env.pop("COPILOT_PLUGIN_ROOT")
    layout["env"] = env
    pre = _run(layout, "preToolUse")
    assert pre.returncode == 0
    assert json.loads(pre.stdout)["additionalContext"].startswith(PRE_UNAVAILABLE)
    post = _run(layout, "postToolUse")
    assert post.returncode == 0 and post.stderr.startswith(POST_UNAVAILABLE)


def test_unknown_kind_is_a_silent_no_op(layout: dict) -> None:
    result = _run(layout, "sessionStart")
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("exec_hook_client", SCRIPTS / "hook_client.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("COPILOT_EXTENSIONS_CONTEXT", "AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION",
                 "AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION", *NATIVE_ENV_KEYS):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(module, "_managed_session_admitted", lambda payload: True)
    return module


def test_post_monitor_timeout_is_not_replayed_locally(
    client: types.ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    replays: list[dict] = []
    monkeypatch.setattr(client, "_fallback_post", lambda payload, home: replays.append(payload) or {})
    payload = {"toolName": "powershell", "_agentWorktrees": {}}

    def post(reply: dict | None, *argv: str) -> str:
        monkeypatch.setattr(client, "_request", lambda kind, payload, home, native=False: reply)
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        assert client.main(["postToolUse", *argv]) == 0
        return capsys.readouterr().err

    # A timed-out (None) reply is reported as unconfirmed and never replayed.
    assert POST_UNCONFIRMED in post(None, "--no-local-fallback")
    assert replays == []
    # A clean empty monitor reply is silent.
    assert post({}, "--no-local-fallback") == ""
    # Without the flag the existing local fallback still runs once.
    post(None)
    assert replays == [payload]


# The exact event policy switches post-tool-hook.ps1 forwards to the resident.
NATIVE_ENV_KEYS = (
    "AGENT_WORKTREES_NUDGE", "AGENT_WORKTREES_AGENDA_NUDGE", "AGENT_WORKTREES_NUDGE_CALLS",
    "AGENT_WORKTREES_NUDGE_MINUTES", "AGENT_WORKTREES_STATELESS_GUARD", "CROSS_REPO_GUARD",
    "CROSS_REPO_GUARD_MODE", "ANCHOR_WRITE_GUARD", "ANCHOR_WRITE_GUARD_MODE",
    "PR_SUPERSEDE_GUARD", "PR_SUPERSEDE_GUARD_MODE",
)
NATIVE_BOUNDARY = "selected native policy resident"


def _native_monitor(client: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                    reply: dict | str) -> list[dict]:
    """Serve one real loopback request; reply "refused" closes the port, "silent" never answers."""
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]
    seen: list[dict] = []

    def serve() -> None:
        with server:
            conn, _ = server.accept()
            with conn:
                data = b""
                while not data.endswith(b"\n"):
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                seen.append(json.loads(data))
                if reply == "silent":
                    time.sleep(1.5)
                else:
                    conn.sendall(json.dumps(reply).encode("utf-8") + b"\n")

    if reply == "refused":
        server.close()
    else:
        threading.Thread(target=serve, daemon=True).start()
    (tmp_path / "status-monitor.lock").write_text(json.dumps({
        "hook_transport": "tcp", "hook_endpoint": f"127.0.0.1:{port}", "hook_token": "t",
        "hook_generation": "gen-7", "hook_capabilities": ["native-tool-policy-v1"],
    }), encoding="utf-8")
    monkeypatch.setattr(client, "_selected_runtime_root", lambda home: tmp_path)
    monkeypatch.setattr(client, "_lock_matches_context", lambda lock, home: True)
    real_load = client._load_sibling
    no_owned_observations = types.SimpleNamespace(
        execute_owned_observations=lambda *args: pytest.fail("native mode ran local observations"),
        hold_pending=lambda error: None)
    monkeypatch.setattr(client, "_load_sibling", lambda name: (
        types.SimpleNamespace(is_active=lambda: False) if name == "pretool_killswitch.py"
        else no_owned_observations if name == "hook_pre_policy.py" else real_load(name)))
    monkeypatch.setattr(client, "_fallback_pre", lambda *args, **kwargs: pytest.fail("ran _fallback_pre"))
    monkeypatch.setattr(client, "_fallback_post", lambda *args, **kwargs: pytest.fail("ran _fallback_post"))
    return seen


def _native_main(client: types.ModuleType, monkeypatch: pytest.MonkeyPatch, kind: str,
                 payload: dict) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert client.main([kind, "--no-local-fallback"]) == 0


def test_native_pre_sends_generation_policy_metadata_and_tool_calls(
    client: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    decision = {"permissionDecision": "deny", "permissionDecisionReason": "protected anchor"}
    seen = _native_monitor(client, monkeypatch, tmp_path, {
        "version": 1, "capabilities": ["native-tool-policy-v1"], "result": decision})
    monkeypatch.setenv("CROSS_REPO_GUARD_MODE", "warn")
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "session-1")
    # A live multi-call frame goes straight to the resident, not the local policy,
    # even when it also carries a read-only single-call shape at the top level
    # that hook_pre_relevance alone would skip.
    tool_calls = [{"name": "powershell", "args": {"command": "Get-ChildItem"}, "id": "c1"},
                  {"name": "apply_patch", "args": "*** Begin Patch", "id": "c2"}]
    _native_main(client, monkeypatch, "preToolUse", {
        "toolCalls": tool_calls, "toolName": "powershell", "toolArgs": {"command": "Get-ChildItem"},
        "workingDirectory": "C:\\w"})
    assert json.loads(capsys.readouterr().out) == decision
    [request] = seen
    assert (request["kind"], request["hook_generation"], request["token"]) == ("preToolUse", "gen-7", "t")
    sent = request["payload"]
    assert (sent["toolCalls"], sent["sessionId"], sent["cwd"]) == (tool_calls, "session-1", "C:\\w")
    metadata = sent["_agentWorktrees"]
    assert metadata["nativePolicy"] == 1 and isinstance(metadata["callerElevated"], bool)
    assert metadata["environment"] == {**dict.fromkeys(NATIVE_ENV_KEYS), "CROSS_REPO_GUARD_MODE": "warn"}


@pytest.mark.parametrize(("reply", "boundary"), [
    ("refused", NATIVE_BOUNDARY),
    ("silent", NATIVE_BOUNDARY),
    ({"version": 1, "fallback": True, "reason": "state-lock-busy"}, NATIVE_BOUNDARY + " (state-lock-busy)"),
    ({"version": 1, "capabilities": ["native-tool-policy-v1"], "result": {"permissionDecision": "maybe"}},
     NATIVE_BOUNDARY),
])
def test_native_pre_unavailable_reports_boundary_without_local_fallback(
    client: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str], reply: dict | str, boundary: str,
) -> None:
    _native_monitor(client, monkeypatch, tmp_path, reply)
    started = time.monotonic()
    _native_main(client, monkeypatch, "preToolUse", {"toolName": "edit", "toolArgs": {"path": "a.txt"}})
    assert time.monotonic() - started < 5
    out = capsys.readouterr()
    assert json.loads(out.out) == client._pre_unavailable(boundary)
    assert out.err == f"agent-worktrees preToolUse: {boundary} unavailable\n"


def test_native_post_drops_tool_output_before_the_request_limit(
    client: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen = _native_monitor(client, monkeypatch, tmp_path, {
        "version": 1, "capabilities": ["native-tool-policy-v1"], "result": {"additionalContext": "nudge"}})
    output = "x" * (3 * 1024 * 1024)
    _native_main(client, monkeypatch, "postToolUse",
                 {"toolName": "powershell", "toolResult": {"textResultForLlm": output}, "tool_result": output})
    assert json.loads(capsys.readouterr().out) == {"additionalContext": "nudge"}
    [request] = seen
    sent = request["payload"]
    assert "toolResult" not in sent and "tool_result" not in sent and sent["toolName"] == "powershell"
    assert sent["_agentWorktrees"]["nativePolicy"] == 1 and "callerElevated" not in sent["_agentWorktrees"]
    assert request["hook_generation"] == "gen-7"


def test_native_post_caps_utf8_bytes_not_ascii_escapes(
    client: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen = _native_monitor(client, monkeypatch, tmp_path, {
        "version": 1, "capabilities": ["native-tool-policy-v1"], "result": {}})
    # About 36 KiB as UTF-8 but over 64 KiB once escaped as \uXXXX.
    text = "\u3042" * 12000
    _native_main(client, monkeypatch, "postToolUse", {"toolName": "edit", "toolArgs": {"text": text}})
    assert capsys.readouterr().err == ""
    [request] = seen
    assert request["payload"]["toolArgs"] == {"text": text}
