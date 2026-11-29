"""Bounded self-merge exception guidance."""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Any


def self_merge_bypass_note(
    flow: Any, provider: Any, repo: str, number: int | None, *,
    api_base: str = "", token: str | None = None,
    expected_head_sha: str = "", hold_labels: tuple[str, ...] = (),
    wip_title_prefixes: tuple[str, ...] = (),
) -> str | None:
    from . import pr_contract as pc

    if flow.profile != pc.PROFILE_PR_SELF_MERGE:
        return None
    if number is None or not hasattr(provider, "pull_review_exception"):
        return None
    if not expected_head_sha:
        try:
            expected_head_sha = provider.get_snapshot(
                repo, number, api_base=api_base, token=token,
                strict_safety=True,
            ).head_sha
        except Exception:
            return None
    try:
        authorized, unsafe, _ = provider.pull_review_exception(
            repo, number, expected_head_sha=expected_head_sha,
            hold_labels=hold_labels, wip_title_prefixes=wip_title_prefixes,
            api_base=api_base, token=token,
        )
    except Exception:
        return None
    if not authorized or unsafe:
        return None
    return (
        "This identity holds repository-authorized Maintainer bypass rights "
        "for the provider-verified missing CODEOWNER approval. After the "
        "configured review and required CI pass, use `pr-merge <#> --now`; "
        "this does not override a change request, hold, conflict or failed check."
    )


BYPASS_APPROVAL_LABEL = "approved via maintainer bypass + Copilot review on head"
COPILOT_REVIEWER_LOGINS = frozenset({"copilot-pull-request-reviewer", "copilot"})


def is_copilot_login(login: object) -> bool:
    value = str(login or "").strip().casefold()
    if value.endswith("[bot]"):
        value = value[: -len("[bot]")]
    return value in COPILOT_REVIEWER_LOGINS


def _review_login(review: object) -> str:
    if isinstance(review, dict):
        return str(review.get("user") or review.get("reviewer") or review.get("author") or "")
    return str(getattr(review, "user", "") or getattr(review, "reviewer", "") or "")


def bypass_review_approval(flow: Any, snap: Any, bypass_note: str | None) -> str | None:
    """Return :data:`BYPASS_APPROVAL_LABEL` when a self-merge PR is approved."""
    return BYPASS_APPROVAL_LABEL if bypass_review_state(flow, snap, bypass_note) else None


def bypass_review_state(flow: Any, snap: Any, bypass_note: str | None) -> str:
    """Copilot's on-head review state (``APPROVED``/``COMMENTED``) backing a bypass
    approval, or ``""`` when the PR is not approved via the review bypass.

    ``bypass_note`` must come from :func:`self_merge_bypass_note` for the same
    head: it carries the provider-verified evidence that every unmet review
    rule is Maintainer-bypassable and that the PR is open, ready, unheld and
    free of change requests. On top of that, this requires the configured
    reviewer to be Copilot and Copilot's latest review to be on the current
    head without a change request. CI and other merge gates stay separate; a
    ``COMMENTED`` review still needs its findings assessed before a direct merge.
    """
    from . import pr_contract as pc
    from .pr_review_policy import (
        _later, normalize_review_state, outstanding_change_requests, review_evidence,
    )

    if not bypass_note or snap is None:
        return ""
    if getattr(flow, "profile", "") != pc.PROFILE_PR_SELF_MERGE:
        return ""
    if not is_copilot_login(getattr(flow, "reviewer", "")):
        return ""
    head = getattr(snap, "head_sha", "") or ""
    if not head:
        return ""
    if getattr(snap, "merged", False) or getattr(snap, "draft", False):
        return ""
    if str(getattr(snap, "pr_state", "open") or "open").lower() != "open":
        return ""
    if getattr(snap, "mergeable", None) is False:
        return ""
    if getattr(snap, "reviews_complete", None) is False:
        return ""
    reviews = list(getattr(snap, "reviews", ()) or ())
    if outstanding_change_requests(reviews, getattr(snap, "author", "") or ""):
        return ""
    copilot = [
        (index, review) for index, review in enumerate(reviews, 1)
        if is_copilot_login(_review_login(review))
    ]
    if not copilot:
        return ""
    evidence = review_evidence([review for _, review in copilot])
    latest = None
    for item in evidence:
        if item.dismissed or normalize_review_state(item.state) == "PENDING":
            continue
        if latest is None or _later(item, latest):
            latest = item
    if latest is None or latest.commit_id != head:
        return ""
    state = normalize_review_state(latest.state)
    return state if state in ("APPROVED", "COMMENTED") else ""


def bypass_ready(snap: Any) -> bool:
    """Live snapshot proves a direct merge: mergeable, CI green and complete, gates met."""
    native = snap.observation.to_dict() if snap.observation is not None else None
    return (snap.mergeable is True and snap.checks_state == "success"
            and snap.checks_complete is True
            and (native is None or native["all_required_satisfied"] is True))


