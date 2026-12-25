"""Validated ``next-actions`` pagination and resumable page-by-page reconciliation."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

from ..pr_service_client import (
    REVIEWER_ACTIONS_PROTOCOL,
    PRServiceClient,
    PRServiceHttpError,
    PRServiceScope,
    PRServiceUnavailableError,
    target_repo_for_identity,
    validate_identity,
    validate_inventory,
)
from .pr_service_subscription import MAX_PAGES, save_state

_SHA_RE = re.compile(r"^[a-f0-9]{40,64}$")


def validate_emitter_identity(
    raw_identity: object,
    scope: PRServiceScope,
    dispatch_repo: str,
) -> dict[str, str]:
    identity = validate_identity(raw_identity, scope)
    if identity["provider"] == "azure-devops":
        # ADO queue lanes carry Git-remote forms (e.g. /_git/ and %20), so fail closed
        # unless the emitter scope explicitly pinned provider, endpoint, and Project/repo.
        if (
            scope.expected_provider != "azure-devops"
            or scope.expected_endpoint is None
            or scope.expected_repo is None
        ):
            raise PRServiceUnavailableError("pr_service_identity_mismatch")
        return identity
    if target_repo_for_identity(identity).casefold() != dispatch_repo.casefold():
        raise PRServiceUnavailableError("pr_service_identity_mismatch")
    return identity


def parse_actions_page(
    page: Mapping[str, Any],
    *,
    reviewer: str,
    now: int,
    filter_pr: int | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Validate and filter one ``next-actions`` page's items and unavailable count."""
    raw_unavail = page.get("unavailable")
    unavailable_count = len(raw_unavail) if isinstance(raw_unavail, list) else 0
    raw_actions = page.get("next_actions")
    if not isinstance(raw_actions, list):
        raise PRServiceUnavailableError("invalid_next_actions_list")
    actions: list[dict[str, Any]] = []
    for item in raw_actions:
        if not isinstance(item, Mapping):
            raise PRServiceUnavailableError("invalid_next_action_item")
        if item.get("action") == "rebase" and item.get("actor_role") == "author":
            continue
        pr_num = item.get("pr")
        if type(pr_num) is not int or not 0 < pr_num <= 2**63 - 1:
            raise PRServiceUnavailableError("invalid_feed_pr")
        if filter_pr is not None and pr_num != filter_pr:
            continue
        if (
            item.get("action") not in {"initial_verdict", "new_verdict"}
            or item.get("actor_role") != "reviewer"
            or str(item.get("actor") or "").casefold() != reviewer.casefold()
            or item.get("reason") not in {"author_create", "author_update"}
        ):
            raise PRServiceUnavailableError("unsupported_reviewer_action")
        cand = item.get("candidate")
        cause = item.get("cause")
        exp = item.get("expires_at")
        if (
            not isinstance(cand, Mapping)
            or set(cand) != {"head", "base"}
            or any(not isinstance(v, str) or not _SHA_RE.fullmatch(v) for v in cand.values())
            or not isinstance(cause, Mapping)
            or not isinstance(cause.get("event_id"), str)
            or not cause["event_id"]
            or type(exp) is not int
            or exp <= now
        ):
            raise PRServiceUnavailableError("invalid_or_expired_action")
        actions.append(dict(item))
    return actions, unavailable_count


