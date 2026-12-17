"""PickerScreen mixin dispatching confirmed Universal Prompt Omnibox outcomes.

Kept in a dedicated strictly-typed module so Picker Omnibox workflow dispatch
satisfies whole-file strict typechecking without pulling legacy untyped mixins
into the strict ratchet.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from typing import Any

from ... import picker_review
from .omnibox_client import OmniboxResult, degraded_verdict, queue_dispatch_task
from .omnibox_screen import OmniboxScreen

QueueFn = Callable[..., dict[str, Any]]


def admit_worktree_resume(rec: dict[str, Any]) -> str | None:
    """Apply admission gates for seeded cold-session Resume delivery.

    Seeded Resume only supports cold ``machine-ssh`` worktrees (never
    provider-backed read-only rows, sessionless managed children, or already
    live ``mux_live`` sessions).
    """
    if rec.get("source_kind") != "machine-ssh":
        return "provider-backed worktrees are read-only"
    if rec.get("managed_child") and not rec.get("mux_live"):
        return "workspace has no session here; navigate to its controller or Refresh"
    if rec.get("mux_live"):
        return "target worktree already has a live session; open it directly instead of cold Resume"
    return None


def _resolve_explicit_steward(picker: Any) -> tuple[dict[str, Any] | None, str]:
    """Resolve a designated steward worktree by explicit ID or charter/role metadata."""
    rows = [r for r in (getattr(picker, "data", ()) or ()) if isinstance(r, dict)]
    explicit_id = (
        getattr(picker, "_omnibox_steward_worktree_id", None)
        or os.environ.get("WORKTREE_MANAGER_STEWARD_WORKTREE_ID")
    )
    if isinstance(explicit_id, str) and explicit_id.strip():
        target = explicit_id.strip()
        matches = [r for r in rows if str((r.get("raw") or {}).get("id") or "") == target]
        if len(matches) == 1:
            return matches[0], ""
        return None, f"designated steward worktree {target!r} is not loaded"

    role_matches = []
    for row in rows:
        raw_obj = row.get("raw")
        raw: dict[str, Any] = raw_obj if isinstance(raw_obj, dict) else {}
        role = str(row.get("role") or raw.get("role") or "").strip().lower()
        charter_obj = row.get("charter") if row.get("charter") is not None else raw.get("charter")
        is_steward_charter = False
        if isinstance(charter_obj, dict):
            ck = str(charter_obj.get("charter_kind") or "").strip().lower()
            eff = str(charter_obj.get("effort_ref") or "").strip().lower()
            crole = str(charter_obj.get("role") or "").strip().lower()
            if crole == "steward" or (ck == "standing" and eff in ("fleet-steward", "steward")):
                is_steward_charter = True
        elif isinstance(charter_obj, str):
            if charter_obj.strip().lower() in ("fleet-steward", "steward"):
                is_steward_charter = True
        if role == "steward" or is_steward_charter:
            role_matches.append(row)
    if len(role_matches) == 1:
        return role_matches[0], ""
    if len(role_matches) > 1:
        return None, "multiple steward worktrees are loaded; select one explicitly"
    return None, "no steward worktree with explicit role/identity is loaded"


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
        # Retain confirmed prompt up front so any refused route/steward/queue
        # preserves the draft when Ctrl+P is reopened; cleared on success.
        picker._omnibox_last_prompt = prompt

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
            if picker._decide(decision, surface="omnibox") is not False:
                picker._omnibox_last_prompt = ""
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
            if picker._decide(resume_decision, surface="omnibox") is not False:
                picker._omnibox_last_prompt = ""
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

        # Outcome 3: steward-answer — resolve only by explicit identity/role
        # (never title substring); retain prompt cleanly when unavailable.
        steward_rec, steward_err = _resolve_explicit_steward(picker)
        if steward_rec is not None:
            refusal = admit_worktree_resume(steward_rec)
            if refusal is not None:
                picker.notify(f"Steward route refused: {refusal}", severity="error")
                return
            steward_decision = picker._resume_decision(steward_rec, seed_prompt=prompt)
            if picker._decide(steward_decision, surface="omnibox") is not False:
                picker._omnibox_last_prompt = ""
            return

        picker.notify(
            f"Steward unavailable ({steward_err}) — prompt retained; press Ctrl+P to adjust.",
            severity="warning",
        )

    def action_open_omnibox(self) -> None:
        picker: Any = self
        if isinstance(picker.app.screen, OmniboxScreen):
            return
        route_fn = getattr(picker, "_omnibox_route_fn", None)
        if route_fn is None and picker_review.active():
            route_fn = lambda _p: degraded_verdict("read_only_review_mode")  # noqa: E731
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
