"""Tab-scoped title presentation sync and pane enrichment for terminal attachment leases."""

from __future__ import annotations

import inspect
import time
from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Literal, cast

from .terminal_control_drivers import backend_supported_ops
from .terminal_control_wezterm import (
    TerminalBackend,
    TerminalControlError,
    TerminalPane,
    infer_worktree_id,
)

if TYPE_CHECKING:
    from .terminal_control_attachments import TerminalAttachment, TerminalAttachmentStore

_TitleSyncOutcome = Literal["applied", "obsolete", "transient"]
_OBSOLETE_TITLE_ERRORS = frozenset({"stale-target", "not-found", "unsupported-op"})
_TitleLockKey = tuple[str, str, str, int]


def title_scope_key(att: TerminalAttachment) -> _TitleLockKey | None:
    if not (att.anchor_driver and att.anchor_incarnation):
        return None
    if att.anchor_tab_id is not None:
        return ("tab", att.anchor_driver, att.anchor_incarnation, att.anchor_tab_id)
    if att.anchor_pane_id is not None:
        return ("pane", att.anchor_driver, att.anchor_incarnation, att.anchor_pane_id)
    return None


def _maybe_sync_attachment_title(
    backend: TerminalBackend,
    att: TerminalAttachment,
    *,
    title: str,
    deadline: float | None = None,
) -> _TitleSyncOutcome:
    """Attempt a presentation update; distinguish applied, permanently obsolete, and transient errors."""
    if (
        "set_title" not in backend_supported_ops(backend)
        or not att.anchor_driver
        or att.anchor_driver != backend.name
        or att.anchor_pane_id is None
        or not att.anchor_incarnation
    ):
        return "obsolete"
    if title and att.anchor_driver == "wezterm" and att.anchor_tab_id is None:
        return "obsolete"
    rem: float | None = None
    if deadline is not None:
        rem = deadline - time.monotonic()
        if rem < 0.05:
            return "transient"
    try:
        fn = backend.set_tab_title
        kwargs: dict[str, Any] = {"expected_incarnation": att.anchor_incarnation}
        if rem is not None and "timeout_s" in inspect.signature(fn).parameters:
            kwargs["timeout_s"] = rem
        fn(att.anchor_pane_id, title, **kwargs)
        return "applied"
    except TerminalControlError as exc:
        return "obsolete" if (exc.code in _OBSOLETE_TITLE_ERRORS or exc.obsolete) else "transient"


def resolve_anchor_tab_id(
    backend: TerminalBackend,
    *,
    driver: str,
    incarnation: str,
    pane_id: int | None,
) -> int | None:
    if pane_id is None or not driver or not incarnation or driver != backend.name:
        return None
    if driver == "konsole":
        return pane_id
    if "list" not in backend_supported_ops(backend):
        return None
    try:
        if backend.incarnation() != incarnation:
            return None
        for pane in backend.list_panes():
            if pane.pane_id == pane_id:
                return pane.tab_id
    except TerminalControlError:
        return None
    return None


def _list_panes_raw(
    backend: TerminalBackend,
    *,
    timeout_s: float | None = None,
) -> tuple[list[TerminalPane], str | None]:
    with_inc = getattr(backend, "list_panes_with_incarnation", None)
    if callable(with_inc):
        return cast(tuple[list[TerminalPane], str | None], with_inc(timeout_s=timeout_s))
    return backend.list_panes(timeout_s=timeout_s), backend.incarnation()


def _retry_clear_via_surviving_tab_pane(
    backend: TerminalBackend,
    att: TerminalAttachment,
    *,
    deadline: float | None = None,
) -> _TitleSyncOutcome:
    """When the leased pane vanished from a split tab, clear via a surviving pane or retire if tab is gone."""
    if att.anchor_tab_id is None or "list" not in backend_supported_ops(backend):
        return "transient"
    rem: float | None = None
    if deadline is not None:
        rem = deadline - time.monotonic()
        if rem < 0.05:
            return "transient"
    try:
        panes, serving_inc = _list_panes_raw(backend, timeout_s=rem)
    except TerminalControlError as exc:
        return "obsolete" if (exc.code in _OBSOLETE_TITLE_ERRORS or exc.obsolete) else "transient"
    if serving_inc is None:
        return "transient"
    if serving_inc != att.anchor_incarnation:
        return "obsolete"
    if any(p.pane_id == att.anchor_pane_id for p in panes):
        return "transient"
    tab_panes = [p for p in panes if p.tab_id == att.anchor_tab_id]
    if not tab_panes:
        return "obsolete"
    fallback_att = replace(att, anchor_pane_id=tab_panes[0].pane_id)
    return _maybe_sync_attachment_title(backend, fallback_att, title="", deadline=deadline)


