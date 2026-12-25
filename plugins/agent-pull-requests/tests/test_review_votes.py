"""Strictly typed regression tests for five-state ADO verdicts in terminal recovery and tracked publication."""

from __future__ import annotations

import copy
import time
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests.attention import Candidate, Cursor
from agent_pull_requests.conversation_journal import ConversationJournal, Observation
from agent_pull_requests.conversation_store import ConversationStore
from agent_pull_requests.review_intent import (
    SUPPORTED_VERDICTS, adopt_expanded_verdicts, intent as validate_intent,
)
from agent_pull_requests.review_workspace import _digest, build_generation
from agent_pull_requests.terminal_recovery import TerminalRecoveryStore, compact
from agent_pull_requests.terminal_retention import TerminalRetentionStore
from agent_pull_requests.tracked_publication import TrackedPublication
from agent_pull_requests.watch_replay_store import ReplayStore
from agent_pull_requests.workspace_conversation import conversation_key
from agent_pull_requests.workspace_tools import WorkspaceTools


def _sample_generation() -> tuple[dict[str, Any], dict[str, Any]]:
    root = Path(__file__).resolve().parents[3]
    import json

    evidence = json.loads(
        (root / "plugins" / "agent-pull-requests" / "docs" / "review-evidence.example.json").read_text()
    )
    evidence["sections"]["discussions"] = {
        "observed_from": "2026-10-30T00:00:03Z",
        "observed_to": "2026-10-30T00:00:04Z",
        "data": [],
        "complete": True,
        "errors": [],
    }
    evidence["sections"]["changes"]["data"] = []
    generation = build_generation(evidence)["generation"]
    scope: dict[str, Any] = copy.deepcopy(generation["scope"])
    return generation, scope


@pytest.mark.parametrize("verdict", SUPPORTED_VERDICTS)
def test_review_intent_accepts_every_supported_ado_verdict(verdict: str) -> None:
    generation, scope = _sample_generation()
    source: dict[str, Any] = {
        "schema": "agent-pull-requests.local-source",
        "version": 1,
        "scope": copy.deepcopy(scope),
        "revision": copy.deepcopy(generation["revision"]),
        "complete": True,
        "errors": [],
        "files": [],
        "workspace_id": "synthetic-source",
    }
    selected = {
        "schema": "agent-pull-requests.review-intent",
        "version": 1,
        "operation_id": f"op-{verdict.lower()}",
        "scope": scope,
        "generation_id": generation["id"],
        "source_id": _digest(source),
        "revision": {k: generation["revision"][k] for k in ("head_sha", "common_sha", "iteration")},
        "actions": [{"id": "verdict", "kind": "verdict", "verdict": verdict}],
    }
    validated = validate_intent(selected)
    assert validated["actions"][0]["verdict"] == verdict


