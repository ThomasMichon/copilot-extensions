"""Contract test for the secret-masking-fallback always-applied plugin rule."""

from __future__ import annotations

from pathlib import Path

import pytest

from rule_contract import FORBIDDEN_LIVE_STATE, read_rule_body

pytestmark = pytest.mark.guard

_PLUGIN = Path(__file__).resolve().parents[1]


def test_ships_as_always_applied_plugin_rule() -> None:
    body = read_rule_body("secret-masking-fallback")
    assert "avoiding-secret-pattern-masking" in body
    assert "[owner: agent-conduct-guidance]" in body
    # Never a literal six-asterisk masked run -- the whole point of this
    # rule is to describe the masking hazard without reproducing the exact
    # trigger shape that causes it.
    assert ("*" * 6) not in body
    # No live/session/host state -- shipped rules never interpolate.
    for forbidden in FORBIDDEN_LIVE_STATE:
        assert forbidden not in body


def test_skill_doc_never_reproduces_the_masked_placeholder() -> None:
    skill = _PLUGIN / "skills" / "avoiding-secret-pattern-masking" / "SKILL.md"
    content = skill.read_bytes()
    assert content.startswith(b"---\nname: avoiding-secret-pattern-masking\n")
    assert (b"*" * 6) not in content
