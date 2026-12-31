"""Source-only far frontend placement under the real v2 launch registrar."""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, cast

import pytest

pytestmark = [
    pytest.mark.portfolio_tier("T2"),
    pytest.mark.effect("filesystem"),
    pytest.mark.effect("process"),
    pytest.mark.effect("network"),
    pytest.mark.contract("agent_remote_driver.session_host.far_frontend"),
]

if sys.platform != "linux":
    pytest.skip("native far frontend custody is Linux-only", allow_module_level=True)

from agent_remote_driver.session_host import host_registration as reg
from agent_remote_driver.session_host import launch_v2, launch_v2_host
from agent_remote_driver.session_host.far_frontend import FrontendPlacement, place_frontend
from agent_remote_driver.session_host.osutil import child_preexec
from test_session_host_launch_v2 import (
    _LAUNCH, _OTHER, _SID, _env, _inspect_and_terminate, _kill_host, _launch_args, _secret,
    _session, _session_members, _stat_fields, _wait_gone, _workspace,
)

_FRONTEND = """
import ctypes, os, signal, sys, time
from contextlib import closing
from pathlib import Path
from zdd.diagnostics import process_start_time
from zdd.private_protocol import Deadline, PeerIdentity, PrivateIPCError, read_frame, write_frame
from zdd.private_unix import connect
from agent_remote_driver.session_host.far_frontend import frontend_placement_request
mode, trigger, address, sid, launch = sys.argv[1:]
parent = os.getppid()
if mode == "foreign-peer":
    helper = os.fork()
    if helper:
        os.waitpid(helper, 0)
        signal.pause()
deadline = Deadline(3)
expected = PeerIdentity(parent, process_start_time(parent), str(os.geteuid()))
with closing(connect(Path(address), expected, deadline)) as channel:
    if mode == "missing-final-binding":
        assert ctypes.CDLL("libc.so.6").prctl(1, 0, 0, 0, 0) == 0
        try:
            frontend_placement_request(expected, sid, launch)
        except PrivateIPCError:
            wire = {"contract": "copilot-driver.far-native-frontend", "version": 1, "session_id": sid, "launch_id": launch}
        else:
            raise AssertionError("post-exec binding check accepted a cleared signal")
    else:
        wire = frontend_placement_request(expected, sid, launch)
    if mode == "foreign-launch":
        wire["launch_id"] = "0" * 32
    elif mode == "claim-continuity":
        wire["callback"] = "unknown"
    write_frame(channel, wire, deadline)
    if read_frame(channel, deadline) != {"placed": True}:
        raise SystemExit(2)
if mode == "before-shutdown":
    while not Path(trigger).is_file():
        time.sleep(.01)
    raise SystemExit(17)
signal.pause()
"""

_LAUNCH_WITH_FRONTEND = """
import asyncio, functools, json, sys
from pathlib import Path
from agent_remote_driver.session_host import host_registration, host_shutdown, launch_v2, launch_v2_host
from agent_remote_driver.session_host.far_frontend import FrontendPlacement
launch_v2_host.run_child = functools.partial(
    launch_v2_host.run_child, frontend=FrontendPlacement((
        sys.executable, "-c", sys.argv[1], sys.argv[2], str(Path.home() / "frontend-exit"),
    )),
)
if sys.argv[2] in ("before-shutdown", "during-shutdown"):
    native_spawn, native_reap = asyncio.create_subprocess_exec, host_shutdown.reap_child
    native_release, native_list = host_registration.remove_launch_files, host_shutdown.list_children
    observed = {"process": None, "raw_reap": False, "waited": False}
    audit = Path.home() / "frontend-audit"
    async def spawn(*args, **kwargs):
        process = await native_spawn(*args, **kwargs)
        if sys.argv[1] in args:
            observed["process"] = process
            native_wait = process.wait
            async def wait():
                status = await native_wait()
                await asyncio.sleep(.075)
                observed["waited"] = True
                return status
            process.wait = wait
        return process
    def reap(pid):
        if observed["process"] is not None and observed["process"].pid == pid:
            observed["raw_reap"] = True
        native_reap(pid)
    def list_children():
        audit.with_suffix(".scanned").touch()
        return native_list()
    def release(*args, **kwargs):
        audit.write_text(json.dumps({
            "returncode": observed["process"].returncode, "raw_reap": observed["raw_reap"],
            "waited": observed["waited"],
        }))
        return native_release(*args, **kwargs)
    asyncio.create_subprocess_exec = spawn
    host_shutdown.reap_child = reap
    host_shutdown.list_children = list_children
    host_shutdown.has_exited_child = lambda: True
    host_shutdown.ORPHAN_REAP_INTERVAL_S = .02
    host_registration.remove_launch_files = release
try:
    print(json.dumps(launch_v2.launch(sys.argv[3:])), flush=True)
except launch_v2.reg.RegistrationError as error:
    print(json.dumps({"error": error.code}), flush=True)
    raise SystemExit(2) from None
"""


