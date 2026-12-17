from __future__ import annotations

import importlib.util
import ast
import builtins
import io
import os
import shutil
import subprocess
import json
import sys
from pathlib import Path
from contextlib import contextmanager, nullcontext
from collections.abc import Iterator
from unittest.mock import patch

import pytest
from typing import TypeVar, Any, Callable, NoReturn, cast
from types import ModuleType


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"



_T = TypeVar("_T")
_U = TypeVar("_U")

def _append_result(values: list[_T], value: _T, result: _U) -> _U:
    values.append(value)
    return result

def _pretool_recovery_fixture(tmp_path: Path, fault: str) -> tuple[Path, Path, Path, dict[str, str]]:
    home = tmp_path / "home"
    cwd = home / "consumer"
    scripts = home / ".agent-worktrees" / "scripts"
    scripts.mkdir(parents=True)
    (cwd / ".git").mkdir(parents=True)
    for folder in ("objects", "refs"):
        (cwd / ".git" / folder).mkdir()
    (cwd / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (scripts.parent / "projects.yaml").write_text(
        "projects:\n  fixture: {}\n", encoding="utf-8",
    )
    (scripts.parent / "repos.yaml").write_text(
        json.dumps({"repos": {"fixture": {platform: str(cwd) for platform in ("windows", "wsl", "linux")}}}),
        encoding="utf-8",
    )
    (cwd / ".agent-worktrees").mkdir()
    (cwd / ".agent-worktrees" / "config.yaml").write_text("stateless: true\n", encoding="utf-8")
    for pattern in ("*.py", "*.ps1"):
        for path in SCRIPTS.glob(pattern):
            shutil.copyfile(path, scripts / path.name)
    interpreter = sys.executable.replace("'", "''")
    (scripts / "resolve-runtime.ps1").write_text(
        "param([string]$TraceMode)\n$AwPy = '" + interpreter + "'\n", encoding="utf-8-sig",
    )
    if fault == "missing-entry":
        (scripts / "pre-tool-hook.ps1").unlink()
        (scripts / "hook_client.py").unlink()
    elif fault in ("compat-deny-failure", "compat-partial-failure"):
        output = '{"permissionDecision":"deny","permissionDecisionReason":"confirmed fixture policy"}'
        if fault == "compat-partial-failure":
            output = '{"permissionDecision":'
        (scripts / "hook_client.py").write_text(
            "import sys\nsys.stdout.write(" + repr(output) + ")\nsys.stdout.flush()\nraise SystemExit(3)\n",
            encoding="utf-8",
        )
        (scripts / "pre-tool-hook.ps1").write_text(
            "[Console]::Out.Write('" + output + "'); exit 3\n", encoding="utf-8-sig",
        )
    elif fault == "missing-sibling-protected":
        (scripts / "pr_supersede_guard.py").unlink()
    elif fault == "unsafe-sibling-protected":
        (scripts / "pr_supersede_guard.py").write_bytes(b" " * 131073)
    elif fault == "missing-policy":
        (scripts / "hook_pre_policy.py").unlink()
    elif fault == "broken-policy":
        (scripts / "hook_pre_policy.py").write_text(
            "raise RuntimeError('fixture policy import failed')\n", encoding="utf-8",
        )
    if fault.startswith("failed-component-"):
        (scripts / "statelessness_guard.py").write_text(
            "def decide(*args, **kwargs):\n    raise RuntimeError('fixture component failure')\n",
            encoding="utf-8",
        )
        (scripts.parent / "repos.yaml").write_text(
            json.dumps({"repos": {"fixture": {
                "class": "worktree",
                **{platform: str(cwd) for platform in ("windows", "wsl", "linux")},
            }}}),
            encoding="utf-8",
        )
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), AGENT_HOME=str(home))
    if fault == "failed-component-ask":
        env["ANCHOR_WRITE_GUARD_MODE"] = "ask"
    for name in (
        "COPILOT_EXTENSIONS_CONTEXT", "COPILOT_PLUGIN_ROOT", "AGENT_RT_ROOT",
        "AGENT_WORKTREES_PAYLOAD_ROOT", "AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION",
    ):
        env.pop(name, None)
    env["PRETOOL_KILLSWITCH_STATE_FILE"] = str(home / "absent-stop.json")
    env["COPILOT_PLUGIN_ROOT"] = str(scripts.parent)
    env["COPILOT_AGENT_SESSION_ID"] = "recovery-fixture"
    env["AGENT_WORKTREES_RESIDENT_PRE_TOOL_PYTHON"] = sys.executable
    return home, cwd, scripts, env


