"""Wire models for represented SDK event ingestion."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, StrictBool, StrictInt, field_validator

from .cli_mode_models import RegisterLiveSessionRequest


class QualifiedLiveSessionRegistration(RegisterLiveSessionRequest):
    qualified_events: StrictBool = False


class SdkEventIn(BaseModel):
    """A raw SDK event; its opaque data and parent attribution reach the translator."""

    type: str
    data: dict[str, Any] = Field(default_factory=dict)
    timestamp: float | None = None
    id: str | None = None
    agentId: str | None = None

    @field_validator("timestamp", mode="before")
    @classmethod
    def numeric_timestamp(cls, value: Any) -> float | None:
        return value if type(value) in (int, float) else None


class SdkEventProducer(BaseModel):
    pid: StrictInt = Field(gt=0)
    process_started_at: float = Field(strict=True, gt=0, allow_inf_nan=False)


class IngestLiveEventsRequest(BaseModel):
    """A batch of SDK events pushed by a represented live session's extension."""

    events: list[SdkEventIn] = Field(default_factory=list)
    producer: SdkEventProducer | None = None
    replay_complete: StrictBool | None = None
    history_gap: StrictBool = False


class IngestLiveEventsResult(BaseModel):
    """Result of an ingest batch: how many bridge events it produced."""

    ok: bool = True
    session_id: str
    ingested: int
    last_id: int
    replay_accepted: bool | None = None
