"""Hosted stderr log pruning never removes a log a live Host may still write.

The Host keeps its transport child's stderr log open for the session's whole
life, so a quiet session's log can be older than the retention age while it
is still in use. Only logs no Host record names are aged out.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from agent_bridge.config import config_dir
from agent_bridge.db import Database
from agent_bridge.hosted_transport_launch import _STDERR_LOG_RETENTION_SECONDS, _new_stderr_log
from agent_bridge.session_host.host_index import HostIndex, HostRecord
from agent_bridge.session_manager import SessionManager


@pytest.fixture
def manager(tmp_path: Path) -> Iterator[SessionManager]:
    db = Database(tmp_path / "s.db")
    try:
        yield SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
    finally:
        db.close()


def _log_dir() -> Path:
    directory = Path(os.path.abspath(config_dir())) / "hosted-stderr"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def _aged(name: str) -> Path:
    path = _log_dir() / name
    path.write_text("old diagnostics\n")
    stale = time.time() - _STDERR_LOG_RETENTION_SECONDS - 3600
    os.utime(path, (stale, stale))
    return path


def _index(manager: SessionManager) -> HostIndex:
    index: HostIndex | None = manager._host_index
    assert index is not None
    return index


def _record_naming(log: Path) -> HostRecord:
    return HostRecord(
        session_id="live", port=1, host_pid=1001, child_pid=1002,
        extra={"hosted_transport": "ssh", "stderr_log": str(log)},
    )


def test_a_live_records_quiet_log_is_kept(manager: SessionManager) -> None:
    index = _index(manager)
    live, orphan = _aged("live-1.log"), _aged("orphan-1.log")
    index.register(_record_naming(live))

    _new_stderr_log("next", str(index._path))

    assert live.exists()
    assert not orphan.exists()


def test_a_retired_records_log_ages_out(manager: SessionManager) -> None:
    index = _index(manager)
    live = _aged("live-2.log")
    index.register(_record_naming(live))
    index.remove("live")

    _new_stderr_log("next", str(index._path))

    assert not live.exists()


def test_nothing_is_pruned_while_the_index_is_unreadable(manager: SessionManager) -> None:
    index = _index(manager)
    orphan = _aged("orphan-3.log")
    index._path.parent.mkdir(parents=True, exist_ok=True)
    index._path.write_text("{not json")

    _new_stderr_log("next", str(index._path))
    _new_stderr_log("unknown-index")

    assert orphan.exists()

