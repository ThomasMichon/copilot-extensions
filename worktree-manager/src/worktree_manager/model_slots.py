"""Consumer-harness semantic model slots and role overrides for Worktree Manager.

Built-in defaults expose only the implicit ``default`` option (inheriting target
machine defaults). Consumer harness repositories opt in to explicit semantic
model slots and sparing role overrides by committing
``.copilot-extensions/worktree-manager/model-slots.toml`` with ``[[model_slots]]``
and optional ``[role_models]`` tables. User-local Manager settings do not define
model slots.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    tomllib: Any = importlib.import_module("tomllib")
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 only
    tomllib = importlib.import_module("tomli")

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
HARNESS_MODEL_SLOTS_RELPATH = Path(".copilot-extensions") / "worktree-manager" / "model-slots.toml"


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


DEFAULT_MODEL_SLOTS: tuple[ModelSlot, ...] = ()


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
    """Parse ``[[model_slots]]`` from a harness catalog, defaulting to ``()``."""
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


def parse_role_models(
    data: Mapping[str, Any], slots: Sequence[ModelSlot],
) -> dict[str, str]:
    """Parse optional ``[role_models]`` role-to-slot overrides from a harness catalog."""
    if "role_models" not in data:
        return {}
    raw = data["role_models"]
    if not isinstance(raw, Mapping):
        raise TypeError("role_models must be a TOML table")
    valid_ids = {slot.id for slot in slots}
    mapping: dict[str, str] = {}
    for raw_role, raw_slot in raw.items():
        if not isinstance(raw_role, str) or not raw_role.strip():
            raise ValueError("role_models keys must be non-empty strings")
        if not isinstance(raw_slot, str) or not raw_slot.strip():
            raise ValueError(f"role_models.{raw_role} must be a non-empty string")
        role = raw_role.strip()
        target = raw_slot.strip()
        if target.lower() != DEFAULT_SLOT_ID and target not in valid_ids:
            raise ValueError(f"role_models.{role} references unknown model slot: {target!r}")
        mapping[role] = DEFAULT_SLOT_ID if target.lower() == DEFAULT_SLOT_ID else target
    return mapping


def harness_model_slots_path(repo_root: Path) -> Path:
    """Return the consumer-harness model-slots catalog path for *repo_root*."""
    return repo_root / HARNESS_MODEL_SLOTS_RELPATH


def load_harness_model_catalog(
    repo_root: Path | None,
) -> tuple[tuple[ModelSlot, ...], dict[str, str]]:
    """Load ``(model_slots, role_models)`` from *repo_root*'s harness catalog."""
    if repo_root is None:
        return DEFAULT_MODEL_SLOTS, {}
    path = harness_model_slots_path(repo_root)
    if not path.is_file():
        return DEFAULT_MODEL_SLOTS, {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"could not read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain TOML tables")
    unknown_sections = set(data) - {"model_slots", "role_models"}
    if unknown_sections:
        raise ValueError(f"unknown model-slots catalog section: {min(unknown_sections)}")
    slots = parse_model_slots(data)
    roles = parse_role_models(data, slots)
    return slots, roles


def _resolve_project_repo_root(
    project: str | None = None, *, repo_root: Path | None = None,
) -> Path | None:
    if repo_root is not None:
        return repo_root
    target = (project or "").strip()
    if not target:
        try:
            from .production_picker import context

            target = context.project()
        except Exception:
            return None
    try:
        from .production_picker import project_config

        resolved = project_config._repo_dir(target).strip()
        if resolved:
            return Path(resolved)
    except Exception:
        return None
    return None


def configured_model_slots(
    project: str | None = None, *, repo_root: Path | None = None,
) -> tuple[ModelSlot, ...]:
    """Load consumer-harness model slots for *project* / *repo_root*, falling back to ``()``."""
    root = _resolve_project_repo_root(project, repo_root=repo_root)
    if root is None:
        return DEFAULT_MODEL_SLOTS
    try:
        slots, _roles = load_harness_model_catalog(root)
        return slots
    except (TypeError, ValueError) as exc:
        logging.getLogger(__name__).warning(
            "Falling back to default-only model selector due to harness catalog error: %s", exc,
        )
        return DEFAULT_MODEL_SLOTS


def configured_role_models(
    project: str | None = None, *, repo_root: Path | None = None,
) -> dict[str, str]:
    """Load consumer-harness ``[role_models]`` overrides for *project* / *repo_root*."""
    root = _resolve_project_repo_root(project, repo_root=repo_root)
    if root is None:
        return {}
    try:
        _slots, roles = load_harness_model_catalog(root)
        return roles
    except (TypeError, ValueError) as exc:
        logging.getLogger(__name__).warning(
            "Ignoring unreadable harness role_models catalog: %s", exc,
        )
        return {}


def resolve_slot(
    slot_id: str | None,
    slots: Sequence[ModelSlot] | None = None,
    *,
    project: str | None = None,
    repo_root: Path | None = None,
) -> ModelSlot | None:
    """Resolve a semantic slot ID to its :class:`ModelSlot`, or ``None`` for default."""
    if slot_id is None:
        return None
    cleaned = slot_id.strip()
    if not cleaned or cleaned.lower() == DEFAULT_SLOT_ID:
        return None
    catalog = (
        tuple(slots)
        if slots is not None
        else configured_model_slots(project=project, repo_root=repo_root)
    )
    for slot in catalog:
        if slot.id == cleaned:
            return slot
    raise ValueError(f"unknown model slot: {cleaned!r}")


def resolve_role_slot(
    role: str,
    *,
    project: str | None = None,
    repo_root: Path | None = None,
) -> ModelSlot | None:
    """Resolve a named agent role to its consumer-harness :class:`ModelSlot`, or ``None``."""
    cleaned = role.strip()
    if not cleaned:
        return None
    root = _resolve_project_repo_root(project, repo_root=repo_root)
    if root is None:
        return None
    slots, roles = load_harness_model_catalog(root)
    slot_id = roles.get(cleaned)
    if not slot_id or slot_id == DEFAULT_SLOT_ID:
        return None
    return resolve_slot(slot_id, slots=slots)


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