def test_unknown_no_vote_survives_terminal_compaction_and_reopen(tmp_path: Path) -> None:
    generation, scope = _sample_generation()
    store = ReplayStore(tmp_path.resolve(), "existing-owner")
    store.provision()
    store.terminal_retention = True
    store.terminal_recovery = True
    expires = int(time.time()) + 600
    store.adopt_review_operations(lifecycle_checkpoint=lambda: None, expires_at=expires)
    adopt_expanded_verdicts(store, lifecycle_checkpoint=lambda: None, expires_at=expires)
    ConversationStore(store).adopt(lifecycle_checkpoint=lambda: None, expires_at=expires)

    source_id = _digest({"synthetic": "source"})
    selected = {
        "schema": "agent-pull-requests.review-intent",
        "version": 1,
        "operation_id": "op-no-vote-compact",
        "scope": scope,
        "generation_id": generation["id"],
        "source_id": source_id,
        "revision": {k: generation["revision"][k] for k in ("head_sha", "common_sha", "iteration")},
        "actions": [{"id": "verdict", "kind": "verdict", "verdict": "NO_VOTE"}],
    }
    store.admit_review(selected, expires_at=expires)
    store.begin_review_action(selected["operation_id"], scope, "verdict", expires_at=expires)

    TerminalRetentionStore(store).adopt(lifecycle_checkpoint=lambda: None, expires_at=expires)
    TerminalRecoveryStore(store).adopt(lifecycle_checkpoint=lambda: None, expires_at=expires)

    cursor = Cursor(epoch=1, sequence=1)
    policies = {
        selected["operation_id"]: {
            "owner": "original-owner",
            "deadline_at": expires - 10,
            "escalation_ref": "escalation-ref",
        }
    }

    def do_compact(document: dict[str, Any]) -> dict[str, Any]:
        journal = ConversationJournal(document["conversations"])
        key = conversation_key(scope, document["namespace"])
        rev = generation["revision"]
        journal.observe(
            Observation(
                key=key,
                candidate=Candidate(head=rev["head_sha"], base=rev["common_sha"]),
                observed_from=1,
                observed_to=2,
                state="merged",
                complete=True,
                author="author-a",
                reviewers=(scope["principal_id"],),
                our_roles=("reviewer",),
                verdict="unknown",
                review_rounds=1,
                counts=(),
                sections=(),
            ),
            expected=None,
        )
        document["conversations"] = journal.snapshot()
        document["terminal_retention"]["records"].append(
            {
                "scope": copy.deepcopy(scope),
                "target": {"account": "account-a", "repo": "example/project", "number": scope["number"]},
                "cursor": {"epoch": cursor.epoch, "sequence": cursor.sequence},
                "evidence": copy.deepcopy(document["conversations"]["records"][0]["current"]),
                "operations": [selected["operation_id"]],
                "deliveries": [],
                "drain": "drained",
            }
        )
        return compact(document, scope, cursor, policies)

    compacted = store._review_transaction(do_compact, expires_at=expires)
    assert compacted["status"] == "compacted"

    reopened = ReplayStore(tmp_path.resolve(), "existing-owner")
    reopened.terminal_retention = True
    reopened.terminal_recovery = True
    retained = TerminalRecoveryStore(reopened).inspect(scope, selected["operation_id"], expires_at=expires)
    assert retained["actions"][0]["verdict"] == "NO_VOTE"
    assert retained["actions"][0]["state"] == "unknown"


def test_tracked_publication_surface_accepts_waiting_for_author_and_rejects_non_ado() -> None:
    generation, scope = _sample_generation()
    selected = {
        "schema": "agent-pull-requests.review-intent",
        "version": 1,
        "operation_id": "op-tracked-wait",
        "scope": scope,
        "generation_id": generation["id"],
        "source_id": _digest({"synthetic": "source"}),
        "revision": {k: generation["revision"][k] for k in ("head_sha", "common_sha", "iteration")},
        "actions": [{"id": "verdict", "kind": "verdict", "verdict": "WAITING_FOR_AUTHOR"}],
    }
    TrackedPublication._surface(selected, "pr-review", "", "WAITING_FOR_AUTHOR", recover=False)
    TrackedPublication._surface(selected, "pr-review", "", "WAITING_FOR_AUTHOR", recover=True)

    host = WorkspaceTools()
    non_ado_target = {
        "provider": "github",
        "api_base": scope["endpoint"],
        "repo": "owner/repo",
        "number": scope["number"],
    }
    with pytest.raises(ValueError, match="differs from the native scope"):
        TrackedPublication(
            host,
            phase="preview",
            worktree_id="selected-worktree",
            target=non_ado_target,
            native_scope=scope,
            request={"number": scope["number"], "intent": selected},
        )


