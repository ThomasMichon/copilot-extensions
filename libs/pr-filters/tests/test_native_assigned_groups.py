"""Tests for explicit native assigned.groups evaluation and acquisition v2 planning."""

from __future__ import annotations

import pytest

from pr_filters import MATCH, NONMATCH, PROTOCOL, UNKNOWN, Expression, FilterError
from pr_filters.acquisition import PROTOCOL as ACQ_V1
from pr_filters.acquisition import PROTOCOL_V2 as ACQ_V2
from pr_filters.acquisition import plan

U1 = "11111111-1111-1111-1111-111111111111"
U2 = "22222222-2222-2222-2222-222222222222"
G1 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
G2 = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
G3 = "cccccccc-cccc-cccc-cccc-cccccccccccc"

CONSTRAINTS_V2 = {
    "protocol": ACQ_V2,
    "user_ids": "uuid-lowercase",
    "group_ids": "uuid-lowercase",
    "query_fields": {"from": "creatorId", "assigned": "reviewerId"},
    "query_group_fields": {"assigned": "reviewerId"},
    "max_query_branches": 20,
}


def test_native_assigned_groups_evaluation_truth_table_and_default_isolation() -> None:
    expr = Expression.parse({
        "protocol": PROTOCOL,
        "where": {"assigned": {"users": [U1], "groups": [G1, G2]}},
    })

    # Default mode (native_assigned_groups=False) keeps legacy membership expansion untouched.
    assert expr.evaluate({"assigned": [U2], "assigned_groups": [G1]}, now=100) == UNKNOWN
    assert expr.evaluate(
        {"assigned": [U2], "assigned_groups": []},
        now=100,
        groups={G1: {"members": [U2], "complete": True}, G2: {"members": [], "complete": True}},
    ) == MATCH

    # Native mode matches assigned_groups directly, ignores groups expansion map, and ORs users/groups.
    assert expr.evaluate(
        {"assigned": [], "assigned_groups": [G1]},
        now=100,
        native_assigned_groups=True,
    ) == MATCH
    assert expr.evaluate(
        {"assigned": [U1], "assigned_groups": None},
        now=100,
        native_assigned_groups=True,
    ) == MATCH
    assert expr.evaluate(
        {"assigned": None, "assigned_groups": [G2]},
        now=100,
        native_assigned_groups=True,
    ) == MATCH
    assert expr.evaluate(
        {"assigned": [U2], "assigned_groups": [G3]},
        now=100,
        groups={G1: {"members": [U2], "complete": True}},
        native_assigned_groups=True,
    ) == NONMATCH
    # Missing/None evidence on any un-matched requested half returns UNKNOWN.
    assert expr.evaluate(
        {"assigned": [U2], "assigned_groups": None},
        now=100,
        native_assigned_groups=True,
    ) == UNKNOWN
    assert expr.evaluate(
        {"assigned": None, "assigned_groups": [G3]},
        now=100,
        native_assigned_groups=True,
    ) == UNKNOWN

    # Group-only predicate works cleanly with assigned=None if assigned_groups is known.
    group_only = Expression.parse({
        "protocol": PROTOCOL,
        "where": {"assigned": {"groups": [G1]}},
    })
    assert group_only.evaluate(
        {"assigned": None, "assigned_groups": [G1]}, now=100, native_assigned_groups=True,
    ) == MATCH
    assert group_only.evaluate(
        {"assigned": None, "assigned_groups": []}, now=100, native_assigned_groups=True,
    ) == NONMATCH


def test_acquisition_v2_unions_mixed_assigned_alternatives_and_validates_all_group_ids() -> None:
    mixed = Expression.parse({
        "protocol": PROTOCOL,
        "where": {"assigned": {"users": [U1], "groups": [G1, G2]}},
    })
    queries = plan(mixed, CONSTRAINTS_V2)
    assert queries == [("reviewerId", U1), ("reviewerId", G1), ("reviewerId", G2)]

    # Across conjuncts, smallest cover between `from` (1 query) and `assigned` (3 queries) picks `from`,
    # while STILL validating residual assigned.groups UUIDs!
    conj = Expression.parse({
        "protocol": PROTOCOL,
        "where": {"all": [
            {"from": {"users": [U2]}},
            {"assigned": {"users": [U1], "groups": [G1, G2]}},
        ]},
    })
    assert plan(conj, CONSTRAINTS_V2) == [("creatorId", U2)]

    bad_residual_group = Expression.parse({
        "protocol": PROTOCOL,
        "where": {"all": [
            {"from": {"users": [U2]}},
            {"assigned": {"groups": ["not-a-uuid"]}},
        ]},
    })
    with pytest.raises(FilterError, match="canonical provider group IDs"):
        plan(bad_residual_group, CONSTRAINTS_V2)

    # from.groups is strictly rejected in acquisition v2.
    bad_from_group = Expression.parse({
        "protocol": PROTOCOL,
        "where": {"from": {"groups": [G1]}},
    })
    with pytest.raises(FilterError, match="author group"):
        plan(bad_from_group, CONSTRAINTS_V2)

    # Legacy v1 constraints still reject v2 keys cleanly.
    with pytest.raises(FilterError):
        plan(mixed, {**CONSTRAINTS_V2, "protocol": ACQ_V1})
