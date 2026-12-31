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


def _matcher(event: str) -> str:
    hooks = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    matchers = [entry.get("matcher") for entry in hooks[event]]
    assert all(isinstance(value, str) and value for value in matchers)
    names = [name for matcher in matchers for name in matcher.split("|")]
    assert len(names) == len(set(names)), f"{event} must evaluate each tool exactly once"
    return "|".join(matchers)


@pytest.mark.parametrize("event", EVENTS)
def test_tool_hook_matcher_selects_exactly_the_guarded_tools(event: str) -> None:
    matcher = _matcher(event)
    guarded = _guarded_tools()
    # A plain alternation of literal names keeps the selection auditable.
    names = matcher.split("|")
    assert all(name == re.escape(name) for name in names)
    assert set(names) == guarded
    assert all(re.fullmatch(matcher, tool) for tool in guarded)


@pytest.mark.parametrize("event", EVENTS)
def test_tool_hook_matcher_covers_post_tool_mutation_tools(event: str) -> None:
    matcher = _matcher(event)
    for tool in cli._HOOK_WRITE_TOOLS | cli._HOOK_SHELL_TOOLS:
        assert re.fullmatch(matcher, tool), tool


@pytest.mark.parametrize("event", EVENTS)
@pytest.mark.parametrize("tool", READ_ONLY_TOOLS)
def test_read_only_tools_do_not_spawn_tool_hooks(event: str, tool: str) -> None:
    assert re.fullmatch(_matcher(event), tool) is None


@pytest.mark.parametrize("event", EVENTS)
def test_windows_exec_entry_never_selects_cross_platform_tools(event: str) -> None:
    hooks = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    (entry,) = [entry for entry in hooks[event] if "exec" in entry]
    assert set(entry["matcher"].split("|")) == {"powershell", "pwsh"}
    assert not ({"bash", "powershell", "command", "windows", "linux", "osx"} & entry.keys())
