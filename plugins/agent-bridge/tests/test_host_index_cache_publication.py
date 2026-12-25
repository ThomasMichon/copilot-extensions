"""A registration in a worker thread is never lost to a refresh on the event loop.

A launch's index transaction runs off the loop while the loop may refresh the
same :class:`HostIndex`. The transaction flushes its own map (never the
shared cache) and publishes it under the index lock; a lock-free refresh
publishes only when no publication overtook its read.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from agent_bridge.session_host.host_index import HostIndex, HostRecord


def _rec(session_id: str, port: int) -> HostRecord:
    return HostRecord(session_id=session_id, port=port, host_pid=port + 1, child_pid=port + 2)


def test_a_refresh_during_a_worker_registration_keeps_the_new_launch(tmp_path: Path) -> None:
    path = tmp_path / "hosts.json"
    HostIndex(path).register(_rec("s0", 5000))
    index = HostIndex(path)
    entered, go = threading.Event(), threading.Event()
    original = index._flush
    calls = 0

    def paused_flush(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            assert go.wait(5)
        original(*args, **kwargs)

    index._flush = paused_flush  # type: ignore[method-assign]
    worker = threading.Thread(target=index.register, args=(_rec("s1", 6000),))
    worker.start()
    try:
        assert entered.wait(5)
        index.refresh()  # the loop reloads the pre-registration file meanwhile
    finally:
        go.set()
        worker.join(10)
    assert not worker.is_alive()
    assert HostIndex(path).get("s1") is not None, "the registration was not persisted"
    assert index.get("s1") is not None
    assert index.get("s0") is not None


def test_a_refresh_overtaken_by_a_registration_never_rolls_the_cache_back(
    tmp_path: Path,
) -> None:
    path = tmp_path / "hosts.json"
    HostIndex(path).register(_rec("s0", 5000))
    index = HostIndex(path)
    original = index._load_or_raise

    def stale_read(*args: Any, **kwargs: Any) -> Any:
        stale = original(*args, **kwargs)
        index._load_or_raise = original  # type: ignore[method-assign]
        index.register(_rec("s1", 6000))  # publishes after the read began
        return stale

    index._load_or_raise = stale_read  # type: ignore[method-assign]
    index.refresh()
    assert index.get("s1") is not None


def test_an_overtaken_refresh_retries_and_sees_another_writer(tmp_path: Path) -> None:
    path = tmp_path / "hosts.json"
    HostIndex(path).register(_rec("s0", 5000))
    index = HostIndex(path)
    original = index._load_or_raise

    def overtaken_read(*args: Any, **kwargs: Any) -> Any:
        index._load_or_raise = original  # type: ignore[method-assign]
        index.register(_rec("s1", 6000))
        HostIndex(path).register(_rec("s2", 7000))  # another daemon's writer
        return original(*args, **kwargs)

    index._load_or_raise = overtaken_read  # type: ignore[method-assign]
    index.refresh()
    assert index.get("s1") is not None
    assert index.get("s2") is not None
