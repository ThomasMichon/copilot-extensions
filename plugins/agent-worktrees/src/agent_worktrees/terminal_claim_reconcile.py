"""Automatic release of lingering outbound PR claims backed by terminal PRs."""

from __future__ import annotations

import re

from . import obligations, tracking, tracking_claims

_GITHUB_PULL_URL_RE = re.compile(
    r"^https?://github\.com/([^/]+/[^/]+)/pull/(\d+)$", re.IGNORECASE
)


def _terminal_pr_identities(record: tracking.WorktreeRecord) -> set[str]:
    """Collect normalized claim refs for every PR with provider-confirmed termination.

    ``closed`` is only ever set from a provider observation; ``merged`` requires
    explicit ``provider_confirmed_terminal=True`` so legacy or content-contained
    records (whose PR may still be open on the provider) keep their live claim.
    Provider-free ``owner/repo#number`` shorthand is derived only from an exact
    ``github.com`` pull URL so a closed PR on another host (e.g. Gitea) can
    never release an unrelated open GitHub PR claim sharing the same number.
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
        url_norm = pr.url.strip().rstrip("/").lower() if pr.url else ""
        if url_norm:
            identities.add(url_norm)
            gh_match = _GITHUB_PULL_URL_RE.match(url_norm)
            if gh_match is not None:
                slug = f"{gh_match.group(1)}#{gh_match.group(2)}".lower()
                identities.add(slug)
                identities.add(f"pr:{slug}")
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
