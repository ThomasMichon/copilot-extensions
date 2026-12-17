"""Isolated agent-worktrees tests for wire result_version=3 native ADO assigned_groups."""

from __future__ import annotations

from typing import Any

import pytest
from pr_filters import PROTOCOL, Expression, FilterError

from agent_worktrees.providers import observation_population as obs_pop

U1 = "11111111-1111-1111-1111-111111111111"
U2 = "22222222-2222-2222-2222-222222222222"
G1 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
GROUPS = [f"aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa{i}" for i in range(6)]


def _ado_pr(number: int, *, author: str, reviewers: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "pullRequestId": number,
        "status": "active",
        "isDraft": False,
        "creationDate": "2026-12-16T00:00:00Z",
        "createdBy": {"id": author},
        "reviewers": reviewers,
        "repository": {"name": "repository", "project": {"name": "Project"}},
    }


class _DummyCredSource:
    def acquire(self, **_kwargs: Any) -> Any:
        raise AssertionError("mocked _read should not acquire credentials")


def test_observation_population_v3_native_groups_7_branches_and_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expr = Expression.parse({
        "protocol": PROTOCOL,
        "where": {"assigned": {"users": [U1], "groups": GROUPS}},
    })
    assert len(obs_pop.validate(
        "azure-devops", "Project/repository", "https://dev.azure.com/example",
        expr, max_pages=20, max_pulls=200, result_version=3,
    )) == 7

    pr_by_reviewer: dict[str, list[dict[str, Any]]] = {
        U1: [_ado_pr(101, author=U2, reviewers=[{"id": U1}, {"id": GROUPS[0], "isContainer": True}])],
        GROUPS[0]: [_ado_pr(101, author=U2, reviewers=[{"id": U1}, {"id": GROUPS[0], "isContainer": True}])],
        GROUPS[1]: [_ado_pr(102, author=U2, reviewers=[{"id": GROUPS[1], "isContainer": True}])],
    }

    def fake_read(url: str, _creds: Any, _deadline: float) -> tuple[object, int | None]:
        from urllib.parse import parse_qs, urlsplit
        qs = parse_qs(urlsplit(url).query)
        skip = int(qs["$skip"][0])
        rev = qs["searchCriteria.reviewerId"][0]
        rows = pr_by_reviewer.get(rev, []) if skip == 0 else []
        return {"value": rows, "count": len(rows)}, None

    monkeypatch.setattr(obs_pop, "_read", fake_read)
    res = obs_pop.population(
        "azure-devops", "Project/repository",
        api_base="https://dev.azure.com/example",
        expression=expr,
        credential_source=_DummyCredSource(),  # type: ignore[arg-type]
        max_pages=20, max_pulls=200, result_version=3,
    )
    assert res["version"] == 3
    assert res["outcome"] == "complete"
    assert res["error"] == ""
    assert res["retry_after_seconds"] is None
    assert 7 < res["pages"] <= 20
    by_num = {p["number"]: p for p in res["pulls"]}
    assert set(by_num) == {101, 102}
    assert by_num[101]["facts"]["assigned"] == [U1]
    assert by_num[101]["facts"]["assigned_groups"] == [GROUPS[0]]
    assert by_num[102]["facts"]["assigned"] == []
    assert by_num[102]["facts"]["assigned_groups"] == [GROUPS[1]]
    assert by_num[102]["match"] == "match"

    # V3 inherits v2 retry_after_seconds handling on rate-limit.
    def fake_read_429(_url: str, _creds: Any, _deadline: float) -> tuple[object, int | None]:
        raise obs_pop._RateLimited(45)

    monkeypatch.setattr(obs_pop, "_read", fake_read_429)
    res_429 = obs_pop.population(
        "azure-devops", "Project/repository",
        api_base="https://dev.azure.com/example",
        expression=expr,
        credential_source=_DummyCredSource(),  # type: ignore[arg-type]
        max_pages=20, max_pulls=200, result_version=3,
    )
    assert res_429["version"] == 3
    assert res_429["outcome"] == "unavailable"
    assert res_429["error"] == "rate_limited"
    assert res_429["retry_after_seconds"] == 45

    # Legacy v1/v2 still rejects assigned.groups and leaves existing descriptor untouched.
    with pytest.raises(FilterError):
        obs_pop.validate(
            "azure-devops", "Project/repository", "https://dev.azure.com/example",
            expr, max_pages=4, max_pulls=200, result_version=2,
        )
    doc = obs_pop.contract()
    assert doc["providers"]["azure-devops"]["groups"] == []
    assert doc["providers_v3"]["azure-devops"]["groups"] == ["assigned"]
    assert doc["providers_v3"]["azure-devops"]["assigned_groups_semantics"] == "native-container-ids/v1"


def test_overlapping_page_conflict_reconciles_assigned_groups_to_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expr = Expression.parse({
        "protocol": PROTOCOL,
        "where": {"assigned": {"groups": [G1]}},
    })
    pages = [
        [_ado_pr(77, author=U2, reviewers=[{"id": G1, "isContainer": True}])],
        [_ado_pr(77, author=U2, reviewers=[])],
    ]
    calls = {"idx": 0}

    def fake_read(_url: str, _creds: Any, _deadline: float) -> tuple[object, int | None]:
        rows = pages[calls["idx"]]
        calls["idx"] += 1
        return {"value": rows, "count": len(rows)}, None

    monkeypatch.setattr(obs_pop, "_read", fake_read)
    res = obs_pop.population(
        "azure-devops", "Project/repository",
        api_base="https://dev.azure.com/example",
        expression=expr,
        credential_source=_DummyCredSource(),  # type: ignore[arg-type]
        max_pages=20, max_pulls=200, result_version=3,
    )
    assert res["outcome"] == "partial"
    assert res["pulls"][0]["facts"]["assigned_groups"] is None
    assert res["pulls"][0]["match"] == "unknown"
