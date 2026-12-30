"""Use disposable peers and a synthetic manager; never address a real unit."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from zdd import diagnostics, native_passive, routing
from zdd.cutover_lock import CutoverLock
from zdd.native_passive_unit import NativePreparationError, NativeUnit, linux_uid
from zdd.private_protocol import PeerIdentity

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux passive preparation")

_CHILD = """
import os, sys
from pathlib import Path
from zdd import diagnostics, native_passive
from zdd.native_passive_unit import NativeUnit
from zdd.private_protocol import PeerIdentity

root = Path(sys.argv[1])
unit = sys.argv[2]
selected = native_passive.SelectedService(root, root, unit, "1.2.3")
NativeUnit.peer = lambda self: PeerIdentity(
    self.main_pid, diagnostics.process_start_time(self.main_pid), str(os.getuid()),
)
def inspect(name, timeout):
    return NativeUnit(
        name, "active", "running", os.getpid(), "/" + name, "1" * 32,
        root / name, root,
    )
assert native_passive.serve_requested_preparation(selected, read_unit=inspect)
"""


@pytest.fixture
def short_root() -> Iterator[Path]:
    # AF_UNIX has a 108-byte pathname limit, including the runner's temp prefix.
    with tempfile.TemporaryDirectory(prefix="native-passive-test-", dir="/tmp") as name:
        yield Path(name)


def _incumbent(root: Path, port: int) -> routing.Endpoint:
    old = routing.Endpoint(
        "127.0.0.1", port, os.getpid(), "1.2.2", 3, diagnostics.process_start_time(os.getpid()),
    )
    routing.routing_table_path(root).write_text(json.dumps({"active": old.to_dict()}), encoding="utf-8")
    return old


@pytest.mark.parametrize("unit", ["agent-bridge.service", "agent-dispatch.service"])
def test_prepare_authenticates_the_actual_standby_and_preserves_old_route(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, unit: str,
) -> None:
    root = short_root
    with socket.socket() as test_socket, socket.socket() as incumbent:
        incumbent.bind(("127.0.0.1", 0))
        incumbent.listen()
        old = _incumbent(root, incumbent.getsockname()[1])
        before = routing.routing_table_path(root).read_bytes()
        test_socket.bind(("127.0.0.1", 0))
        port = test_socket.getsockname()[1]
        test_socket.close()
        selected = native_passive.SelectedService(root, root, unit, "1.2.3")
        child: subprocess.Popen[bytes] | None = None

        def exact_peer(self: NativeUnit) -> PeerIdentity:
            birth = diagnostics.process_start_time(self.main_pid)
            assert birth is not None
            return PeerIdentity(self.main_pid, birth, str(linux_uid()))

        monkeypatch.setattr(NativeUnit, "peer", exact_peer)

        def inspect(name: str, timeout: float) -> NativeUnit:
            assert name == unit and timeout > 0
            if child is None:
                return NativeUnit(unit, "inactive", "dead", 0, "", "", root / unit, root)
            return NativeUnit(unit, "active", "running", child.pid, "/" + unit, "1" * 32, root / unit, root)

        def start(name: str, timeout: float) -> None:
            nonlocal child
            assert child is None and name == unit and timeout > 0
            child = subprocess.Popen(
                [sys.executable, "-c", _CHILD, str(root), unit],
                env={**os.environ, "INVOCATION_ID": "1" * 32},
            )

        try:
            with CutoverLock(root) as lease:
                result = native_passive.prepare_native_unit(
                    selected, old, port, lease=lease, verify_definition=selected.verify_unit,
                    start_selected=start, timeout=5, read_unit=inspect,
                )
            assert child is not None and child.wait(timeout=1) == 0
            assert result.candidate.pid == child.pid and result.port == port and result.inode > 0
            assert result.predecessor == old and result.unit == unit
            assert routing.routing_table_path(root).read_bytes() == before
            assert not selected.stage.exists()
        finally:
            if child is not None and child.poll() is None:
                child.terminate()
                child.wait(timeout=5)


def test_uncertain_start_neither_replays_nor_removes_the_preparation_fence(short_root: Path) -> None:
    root = short_root
    old = _incumbent(root, 9101)
    before = routing.routing_table_path(root).read_bytes()
    unit = "agent-dispatch.service"
    selected = native_passive.SelectedService(root, root, unit, "1.2.3")
    starts: list[str] = []

    def inspect(name: str, timeout: float) -> NativeUnit:
        return NativeUnit(name, "inactive", "dead", 0, "", "", root / unit, root)

    def start(name: str, timeout: float) -> None:
        starts.append(name)
        raise TimeoutError("synthetic manager start observation expired")

    for _ in range(2):
        with CutoverLock(root) as lease, pytest.raises(NativePreparationError):
            native_passive.prepare_native_unit(
                selected, old, 9102, lease=lease, verify_definition=selected.verify_unit,
                start_selected=start, timeout=5, read_unit=inspect,
            )
    assert starts == [unit]
    assert (selected.stage / "request.json").is_file()
    assert routing.routing_table_path(root).read_bytes() == before


@pytest.mark.parametrize("match", [True, False])
def test_native_unit_matches_the_original_pid_and_full_cgroup(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, match: bool,
) -> None:
    pid = os.getpid()
    unit = "agent-bridge.service"
    group = f"/user.slice/user-fixture.slice/user@fixture.service/app.slice/{unit}"
    observed = group if match else "/different.slice/" + unit
    cgroup = Path("/proc") / str(pid) / "cgroup"
    original = Path.read_text

    def read_text(path: Path, *args: str, **kwargs: str) -> str:
        if path == cgroup:
            return f"0::{observed}\n"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    sample = NativeUnit(
        unit, "active", "running", pid, group, "7" * 32, short_root / unit, short_root,
    )
    if match:
        assert sample.peer().pid == pid
    else:
        with pytest.raises(NativePreparationError, match="outside"):
            sample.peer()
