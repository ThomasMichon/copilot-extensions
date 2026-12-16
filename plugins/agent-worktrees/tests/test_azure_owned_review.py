"""Protected response evidence remains additive, ephemeral and confirmation-bound."""

import copy

import pytest

from agent_worktrees.providers.azure_owned_review import (
    AdoReviewContext, NativeActionOutcome, NativeReviewResponse,
)


@pytest.mark.parametrize("failure", [None, "late", "content", "identity", "partial"])
def test_original_protected_response_is_exposed_only_on_confirmation(failure):
    scope = {
        "endpoint": "https://dev.azure.com/example", "project_id": "project",
        "repository_id": "repository", "principal_id": "principal", "number": 42,
    }
    response = {
        "id": 1, "comments": [{"id": 1, "content": "Selected text", "author": {"id": "principal"}}],
    }
    if failure == "content":
        response["comments"][0]["content"] = "Different text"
    elif failure == "identity":
        response["comments"][0]["author"]["id"] = "other"
    elif failure == "partial":
        response.pop("comments")
    binding = object()
    context = AdoReviewContext(
        scope, request=lambda *args, **kwargs: NativeReviewResponse(201, response, late=failure == "late"),
        credential_binding=lambda: binding, checkpoint=lambda: None, review_check=lambda *args: None,
    )
    context.remaining = lambda: 10
    operation = {"intent": {"scope": scope, "operation_id": "operation"}, "intent_id": "intent"}
    result = context.perform(operation, {"id": "comment", "kind": "comment", "body": "Selected text"})
    assert result.confirmed is (failure is None)
    assert result.response == (response if failure is None else None)
    if failure is None:
        original = copy.deepcopy(result.response)
        response["comments"][0]["content"] = "Later mutation"
        assert result.response == original
        assert "Selected text" not in repr(result)
    assert set(result.receipt) == {"origin", "platform_ids", "proof"}
    assert NativeActionOutcome(result.receipt, result.confirmed).response is None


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
def test_all_native_ado_verdict_votes_serialize_and_confirm_exact_code(verdict, expected_vote):
    scope = {
        "endpoint": "https://dev.azure.com/example", "project_id": "project",
        "repository_id": "repository", "principal_id": "principal", "number": 42,
    }
    sent = []
    binding = object()

    def request(method, url, body, **kwargs):
        sent.append((method, url, body))
        return NativeReviewResponse(200, {"id": "principal", "vote": body["vote"]})

    context = AdoReviewContext(
        scope, request=request, credential_binding=lambda: binding,
        checkpoint=lambda: None, review_check=lambda *args: None,
    )
    context.remaining = lambda: 10
    operation = {"intent": {"scope": scope, "operation_id": "operation"}, "intent_id": "intent"}
    result = context.perform(operation, {"id": "v", "kind": "verdict", "verdict": verdict})
    assert result.confirmed is True
    assert sent[0][0] == "PUT"
    assert sent[0][2] == {"vote": expected_vote}
    assert result.receipt["platform_ids"] == {"reviewer_id": "principal"}


def test_unsupported_verdict_refuses_before_transport_call():
    scope = {
        "endpoint": "https://dev.azure.com/example", "project_id": "project",
        "repository_id": "repository", "principal_id": "principal", "number": 42,
    }
    sent = []
    binding = object()
    context = AdoReviewContext(
        scope, request=lambda *a, **kw: sent.append((a, kw)),
        credential_binding=lambda: binding, checkpoint=lambda: None, review_check=lambda *args: None,
    )
    context.remaining = lambda: 10
    operation = {"intent": {"scope": scope, "operation_id": "operation"}, "intent_id": "intent"}
    with pytest.raises(ValueError, match="unsupported native review verdict"):
        context.perform(operation, {"id": "v", "kind": "verdict", "verdict": "COMMENTED"})
    assert sent == []


@pytest.mark.parametrize("reply_body", [{"id": "principal"}, {"id": "principal", "vote": False}])
def test_no_vote_ambiguous_or_boolean_reply_never_confirms(reply_body):
    scope = {
        "endpoint": "https://dev.azure.com/example", "project_id": "project",
        "repository_id": "repository", "principal_id": "principal", "number": 42,
    }
    binding = object()
    context = AdoReviewContext(
        scope, request=lambda *a, **kw: NativeReviewResponse(200, reply_body),
        credential_binding=lambda: binding, checkpoint=lambda: None, review_check=lambda *args: None,
    )
    context.remaining = lambda: 10
    operation = {"intent": {"scope": scope, "operation_id": "operation"}, "intent_id": "intent"}
    result = context.perform(operation, {"id": "v", "kind": "verdict", "verdict": "NO_VOTE"})
    assert result.confirmed is False
    assert result.response is None


