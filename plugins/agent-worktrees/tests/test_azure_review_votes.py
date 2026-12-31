"""Strictly typed regression tests for all five native Azure DevOps review votes."""

from __future__ import annotations

from typing import Any

import pytest

from agent_worktrees.providers.azure_owned_review import (
    ADO_VERDICT_VOTES,
    AdoReviewContext,
    NativeReviewResponse,
)

SCOPE: dict[str, Any] = {
    "endpoint": "https://dev.azure.com/example",
    "project_id": "project",
    "repository_id": "repository",
    "principal_id": "principal",
    "number": 42,
}


@pytest.mark.parametrize(
    ("verdict", "expected_vote"),
    [
        ("APPROVED", 10),
        ("APPROVED_WITH_SUGGESTIONS", 5),
        ("NO_VOTE", 0),
        ("WAITING_FOR_AUTHOR", -5),
        ("CHANGES_REQUESTED", -10),
        ("REJECTED", -10),
    ],
)
def test_all_native_ado_verdict_votes_serialize_and_confirm_exact_code(
    verdict: str, expected_vote: int,
) -> None:
    sent: list[tuple[str, str, dict[str, Any] | None]] = []
    binding = object()

    def request(
        method: str, url: str, body: dict[str, Any] | None, **kwargs: Any,
    ) -> NativeReviewResponse:
        sent.append((method, url, body))
        assert body is not None
        return NativeReviewResponse(200, {"id": "principal", "vote": body["vote"]})

    context = AdoReviewContext(
        SCOPE,
        request=request,
        credential_binding=lambda: binding,
        checkpoint=lambda: None,
        review_check=lambda *args, **kwargs: None,
    )
    context.remaining = lambda: 10.0
    operation = {"intent": {"scope": SCOPE, "operation_id": "operation"}, "intent_id": "intent"}
    result = context.perform(operation, {"id": "v", "kind": "verdict", "verdict": verdict})
    assert result.confirmed is True
    assert context.supported_verdicts == frozenset(ADO_VERDICT_VOTES)
    assert sent[0][0] == "PUT"
    assert sent[0][2] == {"vote": expected_vote}
    assert result.receipt["platform_ids"] == {"reviewer_id": "principal"}


def test_unsupported_verdict_refuses_before_transport_call() -> None:
    sent: list[Any] = []
    binding = object()

    def request(
        method: str, url: str, body: dict[str, Any] | None, **kwargs: Any,
    ) -> NativeReviewResponse:
        sent.append((method, url, body))
        return NativeReviewResponse(200, {})

    context = AdoReviewContext(
        SCOPE,
        request=request,
        credential_binding=lambda: binding,
        checkpoint=lambda: None,
        review_check=lambda *args, **kwargs: None,
    )
    context.remaining = lambda: 10.0
    operation = {"intent": {"scope": SCOPE, "operation_id": "operation"}, "intent_id": "intent"}
    with pytest.raises(ValueError, match="unsupported native review verdict"):
        context.perform(operation, {"id": "v", "kind": "verdict", "verdict": "COMMENTED"})
    assert sent == []


@pytest.mark.parametrize("reply_body", [{"id": "principal"}, {"id": "principal", "vote": False}])
def test_no_vote_ambiguous_or_boolean_reply_never_confirms(reply_body: dict[str, Any]) -> None:
    binding = object()
    context = AdoReviewContext(
        SCOPE,
        request=lambda *a, **kw: NativeReviewResponse(200, reply_body),
        credential_binding=lambda: binding,
        checkpoint=lambda: None,
        review_check=lambda *args, **kwargs: None,
    )
    context.remaining = lambda: 10.0
    operation = {"intent": {"scope": SCOPE, "operation_id": "operation"}, "intent_id": "intent"}
    result = context.perform(operation, {"id": "v", "kind": "verdict", "verdict": "NO_VOTE"})
    assert result.confirmed is False
    assert result.response is None
