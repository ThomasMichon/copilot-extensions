"""Use disposable peers and a synthetic manager; never address a real unit."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import NoReturn

import pytest

from zdd import diagnostics, native_passive, routing
from zdd.cutover_lock import CutoverLock
from zdd.native_passive import StartAdmission
from zdd.native_passive_runtime import RuntimeSupport, _signature
from zdd.native_passive_unit import NativePreparationError, NativeUnit, linux_uid
from zdd.private_protocol import Deadline, PeerIdentity
from zdd.private_unix import UnixListener

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux passive preparation")

_CHILD = """
import json, os, socket, sys, time
from pathlib import Path
from zdd import diagnostics, native_passive
from zdd.native_passive_unit import REFUSED_EXIT, NativePreparationError, NativeUnit
from zdd.private_protocol import PeerIdentity
from zdd.private_unix import UnixListener

root = Path(sys.argv[1])
unit = sys.argv[2]
retry = len(sys.argv) > 3
attempt = int(sys.argv[4]) if len(sys.argv) > 4 else int(retry)
if os.environ.get("FIXTURE_RELEASE_CRASH"):
    UnixListener.close = lambda self: os._exit(79)
selected = native_passive.SelectedService(root, root, unit, "1.2.3")
NativeUnit.peer = lambda self: PeerIdentity(
    self.main_pid, diagnostics.process_start_time(self.main_pid), str(os.getuid()),
)
def inspect(name, timeout):
    pair = ("agent_bridge", "start") if name.startswith("agent-bridge") else ("agent_dispatch", "serve")
    frontdoor = os.environ.get("FIXTURE_NATIVE_LAUNCHER")
    return NativeUnit(
        name, "active", "running", os.getpid(), "/" + name, str(attempt + 1) * 32,
        root / name, root, restarts=attempt,
        entrypoint=(frontdoor, pair[1]) if frontdoor else (sys.executable, "-I", "-B", "-m", *pair),
    )
if unit == "agent-bridge.service":
    listen = socket.socket.listen
    def delayed_listen(sock, backlog=0):
        if sock.family == socket.AF_UNIX:
            time.sleep(.4)
        listen(sock, backlog)
    socket.socket.listen = delayed_listen
try:
    result = native_passive.serve_requested_preparation(selected, read_unit=inspect)
except NativePreparationError as error:
    print(json.dumps(error.report()), flush=True)
    raise SystemExit(REFUSED_EXIT) from None
if retry:
    assert isinstance(result, native_passive.RetryReadback)
    if len(sys.argv) > 5 and sys.argv[5] == "interrupt":
        os._exit(79)
    print(json.dumps(result.report()), flush=True)
else:
    assert result is True