def required_checks_pass(provider: Any, repo: str, number: Any, head: str, **gate: Any) -> bool:
    """Fail-closed live proof that every required check passed on ``head``.

    The aggregate CI state only covers checks that reported; a required check
    that never reported must still keep a bypass approval out of ``needs-merge``.
    """
    probe = getattr(provider, "pull_required_checks", None)
    if probe is None and getattr(provider, "name", "") == "github":
        from functools import partial

        from .providers.base import run_cli
        from .providers.github_review_gate import pull_required_checks

        probe = partial(pull_required_checks, provider, invoke=run_cli)
    if probe is None or not head or number is None:
        return False
    try:
        return probe(repo, number, expected_head_sha=head, **gate) is True
    except Exception:
        return False


def bypass_occupancy(assess: bool, ready: bool, current: str) -> str:
    """Next step for a bypass-approved PR; unmet CI never reads as consent or merge."""
    if assess:
        return "needs-review-assessment"
    if ready:
        return "needs-merge"
    return "needs-ci" if current in ("needs-consent", "needs-merge") else current


def apply_bypass_approval(
    payload: dict[str, Any], approval: str | None, review_state: str = "COMMENTED",
    required_checks: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Mark a pr-watch payload's ``merge`` block approved via review bypass.

    Ready for a direct merge only when nothing else blocks: no conflict, hold,
    WIP or terminal state, mergeability confirmed, observed CI green and
    complete, ``required_checks`` live-proves every required check passed, and
    Copilot's on-head review is ``APPROVED``. A ``COMMENTED`` review keeps the
    findings-assessment gate (``needs-review-assessment``). A pending or
    failing build keeps the PR approved but not ready.
    """
    merge = payload.get("merge")
    if not approval or not isinstance(merge, dict):
        return payload
    if merge.get("merge_state") in ("merged", "closed") or merge.get("conflict") \
            or merge.get("held") or merge.get("wip"):
        return payload
    if str(merge.get("verdict") or "").upper() == "CHANGES_REQUESTED":
        return payload
    merge["approved_via_review_bypass"] = True
    merge["approval_basis"] = approval
    native_ok = merge.get("required_gates_satisfied", True) is not False
    # Never inherit readiness from the incoming payload: CI must be re-proven here,
    # and a COMMENTED review needs its findings assessed whatever CI's state.
    assess = review_state != "APPROVED"
    merge.update(eligible=False, ready_for_direct_merge=False, clear_to_merge=False,
                 review_assessment_required=assess)
    if assess:
        merge["reason"] = f"{approval}; assess Copilot's commented findings before direct merge"
    elif (
        payload.get("checks_state") == "success"
        and payload.get("checks_complete") is True
        and merge.get("mergeable") is True
        and native_ok
        and required_checks is not None and required_checks()
    ):
        merge.update(eligible=True, ready_for_direct_merge=True, clear_to_merge=True,
                     reason=approval)
    else:
        merge["reason"] = f"{approval}; waiting for green CI and required gates"
    from .pr_occupancy import occupancy_from_readiness

    merge = occupancy_from_readiness(merge)
    merge["occupancy"] = bypass_occupancy(assess, merge["ready_for_direct_merge"],
                                          str(merge.get("occupancy") or ""))
    payload["merge"] = merge
    return payload


class SnapshotRecorder:
    """Wrap a pr-watch ``fetch`` to remember the snapshot the wait ended on."""

    def __init__(self, fetch: Callable[[], Any]) -> None:
        self._fetch = fetch
        self.last: Any = None

    def __call__(self) -> Any:
        self.last = self._fetch()
        return self.last

    def apply(
        self, payload: dict[str, Any], flow: Any, bypass_note: str | None,
        required: Callable[[str], bool] | None = None,
    ) -> None:
        """Apply the bypass approval when the recorded snapshot is the payload's head."""
        final = self.last
        if final is not None and final.head_sha and final.head_sha == payload.get("head_sha"):
            state = bypass_review_state(flow, final, bypass_note)
            head = final.head_sha
            check = (lambda: required(head)) if required is not None else None
            apply_bypass_approval(payload, BYPASS_APPROVAL_LABEL if state else None, state,
                                  check)


def print_bypass_approval(merge: dict[str, Any], repo: str, pr: Any) -> None:
    """Name the bypass approval basis and, when clear, the next step."""
    if not merge.get("approved_via_review_bypass"):
        return
    basis = merge.get("approval_basis") or "approved via review bypass"
    merge_cmd = f"agent-worktrees pr-merge {repo} {pr} --now"
    if merge.get("ready_for_direct_merge"):
        print(f"pr-watch: NEXT -> {merge_cmd} ({basis})", file=sys.stderr)
    elif merge.get("review_assessment_required"):
        print(f"pr-watch: approval: {basis}; NEXT -> assess Copilot's findings "
              f"(agent-worktrees pr bar {repo} {pr}), then {merge_cmd}", file=sys.stderr)
    else:
        print(f"pr-watch: approval: {basis}", file=sys.stderr)


__all__ = [
    "BYPASS_APPROVAL_LABEL",
    "SnapshotRecorder",
    "apply_bypass_approval",
    "bypass_review_approval",
    "bypass_review_state",
    "is_copilot_login",
    "print_bypass_approval",
    "required_checks_pass",
    "self_merge_bypass_note",
]