def _owned_ready(response: object, launch: str) -> dict[str, Any] | None:
    if (
        type(response) is dict and response.get("launch_id") == launch
        and type(response.get("host_pid")) is int and response["host_pid"] > 1
        and response.get("host_sid") == response["host_pid"] and response["host_pid"] != os.getpid()
        and type(response.get("host_start_ticks")) is int
    ):
        return response
    return None


@pytest.mark.parametrize(("prctl_result", "reparented"), [(0, False), (-1, False), (0, True)])
def test_strict_preexec_requires_kernel_arm_and_original_parent(
    monkeypatch: pytest.MonkeyPatch, prctl_result: int, reparented: bool,
) -> None:
    parent = os.getpid()
    calls: list[tuple[int, ...]] = []

    class Kernel:
        def prctl(self, *args: int) -> int:
            calls.append(args)
            return prctl_result

    def exit_before_exec(status: int) -> None:
        raise SystemExit(status)

    with monkeypatch.context() as patch:
        patch.setattr(ctypes, "CDLL", lambda *_args, **_kwargs: Kernel())
        before_exec = child_preexec(required_parent=parent)
        assert before_exec is not None
        # A non-init adopter must not be mistaken for the original parent.
        patch.setattr(os, "getppid", lambda: parent + 1 if reparented else parent)
        patch.setattr(os, "_exit", exit_before_exec)
        if prctl_result or reparented:
            with pytest.raises(SystemExit) as stopped:
                before_exec()
            assert stopped.value.code == 1
        else:
            before_exec()
        assert calls == [(1, int(signal.SIGKILL), 0, 0, 0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [
    "exact", "foreign-launch", "foreign-peer", "claim-continuity", "before-shutdown", "during-shutdown",
    "long-home", "stale-socket", "registrar-death", "missing-final-binding",
])
async def test_new_native_frontend_is_owned_before_v2_host_publication(
    mode: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with tempfile.TemporaryDirectory(prefix="fh-", dir="/tmp") as name:
        home = Path(name)
        if mode == "long-home":
            home /= "h" * 100
            home.mkdir(mode=0o700)
        monkeypatch.setenv("HOME", str(home))
        instance = cast(dict[str, Any], reg.prepare_launch(_SID)["instance"])
        session = _session(home)
        stale = session / "frontend.sock"
        stale_inode = None
        if mode == "stale-socket":
            with socket.socket(socket.AF_UNIX) as abandoned:
                abandoned.bind(str(stale))
            stale_inode = stale.lstat().st_ino
        key, stdin = _secret()
        launched = None
        try:
            done = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-c", _LAUNCH_WITH_FRONTEND, _FRONTEND, mode,
                 *_launch_args(instance, _workspace(home))[1:]],
                env=_env(home), input=stdin, capture_output=True, timeout=15, start_new_session=True,
            )
            response = json.loads(done.stdout)
            launched = _owned_ready(response, _LAUNCH)
            if stale_inode is None:
                assert not stale.exists()
            else:
                assert stale.lstat().st_ino == stale_inode
            if mode in ("foreign-launch", "foreign-peer", "claim-continuity", "missing-final-binding"):
                reason = "frontend-peer-refused" if mode == "foreign-peer" else "frontend-request-refused"
                assert done.returncode == 2 and response == {"error": reason}
                assert not (session / f"{_LAUNCH}.json").exists()
                claim = reg.parse_claim((session / f"{_LAUNCH}.claim").read_bytes())
                assert claim is not None and _wait_gone(int(str(claim["host_pid"])))
                return
            assert done.returncode == 0
            assert launched is not None
            if mode == "registrar-death":
                pid = launched["host_pid"]
                descriptor = os.pidfd_open(pid)
                try:
                    fields = _stat_fields(pid)
                    assert fields and fields[19] == str(launched["host_start_ticks"]) and fields[3] == str(pid)
                    children = set(_session_members(pid)) - {pid}
                    assert len(children) == 2
                    signal.pidfd_send_signal(descriptor, signal.SIGKILL)
                    assert _wait_gone(pid, 2)
                    assert all(_wait_gone(child_pid, 2) for child_pid in children)
                    assert (session / f"{_LAUNCH}.claim").exists()
                finally:
                    os.close(descriptor)
                return
            proxy: list[int] = []

            def check_frontend(ready: dict[str, Any], _: str, snapshot: dict[str, Any]) -> None:
                proxies = set(_session_members(ready["host_sid"])) - {ready["host_pid"], snapshot["child_pid"]}
                assert len(proxies) == 1
                proxy.extend(proxies)
                assert key.encode() not in Path(f"/proc/{proxy[0]}/environ").read_bytes()
                assert snapshot["max_seq"] == snapshot["frontend_ack"] == 0
                if mode in ("before-shutdown", "during-shutdown"):
                    limit = time.monotonic() + 2
                    while not (home / "frontend-audit.scanned").exists() and time.monotonic() < limit:
                        time.sleep(.01)
                    assert (home / "frontend-audit.scanned").exists()
                if mode == "before-shutdown":
                    (home / "frontend-exit").touch()
                    assert _wait_gone(proxy[0])

            _, outcome = await _inspect_and_terminate(launched, key, before_stop=check_frontend)
            assert outcome == ("complete", 0)
            assert _wait_gone(launched["host_pid"]) and _wait_gone(proxy[0])
            assert not (session / f"{_LAUNCH}.json").exists()
            if mode in ("before-shutdown", "during-shutdown"):
                assert json.loads((home / "frontend-audit").read_text()) == {
                    "returncode": 17 if mode == "before-shutdown" else -signal.SIGKILL,
                    "raw_reap": False,
                    "waited": True,
                }
        finally:
            _kill_host(launched)


