"""The far-side v2 launch journal in the Host index (design sections 6.1 and 11).

A v2 launch is journalled ``launching`` before it runs and moves to
``live`` only forward. The journal lives in the same index file as v1
launches, but no v1 path -- the cache, register, claim, retire or a launch
fence -- ever reads a v2 row as a record it may change.
"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from agent_bridge.session_host import host_record_v2
from agent_bridge.session_host.host_index import (
    HostIndex,
    HostIndexFenceError,
    HostRecord,
)
from agent_bridge.session_host.host_inventory import HostInventoryError, read_inventory

_LAUNCH = "0123456789abcdef0123456789abcdef"
_OTHER = "fedcba9876543210fedcba9876543210"
_SECRET = "5e" * 32
_BOOT = "00000000-0000-4000-8000-000000000001"


def _instance() -> dict[str, Any]:
    return {
        "boot_id": _BOOT, "pidns": "pid:[4026532001]", "init_start": 17,
        "dir_token": "b" * 32, "machine_id": "c" * 32,
    }


def _launching(sid: str = "s1", **changes: Any) -> HostRecord:
    record = HostRecord(
        session_id=sid, port=0, host_pid=0, child_pid=0, protocol_version=2,
        boundary="container", launch_id=_LAUNCH, launch_secret=_SECRET,
        launch_state="launching", instance=_instance(), instance_scope="start",
        runtime_identity={"kind": "container", "id": "abc"}, p3_eligible=True,
    )
    return replace(record, **changes)


_LIVE: dict[str, Any] = {
    "launch_state": "live", "port": 40000, "host_pid": 4242, "child_pid": 4243,
    "host_start_ticks": 123456, "host_sid": 4242, "host_generation": "d" * 32,
}


def _index(tmp_path: Path) -> HostIndex:
    return HostIndex(tmp_path / "hosts" / "index.json")


def _rows(index: HostIndex) -> dict[str, Any]:
    hosts: dict[str, Any] = json.loads(index._path.read_text())["hosts"]
    return hosts


# -- the record ---------------------------------------------------------------


def test_a_well_formed_launch_validates_launching_and_live() -> None:
    host_record_v2.validate(_launching())
    host_record_v2.validate(_launching(**_LIVE))


@pytest.mark.parametrize("changes", [
    {"launch_id": "not-hex"},
    {"launch_secret": "5e" * 31},
    {"launch_state": "dead"},
    {"instance_scope": "strong"},
    {"fence_token": "zz"},
    {"nonce": "v1-nonce"},
    {"boundary": "local"},
    {"boundary": ""},
    {"port": True},
    {"p3_eligible": 1},
    {"host_sid": -1},
    {"instance": {}},
    {"instance": {**_instance(), "boot_id": 7}},
    {"protocol_version": 1},
    {**_LIVE, "host_generation": ""},
    {**_LIVE, "port": 0},
])
def test_a_malformed_launch_is_refused_without_its_values(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError) as caught:
        host_record_v2.validate(_launching(**changes))
    assert _SECRET not in str(caught.value)


def test_a_v1_row_omits_every_v2_field_and_never_carries_one() -> None:
    v1 = HostRecord(session_id="s1", port=5555, host_pid=10, child_pid=11, nonce="n")
    assert not set(host_record_v2.V2_DEFAULTS) & set(host_record_v2.record_wire(v1))
    with pytest.raises(ValueError):
        host_record_v2.record_wire(replace(v1, launch_id=_LAUNCH))


def test_the_secret_never_appears_in_a_repr() -> None:
    assert _SECRET not in repr(_launching())


# -- reserve ------------------------------------------------------------------


def _record_durability(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    seen: list[bool] = []
    flush = HostIndex._flush

    def spy(self: HostIndex, *args: Any, durable: bool = False, **kwargs: Any) -> None:
        seen.append(durable)
        flush(self, *args, durable=durable, **kwargs)

    monkeypatch.setattr(HostIndex, "_flush", spy)
    return seen


def test_reserve_provisions_a_private_root_and_journals_durably(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = _index(tmp_path)
    durable = _record_durability(monkeypatch)
    assert index.reserve_launch(_launching()) == _launching()
    if os.name == "posix":
        assert stat.S_IMODE(index._path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(index._path.stat().st_mode) & 0o077 == 0
    assert durable == [False, True]  # The empty seed, then the journalled launch.
    assert _rows(index)["s1"]["launch_secret"] == _SECRET


def test_a_reservation_tightens_an_existing_root(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX permissions")
    index = _index(tmp_path)
    HostIndex.provision_root(index._path.parent)
    os.chmod(index._path.parent, 0o755)
    index.reserve_launch(_launching())
    assert stat.S_IMODE(index._path.parent.stat().st_mode) == 0o700


def test_a_v1_registration_is_not_made_durable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = _index(tmp_path)
    durable = _record_durability(monkeypatch)
    index.register(HostRecord(session_id="s1", port=5555, host_pid=10, child_pid=11))
    assert durable and not any(durable)


def test_a_reservation_is_hidden_from_the_cache_and_read_strictly(tmp_path: Path) -> None:
    index = _index(tmp_path)
    index.reserve_launch(_launching())
    assert index.get("s1") is None
    assert HostIndex(index._path).get("s1") is None
    assert index.v2_launches() == {"s1": _launching()}
    index.register(HostRecord(session_id="s2", port=5555, host_pid=10, child_pid=11))
    assert _rows(index)["s1"] == host_record_v2.record_wire(_launching())


def test_v2_launches_of_an_absent_root_is_empty(tmp_path: Path) -> None:
    assert _index(tmp_path).v2_launches() == {}
    assert not (tmp_path / "hosts").exists()


def test_a_retried_reservation_returns_the_journalled_launch(tmp_path: Path) -> None:
    index = _index(tmp_path)
    index.reserve_launch(_launching())
    assert index.reserve_launch(_launching(created_at=99.0)) == _launching()


def test_a_reservation_never_replaces_another_launch(tmp_path: Path) -> None:
    index = _index(tmp_path)
    index.reserve_launch(_launching())
    with pytest.raises(HostIndexFenceError) as caught:
        index.reserve_launch(_launching(launch_id=_OTHER))
    assert caught.value.reason == "reserved"
    index.register(HostRecord(session_id="s2", port=5555, host_pid=10, child_pid=11))
    with pytest.raises(HostIndexFenceError) as caught:
        index.reserve_launch(_launching("s2"))
    assert caught.value.reason == "reserved"
    assert index.get("s2") is not None


def test_a_reservation_refuses_a_retiring_launch(tmp_path: Path) -> None:
    index = _index(tmp_path)
    index.register(HostRecord(
        session_id="s1", port=5555, host_pid=10, child_pid=11,
        extra={"retiring": True},
    ))
    with pytest.raises(HostIndexFenceError) as caught:
        index.reserve_launch(_launching())
    assert caught.value.reason == "retiring"


def test_a_reservation_refuses_an_unreadable_row_or_index(tmp_path: Path) -> None:
    index = _index(tmp_path)
    index.register(HostRecord(session_id="s0", port=5555, host_pid=10, child_pid=11))
    raw = json.loads(index._path.read_text())
    raw["hosts"]["s1"] = {"session_id": "s1", "from_a_newer_writer": True}
    index._path.write_text(json.dumps(raw))
    with pytest.raises(HostIndexFenceError) as caught:
        index.reserve_launch(_launching())
    assert caught.value.reason == "read"
    index._path.write_text("{not json")
    with pytest.raises(HostIndexFenceError) as caught:
        index.reserve_launch(_launching("s2"))
    assert caught.value.reason == "read"
    assert index._path.read_text() == "{not json"


def test_only_a_launching_v2_record_is_reserved(tmp_path: Path) -> None:
    index = _index(tmp_path)
    for record in (
        HostRecord(session_id="s1", port=5555, host_pid=10, child_pid=11),
        _launching(**_LIVE),
        _launching(launch_secret="short"),
    ):
        with pytest.raises(ValueError):
            index.reserve_launch(record)
    assert not index._path.exists() or "s1" not in _rows(index)


# -- advance ------------------------------------------------------------------


def test_advance_moves_a_launch_to_live(tmp_path: Path) -> None:
    index = _index(tmp_path)
    index.reserve_launch(_launching())
    live = index.advance_launch("s1", _LAUNCH, **_LIVE)
    assert live == _launching(**_LIVE)
    assert HostIndex(index._path).v2_launches() == {"s1": live}


@pytest.mark.parametrize("changes", [
    {"launch_state": "launching"},
    {"p3_eligible": True},
    {"fence_token": "e" * 32},
    {"nonce": "x"},
    {"host_generation": ""},
])
def test_advance_never_moves_a_live_launch_backwards(
    tmp_path: Path, changes: dict[str, Any],
) -> None:
    index = _index(tmp_path)
    index.reserve_launch(_launching())
    live = index.advance_launch(
        "s1", _LAUNCH, **_LIVE, p3_eligible=False, fence_token="a" * 32,
    )
    with pytest.raises(ValueError):
        index.advance_launch("s1", _LAUNCH, **changes)
    assert index.v2_launches() == {"s1": live}


def test_advance_refuses_another_or_a_missing_launch(tmp_path: Path) -> None:
    index = _index(tmp_path)
    index.reserve_launch(_launching())
    with pytest.raises(HostIndexFenceError) as caught:
        index.advance_launch("s1", _OTHER, **_LIVE)
    assert caught.value.reason == "superseded"
    with pytest.raises(HostIndexFenceError) as caught:
        index.advance_launch("s2", _LAUNCH, **_LIVE)
    assert caught.value.reason == "superseded"
    with pytest.raises(ValueError):
        index.advance_launch("s1", 7, **_LIVE)  # type: ignore[arg-type]


def test_advance_never_creates_a_root(tmp_path: Path) -> None:
    with pytest.raises(HostIndexFenceError) as caught:
        _index(tmp_path).advance_launch("s1", _LAUNCH, **_LIVE)
    assert caught.value.reason == "read"
    assert not (tmp_path / "hosts").exists()


# -- v1 paths never change a v2 launch ----------------------------------------


def test_no_v1_path_overwrites_claims_or_retires_a_v2_launch(tmp_path: Path) -> None:
    index = _index(tmp_path)
    index.reserve_launch(_launching())
    v1 = HostRecord(session_id="s1", port=5555, host_pid=10, child_pid=11)
    with pytest.raises(HostIndexFenceError) as caught:
        index.register(v1)
    assert caught.value.reason == "read"
    with pytest.raises(ValueError):
        index.register(_launching())
    assert index.retire_matching("s1", lambda _rec: True) is False
    with pytest.raises(HostInventoryError):
        index.claim("s1", generation="gen", owner_pid=1, pid_alive=lambda _pid: False)
    with pytest.raises(HostIndexFenceError) as caught:
        index.fenced_launch("s1", None, retire=True)
    assert caught.value.reason == "read"
    with pytest.raises(ValueError):
        index.fenced_launch("s1", None, replacement=_launching())
    # An owned relaunch admits through this read, so it fails closed too.
    with pytest.raises(HostIndexFenceError) as caught:
        index.admit("s1")
    assert caught.value.reason == "read"
    assert index.remove("s1") is False
    assert index.v2_launches() == {"s1": _launching()}


def test_inventory_admits_a_v2_launch_only_for_a_storage_read(tmp_path: Path) -> None:
    index = _index(tmp_path)
    index.register(HostRecord(session_id="s0", port=5555, host_pid=10, child_pid=11))
    index.reserve_launch(_launching())
    assert read_inventory(index._path, storage_only=True).present
    with pytest.raises(HostInventoryError):
        read_inventory(index._path)


def test_exit_history_keeps_v1_settlements_and_never_binds_the_secret() -> None:
    import hashlib
    from dataclasses import asdict

    from agent_bridge.host_exit_history import stopped_event

    v1 = HostRecord(session_id="s1", port=5555, host_pid=10, child_pid=11, nonce="n")
    before_v2 = {k: v for k, v in asdict(v1).items() if k not in host_record_v2.V2_DEFAULTS}
    identity = json.dumps(["native", 1.5, before_v2], sort_keys=True, separators=(",", ":"))
    assert json.loads(stopped_event(v1, "native", 1.5))["settlement"] == (
        hashlib.sha256(identity.encode()).hexdigest()
    )
    live = _launching(**_LIVE)
    rotated = replace(live, launch_secret="7f" * 32)
    assert stopped_event(live, "native", 1.5) == stopped_event(rotated, "native", 1.5)