def _assert_pretool_recovery_outcome(result: dict[str, Any]) -> None:
    assert "permissionDecision" not in result, result
    context = result.get("additionalContext")
    assert isinstance(context, str) and context, result
    for field in ("agent-worktrees", "effect:", "next:", "retry:"):
        assert field in context.lower(), context


@contextmanager
def _pretool_resident(scripts: Path, home: Path, env: dict[str, str]) -> Iterator[None]:
    from test_resident_pre_tool_native import _selected_resident

    spec = importlib.util.spec_from_file_location("fixture_policy_client", scripts / "hook_client.py")
    assert spec and spec.loader
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)

    def decide(kind: str, event: dict[str, Any], deadline: float) -> Any:
        assert kind == "preToolUse"
        return client.decide(kind, event, home=home, require_policy=True)

    with patch.dict(os.environ, env, clear=True), _selected_resident(home, decide):
        yield


def _run_pretool_manifest(tmp_path: Path, consumer: str, fault: str, protected: bool=False, read: bool=False, raw: bool=False) -> Any:
    import shlex

    from agent_procutil import no_window_kwargs
    from test_session_start_hook_fail_open import _bash, _hooks, _powershell

    home, cwd, scripts, env = _pretool_recovery_fixture(tmp_path, fault)
    target = cwd / "efforts" / "active" / "fixture.md"
    event = {
        "toolName": "create" if protected else "view" if read else "powershell",
        "cwd": str(cwd),
        "toolArgs": {"path": str(target)} if protected or read else {
            "command": "agent-worktrees doctor --json",
        },
    }
    payload_text = "[]" if fault == "malformed-event" else json.dumps(event)
    binaries = home / "bin"
    binaries.mkdir()
    if consumer == "powershell":
        if protected and os.name != "nt":
            pytest.skip("native resident caller elevation requires Windows")
        shell = _powershell()
        argv = [shell, "-NoLogo", "-NoProfile", "-Command", cast(str, _hooks("preToolUse")[0][consumer])]
        if fault == "missing-runtime":
            (scripts / "resolve-runtime.ps1").write_text(
                "param([string]$TraceMode)\n$AwPy = $null\n", encoding="utf-8-sig",
            )
            env["PATH"] = str(binaries)
    else:
        shell = _bash()
        if fault == "missing-runtime":
            assert (scripts / "hook_client.py").is_file()
            env["PATH"] = str(binaries)
        else:
            shim = binaries / "python3"
            shim.write_text(
                "#!/bin/sh\nexec " + shlex.quote(Path(sys.executable).as_posix()) + ' "$@"\n',
                encoding="utf-8", newline="\n",
            )
            shim.chmod(0o755)
            env["PATH"] = str(binaries) + os.pathsep + env.get("PATH", "")
        argv = [shell, "-c", cast(str, _hooks("preToolUse")[0][consumer])]
    with _pretool_resident(scripts, home, env) if protected and consumer == "powershell" else nullcontext():
        completed = subprocess.run(
            argv, input=payload_text, capture_output=True, text=True, encoding="utf-8",
            cwd=cwd, env=env, timeout=35, **no_window_kwargs(),
        )
    assert completed.returncode == 0, (completed.stdout, completed.stderr)
    assert not target.exists()
    if raw:
        return completed
    return json.loads(completed.stdout or "{}")


