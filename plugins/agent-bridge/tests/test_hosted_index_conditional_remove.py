"""A hosted reap removes only the Host record it retired, across bridge generations.

Each bridge generation holds its own cached ``HostIndex`` over one shared
file. A reap that read this generation's cached record and then removed the
session's entry unconditionally would delete a Host another generation
registered for the same session in the meantime. These regressions register
that replacement from a separate process, so this process's cache is stale.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from agent_bridge.db import Database
from agent_bridge.hosted_transport_launch import retire_index_record
from agent_bridge.session_host.host_index import HostIndex, HostRecord
from agent_bridge.session_manager import SessionManager

_REGISTER = (
    "import json, sys\n"
    "from agent_bridge.session_host.host_index import HostIndex, HostRecord\n"
    "HostIndex(sys.argv[1]).register(HostRecord(**json.loads(sys.argv[2])))\n"
)


@pytest.fixture
def manager(tmp_path: Path) -> Iterator[SessionManager]:
    db = Database(tmp_path / "s.db")
    try:
        yield SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
    finally:
        db.close()


def _index(manager: SessionManager) -> HostIndex:
    index: HostIndex | None = manager._host_index
    assert index is not None
    return index


def _record(host_pid: int, *, boundary: str = "local") -> HostRecord:
    return HostRecord(
        session_id="s1", port=host_pid, host_pid=host_pid, child_pid=host_pid + 1,
        boundary=boundary, endpoint={"kind": "test"} if boundary != "local" else {},
        extra={"hosted_transport": "ssh"},
    )


def _register_elsewhere(index: HostIndex, record: HostRecord) -> None:
    """Register ``record`` from another process, as another bridge generation would."""
    subprocess.run(
        [sys.executable, "-c", _REGISTER, str(index._path), json.dumps(asdict(record))],
        check=True, timeout=30,
    )


def _on_disk(index: HostIndex) -> HostRecord | None:
    return HostIndex(index._path).get("s1")


def test_a_record_replaced_by_another_generation_is_kept(manager: SessionManager) -> None:
    index = _index(manager)
    index.register(_record(1001))
    _register_elsewhere(index, _record(2001))

    assert retire_index_record(index, "s1", lambda rec: rec.host_pid == 1001) is False

    kept = _on_disk(index)
    assert kept is not None and kept.host_pid == 2001


def test_a_replacement_after_the_match_is_kept(manager: SessionManager) -> None:
    index = _index(manager)
    index.register(_record(1001))

    def match_then_replace(rec: Any) -> bool:
        _register_elsewhere(index, _record(2001))
        return bool(rec.host_pid == 1001)

    assert retire_index_record(index, "s1", match_then_replace) is False

    kept = _on_disk(index)
    assert kept is not None and kept.host_pid == 2001


def test_the_matched_record_is_removed(manager: SessionManager) -> None:
    index = _index(manager)
    index.register(_record(1001))

    assert retire_index_record(index, "s1", lambda rec: rec.host_pid == 1001) is True
    assert retire_index_record(index, "s1", lambda rec: True) is None
    assert _on_disk(index) is None



def test_an_unreadable_index_retires_nothing(manager: SessionManager) -> None:
    index = _index(manager)
    index.register(_record(1001))
    # Another generation's cache still names the record; the file does not parse.
    Path(index._path).write_text("{not json", encoding="utf-8")

    assert retire_index_record(index, "s1", lambda rec: True) is False
    assert Path(index._path).read_text(encoding="utf-8") == "{not json"
