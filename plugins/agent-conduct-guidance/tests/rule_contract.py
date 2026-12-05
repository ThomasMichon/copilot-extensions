"""Shared shape checks for this plugin's always-applied Copilot CLI rules."""

from __future__ import annotations

import json
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
RULES = PLUGIN / "rules"
MAX_BODY_BYTES = 4096
FORBIDDEN_LIVE_STATE = ("COPILOT_AGENT_SESSION_ID", "session-state", "C:\\", "/home/")


def rule_path(rule_id: str) -> Path:
    return RULES / f"{rule_id}.mdc"


def declared_projection_ids() -> set[str]:
    declaration = PLUGIN / "instruction-projections.json"
    if not declaration.is_file():
        return set()
    data = json.loads(declaration.read_text(encoding="utf-8"))
    return {str(entry["id"]) for entry in data["projections"]}


def read_rule_body(rule_id: str) -> str:
    """Assert ``rules/<id>.mdc`` is a bounded always-on rule and return its body."""
    path = rule_path(rule_id)
    content = path.read_text(encoding="utf-8")
    assert content.startswith("---\ndescription: '"), path
    _, frontmatter, body = content.split("---\n", 2)
    keys = [line.split(":", 1)[0] for line in frontmatter.splitlines() if line.strip()]
    assert keys == ["description", "alwaysApply"], path
    assert "\nalwaysApply: true\n" in f"\n{frontmatter}", path
    assert body.strip(), path
    assert "](" not in body, path
    assert len(body.encode("utf-8")) <= MAX_BODY_BYTES, path
    assert rule_id not in declared_projection_ids(), rule_id
    assert not (PLUGIN / "instructions" / f"{rule_id}.instructions.md").exists()
    return body


def normalized_rule_body(rule_id: str) -> str:
    return " ".join(read_rule_body(rule_id).split())
