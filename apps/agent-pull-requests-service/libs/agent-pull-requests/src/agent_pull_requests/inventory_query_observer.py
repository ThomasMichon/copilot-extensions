"""Compact inventory shares the observer's retained account/API query owner."""

from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING

from .filtered_state import Checkpoint, Document
from .inventory_query_native import acquire
from .native_command import NativeCommandNotStarted
from .snapshot_batch_state import BatchAdmission, BatchDeferral, scope

if TYPE_CHECKING:
    from .watch_observer import NativeObservationBinding, ReplayObserver

class _InventoryDeferred(Exception):
    def __init__(self, deferral: BatchDeferral) -> None:
        self.deferral = deferral


def inventory(
    owner: ReplayObserver, binding: NativeObservationBinding, *,
    expires_at: int, checkpoint: Checkpoint | None,
) -> Document:
    identity = binding.repository_identity
    assert identity is not None
    admission, key = BatchAdmission(owner.store), scope(identity)
    operation: str | None = None
    deadline = time.monotonic() + max(0, expires_at - owner.store.clock())

    def check() -> None:
        owner.store.check_current(expires_at, checkpoint)

    def admitted(native_deadline: float) -> None:
        nonlocal operation
        result = admission.begin_outcome(
            key, expires_at=expires_at, checkpoint=checkpoint, native_deadline=native_deadline,
        )
        if isinstance(result, BatchDeferral):
            raise _InventoryDeferred(result)
        operation = result

    try:
        value, backoff, resolved = acquire(
            binding, checkpoint=check, deadline=deadline, on_admitted=admitted,
        )
    except _InventoryDeferred as exc:
        scan: Document = {
            "outcome": "unavailable", "numbers": [], "pages": 0, "error": exc.deferral.reason,
        }
        if exc.deferral.retry_at is not None:
            scan["next_eligible_at"] = math.ceil(exc.deferral.retry_at)
        return scan
    except NativeCommandNotStarted:
        if operation is not None:
            admission.cancel_prelaunch(
                key, operation, expires_at=expires_at, checkpoint=checkpoint,
            )
        raise
    if operation is None:
        raise ValueError("native inventory omitted its durable admission")
    if resolved:
        admission.finish(key, operation, backoff, expires_at=expires_at, checkpoint=checkpoint)
    return value
