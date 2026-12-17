"""Universal Prompt Omnibox modal for the Worktree Manager Picker TUI.

Realizes the terminal variant of the four-outcome Universal Prompt Omnibox:
  1. Create a new worktree (``create-worktree``)
  2. Route to an existing worktree (``route-existing``)
  3. Quick steward answer (``steward-answer``)
  4. Queue a durable task (``queue-task``)

Classification runs in a background thread so the TUI stays responsive, with
monotonic sequence guards dropping superseded in-flight responses. Always fails
closed into manual 4-outcome selection when the decision router is offline.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.events import Key
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Static

from .omnibox_client import (
    OmniboxOutcome,
    OmniboxResult,
    OmniboxVerdict,
    degraded_verdict,
    route_prompt,
)

RouteFn = Callable[[str], OmniboxVerdict]

_OUTCOME_ORDER: tuple[tuple[str, OmniboxOutcome, str], ...] = (
    ("1", "create-worktree", "New"),
    ("2", "route-existing", "Route"),
    ("3", "steward-answer", "Steward"),
    ("4", "queue-task", "Queue"),
)

_OUTCOME_BADGES: dict[OmniboxOutcome, str] = {
    "create-worktree": "CREATE WORKTREE",
    "route-existing": "ROUTE EXISTING",
    "steward-answer": "STEWARD ANSWER",
    "queue-task": "QUEUE TASK",
}


class OmniboxScreen(ModalScreen[OmniboxResult | None]):  # type: ignore[misc]
    """Centered modal Universal Prompt Omnibox over ``POST /api/v1/decisions/route``."""

    CSS = """
    OmniboxScreen { align: center middle; background: $background 55%; }
    OmniboxScreen > #omnibox-frame {
        width: 84; max-width: 94%; height: auto;
        border: round #ffaf00; background: $surface; padding: 1 2;
    }
    OmniboxScreen #omnibox-prompt {
        border: round grey; background: $surface; margin: 0 0 1 0;
    }
    OmniboxScreen #omnibox-verdict { height: auto; padding: 0 0 1 0; }
    OmniboxScreen #omnibox-gate { height: auto; padding: 0 0 1 0; }
    OmniboxScreen #omnibox-keybar { height: auto; padding: 0 0 1 0; }
    OmniboxScreen #omnibox-buttons { height: auto; align: right middle; }
    OmniboxScreen #omnibox-buttons Button { margin: 0 0 0 1; }
    """

    BINDINGS = [
        Binding("escape", "cancel", show=False),
    ]

    def __init__(
        self,
        *,
        route_fn: RouteFn | None = None,
        initial_prompt: str = "",
    ) -> None:
        super().__init__()
        self._route_fn: RouteFn = route_fn or route_prompt
        self._initial_prompt = initial_prompt
        self._classifying = False
        self._request_seq = 0
        self._verdict: OmniboxVerdict | None = None
        self._selected_outcome: OmniboxOutcome = "steward-answer"
        self._selected_target_id: str | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="omnibox-frame"):
            yield Input(
                value=self._initial_prompt,
                placeholder="Ask, route, create a worktree, or queue a task... (Enter to route)",
                id="omnibox-prompt",
            )
            yield Static("", id="omnibox-verdict")
            yield Static("", id="omnibox-gate")
            yield Static("", id="omnibox-keybar")
            with Horizontal(id="omnibox-buttons"):
                yield Button("Route", id="omnibox-route-btn", variant="default")
                yield Button("Confirm", id="omnibox-confirm-btn", variant="primary", disabled=True)
                yield Button("Cancel", id="omnibox-cancel-btn", variant="default")

    def on_mount(self) -> None:
        self.query_one("#omnibox-frame", Vertical).border_title = "Universal Prompt Omnibox"
        self._refresh_view()
        self.call_after_refresh(lambda: self.query_one("#omnibox-prompt", Input).focus())

    def action_cancel(self) -> None:
        self._request_seq += 1
        self.dismiss(None)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "omnibox-prompt":
            self._start_classification(event.value)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "omnibox-cancel-btn":
            self.action_cancel()
        elif bid == "omnibox-route-btn":
            prompt = self.query_one("#omnibox-prompt", Input).value
            self._start_classification(prompt)
        elif bid == "omnibox-confirm-btn":
            self._confirm()

    def on_key(self, event: Key) -> None:
        if self._verdict is None:
            return
        # Allow numeric 1-4 override and a/b/c disambiguation when prompt input
        # is not focused, OR when Ctrl+1..4 / F-shortcuts are used.
        focused = self.app.focused
        in_input = isinstance(focused, Input)
        key = event.key.lower()
        if not in_input:
            for num, outcome, _ in _OUTCOME_ORDER:
                if key == num:
                    self._selected_outcome = outcome
                    self._refresh_view()
                    event.stop()
                    return
            if self._verdict.action == "disambiguate-top2" and key in ("a", "b", "c"):
                idx = ord(key) - ord("a")
                if idx < len(self._verdict.top_candidates):
                    cand = self._verdict.top_candidates[idx]
                    self._selected_target_id = cand.worktree_id
                    self._selected_outcome = "route-existing"
                    self._refresh_view()
                    event.stop()
                    return
            if key == "enter" and self._can_confirm():
                self._confirm()
                event.stop()
                return

    def _start_classification(self, raw_prompt: str) -> None:
        prompt = raw_prompt.strip()
        if not prompt:
            return
        self._request_seq += 1
        seq = self._request_seq
        self._classifying = True
        self._refresh_view()
        app = self.app

        def _worker() -> None:
            try:
                verdict = self._route_fn(prompt)
            except Exception:
                verdict = degraded_verdict("decision_engine_unavailable")
            if seq != self._request_seq or not self.is_mounted or not app.is_running:
                return
            try:
                app.call_from_thread(self._apply_verdict, seq, verdict)
            except RuntimeError:
                pass

        thread = threading.Thread(target=_worker, name="wm-omnibox-route", daemon=True)
        thread.start()

    def _apply_verdict(self, seq: int, verdict: OmniboxVerdict) -> None:
        if seq != self._request_seq or not self.is_mounted:
            return
        self._classifying = False
        self._verdict = verdict
        self._selected_outcome = verdict.omnibox_outcome
        if verdict.target_worktree_id:
            self._selected_target_id = verdict.target_worktree_id
        elif verdict.action == "disambiguate-top2":
            self._selected_target_id = None
        else:
            self._selected_target_id = verdict.related_worktree_id
        self._refresh_view()
        # Move focus to Confirm (or keybar) so 1-4 / a/b / Enter work immediately.
        btn = self.query_one("#omnibox-confirm-btn", Button)
        if not btn.disabled:
            btn.focus()
        else:
            self.query_one("#omnibox-cancel-btn", Button).focus()

    def _can_confirm(self) -> bool:
        prompt = self.query_one("#omnibox-prompt", Input).value.strip()
        if not prompt or self._classifying or self._verdict is None:
            return False
        if self._selected_outcome == "route-existing" and not self._selected_target_id:
            return False
        return True

    def _confirm(self) -> None:
        if not self._can_confirm():
            return
        prompt = self.query_one("#omnibox-prompt", Input).value.strip()
        target = (
            self._selected_target_id
            if self._selected_outcome == "route-existing"
            else (self._verdict.related_worktree_id if self._verdict else None)
        )
        self.dismiss(
            OmniboxResult(
                outcome=self._selected_outcome,
                prompt=prompt,
                target_worktree_id=target,
                verdict=self._verdict,
            )
        )

    def _refresh_view(self) -> None:
        verdict_widget = self.query_one("#omnibox-verdict", Static)
        gate_widget = self.query_one("#omnibox-gate", Static)
        keybar_widget = self.query_one("#omnibox-keybar", Static)
        confirm_btn = self.query_one("#omnibox-confirm-btn", Button)

        if self._classifying:
            verdict_widget.update(Text("Routing prompt via decision engine...", style="#ffaf00"))
            gate_widget.update("")
            keybar_widget.update(Text("Esc cancel", style="dim"))
            confirm_btn.disabled = True
            return

        v = self._verdict
        if v is None:
            verdict_widget.update(
                Text("Press Enter to classify into Create / Route / Steward / Queue.", style="dim")
            )
            gate_widget.update("")
            keybar_widget.update(Text("Enter route · Esc cancel", style="dim"))
            confirm_btn.disabled = True
            return

        # Band 2: Verdict summary
        badge = (
            "DISAMBIGUATE"
            if v.action == "disambiguate-top2" and not self._selected_target_id
            else _OUTCOME_BADGES[self._selected_outcome]
        )
        line = Text()
        badge_style = (
            "bold #ff4444"
            if any(r.startswith("safety:") for r in v.gate_reasons)
            else (
                "bold #ffaa00"
                if badge == "DISAMBIGUATE"
                else ("bold #7a7a92" if v.degraded else "bold #4ecca3")
            )
        )
        line.append(f"[{badge}] ", style=badge_style)
        if v.degraded:
            line.append("router offline — manual mode", style="dim")
        else:
            if self._selected_target_id:
                short = self._selected_target_id.rsplit("-", 1)[-1]
                line.append(f"target:{short} ", style="bold #ffaf00")
            pct = round((v.target_probability or v.ask_probability) * 100)
            line.append(f"({pct}%) · {v.tier} · {round(v.latency_ms)}ms", style="dim")
        verdict_widget.update(line)

        # Band 4: Conditional gate / disambiguation
        gate_lines: list[Any] = []
        if v.gate_reasons:
            g = Text("Gate: ", style="bold #ffaa00")
            g.append(", ".join(v.gate_reasons), style="#ffaa00")
            gate_lines.append(g)
        if v.action == "disambiguate-top2" and v.top_candidates:
            opts = Text("Pick target: ", style="bold #ffaf00")
            for idx, cand in enumerate(v.top_candidates[:3]):
                letter = chr(ord("a") + idx)
                marker = "*" if self._selected_target_id == cand.worktree_id else ""
                opts.append(
                    f"[{letter}]{marker} {cand.short_id} {cand.title[:26]} "
                    f"({round(cand.probability * 100)}%)  ",
                    style="bold" if marker else "",
                )
            gate_lines.append(opts)
        if gate_lines:
            combined = Text("\n").join(gate_lines)
            gate_widget.update(combined)
        else:
            gate_widget.update("")

        # Band 3: 1-4 override keybar
        bar = Text()
        for num, outcome, label in _OUTCOME_ORDER:
            selected = outcome == self._selected_outcome
            rec = "*" if outcome == v.omnibox_outcome else ""
            style = "bold reverse #ffaf00" if selected else "dim"
            bar.append(f" [{num}] {label}{rec} ", style=style)
            bar.append(" ")
        bar.append(" · Enter confirm · Esc cancel", style="dim")
        keybar_widget.update(bar)

        confirm_btn.disabled = not self._can_confirm()
