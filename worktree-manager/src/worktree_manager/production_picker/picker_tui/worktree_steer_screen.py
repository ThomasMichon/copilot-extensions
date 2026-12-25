"""Textual modal screen for Worktree-Level "Slow Chat" Steering Cards.

Reuses ``FieldQuestionsMixin`` (``field_questions.py``), ``compose_field``
(``field_widgets.py``), and ``SteerButtonRow`` / ``ResetConfirmScreen``
(``steering.py``) so all four ``agent-dispatch`` ``request_input`` field types
(``text``, ``textarea``, ``choice`` + ``allow_other``, ``multichoice`` +
``allow_other``) and one-level ``show_when`` conditionals render identically
across task and worktree steering surfaces.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, ClassVar, Literal

from rich.text import Text
from textual.app import ComposeResult  # type: ignore[import-not-found]
from textual.binding import Binding  # type: ignore[import-not-found]
from textual.containers import Vertical, VerticalScroll  # type: ignore[import-not-found]
from textual.screen import ModalScreen  # type: ignore[import-not-found]
from textual.widgets import Static, TabbedContent, TabPane  # type: ignore[import-not-found]

from .engine_focus import FocusGroup
from .engine_helpers import C_DIM, C_HEADER, C_PULSE_AWAIT, C_WARN
from .field_questions import FieldQuestionsMixin
from .field_widgets import compose_field
from .steering import (
    ResetConfirmScreen,
    SteerButtonRow,
    _card_markdown,
    _normalize_form_fields,
)
from .worktree_steer_client import WorktreeSteerRecord

WorktreeSteerActionKind = Literal["submit", "save", "clear_draft", "withdraw", "defer"]

_VALID_FIELD_TYPES: frozenset[str] = frozenset({"text", "textarea", "choice", "multichoice"})
_CHOICE_TYPES: frozenset[str] = frozenset({"choice", "multichoice"})


@dataclass(frozen=True)
class WorktreeSteerAction:
    """Operator action returned when :class:`WorktreeSteerScreen` dismisses."""

    action: WorktreeSteerActionKind
    record: WorktreeSteerRecord
    values: dict[str, Any]
    reason: str = ""
    draft_values: dict[str, Any] | None = None


def inspect_request_input(raw: object) -> tuple[list[dict[str, Any]], str | None]:
    """Validate ``card.request_input`` strictly before composing form controls.

    Returns ``(normalized_fields, None)`` for valid empty or structured specs.
    Returns ``([], error_reason)`` when ``raw`` is malformed or carries an
    unrecognized field type so the modal fails closed to context-only inspection
    instead of rendering broken widgets.
    """
    if raw is None:
        return [], None
    if not isinstance(raw, list):
        return [], "Unrecognized request_input schema (expected field list)."
    if not raw:
        return [], None
    names: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            return [], "Unrecognized request_input entry (expected field mapping)."
        name = item.get("name")
        ftype = item.get("type")
        if not isinstance(name, str) or not name.strip():
            return [], "Unrecognized request_input entry (missing field name)."
        if name in names or name.strip() != name:
            return [], "Unrecognized request_input entry (invalid or duplicate field name)."
        names.add(name)
        if not isinstance(ftype, str) or ftype not in _VALID_FIELD_TYPES:
            return [], f"Unrecognized request_input field type {ftype!r}."
        if ftype in _CHOICE_TYPES:
            opts = item.get("options")
            if (
                not isinstance(opts, list) or not opts
                or not all(isinstance(o, str) and o.strip() for o in opts)
            ):
                return [], f"Choice field {name!r} has invalid options."
    normalized = _normalize_form_fields(raw)
    for field in normalized:
        if field["type"] in _CHOICE_TYPES:
            field["options"] = list(dict.fromkeys(field["options"]))
    if len(normalized) != len(raw):
        return [], "Unrecognized request_input schema."
    if any(
        original.get("show_when") != field.get("show_when")
        for original, field in zip(raw, normalized, strict=True)
    ):
        return [], "Unrecognized request_input condition."
    return normalized, None


def _relative_age_text(created_at: float, *, now: float | None = None) -> str:
    if created_at <= 0:
        return ""
    cur = time.time() if now is None else now
    elapsed = max(0.0, cur - created_at)
    if elapsed < 60:
        return "<1m"
    if elapsed < 3600:
        return f"{int(elapsed // 60)}m"
    if elapsed < 86400:
        return f"{int(elapsed // 3600)}h"
    return f"{int(elapsed // 86400)}d"


class WithdrawConfirmScreen(ModalScreen[bool]):  # type: ignore[misc]
    """Explicit confirmation gate before withdrawing an active steering card.

    Defaults focus to *Stay* so a reflexive Enter never withdraws an agent's
    open steering request.
    """

    CSS = """
    WithdrawConfirmScreen { align: center middle; background: $background 55%; }
    WithdrawConfirmScreen > #withdraw-frame {
        width: 58; height: auto; border: round #ff5f5f;
        background: $surface; padding: 1 2;
    }
    WithdrawConfirmScreen #withdraw-prompt { height: auto; padding: 0 0 1 0; }
    WithdrawConfirmScreen FocusGroup { height: auto; }
    WithdrawConfirmScreen #withdraw-hint { color: grey; height: auto; padding: 1 0 0 0; }
    """
    BINDINGS: ClassVar[list[Binding]] = [
        Binding("y", "confirm_withdraw", show=False),
        Binding("n", "stay", show=False),
        Binding("escape", "stay", show=False),
    ]

    def __init__(self, worktree_id: str) -> None:
        super().__init__()
        self._worktree_id = worktree_id

    def compose(self) -> ComposeResult:
        with Vertical(id="withdraw-frame"):
            yield Static(
                Text(
                    f" Withdraw the active steering card on {self._worktree_id}?",
                    style=C_HEADER,
                ),
                id="withdraw-prompt",
            )
            yield FocusGroup(
                [("withdraw", "Withdraw"), ("stay", "Stay")],
                initial=1,
                id="withdraw-buttons",
            )
            yield Static("y withdraw · n/Esc stay · ←/→ choose", id="withdraw-hint")

    def on_mount(self) -> None:
        self.query_one("#withdraw-frame", Vertical).border_title = "Withdraw steer card?"
        self.call_after_refresh(
            lambda: self.query_one("#withdraw-buttons", FocusGroup).focus()
        )

    def on_focus_group_activated(self, event: FocusGroup.Activated) -> None:
        self.dismiss(event.value == "withdraw")

    def action_confirm_withdraw(self) -> None:
        self.dismiss(True)

    def action_stay(self) -> None:
        self.dismiss(False)


class WorktreeSteerScreen(FieldQuestionsMixin, ModalScreen[WorktreeSteerAction | None]):  # type: ignore[misc]
    """Centered 4-band Textual modal for a Worktree-Level Steering Card."""

    CSS = """
    WorktreeSteerScreen { align: center middle; background: $background 55%; }
    WorktreeSteerScreen > #wt-steer-frame {
        width: 92%; height: 92%;
        border: round #ffaf00; background: $surface; padding: 0 1;
    }
    WorktreeSteerScreen #wt-steer-header { height: auto; padding: 0 0 1 0; }
    WorktreeSteerScreen #wt-steer-conflict {
        height: auto; padding: 0 1; margin: 0 0 1 0;
        border: round #ffaf00; color: #ffaf00;
    }
    WorktreeSteerScreen #wt-steer-card { height: 1fr; }
    WorktreeSteerScreen Markdown { background: $surface; padding: 0 1; }
    WorktreeSteerScreen MarkdownH1 {
        content-align: left middle; color: #ffaf00; background: $surface;
    }
    WorktreeSteerScreen MarkdownH2, WorktreeSteerScreen MarkdownH3 { color: #4aa3ff; }
    WorktreeSteerScreen MarkdownBlock > .strong { color: #ffaf00; text-style: bold; }
    WorktreeSteerScreen MarkdownBlock > .em { color: #a3a3a3; text-style: italic; }
    WorktreeSteerScreen MarkdownBlockQuote {
        background: #17212b; border-left: outer #4aa3ff;
    }
    WorktreeSteerScreen #wt-steer-dock { height: auto; max-height: 62%; padding: 0; }
    WorktreeSteerScreen .steer-qlabel { color: #ffaf00; height: auto; padding: 1 0 0 0; }
    WorktreeSteerScreen .steer-note { color: grey; height: auto; padding: 1 0 0 0; }
    WorktreeSteerScreen .steer-schema-err { color: #ff5f5f; height: auto; padding: 1 0 0 0; }
    WorktreeSteerScreen TextArea { border: round grey; background: $surface; }
    WorktreeSteerScreen Input { border: round grey; background: $surface; }
    WorktreeSteerScreen RadioSet, WorktreeSteerScreen SelectionList {
        border: none; background: $surface; height: auto;
    }
    WorktreeSteerScreen #wt-steer-foot { color: grey; height: auto; padding: 1 0 0 0; }
    WorktreeSteerScreen #wt-steer-buttons { height: 1; padding: 0; }
    """
    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "defer_close", show=False),
        Binding("ctrl+s", "submit", show=False, priority=True),
        Binding("ctrl+right", "next_tab", show=False),
        Binding("ctrl+left", "prev_tab", show=False),
    ]

    def __init__(
        self,
        record: WorktreeSteerRecord,
        *,
        initial_values: Mapping[str, Any] | None = None,
        conflict_message: str = "",
        read_only: bool = False,
        offline_notice: str = "",
    ) -> None:
        super().__init__()
        self._record = record
        self._initial_values: dict[str, Any] = (
            dict(initial_values)
            if initial_values is not None
            else dict(record.card_draft or {})
        )
        self._conflict_message = conflict_message.strip()
        self._read_only = read_only
        self._offline_notice = offline_notice.strip()
        self._fields, self._schema_error = inspect_request_input(
            record.card.get("request_input")
        )
        self._q: list[dict[str, Any]] = []

    @property
    def record(self) -> WorktreeSteerRecord:
        return self._record

    def _header_text(self) -> Text:
        rec = self._record
        t = Text()
        posture_style = (
            C_PULSE_AWAIT if rec.posture == "suspended_idle" else "bold #4aa3ff"
        )
        t.append("[STEER] ", style=C_PULSE_AWAIT)
        t.append(rec.title, style=C_HEADER)
        t.append("  ")
        t.append(f"[{rec.posture_label}]", style=posture_style)
        meta_parts = [f"wt: {rec.worktree_id}", rec.machine]
        if rec.task_id:
            meta_parts.append(f"task: {rec.task_id}")
        age = _relative_age_text(rec.created_at)
        if age:
            meta_parts.append(age)
        t.append("\n  " + " · ".join(meta_parts), style=C_DIM)
        return t

    def _submit_button_label(self) -> str:
        if self._record.posture == "suspended_idle":
            return "Submit (request wake)"
        return "Submit Answer"

    def _can_submit(self) -> bool:
        return (
            not self._read_only
            and not self._offline_notice
            and self._schema_error is None
            and self._record.status == "awaiting_steer"
        )

    def _footer_text(self) -> str:
        status_bits: list[str] = []
        if self._read_only:
            status_bits.append("Read-only mode (mutations disabled)")
        elif self._offline_notice:
            status_bits.append(self._offline_notice)
        elif self._record.card_draft is not None:
            status_bits.append("Shared draft available")
        elif self._initial_values:
            status_bits.append("Local draft restored")
        else:
            status_bits.append("CAS-fenced")
        if self._can_submit():
            status_bits.append(
                "Enter advance · Shift+Enter newline · Ctrl+←/→ tabs · "
                "Ctrl+S submit · Esc defer"
            )
        else:
            status_bits.append("↑/↓ scroll context · Esc close")
        return "  ·  ".join(status_bits)

    def compose(self) -> ComposeResult:
        # Deferred import keeps Textual's Markdown parser off Picker startup.
        from textual.widgets import Markdown

        with Vertical(id="wt-steer-frame"):
            yield Static(self._header_text(), id="wt-steer-header")
            if self._conflict_message:
                yield Static(
                    Text(f"UPDATED: {self._conflict_message}", style=C_WARN),
                    id="wt-steer-conflict",
                )
            with VerticalScroll(id="wt-steer-card"):
                yield Markdown(
                    _card_markdown(self._record.card, self._record.title),
                    id="wt-steer-card-body",
                )
            with Vertical(id="wt-steer-dock"):
                yield from self._compose_questions()
                yield Static(self._footer_text(), id="wt-steer-foot")
                yield SteerButtonRow(
                    self._button_specs(),
                    self._on_button,
                    id="wt-steer-buttons",
                )

    def _button_specs(self) -> list[tuple[str, str]]:
        if self._read_only or self._offline_notice:
            return [("defer", "Close")]
        buttons: list[tuple[str, str]] = []
        if self._can_submit():
            buttons.append(("submit", self._submit_button_label()))
            buttons.append(("save", "Save Draft"))
            buttons.append(("reset", "Reset"))
        if self._record.status == "awaiting_steer":
            buttons.append(("withdraw", "Withdraw"))
        buttons.append(("defer", "Defer / Close"))
        return buttons

    def _compose_questions(self) -> ComposeResult:
        if self._schema_error is not None:
            yield Static(
                Text(
                    f"{self._schema_error} Inspect context above or run "
                    "`agent-dispatch worktree-steer show`.",
                    style=C_WARN,
                ),
                classes="steer-schema-err",
            )
            return
        if not self._fields:
            yield Static(
                "(this card requests no structured fields — Submit to acknowledge)",
                classes="steer-note",
            )
            return
        if len(self._fields) == 1:
            yield from self._compose_one(self._fields[0], 0)
            return
        with TabbedContent(id="wt-steer-tabs"):
            for i, field in enumerate(self._fields):
                with TabPane(self._field_label(field), id=f"tab-{i}"):
                    yield from self._compose_one(field, i)

    def _compose_one(self, field: dict[str, Any], index: int) -> ComposeResult:
        yield Static(self._q_label(field), classes="steer-qlabel")
        widgets, rec = compose_field(field, index)
        rec["show_when"] = field.get("show_when")
        rec["visible"] = True
        yield from widgets
        self._q.append(rec)

    @staticmethod
    def _field_label(field: Mapping[str, Any]) -> str:
        return str(field["name"]).replace("_", " ").capitalize()

    @staticmethod
    def _q_label(field: Mapping[str, Any]) -> str:
        hints = {
            "textarea": "free text",
            "text": "free text",
            "choice": "choose one",
            "multichoice": "choose any",
        }
        hint = hints.get(str(field["type"]), "")
        if field.get("allow_other"):
            hint += " · Other… for free text"
        label = WorktreeSteerScreen._field_label(field)
        return label + (f"  ({hint})" if hint else "") + ":"

    def on_mount(self) -> None:
        self.query_one("#wt-steer-frame", Vertical).border_title = (
            f"Worktree Steer — {self._record.worktree_id}"
        )
        if self._initial_values and self._q:
            self._restore(self._initial_values)
        self._sync_conditional_fields()
        self.set_unavailable(self._offline_notice)
        visible = self._visible_question_indexes()
        if visible and not self._read_only and not self._offline_notice:
            target: Any = self._q[visible[0]]["primary"]
        else:
            target = self.query_one("#wt-steer-card", VerticalScroll)
        if hasattr(target, "focus") and callable(target.focus):
            target.focus()

    def _focus_final_control(self) -> None:
        rows = list(self.query(SteerButtonRow))
        if rows:
            rows[0]._idx = 0
            rows[0].focus()

    def set_unavailable(self, message: str) -> None:
        """Lock mutations on a stale observation without rebuilding the form."""
        self._offline_notice = message
        for footer in self.query("#wt-steer-foot").results(Static):
            footer.update(self._footer_text())
        for rec in self._q:
            rec["primary"].disabled = bool(message) or self._read_only
            if rec["other"] is not None:
                rec["other"].disabled = bool(message) or self._read_only

    def _on_button(self, key: str) -> None:
        if key == "submit":
            self.action_submit()
        elif key == "save":
            self.action_save_draft()
        elif key == "reset":
            self._on_reset_pressed()
        elif key == "withdraw":
            self._on_withdraw_pressed()
        else:
            self.action_defer_close()

    def action_submit(self) -> None:
        if not self._can_submit():
            return
        values = self._collect(include_hidden=False)
        self.dismiss(
            WorktreeSteerAction(
                action="submit",
                record=self._record,
                values=values,
                draft_values=self._collect(include_hidden=True),
            )
        )

    def action_save_draft(self) -> None:
        if not self._can_submit():
            return
        values = self._collect(include_hidden=True)
        self.dismiss(
            WorktreeSteerAction(
                action="save",
                record=self._record,
                values=values,
            )
        )

    def action_defer_close(self) -> None:
        if self._read_only:
            self.dismiss(None)
            return
        values = self._collect(include_hidden=True) if self._q else {}
        self.dismiss(
            WorktreeSteerAction(
                action="defer",
                record=self._record,
                values=values,
            )
        )

    def _on_reset_pressed(self) -> None:
        if not self._can_submit():
            return

        def _after(confirmed: bool | None) -> None:
            if confirmed and self._can_submit():
                self.dismiss(
                    WorktreeSteerAction(
                        action="clear_draft",
                        record=self._record,
                        values=self._collect(include_hidden=True),
                    )
                )

        self.app.push_screen(ResetConfirmScreen(), _after)

    def _on_withdraw_pressed(self) -> None:
        if self._read_only or self._offline_notice or self._record.status != "awaiting_steer":
            return

        def _after(confirmed: bool | None) -> None:
            if confirmed and not self._offline_notice and not self._read_only:
                self.dismiss(
                    WorktreeSteerAction(
                        action="withdraw",
                        record=self._record,
                        values=self._collect(include_hidden=True),
                        reason="withdrawn from worktree-manager",
                    )
                )

        self.app.push_screen(
            WithdrawConfirmScreen(self._record.worktree_id),
            _after,
        )