"""


@pytest.fixture
def short_root() -> Iterator[Path]:
    # AF_UNIX has a 108-byte pathname limit, including the runner's temp prefix.
    with tempfile.TemporaryDirectory(prefix="native-passive-test-", dir="/tmp") as name:
        root = Path(name)
        interpreter = root / "versions/1.2.3/bin/python"
        interpreter.parent.mkdir(parents=True)
        interpreter.symlink_to(sys.executable)
        yield root


def _incumbent(root: Path, port: int) -> routing.Endpoint:
    old = routing.Endpoint(
        "127.0.0.1", port, os.getpid(), "1.2.2", 3, diagnostics.process_start_time(os.getpid()),
    )
    routing.routing_table_path(root).write_text(json.dumps({"active": old.to_dict()}), encoding="utf-8")
    return old


def _interpreter(unit: NativeUnit) -> Path:
    return unit.working_directory / "versions/1.2.3/bin/python"


def _pinned(unit: NativeUnit) -> NativeUnit:
    command = ("agent_bridge", "start") if unit.name.startswith("agent-bridge") else ("agent_dispatch", "serve")
    return replace(unit, entrypoint=(str(_interpreter(unit)), "-I", "-B", "-m", *command))


def _admitted() -> StartAdmission:
    return StartAdmission.ALLOWED


@pytest.fixture
def supported_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        native_passive, "probe_runtime",
        lambda executable, *_args: RuntimeSupport(executable, _signature(executable)),
    )


@pytest.mark.parametrize("inhibit_on,interrupt_reap", [(2, False), (3, False), (3, True)])
def test_late_maintenance_refusal_leaves_no_startup_fence(
    short_root: Path, supported_runtime: None, monkeypatch: pytest.MonkeyPatch,
    inhibit_on: int, interrupt_reap: bool,
) -> None:
    root = short_root
    old = _incumbent(root, 9101)
    name = "agent-dispatch.service"
    selected = native_passive.SelectedService(root, root, name, "1.2.3")
    decisions = 0

    def admit() -> StartAdmission:
        nonlocal decisions
        decisions += 1
        if decisions == inhibit_on:
            return StartAdmission.MAINTENANCE_INHIBITED
        return StartAdmission.ALLOWED

    def inspect(unit: str, timeout: float) -> NativeUnit:
        return _pinned(NativeUnit(unit, "inactive", "dead", 0, "", "", root / unit, root))

    def forbidden(*args: object) -> NoReturn:
        pytest.fail("late maintenance inhibition must never start the unit")

    def interrupted(path: Path, _identity: os.stat_result, _entries: set[str]) -> None:
        (path / "request.json").unlink()
        raise OSError("fixture retirement cleanup interrupted")

    if interrupt_reap:
        monkeypatch.setattr(native_passive, "_reap_retired_stage", interrupted)
    before = routing.routing_table_path(root).read_bytes()
    with CutoverLock(root) as lease, pytest.raises(NativePreparationError, match="maintenance"):
        native_passive.prepare_native_unit(
            selected, old, 9102, lease=lease, verify_definition=_interpreter,
            start_selected=forbidden, admit_start=admit, timeout=5, read_unit=inspect,
        )
    assert decisions == inhibit_on and not selected.stage.exists()
    assert routing.routing_table_path(root).read_bytes() == before
    assert native_passive.serve_requested_preparation(selected, read_unit=forbidden) is False
    assert bool(list(root.glob(".native-passive-staging-*"))) is interrupt_reap


def test_process_loss_before_arming_never_withholds_ordinary_startup(short_root: Path) -> None:
    root = short_root
    _incumbent(root, 9101)
    before = routing.routing_table_path(root).read_bytes()
    code = """
import os, sys, time
from pathlib import Path
from zdd import diagnostics, native_passive as native, routing
from zdd.cutover_lock import CutoverLock
from zdd.native_passive_runtime import RuntimeSupport, _signature
from zdd.native_passive_unit import NativeUnit
from zdd.private_protocol import Deadline, PeerIdentity

root = Path(sys.argv[1])
unit = "agent-dispatch.service"
selected = native.SelectedService(root, root, unit, "1.2.3")
with CutoverLock(root) as lease:
    old = routing.Endpoint.from_dict(routing.read_table(root)["active"])
    owner = PeerIdentity(os.getpid(), diagnostics.process_start_time(os.getpid()), str(os.getuid()))
    executable = root / "versions/1.2.3/bin/python"
    runtime = RuntimeSupport(executable, _signature(executable))
    request = native._Request("3" * 32, owner, old, 9102, time.monotonic() + 10, runtime)
    initial = NativeUnit(unit, "inactive", "dead", 0, "", "", root / unit, root)
    native._arm_request(
        selected, request, initial, lease, lambda: os._exit(79),
        lambda *_args: initial, Deadline(10),
    )
