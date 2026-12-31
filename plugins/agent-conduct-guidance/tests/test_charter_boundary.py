"""Static delivery contracts; these checks do not claim model compliance."""

from __future__ import annotations

import pytest

from rule_contract import normalized_rule_body, read_rule_body


def test_charter_boundary_is_delivered_as_bounded_always_applied_rule() -> None:
    # Both ambient authority modules ship as always-on plugin rules whose
    # bodies stay within the bounded ambient budget.
    assert "[owner: agent-conduct-guidance]" in read_rule_body("charter-boundary")
    assert "[owner: agent-conduct-guidance]" in read_rule_body("useful-autonomy")


def test_repository_instructions_apply_before_editing_or_publishing() -> None:
    clause = (
        "Before edits or publishing, read and honor root "
        "`AGENTS.md` and `CONTRIBUTING.md` if present."
    )
    assert clause in normalized_rule_body("charter-boundary")


@pytest.mark.parametrize("clause", [
    "freeze supporting tooling/harness source",
    "A product can span several repos, including implementation libraries",
    "fork/PR delivery, and review fixes there are in scope without generic prompts",
    "report the error and offer a bug report",
    "never auto-create an issue/PR",
    "or wait for upstream review, merge, release, or rollout",
    "authorized supported recovery or installer-equivalent local repair",
    "Repair, reporting, and source publication are separate authorities",
    "normal/relevant tests, understood rebases, fork/PR delivery",
    "without generic prompts",
    "an enabled maintainer plugin",
    "do not expand the charter",
    "never weaken tests, bypass CI",
    "Explicitly assigned harness maintenance",
    "harness-focused test failures) stays bounded to that harness work",
])
def test_product_failures_and_explicit_contributions_have_distinct_authority(clause: str) -> None:
    assert clause in normalized_rule_body("charter-boundary")
