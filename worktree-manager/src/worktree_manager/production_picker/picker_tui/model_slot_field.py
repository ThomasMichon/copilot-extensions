"""Compact semantic model-slot selector for the New Worktree dialog."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any

from rich.text import Text
from textual.widgets import RadioButton, RadioSet, Static  # type: ignore[import-not-found]

from ...model_slots import ModelSlot
from .engine_helpers import C_LABEL, C_META


def compose_model_selector(slots: Sequence[ModelSlot]) -> Iterator[Any]:
    """Yield the label + ``RadioSet`` widgets for selecting a semantic model slot."""
    if not slots:
        return
    yield Static("Model:", id="scope-model-label")
    buttons: list[RadioButton] = [
        RadioButton(
            Text.assemble(("Default", C_LABEL), ("  facility settings", C_META)),
            value=True,
        ),
    ]
    for slot in slots:
        buttons.append(
            RadioButton(
                Text.assemble((slot.label, C_LABEL), ("  " + slot.summary_hint(), C_META)),
                value=False,
            )
        )
    yield RadioSet(*buttons, id="scope-model")


def selected_model_slot(
    radio_set: RadioSet | None, slots: Sequence[ModelSlot],
) -> ModelSlot | None:
    """Return the selected :class:`ModelSlot`, or ``None`` when Default is active."""
    if radio_set is None or not slots:
        return None
    idx = radio_set.pressed_index
    if idx is None or idx <= 0:
        return None
    slot_idx = idx - 1
    if 0 <= slot_idx < len(slots):
        return slots[int(slot_idx)]
    return None


def read_selected_slot(screen: object, slots: Sequence[ModelSlot]) -> ModelSlot | None:
    """Safely read the active :class:`ModelSlot` from *screen*'s ``#scope-model`` widget."""
    if not slots:
        return None
    query_one = getattr(screen, "query_one", None)
    if not callable(query_one):
        return None
    try:
        radio = query_one("#scope-model", RadioSet)
    except (LookupError, RuntimeError):
        return None
    return selected_model_slot(radio, slots)

