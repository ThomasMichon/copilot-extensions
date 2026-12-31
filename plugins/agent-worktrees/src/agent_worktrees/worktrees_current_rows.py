"""Current-row publication adapters, called only by the owning producer."""

from __future__ import annotations

import contextlib
import contextvars
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .tracking import WorktreeRecord

from . import claim_kinds_registry as _claim_kinds_registry
from .worktrees_projection import MAX_TEXT_BYTES

MAX_CURRENT_CLAIM_LINKS = 8
_CHARTER_BATCH_THRESHOLD = 16

_ORIGINAL_PECKING_ORDER = _claim_kinds_registry.effective_pecking_order
_ORIGINAL_LABEL_OVERRIDES = _claim_kinds_registry.effective_label_overrides

_CLAIM_DISPLAY_DEFAULTS: contextvars.ContextVar[
    tuple[dict[str, int], dict[str, str]] | None
] = contextvars.ContextVar("worktrees_claim_display_defaults", default=None)


@contextlib.contextmanager
def _claim_display_scope() -> Iterator[None]:
    """Resolve effective claim pecking order and label overrides once per batch."""
    if (
        _CLAIM_DISPLAY_DEFAULTS.get() is not None
        or _claim_kinds_registry.effective_pecking_order is not _ORIGINAL_PECKING_ORDER
        or _claim_kinds_registry.effective_label_overrides is not _ORIGINAL_LABEL_OVERRIDES
    ):
        yield
        return
    try:
        defaults = (
            _claim_kinds_registry.effective_pecking_order(),
            _claim_kinds_registry.effective_label_overrides(),
        )
    except Exception:
        yield
        return
    token = _CLAIM_DISPLAY_DEFAULTS.set(defaults)
    try:
        yield
    finally:
        _CLAIM_DISPLAY_DEFAULTS.reset(token)


def selection_row(record: Any) -> dict[str, Any]:
    """Canonical identity and filter facts shared by refresh and publication."""
    path = Path(record.worktree_path) if record.worktree_path else None
    row: dict[str, Any] = {
        "id": record.worktree_id, "path": record.worktree_path,
        "status": record.status, **record.machine_fields,
        "checkout_present": bool(path and path.exists() and (path / ".git").exists()),
    }
    for field in ("creation_nonce", "codename"):
        if value := getattr(record, field):
            row[field] = value
    return row


def populate_claims(
    row: dict[str, Any], record: Any, active_pr: Any, *, current_only: bool,
    claim_records: dict[tuple[str, str, str], WorktreeRecord] | None = None,
) -> None:
    from . import claim_kinds_registry, claims_rank, claims_transitive_cli

    resources = claims_rank.claims_with_pr_backfill(record.resources, active_pr)
    unresolved_count = 0
    if any(claim.kind == "worktree" and claim.is_unsettled for claim in record.resources):
        if record.execution_machine:
            found, unresolved = claims_transitive_cli.transitive_obligations(
                record.worktree_id, record.repo, machine=record.execution_machine,
                _record=record, _records=claim_records,
            )
            unresolved_count = len(unresolved)
        else:
            found = []
            unresolved_count = 1
        refs = claims_rank.live_pr_claim_identities(resources)
        inherited = []
        for claim in found:
            if claim["kind"] != "pr" or len(claim["path"]) <= 1:
                continue
            identity = claims_rank.claim_url("pr", claim["ref"]) or claim["ref"]
            if identity not in refs:
                refs.add(identity)
                inherited.append(claim)
        resources.extend(inherited)
        row["claims_projection"] = {
            "inherited_pr_count": len(inherited),
            "unresolved_count": unresolved_count,
            "complete": unresolved_count == 0,
        }
    cached_defaults = (
        _CLAIM_DISPLAY_DEFAULTS.get()
        if (
            claim_kinds_registry.effective_pecking_order is _ORIGINAL_PECKING_ORDER
            and claim_kinds_registry.effective_label_overrides is _ORIGINAL_LABEL_OVERRIDES
        )
        else None
    )
    if cached_defaults is not None:
        pecking_order: dict[str, int] | None = cached_defaults[0]
        label_overrides: dict[str, str] | None = cached_defaults[1]
    else:
        try:
            pecking_order = claim_kinds_registry.effective_pecking_order()
            label_overrides = claim_kinds_registry.effective_label_overrides()
        except Exception:
            if current_only:
                raise
            pecking_order = None
            label_overrides = None
    try:
        entries = claims_rank.claim_entries_for_worktree(
            resources, own_repo=record.repo, limit=None if current_only else 2,
            pecking_order=pecking_order, label_overrides=label_overrides,
        )
    except Exception:
        if current_only:
            raise
        entries = []
    add_claims(row, record, entries, current_only=current_only)
    if current_only and unresolved_count:
        row["claims_links_complete"] = False
    from . import checkout_hydration_controls
    hydration_info = checkout_hydration_controls.project_hydration(
        record, turn_count=int(row.get("turn_count", 0)),
    )
    if hydration_info is not None:
        row["hydration"] = hydration_info


