"""The tool hooks' ``matcher`` must select exactly the tools the guards evaluate.

Copilot CLI full-matches ``matcher`` against each tool name before it spawns a
command hook, so an unselected tool costs no process and no monitor round-trip.
This keeps that selection equal to the pre-tool guards' write/shell tool sets
and a superset of the post-tool mutation sets, so narrowing the hook never
drops a policy decision or a mutation invalidation.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from types import ModuleType

import pytest

from agent_worktrees import __main__ as cli

PLUGIN = Path(__file__).resolve().parents[1]
GUARDS = ("statelessness_guard", "cross_repo_guard", "anchor_write_guard", "pr_supersede_guard")
EVENTS = ("preToolUse", "postToolUse")
READ_ONLY_TOOLS = (
    "view", "grep", "rg", "glob", "sql", "read_bash", "read_powershell", "list_bash",
    "list_powershell", "session_artifacts", "read_agent", "list_agents", "task", "skill",
    "web_fetch", "report_intent", "ask_user",
)


def _guard(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"matcher_{name}", PLUGIN / "scripts" / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _guarded_tools() -> set[str]:
    tools: set[str] = set()
    for name in GUARDS:
        guard = _guard(name)
        tools |= set(getattr(guard, "WRITE_TOOLS", ())) | set(guard.SHELL_TOOLS)
    return tools


def _entries(event: str) -> list[dict]:
    hooks = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    for entry in hooks[event]:
        matcher = entry.get("matcher")
        assert isinstance(matcher, str) and matcher, f"{event} must declare a tool matcher"
    return hooks[event]


def _matching(event: str, tool: str) -> list[dict]:
    return [entry for entry in _entries(event) if re.fullmatch(entry["matcher"], tool)]


@pytest.mark.parametrize("event", EVENTS)
def test_tool_hook_matchers_select_exactly_the_guarded_tools_once(event: str) -> None:
    guarded = _guarded_tools()
    # Plain alternations of literal names keep the selection auditable.
    names = [name for entry in _entries(event) for name in entry["matcher"].split("|")]
    assert all(name == re.escape(name) for name in names)
    assert len(names) == len(set(names))
    assert set(names) == guarded
    assert all(len(_matching(event, tool)) == 1 for tool in guarded)


@pytest.mark.parametrize("event", EVENTS)
def test_tool_hook_matchers_cover_post_tool_mutation_tools(event: str) -> None:
    for tool in cli._HOOK_WRITE_TOOLS | cli._HOOK_SHELL_TOOLS:
        assert _matching(event, tool), tool


@pytest.mark.parametrize("event", EVENTS)
@pytest.mark.parametrize("tool", ("powershell", "pwsh"))
def test_windows_shell_tools_use_the_exec_launcher(event: str, tool: str) -> None:
    (entry,) = _matching(event, tool)
    assert entry["exec"] == "cmd.exe"
    assert entry["args"] == ["/d", "/c", "${PLUGIN_ROOT}/scripts/tool-hook-exec.cmd", event]
    assert "bash" not in entry and "powershell" not in entry
    assert (PLUGIN / "scripts" / "tool-hook-exec.cmd").is_file()


@pytest.mark.parametrize("event", EVENTS)
@pytest.mark.parametrize("tool", READ_ONLY_TOOLS)
def test_read_only_tools_do_not_spawn_tool_hooks(event: str, tool: str) -> None:
    assert _matching(event, tool) == []
