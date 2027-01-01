"""Contention warnings expose the observation stage without lock details."""

import asyncio
from collections.abc import Callable

import pytest
from single_instance_lease import OperationLock, OperationLockedError
from test_native_read_concurrency import service, store as store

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
