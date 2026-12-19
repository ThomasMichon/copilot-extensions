from __future__ import annotations

import importlib.util
from importlib.machinery import ModuleSpec
from collections.abc import Callable, Iterator
import io
import json
import os
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, TypedDict, cast

import pytest

from machine_transport import detect_platform
from agent_worktrees.record_io import load_record_uncached
from agent_worktrees.status_segment_cache import _StatusSegmentCache
from agent_worktrees.tracking_session_registry import register_session

if TYPE_CHECKING:
    from agent_worktrees.worktrees_runtime import WorktreesRuntime


@pytest.fixture(autouse=True)
def _clear_copilot_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COPILOT_HOME", raising=False)


class PreparedReadEvent(TypedDict):
    env: dict[str, str]
    harness: Path
    payload: dict[str, Any]
    facts: Path
    row: dict[str, Any]
    record_heads: dict[str, dict[str, Any]]
    runtime: WorktreesRuntime
    session: Path
    registry: Path
    home: Path
    tracking_path: Path
    sidecar: Path
    context: Path | None
    selected: Any
    payload_root: Path


class _RecordingCache(_StatusSegmentCache):
    def __init__(self, observed: list[str], *, allow_all: bool = True) -> None:
        super().__init__()
        self.observed = observed
        self.allow_all = allow_all

    def invalidate(self, path: str | None) -> None:
        assert path is not None
        self.observed.append(path)

    def invalidate_all(self) -> None:
        assert self.allow_all, "known paths must retain target scope"
        self.observed.append("all")

PLUGIN = Path(__file__).resolve().parents[1]
SCRIPT = PLUGIN / "scripts" / "post-tool-hook.ps1"


@pytest.fixture
def admitted_protocol_script(tmp_path: Path) -> Path:
    scripts = tmp_path / "protocol-scripts"
    scripts.mkdir()
    for name in ("post-tool-hook.ps1", "hook_client.py", "managed-session.ps1", "hook-facts.ps1"):
        shutil.copyfile(PLUGIN / "scripts" / name, scripts / name)
    with (scripts / "managed-session.ps1").open("a", encoding="utf-8") as output:
        output.write("\nfunction Test-PreparedManagedWorktreesSession { return $false }\n")
    return scripts / "post-tool-hook.ps1"


@pytest.mark.guard
def test_post_hook_uses_same_shell_and_installs_the_client() -> None:
    hooks = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))
    command = hooks["hooks"]["postToolUse"][0]["powershell"]
    assert ". $s; Invoke-PostToolHook -Raw $raw" in command
    assert "ReadToEnd()" in command
    assert "OpenStandardInput()" in command
    assert "$OutputEncoding = $utf8" in command
    assert "post-tool-hook.ps1" in command
    assert "hook_client.py" not in command
    assert "Get-Command" not in command
    for name in ("install.ps1", "install.sh"):
        assert "post-tool-hook.ps1" in (PLUGIN / "scripts" / name).read_text(
            encoding="utf-8"
        )
    assert "post-tool-hook.ps1" in (
        PLUGIN / "src" / "agent_worktrees" / "installer.py"
    ).read_text(encoding="utf-8")


@pytest.mark.guard
def test_local_advisory_fallback_does_not_retry_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = importlib.util.spec_from_file_location(
        "post_tool_python_client", PLUGIN / "scripts" / "hook_client.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_managed_session_admitted", lambda payload: True)
    calls = []

    def fallback(payload: dict[str, Any], home: Path) -> dict[str, str]:
        calls.append(payload)
        return {"additionalContext": "local"}

    monkeypatch.setattr(module, "_fallback_post", fallback)
    monkeypatch.setattr(
        module, "_request",
        lambda *args: pytest.fail("local advisory fallback must not resend"),
    )
    monkeypatch.setattr(module.sys, "stdin", io.StringIO('{"toolName":"view"}'))
    stdout = io.StringIO()
    monkeypatch.setattr(module.sys, "stdout", stdout)
    assert module.main(["postToolUse", "--local-fallback"]) == 0
    assert calls == [{"toolName": "view"}]
    assert json.loads(stdout.getvalue()) == {"additionalContext": "local"}


@pytest.fixture
def post_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "post_tool_fallback_client", PLUGIN / "scripts" / "hook_client.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("AGENT_WORKTREES_NUDGE", "on")
    monkeypatch.setenv("AGENT_WORKTREES_NUDGE_CALLS", "2")
    monkeypatch.setenv("AGENT_WORKTREES_NUDGE_MINUTES", "999")
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    return module


def _post_record(home: Path, name: str) -> tuple[Path, Path]:
    records = home / ".project" / "worktrees"
    records.mkdir(parents=True, exist_ok=True)
    root = home / name
    root.mkdir()
    record = records / f"{name}.yaml"
    record.write_text(
        f"state: active\nworktree_path: '{root}'\nhead_session: ''\n",
        encoding="utf-8",
    )
    return root, record


