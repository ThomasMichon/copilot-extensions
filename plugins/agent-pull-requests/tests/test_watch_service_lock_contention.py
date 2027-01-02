"""Contention warnings expose the observation stage without lock details."""

import asyncio
import time
from collections.abc import Callable
from types import SimpleNamespace

import pytest
from single_instance_lease import OperationLock, OperationLockedError
from test_native_read_concurrency import SCOPE, service, store as store

from agent_pull_requests import watch_lock_contention, watch_observer
from agent_pull_requests.watch_contract import PRSnapshot
from agent_pull_requests.watch_lock_contention import ObservationLocked, Stage, retry_attributed, stage_label
from agent_pull_requests.watch_replay_store import ReplayStore


async def wait_for(predicate: Callable[[], bool]) -> None:
    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(.001)

    await asyncio.wait_for(poll(), 3)


def test_real_contention_reports_replay_sweep_and_recovers(
    store: ReplayStore, caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        owner = service(store)
        await owner.start()
        try:
            await wait_for(lambda: owner.status()["ready"])
            with OperationLock(store.root / "watch-replay.lock"):
                await wait_for(lambda: "outcome=lock-contention" in caplog.text)
                assert "lock_stage=replay-sweep" in caplog.text
                assert str(store.root) not in caplog.text
                assert owner.status()["writer_held"] and not owner.status()["ready"]
            await wait_for(lambda: owner.status()["ready"])
        finally:
            await owner.close(timeout=3)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("operation", "busy_attempt"),
    [("sweep_timeouts", 1), ("observation_targets", 1), ("sweep_timeouts", 2)],
    ids=["initial-sweep", "target-lookup", "empty-pending-sweep"],
)
def test_transient_preflight_contention_completes_the_same_cycle(
    store: ReplayStore, monkeypatch: pytest.MonkeyPatch, operation: str, busy_attempt: int,
) -> None:
    expires_at = int(time.time()) + 5
    store.execute(SCOPE, "register", {
        "request_id": "original", "issued_at": time.time(), "number": 1, "until": ("merged",),
    }, expires_at=expires_at)
    original: Callable[..., object] = getattr(store, operation)
    attempts = reads = 0

    def once_contended(*, expires_at: int, checkpoint: Callable[[], None] | None = None) -> object:
        nonlocal attempts
        attempts += 1
        if attempts == busy_attempt:
            assert reads == 0
            with OperationLock(store.root / "watch-replay.lock"):
                return original(expires_at=expires_at, checkpoint=checkpoint)
        return original(expires_at=expires_at, checkpoint=checkpoint)

    def fetch(*_args: object, **_kwargs: object) -> PRSnapshot:
        nonlocal reads
        reads += 1
        return PRSnapshot(merged=True)

    monkeypatch.setattr(store, operation, once_contended)
    monkeypatch.setattr(watch_observer, "fetch_snapshot", fetch)
    result = service(store).observer.cycle(expires_at=expires_at)
    assert result == {"status": "observed", "observed": 1, "unavailable": 0, "unbound": 0}
    assert attempts > busy_attempt and reads == 1


@pytest.mark.parametrize("already_attributed", [False, True])
def test_exhausted_retry_attributes_only_unlabelled_contention(
    monkeypatch: pytest.MonkeyPatch, already_attributed: bool,
) -> None:
    now = 0.0
    attempts = 0
    error = (
        ObservationLocked(Stage.REPLAY_PUBLISH)
        if already_attributed
        else OperationLockedError("other execution holds /example/opaque.lock")
    )

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    def blocked() -> None:
        nonlocal attempts
        attempts += 1
        raise error

    monkeypatch.setattr(watch_lock_contention, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    with pytest.raises(ObservationLocked) as caught:
        retry_attributed(Stage.INVENTORY_PUBLISH, blocked, lambda: None, deadline=.02)

    expected = Stage.REPLAY_PUBLISH if already_attributed else Stage.INVENTORY_PUBLISH
    assert attempts == 2 and now == .02
    assert stage_label(caught.value) == str(caught.value) == expected.value
    if already_attributed:
        assert caught.value is error
    else:
        assert caught.value.__suppress_context__


@pytest.mark.parametrize("stage", ["replay-targets", "unknown"])
def test_observation_contention_does_not_log_untrusted_details(
    store: ReplayStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, stage: str,
) -> None:
    details = "other execution holds /example/opaque.lock"

    def blocked(**_kwargs: object) -> None:
        raise OperationLockedError(details)

    async def scenario() -> None:
        owner = service(store)
        await owner.start()
        try:
            await wait_for(lambda: owner.status()["ready"])
            if stage == "replay-targets":
                monkeypatch.setattr(store, "observation_targets", blocked)
            else:
                monkeypatch.setattr(owner.observer, "cycle", blocked)
            await wait_for(lambda: "outcome=lock-contention" in caplog.text)
            assert f"lock_stage={stage}" in caplog.text
            assert "/example/opaque.lock" not in caplog.text
            assert owner.status()["writer_held"] and not owner.status()["ready"]
        finally:
            await owner.close(timeout=3)

    asyncio.run(scenario())
