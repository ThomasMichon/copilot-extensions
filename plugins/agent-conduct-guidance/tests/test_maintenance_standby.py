"""Declarative standby delivery, not a runtime scheduler or model evaluation."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from rule_contract import normalized_rule_body, read_rule_body

pytestmark = pytest.mark.guard
PLUGIN = Path(__file__).resolve().parents[1]
RULE_ID = "maintenance-standby"


def test_always_applied_rule_contains_the_complete_bounded_standby_policy() -> None:
    text = normalized_rule_body(RULE_ID)
    for required in (
        "[owner: agent-conduct-guidance]", "~/.copilot-extensions/maintenance.json",
        "current OS user's home", "ownerSessionId", "your own durable Copilot session ID",
        "startedAt", "sit tight", "exactly one native", "**30 minutes**",
        'status: "complete"', "outstanding obligations", "never shell commands",
        "native scheduled prompts are unavailable", "not an all-clear",
        "do not label a failure intentional maintenance",
        "native filesystem tools",
        "reread and report changes",
        "stay paused and keep polling on failure",
    ):
        assert required in text, required


def test_standby_is_static_plugin_content_without_a_shipped_notice() -> None:
    # The rule is static plugin content: no hook, script or service has to run
    # for it to load, which is what keeps it usable while core tools are down.
    assert (PLUGIN / "rules" / f"{RULE_ID}.mdc").is_file()
    assert not (PLUGIN / ".copilot-extensions/maintenance.json").exists()


def test_notice_example_and_rule_are_inert_and_organization_neutral() -> None:
    example = json.loads((PLUGIN / "examples/maintenance.json").read_text(encoding="utf-8"))
    assert example == {
        "version": 1, "status": "active", "ownerSessionId": "<durable-copilot-session-id>",
        "summary": "Supporting agent tools are intentionally unavailable during maintenance.",
        "startedAt": "2026-01-01T00:00:00Z", "updatedAt": "2026-01-01T00:00:00Z",
    }
    manifest = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["runtimeScope"] == "none"
    assert not any(manifest.get(key) for key in ("hooks", "mcpServers", "commands"))
    content = read_rule_body(RULE_ID)
    assert content.isascii()
    for forbidden in ("C:\\", "/home/", "COPILOT_AGENT_SESSION_ID", "session-state/"):
        assert forbidden not in content
