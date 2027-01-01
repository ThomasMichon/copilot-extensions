"""Bounded stage labels for observation lock refusals, never holder identities."""

import time
from collections.abc import Callable
from enum import StrEnum
from typing import TypeVar

from single_instance_lease import OperationLockedError

_T = TypeVar("_T")


class Stage(StrEnum):
    REPLAY_SWEEP = "replay-sweep"
    REPLAY_TARGETS = "replay-targets"
    REPLAY_PUBLISH = "replay-publication"
    REPO_PLAN = "repository-planning"
    REPO_RECONCILE = "repository-reconciliation"
    REPO_PUBLISH = "repository-publication"
    INVENTORY_PUBLISH = "inventory-publication"
    FILTER_SPONSORS = "filter-sponsors"
    FILTER_DEMANDS = "filtered-demands"
    FILTER_PUBLISH = "filtered-publication"


class ObservationLocked(OperationLockedError):
    def __init__(self, stage: Stage) -> None:
        self.stage = stage
        super().__init__(stage.value)


def attributed(stage: Stage, operation: Callable[[], _T]) -> _T:
    try:
        return operation()
    except ObservationLocked:
        raise
    except OperationLockedError:
        raise ObservationLocked(stage) from None


def retry_attributed(
    stage: Stage, operation: Callable[[], _T], check: Callable[[], None], *, deadline: float,
) -> _T:
    while True:
        check()
        try:
            return operation()
        except OperationLockedError as error:
            if time.monotonic() >= deadline:
                if isinstance(error, ObservationLocked):
                    raise
                raise ObservationLocked(stage) from None
            time.sleep(min(.01, max(0, deadline - time.monotonic())))


def stage_label(error: OperationLockedError) -> str:
    stage = error.stage if isinstance(error, ObservationLocked) else None
    return stage.value if isinstance(stage, Stage) else "unknown"
