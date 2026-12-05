"""Declarative standby delivery, not a runtime scheduler or model evaluation."""
from __future__ import annotations

import json
from pathlib import Path
import shutil

import pytest

from rule_contract import normalized_rule_body, read_rule_body
from test_multi_agent_rules_of_engagement import _projection_source

import instruction_projections as projections  # sys.path set by the import above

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
    ):
        assert required in text, required


def test_standby_needs_no_runtime_or_consumer_copy_and_activates_no_hold(tmp_path: Path) -> None:
    # The rule is static plugin content: no hook, script or service has to run
    # for it to load, which is what keeps it usable while core tools are down.
    payload = tmp_path / "payload"
    shutil.copytree(
        PLUGIN, payload,
        ignore=shutil.ignore_patterns("tests", "__pycache__", ".pytest_cache"),
    )
    adopter = tmp_path / "adopter"
    adopter.mkdir()
    result = projections.sync_repository(adopter, [_projection_source(payload)])
    assert result.blocking == 0, result.findings
    assert (payload / "rules" / f"{RULE_ID}.mdc").is_file()
    assert not (
        adopter / ".github/instructions/agent-conduct-guidance/maintenance-standby.instructions.md"
    ).exists()
    assert not (adopter / ".copilot-extensions/maintenance.json").exists()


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
