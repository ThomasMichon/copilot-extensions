"""Question-framing contracts: decision-scoped options, not reinterpretation of answers."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.guard

_PLUGIN = Path(__file__).resolve().parents[1]
_SKILL = _PLUGIN / "skills/using-standing-authority/SKILL.md"
_DECISION = _SKILL.parent / "references/decision-preparation.md"
_TESTS = Path(__file__).resolve().parent
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))
from rule_contract import normalized_rule_body, read_rule_body  # noqa: E402


def _normalized(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


def test_question_framing_ships_as_a_bounded_owned_rule() -> None:
    body = read_rule_body("question-framing")
    assert "[owner: agent-conduct-guidance]" in body
    assert "using-standing-authority" in body


@pytest.mark.parametrize("clause", [
    "write options at decision or operation-class scope, not the narrowest next step",
    '`"exact"`, `"one"`, `"only"`, `"single"`, `"just"`, `"read-only"`, `"this time"`, `"once"`, '
    "revision pins, expiries/time windows",
    "to option labels, recommendations, defaults, peer steers, or sub-agent delegations",
    "State concrete risk inline beside the broader option",
    "the broadest choice completing the goal within requested authority",
    "retries after reviewed fixes, rebases, regeneration, re-review, later class runs",
    "Offer a standing/class-level option",
    "never offer only narrow options",
    "This fixes framing, not answer reading",
    "a narrower option chosen over an offered broader one binds.",
    "If scope proves inadequate, ask once at class level to widen; never re-ask per step",
    "prefer per-run resource bounds (CPU, memory, storage, wall time) until validation over run counts",
    "counts only for a named scarce resource",
    "State current state plainly",
])
def test_kernel_frames_options_at_decision_scope(clause: str) -> None:
    assert clause in normalized_rule_body("question-framing")


def test_skill_check_and_packet_keep_the_broad_option_and_binding_narrowing() -> None:
    skill = _normalized(_SKILL)
    for clause in (
        "The same framing applies to every question about how to proceed",
        "Use a narrower limit only for a concrete risk the agent can name",
        "include a standing or class-level option",
        "narrower options sit beside the broad one, never instead of it",
        "Precision is not narrowing",
        "a narrower pick is operator-chosen and binds",
        "ask once to widen it at class level",
        "Worked example: framing a how-to-proceed question",
        "Option 3 is narrower, names its risk and sits beside the broad options. "
        "If the operator picks it, that limit binds.",
    ):
        assert clause in skill
    packet = _normalized(_DECISION)
    assert "narrower options never replace the broad one" in packet