def add_claims(row: dict[str, Any], record: Any, entries: list[dict[str, Any]], *, current_only: bool) -> None:
    if not current_only:
        summary = " \u00b7 ".join(entry["label"] for entry in entries)
        if summary:
            row["claims_summary"] = summary
            row["claims_links"] = entries
        return
    kinds: Counter[str] = Counter()
    for claim in record.resources:
        if (claim.state or "").strip() in {"", "active", "at-rest"}:
            kinds[(claim.kind or "").strip() or "resource"] += 1
    row["claims_assets"] = {
        "held_count": sum(kinds.values()),
        "by_kind": dict(kinds),
        "details_available": bool(kinds),
    }
    links: list[dict[str, Any]] = []
    size = 0
    for entry in entries[:MAX_CURRENT_CLAIM_LINKS]:
        label_size = len(entry["label"].encode("utf-8"))
        if size + label_size + (5 if links else 0) > MAX_TEXT_BYTES:
            break
        links.append(entry)
        size += label_size + (5 if len(links) > 1 else 0)
    row["claims_links"] = links
    row["claims_link_count"] = len(entries)
    row["claims_links_complete"] = len(links) == len(entries)
    if links:
        row["claims_summary"] = " \u00b7 ".join(entry["label"] for entry in links)


def materialize(
    records: Iterable[WorktreeRecord], *, serialize: Callable[..., dict[str, Any]], observed_at: float, state_map: dict[str, Any],
    mux_map: dict[str, Any], session_ctx: Any, bare_orphan_wts: Any, bridge_live_wts: Any,
    claim_records: dict[tuple[str, str, str], WorktreeRecord] | None = None,
    downstream_states: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Reuse engine semantics without admitting historical collections.

    File, session, git and ledger work is owned by this publication path,
    never by resident or advisory reads.
    """
    rows = []
    records = list(records)
    if claim_records is None:
        claim_records = {
            (record.execution_machine, record.repo, record.worktree_id): record
            for record in records
            if hasattr(record, "machine") and hasattr(record, "repo")
        }
    from . import charter_metadata, controller_lineage, startup_policy, tracking_session_registry
    from .downstream_obligations import Observation

    downstream = Observation(
        claim_records.values(), state_map if downstream_states is None else downstream_states,
        claim_records=claim_records,
    )
    charter_scope = (
        charter_metadata.charter_batch_scope()
        if len(records) >= _CHARTER_BATCH_THRESHOLD
        else contextlib.nullcontext()
    )
    startup_scope = (
        startup_policy.startup_batch_scope()
        if len(records) >= _CHARTER_BATCH_THRESHOLD
        else contextlib.nullcontext()
    )
    with (
        controller_lineage.record_lookup_scope(claim_records),
        _claim_display_scope(),
        tracking_session_registry.repo_freshness_scope(),
        charter_scope,
        startup_scope,
    ):
        for record in records:
            wid = record.worktree_id
            row = serialize(
                record, current_only=True, state_info=state_map.get(wid),
                mux_info=mux_map.get(wid), session_ctx=session_ctx,
                bare_orphan_wts=bare_orphan_wts, bridge_live_wts=bridge_live_wts,
                claim_records=claim_records,
                downstream_observation=downstream,
            )
            row.update(selection_row(record))
            row["fact_provenance"] = {
                "record": {"quality": "current", "observed_at": observed_at},
                "git": {
                    "quality": "current" if wid in state_map else "unavailable",
                    "observed_at": observed_at if wid in state_map else None,
                },
                "mux": {
                    "quality": "current" if wid in mux_map else "unavailable",
                    "observed_at": observed_at if wid in mux_map else None,
                },
                "session": {
                    "quality": "current" if session_ctx is not None else "unavailable",
                    "observed_at": observed_at if session_ctx is not None else None,
                },
            }
            if wid not in mux_map and getattr(record, "mux_live", None) is not None:
                row["mux_last_known"] = {
                    "present": record.mux_live, "observed_at": record.mux_live_at,
                }
            rows.append(row)
    return rows
