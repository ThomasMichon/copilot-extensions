"""Contract test for the scratch-space-fallback always-applied plugin rule."""

from __future__ import annotations

from pathlib import Path

import pytest

from rule_contract import FORBIDDEN_LIVE_STATE, read_rule_body

pytestmark = pytest.mark.guard

_PLUGIN = Path(__file__).resolve().parents[1]
_SKILL = _PLUGIN / "skills" / "using-scratch-space" / "SKILL.md"
_LIFECYCLE = _PLUGIN / "docs" / "artifact-lifecycle.md"


def test_ships_as_always_applied_plugin_rule() -> None:
    body = read_rule_body("scratch-space-fallback")
    assert "using-scratch-space" in body
    assert "[owner: agent-conduct-guidance]" in body
    assert "timestamp" in body.lower()
    # No live/session/host state, and no hardcoded path for any operator or
    # machine -- the resolution order is the portable part, not a literal.
    for forbidden in FORBIDDEN_LIVE_STATE:
        assert forbidden not in body


def test_scratch_guidance_requires_attributable_task_folders() -> None:
    template = read_rule_body("scratch-space-fallback")
    skill = _SKILL.read_text(encoding="utf-8")
    assert "worktree-stamped" in template
    assert "<owner-stamp>-<task-slug>-<YYYYMMDD-HHMMSS>" in skill
    for content in (template, skill):
        content = " ".join(content.split())
        assert "scratch-owner.json" in content
        assert "retention" in content
        assert "per-invocation" in content
        assert "global settings" in content
        assert "framework-owned artifacts" in content


def test_scratch_breadcrumb_does_not_replace_release_or_confirmation() -> None:
    template = read_rule_body("scratch-space-fallback")
    skill = _SKILL.read_text(encoding="utf-8")
    assert "not a lease or deletion permission" in template
    assert "not a lease, permission grant" in skill
    for content in (template, skill):
        assert "existing owner" in content
        assert "deletion-confirmation policy" in content
    assert "If custody is unknown" in skill


def test_prohibits_disorganized_worktree_notes_and_routes_homes() -> None:
    template = " ".join(read_rule_body("scratch-space-fallback").split())
    skill = " ".join(_SKILL.read_text(encoding="utf-8").split())
    lifecycle = " ".join(_LIFECYCLE.read_text(encoding="utf-8").split())
    for content in (template, skill, lifecycle):
        assert "disorganized ad hoc `notes/`" in content or "disorganized `notes/`" in content
        assert "finalize" in content
        assert "timestamped folder" in content
        assert "journal/" in content
        assert "session_artifacts" in content
        assert "files/" in content
        assert "prompt copies" in content

