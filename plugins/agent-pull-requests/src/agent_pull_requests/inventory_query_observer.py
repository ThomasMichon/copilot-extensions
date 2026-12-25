"""Compact inventory shares the observer's retained account/API query owner."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from .filtered_state import Checkpoint, Document
from .inventory_query_native import acquire
from .native_command import NativeCommandNotStarted
from .read_allowance import decode_decision
from .snapshot_batch_state import BatchAdmission, scope

if TYPE_CHECKING:
    from .watch_observer import NativeObservationBinding, ReplayObserver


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
        operation = admission.begin(
            key, expires_at=expires_at, checkpoint=checkpoint, native_deadline=native_deadline,
        )
        if operation is None:
            raise ValueError("provider query admission withheld")

    try:
        value, backoff, resolved = acquire(
            binding, checkpoint=check, deadline=deadline, on_admitted=admitted,
        )
    except NativeCommandNotStarted:
        if operation is not None:
            admission.cancel_prelaunch(key, operation, expires_at=expires_at, checkpoint=checkpoint)
        raise
    if operation is None:
        raise ValueError("native inventory omitted its durable admission")
    if resolved:
        admission.finish(key, operation, backoff, expires_at=expires_at, checkpoint=checkpoint)
    if "read_deferral" in value:
        denial = decode_decision(value.pop("read_deferral"))
        if denial is not None:
            owner._allowance.record_deferral(binding, "inventory", denial)
            value["error"] = denial.reason
    return value
