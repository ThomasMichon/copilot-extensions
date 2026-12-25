"""Opt-in compact inventory with finite traversal and accepted-prefix retention."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
import subprocess
import time
from typing import Any

from .base import run_cli
from .github_batch_decode import Quota, timestamp
from .github_batch_http import Backoff, query_backoff, read_inventory_query
from .github_batch_query import API_BASE, ENDPOINT
from .github_inventory_query import PROFILE, Page, validate_selection
from .observation_credentials import (
    CredentialSource, ObservationAdmissionDeferred, ObservationCredentialError, ObservationCredentials,
)
from .observation_inventory import MAX_PAGES, PAGE_SIZE


@dataclass
class _Traversal:
    numbers: list[int] = field(default_factory=list)
    cursors: set[str] = field(default_factory=set)
    total: int | None = None
    cursor: str | None = None
    pages: int = 0

    def append(self, page: Page) -> None:
        count = len(self.numbers) + len(page.numbers)
        if (
            self.total is not None and page.total != self.total
            or count > page.total or page.has_next != (count < page.total)
            or len(set(page.numbers)) != len(page.numbers)
            or set(page.numbers).intersection(self.numbers)
            or page.cursor is not None and page.cursor in self.cursors
        ):
            raise ValueError("inconsistent inventory traversal")
        self.numbers.extend(page.numbers)
        if page.cursor is not None:
            self.cursors.add(page.cursor)
        self.total, self.cursor = page.total, page.cursor
        self.pages += 1


def validate_budget(max_pages: int, max_pulls: int) -> None:
    """Validate the optional profile's existing page and member limits."""
    if (
        type(max_pages) is not int or not 1 <= max_pages <= MAX_PAGES
        or type(max_pulls) is not int or not 1 <= max_pulls <= 1000
    ):
        raise ValueError("invalid compact inventory budget")


def inventory(
    repository: str, *, credential_source: CredentialSource, api_base: str = API_BASE,
    max_pages: int = 4, max_pulls: int = 200, page_size: int = PAGE_SIZE,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Collect membership, not snapshots; never retry or fall back to REST."""
    validate_selection(repository, page_size, api_base)
    validate_budget(max_pages, max_pulls)
    now = time.monotonic()
    deadline = now + 60 if deadline is None else deadline
    if (
        not callable(credential_source) or type(deadline) not in (int, float)
        or not math.isfinite(deadline) or not now < deadline <= now + 60
    ):
        raise ValueError("invalid compact inventory operation deadline")
    credentials = ObservationCredentials(
        credential_source, provider="github", api_base=API_BASE, repository=repository,
        max_requests=max_pages,
    )
    traversal = _Traversal()
    quota: Quota | None = None
    backoff: Backoff | None = None
    admission: ObservationAdmissionDeferred | None = None
    attempts = points = 0
    launched = False

    def invoke(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal launched
        launched = True
        return run_cli(*args, **kwargs)

    outcome, error = "partial", "page-limit"
    for _ in range(max_pages):
        if time.monotonic() >= deadline:
            error = "operation-budget-exhausted"
            break
        size = min(page_size, max_pulls - len(traversal.numbers))
        try:
            attempts += 1
            reply = read_inventory_query(
                repository, size, traversal.cursor,
                credentials=credentials, deadline=deadline, invoke=invoke,
            )
            backoff = query_backoff(reply)
            if backoff is not None:
                error = backoff.reason
                break
            if reply.status != 200:
                error = "provider-unavailable"
                break
            if (
                reply.primary_exhausted and reply.primary_reset is not None
                and reply.primary_reset > time.time()
            ):
                backoff = Backoff("graphql-primary", reply.primary_reset, "primary-exhausted")
            data = reply.value.get("data") if isinstance(reply.value, dict) else None
            if not isinstance(data, dict):
                raise ValueError("missing inventory query data")
            current_quota = Quota.decode(data.get("rateLimit"))
            reset = timestamp(current_quota.reset_at)
            if reset <= time.time():
                raise ValueError("stale inventory query quota")
            quota = current_quota
            points += quota.cost
            if quota.remaining == 0:
                backoff = Backoff(
                    "graphql-primary", max(reset, backoff.not_before if backoff else reset),
                    "primary-exhausted",
                )
            page = Page.decode(reply.value, repository, size)
            if time.monotonic() >= deadline:
                error = "operation-budget-exhausted"
                break
            traversal.append(page)
            if not page.has_next:
                outcome, error = "complete", ""
                break
            if backoff is not None:
                error = backoff.reason
                break
            if len(traversal.numbers) == max_pulls:
                error = "pull-limit"
                break
        except ObservationAdmissionDeferred as denial:
            admission = denial
            error = "local-admission-deferred"
            break
        except ObservationCredentialError:
            error = "credential-or-transport-unavailable" if launched else "no-query-launched"
            break
        except (ValueError, TypeError, AttributeError, KeyError):
            error = "invalid-provider-evidence"
            break
    if time.monotonic() >= deadline and error not in ("no-query-launched", "local-admission-deferred"):
        outcome, error = "partial", "operation-budget-exhausted"
    if outcome != "complete" and not traversal.pages:
        outcome = "unavailable"
    return {
        "schema": "agent-worktrees.pr-inventory-query", "version": 1, "profile": PROFILE,
        "provider": "github", "api_base": API_BASE, "endpoint": ENDPOINT, "repo": repository,
        "outcome": outcome, "numbers": traversal.numbers, "pages": traversal.pages, "error": error,
        "total_count": traversal.total, "max_pages": max_pages, "max_pulls": max_pulls,
        "page_size": page_size, "quota": asdict(quota) if quota is not None else None,
        "backoff": asdict(backoff) if backoff is not None else None,
        "credential_acquisitions": credentials.requests, "query_attempts": attempts,
        "validated_primary_points": points,
        **({"read_deferral": admission.document()} if admission is not None else {}),
    }
