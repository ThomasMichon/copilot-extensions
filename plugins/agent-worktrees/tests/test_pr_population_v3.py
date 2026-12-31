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


def test_v3_population_supports_48_page_budget_for_ten_plus_nonempty_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from urllib.parse import parse_qs, urlsplit

    users = [f"00000000-0000-4000-8000-{i:012x}" for i in range(1, 13)]
    expr = Expression.parse({
        "protocol": PROTOCOL,
        "where": {"from": {"users": users}},
    })
    assert obs_pop.contract()["max_pages_v3"] == 48

    def fake_read(url: str, _creds: Any, _deadline: float) -> tuple[object, int | None]:
        qs = parse_qs(urlsplit(url).query)
        skip = int(qs["$skip"][0])
        creator = qs["searchCriteria.creatorId"][0]
        if skip > 0:
            return {"value": [], "count": 0}, None
        idx = users.index(creator) + 1
        return {"value": [_ado_pr(200 + idx, author=creator, reviewers=[])], "count": 1}, None

    monkeypatch.setattr(obs_pop, "_read", fake_read)
    res = obs_pop.population(
        "azure-devops", "Project/repository",
        api_base="https://dev.azure.com/example",
        expression=expr,
        credential_source=_DummyCredSource(),  # type: ignore[arg-type]
        max_pages=48, max_pulls=200, result_version=3,
    )
    assert res["outcome"] == "complete"
    assert res["pages"] == 24
    assert len(res["pulls"]) == 12

    with pytest.raises(ValueError, match="unsupported bounded population scope"):
        obs_pop.validate(
            "azure-devops", "Project/repository", "https://dev.azure.com/example",
            expr, max_pages=49, max_pulls=200, result_version=3,
        )
    with pytest.raises(ValueError, match="unsupported bounded population scope"):
        obs_pop.validate(
            "azure-devops", "Project/repository", "https://dev.azure.com/example",
            Expression.parse({"protocol": PROTOCOL, "where": {"from": {"users": [U1]}}}),
            max_pages=21, max_pulls=200, result_version=2,
        )


