"""PickerScreen mixin dispatching confirmed Universal Prompt Omnibox outcomes.

Kept in a dedicated strictly-typed module so Picker Omnibox workflow dispatch
satisfies whole-file strict typechecking without pulling legacy untyped mixins
into the strict ratchet.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

from ... import picker_review
from .omnibox_client import OmniboxResult, queue_dispatch_task
from .omnibox_screen import OmniboxScreen

QueueFn = Callable[..., dict[str, Any]]


def admit_worktree_resume(rec: dict[str, Any]) -> str | None:
    """Apply the same resume admission gates as ``_resume_embodied_worktree_cli``."""
    if rec.get("source_kind") != "machine-ssh":
        return "provider-backed worktrees are read-only"
    if rec.get("managed_child") and not rec.get("mux_live"):
        return "workspace has no session here; navigate to its controller or Refresh"
    return None


class PickerScreenOmniboxMixin:
    """Mixin wiring ``Ctrl+P`` Omnibox modal + 4-outcome Picker dispatch."""

    def _omnibox_worktree_choices(self) -> list[tuple[str, str]]:
        choices: list[tuple[str, str]] = []
        seen: set[str] = set()
        for row in getattr(self, "data", ()) or ():
            raw = row.get("raw") if isinstance(row, dict) else None
            wid = str((raw or {}).get("id") or "").strip()
            if not wid or wid in seen:
                continue
            seen.add(wid)
            title = str(row.get("title") or wid)
            choices.append((wid, title))
        return choices

    def _resolve_omnibox_repo(self) -> str:
        override = getattr(self, "_omnibox_repo", None)
        if isinstance(override, str) and override.strip():
            return override.strip()
        try:
            from .. import context

            proj = context.project()
            return str(proj).strip() if proj else ""
        except Exception:
            return ""

    def _handle_omnibox_result(
        self,
        result: OmniboxResult | None,
        *,
        queue_fn: QueueFn | None = None,
    ) -> None:
        if result is None:
            return
        picker: Any = self
        outcome = result.outcome
        prompt = result.prompt

        if outcome == "create-worktree":
            tm, te = picker.create_target()
            decision: dict[str, Any] = {
                "action": "new",
                "machine": tm,
                "env": te,
                "is_local": None,
                "options": {"seed_prompt": prompt},
            }
            try:
                decision["is_local"] = picker.src.is_local(tm, te)
            except RuntimeError as exc:
                decision.update(deferred=True, reason=str(exc))
            picker._decide(decision, surface="omnibox")
            return

        if outcome == "route-existing":
            wid = result.target_worktree_id
            rec, err = picker._find_internal_worktree(wid)
            if rec is None:
                picker.notify(
                    f"Omnibox route failed ({wid or 'no target'}): {err}",
                    severity="error",
                )
                return
            refusal = admit_worktree_resume(rec)
            if refusal is not None:
                picker.notify(f"Omnibox route refused: {refusal}", severity="error")
                return
            resume_decision = picker._resume_decision(rec, seed_prompt=prompt)
            picker._decide(resume_decision, surface="omnibox")
            return

        if outcome == "queue-task":
            if picker_review.refuse(picker):
                picker.notify(picker_review.MESSAGE, severity="warning")
                return
            repo = self._resolve_omnibox_repo()
            if not repo:
                picker._omnibox_last_prompt = prompt
                picker.notify(
                    "Queue task refused: no bound project repository lane.",
                    severity="error",
                )
                return
            pending_dedup: dict[tuple[str, str], str] = getattr(
                picker, "_omnibox_pending_dedup", {}
            )
            picker._omnibox_pending_dedup = pending_dedup
            dedup_slot = (repo, prompt)
            dedup_key = pending_dedup.get(dedup_slot)
            if not dedup_key:
                dedup_key = f"wm-omnibox-{uuid.uuid4().hex[:16]}"
                pending_dedup[dedup_slot] = dedup_key

            fn = queue_fn or queue_dispatch_task

            def _work() -> tuple[dict[str, Any] | None, str | None]:
                try:
                    created = fn(prompt, repo=repo, dedup_key=dedup_key)
                    return created, None
                except Exception as exc:
                    return None, str(exc) or type(exc).__name__

            def _done(outcome_pair: Any) -> None:
                if not isinstance(outcome_pair, tuple) or len(outcome_pair) != 2:
                    picker.notify("Queue task failed: unexpected worker result", severity="error")
                    return
                created, err_msg = outcome_pair
                if err_msg is not None:
                    picker._omnibox_last_prompt = prompt
                    picker.notify(
                        f"Queue task failed (retry will reuse dedup key): {err_msg}",
                        severity="error",
                    )
                    return
                pending_dedup.pop(dedup_slot, None)
                picker._omnibox_last_prompt = ""
                tid = created.get("id") if isinstance(created, dict) else ""
                picker.notify(f"Queued dispatch task {tid or 'ok'}: {prompt[:60]}")

            picker._run_bg("Queue dispatch task", _work, _done, quiet=True)
            return

        # Outcome 3: steward-answer — route only to an admitted loaded steward
        # worktree; never exit with an unsupported launcher action.
        steward_rec: dict[str, Any] | None = None
        for row in getattr(picker, "data", ()) or ():
            if not isinstance(row, dict):
                continue
            title = str(row.get("title") or "").lower()
            if "steward" in title:
                steward_rec = row
                break
        if steward_rec is not None:
            refusal = admit_worktree_resume(steward_rec)
            if refusal is not None:
                picker._omnibox_last_prompt = prompt
                picker.notify(f"Steward route refused: {refusal}", severity="error")
                return
            steward_decision = picker._resume_decision(steward_rec, seed_prompt=prompt)
            picker._decide(steward_decision, surface="omnibox")
            return

        picker._omnibox_last_prompt = prompt
        picker.notify(
            "No steward worktree loaded — prompt retained; press Ctrl+P to route or queue.",
            severity="warning",
        )

    def action_open_omnibox(self) -> None:
        picker: Any = self
        if isinstance(picker.app.screen, OmniboxScreen):
            return
        route_fn = getattr(picker, "_omnibox_route_fn", None)
        queue_fn = getattr(picker, "_omnibox_queue_fn", None)
        last_prompt = str(getattr(picker, "_omnibox_last_prompt", "") or "")
        picker.app.push_screen(
            OmniboxScreen(
                route_fn=route_fn,
                initial_prompt=last_prompt,
                worktrees=self._omnibox_worktree_choices(),
            ),
            lambda res: self._handle_omnibox_result(res, queue_fn=queue_fn),
        )