def test_retained_active_review_inspection_round_trips_expanded_verdict(tmp_path: Path) -> None:
    from agent_pull_requests import workspace_retained_review
    from agent_pull_requests.review_intent import new_operation
    from agent_pull_requests.watch_replay_store import ReplayStoreInvalid

    generation, scope = _sample_generation()
    store = ReplayStore(tmp_path.resolve(), "existing-owner")
    store.provision()
    expires = int(time.time()) + 600
    store.adopt_review_operations(lifecycle_checkpoint=lambda: None, expires_at=expires)
    adopt_expanded_verdicts(store, lifecycle_checkpoint=lambda: None, expires_at=expires)

    selected = {
        "schema": "agent-pull-requests.review-intent",
        "version": 1,
        "operation_id": "op-retained-wait",
        "scope": scope,
        "generation_id": generation["id"],
        "source_id": _digest({"synthetic": "source"}),
        "revision": {k: generation["revision"][k] for k in ("head_sha", "common_sha", "iteration")},
        "actions": [{"id": "verdict", "kind": "verdict", "verdict": "WAITING_FOR_AUTHOR"}],
    }
    store.admit_review(selected, expires_at=expires)
    inspected = store.inspect_review(selected["operation_id"], scope, expires_at=expires)
    retained_result = {**inspected, "recovery_only": True}
    assert retained_result["intent"]["actions"][0]["verdict"] == "WAITING_FOR_AUTHOR"
    assert workspace_retained_review.valid_result(
        {"scope": scope, "result": retained_result},
        {"operation_id": selected["operation_id"]},
    ) is True

    # Ensure un-adopted stores still refuse expanded verdicts at admission.
    fresh_store = ReplayStore((tmp_path / "unadopted").resolve(), "existing-owner")
    fresh_store.provision()
    fresh_store.adopt_review_operations(lifecycle_checkpoint=lambda: None, expires_at=expires)
    with pytest.raises(ReplayStoreInvalid, match="expanded review verdicts require explicit"):
        fresh_store.admit_review(selected, expires_at=expires)
    # Direct new_operation check for all expanded verdicts through valid_result.
    for verdict in ("APPROVED_WITH_SUGGESTIONS", "NO_VOTE", "WAITING_FOR_AUTHOR", "REJECTED"):
        item = {**selected, "actions": [{"id": "verdict", "kind": "verdict", "verdict": verdict}]}
        op = new_operation(item, created_at=int(time.time()), receipt_bytes=4096)
        op["recovery_only"] = True
        assert workspace_retained_review.valid_result(
            {"scope": scope, "result": op},
            {"operation_id": selected["operation_id"]},
        ) is True


def test_expanded_verdicts_state_treats_prepared_preview_as_not_admitted() -> None:
    from agent_pull_requests.review_intent import expanded_verdicts_state

    _, scope = _sample_generation()
    base_row: dict[str, Any] = {
        "intent": {"operation_id": "op-prepared-only", "scope": scope},
    }

    class _StubStore:
        def __init__(self, row: dict[str, Any]) -> None:
            self._doc: dict[str, Any] = {"review_verdict_version": 1, "reviews": [row]}

        def _review_transaction(
            self, fn: Any, *, expires_at: int, checkpoint: Any = None, persist: bool = True,
        ) -> Any:
            return fn(self._doc)

    assert expanded_verdicts_state(_StubStore({**base_row}), "op-prepared-only", scope, expires_at=100) == (True, True)
    assert expanded_verdicts_state(
        _StubStore({**base_row, "selection": {"stage": "admitted"}}), "op-prepared-only", scope, expires_at=100,
    ) == (True, True)
    assert expanded_verdicts_state(
        _StubStore({**base_row, "selection": {"stage": "prepared"}}), "op-prepared-only", scope, expires_at=100,
    ) == (True, False)


def test_adopt_expanded_verdicts_rechecks_lifecycle_custody_before_persisting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ReplayStore(tmp_path.resolve(), "existing-owner")
    store.provision()
    expires = int(time.time()) + 600
    store.adopt_review_operations(lifecycle_checkpoint=lambda: None, expires_at=expires)

    custody_lost = False
    orig_validate = store._validate_owner
    validate_calls = 0

    def withdraw_during_post_callback_validate(document: dict[str, Any]) -> None:
        nonlocal custody_lost, validate_calls
        orig_validate(document)
        validate_calls += 1
        # Second validation is the transaction's post-callback validation right before disk write.
        if validate_calls >= 2:
            custody_lost = True

    def lifecycle() -> None:
        if custody_lost:
            raise RuntimeError("lifecycle custody withdrawn")

    monkeypatch.setattr(store, "_validate_owner", withdraw_during_post_callback_validate)
    with pytest.raises(RuntimeError, match="lifecycle custody withdrawn"):
        adopt_expanded_verdicts(store, lifecycle_checkpoint=lifecycle, expires_at=expires)

    reopened = ReplayStore(tmp_path.resolve(), "existing-owner")
    assert reopened._review_transaction(
        lambda doc: "review_verdict_version" not in doc, expires_at=expires, persist=False,
    ) is True
