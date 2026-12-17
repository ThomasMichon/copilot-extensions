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
from collections.abc import Callable, Sequence
from typing import Any

from rich.text import Text
from textual.app import ComposeResult  # type: ignore[import-not-found]
from textual.binding import Binding  # type: ignore[import-not-found]
from textual.containers import Horizontal, Vertical  # type: ignore[import-not-found]
from textual.events import Key  # type: ignore[import-not-found]
from textual.screen import ModalScreen  # type: ignore[import-not-found]
from textual.widgets import Button, Input, Select, Static  # type: ignore[import-not-found]

from .inbox import Inbox, InboxUpdated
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
    OmniboxScreen #omnibox-target-select { margin: 0 0 1 0; }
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
        worktrees: Sequence[tuple[str, str]] = (),
    ) -> None:
        super().__init__()
        self._route_fn: RouteFn = route_fn or route_prompt
        self._initial_prompt = initial_prompt
        self._worktrees: tuple[tuple[str, str], ...] = tuple(worktrees)
        self._classifying = False
        self._worker_lock = threading.Lock()
        self._worker_active = False
        self._pending_job: tuple[int, str] | None = None
        self._request_seq = 0
        self._classified_prompt: str | None = None
        self._verdict: OmniboxVerdict | None = None
        self._selected_outcome: OmniboxOutcome = "steward-answer"
        self._selected_target_id: str | None = None
        self._disambiguation_resolved = True
        self.inbox: Inbox = Inbox(self)

    def on_inbox_updated(self, _event: InboxUpdated) -> None:
        self.inbox.drain_apply()

    def compose(self) -> ComposeResult:
        with Vertical(id="omnibox-frame"):
            yield Input(
                value=self._initial_prompt,
                placeholder="Ask, route, create a worktree, or queue a task... (Enter to route)",
                id="omnibox-prompt",
            )
            yield Static("", id="omnibox-verdict")
            yield Static("", id="omnibox-gate")
            yield Select(
                options=self._target_select_options(),
                prompt="Select target worktree...",
                allow_blank=True,
                id="omnibox-target-select",
            )
            yield Static("", id="omnibox-keybar")
            with Horizontal(id="omnibox-buttons"):
                yield Button("Route", id="omnibox-route-btn", variant="default")
                yield Button("Confirm", id="omnibox-confirm-btn", variant="primary", disabled=True)
                yield Button("Cancel", id="omnibox-cancel-btn", variant="default")

    def on_mount(self) -> None:
        self.query_one("#omnibox-frame", Vertical).border_title = "Universal Prompt Omnibox"
        self.query_one("#omnibox-target-select", Select).display = False
        self._refresh_view()
        self.call_after_refresh(lambda: self.query_one("#omnibox-prompt", Input).focus())

    def action_cancel(self) -> None:
        with self._worker_lock:
            self._request_seq += 1
            self._pending_job = None
        self.dismiss(None)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "omnibox-prompt":
            return
        if (
            self._classified_prompt is not None
            and event.value.strip() != self._classified_prompt
        ):
            with self._worker_lock:
                self._request_seq += 1
                self._pending_job = None
            self._classifying = False
            self._verdict = None
            self._classified_prompt = None
            self._selected_target_id = None
            self._disambiguation_resolved = True
            self._refresh_view()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "omnibox-prompt":
            self._start_classification(event.value)

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "omnibox-target-select":
            return
        if isinstance(event.value, str) and event.value:
            self._selected_target_id = event.value
            self._selected_outcome = "route-existing"
            self._disambiguation_resolved = True
        else:
            self._selected_target_id = None
        self._refresh_view()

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
        focused = self.app.focused
        in_input = isinstance(focused, Input)
        key = event.key.lower()
        if not in_input:
            for num, outcome, _ in _OUTCOME_ORDER:
                if key == num:
                    self._selected_outcome = outcome
                    self._disambiguation_resolved = True
                    self._refresh_view()
                    btn = self.query_one("#omnibox-confirm-btn", Button)
                    if not btn.disabled:
                        btn.focus()
                    event.stop()
                    return
            if self._verdict.action == "disambiguate-top2" and key in ("a", "b", "c"):
                idx = ord(key) - ord("a")
                if idx < len(self._verdict.top_candidates):
                    cand = self._verdict.top_candidates[idx]
                    self._selected_target_id = cand.worktree_id
                    self._selected_outcome = "route-existing"
                    self._disambiguation_resolved = True
                    self._refresh_view()
                    btn = self.query_one("#omnibox-confirm-btn", Button)
                    if not btn.disabled:
                        btn.focus()
                    event.stop()
                    return
            if (
                key == "enter"
                and not isinstance(focused, (Select, Button))
                and self._can_confirm()
            ):
                self._confirm()
                event.stop()
                return

    def _target_select_options(self) -> list[tuple[str, str]]:
        seen: dict[str, str] = {}
        if self._verdict is not None:
            for cand in self._verdict.top_candidates:
                seen[cand.worktree_id] = (
                    f"{cand.short_id} · {cand.title[:36]} ({round(cand.probability * 100)}%)"
                )
        for wid, label in self._worktrees:
            if wid and wid not in seen:
                short = wid.rsplit("-", 1)[-1]
                seen[wid] = f"{short} · {label[:40]}"
        return [(label, wid) for wid, label in seen.items()]

    def _start_classification(self, raw_prompt: str) -> None:
        prompt = raw_prompt.strip()
        if not prompt:
            return
        app = self.app
        should_spawn = False
        with self._worker_lock:
            if self._classifying and self._classified_prompt == prompt:
                return
            self._request_seq += 1
            seq = self._request_seq
            self._classified_prompt = prompt
            self._classifying = True
            if self._worker_active:
                self._pending_job = (seq, prompt)
            else:
                self._worker_active = True
                self._pending_job = (seq, prompt)
                should_spawn = True

        self._refresh_view()
        if not should_spawn:
            return

        def _worker() -> None:
            while True:
                with self._worker_lock:
                    job = self._pending_job
                    self._pending_job = None
                    if job is None:
                        self._worker_active = False
                        return
                    job_seq, job_prompt = job
                try:
                    verdict = self._route_fn(job_prompt)
                except Exception:
                    verdict = degraded_verdict("decision_engine_unavailable")
                with self._worker_lock:
                    stale = job_seq != self._request_seq
                if stale or not self.is_mounted or not app.is_running:
                    continue
                self.inbox.post(
                    "omnibox_verdict",
                    lambda s=job_seq, p=job_prompt, v=verdict: self._apply_verdict(s, p, v),
                )

        thread = threading.Thread(target=_worker, name="wm-omnibox-route", daemon=True)
        thread.start()

    def _apply_verdict(self, seq: int, prompt: str, verdict: OmniboxVerdict) -> None:
        if seq != self._request_seq or not self.is_mounted:
            return
        current_text = self.query_one("#omnibox-prompt", Input).value.strip()
        if current_text != prompt:
            return
        self._classifying = False
        self._verdict = verdict
        if verdict.action == "disambiguate-top2":
            self._selected_outcome = "route-existing"
            self._selected_target_id = None
            self._disambiguation_resolved = False
        else:
            self._selected_outcome = verdict.omnibox_outcome
            self._selected_target_id = verdict.target_worktree_id or verdict.related_worktree_id
            self._disambiguation_resolved = True

        sel = self.query_one("#omnibox-target-select", Select)
        opts = self._target_select_options()
        with sel.prevent(Select.Changed):
            sel.set_options(opts)
            if self._selected_target_id and any(val == self._selected_target_id for _, val in opts):
                sel.value = self._selected_target_id
            else:
                sel.clear()

        self._refresh_view()
        btn = self.query_one("#omnibox-confirm-btn", Button)
        if not btn.disabled:
            btn.focus()
        elif sel.display:
            sel.focus()
        else:
            self.query_one("#omnibox-cancel-btn", Button).focus()

    def _can_confirm(self) -> bool:
        prompt = self.query_one("#omnibox-prompt", Input).value.strip()
        if (
            not prompt
            or self._classifying
            or self._verdict is None
            or prompt != self._classified_prompt
        ):
            return False
        if not self._disambiguation_resolved:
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
        route_btn = self.query_one("#omnibox-route-btn", Button)
        confirm_btn = self.query_one("#omnibox-confirm-btn", Button)
        target_sel = self.query_one("#omnibox-target-select", Select)

        route_btn.disabled = self._classifying

        if self._classifying:
            verdict_widget.update(Text("Routing prompt via decision engine...", style="#ffaf00"))
            gate_widget.update("")
            target_sel.display = False
            keybar_widget.update(Text("Esc cancel", style="dim"))
            confirm_btn.disabled = True
            return

        v = self._verdict
        if v is None:
            verdict_widget.update(
                Text("Press Enter to classify into Create / Route / Steward / Queue.", style="dim")
            )
            gate_widget.update("")
            target_sel.display = False
            keybar_widget.update(Text("Enter route · Esc cancel", style="dim"))
            confirm_btn.disabled = True
            return

        needs_disambig = not self._disambiguation_resolved
        badge = "DISAMBIGUATE" if needs_disambig else _OUTCOME_BADGES[self._selected_outcome]
        line = Text()
        badge_style = (
            "bold #ff4444"
            if any(r.startswith("safety:") for r in v.gate_reasons)
            else (
                "bold #ffaa00"
                if needs_disambig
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
            gate_widget.update(Text("\n").join(gate_lines))
        else:
            gate_widget.update("")

        show_target = self._selected_outcome == "route-existing" and bool(
            self._target_select_options()
        )
        target_sel.display = show_target

        bar = Text()
        for num, outcome, label in _OUTCOME_ORDER:
            selected = not needs_disambig and outcome == self._selected_outcome
            rec = "*" if outcome == v.omnibox_outcome else ""
            style = "bold reverse #ffaf00" if selected else "dim"
            bar.append(f" [{num}] {label}{rec} ", style=style)
            bar.append(" ")
        bar.append(" · Enter confirm · Esc cancel", style="dim")
        keybar_widget.update(bar)

        confirm_btn.disabled = not self._can_confirm()
