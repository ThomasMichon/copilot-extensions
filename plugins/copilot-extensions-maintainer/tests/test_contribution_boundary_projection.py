"""Contract test for the contribution-boundary always-applied plugin rule."""

from __future__ import annotations

from pathlib import Path

_PLUGIN = Path(__file__).resolve().parents[1]
_DECLARATION = _PLUGIN / "instruction-projections.json"
_RULE = _PLUGIN / "rules" / "contribution-boundary.mdc"


def _rule_body(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\ndescription: '")
    assert "\nalwaysApply: true\n---\n" in text
    assert "](" not in text
    return text.split("\n---\n", 1)[1]


def test_rule_replaces_the_projection_declaration() -> None:
    assert not _DECLARATION.exists()
    assert not (_PLUGIN / "instructions" / "contribution-boundary.instructions.md").exists()
    assert _RULE.is_file()


def test_rule_is_reviewable_static_fallback() -> None:
    content = _rule_body(_RULE)
    assert "contributing-to-copilot-extensions" in content
    assert "[owner: copilot-extensions-maintainer]" in content
    assert "organization-neutral" in content
    assert "explicitly adopted suite infrastructure-maintainer source-repair extension" in content
    assert "diagnosis-through-consumer-verification loop" in content
    # No live/session/host state, and no resolved filesystem path to the
    # reference doc -- the additionalContext contributor embeds a literal
    # path, which is exactly what a checked-in static fallback must avoid.
    for forbidden in (
        "COPILOT_AGENT_SESSION_ID",
        "session-state",
        "C:\\",
        "/home/",
        "references/contribution-ground-rules.md",
    ):
        assert forbidden not in content