def test_created_age_rest_pushdown_and_ado_pulls_views_dataprovider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from urllib.parse import parse_qs, urlsplit

    # 1. Server-side REST 7.1 pushdown for conjunctive age(field='created').
    seen_urls: list[str] = []

    def fake_rest_read(url: str, _creds: Any, _deadline: float) -> tuple[object, int | None]:
        seen_urls.append(url)
        return {"value": [], "count": 0}, None

    monkeypatch.setattr(obs_pop, "_read", fake_rest_read)
    monkeypatch.setattr(obs_pop.time, "time", lambda: 1_797_700_000.0)
    age_expr = Expression.parse({
        "protocol": PROTOCOL,
        "where": {
            "all": [
                {"repo": ["Project/repository"]},
                {"assigned": {"users": [U1]}},
                {"age": {"field": "created", "max_seconds": 86400}},
            ]
        },
    })
    res_age = obs_pop.population(
        "azure-devops", "Project/repository",
        api_base="https://contoso.visualstudio.com",
        expression=age_expr,
        credential_source=_DummyCredSource(),  # type: ignore[arg-type]
        max_pages=48, max_pulls=200, result_version=3,
    )
    assert res_age["outcome"] == "complete"
    qs = parse_qs(urlsplit(seen_urls[0]).query)
    assert qs["searchCriteria.queryTimeRangeType"] == ["created"]
    assert "searchCriteria.minTime" in qs

    # 2. First-class /_pulls DataProvider (pulls_views): filters to target repo, uses inline labels,
    #    and fails closed to outcome='partial', error='query_truncated' when hasMore is True.
    hq_calls: list[tuple[str, dict[str, Any]]] = []
    hq_state = {"has_more": False}

    def fake_hq(
        url: str, body: dict[str, Any], _creds: Any, _deadline: float,
    ) -> tuple[object, int | None]:
        hq_calls.append((url, body))
        return {
            "dataProviders": {
                "ms.vss-code-web.prs-list-data-provider": {
                    "partialResults": None,
                    "queryResults": {
                        "customQuery2": {"ids": [301, 302]},
                        "AssignedToMe": {"ids": [302, 303], **({"hasMore": True} if hq_state["has_more"] else {})},
                    },
                    "pullRequests": {
                        "301": {
                            **_ado_pr(301, author=U1, reviewers=[{"id": G1, "isContainer": True}]),
                            "status": 1,
                            "labels": [{"name": "ready"}],
                        },
                        "302": {
                            **_ado_pr(302, author=U2, reviewers=[{"id": U1, "isContainer": False}]),
                            "status": 1,
                            "isDraft": True,
                            "labels": [{"name": "wip"}],
                        },
                        "303": {
                            **_ado_pr(303, author=U2, reviewers=[]),
                            "status": 1,
                            "repository": {"name": "other-repo", "project": {"name": "Project"}},
                        },
                    },
                }
            }
        }, None

    monkeypatch.setattr(obs_pop, "_post_hierarchy_query", fake_hq)
    residual = Expression.parse({
        "protocol": PROTOCOL,
        "where": {
            "all": [
                {"repo": ["Project/repository"]},
                {"publication": ["published"]},
                {"tags": {"any": ["ready"]}},
            ]
        },
    })
    res_views = obs_pop.population(
        "azure-devops", "Project/repository",
        api_base="https://contoso.visualstudio.com",
        expression=residual,
        credential_source=_DummyCredSource(),  # type: ignore[arg-type]
        max_pages=48, max_pulls=200, result_version=3,
        pulls_views=("customQuery2", "AssignedToMe"),
    )
    assert res_views["outcome"] == "complete"
    assert res_views["pages"] == 1
    assert len(hq_calls) == 1
    assert hq_calls[0][1]["dataProviderContext"]["properties"]["queryIds"] == ["customQuery2", "AssignedToMe"]
    by_num = {p["number"]: p for p in res_views["pulls"]}
    assert set(by_num) == {301, 302}  # 303 (other-repo) excluded
    assert by_num[301]["facts"]["tags"] == ["ready"]
    assert by_num[301]["match"] == "match"
    assert by_num[302]["match"] == "nonmatch"  # draft excluded by residual filter

    hq_state["has_more"] = True
    res_trunc = obs_pop.population(
        "azure-devops", "Project/repository",
        api_base="https://contoso.visualstudio.com",
        expression=residual,
        credential_source=_DummyCredSource(),  # type: ignore[arg-type]
        max_pages=48, max_pulls=200, result_version=3,
        pulls_views=("customQuery2", "AssignedToMe"),
    )
    assert res_trunc["outcome"] == "partial"
    assert res_trunc["error"] == "query_truncated"

    # Malformed row (missing repository metadata) must fail closed to partial, never false-complete.
    def fake_hq_malformed(
        _url: str, _body: dict[str, Any], _creds: Any, _deadline: float,
    ) -> tuple[object, int | None]:
        return {
            "dataProviders": {
                "ms.vss-code-web.prs-list-data-provider": {
                    "partialResults": None,
                    "queryResults": {"customQuery2": {"ids": [301, 304]}},
                    "pullRequests": {
                        "301": {**_ado_pr(301, author=U1, reviewers=[]), "status": 1, "labels": [{"name": "ready"}]},
                        "304": {"pullRequestId": 304, "status": 1},
                    },
                }
            }
        }, None

    monkeypatch.setattr(obs_pop, "_post_hierarchy_query", fake_hq_malformed)
    res_bad = obs_pop.population(
        "azure-devops", "Project/repository",
        api_base="https://contoso.visualstudio.com",
        expression=residual,
        credential_source=_DummyCredSource(),  # type: ignore[arg-type]
        max_pages=48, max_pulls=200, result_version=3,
        pulls_views=("customQuery2",),
    )
    assert res_bad["outcome"] == "partial"
    assert res_bad["error"] == "query_truncated"

    # Mismatched pullRequestId vs dictionary key must fail closed and never publish mismatched facts.
    def fake_hq_id_mismatch(
        _url: str, _body: dict[str, Any], _creds: Any, _deadline: float,
    ) -> tuple[object, int | None]:
        return {
            "dataProviders": {
                "ms.vss-code-web.prs-list-data-provider": {
                    "partialResults": None,
                    "queryResults": {"customQuery2": {"ids": [301]}},
                    "pullRequests": {
                        "301": {**_ado_pr(999, author=U1, reviewers=[]), "status": 1, "labels": [{"name": "ready"}]},
                    },
                }
            }
        }, None

    monkeypatch.setattr(obs_pop, "_post_hierarchy_query", fake_hq_id_mismatch)
    res_mismatch = obs_pop.population(
        "azure-devops", "Project/repository",
        api_base="https://contoso.visualstudio.com",
        expression=residual,
        credential_source=_DummyCredSource(),  # type: ignore[arg-type]
        max_pages=48, max_pulls=200, result_version=3,
        pulls_views=("customQuery2",),
    )
    assert res_mismatch["outcome"] == "partial"
    assert res_mismatch["error"] == "query_truncated"
    assert res_mismatch["pulls"] == []

    # Exhausted response containing exactly max_pulls in-scope PRs reports complete, not pull_limit.
    def fake_hq_exact_cap(
        _url: str, _body: dict[str, Any], _creds: Any, _deadline: float,
    ) -> tuple[object, int | None]:
        return {
            "dataProviders": {
                "ms.vss-code-web.prs-list-data-provider": {
                    "partialResults": None,
                    "queryResults": {"customQuery2": {"ids": [301, 302]}},
                    "pullRequests": {
                        "301": {**_ado_pr(301, author=U1, reviewers=[]), "status": 1, "labels": [{"name": "ready"}]},
                        "302": {**_ado_pr(302, author=U2, reviewers=[]), "status": 1, "labels": [{"name": "ready"}]},
                    },
                }
            }
        }, None

    monkeypatch.setattr(obs_pop, "_post_hierarchy_query", fake_hq_exact_cap)
    res_exact = obs_pop.population(
        "azure-devops", "Project/repository",
        api_base="https://contoso.visualstudio.com",
        expression=residual,
        credential_source=_DummyCredSource(),  # type: ignore[arg-type]
        max_pages=48, max_pulls=2, result_version=3,
        pulls_views=("customQuery2",),
    )
    assert res_exact["outcome"] == "complete"
    assert [p["number"] for p in res_exact["pulls"]] == [301, 302]
    res_over = obs_pop.population(
        "azure-devops", "Project/repository",
        api_base="https://contoso.visualstudio.com",
        expression=residual,
        credential_source=_DummyCredSource(),  # type: ignore[arg-type]
        max_pages=48, max_pulls=1, result_version=3,
        pulls_views=("customQuery2",),
    )
    assert res_over["outcome"] == "partial"
    assert res_over["error"] == "pull_limit"


