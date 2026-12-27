"""Additive preference policy fields shared by API and configuration models."""

from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator

PreferenceSource = Literal["caller-settings", "target-settings"]
SessionMode = Literal["acp", "cli"]
SessionVenue = Literal["codespace", "container", "ssh", "local"]
SessionRepo = Annotated[
    str, StringConstraints(strict=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*(/[A-Za-z0-9][A-Za-z0-9_.-]*)?$")
]


class AcpDefaults(BaseModel):
    """Default ACP model/effort selections applied when a session omits overrides."""

    model_config = {"extra": "forbid", "hide_input_in_errors": True}
    model: str | None = None
    reasoning_effort: str | None = None

    @field_validator("model", "reasoning_effort", mode="before")
    @classmethod
    def _validate_non_empty(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("must be a string")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("must be a non-empty string")
        return cleaned

    def as_config_map(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if self.model is not None:
            out["model"] = self.model
        if self.reasoning_effort is not None:
            out["reasoning_effort"] = self.reasoning_effort
        return out


class RepoSessionModes(BaseModel):
    """Exact, case-sensitive new-session preferences for one repository."""

    model_config = {"extra": "forbid", "hide_input_in_errors": True}
    default: SessionMode | None = None
    venues: dict[SessionVenue, SessionMode] = Field(default_factory=dict)


class SessionModes(RepoSessionModes):
    repos: dict[SessionRepo, RepoSessionModes] = Field(default_factory=dict)


class PreferenceRequestFields(BaseModel):
    preference_source: PreferenceSource | None = None
    context: str | None = None


class PreferencePolicyFields(BaseModel):
    preference_source: PreferenceSource = "caller-settings"
