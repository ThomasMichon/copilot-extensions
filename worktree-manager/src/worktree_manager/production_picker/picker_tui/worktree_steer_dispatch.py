"""Poll worktree steering cards and deliver Picker actions off the UI thread."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from rich.text import Text
from worktree_identity import WorktreeMachineIdentityError, parse_machine_identity

from ... import picker_review
from .engine_helpers import C_DIM, C_PULSE_AWAIT, canonical_key
from .engine_views import WorktreesView
from .omnibox_client import resolve_dispatch_endpoint
from .omnibox_dispatch import canonicalize_remote, resolve_project_repo_lane
from .steering import PivotCardScreen, SubmitErrorScreen
from .worktree_steer_client import (
    WorktreeSteerError,
    WorktreeSteerRecord,
    check_worktree_steering_supported,
    clear_worktree_steer_draft,
    get_worktree_steer,
    list_worktree_steers,
    save_worktree_steer_draft,
    submit_worktree_steer,
    withdraw_worktree_steer,
)
from .worktree_steer_screen import WorktreeSteerAction, WorktreeSteerScreen

_PENDING_LIST_LIMIT = 500
_LOOKUP_BUDGET_SECONDS = 5.0
_MAX_EXACT_LOOKUPS = 30
_Target = tuple[str, str]


@dataclass
class _SteerPoll:
    repo: str
    url: str
    rows: list[WorktreeSteerRecord]
    checked: dict[_Target, WorktreeSteerRecord | None] = field(default_factory=dict)
    unresolved: set[_Target] = field(default_factory=set)
    next_target: int = 0


def match_worktree_steer(
    rec: Mapping[str, Any], steers: list[WorktreeSteerRecord], *, repo: str,
) -> WorktreeSteerRecord | None:
    """Match only a repository-qualified worktree with a proven execution slot."""
    key = _worktree_steer_key(rec, repo)
    if key is None:
        return None
    matches = [steer for steer in steers if steer.status == "awaiting_steer" and steer.key == key]
    return matches[0] if len(matches) == 1 else None


def _worktree_steer_key(rec: Mapping[str, Any], repo: str) -> tuple[str, str, str] | None:
    raw = rec.get("raw")
    if not repo or rec.get("source_kind") != "machine-ssh" or not isinstance(raw, Mapping):
        return None
    try:
        identity = parse_machine_identity(raw)
    except WorktreeMachineIdentityError:
        return None
    wid = raw.get("id")
    if identity is None or not isinstance(wid, str) or not wid:
        return None
    return repo, identity.execution_machine, wid


def _complete_displayed_scope(
    poll: _SteerPoll, targets: tuple[_Target, ...], token: str, previous: _SteerPoll | None,
) -> None:
    pending = {(row.machine, row.worktree_id) for row in poll.rows}
    missing = set(targets) - pending
    start = 0
    if previous is not None and (previous.repo, previous.url) == (poll.repo, poll.url):
        poll.checked = {key: value for key, value in previous.checked.items() if key in missing}
        start = previous.next_target
    poll.next_target = start
    deadline = time.monotonic() + _LOOKUP_BUDGET_SECONDS
    attempts = 0
    for offset in range(len(targets)):
        index = (start + offset) % len(targets)
        machine, worktree_id = target = targets[index]
        if target not in missing:
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0 or attempts >= _MAX_EXACT_LOOKUPS:
            break
        attempts += 1
        poll.next_target = (index + 1) % len(targets)
        try:
            card = get_worktree_steer(
                worktree_id, repo=poll.repo, machine=machine, dispatch_url=poll.url,
                dispatch_token=token, timeout_s=remaining,
            )
            if card is not None and card.key != (poll.repo, machine, worktree_id):
                raise WorktreeSteerError("Coordinator returned a different steering target")
        except (OSError, RuntimeError, ValueError):
            poll.checked.pop(target, None)
        else:
            poll.checked[target] = card if card is not None and card.status == "awaiting_steer" else None
    poll.unresolved = missing - poll.checked.keys()
    poll.rows.extend(card for card in poll.checked.values() if card is not None)


class SteerWorktreesView(WorktreesView):
    def __init__(self, engine: Any) -> None:
        super().__init__(engine)

    def _detail_line(self, rec: Any, width: int, alt: bool = False) -> Text:
        steer = self._eng._worktree_steer_for_record(rec)
        if steer is None:
            line: Text = super()._detail_line(rec, width, alt)  # type: ignore[no-untyped-call]
            return line
        style = C_PULSE_AWAIT if steer.posture == "suspended_idle" else "bold #4aa3ff"
        badge = Text(f"[STEER] {steer.posture_badge} ", style=style)
        line = super()._detail_line(rec, max(1, width - badge.cell_len), alt)  # type: ignore[no-untyped-call]
        result = Text.assemble(line[:6], badge, line[6:])
        result.truncate(width, overflow="ellipsis")
        return result


class PickerScreenWorktreeSteerMixin:
    """Own the steering snapshot and session-only recovery drafts."""

    _worktree_steers: list[WorktreeSteerRecord]
    _worktree_steer_local_drafts: dict[tuple[str, str, str, str], dict[str, Any]]
    _needs_steer = False

    def _tick(self) -> None:
        super()._tick()  # type: ignore[misc]
        self._maybe_poll_worktree_steers()

    def _dispatch_key(self, key: str, character: str | None = None) -> Any:
        picker: Any = self
        in_worktrees = not picker.cmd_mode and picker._kind() == "worktrees"
        if in_worktrees and self._worktree_steering_enabled():
            if key in ("F", "shift+f") or character == "F":
                picker._wt_remap(self._toggle_steer_filter)
                return None
            if key in ("S", "shift+s") or character == "S":
                if picker.sel[0] == "L":
                    self.action_open_worktree_steer(picker._selected_record())
                return None
            if key == "escape" and self._needs_steer and not picker.list_view.query:
                picker._wt_remap(self._toggle_steer_filter)
                return None
        result = super()._dispatch_key(key, character)  # type: ignore[misc]
        if in_worktrees and canonical_key(key) == "r":  # type: ignore[no-untyped-call]
            self._maybe_poll_worktree_steers(force=True)
        return result

    def _toggle_steer_filter(self) -> None:
        self._needs_steer = not self._needs_steer

    def current_list_visible(self) -> tuple[Any, list[tuple[str, list[Any]]]]:
        cols, sections = super().current_list_visible()  # type: ignore[misc]
        picker: Any = self
        if self._needs_steer and picker._kind() == "worktrees":
            return cols, [("Needs Input", [
                row for _, rows in sections for row in rows
                if self._worktree_steer_for_record(row) is not None
            ])]
        return cols, sections

    def _cmd_bar_row(self, width: int) -> Text:
        line: Text = super()._cmd_bar_row(width)  # type: ignore[misc]
        if self._needs_steer:
            line = Text.assemble(("  F Needs Input ·", C_DIM), line)
            line.truncate(width, overflow="ellipsis")
        return line

    def _focus_hint(self) -> str:
        hint: str = super()._focus_hint()  # type: ignore[misc]
        picker: Any = self
        if picker.sel[0] == "L" and self._worktree_steer_for_record(picker._selected_record()) is not None:
            return "S: Steer card · F Needs Input · " + hint
        return hint

    def _wt_submenu_verbs(self, rec: Any) -> tuple[list[str], dict[str, Any]]:
        verbs, ext = super()._wt_submenu_verbs(rec)  # type: ignore[misc]
        if "Steer card" not in verbs and self._worktree_steer_for_record(rec) is not None:
            verbs.append("Steer card")
        if "Review retained steer drafts" not in verbs and self._retained_steer_drafts(rec):
            verbs.append("Review retained steer drafts")
        return verbs, ext

    def _retained_steer_drafts(
        self, rec: Mapping[str, Any],
    ) -> list[tuple[str, dict[str, Any]]]:
        if not self._worktree_steering_enabled():
            return []
        key = _worktree_steer_key(rec, getattr(self, "_worktree_steers_resolved_repo", ""))
        if key is None:
            return []
        current = self._worktree_steer_for_record(rec)
        return [
            (card_id, values)
            for (repo, machine, wid, card_id), values in self._worktree_steer_local_drafts.items()
            if (repo, machine, wid) == key and (current is None or card_id != current.id)
        ]

    def _show_retained_steer_drafts(self, rec: Mapping[str, Any]) -> None:
        drafts = self._retained_steer_drafts(rec)
        if not drafts:
            return
        picker: Any = self
        picker.app.push_screen(PivotCardScreen("Retained steer drafts", {
            "status": "Read-only. These responses are not attached to the current card.",
            "body": "\n\n".join(
                f"```json\n{json.dumps({'card_id': card_id, 'fields': values}, indent=2)}\n```"
                for card_id, values in drafts
            ),
        }))

    def _wt_submenu_dispatch(
        self, rec: Any, result: Any, *, ext: Any = None, workers: Any = None,
    ) -> None:
        if result and result[0] == "Steer card" and not (ext and "Steer card" in ext):
            self.action_open_worktree_steer(rec)
            return
        if result and result[0] == "Review retained steer drafts" and not (
            ext and "Review retained steer drafts" in ext
        ):
            self._show_retained_steer_drafts(rec)
            return
        super()._wt_submenu_dispatch(rec, result, ext=ext, workers=workers)  # type: ignore[misc]

    def refresh(self, *args: Any, **kwargs: Any) -> Any:
        picker: Any = self
        if getattr(picker, "_nf_mounted", False) and picker._kind() == "worktrees":
            signature = self._worktree_steers_sig()
            if getattr(picker, "_painted_steers", None) != signature:
                picker._painted_steers = signature
                for body in picker.query("#nf-body-data"):
                    body._clear_caches()
        return super().refresh(*args, **kwargs)  # type: ignore[misc]

    def _worktree_steering_enabled(self) -> bool:
        return (
            not picker_review.active()
            and not bool(getattr(self, "mock_mode", False))
            and bool(getattr(self, "real_ops", False))
        )

    def _worktree_steers_sig(self) -> tuple[object, ...]:
        return (
            getattr(self, "_worktree_steers_resolved_repo", ""),
            tuple((s.key, s.id, s.posture) for s in self._worktree_steers),
        )

    def _worktree_steer_for_record(self, rec: Mapping[str, Any] | None) -> WorktreeSteerRecord | None:
        if rec is None or not self._worktree_steering_enabled():
            return None
        return match_worktree_steer(
            rec, self._worktree_steers, repo=getattr(self, "_worktree_steers_resolved_repo", ""),
        )

    def _maybe_poll_worktree_steers(self, *, force: bool = False) -> None:
        picker: Any = self
        if not self._worktree_steering_enabled() or picker._kind() != "worktrees":
            return
        if picker.progress is not None or getattr(picker, "_steer_operation_pending", False):
            return
        from .engine import POLL_SECS

        now = time.monotonic()
        scope = (picker.machine_idx, picker._current_tab_key())
        checked_at = getattr(picker, "_worktree_steers_checked_at", None)
        same_scope = getattr(picker, "_worktree_steers_poll_scope", None) == scope
        if not force and (
            POLL_SECS <= 0 or (same_scope and checked_at is not None and now - checked_at < POLL_SECS)
        ):
            return
        if getattr(picker, "_worktree_steers_poll_inflight", False):
            return
        explicit_repo, project, fallback_dirs = picker._omnibox_project_scope()
        if not explicit_repo and not project:
            return
        epoch = getattr(picker, "_setup_epoch", None)
        generation = getattr(picker, "_steer_mutation_generation", 0)
        targets = tuple(dict.fromkeys(
            key[1:] for row in picker._scope_data()
            if (key := _worktree_steer_key(row, "scope-only")) is not None
        ))
        previous: _SteerPoll | None = None
        poll_key = (scope, epoch, generation)
        if getattr(picker, "_worktree_steers_poll_key", None) == poll_key:
            previous = getattr(picker, "_worktree_steers_previous_poll", None)
        picker._worktree_steers_poll_scope = scope
        picker._worktree_steers_checked_at = now
        picker._worktree_steers_poll_inflight = True

        def work() -> _SteerPoll | None:
            try:
                repo = (
                    canonicalize_remote(explicit_repo) if explicit_repo else
                    resolve_project_repo_lane(project, fallback_dirs=fallback_dirs)
                )
                if not repo:
                    return None
                url, token = resolve_dispatch_endpoint()
                if not check_worktree_steering_supported(dispatch_url=url, dispatch_token=token):
                    return None
                rows = list_worktree_steers(
                    repo=repo, limit=_PENDING_LIST_LIMIT, dispatch_url=url, dispatch_token=token,
                )
                poll = _SteerPoll(
                    repo, url, [row for row in rows if row.repo == repo and row.status == "awaiting_steer"],
                )
                if len(rows) >= _PENDING_LIST_LIMIT:
                    _complete_displayed_scope(poll, targets, token, previous)
                return poll
            except (OSError, RuntimeError, ValueError):
                return None

        def done(result: _SteerPoll | None) -> None:
            picker._worktree_steers_poll_inflight = False
            if (
                getattr(picker, "_setup_epoch", None) != epoch
                or (picker.machine_idx, picker._current_tab_key()) != scope
                or getattr(picker, "_steer_mutation_generation", 0) != generation
                or getattr(picker, "_steer_operation_pending", False)
                or not self._worktree_steering_enabled()
            ):
                picker._worktree_steers_checked_at = None
                return
            before = self._worktree_steers_sig()
            picker._worktree_steers_previous_poll = result
            picker._worktree_steers_poll_key = poll_key

            def apply() -> None:
                if result is None:
                    self._worktree_steers = []
                else:
                    picker._worktree_steers_resolved_repo, self._worktree_steers = result.repo, result.rows

            if self._needs_steer:
                picker._wt_remap(apply)
            else:
                apply()
            screen = picker.app.screen
            if isinstance(screen, WorktreeSteerScreen):
                self._check_open_card(screen, poll=result)
            if self._worktree_steers_sig() != before:
                picker.refresh()
        picker._run_bg("Worktree steering poll", work, done, quiet=True)

    def _check_open_card(self, screen: WorktreeSteerScreen, *, poll: _SteerPoll | None) -> None:
        observed = screen.record
        latest = next((row for row in self._worktree_steers if row.key == observed.key), None)
        if poll is None:
            screen.set_unavailable("OFFLINE: cannot verify this card. Refresh or reopen before sending.")
        elif poll.repo != observed.repo or (observed.machine, observed.worktree_id) in poll.unresolved:
            screen.set_unavailable("PENDING: this card could not be verified yet. Your draft is kept.")
        elif latest is None or (
            latest.id, latest.steering_revision, latest.card_draft_revision
        ) != (observed.id, observed.steering_revision, observed.card_draft_revision):
            screen.set_unavailable("UPDATED: reopen this card to review changes. Your draft is kept.")
        else:
            screen.set_unavailable("")

    def action_open_worktree_steer(self, rec: Mapping[str, Any] | None) -> None:
        picker: Any = self
        if getattr(picker, "_steer_operation_pending", False):
            picker.notify("A steering action is still pending.", severity="warning")
            return
        steer = self._worktree_steer_for_record(rec)
        if steer is not None:
            self._push_worktree_steer_screen(steer)

    def _push_worktree_steer_screen(
        self, steer: WorktreeSteerRecord, *, conflict_message: str = "",
    ) -> None:
        picker: Any = self
        picker.app.push_screen(
            WorktreeSteerScreen(
                steer,
                initial_values=self._worktree_steer_local_drafts.get(steer.draft_key),
                conflict_message=conflict_message,
            ),
            self._handle_worktree_steer_action,
        )

    def _handle_worktree_steer_action(self, action: WorktreeSteerAction | None) -> None:
        if action is None or not self._worktree_steering_enabled():
            return
        picker: Any = self
        observed = action.record
        self._worktree_steer_local_drafts[observed.draft_key] = (
            action.draft_values if action.draft_values is not None else action.values
        )
        kind = action.action
        if kind == "defer":
            return
        if getattr(picker, "_steer_operation_pending", False):
            return
        if not any(s == observed for s in self._worktree_steers):
            picker.notify("Steering card changed or went offline. Draft kept.", severity="warning")
            return
        picker._steer_operation_pending = True
        picker._steer_mutation_generation = getattr(picker, "_steer_mutation_generation", 0) + 1

        handlers: dict[str, tuple[str, Callable[..., WorktreeSteerRecord]]] = {
            "save": ("_worktree_steer_save_fn", save_worktree_steer_draft),
            "clear_draft": ("_worktree_steer_clear_fn", clear_worktree_steer_draft),
            "submit": ("_worktree_steer_submit_fn", submit_worktree_steer),
            "withdraw": ("_worktree_steer_withdraw_fn", withdraw_worktree_steer),
        }
        fn_name, fallback = handlers[kind]
        fn: Callable[..., WorktreeSteerRecord] = getattr(picker, fn_name, fallback)
        get_fn = getattr(picker, "_worktree_steer_get_fn", get_worktree_steer)
        scope = {"repo": observed.repo, "machine": observed.machine}
        args: dict[str, Any] = {**scope, "expected_revision": observed.steering_revision}
        if kind in ("save", "clear_draft"):
            args["expected_draft_revision"] = observed.card_draft_revision
        if kind in ("save", "submit"):
            args["fields"] = action.values
        if kind == "submit":
            args["wake"] = observed.posture == "suspended_idle"
        if kind == "withdraw":
            args["reason"] = action.reason
        if kind in ("submit", "withdraw"):
            slot = (observed.draft_key, kind, json.dumps(args, sort_keys=True))
            pending = getattr(picker, "_worktree_steer_request", None)
            request_id = pending[1] if pending and pending[0] == slot else uuid.uuid4().hex
            picker._worktree_steer_request = (slot, request_id)
            args["request_id"] = request_id

        def work() -> tuple[WorktreeSteerRecord | None, WorktreeSteerError | None]:
            try:
                updated = fn(observed.worktree_id, **args)
                if updated.draft_key != observed.draft_key:
                    raise WorktreeSteerError("Coordinator returned a different steering card")
                return updated, None
            except WorktreeSteerError as exc:
                if exc.status_code in (404, 409):
                    try:
                        return get_fn(
                            observed.worktree_id, repo=observed.repo, machine=observed.machine,
                        ), exc
                    except WorktreeSteerError:
                        return None, exc
                return None, exc

        def done(result: tuple[WorktreeSteerRecord | None, WorktreeSteerError | None]) -> None:
            picker._steer_operation_pending = False
            updated, error = result
            if error is None:
                if updated is None:
                    return
                self._apply_steer_result(observed, updated)
                self._worktree_steer_local_drafts.pop(observed.draft_key, None)
                picker._worktree_steer_request = None
                labels = {
                    "save": "Steering draft saved",
                    "clear_draft": "Steering draft cleared",
                    "withdraw": "Steering card withdrawn",
                    "submit": "Answer recorded",
                }
                wake = f"; wake: {updated.wake_status}" if kind == "submit" and updated.wake_status else ""
                picker.notify(labels[kind] + wake)
                return

            if error.status_code in (404, 409):
                self._apply_steer_result(observed, updated)
                if (
                    updated is not None
                    and updated.draft_key == observed.draft_key
                    and updated.status == "awaiting_steer"
                    and picker.screen is picker.app.screen
                ):
                    self._push_worktree_steer_screen(
                        updated, conflict_message="Review the updated card before sending. Draft kept.",
                    )
                    return
                if picker.screen is picker.app.screen:
                    picker.app.push_screen(WorktreeSteerScreen(
                        observed,
                        initial_values=self._worktree_steer_local_drafts[observed.draft_key],
                        conflict_message="Original card is no longer current. Draft shown read-only.",
                        read_only=True,
                    ))
                    return
            picker.app.push_screen(SubmitErrorScreen(
                "Worktree steering",
                f"{error.detail}\n\nYour draft is kept in this Picker session.",
                None,
            ))

        def completed(result: object) -> None:
            if isinstance(result, tuple):
                done(result)
            else:
                picker._steer_operation_pending = False
                picker.notify("Steering result unknown. Draft kept.", severity="warning")

        picker._run_bg("Applying steering action", work, completed, quiet=True)

    def _apply_steer_result(
        self, observed: WorktreeSteerRecord, updated: WorktreeSteerRecord | None,
    ) -> None:
        picker: Any = self
        def apply() -> None:
            self._worktree_steers = [s for s in self._worktree_steers if s.key != observed.key]
            if updated is not None and updated.key == observed.key and updated.status == "awaiting_steer":
                self._worktree_steers.append(updated)

        if self._needs_steer:
            picker._wt_remap(apply)
        else:
            apply()
        picker.refresh()