@pytest.mark.parametrize("consumer", ["powershell", "bash"])
@pytest.mark.parametrize("fault", [
    "missing-entry", "missing-policy", "broken-policy", "missing-runtime", "malformed-event",
])
def test_pretool_manifest_unavailable_keeps_repair_usable(tmp_path: Path, consumer: str, fault: str) -> None:
    result = _run_pretool_manifest(tmp_path, consumer, fault)
    if fault != "malformed-event" or result:
        _assert_pretool_recovery_outcome(result)


@pytest.mark.parametrize("consumer", ["powershell", "bash"])
def test_pretool_manifest_unavailable_keeps_read_usable(tmp_path: Path, consumer: str) -> None:
    result = _run_pretool_manifest(tmp_path, consumer, "missing-runtime", read=True)
    if result:
        _assert_pretool_recovery_outcome(result)


@pytest.mark.parametrize("consumer", ["powershell", "bash"])
def test_pretool_manifest_confirmed_violation_still_denied(tmp_path: Path, consumer: str) -> None:
    result = _run_pretool_manifest(tmp_path, consumer, "none", protected=True)
    assert result.get("permissionDecision") == "deny", result
    assert "personal" in result.get("permissionDecisionReason", "").lower(), result


@pytest.mark.parametrize("consumer", ["powershell", "bash"])
@pytest.mark.parametrize("decision", ["deny", "ask"])
def test_pretool_manifest_component_failure_retains_protected_decision(tmp_path: Path, consumer: str, decision: str) -> None:
    result = _run_pretool_manifest(tmp_path, consumer, "failed-component-" + decision, protected=True)
    assert result.get("permissionDecision") == decision, result
    assert "anchor" in result.get("permissionDecisionReason", "").lower(), result
    assert "statelessness_guard.py evaluation failed" in result.get("additionalContext", ""), result


@pytest.mark.parametrize("consumer", ["powershell", "bash"])
def test_pretool_missing_sibling_retains_confirmed_violation(tmp_path: Path, consumer: str) -> None:
    result = _run_pretool_manifest(tmp_path, consumer, "missing-sibling-protected", protected=True)
    assert result.get("permissionDecision") == "deny", result
    assert "personal" in result.get("permissionDecisionReason", "").lower(), result


@pytest.mark.parametrize("consumer", ["powershell", "bash"])
def test_pretool_compat_failed_entry_preserves_streamed_deny(tmp_path: Path, consumer: str) -> None:
    completed = _run_pretool_manifest(tmp_path, consumer, "compat-deny-failure", raw=True)
    assert json.loads(completed.stdout) == {
        "permissionDecision": "deny", "permissionDecisionReason": "confirmed fixture policy",
    }
    assert "output completeness is unknown" in completed.stderr


