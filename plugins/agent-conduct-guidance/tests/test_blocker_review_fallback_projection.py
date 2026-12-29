"""Contract test for the blocker-review-fallback always-applied plugin rule."""

from __future__ import annotations

from pathlib import Path

import pytest

from rule_contract import FORBIDDEN_LIVE_STATE, read_rule_body

pytestmark = pytest.mark.guard

_PLUGIN = Path(__file__).resolve().parents[1]
_SKILL = _PLUGIN / "skills" / "reviewing-blockers-skeptically" / "SKILL.md"


def test_ships_as_always_applied_plugin_rule() -> None:
    body = read_rule_body("blocker-review-fallback")
    assert "reviewing-blockers-skeptically" in body
    assert "[owner: agent-conduct-guidance]" in body
    # The skeptical pass must never erode a real hard stop.
    assert "hard stops" in body
    # No live/session/host state -- shipped rules never interpolate.
    for forbidden in FORBIDDEN_LIVE_STATE:
        assert forbidden not in body


def test_skill_keeps_hard_stops_and_negative_scope() -> None:
    content = _SKILL.read_text(encoding="utf-8")
    assert content.startswith("---\nname: reviewing-blockers-skeptically\n")
    frontmatter = content.split("---", 2)[1]
    assert "never bypass hard safety, policy, or access denials" in frontmatter
    assert "Hard stops end the attempt now" in content
