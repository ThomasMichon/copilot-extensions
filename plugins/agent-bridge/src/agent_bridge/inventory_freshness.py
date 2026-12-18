"""Wire evidence for one inventory observation, using monotonic expiry."""

from __future__ import annotations

import time
from typing import Any

from .routes.worktree_refresh import freshness_fields, utc_now

class Snapshot:
    """Evidence from a read performed for this response, not a retained lease."""

    def __init__(self, budget: float) -> None:
        self.started = time.monotonic()
        self.attempted_at = utc_now()
        self.budget = budget
        self.succeeded_at: str | None = None
        self.finished = False

    def finish(self, evidence: dict[str, Any]) -> None:
        self.finished = True
        if evidence.get("availability") == "available":
            self.succeeded_at = utc_now()

    def report(
        self, evidence: dict[str, Any], *, sampled_at: float, in_flight: bool = False,
    ) -> dict[str, Any]:
        return {
            **evidence,
            "authoritative": True,
            **freshness_fields(
                age=max(0.0, sampled_at - self.started)
                if self.succeeded_at and evidence.get("availability") == "available" else None,
                budget=self.budget, last_attempt=self.attempted_at,
                last_success=self.succeeded_at,
                in_flight=in_flight, healthy=evidence.get("availability") == "available",
            ),
        }