def apply_attachment_title(
    store: TerminalAttachmentStore,
    backend: TerminalBackend,
    att: TerminalAttachment,
    *,
    deadline: float | None = None,
) -> bool:
    """Apply the latest stored tab title under its tab-scoped lock if *att* still owns the title."""
    key = title_scope_key(att)
    if key is None or not att.tab_title:
        return False
    with store.acquire_title_lock(key, deadline=deadline) as acquired:
        if not acquired:
            return False
        try:
            live = store.live_for_title_scope(
                att.anchor_driver,
                att.anchor_incarnation,
                pane_id=att.anchor_pane_id,
                tab_id=att.anchor_tab_id,
                deadline=deadline,
            )
        except TerminalControlError:
            return False
        titled = [item for item in live if item.tab_title]
        if not titled or titled[0].attachment_id != att.attachment_id:
            return False
        current = titled[0]
        return _maybe_sync_attachment_title(backend, current, title=current.tab_title, deadline=deadline) == "applied"


def clear_attachment_title_checked(
    store: TerminalAttachmentStore,
    backend: TerminalBackend,
    att: TerminalAttachment,
    *,
    deadline: float | None = None,
) -> tuple[bool, bool]:
    """Return ``(done, title_cleared)``; ``done=False`` retains pending cleanup for retry."""
    if not att.tab_title:
        return True, False
    key = title_scope_key(att)
    if key is None:
        return True, False
    if att.anchor_driver == "wezterm" and att.anchor_tab_id is None:
        return True, False
    if "set_title" not in backend_supported_ops(backend) or att.anchor_driver != backend.name:
        return False, False
    with store.acquire_title_lock(key, deadline=deadline) as acquired:
        if not acquired:
            return False, False
        try:
            survivors = store.live_for_title_scope(
                att.anchor_driver,
                att.anchor_incarnation,
                pane_id=att.anchor_pane_id,
                tab_id=att.anchor_tab_id,
                deadline=deadline,
            )
        except TerminalControlError:
            return False, False
        if deadline is not None and deadline - time.monotonic() < 0.05:
            return False, False
        if survivors:
            keeper = next(
                (
                    item for item in survivors
                    if item.tab_title and not (item.anchor_driver == "wezterm" and item.anchor_tab_id is None)
                ),
                None,
            )
            if keeper is not None:
                outcome = _maybe_sync_attachment_title(
                    backend, keeper, title=keeper.tab_title, deadline=deadline,
                )
                return (outcome != "transient"), False
            target = next((item for item in survivors if item.anchor_pane_id is not None), att)
            outcome = _maybe_sync_attachment_title(backend, target, title="", deadline=deadline)
            if outcome == "transient":
                outcome = _retry_clear_via_surviving_tab_pane(backend, att, deadline=deadline)
            return (outcome != "transient"), (outcome == "applied")
        outcome = _maybe_sync_attachment_title(backend, att, title="", deadline=deadline)
        if outcome == "transient":
            outcome = _retry_clear_via_surviving_tab_pane(backend, att, deadline=deadline)
        return (outcome != "transient"), (outcome == "applied")


def clear_attachment_title(
    store: TerminalAttachmentStore,
    backend: TerminalBackend,
    att: TerminalAttachment,
    *,
    deadline: float | None = None,
) -> bool:
    """Clear tab title under tab lock when empty, or restore a surviving split-pane attachment's title."""
    _, title_cleared = clear_attachment_title_checked(store, backend, att, deadline=deadline)
    return title_cleared


def reap_dead_attachments(
    store: TerminalAttachmentStore,
    backend: TerminalBackend,
    dead_atts: Sequence[TerminalAttachment],
    *,
    deadline: float | None = None,
) -> tuple[list[TerminalAttachment], list[TerminalAttachment]]:
    """Clear dead/released leases' titles within *deadline*; return ``(cleaned, still_pending)``."""
    cleaned: list[TerminalAttachment] = []
    still_pending: list[TerminalAttachment] = []
    for index, dead in enumerate(dead_atts):
        if deadline is not None and deadline - time.monotonic() < 0.1:
            still_pending.extend(dead_atts[index:])
            break
        done, _ = clear_attachment_title_checked(store, backend, dead, deadline=deadline)
        if done:
            cleaned.append(dead)
        else:
            still_pending.append(dead)
    if cleaned:
        try:
            store.delete_dead(cleaned, deadline=deadline)
        except TerminalControlError:
            still_pending.extend(cleaned)
            return [], still_pending
    return cleaned, still_pending


def reap_and_clear_attachments(
    store: TerminalAttachmentStore,
    backend: TerminalBackend,
    *,
    deadline: float | None = None,
) -> list[TerminalAttachment]:
    """Reap dead attachments and clear their titles within *deadline*; retain unhandled rows for retry."""
    live_atts, _ = _reap_with_pending(store, backend, deadline=deadline)
    return live_atts


def _reap_with_pending(
    store: TerminalAttachmentStore,
    backend: TerminalBackend,
    *,
    deadline: float | None = None,
) -> tuple[list[TerminalAttachment], list[TerminalAttachment]]:
    try:
        live_atts, dead_atts = store.list_live(deadline=deadline, delete_dead=False)
    except TerminalControlError:
        return [], []
    if not dead_atts:
        return live_atts, []
    _, still_pending = reap_dead_attachments(store, backend, dead_atts, deadline=deadline)
    return live_atts, still_pending


