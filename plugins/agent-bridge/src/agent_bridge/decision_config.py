"""Configuration models for the resident agent-bridge decision router."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from .install_paths import effective_config_dir

DEFAULT_DECISION_PRIMARY_MODEL = "microsoft-decision-1-1"
DEFAULT_DECISION_FALLBACK_MODEL = "gpt-6-luna-decisions"
DEFAULT_SHADOW_LOG_MAX_BYTES = 10 * 1024 * 1024


class DecisionThresholds(BaseModel):
    """Calibrated probability gates governing fail-closed prompt routing."""

    model_config = {"extra": "forbid"}

    tau_ask: float = Field(default=0.65, ge=0.0, le=1.0)
    tau_target: float = Field(default=0.70, ge=0.0, le=1.0)
    delta_margin: float = Field(default=0.20, ge=0.0, le=1.0)
    tau_safety: float = Field(default=0.25, ge=0.0, le=1.0)
    tau_ambig: float = Field(default=0.35, ge=0.0, le=1.0)
    duplicate_spawn_guard: float = Field(default=0.25, ge=0.0, le=1.0)
    bucket_pass_threshold: float = Field(default=0.05, ge=0.0, le=1.0)


class DecisionRouterConfig(BaseModel):
    """Opt-in / lazy-started configuration for the resident decision engine."""

    model_config = {"extra": "forbid", "hide_input_in_errors": True}

    enabled: bool = Field(
        default=True,
        description="Allow lazy-starting the persistent decision RPC client on demand.",
    )
    primary_model: str = Field(
        default=DEFAULT_DECISION_PRIMARY_MODEL,
        min_length=1,
        description="Default decision model ID used for decisions.ask.",
    )
    fallback_model: str | None = Field(
        default=DEFAULT_DECISION_FALLBACK_MODEL,
        description="Optional fallback decision model when primary is unavailable.",
    )
    copilot_command: list[str] = Field(
        default_factory=lambda: ["copilot", "--headless", "--stdio"],
        description="Command launching the headless Copilot JSON-RPC server.",
    )
    rpc_timeout_s: float = Field(default=15.0, gt=0.0, le=30.0, allow_inf_nan=False)
    max_retries: int = Field(default=2, ge=0, le=5)
    snapshot_max_age_s: float = Field(default=120.0, gt=0.0, allow_inf_nan=False)
    wave1_max_worktrees: int = Field(default=150, ge=1, le=500)
    wave2_max_finalists: int = Field(
        default=24,
        ge=4,
        le=30,
        description="Hard cap on Wave 2 candidates so decisions.ask never exceeds 32 questions.",
    )
    enrichment_files: list[str] = Field(
        default_factory=list,
        description="Optional read-only JSON files providing holds, glossaries, and notes.",
    )
    shadow_log_path: str | None = Field(
        default=None,
        description="Shadow-eval JSONL path (None uses <config_dir>/decision-shadow.jsonl; "
        "empty string disables logging).",
    )
    shadow_log_max_bytes: int = Field(
        default=DEFAULT_SHADOW_LOG_MAX_BYTES,
        ge=1024,
        description="Rotate shadow-eval JSONL when file size exceeds this byte cap.",
    )
    thresholds: DecisionThresholds = Field(default_factory=DecisionThresholds)

    @field_validator("copilot_command")
    @classmethod
    def _check_copilot_command(cls, value: list[str]) -> list[str]:
        if not value or not all(isinstance(part, str) and part.strip() for part in value):
            raise ValueError("copilot_command must be a non-empty list of non-blank strings")
        return value

    @field_validator("fallback_model")
    @classmethod
    def _normalize_fallback_model(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @model_validator(mode="after")
    def _check_distinct_fallback(self) -> DecisionRouterConfig:
        if self.fallback_model == self.primary_model:
            self.fallback_model = None
        return self

    def resolved_shadow_log_path(self) -> Path | None:
        """Resolve the shadow-eval JSONL destination, or None when disabled."""
        if self.shadow_log_path == "":
            return None
        if self.shadow_log_path is not None:
            return Path(self.shadow_log_path).expanduser()
        return effective_config_dir() / "decision-shadow.jsonl"


def summarize_decision_config(cfg: DecisionRouterConfig) -> dict[str, Any]:
    """Return a non-sensitive diagnostic summary for health/status surfaces."""
    return {
        "enabled": cfg.enabled,
        "primary_model": cfg.primary_model,
        "fallback_model": cfg.fallback_model,
        "wave2_max_finalists": cfg.wave2_max_finalists,
        "enrichment_files_count": len(cfg.enrichment_files),
    }
