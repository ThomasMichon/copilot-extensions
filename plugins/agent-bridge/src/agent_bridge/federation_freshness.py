"""Bounded federation coverage evidence, separate from routable inventory."""

from __future__ import annotations

from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

CAPABILITY: Final = "inventory_freshness"
VERSION = 1
EVENT = "inventory_freshness_changed"
MAX_SOURCES = 128
MAX_VALIDITY_S = 3600.0
SNAPSHOT_SOURCES = ("managed", "session_host", "standalone_session_host", "extension")

SourceName = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:@-]*$")]
FreshnessState = Literal["within_budget", "exceeded", "refreshing_exceeded", "unknown"]
SourceHealth = Literal["healthy", "degraded", "unknown"]


def supports_freshness(capabilities: dict[str, object]) -> bool:
    value = capabilities.get(CAPABILITY)
    return type(value) is int and value == VERSION


class CoverageSource(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: SourceName
    authoritative: bool
    state: FreshnessState
    health: SourceHealth
    remaining_s: float = Field(ge=0, le=MAX_VALIDITY_S)

    def aged(self, elapsed: float) -> CoverageSource:
        if self.state != "within_budget":
            return self
        remaining = max(0.0, self.remaining_s - elapsed)
        return self.model_copy(update={
            "remaining_s": remaining,
            "state": "within_budget" if remaining else "exceeded",
        })

    @model_validator(mode="after")
    def _require_budget(self) -> CoverageSource:
        if (self.state == "within_budget") != (self.remaining_s > 0):
            raise ValueError("only within-budget evidence has remaining validity")
        return self


class CoveragePublication(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    revision: int = Field(ge=1, le=2**63 - 1)
    complete_at_sample: bool | None
    activity_complete: bool | None
    sources: list[CoverageSource] = Field(max_length=MAX_SOURCES)

    @model_validator(mode="after")
    def _unique_sources(self) -> CoveragePublication:
        if len({source.name for source in self.sources}) != len(self.sources):
            raise ValueError("duplicate coverage source")
        if self.complete_at_sample is True and not all(
            any(source.name == name and source.authoritative for source in self.sources)
            for name in SNAPSHOT_SOURCES
        ):
            raise ValueError("complete coverage requires all local snapshot sources")
        if self.activity_complete is True and self.complete_at_sample is not True:
            raise ValueError("qualified activity requires complete source evidence")
        return self
