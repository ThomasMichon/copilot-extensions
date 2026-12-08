"""Semantic model slots and slot-to-pin mapping for Worktree Manager.

Exposes semantic model slots (configured in ``~/.worktree-manager/config.toml``
via ``[[model_slots]]``, or using the built-in 4-slot defaults) so the New
Worktree dialog and launch APIs let operators choose a semantic slot while the
underlying Copilot CLI model/effort/Fusion/context pins can float in config.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_ALLOWED_SLOT_KEYS = frozenset({
    "id",
    "label",
    "model",
    "reasoning_effort",
    "fusion_tier",
    "context_tier",
    "description",
})

_REJECTED_COPILOT_FLAGS = frozenset({
    "--acp",
    "--stdio",
    "-p",
    "--prompt",
    "-i",
    "--interactive",
})

DEFAULT_SLOT_ID = "default"


@dataclass(frozen=True)
class ModelSlot:
    """One semantic model slot mapped to explicit Copilot CLI launch pins."""

    id: str
    label: str
    model: str
    reasoning_effort: str = ""
    fusion_tier: str = ""
    context_tier: str = ""
    description: str = ""

    def copilot_args(self) -> tuple[str, ...]:
        """Return the explicit Copilot CLI flags for this slot's pin."""
        args: list[str] = ["--model", self.model]
        if self.reasoning_effort:
            args.extend(["--reasoning-effort", self.reasoning_effort])
        if self.fusion_tier:
            args.extend(["--fusion-tier", self.fusion_tier])
        if self.context_tier:
            args.extend(["--context", self.context_tier])
        return tuple(args)

    def summary_hint(self) -> str:
        """Compact one-line summary of the pinned model/effort/tier/context."""
        if self.description:
            return self.description
        bits = [self.model]
        if self.fusion_tier:
            bits.append(f"fusion {self.fusion_tier}")
        if self.reasoning_effort:
            bits.append(self.reasoning_effort)
        if self.context_tier:
            bits.append(self.context_tier.replace("_", " "))
        return " · ".join(bits)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "fusion_tier": self.fusion_tier,
            "context_tier": self.context_tier,
            "description": self.description,
            "copilot_args": list(self.copilot_args()),
        }


DEFAULT_MODEL_SLOTS: tuple[ModelSlot, ...] = (
    ModelSlot(
        id="copilot-fusion-max",
        label="Copilot Fusion Max",
        model="auto",
        fusion_tier="max",
        context_tier="long_context",
    ),
    ModelSlot(
        id="gemini-neon-high",
        label="Gemini Neon High",
        model="gemini-4-neon",
        reasoning_effort="high",
        context_tier="long_context",
    ),
    ModelSlot(
        id="gpt-astra-high",
        label="GPT Astra High",
        model="gpt-6.2-astra",
        reasoning_effort="high",
        context_tier="long_context",
    ),
    ModelSlot(
        id="gpt-sol-medium",
        label="GPT Sol Medium",
        model="gpt-6.1-sol",
        reasoning_effort="medium",
        context_tier="long_context",
    ),
)


def _clean_field(
    table: Mapping[str, Any], key: str, *, required: bool = False, reject_leading_dash: bool = True,
) -> str:
    raw = table.get(key, "")
    if raw is None:
        raw = ""
    if not isinstance(raw, str):
        raise TypeError(f"model_slots.{key} must be a string")
    value = raw.strip()
    if required and not value:
        raise ValueError(f"model_slots.{key} must be a non-empty string")
    if value and reject_leading_dash and value.startswith("-"):
        raise ValueError(f"model_slots.{key} must not start with '-'")
    return value


def parse_model_slots(data: Mapping[str, Any]) -> tuple[ModelSlot, ...]:
    """Parse ``[[model_slots]]`` from ``config.toml``, defaulting to :data:`DEFAULT_MODEL_SLOTS`."""
    if "model_slots" not in data:
        return DEFAULT_MODEL_SLOTS
    raw = data["model_slots"]
    if not isinstance(raw, list):
        raise TypeError("model_slots must be an array of TOML tables")
    slots: list[ModelSlot] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            raise TypeError(f"model_slots[{index}] must be a TOML table")
        unknown = set(entry) - _ALLOWED_SLOT_KEYS
        if unknown:
            raise ValueError(f"unknown model_slots setting: {min(unknown)}")
        slot_id = _clean_field(entry, "id", required=True)
        if slot_id.lower() == DEFAULT_SLOT_ID:
            raise ValueError("model_slots.id cannot be reserved 'default'")
        if slot_id in seen:
            raise ValueError(f"duplicate model_slots.id: {slot_id!r}")
        seen.add(slot_id)
        slots.append(
            ModelSlot(
                id=slot_id,
                label=_clean_field(entry, "label", required=True, reject_leading_dash=False),
                model=_clean_field(entry, "model", required=True),
                reasoning_effort=_clean_field(entry, "reasoning_effort"),
                fusion_tier=_clean_field(entry, "fusion_tier"),
                context_tier=_clean_field(entry, "context_tier"),
                description=_clean_field(entry, "description", reject_leading_dash=False),
            )
        )
    return tuple(slots)


def configured_model_slots(root: Path | None = None) -> tuple[ModelSlot, ...]:
    """Load operator-configured model slots, falling back to defaults if config is unreadable."""
    from . import manager_config

    try:
        return manager_config.load_config(root).model_slots
    except manager_config.ManagerConfigError as exc:
        logging.getLogger(__name__).warning(
            "Falling back to default model slots due to Manager configuration error: %s", exc,
        )
        return DEFAULT_MODEL_SLOTS


def resolve_slot(
    slot_id: str | None, slots: Sequence[ModelSlot] | None = None,
) -> ModelSlot | None:
    """Resolve a semantic slot ID to its :class:`ModelSlot`, or ``None`` for facility default."""
    if slot_id is None:
        return None
    cleaned = slot_id.strip()
    if not cleaned or cleaned.lower() == DEFAULT_SLOT_ID:
        return None
    catalog = tuple(slots) if slots is not None else configured_model_slots()
    for slot in catalog:
        if slot.id == cleaned:
            return slot
    raise ValueError(f"unknown model slot: {cleaned!r}")


def validate_passthrough_args(copilot_args: Sequence[str] | None) -> tuple[str, ...]:
    """Validate optional Copilot CLI passthrough arguments before engine forwarding."""
    if not copilot_args:
        return ()
    cleaned: list[str] = []
    for arg in copilot_args:
        if not isinstance(arg, str) or not arg.strip():
            raise ValueError("copilot_args entries must be non-empty strings")
        token = arg.strip()
        if token.split("=", 1)[0] in _REJECTED_COPILOT_FLAGS:
            raise ValueError(f"copilot_args entry {token!r} is not allowed on interactive launches")
        cleaned.append(token)
    return tuple(cleaned)