def test_post_fallback_shares_lookup_but_not_across_callbacks(
    post_client: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    root, record = _post_record(tmp_path, "worktree-a")
    payload = {"cwd": str(root), "toolName": "view"}
    scans = []
    loads = []
    original_glob = Path.glob
    original_spec = importlib.util.spec_from_file_location

    def glob(path: Path, pattern: str) -> Iterator[Path]:
        if path == tmp_path:
            scans.append(pattern)
        return original_glob(path, pattern)

    def spec(name: str, location: str | Path, *args: Any, **kwargs: Any) -> ModuleSpec | None:
        if Path(location).name == "nudge_status.py":
            loads.append(location)
        return original_spec(name, location, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", glob)
    monkeypatch.setattr(importlib.util, "spec_from_file_location", spec)
    first = post_client._fallback_post(payload, tmp_path)
    assert "bind-session" in first["additionalContext"]
    assert scans == [".*"]
    assert len(loads) == 1
    second = post_client._fallback_post(payload, tmp_path)
    assert "2 tool call(s)" in second["additionalContext"]
    assert "bind-session" not in second["additionalContext"]
    record.write_text("state: completed\nhead_session: bound\n", encoding="utf-8")
    assert post_client._fallback_post(payload, tmp_path) == {}
    assert scans == [".*"] * 3
    assert not (tmp_path / ".agent-worktrees" / "nudge-state" / "worktree-a.json").exists()


def test_contextual_post_fallback_never_updates_legacy_tracking(
    post_client: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    legacy, selected = tmp_path / "legacy", tmp_path / "selected"
    legacy_root, legacy_record = _post_record(legacy, "same-name")
    _, selected_record = _post_record(selected, "same-name")
    before = [path.read_bytes() for path in (legacy_record, selected_record)]
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(selected / "installation.json"))
    result = post_client._fallback_post({"cwd": str(legacy_root), "toolName": "view"}, legacy)
    assert "no legacy fallback" in result["_stderr"]
    assert "additionalContext" not in result
    assert [path.read_bytes() for path in (legacy_record, selected_record)] == before
    assert not (legacy / ".agent-worktrees").exists()
    assert not (selected / ".agent-worktrees").exists()


@pytest.mark.parametrize("distinct_cwd", [False, True])
def test_post_fallback_empty_result_is_fresh_and_cwd_scoped(
    post_client: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, distinct_cwd: bool,
) -> None:
    status_root = tmp_path / "worktree-a"
    binding_root = tmp_path / "worktree-b" if distinct_cwd else status_root
    payload = {"cwd": str(status_root), "workingDirectory": str(binding_root)}
    status = post_client._load_sibling("nudge_status.py")
    lookup = status._find_tracking_yaml
    calls = []

    def find(cwd: str, home: Path) -> Any:
        calls.append(cwd)
        return lookup(cwd, home)

    monkeypatch.setattr(status, "_find_tracking_yaml", find)
    assert post_client._fallback_post(payload, tmp_path) == {}
    assert calls == [str(status_root), str(binding_root)]
    _post_record(tmp_path, binding_root.name)
    text = post_client._fallback_post(payload, tmp_path)["additionalContext"]
    assert f"bind-session --worktree-dir={binding_root}" in text
    sidecar = tmp_path / ".agent-worktrees" / "nudge-state" / "worktree-a.json"
    assert sidecar.exists() is not distinct_cwd


def test_post_fallback_preserves_late_notice_and_independent_failure(
    post_client: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    root, _record = _post_record(tmp_path, "worktree-a")
    payload = {"cwd": str(root)}
    status = post_client._load_sibling("nudge_status.py")
    lookup = status._find_tracking_yaml
    calls = []

    def find(cwd: str, home: Path) -> Any:
        calls.append(cwd)
        if len(calls) == 1:
            raise OSError("transient lookup failure")
        return lookup(cwd, home)

    monkeypatch.setattr(status, "_find_tracking_yaml", find)
    assert "bind-session" in post_client._fallback_post(payload, tmp_path)["additionalContext"]
    assert len(calls) == 2


def test_post_fallback_retries_failure_swallowed_by_tracking_resolver(
    post_client: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    root, _record = _post_record(tmp_path, "worktree-a")
    resolve = Path.resolve
    attempts = []

    def transient(path: Path, *args: Any, **kwargs: Any) -> Path:
        if path == root:
            attempts.append(path)
            if len(attempts) == 1:
                raise OSError("transient cwd resolution failure")
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", transient)
    text = post_client._fallback_post({"cwd": str(root)}, tmp_path)["additionalContext"]
    assert f"bind-session --worktree-dir={root}" in text
    assert len(attempts) == 2
    assert not (tmp_path / ".agent-worktrees" / "nudge-state" / "worktree-a.json").exists()


@pytest.mark.parametrize("status_missing", [False, True])
def test_post_fallback_default_cwd_and_missing_status_helper(
    post_client: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status_missing: bool,
) -> None:
    root, _record = _post_record(tmp_path, "worktree-a")
    monkeypatch.chdir(root)
    if status_missing:
        load = post_client._load_sibling
        monkeypatch.setattr(
            post_client, "_load_sibling",
            lambda name: None if name == "nudge_status.py" else load(name),
        )
    text = post_client._fallback_post({}, tmp_path)["additionalContext"]
    assert f"bind-session --worktree-dir={root}" in text
    assert post_client._fallback_post({}, tmp_path).get("additionalContext", "").count(
        "2 tool call(s)"
    ) == (0 if status_missing else 1)


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
def test_real_python_post_fallback_preserves_accounting_and_binding(tmp_path: Path) -> None:
    from agent_procutil import no_window_kwargs

    root, record = _post_record(tmp_path, "worktree-a")
    git_dir = root / ".git"
    for name in ("objects", "refs"):
        (git_dir / name).mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n")
    registry = tmp_path / ".agent-worktrees"
    registry.mkdir()
    (registry / "projects.yaml").write_text(
        "projects:\n  example: {}\n"
    )
    (registry / "repos.yaml").write_text(
        json.dumps({"repos": {"example": {"windows" if os.name == "nt" else "linux": str(root)}}})
    )
    env = os.environ.copy()
    env.update(
        HOME=str(tmp_path), USERPROFILE=str(tmp_path), AGENT_HOME=str(tmp_path),
        AGENT_WORKTREES_NUDGE="on", AGENT_WORKTREES_NUDGE_CALLS="2",
        AGENT_WORKTREES_NUDGE_MINUTES="999",
    )
    env.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    env.pop("AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION", None)
    payload = json.dumps({"sessionId": "post-fixture", "cwd": str(root), "toolName": "view"})

    def invoke() -> str:
        result: subprocess.CompletedProcess[str] = subprocess.run(
            [sys.executable, str(PLUGIN / "scripts" / "hook_client.py"),
             "postToolUse", "--local-fallback"],
            input=payload, text=True, capture_output=True, env=env, timeout=10,
            **no_window_kwargs(),
        )
        assert result.returncode == 0, result.stderr
        assert result.stderr == ""
        return result.stdout

    assert "bind-session" in json.loads(invoke())["additionalContext"]
    second = json.loads(invoke())["additionalContext"]
    assert "2 tool call(s)" in second
    assert "bind-session" not in second
    record.write_text("state: completed\nhead_session: bound\n", encoding="utf-8")
    assert invoke() == ""


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("network")
@pytest.mark.effect("filesystem")
@pytest.mark.skipif(os.name != "nt", reason="Native Windows prepared membership")
@pytest.mark.parametrize("shell", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize("event_case", [
    "mutation", "oversized-mutation",
    "batch-unknown", "batch-malformed", "batch-empty", "batch-too-many", "batch-call-cwd",
])
def test_registered_post_hook_reuses_original_prepared_membership(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str, event_case: str) -> None:
    from agent_procutil import no_window_kwargs
    from agent_worktrees.hook_ipc import HookIpcServer
    from test_managed_session import (
        environment as shared_environment, fixture_project as shared_project, load as shared_load,
    )

    environment = cast(Callable[[Path, Path], dict[str, str]], shared_environment)
    fixture_project = cast(Callable[[Path], tuple[Path, Path]], shared_project)
    load = cast(Callable[[str], ModuleType], shared_load)

    executable = shutil.which(shell)
    if not executable:
        pytest.skip(f"{shell} is unavailable")
    module = load("managed_session")
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    anchor, registry = fixture_project(tmp_path)
    session = tmp_path / ".copilot" / "session-state" / "prepared"
    session.mkdir(parents=True)
    payload: dict[str, Any] = {
        "sessionId": "prepared", "cwd": str(anchor),
        "toolName": "edit" if event_case.endswith("mutation") else "view",
    }
    if event_case.startswith("batch-"):
        calls: list[dict[str, Any] | None] = [{"name": "edit", "args": {"path": "one"}}]
        if event_case == "batch-unknown":
            calls.append({"name": "unknown", "args": {"command": "git status"}})
        elif event_case == "batch-malformed":
            calls.append(None)
        elif event_case == "batch-empty":
            calls = []
        elif event_case == "batch-too-many":
            calls *= 129
        elif event_case == "batch-call-cwd":
            calls.append({"name": "view", "cwd": "other"})
        payload["toolCalls"] = calls
    oversized = event_case.startswith("oversized-")
    if oversized:
        payload["toolResult"] = "x" * 1100000
    assert module.admitted(payload, home=tmp_path)
    scripts = tmp_path / "payload" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copyfile(SCRIPT, scripts / SCRIPT.name)
    shutil.copyfile(PLUGIN / "scripts" / "hook-facts.ps1", scripts / "hook-facts.ps1")
    original = str(PLUGIN / "scripts" / "managed-session.ps1").replace("'", "''")
    interpreter = str(sys.executable).replace("'", "''")
    (scripts / "managed-session.ps1").write_text(
        f". '{original}'\n"
        + (
            f"function Get-ManagedWorktreesPython {{ return '{interpreter}' }}\n"
            if oversized else
            "function Get-ManagedWorktreesPython { throw 'interpreter lookup is forbidden' }\n"
        ),
        encoding="utf-8",
    )
    command = json.loads((PLUGIN / "hooks.json").read_text())["hooks"]["postToolUse"][0]["powershell"]
    harness = tmp_path / "registered-post.ps1"
    harness.write_text(
        "function Get-Command { throw 'a client/CLI child was requested' }\n" + command,
        encoding="utf-8",
    )
    seen = []

    def decide(kind: str, event: dict[str, Any], deadline: float | None) -> dict[str, Any]:
        seen.append((kind, event))
        return {"additionalContext": "prepared resident"}

    server = HookIpcServer(decide)
    server.start()
    try:
        (registry / "status-monitor.lock").write_text(json.dumps(server.rendezvous()), encoding="utf-8")
        env = environment(tmp_path, anchor)
        env["COPILOT_PLUGIN_ROOT"] = str(scripts.parent)
        forwarded = {
            "AGENT_WORKTREES_NUDGE": " OFF ", "AGENT_WORKTREES_AGENDA_NUDGE": " OFF ",
            "AGENT_WORKTREES_NUDGE_CALLS": "7", "AGENT_WORKTREES_NUDGE_MINUTES": "33",
        }
        env.update(forwarded)
        for _ in range(2):
            result = subprocess.run(
                [executable, "-NoProfile", "-NonInteractive", "-File", str(harness)],
                input=json.dumps(payload), text=True, capture_output=True, timeout=10,
                cwd=anchor, env=env, **no_window_kwargs(),
            )
            assert result.returncode == 0, result.stderr
            assert not result.stderr
            if event_case == "mutation":
                assert result.stdout == ""
            else:
                assert json.loads(result.stdout) == {"additionalContext": "prepared resident"}
        policy_switches = dict.fromkeys((
            "AGENT_WORKTREES_STATELESS_GUARD", "CROSS_REPO_GUARD", "CROSS_REPO_GUARD_MODE",
            "ANCHOR_WRITE_GUARD", "ANCHOR_WRITE_GUARD_MODE", "PR_SUPERSEDE_GUARD",
            "PR_SUPERSEDE_GUARD_MODE",
        ))
        expected_payload = {
            **payload, "_agentWorktrees": {
                "nativePolicy": 1, "environment": {**policy_switches, **forwarded},
            },
        }
        expected_payload.pop("toolResult", None)
        expected = [] if event_case == "mutation" else [("postToolUse", expected_payload)] * 2
        assert seen == expected
    finally:
        server.close()


@pytest.fixture
def prepared_read_event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, monkeypatch_config: object, request: pytest.FixtureRequest) -> Iterator[PreparedReadEvent]:
    from agent_worktrees import (
        __main__ as main, config as cfg, config_authority, handoff_diagnostics, sessions, tracking,
    )
    from agent_worktrees.hook_facts_publication import HookFactsPublisher
    from agent_worktrees.worktrees_runtime import WorktreesRuntime
    from test_managed_session import (
        environment as shared_environment, fixture_linked_worktree as shared_linked,
        fixture_project as shared_project, load as shared_load,
    )
    from test_session_worktree_binding import _save_record

    environment = cast(Callable[[Path, Path], dict[str, str]], shared_environment)
    fixture_project = cast(Callable[[Path], tuple[Path, Path]], shared_project)
    fixture_linked_worktree = cast(Callable[[Path, Path], tuple[Path, Path]], shared_linked)
    load = cast(Callable[[str], ModuleType], shared_load)

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    anchor, registry = fixture_project(tmp_path)
    counter_home = registry
    context = None
    selected = None
    payload_root = tmp_path / "payload"
    if getattr(request, "param", None) == "cell":
        from types import SimpleNamespace
        import test_registry_paths as fixtures
        from agent_procutil import no_window_kwargs

        native_run = subprocess.run
        monkeypatch.setattr(fixtures, "subprocess", SimpleNamespace(
            run=lambda *args, **kwargs: native_run(
                *args, **(kwargs | no_window_kwargs() | {"timeout": 10}),
            ),
        ))
        payload_root = fixtures._payload(tmp_path, "payload")
        context, registry = fixtures._stamp(
            tmp_path / "durable", payload_root, marketplace="selected", repository="example/selected",
        )
        for name in ("projects.yaml", "repos.yaml"):
            (registry / name).write_bytes((counter_home / name).read_bytes())
        fixtures._select(monkeypatch, context, payload_root)
        selected = load("registry_root").resolve_registry_context(payload_root=payload_root)
        counter_home = registry
    case = getattr(request.node, "callspec", None)
    case = case.params.get("case") if case else None
    if case == "distinct-home":
        agent_home = tmp_path / "agent-home"
        agent_home.mkdir()
        registry = Path(shutil.move(str(registry), str(agent_home / ".agent-worktrees")))
        monkeypatch.setenv("AGENT_HOME", str(agent_home))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
    checkout_home = tmp_path
    if case == "quoted-bind":
        checkout_home = tmp_path / "space's $workspace; literal"
        checkout_home.mkdir()
    workspace, _ = fixture_linked_worktree(checkout_home, anchor)
    topology = anchor / ".agent-worktrees" / "machines.yaml"
    topology.parent.mkdir(parents=True, exist_ok=True)
    topology.write_text("machines: {}\n", encoding="utf-8")
    previous_config = cfg.load_project_config
    receiving = previous_config("example")
    receiving.repos["example"] = cfg.RepoConfig(
        anchor=str(anchor), worktree_root=str(workspace.parent),
    )

    def receiving_config(name: str, **kwargs: Any) -> cfg.Config:
        return receiving if name == "example" else previous_config(name, **kwargs)

    monkeypatch.setattr(cfg, "load_project_config", receiving_config)
    monkeypatch.setattr(config_authority, "load_project_authority_config", receiving_config)
    project = tmp_path / "resolved-project-state"
    records = project / "worktrees"
    records.mkdir(parents=True)
    cfg.set_active_project("example")
    monkeypatch.setattr(cfg, "tracking_dir", lambda: records)
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: project)
    session_root = tmp_path / ".copilot" / "session-state"
    session = session_root / "prepared"
    session.mkdir(parents=True)
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: session_root)
    _save_record(records, "worktree", str(workspace))
    path = records / "worktree.yaml"
    record = load_record_uncached(path)
    record.repo = "example"
    record.platform = detect_platform()
    record.creation_nonce = "read-incarnation"
    record.status_note_at = "2026-11-05T20:00:00.123+05:30"
    tracking.save_record(record, path)
    register_session("worktree", "prepared")
    record = load_record_uncached(path)
    binding = handoff_diagnostics.stamp_session_state_worktree_binding(
        "prepared", "worktree", worktree_dir="not-a-locator", worktree_record=record,
    )
    assert binding is not None
    locator = binding["hookFacts"]
    assert isinstance(locator, dict)
    assert locator["projectRoot"] == str(project)
    assert locator["workspace"] == str(workspace)
    row = main._worktree_to_dict(record, current_only=True)
    assert "record_head_session" not in row
    record_heads = {
        record.worktree_id: {
            "creation_nonce": record.creation_nonce, "workspace": record.worktree_path,
            "head_session": record.resolved_head_session,
        },
    }
    assert record_heads[record.worktree_id]["head_session"] == "prepared"
    row.update(
        live_session_ids=["prepared"],
        fact_provenance={"record": {"quality": "current", "observed_at": 1}},
    )
    publisher = HookFactsPublisher(registry, "a" * 32, project_root=lambda name: project, context=selected)
    runtime = WorktreesRuntime(tmp_path / "current.sqlite3", hook_facts=publisher)
    runtime.activate()
    runtime.publish("example", [row], observed_at=1, record_heads=record_heads)
    fact_path = project / "worktrees" / "worktree" / "hook-facts" / f"{publisher.generation}.json"
    discovery = {
        "hook_facts_version": 2, "hook_facts_generation": publisher.generation,
        **{key: publisher.producer[key] for key in (
            "runtime_generation", "marketplaceId", "installReceipt", "pluginRoot",
        )},
    }
    (registry / "status-monitor.lock").write_text(json.dumps(discovery), encoding="utf-8")
    payload = {"sessionId": "prepared", "cwd": str(workspace), "toolName": "view"}
    if case == "distinct-home":
        assert load("managed_session").admitted(payload)
    else:
        assert load("managed_session").admitted(payload, home=tmp_path)
    scripts = payload_root / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    for name in ("post-tool-hook.ps1", "hook-facts.ps1"):
        shutil.copyfile(PLUGIN / "scripts" / name, scripts / name)
    with (scripts / "post-tool-hook.ps1").open("a", encoding="utf-8") as stream:
        stream.write("\nfunction Invoke-ResidentPostTool { throw 'synchronous resident call' }\n")
    original = str(PLUGIN / "scripts" / "managed-session.ps1").replace("'", "''")
    (scripts / "managed-session.ps1").write_text(
        f". '{original}'\n"
        "function Get-ManagedWorktreesPython {\n"
        " $script:unexpectedPython++; throw 'interpreter lookup is forbidden'\n"
        "}\n",
        encoding="utf-8",
    )
    command = json.loads((PLUGIN / "hooks.json").read_text())["hooks"]["postToolUse"][0]["powershell"]
    measured_command = command.removesuffix("exit 0") + (
        "if ($script:unexpectedPython -ne [int]$env:EXPECTED_PYTHON_LOOKUPS -or $script:unexpectedClient) {\n"
        " throw 'unexpected interpreter/client lookup'\n"
        "}\n"
        "$entrySeconds=$entryClock.Elapsed.TotalSeconds\n"
        f"$counterPath='{str(counter_home / 'nudge-state' / 'worktree.lock').replace(chr(39), chr(39)*2)}'\n"
        "if (-not $env:COUNTER_TEST_ROLE -and [IO.File]::Exists($counterPath)) {\n"
        " $probe=[IO.File]::Open($counterPath,[IO.FileMode]::Open,"
        "[IO.FileAccess]::ReadWrite,[IO.FileShare]::ReadWrite)\n"
        " try { $probe.Lock(0,1) } finally { $probe.Dispose() }\n"
        "}\n"
        "[Console]::Error.WriteLine('entry_seconds=' + "
        "$entrySeconds.ToString([Globalization.CultureInfo]::InvariantCulture)); exit 0"
    )
    harness = tmp_path / "registered-read.ps1"
    harness.write_text(
        "$ErrorActionPreference='Stop'\n"
        "$script:unexpectedPython=0; $script:unexpectedClient=$false\n"
        "function Get-Command { $script:unexpectedClient=$true; throw 'a client/CLI child was requested' }\n"
        "$entryClock=[Diagnostics.Stopwatch]::StartNew()\n"
        "try {\n" + measured_command + "\n} catch {\n"
        "  [Console]::Error.WriteLine($_.Exception.ToString() + \"`n\" + $_.ScriptStackTrace)\n"
        "  exit 91\n}\n",
        encoding="utf-8",
    )
    env = environment(tmp_path, workspace)
    env.update(
        COPILOT_PLUGIN_ROOT=str(scripts.parent),
        AGENT_HOME=str(registry.parent),
        AGENT_WORKTREES_NUDGE_CALLS="2", AGENT_WORKTREES_NUDGE_MINUTES="999",
        EXPECTED_PYTHON_LOOKUPS="0",
    )
    if context is not None:
        env.update(
            COPILOT_EXTENSIONS_CONTEXT=str(context), AGENT_WORKTREES_PAYLOAD_ROOT=str(payload_root),
        )
    env.pop("AGENT_WORKTREES_NUDGE", None)
    try:
        fixture: PreparedReadEvent = dict(
            env=env, harness=harness, payload=payload, facts=fact_path,
            row=row, record_heads=record_heads, runtime=runtime, session=session, registry=registry,
            home=tmp_path, tracking_path=path,
            sidecar=counter_home / "nudge-state" / "worktree.json",
            context=context, selected=selected, payload_root=payload_root,
        )
        yield fixture
    finally:
        runtime.shutdown()


def _instrument_prepared_sender(source: str, *, routing_clock: bool=False) -> str:
    start = source.index("function Send-PostToolReadDemand")
    end = source.index("function Get-PostToolRuntimeRoot", start)
    sender = source[start:end]
    if routing_clock:
        # Isolate routing from host latency; cold-process controls retain the real clock.
        clock = "$clock = [Diagnostics.Stopwatch]::StartNew()"
        assert sender.count(clock) == 1
        sender = sender.replace(clock, "$clock = [pscustomobject]@{ ElapsedMilliseconds = 0 }")
    allocation = "$client = [Net.Sockets.TcpClient]::new([Net.Sockets.AddressFamily]::InterNetwork)"
    connect = "$connect = $client.ConnectAsync([Net.IPAddress]::Loopback, $port)"
    connect_wait = "if ($remaining -le 0 -or -not $connect.Wait($remaining)) { return }"
    write = "$write = $client.GetStream().WriteAsync($bytes, 0, $bytes.Length)"
    for original, replacement in (
        ("$client = $null", "$script:senderDiagnostic = @{ phase = 'entered' }; $client = $null"),
        (
            allocation,
            "$script:senderDiagnostic.phase = 'allocating'\n" + allocation + "\n"
            "$script:senderDiagnostic.phase = 'allocated'\n"
            "$script:senderDiagnostic.allocation_ms = $clock.ElapsedMilliseconds",
        ),
        (
            connect,
            "$script:senderDiagnostic.phase = 'connecting'\n" + connect,
        ),
        (
            connect_wait,
            connect_wait + "\n"
            "$script:senderDiagnostic.phase = 'connected'\n"
            "$script:senderDiagnostic.connected_ms = $clock.ElapsedMilliseconds",
        ),
        (
            write,
            "$script:senderDiagnostic.phase = 'writing'\n" + write,
        ),
        (
            "$null = $write.Wait($remaining)",
            "$script:senderDiagnostic.write_complete = "
            "$write.Wait($remaining)\n"
            "$script:senderDiagnostic.phase = 'write-returned'",
        ),
        (
            "} catch {} finally {",
            "} catch {\n"
            " $script:senderDiagnostic.error_type = $_.Exception.GetType().FullName\n"
            " $script:senderDiagnostic.error_hresult = $_.Exception.HResult\n"
            "} finally {\n"
            " if ($null -ne $clock) { $script:senderDiagnostic.elapsed_ms = $clock.ElapsedMilliseconds }",
        ),
    ):
        assert sender.count(original) == 1, original
        sender = sender.replace(original, replacement)
    return source[:start] + sender + source[end:]


def _trace_prepared_sender(fixture: PreparedReadEvent) -> None:
    path = fixture["payload_root"] / "scripts" / "hook-facts.ps1"
    path.write_text(
        _instrument_prepared_sender(path.read_text(encoding="utf-8"), routing_clock=True),
        encoding="utf-8",
    )
    harness = fixture["harness"]
    source = harness.read_text(encoding="utf-8")
    terminal = "InvariantCulture)); exit 0"
    assert source.count(terminal) == 1
    harness.write_text(source.replace(terminal, (
        "InvariantCulture));\n"
        "[Console]::Error.WriteLine('sender_diagnostics=' + "
        "(ConvertTo-Json -Compress -InputObject $script:senderDiagnostic)); exit 0"
    )), encoding="utf-8")


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.effect("network")
@pytest.mark.parametrize("shell", ["pwsh", "powershell.exe"])
def test_registered_prepared_cell_post_tool_routing_clock_preserves_real_owner_delivery(
    tmp_path: Path, shell: str,
) -> None:
    from agent_procutil import no_window_kwargs
    from agent_worktrees.hook_ipc import HookIpcServer

    executable = shutil.which(shell)
    if not executable:
        pytest.skip(f"{shell} is unavailable")
    notices = []
    received = threading.Event()

    class Server(HookIpcServer):
        def _on_read_demand(self, request: dict[str, Any]) -> None:
            super()._on_read_demand(request)
            notices.append(request)
            received.set()

    server = Server(
        lambda *args: pytest.fail("read demand must not request synchronous policy"),
        read_demand_admitted=lambda: True,
    )
    server.start()
    try:
        discovery = server.rendezvous()
        source = _instrument_prepared_sender(
            (PLUGIN / "scripts" / "hook-facts.ps1").read_text(encoding="utf-8"),
            routing_clock=True,
        )
        managed = str(PLUGIN / "scripts" / "managed-session.ps1").replace("'", "''")
        script = tmp_path / "routing-clock.ps1"
        script.write_text(
            f". '{managed}'\n" + source + "\nSend-PostToolReadDemand -Discovery @{\n"
            "hook_capabilities = @('read-hook-demand-v1'); hook_transport = 'tcp'\n"
            + "\n".join(
                f"{key} = '{discovery[key]}'"
                for key in ("hook_generation", "hook_endpoint", "hook_token")
            )
            + "\n}\nConvertTo-Json -Compress -InputObject $script:senderDiagnostic\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [executable, "-NoProfile", "-NonInteractive", "-File", str(script)],
            text=True, capture_output=True, timeout=10, **no_window_kwargs(),
        )
        assert result.returncode == 0, result.stderr
        assert received.wait(2), result.stdout
        assert len(notices) == 1 and notices[0]["kind"] == "readHookDemand"
        assert server.has_recent_hook_demand()
        assert json.loads(result.stdout)["write_complete"] is True
    finally:
        server.close()


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.effect("network")
@pytest.mark.skipif(os.name != "nt", reason="Native Windows prepared installation-cell consumer")
@pytest.mark.parametrize("prepared_read_event", ["cell"], indirect=True)
@pytest.mark.parametrize("shell", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize("case", [
    "read", "native", "batch", "shell", "shell-read", "mixed-targets", "mixed-write", "native-io",
    "no-reply", "missing-discovery",
    "old-provider", "wrong-generation", "closed", "foreign-marketplace",
    "foreign-receipt", "foreign-root", "legacy-discovery", "missing-row",
    "changed-receipt", "changed-payload", "unadmitted", "old-membership",
    "live-nudge-off",
])
def test_registered_prepared_cell_post_tool_uses_selected_original_owners(
    prepared_read_event: PreparedReadEvent, monkeypatch: pytest.MonkeyPatch, shell: str, case: str,
) -> None:

    from agent_procutil import no_window_kwargs
    from agent_worktrees import __main__ as main
    from agent_worktrees.hook_ipc import HookIpcServer

    executable = shutil.which(shell)
    if not executable:
        if os.environ.get("AGENT_WORKTREES_REQUIRE_NATIVE_MEMBERSHIP") == "1":
            pytest.fail(f"Required native membership shell {shell} is unavailable")
        pytest.skip(f"{shell} is unavailable")
    fixture = prepared_read_event
    if case == "native-io":
        harness = fixture["harness"].read_text(encoding="utf-8")
        assertion = "if ($script:unexpectedPython -ne"
        assert assertion in harness
        harness = harness.replace(
            assertion,
            "if ($script:unexpectedManagement -or (Get-Module Microsoft.PowerShell.Management)) {\n"
            " throw 'prepared entry loaded or invoked Management cmdlets'\n"
            "}\n" + assertion,
        )
        fixture["harness"].write_text(
            "$script:unexpectedManagement=0\n"
            "function Join-Path { $script:unexpectedManagement++; throw 'unexpected Join-Path' }\n"
            "function Split-Path { $script:unexpectedManagement++; throw 'unexpected Split-Path' }\n"
            "function Get-Item { $script:unexpectedManagement++; throw 'unexpected Get-Item' }\n"
            + harness,
            encoding="utf-8",
        )
    _trace_prepared_sender(fixture)
    invalidated: list[str] = []
    notices, synchronous, connections = [], [], []
    received, release = threading.Event(), threading.Event()
    policy = main._ResidentHookPolicy(cast(Callable[[], ModuleType], main._load_hook_client_module)())
    target = str(fixture["home"] / "changed")
    cache = _RecordingCache(invalidated)

    class Server(HookIpcServer):
        def _on_request_accepted(self) -> None:
            super()._on_request_accepted()
            connections.append(time.monotonic())

        def _on_read_demand(self, request: dict[str, Any]) -> None:
            super()._on_read_demand(request)
            notices.append(request)
            received.set()

        def _on_native_mutation(self, request: dict[str, Any]) -> None:
            super()._on_native_mutation(request)
            notices.append(request)
            received.set()

    class NoReply(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            self.request.settimeout(2)
            raw = b""
            while not raw.endswith(b"\n") and len(raw) < 65536:
                chunk = self.request.recv(65536 - len(raw))
                if not chunk:
                    break
                raw += chunk
            notices.append(json.loads(raw))
            received.set()
            assert release.wait(10)

    def synchronous_request(*args: Any) -> dict[str, Any]:
        synchronous.append(args)
        return {}

    server = Server(
        synchronous_request,
        read_demand_admitted=lambda: True,
        native_mutation_decide=lambda kind, payload, deadline: main._resident_hook_decision(
            kind, payload, deadline=deadline, policy=policy, segment_cache=cache,
        ),
    )
    server.start()
    stalled = None
    stalled_thread = None
    try:
        path = fixture["registry"] / "status-monitor.lock"
        discovery = {**json.loads(path.read_text()), **server.rendezvous()}
        if case == "old-provider":
            discovery.pop("hook_capabilities")
        elif case == "wrong-generation":
            discovery["hook_generation"] = "b" * 32
        elif case == "closed":
            server.close_admission()
        elif case.startswith("foreign-"):
            field = {
                "foreign-marketplace": "marketplaceId", "foreign-receipt": "installReceipt",
                "foreign-root": "pluginRoot",
            }[case]
            discovery[field] = "other" if field == "marketplaceId" else str(fixture["home"] / "other")
        elif case == "legacy-discovery":
            for name in ("marketplaceId", "installReceipt", "pluginRoot"):
                discovery.pop(name)
        elif case == "no-reply":
            stalled = socketserver.ThreadingTCPServer(("127.0.0.1", 0), NoReply)
            stalled_thread = threading.Thread(target=stalled.serve_forever)
            stalled_thread.start()
            discovery["hook_endpoint"] = f"127.0.0.1:{stalled.server_address[1]}"
        path.write_text(json.dumps(discovery), encoding="utf-8")
        if case == "missing-discovery":
            path.unlink()
        elif case == "missing-row":
            fixture["facts"].unlink()
        elif case in {"changed-receipt", "changed-payload"}:
            changed = fixture["context"] if case == "changed-receipt" else fixture["payload_root"] / "plugin.json"
            assert changed is not None
            before = changed.stat()
            changed.write_bytes(changed.read_bytes().replace(b"{", b"[", 1))
            os.utime(changed, ns=(before.st_atime_ns, before.st_mtime_ns))
        elif case == "unadmitted":
            (fixture["session"] / "agent-worktrees" / "managed-session.json").unlink()
        elif case == "old-membership":
            marker = fixture["session"] / "agent-worktrees" / "managed-session.json"
            value = json.loads(marker.read_text())
            value.pop("installation")
            marker.write_text(json.dumps(value))
        elif case == "live-nudge-off":
            fixture["env"]["AGENT_WORKTREES_NUDGE"] = "off"
        payload = {**fixture["payload"], "toolResult": "must-not-be-sent"}
        if case == "native":
            payload.update(toolName="multi_edit", toolArgs={"edits": [{"path": target}]})
        elif case in {"batch", "mixed-targets", "mixed-write"}:
            payload.pop("toolName")
            payload["toolCalls"] = [
                {"name": "view", "args": {"path": "read-only"}},
                {"name": "edit", "args": json.dumps({"path": target})},
            ]
            if case.startswith("mixed-"):
                payload["toolCalls"].append({
                    "name": "powershell",
                    "args": '{"command":"git pull --ff-only"}' if case == "mixed-write" else {"command": "git status"},
                })
        elif case in {"shell", "shell-read"}:
            payload.update(
                toolName="powershell",
                toolArgs=json.dumps({"command": "git pull --ff-only" if case == "shell" else "git status"}),
            )
        result = subprocess.run(
            [executable, "-NoProfile", "-NonInteractive", "-File", str(fixture["harness"])],
            input=json.dumps(payload), text=True, capture_output=True, timeout=10,
            env=fixture["env"], **no_window_kwargs(),
        )
        assert result.returncode == 0, result.stderr
        if case in {"changed-receipt", "changed-payload", "unadmitted", "old-membership"}:
            warning = (
                "agent-worktrees postToolUse: selected native resident unavailable; "
                "advisory/accounting completion is unconfirmed; no local fallback or retry was run\n"
            )
            assert result.stderr.startswith(warning), result.stderr
            result.stderr = result.stderr.removeprefix(warning)
        assert result.stderr.startswith("entry_seconds="), result.stderr
        print(f"{shell}/cell/{case}: {result.stderr.strip()}")
        assert result.stdout == ""
        no_send = case.startswith("foreign-") or case in {
            "legacy-discovery", "missing-discovery", "old-provider", "changed-receipt",
            "changed-payload", "unadmitted", "old-membership",
        }
        if no_send:
            assert not notices and not server.has_recent_hook_demand()
        elif case in {"wrong-generation", "closed"}:
            received.wait(2)
            assert not server.has_recent_hook_demand()
        else:
            assert received.wait(2), (
                "selected original IPC owner received no notification",
                {"sender": result.stderr, "accepted_connections": len(connections)},
            )
            assert len(notices) == 1
            expected_kind = {
                "native": "nativeToolMutation", "batch": "nativeToolBatchMutation",
                "shell": "shellToolMutation", "shell-read": "shellToolMutation",
                "mixed-targets": "mixedToolBatchMutation", "mixed-write": "mixedToolBatchMutation",
            }.get(case, "readHookDemand")
            assert notices[0]["kind"] == expected_kind
            if expected_kind == "readHookDemand":
                assert "payload" not in notices[0]
            else:
                assert notices[0]["payload"] == {
                    key: value for key, value in payload.items() if key != "toolResult"
                }
            assert server.has_recent_hook_demand() is (case != "no-reply")
        assert invalidated == ([target] if case in {"native", "batch", "mixed-targets"} else ["all"] if case in {"shell", "mixed-write"} else [])
        assert synchronous == [], "prepared events must never request synchronous policy or advice"
        no_counter = case.startswith("foreign-") or case in {
            "legacy-discovery", "missing-discovery", "missing-row", "changed-receipt",
            "changed-payload", "unadmitted", "old-membership", "live-nudge-off",
        }
        assert fixture["sidecar"].exists() is not no_counter
        if not no_counter:
            assert json.loads(fixture["sidecar"].read_text())["count"] == 1
        assert not (fixture["home"] / ".agent-worktrees" / "nudge-state").exists()
    finally:
        release.set()
        if stalled is not None:
            stalled.shutdown()
            stalled.server_close()
            assert stalled_thread is not None
            stalled_thread.join(timeout=2)
            assert not stalled_thread.is_alive()
        server.close()


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.skipif(os.name != "nt", reason="Native post-tool membership work count")
@pytest.mark.parametrize("prepared_read_event", ["legacy", "cell"], indirect=True)
@pytest.mark.parametrize("shell", ["pwsh", "powershell.exe"])
def test_registered_prepared_cell_post_tool_validates_membership_once(
    prepared_read_event: PreparedReadEvent, shell: str,
) -> None:
    from agent_procutil import no_window_kwargs

    executable = shutil.which(shell)
    assert executable, f"Required membership-count shell {shell} is unavailable"
    fixture = prepared_read_event
    scripts = fixture["payload_root"] / "scripts"
    original = PLUGIN / "scripts" / "managed-session.ps1"
    managed = original.read_text(encoding="utf-8")
    start = managed.index("function Test-PreparedManagedWorktreesSession {")
    first_statement = managed.index("    $stream =", start)
    counted = scripts / "counted-managed-session.ps1"
    counted.write_text(
        managed[:first_statement] + "    $script:preparedAdmissionCalls++\n"
        + managed[first_statement:],
        encoding="utf-8",
    )
    wrapper = scripts / "managed-session.ps1"
    source = str(original).replace("'", "''")
    assert source in wrapper.read_text(encoding="utf-8")
    wrapper.write_text(
        wrapper.read_text(encoding="utf-8").replace(source, str(counted).replace("'", "''")),
        encoding="utf-8",
    )
    harness = fixture["harness"].read_text(encoding="utf-8")
    terminal = "[Console]::Error.WriteLine('entry_seconds='"
    assert harness.count(terminal) == 1
    fixture["harness"].write_text(
        "$script:preparedAdmissionCalls=0\n" + harness.replace(
            terminal,
            "if ($script:preparedAdmissionCalls -ne 1) {\n"
            " throw ('prepared admission count=' + $script:preparedAdmissionCalls)\n"
            "}\n" + terminal,
        ),
        encoding="utf-8",
    )
    result = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-File", str(fixture["harness"])],
        input=json.dumps(fixture["payload"]), text=True, capture_output=True, timeout=10,
        env=fixture["env"], **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    assert not result.stdout and result.stderr.startswith("entry_seconds="), result.stderr
    assert json.loads(fixture["sidecar"].read_text())["count"] == 1


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.skipif(os.name != "nt", reason="Native post-tool relative source compatibility")
@pytest.mark.parametrize("shell", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize("path_kind", ["relative", "drive-relative", "root-relative"])
def test_registered_post_tool_preserves_relative_source_location(prepared_read_event: PreparedReadEvent, shell: str, path_kind: str) -> None:
    from agent_procutil import no_window_kwargs

    executable = shutil.which(shell)
    if not executable:
        pytest.fail(f"Required relative-source shell {shell} is unavailable")
    fixture = prepared_read_event
    unrelated = fixture["home"] / "unrelated"
    unrelated.mkdir()
    source = os.path.relpath(fixture["payload_root"], fixture["home"])
    if path_kind == "drive-relative":
        source = fixture["home"].drive + source
    elif path_kind == "root-relative":
        source = str(fixture["payload_root"])[len(fixture["payload_root"].drive):]
        if PLUGIN.drive != fixture["home"].drive:
            unrelated = PLUGIN
    result = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-File", str(fixture["harness"])],
        input=json.dumps(fixture["payload"]), text=True, capture_output=True, timeout=10,
        cwd=unrelated,
        env={
            **fixture["env"],
            "COPILOT_PLUGIN_ROOT": source,
        },
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert result.stderr.startswith("entry_seconds="), result.stderr
    assert json.loads(fixture["sidecar"].read_text())["count"] == 1


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.skipif(os.name != "nt", reason="Native post-tool missing/non-file entry compatibility")
@pytest.mark.parametrize("shell", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize("case", ["missing", "directory"])
def test_registered_post_tool_entry_fallback_preserves_original_boundary(tmp_path: Path, shell: str, case: str) -> None:
    from agent_procutil import no_window_kwargs

    executable = shutil.which(shell)
    assert executable, f"Required fallback shell {shell} is unavailable"
    source = tmp_path / "payload"
    scripts = source / "scripts"
    scripts.mkdir(parents=True)
    if case == "directory":
        (scripts / SCRIPT.name).mkdir()
    (scripts / "hook_client.py").write_text(
        "import json,os,sys\n"
        "assert sys.argv[1:] == ['postToolUse']\n"
        "assert json.load(sys.stdin) == {}\n"
        "assert os.getcwd() == os.environ['USERPROFILE']\n"
        "print('original-fallback')\n",
        encoding="utf-8",
    )
    command = json.loads((PLUGIN / "hooks.json").read_text())["hooks"]["postToolUse"][0]["powershell"]
    python = str(sys.executable).replace("'", "''")
    harness = tmp_path / "fallback.ps1"
    harness.write_text(
        "$ErrorActionPreference='Stop'\n"
        "function Get-Command {\n"
        " if ($env:ENTRY_TEST_CASE -eq 'directory') { throw 'unexpected fallback selection' }\n"
        " if ((Get-Location).Path -cne $env:USERPROFILE -or\n"
        "     [IO.Directory]::GetCurrentDirectory() -cne $env:USERPROFILE) { throw 'cwd not repaired' }\n"
        f" [pscustomobject]@{{Source='{python}'}}\n"
        "}\n" + command,
        encoding="utf-8",
    )
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    result = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-File", str(harness)],
        input="{}", text=True, capture_output=True, timeout=10, cwd=unrelated,
        env={
            **os.environ, "USERPROFILE": str(tmp_path), "COPILOT_PLUGIN_ROOT": str(source),
            "ENTRY_TEST_CASE": case,
        },
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    assert not result.stdout
    assert "native hook unavailable" in result.stderr
    assert "original-fallback" not in result.stdout
    assert "unexpected fallback selection" not in result.stderr


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.skipif(os.name != "nt", reason="Native post-tool fallback cwd compatibility")
@pytest.mark.parametrize("shell", ["pwsh", "powershell.exe"])
def test_post_tool_unavailable_keeps_cwd_without_compatibility_admission(tmp_path: Path, shell: str) -> None:
    from agent_procutil import no_window_kwargs

    executable = shutil.which(shell)
    if not executable:
        pytest.fail(f"Required fallback shell {shell} is unavailable")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copyfile(SCRIPT, scripts / SCRIPT.name)
    (scripts / "managed-session.ps1").write_text(
        "function Test-PreparedManagedWorktreesSession {\n"
        " [IO.File]::WriteAllText((Join-Path $env:USERPROFILE 'admission-checked'), (Get-Location).Path)\n"
        " return $false\n}\n",
        encoding="utf-8",
    )
    entry = str(scripts / SCRIPT.name).replace("'", "''")
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    result = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-Command",
         f"$ErrorActionPreference='Stop'; . '{entry}'; Invoke-PostToolHook -Raw '{{}}'"],
        text=True, capture_output=True, timeout=10, cwd=unrelated,
        env={**os.environ, "USERPROFILE": str(tmp_path)}, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    assert Path((tmp_path / "admission-checked").read_text()) == unrelated
    assert "unconfirmed" in result.stderr


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.skipif(os.name != "nt", reason="Native prepared runtime-root compatibility")
@pytest.mark.parametrize("shell", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize("case", ["canonical", "dot", "missing", "missing-dot", "linked-dot", "layout"])
def test_prepared_runtime_root_preserves_literal_context_guards(tmp_path: Path, shell: str, case: str) -> None:
    from agent_procutil import no_window_kwargs

    executable = shutil.which(shell)
    if not executable:
        pytest.fail(f"Required native runtime-root shell {shell} is unavailable")
    runtime = tmp_path / "market" / "plugins" / "agent-worktrees"
    runtime.mkdir(parents=True)
    pointer = runtime / "install.json"
    pointer.write_text("{}", encoding="utf-8")
    if case == "missing":
        pointer.unlink()
    elif case == "layout":
        pointer = runtime / "other.json"
        pointer.write_text("{}", encoding="utf-8")
    elif case in {"dot", "missing-dot", "linked-dot"}:
        detour = tmp_path / "detour"
        if case != "missing-dot":
            detour.mkdir()
        if case == "linked-dot":
            link = tmp_path / "linked"
            created = subprocess.run(
                ["cmd.exe", "/c", "mklink", "/J", str(link), str(detour)],
                text=True, capture_output=True, timeout=10, **no_window_kwargs(),
            )
            assert created.returncode == 0, created.stderr
            detour = link
        pointer = detour / ".." / "market" / "plugins" / "agent-worktrees" / "install.json"
    managed = str(PLUGIN / "scripts" / "managed-session.ps1").replace("'", "''")
    facts = str(PLUGIN / "scripts" / "hook-facts.ps1").replace("'", "''")
    script = tmp_path / "runtime-root-parity.ps1"
    script.write_text(
        f"$ErrorActionPreference='Stop'\n. '{managed}'\n. '{facts}'\n" + r"""
try { $old = @{ accepted = $true; root = (Get-ManagedWorktreesRuntimeRoot) } }
catch { $old = @{ accepted = $false; root = $null } }
$script:unexpectedManagement = 0
function Join-Path { $script:unexpectedManagement++; throw 'unexpected Join-Path' }
function Split-Path { $script:unexpectedManagement++; throw 'unexpected Split-Path' }
function Get-Item { $script:unexpectedManagement++; throw 'unexpected Get-Item' }
try { $prepared = @{ accepted = $true; root = (Get-PostToolRuntimeRoot) } }
catch { $prepared = @{ accepted = $false; root = $null } }
if ($script:unexpectedManagement) { throw 'prepared root invoked a Management cmdlet' }
ConvertTo-Json -Compress -InputObject @{ old = $old; prepared = $prepared }
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-File", str(script)],
        text=True, capture_output=True, timeout=10,
        env={**os.environ, "USERPROFILE": str(tmp_path), "COPILOT_EXTENSIONS_CONTEXT": str(pointer)},
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    value = json.loads(result.stdout)
    assert value["old"] == value["prepared"]
    assert value["prepared"]["accepted"] is (case in {"canonical", "dot"})
    if value["prepared"]["accepted"]:
        assert value["prepared"]["root"] == str(runtime)


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.parametrize("shell", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize(
    "allocation_ms,connect_setup_ms,stream_setup_ms,write_setup_ms",
    [(60, 0, 0, 0), (110, 0, 0, 0), (60, 10, 5, 5),
     (60, 40, 0, 0), (60, 0, 25, 0), (60, 0, 0, 25)],
)
def test_post_tool_send_debits_allocation_and_connect_from_one_budget(
    tmp_path: Path, shell: str, allocation_ms: int, connect_setup_ms: int, stream_setup_ms: int, write_setup_ms: int,
) -> None:
    from agent_procutil import no_window_kwargs

    executable = shutil.which(shell)
    if not executable:
        if os.environ.get("AGENT_WORKTREES_REQUIRE_NATIVE_MEMBERSHIP") == "1":
            pytest.fail(f"Required native membership shell {shell} is unavailable")
        pytest.skip(f"{shell} is unavailable")
    source = _instrument_prepared_sender((PLUGIN / "scripts" / "hook-facts.ps1").read_text(encoding="utf-8"))
    start = source.index("function Send-PostToolReadDemand")
    end = source.index("function Get-PostToolRuntimeRoot", start)
    sender = source[start:end]
    for original, replacement in (
        ("$clock = [Diagnostics.Stopwatch]::StartNew()", "$clock = $script:clock"),
        (
            "$client = [Net.Sockets.TcpClient]::new([Net.Sockets.AddressFamily]::InterNetwork)",
            "$client = $script:client",
        ),
    ):
        assert sender.count(original) == 1
        sender = sender.replace(original, replacement)
    source = source[:start] + sender + source[end:]
    script = tmp_path / "sender-budget.ps1"
    managed = str(PLUGIN / "scripts" / "managed-session.ps1").replace("'", "''")
    script.write_text(f". '{managed}'\n" + source + r"""
$ErrorActionPreference = 'Stop'
$script:clock = [pscustomobject]@{ ElapsedMilliseconds = [int]$env:ALLOCATION_MS }
$script:connectWaits = [Collections.Generic.List[int]]::new()
$script:writeWaits = [Collections.Generic.List[int]]::new()
$script:wire = $null; $script:disposed = 0
$script:connectTask = [pscustomobject]@{}
$script:connectTask | Add-Member ScriptMethod Wait {
    param($remaining)
    $script:connectWaits.Add($remaining)
    $script:clock.ElapsedMilliseconds += 15
    return $true
}
$script:writeTask = [pscustomobject]@{}
$script:writeTask | Add-Member ScriptMethod Wait {
    param($remaining)
    $script:writeWaits.Add($remaining)
    return $true
}
$script:stream = [pscustomobject]@{}
$script:stream | Add-Member ScriptMethod WriteAsync {
    param($bytes, $offset, $count)
    $script:clock.ElapsedMilliseconds += [int]$env:WRITE_SETUP_MS
    $script:wire = [Text.Encoding]::UTF8.GetString($bytes, $offset, $count)
    return $script:writeTask
}
$script:client = [pscustomobject]@{}
$script:client | Add-Member ScriptMethod ConnectAsync {
    param($address, $port)
    $script:clock.ElapsedMilliseconds += [int]$env:CONNECT_SETUP_MS
    return $script:connectTask
}
$script:client | Add-Member ScriptMethod GetStream {
    $script:clock.ElapsedMilliseconds += [int]$env:STREAM_SETUP_MS
    return $script:stream
}
$script:client | Add-Member ScriptMethod Dispose { $script:disposed++ }
Send-PostToolReadDemand -Discovery @{
    hook_capabilities = @('read-hook-demand-v1'); hook_transport = 'tcp'
    hook_generation = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
    hook_endpoint = '127.0.0.1:12345'; hook_token = 'example'
}
ConvertTo-Json -Compress -InputObject @{
    connect = @($script:connectWaits); write = @($script:writeWaits)
    wire = $script:wire; disposed = $script:disposed; diagnostic = $script:senderDiagnostic
}
""", encoding="utf-8")
    result = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-File", str(script)],
        text=True, capture_output=True, timeout=10,
        env={
            **os.environ, "ALLOCATION_MS": str(allocation_ms),
            "CONNECT_SETUP_MS": str(connect_setup_ms), "STREAM_SETUP_MS": str(stream_setup_ms),
            "WRITE_SETUP_MS": str(write_setup_ms),
        }, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    value = json.loads(result.stdout)
    assert value["disposed"] == 1
    connect_started = allocation_ms < 100
    connect_ready_ms = allocation_ms + connect_setup_ms
    connect_waited = connect_started and connect_ready_ms < 100
    connected_ms = connect_ready_ms + (15 if connect_waited else 0)
    write_started = connect_waited and connected_ms < 100
    write_ready_ms = connected_ms + (stream_setup_ms + write_setup_ms if write_started else 0)
    write_waited = write_started and write_ready_ms < 100
    assert value["connect"] == ([100 - connect_ready_ms] if connect_waited else [])
    assert value["write"] == ([100 - write_ready_ms] if write_waited else [])
    if write_started:
        assert json.loads(value["wire"])["kind"] == "readHookDemand"
    else:
        assert value["wire"] is None
    assert value["diagnostic"]["allocation_ms"] == allocation_ms
    assert value["diagnostic"]["elapsed_ms"] == write_ready_ms
    if connect_waited:
        assert value["diagnostic"]["connected_ms"] == connected_ms
    if write_waited:
        assert value["diagnostic"]["write_complete"] is True


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.effect("network")
@pytest.mark.skipif(os.name != "nt", reason="Native Windows prepared consumer cold-process tail")
@pytest.mark.parametrize("prepared_read_event", ["cell"], indirect=True)
@pytest.mark.parametrize("shell", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize("sample_group", range(4))
def test_registered_prepared_cell_post_tool_cold_process_tail(
    prepared_read_event: PreparedReadEvent, shell: str, sample_group: int, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_procutil import no_window_kwargs
    from agent_worktrees.hook_ipc import HookIpcServer

    executable = shutil.which(shell)
    if not executable:
        if os.environ.get("AGENT_WORKTREES_REQUIRE_NATIVE_MEMBERSHIP") == "1":
            pytest.fail(f"Required native membership shell {shell} is unavailable")
        pytest.skip(f"{shell} is unavailable")
    fixture = prepared_read_event
    fixture["env"]["AGENT_WORKTREES_NUDGE_CALLS"] = "1000"
    notices, samples = [], []
    received = threading.Event()

    class Server(HookIpcServer):
        def _on_read_demand(self, request: dict[str, Any]) -> None:
            super()._on_read_demand(request)
            notices.append(request)
            received.set()

    server = Server(
        lambda *args: pytest.fail("prepared reads must not request synchronous policy or advice"),
        read_demand_admitted=lambda: True,
    )
    server.start()
    try:
        path = fixture["registry"] / "status-monitor.lock"
        path.write_text(json.dumps({**json.loads(path.read_text()), **server.rendezvous()}), encoding="utf-8")
        for index in range(3):
            received.clear()
            started = time.perf_counter()
            result = subprocess.run(
                [executable, "-NoProfile", "-NonInteractive", "-File", str(fixture["harness"])],
                input=json.dumps(fixture["payload"]), text=True, capture_output=True, timeout=10,
                env=fixture["env"], **no_window_kwargs(),
            )
            elapsed = time.perf_counter() - started
            assert result.returncode == 0, result.stderr
            assert result.stdout == ""
            assert result.stderr.startswith("entry_seconds="), result.stderr
            samples.append({
                "process_seconds": elapsed,
                "entry_seconds": float(result.stderr.removeprefix("entry_seconds=")),
            })
            assert received.wait(2), "selected original IPC owner received no notification"
            assert len(notices) == index + 1
            assert notices[-1]["kind"] == "readHookDemand"
            assert "payload" not in notices[-1]
            assert server.has_recent_hook_demand()
            assert json.loads(fixture["sidecar"].read_text())["count"] == index + 1
        with capsys.disabled():
            print(f"{shell}/cell/cold-tail-{sample_group}: {json.dumps(samples)}")
    finally:
        server.close()


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.effect("network")
@pytest.mark.skipif(
    os.name != "nt" or not os.environ.get("AGENT_WORKTREES_PROFILE_BASELINE"),
    reason="Explicit contained Windows baseline/candidate comparison",
)
@pytest.mark.parametrize("prepared_read_event", ["cell"], indirect=True)
@pytest.mark.parametrize("shell", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize("sample_group", range(2))
def test_prepared_post_entry_baseline_comparison(prepared_read_event: PreparedReadEvent, shell: str, sample_group: int, capsys: pytest.CaptureFixture[str]) -> None:
    from agent_procutil import no_window_kwargs
    from agent_worktrees.hook_ipc import HookIpcServer

    executable = shutil.which(shell)
    git = shutil.which("git")
    assert executable and git, "Required native comparison tools are unavailable"
    revision = os.environ["AGENT_WORKTREES_PROFILE_BASELINE"]
    assert len(revision) == 40 and all(char in "0123456789abcdef" for char in revision)
    repository = Path(os.environ["AGENT_WORKTREES_PROFILE_BASELINE_REPO"])
    fixture = prepared_read_event
    scripts = fixture["payload_root"] / "scripts"
    fixture["env"]["AGENT_WORKTREES_NUDGE_CALLS"] = "1000"
    names = ("post-tool-hook.ps1", "hook-facts.ps1", "managed-session.ps1")
    candidate = {name: (scripts / name).read_bytes() for name in names}
    command = json.loads((PLUGIN / "hooks.json").read_text())["hooks"]["postToolUse"][0]["powershell"]
    harness = fixture["harness"].read_text(encoding="utf-8")
    assert harness.count(command.removesuffix("exit 0")) == 1

    def baseline_file(relative: str) -> bytes:
        result: subprocess.CompletedProcess[bytes] = subprocess.run(
            [git, "-C", str(repository), "show", f"{revision}:{relative}"],
            capture_output=True, timeout=10, **no_window_kwargs(),
        )
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        return result.stdout

    baseline = {
        name: baseline_file(f"plugins/agent-worktrees/scripts/{name}")
        for name in names
    }
    baseline["post-tool-hook.ps1"] += (
        b"\nfunction Invoke-ResidentPostTool { throw 'synchronous resident call' }\n"
    )
    baseline_command = json.loads(baseline_file("plugins/agent-worktrees/hooks.json"))[
        "hooks"
    ]["postToolUse"][0]["powershell"]
    notices, samples = [], []
    received = threading.Event()

    class Server(HookIpcServer):
        def _on_read_demand(self, request: dict[str, Any]) -> None:
            super()._on_read_demand(request)
            notices.append(request)
            received.set()

    server = Server(
        lambda *args: pytest.fail("unexpected synchronous request"),
        read_demand_admitted=lambda: True,
    )
    server.start()
    try:
        path = fixture["registry"] / "status-monitor.lock"
        path.write_text(
            json.dumps({**json.loads(path.read_text()), **server.rendezvous()}),
            encoding="utf-8",
        )
        for index, variant in enumerate(("baseline", "candidate", "baseline")):
            files = baseline if variant == "baseline" else candidate
            for name, content in files.items():
                (scripts / name).write_bytes(content)
            selected_command = baseline_command if variant == "baseline" else command
            fixture["harness"].write_text(
                harness.replace(command.removesuffix("exit 0"), selected_command.removesuffix("exit 0")),
                encoding="utf-8",
            )
            received.clear()
            started = time.perf_counter()
            result = subprocess.run(
                [executable, "-NoProfile", "-NonInteractive", "-File", str(fixture["harness"])],
                input=json.dumps(fixture["payload"]), text=True, capture_output=True, timeout=10,
                env=fixture["env"], **no_window_kwargs(),
            )
            elapsed = time.perf_counter() - started
            assert result.returncode == 0, result.stderr
            assert result.stdout == ""
            assert result.stderr.startswith("entry_seconds="), result.stderr
            assert received.wait(2), "selected original IPC owner received no notification"
            assert len(notices) == index + 1 and server.has_recent_hook_demand()
            assert notices[-1]["kind"] == "readHookDemand" and "payload" not in notices[-1]
            assert json.loads(fixture["sidecar"].read_text())["count"] == index + 1
            samples.append({
                "variant": variant, "process_seconds": elapsed,
                "entry_seconds": float(result.stderr.removeprefix("entry_seconds=")),
            })
        with capsys.disabled():
            print(json.dumps({
                "shell": shell, "sample_group": sample_group,
                "baseline_revision": revision, "fixed_fixture_aba": samples,
            }))
    finally:
        server.close()


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.skipif(os.name != "nt", reason="Native Windows prepared JSON compatibility")
@pytest.mark.parametrize(("shell", "old_engine"), [
    ("pwsh", False), ("pwsh", True), ("powershell.exe", False),
])
def test_prepared_json_engine_retains_shell_semantics(tmp_path: Path, shell: str, old_engine: bool) -> None:
    depth_count = 2 if shell == "pwsh" else 1
    from agent_procutil import no_window_kwargs

    executable = shutil.which(shell)
    if not executable:
        pytest.skip(f"{shell} is unavailable")
    values = {
        "array": [{}, [], None, True, False, 42, 1.25, "\u00e9\u4e2d\U0001f680"],
        "integer": 9223372036854775807,
        "iso": "2026-01-02T03:04:05Z",
        "epoch": "/Date(0)/",
        "text": "quote'\"\\\n\t",
    }
    inputs = [
        json.dumps(values),
        '{"__type":null,"value":42}',
        json.dumps({"nested": {"__type": "ordinary-data", "value": values}}),
        r'{"epoch":"\/Date(0)\/","offset":"\/Date(0+0500)\/"}',
        '{"small":1e-100,"big":1.234567890123456789e30,'
        '"long":0.12345678901234567890123456789}',
        '{"A":1,"a":2,"":3,"value":1,"value":2}',
    ]
    managed_path = PLUGIN / "scripts" / "managed-session.ps1"
    if old_engine:
        managed_source = managed_path.read_text(encoding="utf-8")
        context_name = "Microsoft.PowerShell.Commands.JsonObject+ConvertToJsonContext"
        assert managed_source.count(f"'{context_name}'") == 1
        managed_path = tmp_path / "old-engine-managed.ps1"
        managed_path.write_text(
            managed_source.replace(f"'{context_name}'", "'UnavailablePreparedJsonContext'"),
            encoding="utf-8",
        )
    managed = str(managed_path).replace("'", "''")
    script = tmp_path / "prepared-json.ps1"
    script.write_text(
        "$ErrorActionPreference='Stop'\n"
        "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false,$true)\n"
        f". '{managed}'\n"
        "function ConvertFrom-Json { throw 'JSON cmdlet initialization was requested' }\n"
        f"$script:expectedFallbackCalls={len(inputs) * depth_count if old_engine and shell == 'pwsh' else 0}\n"
        "$script:preparedJsonFallbackCalls=0\n"
        + r"""
function ConvertTo-Json {
    param([object]$InputObject, [int]$Depth, [switch]$Compress)
    if (-not $script:expectedFallbackCalls) { throw 'JSON cmdlet initialization was requested' }
    $script:preparedJsonFallbackCalls++
    & ($ExecutionContext.InvokeCommand.GetCommand('ConvertTo-Json',
        [Management.Automation.CommandTypes]::Cmdlet)) @PSBoundParameters -WarningAction SilentlyContinue
}
foreach ($raw in [Console]::In.ReadToEnd().Split("`n")) {
    $value = ConvertFrom-ManagedWorktreesJson $raw
    $reference = if ($PSVersionTable.PSVersion.Major -ge 6) {
        & ($ExecutionContext.InvokeCommand.GetCommand('ConvertFrom-Json',
            [Management.Automation.CommandTypes]::Cmdlet)) -InputObject $raw -AsHashtable
    } else { $script:managedWorktreesJson.DeserializeObject($raw) }
    $depths = if ($PSVersionTable.PSVersion.Major -ge 6) { @(2,100) } else { @(100) }
    foreach ($depth in $depths) {
        [Console]::Out.WriteLine((ConvertTo-PreparedWorktreesJson -InputObject $value -Depth $depth))
        [Console]::Out.WriteLine((& ($ExecutionContext.InvokeCommand.GetCommand('ConvertTo-Json',
            [Management.Automation.CommandTypes]::Cmdlet)) -InputObject $reference -Depth $depth -Compress -WarningAction SilentlyContinue))
    }
}
foreach ($invalid in @('[]', '{"value":', '{}{}')) {
    $rejected = $false
    try { $null = ConvertFrom-ManagedWorktreesJson $invalid } catch { $rejected = $true }
    if (-not $rejected) { throw 'malformed prepared JSON was accepted' }
}
if ($script:preparedJsonFallbackCalls -ne $script:expectedFallbackCalls) {
    throw 'unexpected JSON command fallback count'
}
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-File", str(script)],
        input="\n".join(inputs), text=True, encoding="utf-8", capture_output=True,
        timeout=10, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(rows) == len(inputs) * depth_count * 2
    for actual, expected in zip(rows[::2], rows[1::2]):
        assert actual == expected


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.effect("network")
@pytest.mark.skipif(
    os.name != "nt" or os.environ.get("AGENT_WORKTREES_PROFILE_ENTRY") != "1",
    reason="Explicit contained Windows entry-stage diagnosis",
)
@pytest.mark.parametrize("prepared_read_event", ["cell"], indirect=True)
@pytest.mark.parametrize("shell", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize("mode", ["startup", "registered", "stages"])
def test_prepared_post_entry_stage_profile(prepared_read_event: PreparedReadEvent, shell: str, mode: str, capsys: pytest.CaptureFixture[str]) -> None:
    from agent_procutil import no_window_kwargs
    from agent_worktrees.hook_ipc import HookIpcServer

    executable = shutil.which(shell)
    if not executable:
        pytest.fail(f"Required profiling shell {shell} is unavailable")
    fixture = prepared_read_event
    scripts = fixture["payload_root"] / "scripts"
    fixture["env"]["AGENT_WORKTREES_NUDGE_CALLS"] = "1000"

    def instrument(text: str, name: str, first_statement: str) -> str:
        start = text.index(f"function {name} {{")
        end = text.find("\nfunction ", start + 1)
        end = len(text) if end < 0 else end
        section = text[start:end]
        opening = section.index(first_statement)
        closing = section.rindex("\n}")
        prefix = (
            "    $__entryStageClock = [Diagnostics.Stopwatch]::StartNew()\n"
            "    try {\n"
        )
        suffix = (
            "\n    } finally {\n"
            "        $__entryStageMs = $__entryStageClock.Elapsed.TotalMilliseconds\n"
            f"        $__entryStageRow = $script:entryProfile['{name}']\n"
            "        if ($null -eq $__entryStageRow) {\n"
            "            $__entryStageRow = @{ count = 0; inclusive_ms = 0.0; samples_ms = @() }\n"
            f"            $script:entryProfile['{name}'] = $__entryStageRow\n"
            "        }\n"
            "        $__entryStageRow.count++\n"
            "        $__entryStageRow.inclusive_ms += $__entryStageMs\n"
            "        $__entryStageRow.samples_ms += $__entryStageMs\n"
            "    }"
        )
        return (
            text[:start] + section[:opening] + prefix + section[opening:closing]
            + suffix + section[closing:] + text[end:]
        )

    def instrument_load(text: str, statement: str, name: str) -> str:
        assert text.count(statement) == 1
        return text.replace(
            statement,
            "$__loadClock = [Diagnostics.Stopwatch]::StartNew()\n"
            + statement
            + f"\n$script:entryProfile['{name}'] = @{{ count = 1; "
            "inclusive_ms = $__loadClock.Elapsed.TotalMilliseconds }\n",
        )

    if mode == "stages":
        managed = (PLUGIN / "scripts" / "managed-session.ps1").read_text(encoding="utf-8")
        for name, first in (
            ("Get-ManagedWorktreesRuntimeRoot", "    $runtimeRoot ="),
            ("ConvertFrom-ManagedWorktreesJson", "    if (-not $Text."),
            ("ConvertTo-PreparedWorktreesJson", "    if (-not $script:"),
            ("Get-PreparedWorktreesPath", "    if ($Path -isnot"),
            ("Test-PreparedWorktreesStamp", "    $canonical ="),
            ("Test-PreparedWorktreesContent", "    $stream ="),
            ("Test-PreparedManagedWorktreesSession", "    $stream ="),
        ):
            managed = instrument(managed, name, first)
        copied_managed = scripts / "profiled-managed-session.ps1"
        copied_managed.write_text(managed, encoding="utf-8")
        wrapper = scripts / "managed-session.ps1"
        original = str(PLUGIN / "scripts" / "managed-session.ps1").replace("'", "''")
        assert original in wrapper.read_text(encoding="utf-8")
        wrapper.write_text(
            wrapper.read_text(encoding="utf-8").replace(
                original, str(copied_managed).replace("'", "''"),
            ),
            encoding="utf-8",
        )
        copied_facts = scripts / "hook-facts.ps1"
        facts = copied_facts.read_text(encoding="utf-8")
        for name, first in (
            ("ConvertTo-PostToolFactMap", "    $map ="),
            ("Read-PostToolBoundedJson", "    $stream ="),
            ("Read-PostToolHookFacts", "    $stream ="),
            ("Get-PostToolRuntimeRoot", "    if ($env:COPILOT_EXTENSIONS_CONTEXT)"),
            ("Invoke-PreparedPostToolRead", "    try {"),
            ("Send-PostToolReadDemand", "    $client ="),
            ("Invoke-PreparedPostToolReminders", "    try {\n        $binding ="),
        ):
            facts = instrument(facts, name, first)
        copied_facts.write_text(facts, encoding="utf-8")
        copied_entry = scripts / "post-tool-hook.ps1"
        entry = instrument(
            copied_entry.read_text(encoding="utf-8"),
            "Invoke-PostToolHook", "    $admission =",
        )
        entry = instrument_load(entry, "    . $admission", "load-managed-session")
        entry = instrument_load(entry, "        . $factsReader", "load-hook-facts")
        copied_entry.write_text(entry, encoding="utf-8")

    meta = r"""
$process = [Diagnostics.Process]::GetCurrentProcess()
try {
    [Console]::Error.WriteLine('profile_cpu_seconds=' +
        $process.TotalProcessorTime.TotalSeconds.ToString([Globalization.CultureInfo]::InvariantCulture))
} finally { $process.Dispose() }
"""
    meta += (
        "[Console]::Error.WriteLine('profile_stages=' + "
        "(& ($ExecutionContext.InvokeCommand.GetCommand('ConvertTo-Json', "
        "[Management.Automation.CommandTypes]::Cmdlet)) -Compress -Depth 6 "
        "-InputObject $script:entryProfile))\n"
        if mode == "stages" else "[Console]::Error.WriteLine('profile_stages={}')\n"
    )
    if mode == "startup":
        harness = (
            "$ErrorActionPreference='Stop'\n$script:entryProfile=@{}\n"
            "$entryClock=[Diagnostics.Stopwatch]::StartNew()\n"
            "$null=[Console]::In.ReadToEnd()\n"
            "[Console]::Error.WriteLine('entry_seconds=' + "
            "$entryClock.Elapsed.TotalSeconds.ToString([Globalization.CultureInfo]::InvariantCulture))\n"
            + meta + "\nexit 0\n"
        )
    else:
        harness = fixture["harness"].read_text(encoding="utf-8")
        if mode == "stages":
            harness = instrument_load(harness, ". $s;", "load-post-tool")
        probe_start = harness.index("$counterPath='")
        probe_end = harness.index("[Console]::Error.WriteLine('entry_seconds='", probe_start)
        harness = harness[:probe_start] + harness[probe_end:]
        exit_at = harness.rindex("; exit 0")
        harness = (
            "$script:entryProfile=@{}\n" + harness[:exit_at] + "\n" + meta
            + "\nexit 0" + harness[exit_at + len("; exit 0"):]
        )
    fixture["harness"].write_text(harness, encoding="utf-8")
    notices = []
    received = threading.Event()

    class Server(HookIpcServer):
        def _on_read_demand(self, request: dict[str, Any]) -> None:
            super()._on_read_demand(request)
            notices.append(request)
            received.set()

    server = Server(lambda *args: pytest.fail("unexpected synchronous request"), read_demand_admitted=lambda: True)
    server.start()
    try:
        path = fixture["registry"] / "status-monitor.lock"
        path.write_text(json.dumps({**json.loads(path.read_text()), **server.rendezvous()}), encoding="utf-8")
        started = time.perf_counter()
        result = subprocess.run(
            [executable, "-NoProfile", "-NonInteractive", "-File", str(fixture["harness"])],
            input=json.dumps(fixture["payload"]), text=True, capture_output=True, timeout=10,
            env=fixture["env"], **no_window_kwargs(),
        )
        elapsed = time.perf_counter() - started
        assert result.returncode == 0, result.stderr
        assert result.stdout == ""
        fields = dict(line.split("=", 1) for line in result.stderr.splitlines())
        assert set(fields) == {"entry_seconds", "profile_cpu_seconds", "profile_stages"}
        stages = json.loads(fields["profile_stages"])
        if mode == "startup":
            assert not notices and not fixture["sidecar"].exists()
        else:
            assert received.wait(2), "selected original IPC owner received no notification"
            assert len(notices) == 1 and server.has_recent_hook_demand()
            assert notices[0]["kind"] == "readHookDemand" and "payload" not in notices[0]
            assert json.loads(fixture["sidecar"].read_text())["count"] == 1
        if mode == "stages":
            assert stages["Test-PreparedManagedWorktreesSession"]["count"] == 1
            assert stages["Get-PreparedWorktreesPath"]["count"] > 0
            assert stages["ConvertTo-PreparedWorktreesJson"]["count"] > 0
            for name in ("load-post-tool", "load-managed-session", "load-hook-facts"):
                assert stages[name]["count"] == 1
                assert stages[name]["inclusive_ms"] >= 0
            for name, stage in stages.items():
                if not name.startswith("load-"):
                    assert len(stage["samples_ms"]) == stage["count"]
        with capsys.disabled():
            print(json.dumps({
                "shell": shell, "mode": mode, "process_seconds": elapsed,
                "entry_seconds": float(fields["entry_seconds"]),
                "cpu_seconds": float(fields["profile_cpu_seconds"]),
                "diagnostic_inclusive_stages": stages,
            }))
    finally:
        server.close()


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.effect("network")
@pytest.mark.skipif(os.name != "nt", reason="Native Windows shell demand consumer")
@pytest.mark.parametrize("shell", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize("case", [
    "current", "old-provider", "wrong-generation", "closed", "revoked",
    "missing-discovery", "missing-row", "unadmitted", "no-reply",
])
def test_registered_read_demand_is_send_only(prepared_read_event: PreparedReadEvent, shell: str, case: str) -> None:
    from agent_procutil import no_window_kwargs
    from agent_worktrees.hook_ipc import HookIpcServer

    executable = shutil.which(shell)
    if not executable:
        pytest.skip(f"{shell} is unavailable")
    fixture = prepared_read_event
    calls, notices = [], []
    received, release = threading.Event(), threading.Event()

    class Server(HookIpcServer):
        def _on_read_demand(self, request: dict[str, Any]) -> None:
            notices.append(request)
            super()._on_read_demand(request)
            received.set()

    class NoReply(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            self.request.settimeout(2)
            raw = b""
            while not raw.endswith(b"\n") and len(raw) < 2048:
                chunk = self.request.recv(2048 - len(raw))
                if not chunk:
                    break
                raw += chunk
            notices.append(json.loads(raw))
            received.set()
            assert release.wait(10), "test did not release its non-replying peer"

    def synchronous_request(*args: Any) -> dict[str, Any]:
        calls.append(args)
        return {}

    server = Server(synchronous_request, read_demand_admitted=lambda: case != "revoked")
    server.start()
    stalled = None
    stalled_thread = None
    try:
        path = fixture["registry"] / "status-monitor.lock"
        discovery = {**json.loads(path.read_text()), **server.rendezvous()}
        if case == "old-provider":
            discovery.pop("hook_capabilities")
        elif case == "wrong-generation":
            discovery["hook_generation"] = "b" * 32
        elif case == "closed":
            server.close_admission()
        elif case == "missing-row":
            fixture["facts"].unlink()
        elif case == "unadmitted":
            (fixture["session"] / "agent-worktrees" / "managed-session.json").unlink()
        elif case == "no-reply":
            stalled = socketserver.ThreadingTCPServer(("127.0.0.1", 0), NoReply)
            stalled_thread = threading.Thread(target=stalled.serve_forever)
            stalled_thread.start()
            discovery["hook_endpoint"] = f"127.0.0.1:{stalled.server_address[1]}"
        path.write_text(json.dumps(discovery), encoding="utf-8")
        if case == "missing-discovery":
            path.unlink()
        payload = {**fixture["payload"], "toolArgs": {"path": "must-not-be-sent"}}
        result = subprocess.run(
            [executable, "-NoProfile", "-NonInteractive", "-File", str(fixture["harness"])],
            input=json.dumps(payload), text=True, capture_output=True, timeout=10,
            env=fixture["env"], **no_window_kwargs(),
        )
        assert result.returncode == 0, result.stderr
        assert not result.stdout
        assert result.stderr.startswith("entry_seconds="), result.stderr
        print(f"{shell}/{case}: {result.stderr.strip()}")
        if case in {"old-provider", "missing-discovery", "unadmitted"}:
            assert not notices and not server.has_recent_hook_demand()
        elif case in {"wrong-generation", "closed", "revoked"} and not received.wait(2):
            # Delivery is optional; the direct wire controls prove receiver rejection.
            assert not notices and not server.has_recent_hook_demand()
        else:
            assert received.wait(2), "send-only notification did not reach its receiver"
            assert len(notices) == 1
            assert set(notices[0]) == {"version", "kind", "token", "hook_generation", "deadline"}
            assert notices[0]["kind"] == "readHookDemand"
            assert server.has_recent_hook_demand() is (case in {"current", "missing-row"})
        assert calls == [], "a read-demand notice must not run policy, advice or invalidation"
    finally:
        release.set()
        if stalled is not None:
            stalled.shutdown()
            stalled.server_close()
            assert stalled_thread is not None
            stalled_thread.join(timeout=2)
            assert not stalled_thread.is_alive()
        server.close()


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.effect("network")
@pytest.mark.skipif(os.name != "nt", reason="Native Windows shell mutation consumer")
@pytest.mark.parametrize("shell", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize("case", [
    "structured", "patch", "old-provider", "wrong-generation", "closed",
    "missing-discovery", "oversized", "no-reply",
    "batch-structured", "batch-reads", "batch-old-provider", "batch-wrong-generation",
    "batch-closed", "batch-missing-discovery", "batch-oversized", "batch-no-reply",
    "shell-write", "shell-read", "shell-json-args", "shell-raw-args",
    "shell-fallback-args", "shell-unknown-args", "shell-pull",
    "shell-old-provider", "shell-wrong-generation", "shell-closed",
    "shell-missing-discovery", "shell-oversized", "shell-no-reply",
    "shell-assignment", "shell-literal-assignment", "shell-read-sed",
    "shell-quoted-parentheses", "batch-shell-metadata",
    "shell-control-block", "shell-conditional", "shell-bash-assignment",
    "shell-typed-assignment", "shell-pipeline-block", "shell-invoke-block",
    "shell-literal-scriptblock",
    "shell-read-bracket-path", "shell-read-type-call", "shell-sed-cluster",
    "shell-git-output", "shell-dot-write", "shell-dot-read", "shell-dot-assignment",
    "shell-evaluation", "shell-module-write", "shell-module-read", "shell-quoted-evaluation",
    "shell-read-select-string", "shell-read-select-object", "shell-read-expansion",
    "shell-read-assignment",
    "mixed-targets", "mixed-reads", "mixed-write", "mixed-unknown-args",
    "mixed-old-provider", "mixed-wrong-generation", "mixed-closed",
    "mixed-missing-discovery", "mixed-oversized", "mixed-no-reply",
])
def test_registered_native_mutation_is_send_only(prepared_read_event: PreparedReadEvent, shell: str, case: str) -> None:

    from agent_procutil import no_window_kwargs
    from agent_worktrees import __main__ as main
    from agent_worktrees.hook_ipc import HookIpcServer

    executable = shutil.which(shell)
    if not executable:
        pytest.skip(f"{shell} is unavailable")
    fixture = prepared_read_event
    mixed = case.startswith("mixed-")
    batch = mixed or case.startswith("batch-")
    shell_event = case.startswith("shell-")
    case = case.removeprefix("mixed-") if mixed else case.removeprefix("batch-") if batch else case.removeprefix("shell-")
    paths = [str(fixture["home"] / name) for name in ("one", "two")]
    policy = main._ResidentHookPolicy(cast(Callable[[], ModuleType], main._load_hook_client_module)())
    invalidated: list[str] = []
    cache = _RecordingCache(invalidated, allow_all=shell_event or mixed)
    received, release = threading.Event(), threading.Event()
    notices = []
    callback_errors = []

    class Server(HookIpcServer):
        def _on_native_mutation(self, request: dict[str, Any]) -> None:
            notices.append(request)
            try:
                super()._on_native_mutation(request)
            except Exception as exc:
                callback_errors.append(repr(exc))
                raise
            finally:
                received.set()

    class NoReply(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            self.request.settimeout(2)
            raw = b""
            while not raw.endswith(b"\n") and len(raw) < 65536:
                chunk = self.request.recv(65536 - len(raw))
                if not chunk:
                    break
                raw += chunk
            notices.append(json.loads(raw))
            received.set()
            assert release.wait(10)

    server = Server(
        lambda *args: pytest.fail("synchronous request or policy replay"),
        native_mutation_decide=lambda kind, payload, deadline: main._resident_hook_decision(
            kind, payload, deadline=deadline, policy=policy, segment_cache=cache,
        ),
    )
    server.start()
    stalled = None
    stalled_thread = None
    try:
        path = fixture["registry"] / "status-monitor.lock"
        discovery = {**json.loads(path.read_text()), **server.rendezvous()}
        if case == "old-provider":
            if mixed:
                discovery["hook_capabilities"].remove("mixed-hook-batch-mutation-v1")
            elif shell_event:
                discovery["hook_capabilities"].remove("shell-hook-mutation-v1")
            elif batch:
                discovery["hook_capabilities"].remove("native-hook-batch-mutation-v1")
            else:
                discovery.pop("hook_capabilities")
        elif case == "wrong-generation":
            discovery["hook_generation"] = "b" * 32
        elif case == "closed":
            server.close_admission()
        elif case == "no-reply":
            stalled = socketserver.ThreadingTCPServer(("127.0.0.1", 0), NoReply)
            stalled_thread = threading.Thread(target=stalled.serve_forever)
            stalled_thread.start()
            discovery["hook_endpoint"] = f"127.0.0.1:{stalled.server_address[1]}"
        path.write_text(json.dumps(discovery), encoding="utf-8")
        if case == "missing-discovery":
            path.unlink()
        args: dict[str, Any] = {"edits": [{"path": item} for item in paths]}
        tool = "multi_edit"
        if case == "patch":
            tool = "apply_patch"
            args = {"input": f"*** Update File: {paths[0]}\n*** Move to: {paths[1]}\n"}
        elif case == "oversized":
            args["content"] = "x" * 65536
        payload: dict[str, Any] = {
            **fixture["payload"], "toolName": tool, "toolArgs": args, "toolResult": "not transmitted",
        }
        if batch:
            payload.pop("toolName")
            payload.pop("toolArgs")
            payload["workingDirectory"] = payload["cwd"]
            payload["toolCalls"] = [
                {"id": "read", "name": "view", "args": {"path": "not-a-write"}},
                {"id": "write", "name": "multi_edit", "args": args},
                {"name": "apply_patch", "args": f"*** Update File: {paths[0]}\n*** Move to: {paths[1]}\n"},
                {"name": "edit", "args": json.dumps({"path": paths[1]})},
            ]
            if case == "reads":
                payload["toolCalls"] = payload["toolCalls"][:1]
            elif case == "shell-metadata":
                payload["toolName"] = "powershell"
            if mixed:
                shell_arguments: str | dict[str, Any] = (
                    {"command": ["unknown"]} if case == "unknown-args" else
                    '{"command":"git -c core.quotepath=false pull --ff-only"}' if case == "write" else
                    {"command": "git --no-pager status --short"}
                )
                payload["toolCalls"].append({
                    "name": "powershell",
                    "args": shell_arguments,
                })
        elif case == "structured":
            payload["workingDirectory"] = payload["cwd"]
            payload["toolArgs"] = {}
            payload["tool_input"] = args
        if shell_event:
            args = {"command": "git -c core.quotepath=false --no-pager commit -m test"}
            if case == "read":
                args = {"command": "git --no-pager status --short"}
            elif case == "pull":
                args = {"command": "git pull --ff-only"}
            elif case == "unknown-args":
                args = {"command": ["not-a-command"]}
            elif case == "oversized":
                args["padding"] = "x" * 65536
            elif case == "assignment":
                args = {"command": "$result = git -c core.quotepath=false commit -m test"}
            elif case == "literal-assignment":
                args = {"command": "$result = 'git commit -m test'"}
            elif case == "read-sed":
                args = {"command": "sed -n '1,100p' file.py"}
            elif case == "quoted-parentheses":
                args = {"command": 'Write-Output "' + "(" * 20000 + '"'}
            elif case == "control-block":
                args = {"command": "& { git commit -m test }"}
            elif case == "conditional":
                args = {"command": "if ($true) { Set-Content file value }"}
            elif case == "bash-assignment":
                args = {"command": 'result="$(git commit -m test)"'}
            elif case == "typed-assignment":
                args = {"command": "[string]$result = git commit -m test"}
            elif case == "pipeline-block":
                args = {"command": "1 | % { Set-Content file value }"}
            elif case == "invoke-block":
                args = {"command": "Invoke-Command -ScriptBlock { Set-Content file value }"}
            elif case == "literal-scriptblock":
                args = {"command": "Write-Output 'Invoke-Command -ScriptBlock { Set-Content file value }'"}
            elif case == "read-bracket-path":
                args = {"command": "Get-Content -LiteralPath file[ab]"}
            elif case == "read-type-call":
                args = {"command": "[IO.File]::ReadAllText('file')"}
            elif case == "sed-cluster":
                args = {"command": "sed -sni s/a/b/ file"}
            elif case == "git-output":
                args = {"command": "git diff --output=report.txt"}
            elif case == "dot-write":
                args = {"command": ". Set-Content file value"}
            elif case == "dot-read":
                args = {"command": ". git status --short"}
            elif case == "dot-assignment":
                args = {"command": "$result = . git commit -m test"}
            elif case == "evaluation":
                args = {"command": "Invoke-Expression 'Set-Content file value'"}
            elif case == "module-write":
                args = {"command": r"Microsoft.PowerShell.Management\Set-Content file value"}
            elif case == "module-read":
                args = {"command": r"Microsoft.PowerShell.Management\Get-Content file"}
            elif case == "quoted-evaluation":
                args = {"command": "Write-Output \"Invoke-Expression 'Set-Content file value'\""}
            elif case == "read-select-string":
                args = {"command": "Select-String -Pattern error -Path file"}
            elif case == "read-select-object":
                args = {"command": "Select-Object -Property Name"}
            elif case == "read-expansion":
                args = {"command": "Write-Output ${env:USERPROFILE}"}
            elif case == "read-assignment":
                args = {"command": "$copy = $value"}
            payload.update(toolName="powershell", toolArgs=args)
            if case == "bash-assignment":
                payload["toolName"] = "bash"
            if case == "json-args":
                payload["toolArgs"] = json.dumps(args)
            elif case == "raw-args":
                payload["toolArgs"] = args["command"]
            elif case == "fallback-args":
                payload.update(toolArgs={}, tool_input=args, workingDirectory=payload["cwd"])
        result = subprocess.run(
            [executable, "-NoProfile", "-NonInteractive", "-File", str(fixture["harness"])],
            input=json.dumps(payload), text=True, capture_output=True, timeout=10,
            env=fixture["env"], **no_window_kwargs(),
        )
        assert result.returncode == 0 and not result.stdout, result.stderr
        assert result.stderr.startswith("entry_seconds="), result.stderr
        print(f"{shell}/{case}: {result.stderr.strip()}")
        if case == "missing-discovery":
            assert not fixture["sidecar"].exists()
        else:
            assert json.loads(fixture["sidecar"].read_text())["count"] == 1
        if case in {"old-provider", "missing-discovery", "oversized"}:
            assert not notices and not server.has_recent_hook_demand()
        elif case in {"wrong-generation", "closed"} and not received.wait(2):
            assert not notices
        else:
            assert received.wait(2), f"arrived={bool(notices)}, callback_errors={callback_errors}"
            assert len(notices) == 1
            expected = {
                key: value for key, value in payload.items()
                if key != "toolResult" and not (batch and key == "toolName")
            }
            assert notices[0]["payload"] == expected
            assert notices[0]["kind"] == (
                "mixedToolBatchMutation" if mixed else "shellToolMutation" if shell_event else "nativeToolBatchMutation" if batch else "nativeToolMutation"
            )
        assert callback_errors == []
        writes = case in {"write", "json-args", "raw-args", "fallback-args", "unknown-args", "pull", "assignment", "control-block", "conditional", "bash-assignment", "typed-assignment", "pipeline-block", "invoke-block", "sed-cluster", "git-output", "dot-write", "dot-assignment", "evaluation", "module-write"}
        assert invalidated == (["all"] if (shell_event or mixed) and writes else paths if case in {"structured", "patch", "shell-metadata", "targets"} else [])
        assert server.has_recent_hook_demand() is (writes or case in {
            "structured", "patch", "targets", "reads", "read", "literal-assignment", "read-sed",
            "quoted-parentheses", "shell-metadata",
            "literal-scriptblock",
            "read-bracket-path", "read-type-call",
            "dot-read",
            "module-read", "quoted-evaluation",
            "read-select-string", "read-select-object", "read-expansion", "read-assignment",
        })
    finally:
        release.set()
        if stalled is not None:
            stalled.shutdown()
            stalled.server_close()
            assert stalled_thread is not None
            stalled_thread.join(timeout=2)
            assert not stalled_thread.is_alive()
        server.close()


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.skipif(os.name != "nt", reason="Native Windows shell read consumer")
@pytest.mark.parametrize("shell", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize("case", [
    "accounting", "note-reset", "bind-reminder", "quoted-bind", "distinct-home", "malformed-counter", "disabled", "terminal",
    "mixed-note", "missing-membership", "changed-input", "missing-locator", "wrong-incarnation",
    "wrong-workspace", "missing-discovery", "legacy-facts", "malformed-facts",
    "agenda-expected", "agenda-off", "agenda-present", "agenda-disabled",
])
def test_registered_read_event_needs_no_python_or_resident(prepared_read_event: PreparedReadEvent, shell: str, case: str) -> None:
    from agent_procutil import no_window_kwargs

    executable = shutil.which(shell)
    if not executable:
        pytest.skip(f"{shell} is unavailable")
    fixture = prepared_read_event
    env, payload = fixture["env"], fixture["payload"]
    session, registry = fixture["session"], fixture["registry"]
    sidecar = fixture["sidecar"]

    def invoke(tool: str="view") -> dict[str, Any]:
        event = {**payload, "toolName": tool}
        started = time.monotonic()
        result = subprocess.run(
            [executable, "-NoProfile", "-NonInteractive", "-File", str(fixture["harness"])],
            input=json.dumps(event), text=True, capture_output=True, timeout=10,
            env=env, **no_window_kwargs(),
        )
        elapsed = time.monotonic() - started
        assert result.returncode == 0, result.stderr
        prefix = "entry_seconds="
        assert result.stderr.startswith(prefix) and result.stderr.count("\n") == 1, result.stderr
        entry = float(result.stderr[len(prefix):].strip())
        print(f"{shell}/{case}/{tool}: entry={entry:.4f}s process={elapsed:.4f}s")
        return json.loads(result.stdout) if result.stdout else {}

    if case == "mixed-note":
        from agent_worktrees import tracking
        from test_nudge_status import nudge

        assert invoke() == {}
        assert "T" not in fixture["row"]["status_note_at"]
        text = nudge.decide(
            {**payload, "toolName": "edit"}, env=env, home=fixture["home"],
            tracking_record=("worktree", fixture["tracking_path"]),
        )
        assert "2 tool call(s)" in text
        assert invoke() == {}
        assert json.loads(sidecar.read_text())["count"] == 1
        record = load_record_uncached(fixture["tracking_path"])
        record.status_note_at = "2026-11-05T20:01:00.123+05:30"
        tracking.save_record(record, fixture["tracking_path"])
        saved = load_record_uncached(fixture["tracking_path"])
        row = {**fixture["row"], "status_note_at": saved.status_note_at}
        fixture["runtime"].publish(
            "example", [row], observed_at=2, record_heads=fixture["record_heads"],
        )
        assert nudge.decide(
            {**payload, "toolName": "edit"}, env=env, home=fixture["home"],
            tracking_record=("worktree", fixture["tracking_path"]),
        ) is None
        assert json.loads(sidecar.read_text())["count"] == 1
        assert "2 tool call(s)" in invoke()["additionalContext"]
        return
    if case in {"accounting", "note-reset", "terminal"}:
        assert invoke() == {}
        assert json.loads(sidecar.read_text())["count"] == 1
        if case == "accounting":
            assert "2 tool call(s)" in invoke("rg")["additionalContext"]
            assert json.loads(sidecar.read_text())["count"] == 0
            assert invoke("glob") == {}
            assert json.loads(sidecar.read_text())["count"] == 1
            return
        row = dict(fixture["row"])
        if case == "note-reset":
            row["status_note_at"] = "2026-11-05T20:01:00Z"
        else:
            row["status"] = "completed"
        fixture["runtime"].publish(
            "example", [row], observed_at=2, record_heads=fixture["record_heads"],
        )
        assert invoke() == {}
        assert sidecar.exists() is (case == "note-reset")
        if sidecar.exists():
            assert json.loads(sidecar.read_text())["count"] == 1
        return
    if case in {"bind-reminder", "quoted-bind", "distinct-home", "malformed-counter"}:
        row = {**fixture["row"], "last_session_id": "resumable"}
        heads = {"worktree": {**fixture["record_heads"]["worktree"], "head_session": None}}
        fixture["runtime"].publish("example", [row], observed_at=2, record_heads=heads)
        if case == "malformed-counter":
            sidecar.parent.mkdir(parents=True)
            sidecar.write_text(json.dumps({
                "count": [], "window_start": 1, "seen_note_at": row["status_note_at"],
            }))
        reminder = invoke()["additionalContext"]
        assert "bind-session" in reminder
        if case == "quoted-bind":
            command = next(line.strip() for line in reminder.splitlines() if "agent-worktrees bind-session" in line)
            result = subprocess.run(
                [executable, "-NoProfile", "-NonInteractive", "-Command",
                 "function agent-worktrees { [Console]::Write((ConvertTo-Json -InputObject @($args) -Compress)) }; " + command],
                text=True, capture_output=True, timeout=10, env=env, **no_window_kwargs(),
            )
            assert result.returncode == 0, result.stderr
            assert not result.stderr
            assert json.loads(result.stdout) == [
                "bind-session", "--worktree-dir=" + payload["cwd"],
            ]
            return
        if case == "malformed-counter":
            assert invoke() == {}
            return
        second = invoke()["additionalContext"]
        assert "2 tool call(s)" in second and "bind-session" not in second
        if case == "distinct-home":
            assert json.loads(sidecar.read_text())["count"] == 0
            assert sidecar.parent == fixture["home"] / ".agent-worktrees" / "nudge-state"
            assert not (registry / "nudge-state").exists()
        return
    if case.startswith("agenda-"):
        from test_nudge_status import nudge

        sidecar.parent.mkdir(parents=True, exist_ok=True)
        policy = "off" if case == "agenda-off" else "expected"
        (sidecar.parent / "worktree.agenda-policy.json").write_text(
            json.dumps({"version": 1, "policy": policy, "written_at": 1}),
        )
        if case == "agenda-present":
            (Path(payload["cwd"]) / ".effort-agenda" / "lane").mkdir(parents=True)
        if case == "agenda-disabled":
            env["AGENT_WORKTREES_AGENDA_NUDGE"] = " Off "
        assert invoke() == {}
        agenda_sidecar = sidecar.parent / "worktree.agenda.json"
        assert agenda_sidecar.exists() is (case != "agenda-disabled")
        second = invoke()["additionalContext"]
        assert "2 tool call(s)" in second
        assert (nudge._agenda_nudge_text() in second) is (case == "agenda-expected")
        if case != "agenda-disabled":
            assert json.loads(agenda_sidecar.read_text())["count"] == 0
        return
    if case == "disabled":
        env["AGENT_WORKTREES_NUDGE"] = " OFF "
    elif case == "missing-membership":
        (session / "agent-worktrees" / "managed-session.json").unlink()
    elif case == "changed-input":
        (registry / "projects.yaml").write_text("projects: {}\n")
    elif case in {"missing-locator", "wrong-incarnation", "wrong-workspace"}:
        path = session / "worktree-binding.json"
        binding = json.loads(path.read_text())
        if case == "missing-locator":
            binding.pop("hookFacts")
        elif case == "wrong-incarnation":
            binding["creationNonce"] = "another-incarnation"
        else:
            binding["hookFacts"]["workspace"] = str(registry)
        path.write_text(json.dumps(binding))
    elif case == "missing-discovery":
        (registry / "status-monitor.lock").unlink()
    elif case == "legacy-facts":
        row = dict(fixture["row"])
        fixture["runtime"].publish("example", [row], observed_at=2)
    else:
        fixture["facts"].write_text('{"version":')
    assert invoke() == {}
    assert not sidecar.exists()


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("network")
@pytest.mark.effect("filesystem")
@pytest.mark.skipif(os.name != "nt", reason="Native shared shell/Python counter transaction")
@pytest.mark.parametrize("shell", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize("second_owner", ["shell", "python"])
def test_overlapping_read_and_edit_share_counter_transaction(
    prepared_read_event: PreparedReadEvent, shell: str, second_owner: str,
) -> None:
    from agent_procutil import no_window_kwargs

    executable = shutil.which(shell)
    if not executable:
        pytest.skip(f"{shell} is unavailable")
    fixture = prepared_read_event
    home = fixture["home"]
    first_ready, second_ready, release = [home / name for name in ("first-ready", "second-ready", "release")]
    support = fixture["harness"].parent / "payload" / "scripts" / "hook-facts.ps1"
    def quote(path: Path) -> str:
        return str(path).replace("'", "''")
    with support.open("a", encoding="utf-8") as stream:
        stream.write(
            "\n$script:CounterRead = ${function:Read-PostToolBoundedJson}\n"
            "$script:CounterEnter = ${function:Enter-PostToolCounterLock}\n"
            "function Read-PostToolBoundedJson { param($Path, $Limit)\n"
            f" if ($env:COUNTER_TEST_ROLE -eq 'first' -and $Path -ceq '{quote(fixture['sidecar'])}') {{\n"
            f"  [IO.File]::WriteAllText('{quote(first_ready)}', 'locked')\n"
            "  $clock = [Diagnostics.Stopwatch]::StartNew()\n"
            f"  while (-not [IO.File]::Exists('{quote(release)}')) {{\n"
            "   if ($clock.Elapsed.TotalSeconds -ge 5) { throw 'release not observed' }\n"
            "   [Threading.Thread]::Sleep(5)\n"
            "  }\n }\n & $script:CounterRead $Path $Limit\n}\n"
            "function Enter-PostToolCounterLock { param($Path)\n"
            " if ($env:COUNTER_TEST_ROLE -eq 'second') {\n"
            f"  [IO.File]::WriteAllText('{quote(second_ready)}', 'entering')\n"
            " }\n & $script:CounterEnter $Path\n}\n"
        )
    env = {**fixture["env"], "AGENT_WORKTREES_NUDGE_CALLS": "999"}
    children = []

    def start(command: list[str], role: str) -> subprocess.Popen[str]:
        child = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env={**env, "COUNTER_TEST_ROLE": role}, **no_window_kwargs(),
        )
        children.append(child)
        assert child.stdin is not None
        child.stdin.write(json.dumps(fixture["payload"]))
        child.stdin.close()
        child.stdin = None
        return child

    def wait_for(path: Path) -> None:
        until = time.monotonic() + 5
        while not path.exists():
            assert time.monotonic() < until, f"barrier not reached: {path.name}"
            time.sleep(0.005)

    command = [executable, "-NoProfile", "-NonInteractive", "-File", str(fixture["harness"])]
    try:
        first = start(command, "first")
        wait_for(first_ready)
        if second_owner == "python":
            script = (
                "import importlib.util,json,os,pathlib,sys;"
                f"s=importlib.util.spec_from_file_location('nudge',{str(PLUGIN / 'scripts' / 'nudge_status.py')!r});"
                "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);"
                f"pathlib.Path({str(second_ready)!r}).write_text('entering');"
                f"result=m.decide(json.load(sys.stdin),env=os.environ,home=pathlib.Path({str(home)!r}),"
                f"tracking_record=('worktree',pathlib.Path({str(fixture['tracking_path'])!r})));"
                "assert result is None,result"
            )
            command = [sys.executable, "-c", script]
        second = start(command, "second")
        wait_for(second_ready)
        stdout, stderr = second.communicate(timeout=10)
        assert second.returncode == 0, (stdout, stderr)
        assert not stdout
        assert not fixture["sidecar"].exists()
        release.write_text("continue")
        def finish(child: subprocess.Popen[str]) -> None:
            stdout, stderr = child.communicate(timeout=10)
            assert child.returncode == 0, (stdout, stderr)
            assert not stdout
            assert not stderr or stderr.startswith("entry_seconds="), stderr
        finish(first)
        finish(start(command, "sequential"))
        assert json.loads(fixture["sidecar"].read_text())["count"] == 2
    finally:
        release.touch(exist_ok=True)
        for child in children:
            if child.poll() is None:
                child.terminate()
            child.communicate(timeout=10)


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("network")
@pytest.mark.effect("filesystem")
@pytest.mark.skipif(
    os.environ.get("AGENT_WORKTREES_SHELL_HOOK_INTEGRATION") != "1",
    reason="explicit native shell/daemon integration",
)
def test_real_powershell_roundtrip_and_validation_without_cli_children(tmp_path: Path, admitted_protocol_script: Path) -> None:
    from agent_procutil import no_window_kwargs
    from agent_worktrees.hook_ipc import HookIpcServer

    shell = shutil.which(os.environ.get("AGENT_WORKTREES_TEST_SHELL", "pwsh"))
    shell = shell or shutil.which("powershell")
    if shell is None:
        pytest.skip("PowerShell unavailable in explicit integration venue")
    seen = []
    def decide(kind: str, payload: dict[str, Any], deadline: float | None) -> dict[str, Any]:
        assert payload.pop("_agentWorktrees")["nativePolicy"] == 1
        assert payload.pop("sessionId") == "post-fixture"
        assert payload.pop("cwd") == str(tmp_path)
        seen.append((kind, payload))
        if payload.get("toolName") == "empty":
            return {}
        if payload.get("toolName") == "deny":
            return {"permissionDecision": "deny", "permissionDecisionReason": "policy"}
        if payload.get("toolName") == "manifest":
            return {"additionalContext": payload["text"]}
        return {"additionalContext": "resident"}

    server = HookIpcServer(decide)
    server.start()
    try:
        root = tmp_path / ".agent-worktrees"
        root.mkdir()
        (root / "status-monitor.lock").write_text(
            json.dumps(server.rendezvous()), encoding="utf-8"
        )
        harness = tmp_path / "hook.ps1"
        escaped = str(admitted_protocol_script).replace("'", "''")
        harness.write_text(
            f". '{escaped}'\n"
            "function Get-Command { throw 'a client/CLI child was requested' }\n"
            "Invoke-PostToolHook -Raw '{\"toolName\":\"view\"}'\n"
            "if ($PSVersionTable.PSVersion.Major -lt 6 -and "
            "(Get-Module Microsoft.PowerShell.Utility)) {\n"
            "  throw 'ordinary post-tool JSON loaded the utility module'\n"
            "}\n"
            "Invoke-PostToolHook -Raw '{\"toolName\":\"view\"}'\n"
            "Invoke-PostToolHook -Raw '{\"toolName\":\"empty\"}'\n"
            "$deny = Invoke-ResidentPostTool -Endpoint "
            "(Get-Content (Join-Path $env:USERPROFILE '.agent-worktrees/status-monitor.lock') "
            "-Raw | ConvertFrom-Json | ForEach-Object {"
            "$h=@{}; foreach($p in $_.PSObject.Properties){$h[$p.Name]=$p.Value};$h}) "
            "-PayloadJson '{\"toolName\":\"deny\"}'\n"
            "if (($deny | ConvertFrom-Json).permissionDecision -ne 'deny') { throw 'denial lost' }\n"
            "$bad = @{hook_transport='tcp';hook_endpoint='127.0.0.1:70000';hook_token='x'}\n"
            "if ($null -ne (Invoke-ResidentPostTool $bad '{}')) { throw 'bad port accepted' }\n"
            "$bad.hook_endpoint='example.invalid:80'\n"
            "if ($null -ne (Invoke-ResidentPostTool $bad '{}')) { throw 'remote endpoint accepted' }\n"
            "function Invoke-ResidentPostTool { return $null }\n"
            "Invoke-PostToolHook -Raw '{\"toolName\":\"view\"}'\n"
            "$env:COPILOT_EXTENSIONS_CONTEXT='selected-cell'\n"
            "Invoke-PostToolHook -Raw '{\"toolName\":\"view\"}'\n",
            encoding="utf-8",
        )
        env = os.environ.copy()
        env["USERPROFILE"] = str(tmp_path)
        env["AGENT_HOME"] = str(tmp_path)
        env["COPILOT_AGENT_SESSION_ID"] = "post-fixture"
        env["COPILOT_PROJECT_DIR"] = str(tmp_path)
        env.pop("COPILOT_EXTENSIONS_CONTEXT", None)
        result = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-File", str(harness)],
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
            **no_window_kwargs(),
        )
        assert result.returncode == 0, result.stderr
        assert result.stderr.count("completion is unconfirmed") == 2
        assert result.stdout == (
            '{"additionalContext":"resident"}'
            '{"additionalContext":"resident"}'
        )
        assert seen == [
            ("postToolUse", {"toolName": "view"}),
            ("postToolUse", {"toolName": "view"}),
            ("postToolUse", {"toolName": "empty"}),
            ("postToolUse", {"toolName": "deny"}),
        ]
        bin_dir = root / "bin"
        bin_dir.mkdir()
        shutil.copyfile(SCRIPT, bin_dir / SCRIPT.name)
        for name in ("managed-session.ps1", "hook-facts.ps1"):
            shutil.copyfile(admitted_protocol_script.parent / name, bin_dir / name)
        command = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))[
            "hooks"
        ]["postToolUse"][0]["powershell"]
        manifest_harness = tmp_path / "manifest.ps1"
        manifest_harness.write_text(
            "function Get-Command { throw 'manifest requested a child client' }\n"
            + command,
            encoding="utf-8",
        )
        payload = {"toolName": "manifest", "text": "\u00e9\u4e2d\U0001f680"}
        manifest_result = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-File", str(manifest_harness)],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
            **no_window_kwargs(),
        )
        assert manifest_result.returncode == 0, manifest_result.stderr
        assert manifest_result.stderr == ""
        assert json.loads(manifest_result.stdout) == {"additionalContext": payload["text"]}
        assert seen[-1] == ("postToolUse", payload)
        (bin_dir / SCRIPT.name).unlink()
        (bin_dir / "hook_client.py").write_text(
            "import json,sys\n"
            "payload=json.loads(sys.stdin.buffer.read().decode('utf-8'))\n"
            "sys.stdout.buffer.write(json.dumps(payload,ensure_ascii=False).encode('utf-8'))\n",
            encoding="utf-8",
        )
        python = sys.executable.replace("'", "''")
        manifest_harness.write_text(
            f"function Get-Command {{ [pscustomobject]@{{Source='{python}'}} }}\n" + command,
            encoding="utf-8",
        )
        fallback_result = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-File", str(manifest_harness)],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
            **no_window_kwargs(),
        )
        assert fallback_result.returncode == 0, fallback_result.stderr
        assert "native hook unavailable" in fallback_result.stderr
        assert fallback_result.stdout == ""
    finally:
        server.close()


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("network")
@pytest.mark.effect("filesystem")
@pytest.mark.skipif(
    os.environ.get("AGENT_WORKTREES_SHELL_HOOK_INTEGRATION") != "1",
    reason="explicit native shell/daemon integration",
)
def test_real_shell_json_values_and_legacy_metadata_compatibility(tmp_path: Path, admitted_protocol_script: Path) -> None:
    from agent_procutil import no_window_kwargs
    from agent_worktrees.hook_ipc import HookIpcServer

    shell = shutil.which(os.environ.get("AGENT_WORKTREES_TEST_SHELL", "pwsh"))
    shell = shell or shutil.which("powershell")
    if shell is None:
        pytest.skip("PowerShell unavailable in explicit integration venue")

    values = {
        "array": [{}, [], None, True, False, 42, 1.25, "\u00e9\u4e2d\U0001f680"],
        "integer": 9223372036854775807,
        "iso": "2026-01-02T03:04:05Z",
        "epoch": "/Date(0)/",
        "text": "quote'\"\\\n\t",
    }
    raw_payloads = [
        json.dumps(values),
        '{"__type":null,"value":42}',
        '{"nested":{"__type":null,"value":42}}',
        r'{"epoch":"\/Date(0)\/","offset":"\/Date(0+0500)\/"}',
        '{"small":1e-100,"big":1.234567890123456789e30,'
        '"long":0.12345678901234567890123456789}',
        json.dumps({"nested": {"__type": "ordinary-data", "value": values}}),
    ]
    seen = []

    def decide(kind: str, payload: dict[str, Any], deadline: float | None) -> dict[str, Any]:
        assert payload.pop("_agentWorktrees")["nativePolicy"] == 1
        assert payload.pop("sessionId") == "post-fixture"
        assert payload.pop("cwd") == str(tmp_path)
        seen.append((kind, payload))
        return payload

    server = HookIpcServer(decide)
    server.start()
    try:
        root = tmp_path / ".agent-worktrees"
        root.mkdir()
        (root / "status-monitor.lock").write_text(
            json.dumps(server.rendezvous()), encoding="utf-8"
        )
        harness = tmp_path / "values.ps1"
        escaped = str(admitted_protocol_script).replace("'", "''")
        env = os.environ.copy()
        env["USERPROFILE"] = str(tmp_path)
        env["AGENT_HOME"] = str(tmp_path)
        env["COPILOT_AGENT_SESSION_ID"] = "post-fixture"
        env["COPILOT_PROJECT_DIR"] = str(tmp_path)
        env.pop("COPILOT_EXTENSIONS_CONTEXT", None)
        reference_harness = tmp_path / "legacy-json.ps1"
        expected_requests = []
        for payload in raw_payloads:
            raw = payload.replace("'", "''")
            harness.write_text(
                "$ErrorActionPreference='Stop'\n"
                f". '{escaped}'\n"
                "function Get-Command { throw 'a client/CLI child was requested' }\n"
                f"Invoke-PostToolHook -Raw '{raw}'\n",
                encoding="utf-8",
            )
            reference_harness.write_text(
                "$ErrorActionPreference='Stop'\n"
                "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false,$true)\n"
                f"$request=ConvertFrom-Json -InputObject '{raw}'\n"
                "$wire=ConvertTo-Json -InputObject $request -Depth 100 -Compress\n"
                "[Console]::Out.WriteLine($wire)\n"
                "$reply=ConvertFrom-Json -InputObject $wire\n"
                "[Console]::Out.WriteLine((ConvertTo-Json -InputObject $reply -Depth 100 -Compress))\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                [shell, "-NoProfile", "-NonInteractive", "-File", str(harness)],
                capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
                **no_window_kwargs(),
            )
            assert result.returncode == 0, result.stderr
            assert result.stderr == ""
            legacy = subprocess.run(
                [shell, "-NoProfile", "-NonInteractive", "-File", str(reference_harness)],
                capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
                **no_window_kwargs(),
            )
            assert legacy.returncode == 0, legacy.stderr
            assert legacy.stderr == ""
            expected = [json.loads(line) for line in legacy.stdout.splitlines()]
            assert len(expected) == 2
            assert json.loads(result.stdout) == expected[1], payload
            expected_requests.append(("postToolUse", expected[0]))
        assert seen == expected_requests
    finally:
        server.close()


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("network")
@pytest.mark.effect("filesystem")
@pytest.mark.skipif(os.name != "nt", reason="native Windows tool-hook path")
def test_native_tool_hook_requests_ensure_for_absent_resident(
    tmp_path: Path, admitted_protocol_script: Path,
) -> None:
    from agent_procutil import no_window_kwargs

    shell = shutil.which("powershell") or shutil.which("pwsh")
    if shell is None:
        pytest.skip("PowerShell unavailable")
    root = tmp_path / ".agent-worktrees"
    root.mkdir()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    stale = json.dumps({
        "hook_transport": "tcp", "hook_endpoint": f"127.0.0.1:{port}", "hook_token": "fixture",
        "hook_generation": "fixture-generation", "hook_capabilities": ["native-tool-policy-v1"],
    }).replace("'", "''")
    escaped = str(admitted_protocol_script).replace("'", "''")
    marker = str(root / "status-monitor-ensure.requested").replace("'", "''")
    lock = str(root / "status-monitor.lock").replace("'", "''")
    slot_python = root / "versions" / "1.0.0" / "Scripts" / "python.exe"
    contract = root / "versions" / "1.0.0" / "Lib/site-packages/agent_worktrees/_runtime_assets/scripts"
    contract.mkdir(parents=True)
    (contract / "hook-runtime-contract.json").write_text(json.dumps({
        "schema": "agent-worktrees.hook-runtime", "version": 1, "capabilities": ["resident-ensure-v1"],
    }), encoding="utf-8")
    harness = tmp_path / "ensure.ps1"
    harness.write_text(
        f". '{str(admitted_protocol_script.with_name('managed-session.ps1')).replace(chr(39), chr(39) * 2)}'\n"
        f". '{escaped}'\n"
        "$script:launches = [Collections.Generic.List[string]]::new()\n"
        "$script:python = 'C:\\elsewhere\\python.exe'\n"
        "$script:startFails = $false\n"
        "function Get-ManagedWorktreesPython { $script:python }\n"
        "function Start-SelectedResidentEnsure { param([string]$Python, [string]$Arguments)\n"
        "  if ($script:startFails) { throw 'start failed' }\n"
        "  $script:launches.Add('\"' + $Python + '\" ' + $Arguments) }\n"
        "function Invoke-Case([string]$Kind = 'preToolUse') {\n"
        "  try { $null = Invoke-SelectedResidentToolHook -Kind $Kind -Raw '{}' } catch {}\n"
        "  $script:launches.Count }\n"
        "$foreign = Invoke-Case\n"
        f"$script:python = '{str(slot_python).replace(chr(39), chr(39) * 2)}'\n"
        "$post = Invoke-Case 'postToolUse'\n"
        "$missing = Invoke-Case\n"
        f"[IO.File]::WriteAllText('{marker}', '')\n"
        "$limited = Invoke-Case\n"
        f"[IO.File]::Delete('{marker}')\n"
        f"[IO.File]::WriteAllText('{lock}', '{stale}')\n"
        "$stale = Invoke-Case\n"
        f"[IO.File]::Delete('{marker}')\n"
        "$script:startFails = $true\n"
        "$null = Invoke-Case\n"
        f"$failedThrottled = [IO.File]::Exists('{marker}')\n"
        "[Console]::Out.Write((ConvertTo-Json @{foreign=$foreign; post=$post; missing=$missing;"
        " limited=$limited; stale=$stale; failedThrottled=$failedThrottled;"
        " commands=@($script:launches)} -Compress))\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["USERPROFILE"] = str(tmp_path)
    env["AGENT_HOME"] = str(tmp_path)
    env.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", str(harness)],
        capture_output=True, text=True, env=env, timeout=30, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    # Only pre-tool events ask, only the selected slot's declared runtime, once per interval.
    assert (observed["foreign"], observed["post"], observed["missing"], observed["limited"],
            observed["stale"], observed["failedThrottled"]) == (0, 0, 1, 1, 2, True)
    client = admitted_protocol_script.with_name("hook_client.py")
    for command in observed["commands"]:
        assert command.startswith(f'"{slot_python}" -I -S -B ')
        assert command.endswith(f'"{client}" residentEnsure "{root}"')


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.skipif(os.name != "nt", reason="native Windows tool-hook path")
def test_native_ensure_request_returns_without_waiting(tmp_path: Path, admitted_protocol_script: Path) -> None:
    from agent_procutil import no_window_kwargs

    shell = shutil.which("powershell") or shutil.which("pwsh")
    if shell is None:
        pytest.skip("PowerShell unavailable")
    done = tmp_path / "done.txt"
    child = tmp_path / "child.py"
    child.write_text(f"import time\ntime.sleep(3)\nopen({str(done)!r}, 'w').write('x')\n", encoding="utf-8")
    harness = tmp_path / "start.ps1"
    harness.write_text(
        f". '{str(admitted_protocol_script).replace(chr(39), chr(39) * 2)}'\n"
        "$timer = [Diagnostics.Stopwatch]::StartNew()\n"
        f"Start-SelectedResidentEnsure -Python '{sys.executable}' -Arguments '\"{child}\"'\n"
        f"[Console]::Out.Write(($timer.Elapsed.TotalSeconds -lt 2) -and -not [IO.File]::Exists('{done}'))\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", str(harness)],
        capture_output=True, text=True, timeout=30, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    # The hook returned at once and its output carries nothing from the request.
    assert result.stdout == "True"
    deadline = time.monotonic() + 15
    while not done.exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    assert done.exists()  # the request still ran to completion on its own


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("network")
@pytest.mark.effect("filesystem")
@pytest.mark.skipif(
    os.environ.get("AGENT_WORKTREES_SHELL_HOOK_INTEGRATION") != "1",
    reason="explicit native shell/daemon integration",
)
def test_real_shell_rejects_invalid_or_unbounded_responses(tmp_path: Path, admitted_protocol_script: Path) -> None:
    from agent_procutil import no_window_kwargs

    shell = shutil.which(os.environ.get("AGENT_WORKTREES_TEST_SHELL", "pwsh"))
    shell = shell or shutil.which("powershell")
    if shell is None:
        pytest.skip("PowerShell unavailable in explicit integration venue")

    requests = []

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            request = json.loads(self.rfile.readline())
            mode = request["payload"]["mode"]
            requests.append(mode)
            capabilities = b'"capabilities":["native-tool-policy-v1"],'
            responses = {
                "version": b'{"version":2,' + capabilities + b'"result":{}}\n',
                "fallback": b'{"version":1,' + capabilities + b'"fallback":true}\n',
                "shape": b'{"version":1,' + capabilities + b'"result":[]}\n',
                "malformed": b'{"version":1,' + capabilities + b'"result":{bad}}\n',
                "oversized": b"x" * 65536 + b"\n",
                "unterminated": b'{"version":1,' + capabilities + b'"result":{}}',
            }
            if mode == "timeout":
                time.sleep(0.8)
                return
            self.wfile.write(responses[mode])

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        harness = tmp_path / "responses.ps1"
        root = tmp_path / ".agent-worktrees"
        root.mkdir()
        (root / "status-monitor.lock").write_text(json.dumps({
            "hook_transport": "tcp",
            "hook_endpoint": f"127.0.0.1:{server.server_address[1]}",
            "hook_token": "fixture",
            "hook_generation": "fixture-generation",
            "hook_capabilities": ["native-tool-policy-v1"],
        }), encoding="utf-8")
        escaped = str(admitted_protocol_script).replace("'", "''")
        harness.write_text(
            f". '{escaped}'\n"
            f"$endpoint=@{{hook_transport='tcp';hook_endpoint='127.0.0.1:{server.server_address[1]}';"
            "hook_token='fixture';hook_generation='fixture-generation';hook_capabilities=@('native-tool-policy-v1')}\n"
            "foreach($mode in @('version','fallback','shape','oversized','unterminated')) {\n"
            "  $payload=ConvertTo-Json @{mode=$mode} -Compress\n"
            "  if($null -ne (Invoke-ResidentPostTool $endpoint $payload)){throw \"$mode accepted\"}\n"
            "}\n"
            "$timer=[Diagnostics.Stopwatch]::StartNew()\n"
            "try { $null=Invoke-ResidentPostTool $endpoint '{\"mode\":\"timeout\"}' } catch [IO.IOException] {}\n"
            "if($timer.Elapsed.TotalSeconds -gt 2){throw 'unbounded response wait'}\n"
            "function Get-Command { throw 'Python fallback requested' }\n"
            "Invoke-PostToolHook -Raw '{\"mode\":\"malformed\"}'\n"
            "$endpoint.installReceipt='another-cell'\n"
            "if($null -ne (Invoke-ResidentPostTool $endpoint '{}')){throw 'foreign cell accepted'}\n",
            encoding="utf-8",
        )
        env = os.environ.copy()
        env["USERPROFILE"] = str(tmp_path)
        env["AGENT_HOME"] = str(tmp_path)
        env.pop("COPILOT_EXTENSIONS_CONTEXT", None)
        result = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-File", str(harness)],
            capture_output=True, text=True, env=env, timeout=15, **no_window_kwargs(),
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == ""
        assert result.stderr == (
            "agent-worktrees postToolUse: selected native resident unavailable; advisory/accounting completion is unconfirmed; no local fallback or retry was run\n"
        )
        assert requests.count("malformed") == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.portfolio_tier("T2")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.parametrize("layout", ["legacy", "current"])
def test_prepared_agenda_helpers_mirror_python_policy_lane_and_window(tmp_path: Path, layout: str) -> None:
    from agent_procutil import no_window_kwargs
    from test_nudge_status import nudge

    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell is None:
        pytest.skip("PowerShell is unavailable")
    state, project, workspace = tmp_path / "state", tmp_path / "project", tmp_path / "workspace"
    for path in (state, project, workspace):
        path.mkdir()
    script = """
$ErrorActionPreference = 'Stop'
. $env:TEST_MANAGED_SCRIPT
. $env:TEST_FACTS_SCRIPT
function Get-PreparedWorktreesPath { param($Path) return $Path }
$results = [Collections.Generic.List[object]]::new()
function Probe { param([string]$Name)
    $results.Add(@{ name = $Name; reminder = (Get-PostToolAgendaReminder $env:TEST_STATE 'wt' $env:TEST_PROJECT $env:TEST_WORKSPACE) })
}
Probe 'missing-record'
[IO.File]::WriteAllText([IO.Path]::Combine($env:TEST_STATE, 'wt.agenda-policy.json'), '{"version":1,"policy":"off","written_at":1}')
Probe 'off'
[IO.File]::WriteAllText([IO.Path]::Combine($env:TEST_STATE, 'wt.agenda-policy.json'), '{"version":2,"policy":"expected","written_at":1}')
Probe 'wrong-version'
[IO.File]::WriteAllText([IO.Path]::Combine($env:TEST_STATE, 'wt.agenda-policy.json'), '{"version":1,"policy":"expected","written_at":1}')
Probe 'expected'
$descriptor = $env:TEST_DESCRIPTOR_HOME
[void][IO.Directory]::CreateDirectory($descriptor)
[IO.File]::WriteAllText([IO.Path]::Combine($descriptor, 'descriptor.json'), '{"placements":[{"domain":"other"},{"domain":"agendas"}]}')
Probe 'managed-placement'
[IO.File]::WriteAllText([IO.Path]::Combine($descriptor, 'descriptor.json'), '{"placements":"agendas"}')
Probe 'malformed-descriptor'
[IO.File]::Delete([IO.Path]::Combine($descriptor, 'descriptor.json'))
[void][IO.Directory]::CreateDirectory([IO.Path]::Combine($env:TEST_WORKSPACE, '.effort-agenda'))
Probe 'empty-home'
[void][IO.Directory]::CreateDirectory([IO.Path]::Combine($env:TEST_WORKSPACE, '.effort-agenda', 'lane'))
Probe 'local-lane'
$env:AGENT_WORKTREES_NUDGE_CALLS = '3'
$env:AGENT_WORKTREES_NUDGE_MINUTES = '999'
$ticks = @((Update-PostToolAgendaWindow $env:TEST_STATE 'wt' 100.0), (Update-PostToolAgendaWindow $env:TEST_STATE 'wt' 101.0),
    (Update-PostToolAgendaWindow $env:TEST_STATE 'wt' 102.0), (Update-PostToolAgendaWindow $env:TEST_STATE 'wt' 103.0))
$env:AGENT_WORKTREES_NUDGE_MINUTES = '1'
$ticks += Update-PostToolAgendaWindow $env:TEST_STATE 'wt' 200.0
$env:AGENT_WORKTREES_AGENDA_NUDGE = ' OFF '
$ticks += Update-PostToolAgendaWindow $env:TEST_STATE 'wt' 300.0
[Console]::Write((ConvertTo-Json -InputObject @{ results = $results; ticks = $ticks } -Compress -Depth 4))
"""
    env = dict(
        os.environ, TEST_FACTS_SCRIPT=str(PLUGIN / "scripts" / "hook-facts.ps1"),
        TEST_MANAGED_SCRIPT=str(PLUGIN / "scripts" / "managed-session.ps1"),
        TEST_STATE=str(state), TEST_PROJECT=str(project), TEST_WORKSPACE=str(workspace),
        TEST_DESCRIPTOR_HOME=str(
            project / "worktree-state" / "wt" if layout == "legacy"
            else project / "worktrees" / "wt" / "worktree-data"
        ),
    )
    env.pop("AGENT_WORKTREES_AGENDA_NUDGE", None)
    response = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=10, env=env, **no_window_kwargs(),
    )
    assert response.returncode == 0, response.stderr
    output = json.loads(response.stdout)
    reminders = {item["name"]: item["reminder"] for item in output["results"]}
    text = nudge._agenda_nudge_text()
    assert reminders == {
        "missing-record": None, "off": None, "wrong-version": None, "expected": text,
        "managed-placement": None, "malformed-descriptor": None, "empty-home": text,
        "local-lane": None,
    }
    assert output["ticks"] == [False, False, True, False, True, False]
    assert json.loads((state / "wt.agenda.json").read_text()) == {"count": 0, "window_start": 200.0}