def collect_actions(
    pr_client: PRServiceClient,
    *,
    target: str,
    reviewer: str,
    dispatch_repo: str,
    max_age: int,
    scope: PRServiceScope,
    now: int,
    filter_pr: int | None = None,
    deadline: float | None = None,
    expected_identity: dict[str, str] | None = None,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Collect all validated actions (used for single-PR on-demand side-loads)."""
    if expected_identity is None:
        caps = pr_client.capabilities(target, deadline=deadline)
        expected_identity = validate_emitter_identity(caps.identity, scope, dispatch_repo)

    actions: list[dict[str, Any]] = []
    unavailable_total = 0
    cursor: str | None = None
    after: int | None = None
    for _ in range(MAX_PAGES):
        page = pr_client.next_actions(
            target,
            reviewer=reviewer,
            max_age_seconds=max_age,
            after=after,
            cursor=cursor,
            deadline=deadline,
        )
        if page.get("protocol") != REVIEWER_ACTIONS_PROTOCOL:
            raise PRServiceUnavailableError("unexpected_reviewer_actions_protocol")
        identity = validate_emitter_identity(page.get("identity"), scope, dispatch_repo)
        if identity != expected_identity:
            raise PRServiceUnavailableError("feed_identity_changed")
        validate_inventory(page.get("inventory"), now=now, max_age_seconds=max_age)
        page_cursor = page.get("cursor")
        if not isinstance(page_cursor, str) or not page_cursor:
            raise PRServiceUnavailableError("missing_page_cursor")
        if cursor is None:
            cursor = page_cursor
        elif page_cursor != cursor:
            raise PRServiceUnavailableError("page_cursor_changed")
        page_actions, page_unavail = parse_actions_page(
            page, reviewer=reviewer, now=now, filter_pr=filter_pr,
        )
        unavailable_total += page_unavail
        actions.extend(page_actions)
        if not page.get("more"):
            break
        next_after = page.get("next_after")
        if type(next_after) is not int or (after is not None and next_after <= after):
            raise PRServiceUnavailableError("invalid_next_after_cursor")
        after = next_after
    else:
        raise PRServiceUnavailableError("next_actions_page_limit_exceeded")

    if not actions and unavailable_total > 0 and filter_pr is None:
        raise PRServiceUnavailableError("all_reviewer_actions_unavailable")
    return expected_identity, actions


def reconcile_actions_pages(
    pr_client: PRServiceClient,
    *,
    target: str,
    reviewer: str,
    dispatch_repo: str,
    max_age: int,
    scope: PRServiceScope,
    now: int,
    expected_identity: dict[str, str],
    state: dict[str, Any],
    state_path: Any,
    apply_page: Callable[
        [Mapping[str, str], list[dict[str, Any]]],
        tuple[list[dict[str, Any]], list[dict[str, Any]]],
    ],
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Stream, apply, and checkpoint validated ``next-actions`` pages across tick budgets."""
    saved_ac = state.get("actions_cursor")
    if (
        isinstance(saved_ac, Mapping)
        and isinstance(saved_ac.get("cursor"), str)
        and saved_ac["cursor"]
        and type(saved_ac.get("after")) is int
        and saved_ac.get("identity") == expected_identity
    ):
        cursor: str | None = str(saved_ac["cursor"])
        after: int | None = int(saved_ac["after"])
        any_actions = bool(saved_ac.get("any_actions"))
        unavailable_total = int(saved_ac.get("unavailable_total") or 0)
        resumed_from_saved = True
    else:
        cursor = None
        after = None
        any_actions = False
        unavailable_total = 0
        resumed_from_saved = False

    created: list[dict[str, Any]] = []
    steered: list[dict[str, Any]] = []
    pages_fetched = 0
    while pages_fetched < MAX_PAGES:
        try:
            page = pr_client.next_actions(
                target,
                reviewer=reviewer,
                max_age_seconds=max_age,
                after=after,
                cursor=cursor,
                deadline=deadline,
            )
        except PRServiceHttpError as exc:
            if resumed_from_saved and exc.status in {400, 409, 410}:
                state.pop("actions_cursor", None)
                save_state(state_path, state)
                cursor = None
                after = None
                any_actions = False
                unavailable_total = 0
                resumed_from_saved = False
                continue
            raise
        if page.get("protocol") != REVIEWER_ACTIONS_PROTOCOL:
            raise PRServiceUnavailableError("unexpected_reviewer_actions_protocol")
        identity = validate_emitter_identity(page.get("identity"), scope, dispatch_repo)
        if identity != expected_identity:
            raise PRServiceUnavailableError("feed_identity_changed")
        validate_inventory(page.get("inventory"), now=now, max_age_seconds=max_age)
        page_cursor = page.get("cursor")
        if not isinstance(page_cursor, str) or not page_cursor:
            raise PRServiceUnavailableError("missing_page_cursor")
        if cursor is None:
            cursor = page_cursor
        elif page_cursor != cursor:
            if resumed_from_saved:
                state.pop("actions_cursor", None)
                save_state(state_path, state)
                cursor = None
                after = None
                any_actions = False
                unavailable_total = 0
                resumed_from_saved = False
                continue
            raise PRServiceUnavailableError("page_cursor_changed")
        resumed_from_saved = False
        pages_fetched += 1

        page_actions, page_unavail = parse_actions_page(
            page, reviewer=reviewer, now=now, filter_pr=None,
        )
        unavailable_total += page_unavail
        if page_actions:
            any_actions = True
        c_page, s_page = apply_page(expected_identity, page_actions)
        created.extend(c_page)
        steered.extend(s_page)

        if not page.get("more"):
            state.pop("actions_cursor", None)
            if not any_actions and unavailable_total > 0:
                save_state(state_path, state)
                raise PRServiceUnavailableError("all_reviewer_actions_unavailable")
            return created, steered

        next_after = page.get("next_after")
        if type(next_after) is not int or (after is not None and next_after <= after):
            raise PRServiceUnavailableError("invalid_next_after_cursor")
        after = next_after
        state["actions_cursor"] = {
            "cursor": cursor,
            "after": after,
            "identity": expected_identity,
            "any_actions": any_actions,
            "unavailable_total": unavailable_total,
        }
        state["reconcile_pending"] = True
        save_state(state_path, state)

    raise PRServiceUnavailableError("next_actions_page_limit_exceeded")
