"""Wire evidence for one inventory observation, using monotonic expiry."""

from __future__ import annotations

from datetime import datetime, timezone
import time
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def freshness_fields(
    *,
    age: float | None,
    budget: float,
    last_attempt: str | None,
    last_success: str | None,
    in_flight: bool = False,
    healthy: bool = True,
) -> dict[str, Any]:
    return {
        "age_seconds": age,
        "last_attempt_at": last_attempt,
        "last_success_at": last_success,
        "in_flight": in_flight,
        "budget_s": budget,
        "state": "within_budget" if age is not None and age < budget
        else "refreshing_exceeded" if in_flight else "exceeded",
        "health": "degraded" if not healthy else "unknown" if age is None else "healthy",
    }


class Snapshot:
    """Evidence from a read performed for this response, not a retained lease."""

    def __init__(self, budget: float) -> None:
        self.started = time.monotonic()
        self.attempted_at = utc_now()
        self.budget = budget
        self.succeeded_at: str | None = None

    def finish(self, evidence: dict[str, Any]) -> None:
        if evidence.get("availability") == "available":
            self.succeeded_at = utc_now()

    def report(
        self, evidence: dict[str, Any], *, in_flight: bool = False,
    ) -> dict[str, Any]:
        return {
            **evidence,
            "authoritative": True,
            **freshness_fields(
                age=max(0.0, time.monotonic() - self.started) if self.succeeded_at else None,
                budget=self.budget, last_attempt=self.attempted_at,
                last_success=self.succeeded_at,
                in_flight=in_flight, healthy=self.succeeded_at is not None,
            ),
        }
