"""Static delivery contracts; these checks do not claim model compliance."""

from __future__ import annotations

import pytest

from rule_contract import normalized_rule_body, read_rule_body


def test_charter_boundary_is_delivered_as_bounded_always_applied_rule() -> None:
    # Both ambient authority modules ship as always-on plugin rules whose
    # bodies stay within the bounded ambient budget.
    assert "[owner: agent-conduct-guidance]" in read_rule_body("charter-boundary")
    assert "[owner: agent-conduct-guidance]" in read_rule_body("useful-autonomy")


@pytest.mark.parametrize("clause", [
    "freeze supporting tooling/harness source",
    "A product can span several repositories, including its implementation libraries",
    "fork/PR delivery in those repositories are in scope without another generic prompt",
    "Report the error and offer a bug report",
    "do not automatically create an issue or PR",
    "or wait for upstream review, merge, release or rollout",
    "supported recovery or installer-equivalent local repair",
    "Repair, reporting and source publication are separate authorities",
    "its normal tests, additional relevant tests, understood rebases, required fork/PR publication",
    "Do not ask generic permission for each such step",
    "an enabled maintainer plugin",
    "does not expand the charter",
    "Do not weaken tests, bypass CI",
    "explicitly assign harness maintenance",
    "harness-focused test failures remains bounded to that harness work",
])
def test_product_failures_and_explicit_contributions_have_distinct_authority(clause: str) -> None:
    assert clause in normalized_rule_body("charter-boundary")