@pytest.mark.parametrize("consumer", ["powershell", "bash"])
def test_pretool_compat_partial_failure_does_not_append_replacement_json(tmp_path: Path, consumer: str) -> None:
    completed = _run_pretool_manifest(tmp_path, consumer, "compat-partial-failure", raw=True)
    assert completed.stdout == '{"permissionDecision":'
    assert "output completeness is unknown" in completed.stderr


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    spec = importlib.util.spec_from_file_location("relevance_client", SCRIPTS / "hook_client.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def payload(tool: str, command: str | dict[str, str] | None=None) -> dict[str, Any]:
    return {"toolName": tool, "cwd": str(SCRIPTS), "toolArgs": {"command": command}}


@pytest.mark.parametrize("event", [
    payload("view"), payload("rg"), payload("glob"),
    payload("powershell", "Get-Date"),
    payload("powershell", "Get-Item README.md"),
    payload("powershell", "Get-Content README.md"),
    payload("bash", "pwd"), payload("bash", "cat README.md"),
])
def test_irrelevant_pre_tool_never_reaches_ipc_or_policy(client: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, event: dict[str, Any]) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> NoReturn:
        pytest.fail("irrelevant tool reached IPC, discovery, registry, or subprocess")

    monkeypatch.setattr(client, "_request", forbidden)
    monkeypatch.setattr(client.subprocess, "run", forbidden)
    for name in ("statelessness_guard.py", "cross_repo_guard.py", "anchor_write_guard.py", "pr_supersede_guard.py"):
        guard = client._load_sibling(name)
        assert guard is not None
        monkeypatch.setattr(guard, "decide", forbidden)
        for attr in ("find_repo_root", "load_guarded_roots", "load_worktree_anchors", "resolve_registry_root"):
            if hasattr(guard, attr):
                monkeypatch.setattr(guard, attr, forbidden)
    assert client.decide("preToolUse", event, home=tmp_path) == {}


@pytest.mark.parametrize("event", [payload("powershell", "Get-Date"), payload("bash", "pwd")])
def test_safe_reads_are_irrelevant_when_no_closure_is_found(client: ModuleType, event: dict[str, Any]) -> None:
    relevance = client._load_sibling("hook_pre_relevance.py")
    assert relevance.is_irrelevant(event, False, client._load_sibling)


@pytest.mark.parametrize("batch", [False, True])
def test_read_only_pre_tool_does_not_load_shell_mutation_parser(
    client: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, batch: bool,
) -> None:
    original = builtins.__import__

    def load(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "anchor_shell_parser":
            pytest.fail("an ordinary read loaded the shell mutation parser")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", load)
    monkeypatch.setattr(client, "_request", lambda *args: pytest.fail("ordinary read reached IPC"))
    monkeypatch.setattr(client, "_fallback_pre", lambda *args: pytest.fail("ordinary read reached policy"))
    event = {"toolCalls": [
        {"name": "powershell", "args": {"command": "Get-Location"}},
        {"name": "view", "args": {"path": "README.md"}},
    ]} if batch else payload("powershell", "Get-Location")
    assert client.decide("preToolUse", event, home=tmp_path) == {}


@pytest.mark.parametrize("calls", [
    [],
    "invalid",
    [None],
    [{"name": "view", "unexpected": True}],
    [{"name": "powershell", "args": {"command": "Get-Location; Set-Content file value"}}],
    [{"name": "view"}, {"name": "edit", "args": {"path": "README.md"}}],
    [{"name": "view"}, {"name": "unknown"}],
    [{"name": "view"}] * 129,
])
def test_uncertain_batches_preserve_original_fallback(
    client: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, calls: Any,
) -> None:
    event = {"toolCalls": calls}
    decision = {"permissionDecision": "deny", "permissionDecisionReason": "original policy"}
    seen: list[tuple[Any, ...]] = []
    monkeypatch.setattr(client, "_fallback_pre", lambda *args: _append_result(seen, args, decision))
    monkeypatch.setattr(client, "_request", lambda *args: pytest.fail("batch reached older resident"))
    assert client.decide("preToolUse", event, home=tmp_path) is decision
    assert seen == [(event, tmp_path)]


@pytest.mark.parametrize("boundary", ["context", "strict", "missing-forms", "missing-helper"])
def test_read_batches_preserve_required_policy_boundaries(
    client: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, boundary: str,
) -> None:
    event = {"toolCalls": [{"name": "powershell", "args": {"command": "Get-Location"}}]}
    if boundary == "context":
        monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(tmp_path / "context.json"))
    if boundary.startswith("missing-"):
        loader = client._load_sibling
        missing = "tool_call_forms.py" if boundary == "missing-forms" else "hook_pre_relevance.py"
        monkeypatch.setattr(client, "_load_sibling", lambda name: None if name == missing else loader(name))
    decision = {"permissionDecision": "deny"}
    seen: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(client, "_fallback_pre", lambda *args, **kwargs: _append_result(seen, (args, kwargs), decision))
    assert client.decide("preToolUse", event, home=tmp_path, require_policy=boundary == "strict") is decision
    assert seen == [((event, tmp_path), {"require_policy": True} if boundary == "strict" else {})]


@pytest.mark.parametrize("command", ["echo ready", "git status --short", "Get-Date; Set-Content file value"])
def test_non_read_grammar_preserves_policy_without_loading_other_guards(
    client: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str,
) -> None:
    loader = client._load_sibling

    def load(name: str) -> Any:
        if name in {"statelessness_guard.py", "cross_repo_guard.py", "anchor_write_guard.py"}:
            pytest.fail("non-read grammar loaded irrelevant local policy")
        return loader(name)

    decision = {"permissionDecision": "deny", "permissionDecisionReason": "resident policy"}
    monkeypatch.setattr(client, "_load_sibling", load)
    monkeypatch.setattr(client, "_request", lambda *args: decision)
    assert client.decide("preToolUse", payload("powershell", command), home=tmp_path) is decision


@pytest.mark.parametrize("failure", [None, ValueError, TypeError])
def test_relevance_parses_with_the_actual_shell(client: ModuleType, monkeypatch: pytest.MonkeyPatch, failure: type[Exception] | None) -> None:
    relevance = client._load_sibling("hook_pre_relevance.py")
    guard = client._load_sibling("pr_supersede_guard.py")
    shells: list[str] = []

    def close_attempts(command: str, tool: str) -> tuple[list[Any], bool]:
        shells.append(tool)
        if failure is not None:
            raise failure("parser unavailable")
        return [], False

    monkeypatch.setattr(guard, "_find_close_attempts", close_attempts)
    load = lambda name: guard if name == "pr_supersede_guard.py" else client._load_sibling(name)
    assert relevance.is_irrelevant(payload("powershell", "Get-Date"), False, load) is (failure is None)
    assert shells == ["powershell"]


def test_fallback_merge_keeps_reason_when_upgrade_omits_one(client: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "_RUNTIME", object())
    merged = client._merge_pre_decisions(
        {"permissionDecision": "ask", "permissionDecisionReason": "kept"}, {"permissionDecision": "deny"},
    )
    assert merged == {"permissionDecision": "deny", "permissionDecisionReason": "kept"}


@pytest.mark.parametrize("event", [
    payload("edit"), payload("create"),
    payload("powershell", "Set-Content file.txt value"),
    payload("powershell", "git checkout main"),
    payload("powershell", "git reset --hard"),
    payload("powershell", "git clean -fd"),
    payload("powershell", "git worktree add other"),
    payload("powershell", "git log --oneline"),
    payload("powershell", "git -c alias.sweep=clean sweep"),
    payload("powershell", "gh pr close 42 --repo example/project"),
    payload("powershell", "gh api repos/example/project/pulls/42 -f state=closed"),
    payload("powershell", "Get-Date; Set-Content file.txt value"),
    payload("powershell", "Get-Item (git reset --hard)"),
    payload("powershell", 'Get-Item "quoted path"'),
    payload("bash", "cat README.md > copy.txt"),
    payload("bash", "cat $(git clean -fd)"),
    payload("bash", "python -c 'print(1)'"),
    payload("powershell", None), payload("powershell", {"bad": "command"}),
    payload("unknown"), {},
])
def test_uncertain_or_interesting_pre_tool_preserves_resident_decision(client: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, event: dict[str, Any]) -> None:
    seen = []
    decision = {"permissionDecision": "deny", "permissionDecisionReason": "existing policy"}
    def resident(*args: Any) -> dict[str, str]:
        seen.append(args)
        return decision
    monkeypatch.setattr(client, "_request", resident)
    assert client.decide("preToolUse", event, home=tmp_path) is decision
    assert len(seen) == 1


@pytest.mark.parametrize("event", [
    payload("apply_patch"), payload("multi_edit"),
    {**payload("powershell", "Get-Location"), "toolCalls": []},
])
def test_native_write_forms_preserve_original_local_fallback(client: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, event: dict[str, Any]) -> None:
    seen = []
    decision = {"permissionDecision": "deny", "permissionDecisionReason": "original local policy"}

    def fallback(value: dict[str, Any], home: Path) -> dict[str, str]:
        seen.append((value, home))
        return decision

    monkeypatch.setattr(client, "_fallback_pre", fallback)
    monkeypatch.setattr(client, "_request", lambda *args: pytest.fail("native write reached an older resident"))
    assert client.decide("preToolUse", event, home=tmp_path) is decision
    assert seen == [(event, tmp_path)]


def test_installation_context_preserves_existing_admission(client: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(tmp_path / "context.json"))
    seen: list[tuple[object, ...]] = []
    monkeypatch.setattr(client, "_request", lambda *args: _append_result(seen, args, {"permissionDecision": "deny"}))
    assert client.decide("preToolUse", payload("view"), home=tmp_path)["permissionDecision"] == "deny"
    assert len(seen) == 1


def test_legacy_argument_aliases_use_real_predicate(client: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(client, "_request", lambda *args: pytest.fail("unexpected IPC"))
    assert client.decide("preToolUse", {
        "tool_name": "powershell", "tool_input": json.dumps({"command": "Get-Date"}),
    }, home=tmp_path) == {}


def test_actual_main_read_tool_skips_resident(client: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(client, "_request", lambda *args: pytest.fail("unexpected IPC"))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload("view"))))
    assert client.main(["preToolUse"]) == 0
    assert capsys.readouterr().out == ""