"""
    result = subprocess.run([sys.executable, "-c", code, str(root)], timeout=5, check=False)
    assert result.returncode == 79
    selected = native_passive.SelectedService(root, root, "agent-dispatch.service", "1.2.3")
    assert native_passive.serve_requested_preparation(selected) is False
    (hidden,) = root.glob(".native-passive-staging-*")
    assert {path.name for path in hidden.iterdir()} == {"request.json"}
    assert routing.routing_table_path(root).read_bytes() == before


def test_inflight_start_cannot_claim_a_terminalized_stage(
    short_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = short_root
    old = _incumbent(root, 9101)
    name = "agent-dispatch.service"
    selected = native_passive.SelectedService(root, root, name, "1.2.3")
    birth = diagnostics.process_start_time(os.getpid())
    assert birth is not None
    owner = PeerIdentity(os.getpid(), birth, str(linux_uid()))
    original = _pinned(NativeUnit(
        name, "active", "running", 123, "/" + name, "1" * 32, root / name, root,
    ))
    executable = _interpreter(original)
    request = native_passive._Request(
        "3" * 32, owner, old, 9102, time.monotonic() + 10, RuntimeSupport(executable, _signature(executable)),
    )
    original_peer = PeerIdentity(123, "123456", str(linux_uid()))
    captured, resume = threading.Event(), threading.Event()
    monkeypatch.setattr(NativeUnit, "peer", lambda _self: owner)
    monkeypatch.setattr(sys, "executable", str(executable))
    monkeypatch.setenv("INVOCATION_ID", "2" * 32)

    def inspect(unit: str, timeout: float) -> NativeUnit:
        captured.set()
        assert resume.wait(3)
        return replace(original, main_pid=os.getpid(), invocation="2" * 32)

    before = routing.routing_table_path(root).read_bytes()
    with CutoverLock(root), ThreadPoolExecutor(max_workers=1) as executor:
        selected.stage.mkdir(mode=0o700)
        identity = selected.stage.stat()
        claim = native_passive._claim_data(request, original_peer, original)
        (selected.stage / "request.json").write_text(json.dumps(request.wire(selected)), encoding="utf-8")
        (selected.stage / "request.json").chmod(0o600)
        native_passive._write_new(selected.stage / "dispatch.json", {"id": request.id})
        native_passive._write_new(selected.stage / "claim.json", claim)
        native_passive._write_new(selected.stage / "readback-ready", {"id": request.id})
        native_passive._write_new(selected.stage / "outcome.json", {"state": "released", "claim": claim})
        pending = executor.submit(native_passive.serve_requested_preparation, selected, read_unit=inspect)
        try:
            assert captured.wait(3)
            native_passive._release_matched_request(
                selected, request, original_peer, original, identity, Deadline(3),
            )
            # A different owner could stage again before this reader resumes.
            selected.stage.mkdir(mode=0o700)
            newer = replace(request, id="4" * 32)
            native_passive._write_new(selected.stage / "request.json", newer.wire(selected))
        finally:
            resume.set()
        with pytest.raises(NativePreparationError, match="before its claim"):
            pending.result(timeout=3)
    assert {path.name for path in selected.stage.iterdir()} == {"request.json"}
    assert routing.routing_table_path(root).read_bytes() == before


@pytest.mark.parametrize("unit,settlement", [
    ("agent-bridge.service", "clean"), ("agent-dispatch.service", "clean"),
    ("agent-dispatch.service", "restart"), ("agent-dispatch.service", "stop-post"),
    ("agent-dispatch.service", "late-exit-proof"), ("agent-dispatch.service", "retired-cleanup-interrupted"),
    ("agent-dispatch.service", "release-crash"), ("agent-dispatch.service", "release-crash-replaced"),
    ("agent-dispatch.service", "rolling-selector"), ("agent-dispatch.service", "rolling-release-crash"),
])
def test_prepare_authenticates_the_actual_standby_and_preserves_old_route(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, unit: str, settlement: str,
    supported_runtime: None,
) -> None:
    root = short_root
    release_crash = settlement.startswith("release-crash") or settlement == "rolling-release-crash"
    launcher = None
    if settlement.startswith("rolling-"):
        from shlex import quote

        launcher = root / ".local/bin/agent-dispatch"
        launcher.parent.mkdir(parents=True)
        contract = json.dumps({
            "schema": "zdd.native-passive-launcher", "version": 1,
            "root": str(root), "service": "agent-dispatch", "verb": "serve",
        })
        launcher.write_text(
            f"#!/bin/sh\n# zdd-native-passive-launcher:v1 {root / '.native-passive'}\nprintf '%s\\n' {quote(contract)}\n",
            encoding="ascii",
        )
        launcher.chmod(0o700)
        monkeypatch.setenv("HOME", str(root))
        monkeypatch.setenv("FIXTURE_NATIVE_LAUNCHER", str(launcher))
    if settlement == "retired-cleanup-interrupted":
        def interrupted(path: Path, _identity: os.stat_result, _entries: set[str]) -> None:
            (path / "request.json").unlink()
            raise OSError("fixture retirement cleanup interrupted")

        monkeypatch.setattr(native_passive, "_reap_retired_stage", interrupted)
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
        stop_post_seen = False

        def exact_peer(self: NativeUnit) -> PeerIdentity:
            birth = diagnostics.process_start_time(self.main_pid)
            assert birth is not None
            return PeerIdentity(self.main_pid, birth, str(linux_uid()))

        monkeypatch.setattr(NativeUnit, "peer", exact_peer)

        def observe(name: str, timeout: float) -> NativeUnit:
            nonlocal stop_post_seen
            assert name == unit and timeout > 0
            if child is None:
                return NativeUnit(unit, "inactive", "dead", 0, "", "", root / unit, root)
            if child.poll() is not None:
                if settlement == "stop-post" and not stop_post_seen:
                    stop_post_seen = True
                    assert (selected.stage / "request.json").is_file()
                    return NativeUnit(
                        unit, "deactivating", "stop-post", 0, "/" + unit, "1" * 32,
                        root / unit, root, result="success",
                        exec_main_pid=child.pid, exec_code=1,
                    )
                queued_restart = settlement == "restart" or release_crash
                if settlement == "late-exit-proof":
                    raise NativePreparationError("fixture manager temporarily unavailable")
                return NativeUnit(
                    unit, "activating" if queued_restart else "inactive",
                    "auto-restart" if queued_restart else "dead", 0, "", "", root / unit, root,
                    job=7 if queued_restart else 0, result="signal" if queued_restart else "success",
                    exec_main_pid=child.pid, exec_code=2 if queued_restart else 1,
                    exec_status=15 if queued_restart else 0,
                )
            return NativeUnit(
                unit, "active", "running", child.pid, "/" + unit, "1" * 32, root / unit, root,
            )

        def inspect(name: str, timeout: float) -> NativeUnit:
            state = observe(name, timeout)
            return _pinned(state) if launcher is None else replace(state, entrypoint=(str(launcher), "serve"))

        def verify_definition(definition: NativeUnit) -> Path:
            if launcher is not None and (root / "current-version").exists():
                pytest.fail("an armed launcher must not re-resolve the ordinary selector")
            return _interpreter(definition)

        def start(change: NativeUnit, timeout: float) -> None:
            nonlocal child
            assert child is None and change == inspect(unit, timeout)
            env = {**os.environ, "INVOCATION_ID": "1" * 32}
            if release_crash:
                env["FIXTURE_RELEASE_CRASH"] = "1"
            child = subprocess.Popen(
                [str(_interpreter(change)), "-c", _CHILD, str(root), unit],
                env=env,
            )
            if launcher is not None:
                writeback = json.loads((selected.stage / "request.json").read_text(encoding="utf-8"))
                assert writeback["launcher"]["executable"] == str(launcher)
                (root / "current-version").write_text("1.2.2\n", encoding="ascii")
            if unit == "agent-bridge.service":
                deadline = time.monotonic() + min(timeout, 2)
                while not (selected.stage / "readback.sock").exists():
                    assert time.monotonic() < deadline and child.poll() is None
                    time.sleep(.005)
                assert not (selected.stage / "readback-ready").exists()

        try:
            if settlement in ("restart", "late-exit-proof") or release_crash:
                message = "temporarily unavailable" if settlement == "late-exit-proof" else "pending restart"
                with CutoverLock(root) as lease, pytest.raises(NativePreparationError, match=message):
                    native_passive.prepare_native_unit(
                        selected, old, port, lease=lease, verify_definition=_interpreter,
                        start_selected=start, admit_start=_admitted, timeout=5, read_unit=inspect,
                    )
                assert (selected.stage / "request.json").is_file()
                assert (selected.stage / "claim.json").is_file()
                assert routing.routing_table_path(root).read_bytes() == before
                assert child is not None and child.wait(timeout=1) == (79 if release_crash else 0)
                if settlement == "restart" or release_crash:
                    (root / "current-version").write_text("1.2.2\n", encoding="ascii")
                    restarted = inspect(unit, 1)
                    entrypoint = restarted.entrypoint
                    assert entrypoint and entrypoint[0] == str(launcher or _interpreter(restarted))
                    older = root / "versions/1.2.2/bin/python"
                    older.parent.mkdir(parents=True)
                    older.symlink_to(sys.executable)
                    refused = subprocess.run(
                        [str(older), "-c", _CHILD, str(root), unit, "retry"],
                        env={**os.environ, "INVOCATION_ID": "3" * 32},
                        capture_output=True, timeout=5, check=False,
                    )
                    assert refused.returncode == 78 and not (selected.stage / "retry.json").exists()
                    retry = subprocess.run(
                        [str(_interpreter(restarted)), "-c", _CHILD, str(root), unit, "retry"],
                        env={**os.environ, "INVOCATION_ID": "2" * 32},
                        capture_output=True, timeout=5, check=True,
                    )
                    report = json.loads(retry.stdout)
                    assert report["state"] == "native-retry-reconciled"
                    assert report["prior_outcome"] == "released" and report["ready"] is False
                    assert report["incumbent"] == "exact-route-and-process-retained"
                    assert (selected.stage / "claim.json").is_file()
                    assert routing.routing_table_path(root).read_bytes() == before
                    if release_crash:
                        stale = selected.stage / "readback.sock"
                        assert stale.is_socket()
                        foreign = selected.stage / "unrelated-fixture"
                        foreign.touch()
                        retained = json.loads((selected.stage / "retry.json").read_text(encoding="utf-8"))
                        terminal = _pinned(NativeUnit(
                            unit, "inactive", "dead", 0, "", "", root / unit, root, restarts=1,
                            result="success", exec_main_pid=retained["retry"]["pid"], exec_code=1,
                        ))
                        if launcher is not None:
                            terminal = replace(terminal, entrypoint=(str(launcher), "serve"))
                        if settlement == "release-crash-replaced":
                            foreign.unlink()
                            stale.unlink()
                            with closing(UnixListener(stale)):
                                with CutoverLock(root) as lease, pytest.raises(NativePreparationError, match="socket"):
                                    native_passive.reconcile_retained_preparation(
                                        selected, report["id"], lease=lease, verify_definition=_interpreter,
                                        read_unit=lambda _name, _timeout: terminal,
                                    )
                                assert stale.is_socket() and selected.stage.exists()
                            return
                        with CutoverLock(root) as lease, pytest.raises(NativePreparationError, match="settlement"):
                            native_passive.reconcile_retained_preparation(
                                selected, report["id"], lease=lease, verify_definition=_interpreter,
                                read_unit=lambda _name, _timeout: terminal,
                            )
                        assert stale.is_socket() and foreign.is_file()
                        foreign.unlink()
                        with CutoverLock(root) as lease:
                            native_passive.reconcile_retained_preparation(
                                selected, report["id"], lease=lease, verify_definition=_interpreter,
                                read_unit=lambda _name, _timeout: terminal,
                            )
                        assert not selected.stage.exists()
                else:
                    prior_pid = child.pid
                    held = json.loads((selected.stage / "request.json").read_text(encoding="utf-8"))
                    after = NativeUnit(
                        unit, "inactive", "dead", 0, "", "", root / unit, root,
                        result="success", exec_main_pid=prior_pid, exec_code=1,
                    )
                    other = root / "versions/1.2.4/bin/python"
                    other.parent.mkdir(parents=True)
                    other.symlink_to(sys.executable)
                    pinned = _pinned(after)
                    assert pinned.entrypoint is not None
                    reloaded = replace(pinned, entrypoint=(str(other), *pinned.entrypoint[1:]))
                    original_request = (selected.stage / "request.json").read_bytes()
                    with CutoverLock(root) as lease, pytest.raises(NativePreparationError, match="interpreter changed"):
                        native_passive.reconcile_retained_preparation(
                            selected, held["id"], lease=lease, verify_definition=lambda _unit: other,
                            read_unit=lambda _name, _timeout: reloaded,
                        )
                    assert (selected.stage / "request.json").read_bytes() == original_request
                    with CutoverLock(root) as lease:
                        native_passive.reconcile_retained_preparation(
                            selected, held["id"], lease=lease, verify_definition=_interpreter,
                            read_unit=lambda _name, _timeout: _pinned(after),
                        )
                    assert not selected.stage.exists()
                    assert routing.routing_table_path(root).read_bytes() == before
                return
            with CutoverLock(root) as lease:
                result = native_passive.prepare_native_unit(
                    selected, old, port, lease=lease, verify_definition=verify_definition,
                    start_selected=start, admit_start=_admitted,
                    timeout=60 if unit == "agent-dispatch.service" else 5,
                    read_unit=inspect,
                )
            assert child is not None and child.wait(timeout=1) == 0
            assert result.candidate.pid == child.pid and result.port == port and result.inode > 0
            assert result.predecessor == old and result.unit == unit
            assert result.selection == selected
            assert routing.routing_table_path(root).read_bytes() == before
            assert not selected.stage.exists()
            assert stop_post_seen == (settlement == "stop-post")
            assert native_passive.serve_requested_preparation(selected, read_unit=inspect) is False
            assert bool(list(root.glob(".native-passive-retired-*"))) == (
                settlement == "retired-cleanup-interrupted"
            )
        finally:
            if child is not None and child.poll() is None:
                child.terminate()
                child.wait(timeout=5)


def test_uncertain_start_neither_replays_nor_removes_the_preparation_fence(
    short_root: Path, supported_runtime: None,
) -> None:
    root = short_root
    old = _incumbent(root, 9101)
    before = routing.routing_table_path(root).read_bytes()
    unit = "agent-dispatch.service"
    selected = native_passive.SelectedService(root, root, unit, "1.2.3")
    starts: list[str] = []

    def inspect(name: str, timeout: float) -> NativeUnit:
        return _pinned(NativeUnit(name, "inactive", "dead", 0, "", "", root / unit, root))

    def start(unit: NativeUnit, timeout: float) -> None:
        starts.append(unit.name)
        raise TimeoutError("synthetic manager start observation expired")

    for _ in range(2):
        with CutoverLock(root) as lease, pytest.raises(NativePreparationError):
            native_passive.prepare_native_unit(
                selected, old, 9102, lease=lease, verify_definition=_interpreter,
                start_selected=start, admit_start=_admitted, timeout=5, read_unit=inspect,
            )
    assert starts == [unit]
    assert (selected.stage / "request.json").is_file()
    assert routing.routing_table_path(root).read_bytes() == before


@pytest.mark.parametrize("command", ["global-launcher", "missing", "ambiguous"])
def test_unpinned_native_start_refuses_before_leaving_a_rollback_fence(
    short_root: Path, supported_runtime: None, command: str,
) -> None:
    root = short_root
    old = _incumbent(root, 9101)
    before = routing.routing_table_path(root).read_bytes()
    name = "agent-bridge.service"
    selected = native_passive.SelectedService(root, root, name, "1.2.3")
    current = root / "current-version"
    current.write_text("1.2.3\n", encoding="ascii")
    starts: list[str] = []

    def inspect(unit: str, timeout: float) -> NativeUnit:
        state = NativeUnit(unit, "inactive", "dead", 0, "", "", root / unit, root)
        if command == "global-launcher":
            return replace(state, entrypoint=(str(root / "bin/agent-bridge"), "start"))
        if command == "ambiguous":
            pinned = _pinned(state).entrypoint
            assert pinned is not None
            return replace(state, entrypoint=(*pinned, "--other-entry"))
        return state

    def start(unit: NativeUnit, timeout: float) -> None:
        starts.append(unit.name)
        current.write_text("1.2.2\n", encoding="ascii")
        raise TimeoutError("start uncertain; a retry would select the old generation")

    with CutoverLock(root) as lease, pytest.raises(NativePreparationError, match="generation-pinned") as refusal:
        native_passive.prepare_native_unit(
            selected, old, 9102, lease=lease, verify_definition=_interpreter,
            start_selected=start, admit_start=_admitted, timeout=5, read_unit=inspect,
        )
    assert refusal.value.report()["reason"] == "native-startup-not-generation-pinned"
    assert starts == [] and not selected.stage.exists()
    assert current.read_text(encoding="ascii") == "1.2.3\n"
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


def test_sibling_thread_cannot_use_cutover_lease_to_prepare(short_root: Path) -> None:
    root = short_root
    old = _incumbent(root, 9101)
    selected = native_passive.SelectedService(root, root, "agent-dispatch.service", "1.2.3")

    def forbidden(*args: object) -> NoReturn:
        raise AssertionError("foreign lease must refuse before reading or starting the unit")

    with CutoverLock(root) as lease, ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(
            native_passive.prepare_native_unit, selected, old, 9102, lease=lease,
            verify_definition=_interpreter, start_selected=forbidden, admit_start=_admitted, timeout=5,
            read_unit=forbidden,
        )
        with pytest.raises(NativePreparationError, match="another execution"):
            result.result(timeout=3)
    assert not selected.stage.exists()


def test_scoped_maintenance_prevents_request_and_unit_start(short_root: Path) -> None:
    root = short_root
    old = _incumbent(root, 9101)
    before = routing.routing_table_path(root).read_bytes()
    unit = "agent-bridge.service"
    selected = native_passive.SelectedService(root, root, unit, "1.2.3")

    def forbidden(*args: object) -> NoReturn:
        pytest.fail("native manager must not be contacted inside an explicit maintenance inhibition")

    with CutoverLock(root) as lease, pytest.raises(NativePreparationError, match="maintenance") as refusal:
        native_passive.prepare_native_unit(
            selected, old, 9102, lease=lease, verify_definition=_interpreter,
            start_selected=forbidden, admit_start=lambda: StartAdmission.MAINTENANCE_INHIBITED,
            timeout=5, read_unit=forbidden,
        )
    assert refusal.value.report()["state"] == "maintenance-inhibited"
    assert not selected.stage.exists()
    assert routing.routing_table_path(root).read_bytes() == before


def test_native_manager_retry_diagnoses_a_refused_bind_without_replaying_it(
    short_root: Path, supported_runtime: None,
) -> None:
    root = short_root
    old = _incumbent(root, 9101)
    before = routing.routing_table_path(root).read_bytes()
    name = "agent-dispatch.service"
    selected = native_passive.SelectedService(root, root, name, "1.2.3")
    attempts: list[subprocess.CompletedProcess[bytes]] = []

    def inspect(unit: str, timeout: float) -> NativeUnit:
        return _pinned(NativeUnit(unit, "inactive", "dead", 0, "", "", root / unit, root))

    def start(unit: NativeUnit, timeout: float) -> None:
        attempts.append(subprocess.run(
            [str(_interpreter(unit)), "-c", _CHILD, str(root), unit.name],
            env={**os.environ, "INVOCATION_ID": "1" * 32},
            capture_output=True, timeout=timeout, check=False,
        ))

    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        with CutoverLock(root) as lease, pytest.raises(NativePreparationError):
            native_passive.prepare_native_unit(
                selected, old, occupied.getsockname()[1], lease=lease, verify_definition=_interpreter,
                start_selected=start, admit_start=_admitted, timeout=2, read_unit=inspect,
            )
        assert len(attempts) == 1 and attempts[0].returncode == 78
        claim = (selected.stage / "claim.json").read_bytes()
        assert not (selected.stage / "readback.sock").exists()
        executable = root / "versions/1.2.3/bin/python"
        interrupted = subprocess.run(
            [str(executable), "-c", _CHILD, str(root), name, "retry", "1", "interrupt"],
            env={**os.environ, "INVOCATION_ID": "2" * 32},
            capture_output=True, timeout=3, check=False,
        )
        assert interrupted.returncode == 79
        previous = json.loads((selected.stage / "retry.json").read_text(encoding="utf-8"))
        pending = root / f".native-passive-retry-{previous['previous']['id']}"
        pending.write_text('{"interrupted', encoding="utf-8")
        pending.chmod(0o600)
        retry = subprocess.run(
            [str(executable), "-c", _CHILD, str(root), name, "retry", "2"],
            env={**os.environ, "INVOCATION_ID": "3" * 32},
            capture_output=True, timeout=3, check=True,
        )
        report = json.loads(retry.stdout)
        assert report["state"] == "native-retry-reconciled"
        assert report["prior_outcome"] == "refused-before-listener"
        assert report["next_action"] == "reconcile-retained-preparation"
        assert report["ready"] is False
        assert (selected.stage / "claim.json").read_bytes() == claim
        assert not (selected.stage / "readback.sock").exists()
        assert routing.routing_table_path(root).read_bytes() == before
        retained = json.loads((selected.stage / "retry.json").read_text(encoding="utf-8"))
        assert retained["previous"] == previous["previous"] and retained["outcome"] == previous["outcome"]
        assert retained["retry"]["invocation"] == "3" * 32 and retained["retry"]["pid"] != previous["retry"]["pid"]
        assert not pending.exists()
        settled = NativeUnit(
            name, "inactive", "dead", 0, "", "", root / name, root, restarts=2,
            result="success", exec_main_pid=retained["retry"]["pid"], exec_code=1,
        )
        with CutoverLock(root) as lease:
            native_passive.reconcile_retained_preparation(
                selected, report["id"], lease=lease, verify_definition=_interpreter,
                read_unit=lambda _name, _timeout: _pinned(settled),
            )
        assert not selected.stage.exists()
        assert routing.routing_table_path(root).read_bytes() == before


def test_long_socket_path_refuses_before_native_start_or_staging(short_root: Path) -> None:
    root = short_root / ("long-installation-" * 5)
    root.mkdir()
    old = _incumbent(root, 9101)
    selected = native_passive.SelectedService(root, root, "agent-dispatch.service", "1.2.3")

    def forbidden(*args: object) -> NoReturn:
        pytest.fail("unusable local readback must refuse before calling the native owner")

    with CutoverLock(root) as lease, pytest.raises(NativePreparationError, match="path is too long"):
        native_passive.prepare_native_unit(
            selected, old, 9102, lease=lease, verify_definition=_interpreter,
            start_selected=forbidden, admit_start=_admitted, timeout=5, read_unit=forbidden,
        )
    assert not selected.stage.exists()


def test_mixed_version_runtime_refuses_without_request_or_native_start(short_root: Path) -> None:
    root = short_root
    old = _incumbent(root, 9101)
    selected = native_passive.SelectedService(root, root, "agent-dispatch.service", "unsupported")

    def inspect(name: str, timeout: float) -> NativeUnit:
        return _pinned(NativeUnit(name, "inactive", "dead", 0, "", "", root / name, root))

    def start(unit: NativeUnit, timeout: float) -> None:
        pytest.fail("unqualified selected executable must not start")

    before = routing.routing_table_path(root).read_bytes()
    with CutoverLock(root) as lease, pytest.raises(NativePreparationError, match="preparation support"):
        native_passive.prepare_native_unit(
            selected, old, 9102, lease=lease, verify_definition=_interpreter,
            start_selected=start, admit_start=_admitted, timeout=5, read_unit=inspect,
        )
    assert not selected.stage.exists()
    assert routing.routing_table_path(root).read_bytes() == before


@pytest.mark.parametrize("changed", ["unit-job", "predecessor"])
def test_changes_during_second_runtime_probe_never_start_the_unit(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, changed: str,
) -> None:
    root = short_root
    old = _incumbent(root, 9101)
    name = "agent-dispatch.service"
    selected = native_passive.SelectedService(root, root, name, "1.2.3")
    initial = _pinned(NativeUnit(name, "inactive", "dead", 0, "", "", root / name, root))
    observed = initial
    probes = 0

    def inspect(name: str, timeout: float) -> NativeUnit:
        return observed

    def probe(executable: Path, *args: object) -> RuntimeSupport:
        nonlocal probes, observed
        probes += 1
        if probes == 2:
            if changed == "unit-job":
                observed = replace(initial, job=7)
            else:
                updated = {**old.to_dict(), "generation": old.generation + 1}
                routing.routing_table_path(root).write_text(json.dumps({"active": updated}), encoding="utf-8")
        return RuntimeSupport(executable, _signature(executable))

    def start(unit: NativeUnit, timeout: float) -> None:
        pytest.fail("native manager must not start after the observed state has changed")

    monkeypatch.setattr(native_passive, "probe_runtime", probe)
    with CutoverLock(root) as lease, pytest.raises(NativePreparationError, match="changed"):
        native_passive.prepare_native_unit(
            selected, old, 9102, lease=lease, verify_definition=_interpreter,
            start_selected=start, admit_start=_admitted, timeout=5, read_unit=inspect,
        )
    assert probes == 2


def test_unchanged_stop_post_uses_capped_poll_backoff(
    short_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = short_root
    name = "agent-dispatch.service"
    selected = native_passive.SelectedService(root, root, name, "1.2.3")
    started = NativeUnit(name, "active", "running", 123, "/" + name, "1" * 32, root / name, root)
    intermediate = replace(
        started, active_state="deactivating", sub_state="stop-post", main_pid=0,
        exec_main_pid=started.main_pid, exec_code=1, result="success",
    )
    settled = replace(intermediate, active_state="inactive", sub_state="dead", invocation="")
    snapshots = iter([intermediate] * 5 + [settled])
    observed: list[NativeUnit] = []
    waits: list[float] = []

    def inspect(unit: str, timeout: float) -> NativeUnit:
        assert unit == name and timeout > 0
        snapshot = next(snapshots)
        observed.append(snapshot)
        return snapshot

    monkeypatch.setattr(time, "sleep", waits.append)
    executable = _interpreter(started)
    native_passive._wait_for_clean_exit(
        selected, started, RuntimeSupport(executable, _signature(executable)), _interpreter,
        inspect, Deadline(10),
    )
    assert len(observed) == 6 and observed[-1] == settled
    assert waits == [0.25, 0.5, 1.0, 2.0, 2.0]
