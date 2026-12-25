"""Qualification, admission and inventory turns for the serialized observer."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .filtered_state import Checkpoint, Document
from .read_allowance import Deferral, decode_decision
from .repository_native import RepositoryNativeUnsupported

if TYPE_CHECKING:
    from .observation_binding import NativeObservationBinding
    from .refresh_hints import HintKey
    from .watch_observer import ReplayObserver


@dataclass
class InventoryPass:
    inventories: dict[str, Document] = field(default_factory=dict)
    qualified: set[tuple[str, str]] = field(default_factory=set)
    pre_inventory_hints: dict[HintKey, int] = field(default_factory=dict)
    early_result: Document | None = None


def _unavailable(binding: NativeObservationBinding, reason: str) -> Document:
    result: Document = {"outcome": "unavailable", "numbers": [], "pages": 0, "error": reason}
    if binding.filter_revision is not None:
        result["filter_revision"] = binding.filter_revision
    return result


def _note_deferral(scan: Document, refusal: Deferral) -> None:
    scan["error"] = "local-admission-deferred"
    if refusal.retry_at is not None and 0 < refusal.retry_at <= 253402300799:
        scan["next_eligible_at"] = math.ceil(refusal.retry_at)


def collect(
    owner: ReplayObserver, *, expires_at: int, checkpoint: Checkpoint | None,
    consume_waiting: Callable[[NativeObservationBinding], Document | None],
    qualify_native: Callable[[NativeObservationBinding], None],
    fetch_inventory: Callable[[NativeObservationBinding], Document],
) -> InventoryPass:
    result = InventoryPass()

    def check() -> None:
        owner.store.check_current(expires_at, checkpoint)

    for binding in owner.bindings.values():
        if binding.repository_identity is None:
            continue
        if owner._is_read_backed_off(binding):
            reason = (
                "provider_retry_after_cooldown"
                if binding.population_filter is not None and owner._is_ado_cooled_down(binding)
                else "provider_read_backoff_cooldown"
            )
            result.inventories[binding.account] = _unavailable(binding, reason)
            continue
        try:
            if binding.population_filter is None:
                qualify_native(binding)
            else:
                from .population_inventory_observer import qualify
                qualify(binding, checkpoint=check, cache=owner._population_qualify_cache)
            result.qualified.add((binding.account, binding.repo))
        except RepositoryNativeUnsupported:
            raise
        except ValueError:
            check()
            result.inventories[binding.account] = _unavailable(
                binding, "qualification_unavailable",
            )
            continue
        if owner._allowance.batch_size is None:
            result.early_result = consume_waiting(binding)
            if result.early_result is not None:
                return result

    result.pre_inventory_hints = owner._refresh_hints.snapshot()
    for binding in owner.bindings.values():
        if (binding.account, binding.repo) not in result.qualified:
            continue
        if owner._is_read_backed_off(binding):
            result.inventories[binding.account] = _unavailable(
                binding, "provider_read_backoff_cooldown",
            )
            continue
        try:
            selected, deferral = owner._allowance.authorize(binding, "inventory", checkpoint=check)
            if selected is None:
                scan = _unavailable(binding, "local-admission-deferred")
                if deferral is not None:
                    _note_deferral(scan, deferral)
            elif selected.population_filter is not None:
                from .population_inventory_observer import inventory as population_inventory
                scan = population_inventory(
                    owner, selected, expires_at=expires_at, checkpoint=checkpoint,
                )
            elif selected.inventory_query is not None:
                from .inventory_query_observer import inventory as query_inventory
                scan = query_inventory(
                    owner, selected, expires_at=expires_at, checkpoint=checkpoint,
                )
            else:
                from .snapshot_batch_observer import allowed
                if not allowed(owner, selected, expires_at=expires_at, checkpoint=checkpoint):
                    raise ValueError("provider backoff or unresolved query admission")
                scan = fetch_inventory(selected)
            if "read_deferral" in scan:
                refusal = decode_decision(scan["read_deferral"])
                if refusal is not None:
                    owner._allowance.record_deferral(binding, "inventory", refusal)
                    _note_deferral(scan, refusal)
        except RepositoryNativeUnsupported:
            raise
        except ValueError:
            check()
            scan = _unavailable(binding, "inventory_unavailable")
        result.inventories[binding.account] = scan

    if owner._allowance.batch_size is not None:
        for binding in owner.bindings.values():
            if (binding.account, binding.repo) in result.qualified:
                result.early_result = consume_waiting(binding)
                if result.early_result is not None:
                    return result
    return result
