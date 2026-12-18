"""Hub-local monotonic expiry of a spoke publication."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .federation_freshness import VERSION, CoveragePublication


@dataclass
class RetainedCoverage:
    publication: CoveragePublication
    received_at: float
    expired: frozenset[str] = field(default_factory=frozenset)

    def expired_at(self, now: float) -> frozenset[str]:
        elapsed = max(0.0, now - self.received_at)
        return frozenset(
            source.name for source in self.publication.sources
            if source.state == "within_budget" and source.remaining_s <= elapsed
        )

    def render(self, now: float) -> dict[str, Any]:
        elapsed = max(0.0, now - self.received_at)
        sources = [source.aged(elapsed) for source in self.publication.sources]
        sample = self.publication.complete_at_sample
        expired = any(
            before.authoritative and after.state != "within_budget"
            and (sample is True or before.state == "within_budget")
            for before, after in zip(self.publication.sources, sources, strict=True)
        )
        return {
            "status": "expired" if expired else "observed" if sample is not None else "unconfirmed",
            "revision": self.publication.revision,
            "complete_at_sample": sample,
            "activity_complete_at_sample": self.publication.activity_complete,
            "sources": [source.model_dump(mode="json") for source in sources],
        }


@dataclass
class SpokeCoverage:
    revision: int = 0
    retained: RetainedCoverage | None = None

    def render(self, spoke_id: str, epoch: str, status: str, now: float) -> dict[str, Any]:
        return {
            "version": VERSION,
            "spoke_id": spoke_id,
            "epoch": epoch,
            # There is no measured upper bound for one-way carrier delay.
            "confidence": "advisory",
            **(
                self.retained.render(now) if status == "connected" and self.retained else {
                    "status": "unconfirmed" if status == "connected" else "withdrawn",
                    "reason": "awaiting_publication" if status == "connected" else status,
                    "revision": self.revision or None,
                    "complete_at_sample": None,
                    "activity_complete_at_sample": None,
                    "sources": [],
                }
            ),
        }
