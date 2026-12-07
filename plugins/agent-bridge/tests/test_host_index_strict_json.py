"""4822792349: every Host index read is one exact, strict JSON reading.

``json.loads`` keeps the last of a repeated key, so an envelope carrying a
live ``hosts`` map followed by ``"hosts": {}`` -- or a session, record field
or ``extra`` entry repeated with a harmless second value -- reads as if the
launch were absent or different. ``true`` and ``1.0`` compare equal to the
version ``1``, and ``NaN``/``Infinity`` (or a float literal too large to be
finite) are not JSON numbers a writer of ours produces. Each is unknown
storage: strict admission and the launch fence report ``read`` instead of
admitting a respawn or an ownership release, and a read-modify-write for
another session raises instead of rewriting (and so downgrading or
erasing) the file.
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

_LIVE = HostRecord(session_id="s1", port=5555, host_pid=10, child_pid=11, nonce="a")


def _row(drop: str | None = None, **change: Any) -> str:
    """The live s1 row as JSON text, without ``drop`` so a raw field can follow."""
    row = {**asdict(_LIVE), **change}
    if drop is not None:
        del row[drop]
    return json.dumps(row)


def _with_field(name: str, raw_value: str, *, drop: bool = False) -> str:
    """The live row with ``name`` appended last as the raw JSON ``raw_value``.

    With ``drop`` the row's own ``name`` is left out first, so the appended
    member is its only occurrence; otherwise the field repeats.
    """
    return _row(name if drop else None)[:-1] + f', "{name}": {raw_value}}}'


def _envelope(hosts: str, *, version: str = "1", tail: str = "") -> str:
    return f'{{"version": {version}, "hosts": {hosts}{tail}}}'


def _s1(row: str) -> str:
    return f'{{"s1": {row}}}'


_LIVE_HOSTS = _s1(_row())

_UNKNOWN = {
    "duplicate-hosts-map": _envelope(_LIVE_HOSTS, tail=', "hosts": {}'),
    "duplicate-session-key": _envelope(f'{{"s1": {_row()}, "s1": {_row(nonce="b")}}}'),
    "duplicate-record-field": _envelope(_s1(_with_field("host_pid", "99"))),
    "duplicate-extra-key": _envelope(
        _s1(_with_field("extra", '{"retiring": true, "retiring": false}', drop=True)),
    ),
    "version-true": _envelope(_LIVE_HOSTS, version="true"),
    "version-1.0": _envelope(_LIVE_HOSTS, version="1.0"),
    "version-string": _envelope(_LIVE_HOSTS, version='"1"'),
    "version-2": _envelope(_LIVE_HOSTS, version="2"),
    "unknown-envelope-field": _envelope(_LIVE_HOSTS, tail=', "note": 1'),
    "nan-created-at": _envelope(_s1(_with_field("created_at", "NaN", drop=True))),
    "infinity-in-endpoint": _envelope(
        _s1(_with_field("endpoint", '{"port": Infinity}', drop=True)),
    ),
    "overflowing-float-in-extra": _envelope(
        _s1(_with_field("extra", '{"observed": 1e999}', drop=True)),
    ),
}


def _written(tmp_path: Path, wire: str) -> HostIndex:
    HostIndex.provision_root(tmp_path / "hosts")
    path = tmp_path / "hosts" / "index.json"
    path.write_text(wire, encoding="utf-8")
    return HostIndex(path)


def test_the_valid_envelope_these_cases_vary_is_admitted(tmp_path: Path) -> None:
    index = _written(tmp_path, _envelope(_LIVE_HOSTS))
    assert index.admit("s1") == _LIVE


@pytest.mark.parametrize("wire", list(_UNKNOWN.values()), ids=list(_UNKNOWN))
def test_strict_admission_refuses_a_lenient_reading(tmp_path: Path, wire: str) -> None:
    index = _written(tmp_path, wire)
    with pytest.raises(HostIndexFenceError) as raised:
        index.admit("s1")
    assert raised.value.reason == "read"
    assert index._path.read_text(encoding="utf-8") == wire


@pytest.mark.parametrize("wire", list(_UNKNOWN.values()), ids=list(_UNKNOWN))
@pytest.mark.parametrize(
    ("expected", "kwargs"),
    [
        (None, {"replacement": HostRecord(session_id="s1", port=6000, host_pid=60, child_pid=61)}),
        (_LIVE, {"retire": True, "allow_absent": True}),
    ],
    ids=["respawn", "release"],
)
def test_the_launch_fence_refuses_a_lenient_reading(
    tmp_path: Path, wire: str, expected: HostRecord | None, kwargs: dict[str, Any],
) -> None:
    index = _written(tmp_path, wire)
    applied: list[str] = []
    with pytest.raises(HostIndexFenceError) as raised:
        index.fenced_launch("s1", expected, apply=lambda: applied.append("x"), **kwargs)
    assert raised.value.reason == "read"
    assert applied == []
    assert index._path.read_text(encoding="utf-8") == wire


@pytest.mark.parametrize("wire", list(_UNKNOWN.values()), ids=list(_UNKNOWN))
def test_another_sessions_write_never_rewrites_a_lenient_reading(
    tmp_path: Path, wire: str,
) -> None:
    index = _written(tmp_path, wire)
    with pytest.raises(ValueError):
        index.register(HostRecord(session_id="s2", port=6100, host_pid=62, child_pid=63))
    assert index._path.read_text(encoding="utf-8") == wire


def test_the_writer_never_emits_a_number_the_reader_refuses(tmp_path: Path) -> None:
    index = _written(tmp_path, _envelope("{}"))
    with pytest.raises(ValueError):
        index.register(HostRecord(
            session_id="s2", port=6100, host_pid=62, child_pid=63, created_at=float("nan"),
        ))
    assert index._path.read_text(encoding="utf-8") == _envelope("{}")