@pytest.mark.asyncio
async def test_long_valid_session_component_does_not_limit_native_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    sid = "s" * 128
    instance = cast(dict[str, Any], reg.prepare_launch(sid)["instance"])
    request = launch_v2.parse_request(_launch_args(instance, _workspace(tmp_path), **{"--session": sid})[1:])
    spawned: list[asyncio.subprocess.Process] = []
    endpoints: list[Path] = []

    async def spawn(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        endpoints.append(Path(args[-3]))
        process = await asyncio.create_subprocess_exec(*args, **kwargs)
        spawned.append(process)
        return process

    with reg.session_dir(sid, create=False) as dirfd:
        assert dirfd is not None
        held = launch_v2_host._acquire(dirfd, _LAUNCH, request.recorded, subreaper=lambda: True)
        try:
            placed = await place_frontend(
                dirfd, request, held,
                FrontendPlacement((sys.executable, "-c", _FRONTEND, "exact", str(home / "frontend-exit"))),
                spawn,
            )
            placed.close()
            assert len(endpoints) == 1 and not endpoints[0].parent.exists()
        finally:
            os.close(held.lock)
            for process in spawned:
                if process.returncode is None:
                    process.kill()
                await asyncio.wait_for(process.wait(), 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["missing", "foreign", "stale"])
async def test_native_placement_refuses_unowned_launch_before_spawn(
    owner: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    instance = cast(dict[str, Any], reg.prepare_launch(_SID)["instance"])
    request = launch_v2.parse_request(_launch_args(instance, _workspace(tmp_path))[1:])

    async def no_spawn(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        pytest.fail("unowned placement reached process creation")

    with reg.session_dir(_SID, create=False) as dirfd:
        assert dirfd is not None
        held = launch_v2_host._acquire(dirfd, _LAUNCH, request.recorded, subreaper=lambda: True)
        original_lock = held.lock
        try:
            if owner == "missing":
                reg.remove_launch_files(dirfd, _LAUNCH)
            elif owner == "foreign":
                held = held._replace(host_pid=os.getppid())
            else:
                held = held._replace(host_start_ticks=held.host_start_ticks + 1)
            with pytest.raises(reg.RegistrationError, match="frontend-owner-refused"):
                await place_frontend(
                    dirfd, request, held, FrontendPlacement((sys.executable, "-c", _FRONTEND)), no_spawn,
                )
            assert not (_session(home) / "frontend.sock").exists()
        finally:
            os.close(original_lock)


def test_native_frontend_opt_in_cannot_enroll_an_incumbent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    instance = cast(dict[str, Any], reg.prepare_launch(_SID)["instance"])
    _, stdin = _secret()
    with reg.session_dir(_SID, create=False) as dirfd:
        assert dirfd is not None
        held = launch_v2_host._acquire(dirfd, _LAUNCH, instance, subreaper=lambda: True)
        launched = None
        try:
            session = _session(home)
            original_claim = (session / f"{_LAUNCH}.claim").read_bytes()
            done = subprocess.run(
                [sys.executable, "-c", _LAUNCH_WITH_FRONTEND, _FRONTEND, "exact",
                 *_launch_args(instance, _workspace(tmp_path), _OTHER)[1:]],
                env=_env(home), input=stdin, capture_output=True, timeout=15, start_new_session=True,
            )
            response = json.loads(done.stdout)
            launched = _owned_ready(response, _OTHER)
            assert done.returncode == 2 and response == {"error": "busy"}
            assert (session / f"{_LAUNCH}.claim").read_bytes() == original_claim
            assert not (session / f"{_OTHER}.claim").exists()
            assert not (session / "frontend.sock").exists()
        finally:
            _kill_host(launched)
            os.close(held.lock)
