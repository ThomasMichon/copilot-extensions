"""Automatic release of lingering outbound PR claims backed by terminal PRs."""

from __future__ import annotations

from . import obligations, tracking, tracking_claims


_CONFIRMED_TERMINAL_PR_STATES = frozenset({"merged", "closed"})


def _terminal_pr_identities(record: tracking.WorktreeRecord) -> set[str]:
    """Collect normalized claim refs for every PR with provider-confirmed termination.

    ``closed`` is only ever set from a provider observation; ``merged`` requires
    explicit ``provider_confirmed_terminal=True`` so legacy or content-contained
    records (whose PR may still be open on the provider) keep their live claim.
    """
    identities: set[str] = set()
    for pr in record.prs:
        state = (pr.state or "").strip().lower()
        if state == "closed":
            pass
        elif state == "merged" and getattr(pr, "provider_confirmed_terminal", False):
            pass
        else:
            continue
        if pr.url:
            identities.add(pr.url.strip().rstrip("/").lower())
        if pr.repo and pr.number:
            identities.add(f"{pr.repo.strip()}#{pr.number}".lower())
            identities.add(f"pr:{pr.repo.strip()}#{pr.number}".lower())
        elif pr.number:
            identities.add(f"#{pr.number}")
    return identities


def release_cached_terminal_pr_claims(record: tracking.WorktreeRecord) -> list[str]:
    """Mark lingering live ``pr`` claims ``released`` when their cached PRRecord is terminal.

    Mutates ``record.resources`` in place without saving (callers persist under
    their existing record lock). Never touches open PRs, unknown provider states,
    or non-PR claims.
    """
    terminal = _terminal_pr_identities(record)
    if not terminal:
        return []

    released: list[str] = []
    for claim in record.resources:
        if claim.kind != "pr" or not claim.is_live:
            continue
        raw_ref = tracking_claims.decanonicalize_ref(
            claim.ref, expected_kinds=frozenset({"pr"})
        )
        normalized = raw_ref.strip().rstrip("/").lower()
        if normalized in terminal:
            settled = tracking.settle_resource_claim(
                record, claim.ref, obligations.RELEASED, save=False
            )
            if settled is not None:
                released.append(claim.ref)
    return released
