"""Contract test for the process-hygiene-fallback always-applied plugin rule."""

from __future__ import annotations

from rule_contract import FORBIDDEN_LIVE_STATE, read_rule_body


def test_ships_as_always_applied_plugin_rule() -> None:
    body = read_rule_body("process-hygiene-fallback")
    assert "spawning-headless-processes" in body
    assert "[owner: agent-conduct-guidance]" in body
    assert "CREATE_NO_WINDOW" in body
    # No live/session/host state -- shipped rules never interpolate.
    for forbidden in FORBIDDEN_LIVE_STATE:
        assert forbidden not in body