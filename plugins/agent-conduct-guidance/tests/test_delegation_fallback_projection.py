"""Ambient rules and skill discovery omit arbitrary delegation policy."""

from pathlib import Path
import sys

PLUGIN = Path(__file__).resolve().parents[1]
SCRIPTS = PLUGIN.parent / "customizing-copilot/skills/reviewing-customizations/scripts"
sys.path.insert(0, str(SCRIPTS))
import scan_skills  # noqa: E402
from rule_contract import read_rule_body  # noqa: E402


def test_ambient_rules_keep_scoped_modules_without_delegation_policy() -> None:
    # Every ambient module ships as an always-applied plugin rule.
    rule_ids = {path.stem for path in (PLUGIN / "rules").glob("*.mdc")}
    assert rule_ids == {
        "charter-boundary", "useful-autonomy", "question-framing", "maintenance-standby", "elevation-fallback",
        "multi-agent-rules-of-engagement", "process-hygiene-fallback",
        "scratch-space-fallback", "secret-masking-fallback", "blocker-review-fallback",
    }
    for rule_id in rule_ids:
        body = read_rule_body(rule_id)
        assert "delegating-work" not in body


def test_assignment_discovery_is_explicit_not_generic_research_or_model_choice() -> None:
    parsed = scan_skills.split_frontmatter(
        (PLUGIN / "skills/delegating-work/SKILL.md").read_text(encoding="utf-8"),
    )
    assert parsed is not None
    frontmatter, body = parsed
    assert scan_skills.extract_triggers(frontmatter) == [
        "prepare a delegate assignment", "write a bounded sub-agent prompt",
    ]
    description = scan_skills.get_field_block(frontmatter, "description")
    assert "Ordinary requests to delegate or execute tasks do not select this skill." in description
    assert "Ordinary requests to delegate or execute tasks do not\nselect it." in body
    assert "do not\ncreate child agents unless" in body
    assert "Never delegate back to the same agent type" in body
    assert "own managed worktree" in body
    assert "worker-evidence-and-readiness.md" in body
