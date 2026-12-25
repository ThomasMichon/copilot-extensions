"""An index row this build cannot decode is never an absent launch.

A replacement written by a newer (or broken) writer may carry fields this
build does not know. Treating that row as "no record" would let an
``allow_absent`` fence admit a stale caller -- releasing the replacement's
ownership -- and the next flush would erase the row. Instead the row is kept
verbatim across every flush, and every launch fence for its session fails
closed as a ``read`` failure. Rows that do decode (legacy records missing
newer fields, zero-port recovered records) keep working unchanged.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from agent_bridge.session_host.host_index import (
    HostIndex,
    HostIndexFenceError,
    HostRecord,
)

_MALFORMED: dict[str, Any] = {
    "session_id": "s2", "port": 7000, "host_pid": 70, "child_pid": 71,
    "nonce": "replacement", "field_from_a_newer_writer": True,
}


def _index_with_malformed(tmp_path: Path) -> tuple[HostIndex, HostRecord]:
    path = tmp_path / "hosts.json"
    good = HostRecord(session_id="s1", port=5555, host_pid=10, child_pid=11, nonce="a")
    HostIndex(path).register(good)
    raw = json.loads(path.read_text())
    raw["hosts"]["s2"] = dict(_MALFORMED)
    path.write_text(json.dumps(raw))
    return HostIndex(path), good


def _stored_row(path: Path, session_id: str) -> Any:
    return json.loads(path.read_text())["hosts"].get(session_id)


def test_undecodable_row_survives_flushes_for_other_sessions(tmp_path: Path) -> None:
    index, good = _index_with_malformed(tmp_path)
    assert index.get("s2") is None
    index.register(HostRecord(session_id="s3", port=6000, host_pid=60, child_pid=61))
    assert index.remove("s1") is True
    assert index.remove("s2") is False
    assert _stored_row(index._path, "s2") == _MALFORMED
    assert _stored_row(index._path, "s1") is None
    assert HostIndex(index._path).get("s3") is not None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"allow_absent": True},
        {"retire": True, "allow_absent": True},
        {"replacement": HostRecord(session_id="s2", port=1, host_pid=2, child_pid=3)},
    ],
)
def test_fence_fails_closed_on_an_undecodable_row(
    tmp_path: Path, kwargs: dict[str, Any],
) -> None:
    index, _good = _index_with_malformed(tmp_path)
    applied: list[str] = []
    with pytest.raises(HostIndexFenceError) as raised:
        index.fenced_launch("s2", None, apply=lambda: applied.append("x"), **kwargs)
    assert raised.value.reason == "read"
    assert applied == []
    assert _stored_row(index._path, "s2") == _MALFORMED


def test_plain_admission_refuses_an_undecodable_row(tmp_path: Path) -> None:
    index, _good = _index_with_malformed(tmp_path)
    with pytest.raises(HostIndexFenceError) as raised:
        index.fenced_launch("s2", None)
    assert raised.value.reason == "read"
    assert _stored_row(index._path, "s2") == _MALFORMED


def test_other_sessions_fence_normally_beside_an_undecodable_row(tmp_path: Path) -> None:
    index, good = _index_with_malformed(tmp_path)
    applied: list[str] = []
    index.fenced_launch("s1", good, retire=True, apply=lambda: applied.append("x"))
    assert applied == ["x"]
    assert HostIndex(index._path).get("s1") is None
    assert _stored_row(index._path, "s2") == _MALFORMED


def test_legacy_and_zero_port_rows_still_decode_and_fence(tmp_path: Path) -> None:
    path = tmp_path / "hosts.json"
    legacy = {"session_id": "old", "port": 5000, "host_pid": 50, "child_pid": 51}
    recovered = {
        "session_id": "zero", "port": 0, "host_pid": 0, "child_pid": 0,
        "boundary": "codespace", "endpoint": {"kind": "codespace"},
    }
    path.write_text(json.dumps({"version": 1, "hosts": {"old": legacy, "zero": recovered}}))
    index = HostIndex(path)
    old = index.get("old")
    zero = index.get("zero")
    assert old is not None and zero is not None and zero.port == 0
    index.fenced_launch("zero", zero, retire=True)
    index.fenced_launch("old", old)
    fresh = HostIndex(path)
    assert fresh.get("zero") is None
    assert fresh.get("old") == old


def _index_with_mismatched_key(tmp_path: Path) -> tuple[HostIndex, dict[str, Any]]:
    path = tmp_path / "hosts.json"
    HostIndex(path).register(HostRecord(session_id="s3", port=6000, host_pid=60, child_pid=61))
    raw = json.loads(path.read_text())
    row = asdict(HostRecord(session_id="s2", port=5555, host_pid=10, child_pid=11, nonce="b"))
    raw["hosts"]["s1"] = row
    path.write_text(json.dumps(raw))
    return HostIndex(path), row


@pytest.mark.parametrize("session_id", ["s1", "s2"])
def test_a_row_filed_under_another_sessions_key_is_unknown_to_both(
    tmp_path: Path, session_id: str,
) -> None:
    """4821219798: ``hosts["s1"]`` naming ``s2`` is neither s1's launch nor s2's.

    The key and the embedded id disagree, so the row is never re-keyed or
    trusted: both sessions' admissions and fences fail closed as ``read``,
    and the raw row survives another session's flush.
    """
    index, row = _index_with_mismatched_key(tmp_path)
    assert index.get("s1") is None and index.get("s2") is None
    with pytest.raises(HostIndexFenceError) as admitted:
        index.admit(session_id)
    assert admitted.value.reason == "read"
    applied: list[str] = []
    with pytest.raises(HostIndexFenceError) as fenced:
        index.fenced_launch(
            session_id, None, retire=True, allow_absent=True,
            apply=lambda: applied.append("x"),
        )
    assert fenced.value.reason == "read" and applied == []
    index.register(HostRecord(session_id="s4", port=6100, host_pid=62, child_pid=63))
    assert _stored_row(index._path, "s1") == row
    assert _stored_row(index._path, "s2") is None


@pytest.mark.parametrize(
    "payload",
    ['{"version": 1, "hosts": {"s1": ' + "7" * 5000 + "}}", "[" * 100_000],
    ids=["oversized-integer-literal", "deep-nesting"],
)
def test_an_unparseable_index_is_unreadable_not_a_startup_crash(
    tmp_path: Path, payload: str,
) -> None:
    """4822279075: no index read escapes as an exception.

    An integer literal beyond the interpreter's digit limit raises a plain
    ``ValueError`` and deep nesting a ``RecursionError``, neither of which
    is a ``JSONDecodeError``: loading the index at startup keeps an empty
    cache instead of crashing, and strict admission reports ``read``
    without rewriting the file.
    """
    path = tmp_path / "hosts.json"
    path.write_text(payload)
    index = HostIndex(path)
    index.refresh()
    assert index.get("s1") is None
    with pytest.raises(HostIndexFenceError) as raised:
        index.admit("s1")
    assert raised.value.reason == "read"
    assert path.read_text() == payload