def test_missing_relevance_helper_retains_policy(client: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    loader = client._load_sibling
    monkeypatch.setattr(client, "_load_sibling", lambda name: None if name == "hook_pre_relevance.py" else loader(name))
    decision = {"permissionDecision": "deny"}
    monkeypatch.setattr(client, "_request", lambda *args: decision)
    assert client.decide("preToolUse", payload("view"), home=tmp_path) is decision


def test_canonical_shell_heads_preserve_ordinary_argument_grammar(client: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    relevance = client._load_sibling("hook_pre_relevance.py")
    seen: list[tuple[object, ...]] = []
    decision = {"permissionDecision": "deny", "permissionDecisionReason": "original policy"}
    monkeypatch.setattr(client, "_request", lambda *args: _append_result(seen, args, decision))
    for head in relevance.SHELL_READ_HEADS:
        for command in (head, head + " README.md"):
            before = len(seen)
            assert client.decide("preToolUse", payload("powershell", command), home=tmp_path) == {}
            assert len(seen) == before
        for suffix in (' "quoted path"', "; Get-Location", " > result.txt", " $(Get-Location)"):
            before = len(seen)
            assert client.decide("preToolUse", payload("powershell", head + suffix), home=tmp_path) is decision
            assert len(seen) == before + 1


@pytest.mark.parametrize("event, bypass", [(payload("view"), True), (payload("powershell", "Get-Date"), True), (payload("edit"), False)])
@pytest.mark.skipif(os.name != "nt" or not os.environ.get("COPILOT_TEST_HOOK_PRE_PYTHON"), reason="explicit contained native interpreter fixture")
def test_cached_native_pre_command_uses_real_relevance(client: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, event: dict[str, Any], bypass: bool) -> None:
    from agent_procutil import no_window_kwargs
    from agent_worktrees import guarded_anchors
    from test_managed_session import fixture_project
    from test_session_start_hook_fail_open import _hooks, _powershell, _run

    shell = _powershell()
    interpreter = Path(os.environ["COPILOT_TEST_HOOK_PRE_PYTHON"])
    assert interpreter.is_file()
    home = tmp_path / "home"
    cwd, _registry = cast(Callable[[Path], tuple[Path, Path]], fixture_project)(home)
    monkeypatch.setenv("AGENT_HOME", str(home))
    monkeypatch.setenv("COPILOT_PROJECT_DIR", str(cwd))
    monkeypatch.setenv("AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION", "command")
    switch = tmp_path / "switch.json"
    switch.write_text('{"active": false}', encoding="utf-8")
    monkeypatch.setenv("PRETOOL_KILLSWITCH_STATE_FILE", str(switch))
    scripts = home / ".agent-worktrees" / "bin"
    scripts.mkdir(parents=True)
    for name in (
        "hook_client.py", "hook_runtime.py", "hook_pre_relevance.py", "hook_pre_policy.py",
        "hook_policy_process.py", "pretool_killswitch.py", "statelessness_guard.py",
        "guarded_anchor_map.py", "cross_repo_guard.py", "anchor_write_guard.py",
        "posix_heredoc_parser.py", "anchor_shell_parser.py", "anchor_registry.py", "pr_supersede_guard.py", "registry_root.py",
        "managed_session.py", "managed_project_identity.py", "execution_platform.py",
        "remote_identity.py", "tool_call_forms.py",
    ):
        shutil.copyfile(SCRIPTS / name, scripts / name)
    (scripts.parent / "status-monitor.lock").write_text(json.dumps({
        "hook_transport": "tcp", "hook_endpoint": "127.0.0.1:1", "hook_token": "fixture",
    }), encoding="utf-8")
    probe = tmp_path / "probe"
    probe.mkdir()
    marker = probe / "forbidden.jsonl"
    observed = probe / "interpreter.json"
    requested = probe / "request.json"
    client_path = scripts / "hook_client.py"
    source = client_path.read_text(encoding="utf-8")
    request = next(
        node for node in ast.parse(source).body
        if isinstance(node, ast.FunctionDef) and node.name == "_request"
    )
    lines = source.splitlines(keepends=True)
    lines.insert(
        request.body[0].lineno - 1,
        "    Path(" + repr(str(requested)) + ").write_text('called', encoding='utf-8')\n",
    )
    client_path.write_text("".join(lines), encoding="utf-8")
    (probe / "sitecustomize.py").write_text(
        "import json, socket, subprocess, sys\nfrom pathlib import Path\n"
        + "Path(" + repr(str(observed)) + ").write_text(json.dumps(list(sys.version_info[:2])))\n"
        + "def forbidden(*args, **kwargs):\n"
        + "    with open(" + repr(str(marker)) + ", 'a') as output: output.write('reached\\n')\n"
        + "    raise OSError('fixture forbids IPC and subprocess')\n"
        + "socket.create_connection = forbidden\nsubprocess.run = forbidden\n", encoding="utf-8",
    )
    monkeypatch.setenv("PATH", str(interpreter.parent) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("PYTHONPATH", str(probe))
    event = dict(event, cwd=str(cwd), sessionId="cached-pre-fixture")
    if event["toolName"] == "edit":
        event["toolArgs"] = {"path": str(cwd / "protected.txt")}
    assert guarded_anchors.refresh([cwd], registry_root=scripts.parent)["published"] == 1
    assert client._load_sibling("managed_session.py").admitted(event, home=home)
    original_run = subprocess.run
    def contained_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return cast(Callable[..., subprocess.CompletedProcess[str]], original_run)(*args, input=json.dumps(event), timeout=30, **no_window_kwargs(), **kwargs)
    monkeypatch.setattr(subprocess, "run", contained_run)
    result = _run(str(_hooks("preToolUse")[0]["powershell"]), shell, home, cwd)
    assert result.returncode == 0, result.stderr
    assert json.loads(observed.read_text()) == [3, 9]
    assert requested.exists() is not bypass, (result.stdout, result.stderr)
    if bypass:
        assert not marker.exists()
        assert result.stdout == ""
    else:
        assert result.stdout, result.stderr
        assert json.loads(result.stdout)["permissionDecision"] == "deny"