_DEFAULT_CLEANUP_BUDGET_S = 1.5


def list_panes_snapshot(
    store: TerminalAttachmentStore,
    backend: TerminalBackend,
    *,
    timeout_s: float | None = None,
) -> tuple[list[TerminalPane], str | None]:
    """Reap dead leases within a bounded budget, list backend panes, and enrich."""
    now = time.monotonic()
    deadline = (now + timeout_s) if timeout_s is not None else None
    cleanup_deadline = (
        min(deadline, now + _DEFAULT_CLEANUP_BUDGET_S)
        if deadline is not None else (now + _DEFAULT_CLEANUP_BUDGET_S)
    )
    rev_before = store.revision()
    live_atts, pending_atts = _reap_with_pending(store, backend, deadline=cleanup_deadline)
    list_timeout = timeout_s
    if deadline is not None:
        rem = deadline - time.monotonic()
        if rem < 0.05:
            raise TerminalControlError("operation budget exhausted before listing terminal panes", code="timeout")
        list_timeout = rem
    prior_titled = [a for a in (*live_atts, *pending_atts) if a.tab_title]
    panes, serving_inc = _list_panes_raw(backend, timeout_s=list_timeout)
    if store.revision() != rev_before:
        live_atts, pending_atts = store.list_live(deadline=deadline, delete_dead=False)
        live_ids = {a.attachment_id for a in live_atts}
        pending_atts = [*pending_atts, *(a for a in prior_titled if a.attachment_id not in live_ids)]
    return enrich_panes_with_attachments(
        panes,
        live_atts,
        backend_name=backend.name,
        serving_incarnation=serving_inc,
        pending_cleanup=pending_atts,
    ), serving_inc


def enrich_panes_with_attachments(
    panes: Sequence[TerminalPane],
    attachments: Sequence[TerminalAttachment],
    *,
    backend_name: str,
    serving_incarnation: str | None,
    pending_cleanup: Sequence[TerminalAttachment] = (),
) -> list[TerminalPane]:
    """Attach authoritative ``status-monitor`` worktree metadata onto live driver panes.

    Matches strictly by ``(backend_name, serving_incarnation, pane_id)`` and suppresses
    shared-tab-title inference for both live sibling attachments and retained pending-cleanup
    leases while preserving pane-specific identity (``WT_ID``/``WT_MACHINE``/``cwd``/``title``).
    """
    if not panes or (not attachments and not pending_cleanup) or not serving_incarnation:
        return list(panes)
    by_pane: dict[int, TerminalAttachment] = {}
    for att in attachments:
        if (
            att.anchor_driver == backend_name
            and att.anchor_incarnation == serving_incarnation
            and att.anchor_pane_id is not None
        ):
            by_pane[att.anchor_pane_id] = att

    titled_tabs: set[int] = set()
    titled_panes: set[int] = set()
    for pane in panes:
        matched = by_pane.get(pane.pane_id)
        if matched is not None and matched.tab_title and pane.tab_id is not None:
            titled_tabs.add(pane.tab_id)
    for pend in pending_cleanup:
        if pend.anchor_driver != backend_name or pend.anchor_incarnation != serving_incarnation or not pend.tab_title:
            continue
        if pend.anchor_tab_id is not None:
            titled_tabs.add(pend.anchor_tab_id)
        if pend.anchor_pane_id is not None:
            titled_panes.add(pend.anchor_pane_id)
            for pane in panes:
                if pane.pane_id == pend.anchor_pane_id and pane.tab_id is not None:
                    titled_tabs.add(pane.tab_id)

    if not by_pane and not titled_tabs and not titled_panes:
        return list(panes)

    enriched: list[TerminalPane] = []
    for pane in panes:
        matched = by_pane.get(pane.pane_id)
        if matched is None:
            owns_tab_title = (
                (pane.tab_id is not None and pane.tab_id in titled_tabs)
                or pane.pane_id in titled_panes
            )
            if owns_tab_title and (pane.worktree_from_tab_title or pane.machine_from_tab_title):
                fallback_title = "" if pane.title == pane.tab_title else pane.title
                pane = replace(
                    pane,
                    worktree_id=(
                        infer_worktree_id(cwd=pane.cwd, title=fallback_title)
                        if pane.worktree_from_tab_title else pane.worktree_id
                    ),
                    machine=None if pane.machine_from_tab_title else pane.machine,
                )
            enriched.append(pane)
            continue
        if matched.machine:
            env_short = {"windows": "win", "linux": "lin", "wsl": "WSL"}.get(matched.env.lower(), matched.env)
            machine_label: str | None = f"{matched.machine}/{env_short}" if env_short else matched.machine
        else:
            machine_label = pane.machine
        enriched.append(
            replace(
                pane,
                worktree_id=matched.worktree_id,
                machine=machine_label,
                origin_env_id=matched.origin_env_id or pane.origin_env_id,
                tab_title=pane.tab_title or matched.tab_title,
            )
        )
    return enriched
