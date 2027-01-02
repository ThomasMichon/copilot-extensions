"""Bounded stage labels for observation lock refusals, never holder identities."""

import time
from collections.abc import Callable
from enum import Enum
from typing import TypeVar

from single_instance_lease import OperationLockedError

_T = TypeVar("_T")
REPLAY_PREFLIGHT_RETRY_SECONDS = 0.25


class Stage(str, Enum):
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
    check()
    while True:
        try:
            return operation()
        except OperationLockedError as error:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(.01, remaining))
                check()
                if time.monotonic() < deadline:
                    continue
            if isinstance(error, ObservationLocked):
                raise
            raise ObservationLocked(stage) from None


def stage_label(error: OperationLockedError) -> str:
    stage = error.stage if isinstance(error, ObservationLocked) else None
    return stage.value if isinstance(stage, Stage) else "unknown"
