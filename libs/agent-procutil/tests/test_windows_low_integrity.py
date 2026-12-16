"""Tests for opt-in Windows low-integrity spawn with atomic kill-on-close Job."""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

import agent_procutil as pu
from agent_procutil import _windows_low_integrity as wli
from agent_procutil import _windows_low_integrity_io as wli_io

_CTYPES: Any = ctypes


def _set_medium_no_write_up_label(path: Path) -> None:
    """Apply an explicit Medium Mandatory Label (NoWriteUp, OI+CI) to ``path``."""
    advapi = _CTYPES.WinDLL("advapi32", use_last_error=True)
    kernel = _CTYPES.WinDLL("kernel32", use_last_error=True)
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.ULONG),
    ]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi.GetSecurityDescriptorSacl.argtypes = [
        wintypes.LPVOID, ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.BOOL),
    ]
    advapi.GetSecurityDescriptorSacl.restype = wintypes.BOOL
    advapi.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
        wintypes.LPVOID, wintypes.LPVOID, wintypes.LPVOID, wintypes.LPVOID,
    ]
    advapi.SetNamedSecurityInfoW.restype = wintypes.DWORD
    kernel.LocalFree.argtypes = [wintypes.LPVOID]
    kernel.LocalFree.restype = wintypes.LPVOID

    sd = wintypes.LPVOID()
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        "S:(ML;OICI;NW;;;ME)", 1, ctypes.byref(sd), None,
    ):
        raise _CTYPES.WinError(_CTYPES.get_last_error())
    try:
        present = wintypes.BOOL()
        sacl = wintypes.LPVOID()
        defaulted = wintypes.BOOL()
        if not advapi.GetSecurityDescriptorSacl(
            sd, ctypes.byref(present), ctypes.byref(sacl), ctypes.byref(defaulted),
        ) or not present.value:
            raise OSError("failed to extract mandatory label SACL")
        # SE_FILE_OBJECT = 1, LABEL_SECURITY_INFORMATION = 0x10
        status = advapi.SetNamedSecurityInfoW(
            str(path), 1, 0x10, None, None, None, sacl,
        )
        if status != 0:
            raise _CTYPES.WinError(status)
    finally:
        kernel.LocalFree(sd)


def test_low_integrity_fails_closed_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    spawn = AsyncMock()
    monkeypatch.setattr(pu, "_is_windows", lambda: False)
    monkeypatch.setattr(pu, "asyncio", SimpleNamespace(create_subprocess_exec=spawn))
    with pytest.raises(NotImplementedError, match="only supported on Windows"):
        asyncio.run(pu.spawn_in_kill_on_close_job("echo", "hi", low_integrity=True))
    spawn.assert_not_awaited()


def test_low_integrity_rejects_non_boolean() -> None:
    with pytest.raises(ValueError, match="boolean"):
        asyncio.run(pu.spawn_in_kill_on_close_job("echo", low_integrity="yes"))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "identity",
    [
        wli.TokenIdentity("S-1-5-18", 1, (0, 1), False),
        wli.TokenIdentity("S-1-5-21-1-2-3-1001", 0, (0, 1), False),
        wli.TokenIdentity("S-1-5-21-1-2-3-1001", 1, (0, 1), True),
    ],
)
def test_require_interactive_non_elevated_rejects_disallowed_tokens(
    monkeypatch: pytest.MonkeyPatch, identity: wli.TokenIdentity,
) -> None:
    closed: list[int] = []

    class FakeKernel:
        def GetCurrentProcess(self) -> int:
            return 11

        def CloseHandle(self, handle: Any) -> int:
            closed.append(int(handle.value if hasattr(handle, "value") else handle))
            return 1

        def LocalFree(self, ptr: Any) -> None:
            return None

    class FakeAdvapi:
        def OpenProcessToken(self, proc: Any, access: Any, out: Any) -> int:
            out._obj.value = 77
            return 1

    monkeypatch.setattr(wli, "_win32", lambda: (FakeKernel(), FakeAdvapi()))
    monkeypatch.setattr(wli, "read_token_identity", lambda _token: identity)
    with pytest.raises(PermissionError, match="non-elevated interactive"):
        wli.create_low_integrity_token(require_interactive_non_elevated=True)
    assert closed == [77]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows low-integrity integration")
def test_windows_low_integrity_child_enforces_token_no_write_up_and_job_custody(
    tmp_path: Path,
) -> None:
    protected_dir = tmp_path / "medium_no_write_up"
    protected_dir.mkdir()
    _set_medium_no_write_up_label(protected_dir)
    source_root = str(Path(pu.__file__).resolve().parent.parent)
    parent_identity, _parent_rid = wli.current_process_token_info()

    # 1. Verify normal child CAN write to the Medium NoWriteUp directory.
    normal_file = protected_dir / "normal.txt"
    write_snippet = (
        "from pathlib import Path; import sys; "
        "Path(sys.argv[1]).write_text('ok', encoding='utf-8')"
    )
    normal_proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", write_snippet, str(normal_file)],
        capture_output=True, text=True, timeout=15, check=True,
        **pu.no_window_kwargs(),
    )
    assert normal_proc.returncode == 0
    assert normal_file.read_text(encoding="utf-8") == "ok"

    # 2. Verify low_integrity=True child has Low RID (0x1000), preserved identity,
    #    working async stdio, CANNOT write into the Medium NoWriteUp directory,
    #    and CAN still read normal.txt.
    probe_script = (
        "import json, sys; from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from agent_procutil._windows_low_integrity import current_process_token_info\n"
        "ident, rid = current_process_token_info()\n"
        "stdin_text = sys.stdin.read()\n"
        "read_back = Path(sys.argv[2]).read_text(encoding='utf-8')\n"
        "write_denied = False\n"
        "try:\n"
        "    Path(sys.argv[3]).write_text('blocked', encoding='utf-8')\n"
        "except PermissionError:\n"
        "    write_denied = True\n"
        "print(json.dumps({\n"
        "    'user_sid': ident.user_sid,\n"
        "    'session_id': ident.session_id,\n"
        "    'authentication_id': list(ident.authentication_id),\n"
        "    'elevated': ident.elevated,\n"
        "    'integrity_rid': rid,\n"
        "    'stdin': stdin_text,\n"
        "    'read_back': read_back,\n"
        "    'write_denied': write_denied,\n"
        "}))\n"
    )
    blocked_file = protected_dir / "low_blocked.txt"

    async def run_probe() -> dict[str, object]:
        proc, job = await pu.spawn_in_kill_on_close_job(
            sys.executable, "-c", probe_script,
            source_root, str(normal_file), str(blocked_file),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            low_integrity=True,
            **pu.no_window_kwargs(),
        )
        assert job is not None
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(b"hello-low-integrity"), timeout=20,
            )
            assert proc.returncode == 0, err.decode(errors="replace")
            return cast(dict[str, object], json.loads(out.decode("utf-8")))
        finally:
            job.close()

    report = asyncio.run(run_probe())
    assert report == {
        "user_sid": parent_identity.user_sid,
        "session_id": parent_identity.session_id,
        "authentication_id": list(parent_identity.authentication_id),
        "elevated": parent_identity.elevated,
        "integrity_rid": wli.LOW_INTEGRITY_RID,
        "stdin": "hello-low-integrity",
        "read_back": "ok",
        "write_denied": True,
    }
    assert not blocked_file.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows low-integrity Job teardown")
def test_windows_low_integrity_job_terminates_child_and_descendant() -> None:
    tree_script = (
        "import json, os, subprocess, sys, time\n"
        "grand = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(json.dumps({'child': os.getpid(), 'grandchild': grand.pid}), flush=True)\n"
        "time.sleep(60)\n"
    )

    def _pid_alive(pid: int) -> bool:
        kernel = _CTYPES.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x00100000, False, pid)
        if not handle:
            return False
        try:
            return bool(kernel.WaitForSingleObject(handle, 0) == 0x102)
        finally:
            kernel.CloseHandle(handle)

    async def exercise() -> tuple[int, int]:
        proc, job = await pu.spawn_in_kill_on_close_job(
            sys.executable, "-c", tree_script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            low_integrity=True,
            **pu.no_window_kwargs(),
        )
        assert job is not None
        assert proc.stdout is not None
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=15)
            pids = json.loads(line.decode("utf-8"))
            assert _pid_alive(pids["child"]) and _pid_alive(pids["grandchild"])
            job.terminate_and_wait(5.0)
            await asyncio.wait_for(proc.wait(), timeout=5)
            return int(pids["child"]), int(pids["grandchild"])
        finally:
            job.close()

    child_pid, grand_pid = asyncio.run(exercise())
    assert not _pid_alive(child_pid)
    assert not _pid_alive(grand_pid)
    assert os.getpid() != child_pid


@pytest.mark.skipif(sys.platform != "win32", reason="Windows low-integrity flag validation")
def test_windows_low_integrity_rejects_breakaway_flag() -> None:
    with pytest.raises(ValueError, match="CREATE_BREAKAWAY_FROM_JOB"):
        asyncio.run(pu.spawn_in_kill_on_close_job(
            sys.executable, "-c", "pass",
            low_integrity=True,
            creationflags=0x01000000,
        ))


@pytest.mark.parametrize("bad_limit", [0, -1, -64, False])
def test_low_integrity_validates_limit_before_spawning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad_limit: Any,
) -> None:
    spawned: list[object] = []
    marker = tmp_path / "must-not-exist"
    monkeypatch.setattr(pu, "_is_windows", lambda: True)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        wli, "_spawn_low_integrity_sync", lambda *a, **kw: spawned.append((a, kw)),
    )
    with pytest.raises(ValueError, match="positive integer"):
        asyncio.run(pu.spawn_in_kill_on_close_job(
            sys.executable, "-c",
            "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
            str(marker),
            stdout=asyncio.subprocess.PIPE,
            limit=bad_limit,
            low_integrity=True,
        ))
    assert not spawned
    assert not marker.exists()


def test_pipe_reader_pauses_when_consumer_stalls_and_resumes_cleanly() -> None:
    limit = 4096
    payload = (b"0123456789abcdef" * 256) * 64  # 256 KiB >> 2 * limit

    async def exercise() -> bytes:
        loop = asyncio.get_running_loop()
        read_fd, write_fd = os.pipe()
        reader, transport = wli_io._start_pipe_reader(read_fd, loop, limit=limit)

        def _producer() -> None:
            try:
                view = memoryview(payload)
                offset = 0
                while offset < len(view):
                    written = os.write(write_fd, view[offset : offset + 4096])
                    offset += written
            finally:
                os.close(write_fd)

        import threading

        writer_thread = threading.Thread(target=_producer, daemon=True)
        writer_thread.start()
        try:
            # Wait until flow control pauses the reader before consuming anything.
            for _ in range(200):
                if not transport.is_reading():
                    break
                await asyncio.sleep(0.01)
            assert not transport.is_reading()
            # Give the producer a moment to verify paused reader stays bounded.
            await asyncio.sleep(0.05)
            assert not transport.is_reading()
            # Drain all bytes and confirm resumption delivers the exact payload.
            received = bytearray()
            while True:
                chunk = await asyncio.wait_for(reader.read(limit), timeout=10)
                if not chunk:
                    break
                received.extend(chunk)
            return bytes(received)
        finally:
            transport.close()
            writer_thread.join(timeout=5)

    assert asyncio.run(exercise()) == payload


@pytest.mark.skipif(sys.platform != "win32", reason="Windows low-integrity stream inheritance")
def test_windows_low_integrity_none_inherits_redirected_streams_while_devnull_discards() -> None:
    source_root = str(Path(pu.__file__).resolve().parent.parent)
    parent_script = (
        "import asyncio, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import agent_procutil as pu\n"
        "mode = sys.argv[2]\n"
        "child_code = (\n"
        "    'import sys; data = sys.stdin.read(); '\n"
        "    'sys.stdout.write(\"OUT:\" + data); sys.stdout.flush(); '\n"
        "    'sys.stderr.write(\"ERR:\" + data); sys.stderr.flush()'\n"
        ")\n"
        "async def main():\n"
        "    if mode == 'inherit':\n"
        "        proc, job = await pu.spawn_in_kill_on_close_job(\n"
        "            sys.executable, '-c', child_code,\n"
        "            low_integrity=True, **pu.no_window_kwargs(),\n"
        "        )\n"
        "    else:\n"
        "        proc, job = await pu.spawn_in_kill_on_close_job(\n"
        "            sys.executable, '-c', child_code,\n"
        "            stdin=asyncio.subprocess.DEVNULL,\n"
        "            stdout=asyncio.subprocess.DEVNULL,\n"
        "            stderr=asyncio.subprocess.DEVNULL,\n"
        "            low_integrity=True, **pu.no_window_kwargs(),\n"
        "        )\n"
        "    try:\n"
        "        return await asyncio.wait_for(proc.wait(), timeout=15)\n"
        "    finally:\n"
        "        if job is not None:\n"
        "            job.close()\n"
        "raise SystemExit(asyncio.run(main()))\n"
    )
    inherited = subprocess.run(  # noqa: S603
        [sys.executable, "-c", parent_script, source_root, "inherit"],
        input="inherited-payload",
        capture_output=True, text=True, timeout=20, check=True,
        **pu.no_window_kwargs(),
    )
    assert inherited.stdout == "OUT:inherited-payload"
    assert inherited.stderr == "ERR:inherited-payload"

    discarded = subprocess.run(  # noqa: S603
        [sys.executable, "-c", parent_script, source_root, "devnull"],
        input="discarded-payload",
        capture_output=True, text=True, timeout=20, check=True,
        **pu.no_window_kwargs(),
    )
    assert discarded.stdout == ""
    assert discarded.stderr == ""


@pytest.mark.skipif(sys.platform != "win32", reason="Windows low-integrity stdin shutdown")
def test_windows_low_integrity_early_exit_stops_idle_stdin_worker_and_closes_fd() -> None:
    async def exercise() -> None:
        proc, job = await pu.spawn_in_kill_on_close_job(
            sys.executable, "-c", "pass",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            low_integrity=True,
            **pu.no_window_kwargs(),
        )
        assert job is not None
        assert proc.stdin is not None
        writer = cast(wli_io._AsyncPipeWriter, proc.stdin)
        try:
            code = await asyncio.wait_for(proc.wait(), timeout=15)
            assert code == 0
            writer._thread.join(timeout=3.0)
            assert not writer._thread.is_alive()
            assert writer._fd is None
            assert writer.is_closing()
            writer.write(b"after-exit")
            with pytest.raises(BrokenPipeError):
                await asyncio.wait_for(writer.drain(), timeout=2.0)
            await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
        finally:
            job.close()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("after_identity", "after_rid"),
    [
        (wli.TokenIdentity("S-1-5-21-9-9-9-999", 1, (0, 10), False), wli.LOW_INTEGRITY_RID),
        (wli.TokenIdentity("S-1-5-21-1-2-3-1001", 2, (0, 10), False), wli.LOW_INTEGRITY_RID),
        (wli.TokenIdentity("S-1-5-21-1-2-3-1001", 1, (0, 99), False), wli.LOW_INTEGRITY_RID),
        (wli.TokenIdentity("S-1-5-21-1-2-3-1001", 1, (0, 10), True), wli.LOW_INTEGRITY_RID),
        (wli.TokenIdentity("S-1-5-21-1-2-3-1001", 1, (0, 10), False), 0x2000),
    ],
)
def test_create_low_integrity_token_fault_injection_closes_all_resources(
    monkeypatch: pytest.MonkeyPatch,
    after_identity: wli.TokenIdentity,
    after_rid: int,
) -> None:
    before = wli.TokenIdentity("S-1-5-21-1-2-3-1001", 1, (0, 10), False)
    closed: list[int] = []
    freed: list[int] = []
    sid_bytes = ctypes.create_string_buffer(
        b"\x01\x01\x00\x00\x00\x00\x00\x10\x00\x10\x00\x00", 12,
    )
    sid_addr = ctypes.addressof(sid_bytes)

    class FakeKernel:
        def GetCurrentProcess(self) -> int:
            return 11

        def CloseHandle(self, handle: Any) -> int:
            closed.append(int(handle.value if hasattr(handle, "value") else handle))
            return 1

        def LocalFree(self, ptr: Any) -> None:
            freed.append(int(ptr.value if hasattr(ptr, "value") else ptr))

    class FakeAdvapi:
        def OpenProcessToken(self, _proc: Any, _access: Any, out: Any) -> int:
            out._obj.value = 101
            return 1

        def CreateRestrictedToken(
            self, _tok: Any, _flags: Any, _dc: Any, _ds: Any, _dp: Any, _dp2: Any,
            _rc: Any, _rs: Any, out: Any,
        ) -> int:
            out._obj.value = 202
            return 1

        def ConvertStringSidToSidW(self, _text: Any, out: Any) -> int:
            out._obj.value = sid_addr
            return 1

        def GetLengthSid(self, _sid: Any) -> int:
            return 12

        def SetTokenInformation(self, _tok: Any, _cls: Any, _buf: Any, _size: Any) -> int:
            return 1

    identities = iter([before, after_identity])
    monkeypatch.setattr(wli, "_win32", lambda: (FakeKernel(), FakeAdvapi()))
    monkeypatch.setattr(wli, "read_token_identity", lambda _tok: next(identities))
    monkeypatch.setattr(wli, "read_token_integrity_rid", lambda _tok: after_rid)

    with pytest.raises(PermissionError, match="failed identity or low-integrity"):
        wli.create_low_integrity_token()

    assert freed == [sid_addr]
    assert set(closed) == {101, 202}


@pytest.mark.parametrize(
    ("in_job_value", "child_identity", "child_rid"),
    [
        (0, wli.TokenIdentity("S-1-5-21-1-2-3-1001", 1, (0, 10), False), wli.LOW_INTEGRITY_RID),
        (1, wli.TokenIdentity("S-1-5-21-9-9-9-999", 1, (0, 10), False), wli.LOW_INTEGRITY_RID),
        (1, wli.TokenIdentity("S-1-5-21-1-2-3-1001", 2, (0, 10), False), wli.LOW_INTEGRITY_RID),
        (1, wli.TokenIdentity("S-1-5-21-1-2-3-1001", 1, (0, 99), False), wli.LOW_INTEGRITY_RID),
        (1, wli.TokenIdentity("S-1-5-21-1-2-3-1001", 1, (0, 10), True), wli.LOW_INTEGRITY_RID),
        (1, wli.TokenIdentity("S-1-5-21-1-2-3-1001", 1, (0, 10), False), 0x2000),
    ],
)
def test_spawn_low_integrity_fault_injection_never_resumes_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
    in_job_value: int,
    child_identity: wli.TokenIdentity,
    child_rid: int,
) -> None:
    parent_identity = wli.TokenIdentity("S-1-5-21-1-2-3-1001", 1, (0, 10), False)
    events: list[tuple[str, int]] = []
    closed_handles: list[int] = []
    resumed: list[int] = []

    class FakeKernel:
        def CreateJobObjectW(self, _sa: Any, _name: Any) -> int:
            return 301

        def SetInformationJobObject(self, _job: Any, _cls: Any, _info: Any, _size: Any) -> int:
            return 1

        def InitializeProcThreadAttributeList(
            self, buf: Any, _count: Any, _flags: Any, size_ptr: Any,
        ) -> int:
            if buf is None:
                size_ptr._obj.value = 64
                return 0
            return 1

        def UpdateProcThreadAttribute(self, *_args: Any) -> int:
            return 1

        def DeleteProcThreadAttributeList(self, _buf: Any) -> None:
            events.append(("delete-attr", 1))

        def IsProcessInJob(self, _proc: Any, _job: Any, out: Any) -> int:
            out._obj.value = in_job_value
            return 1

        def ResumeThread(self, handle: Any) -> int:
            resumed.append(int(handle))
            return 1

        def TerminateProcess(self, handle: Any, _code: Any) -> int:
            events.append(("terminate", int(handle)))
            return 1

        def WaitForSingleObject(self, handle: Any, _ms: Any) -> int:
            events.append(("wait", int(handle)))
            return 0

        def CloseHandle(self, handle: Any) -> int:
            closed_handles.append(int(handle.value if hasattr(handle, "value") else handle))
            return 1

    class FakeAdvapi:
        def CreateProcessAsUserW(self, *_args: Any) -> int:
            info = _args[-1]._obj
            info.hProcess = 401
            info.hThread = 402
            info.dwProcessId = 403
            return 1

        def OpenProcessToken(self, _proc: Any, _access: Any, out: Any) -> int:
            out._obj.value = 501
            return 1

    fake_kernel = FakeKernel()
    monkeypatch.setattr(wli, "_win32", lambda: (fake_kernel, FakeAdvapi()))
    monkeypatch.setattr(pu, "_kernel32", lambda: fake_kernel)
    monkeypatch.setattr(
        wli, "create_low_integrity_token", lambda **_kw: (wintypes.HANDLE(201), parent_identity),
    )
    monkeypatch.setattr(wli, "read_token_identity", lambda _tok: child_identity)
    monkeypatch.setattr(wli, "read_token_integrity_rid", lambda _tok: child_rid)
    monkeypatch.setattr(
        wli, "_CTYPES", SimpleNamespace(get_last_error=lambda: 0, WinError=OSError),
    )
    monkeypatch.setattr(wli, "_OS", SimpleNamespace(set_handle_inheritable=lambda *_a: None))
    monkeypatch.setitem(
        sys.modules, "msvcrt", SimpleNamespace(get_osfhandle=lambda fd: fd + 1000),
    )

    with pytest.raises(PermissionError):
        wli._spawn_low_integrity_sync(
            ["fixture.exe"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

    assert not resumed
    assert ("terminate", 401) in events
    assert ("wait", 401) in events
    expected_closed = {201, 301, 401, 402}
    if in_job_value:
        expected_closed.add(501)
    assert expected_closed.issubset(set(closed_handles))


def test_spawn_async_runs_off_event_loop_and_cleans_up_on_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import time

    started = threading.Event()
    release = threading.Event()
    cleanup_entered = threading.Event()
    cleanup_release = threading.Event()
    cleaned: list[tuple[int, tuple[int | None, int | None, int | None], pu.JobHandle]] = []
    fake_job = pu.JobHandle(None, name="fixture-job")

    def slow_spawn(
        *_args: Any, **_kwargs: Any,
    ) -> tuple[int, int, tuple[None, None, None], pu.JobHandle]:
        started.set()
        release.wait(timeout=2.0)
        return (901, 902, (None, None, None), fake_job)

    def blocking_cleanup(
        handle: int, fds: tuple[int | None, int | None, int | None], job: pu.JobHandle,
    ) -> None:
        cleanup_entered.set()
        cleanup_release.wait(timeout=2.0)
        cleaned.append((handle, fds, job))

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(wli, "_spawn_low_integrity_sync", slow_spawn)
    monkeypatch.setattr(wli, "_cleanup_spawned_handles", blocking_cleanup)

    async def exercise() -> int:
        ticks = 0
        task = asyncio.create_task(wli.spawn_async("fixture.exe"))
        while not started.is_set():
            await asyncio.sleep(0.005)
        # Verify the event loop remains responsive while native spawn is blocked.
        deadline = time.monotonic() + 0.08
        while time.monotonic() < deadline:
            ticks += 1
            await asyncio.sleep(0.005)
        task.cancel()
        await asyncio.sleep(0.02)
        # Cancellation must stay pending until native launch AND cleanup finish.
        assert not task.done()
        release.set()
        assert await asyncio.to_thread(cleanup_entered.wait, 2.0)
        await asyncio.sleep(0.02)
        assert not task.done()
        cleanup_release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        return ticks

    ticks = asyncio.run(exercise())
    assert ticks >= 5
    assert cleaned == [(901, (None, None, None), fake_job)]


def test_pipe_reader_close_interrupts_blocked_read_while_peer_remains_open() -> None:
    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        read_fd, write_fd = os.pipe()
        reader, transport = wli_io._start_pipe_reader(read_fd, loop, limit=4096)
        try:
            pending_read = asyncio.create_task(reader.read(16))
            # Let the reader thread enter its blocking native read while peer is idle.
            await asyncio.sleep(0.05)
            assert not pending_read.done()
            transport.close()
            assert await asyncio.wait_for(pending_read, timeout=2.0) == b""
            assert transport._thread is not None
            transport._thread.join(timeout=2.0)
            assert not transport._thread.is_alive()
            with pytest.raises(OSError):
                os.fstat(read_fd)
        finally:
            try:
                os.close(write_fd)
            except OSError:
                pass

    asyncio.run(exercise())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ReadFile/CancelIoEx barrier race")
def test_windows_pipe_reader_close_before_read_submission_still_cancels_and_delivers_eof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    entered = threading.Event()
    release = threading.Event()

    def pause_before_read() -> None:
        entered.set()
        release.wait(timeout=3.0)

    monkeypatch.setattr(wli_io, "_on_before_win32_read", pause_before_read)

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        read_fd, write_fd = os.pipe()
        reader, transport = wli_io._start_pipe_reader(read_fd, loop, limit=4096)
        try:
            pending_read = asyncio.create_task(reader.read(16))
            assert await asyncio.to_thread(entered.wait, 2.0)
            # Close AFTER _in_read=True and BEFORE ReadFile is submitted.
            transport.close()
            release.set()
            assert await asyncio.wait_for(pending_read, timeout=2.0) == b""
            assert transport._thread is not None
            transport._thread.join(timeout=2.0)
            assert not transport._thread.is_alive()
            with pytest.raises(OSError):
                os.fstat(read_fd)
        finally:
            release.set()
            try:
                os.close(write_fd)
            except OSError:
                pass

    asyncio.run(exercise())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows full-pipe communicate timeout")
def test_windows_communicate_timeout_on_full_stdin_pipe_does_not_hang() -> None:
    import time

    async def exercise() -> None:
        proc, job = await pu.spawn_in_kill_on_close_job(
            sys.executable, "-c", "import time; time.sleep(30)",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            low_integrity=True,
            **pu.no_window_kwargs(),
        )
        assert job is not None
        assert proc.stdin is not None
        writer = cast(wli_io._AsyncPipeWriter, proc.stdin)
        try:
            started = time.monotonic()
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(
                    proc.communicate(b"x" * (512 * 1024)), timeout=0.25,
                )
            assert time.monotonic() - started < 2.0
            job.terminate_and_wait(5.0)
            await asyncio.wait_for(proc.wait(), timeout=5.0)
            writer._thread.join(timeout=3.0)
            assert not writer._thread.is_alive()
        finally:
            job.close()

    asyncio.run(exercise())


def test_spawn_async_asyncio_run_shutdown_cleans_up_in_flight_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    started = threading.Event()
    release = threading.Event()
    cleaned_done = threading.Event()
    cleaned: list[tuple[int, tuple[int | None, int | None, int | None], pu.JobHandle]] = []
    fake_job = pu.JobHandle(None, name="shutdown-job")

    def slow_spawn(
        *_args: Any, **_kwargs: Any,
    ) -> tuple[int, int, tuple[None, None, None], pu.JobHandle]:
        started.set()
        release.wait(timeout=3.0)
        return (701, 702, (None, None, None), fake_job)

    def record_cleanup(
        handle: int, fds: tuple[int | None, int | None, int | None], job: pu.JobHandle,
    ) -> None:
        cleaned.append((handle, fds, job))
        cleaned_done.set()

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(wli, "_spawn_low_integrity_sync", slow_spawn)
    monkeypatch.setattr(wli, "_cleanup_spawned_handles", record_cleanup)

    async def main() -> None:
        in_flight = asyncio.create_task(wli.spawn_async("fixture.exe"))
        while not started.is_set():
            await asyncio.sleep(0.005)
        assert not in_flight.done()
        # Returning from main() triggers asyncio.run() shutdown, cancelling all
        # remaining tasks directly while the worker thread is still in flight.

    # Release the worker slightly after asyncio.run() begins cancelling tasks.
    def releaser() -> None:
        started.wait(timeout=2.0)
        import time

        time.sleep(0.05)
        release.set()

    releaser_thread = threading.Thread(target=releaser, daemon=True)
    releaser_thread.start()
    try:
        asyncio.run(main())
        assert cleaned_done.wait(timeout=3.0)
        assert cleaned == [(701, (None, None, None), fake_job)]
    finally:
        release.set()
        releaser_thread.join(timeout=2.0)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native pipe adapter")
def test_adapter_init_failure_stops_started_workers_without_double_closing_fds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    stdin_r, stdin_w = os.pipe()
    stdout_r, stdout_w = os.pipe()
    stderr_r, stderr_w = os.pipe()
    closed_fds: list[int] = []
    real_close = os.close

    def tracking_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    started_threads: list[threading.Thread] = []

    class FailingWaitThread(threading.Thread):
        def start(self) -> None:
            if self.name == "agent-procutil-low-wait":
                raise RuntimeError("can't start wait thread")
            if self.name in ("agent-procutil-low-stdin", "agent-procutil-low-pipe"):
                started_threads.append(self)
            super().start()

    cleaned: list[tuple[int, tuple[int | None, int | None, int | None], pu.JobHandle]] = []
    fake_job = pu.JobHandle(None, name="init-fail-job")

    def record_cleanup(
        handle: int,
        fds: tuple[int | None, int | None, int | None],
        job: pu.JobHandle,
        *,
        join_threads: Any = (),
    ) -> None:
        for worker in join_threads:
            worker.join(timeout=2.0)
        cleaned.append((handle, fds, job))

    monkeypatch.setattr(threading, "Thread", FailingWaitThread)
    monkeypatch.setattr(os, "close", tracking_close)
    monkeypatch.setattr(
        wli, "_spawn_low_integrity_sync",
        lambda *_a, **_kw: (801, 802, (stdin_w, stdout_r, stderr_r), fake_job),
    )
    monkeypatch.setattr(wli, "_cleanup_spawned_handles", record_cleanup)

    try:
        with pytest.raises(RuntimeError, match="can't start wait thread"):
            asyncio.run(wli.spawn_async(
                "fixture.exe",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            ))
        assert len(started_threads) == 3
        assert all(not t.is_alive() for t in started_threads)
        # Each parent pipe fd must be closed exactly once (no double-close).
        for fd in (stdin_w, stdout_r, stderr_r):
            assert closed_fds.count(fd) == 1
        # spawn_async cleans up only process_handle + job, never re-closing fds.
        assert cleaned == [(801, (None, None, None), fake_job)]
    finally:
        for peer_fd in (stdin_r, stdout_w, stderr_w):
            try:
                real_close(peer_fd)
            except OSError:
                pass


@pytest.mark.parametrize(
    ("argv", "executable", "match"),
    [
        (["fixture\x00.exe"], None, "NUL-free"),
        (["fixture.exe", "arg\x00tail"], None, "NUL-free"),
        (["fixture.exe"], "C:\\bin\\ssh\x00.exe", "NUL-free"),
    ],
)
def test_spawn_low_integrity_rejects_nul_in_args_and_executable_before_token(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    executable: str | None,
    match: str,
) -> None:
    token_called: list[bool] = []
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(get_osfhandle=lambda fd: fd))
    monkeypatch.setattr(
        wli, "create_low_integrity_token",
        lambda **_kw: token_called.append(True),
    )
    with pytest.raises(ValueError, match=match):
        wli._spawn_low_integrity_sync(argv, executable=executable)
    assert not token_called


@pytest.mark.skipif(sys.platform != "win32", reason="Windows abandoned paused output GC")
def test_windows_abandoned_paused_output_stream_closes_worker_and_fd_on_gc() -> None:
    import gc

    async def exercise() -> None:
        proc, job = await pu.spawn_in_kill_on_close_job(
            sys.executable, "-c",
            "import sys; sys.stdout.buffer.write(b'A' * (5 * 1024)); sys.stdout.buffer.flush()",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=1024,
            low_integrity=True,
            **pu.no_window_kwargs(),
        )
        assert job is not None
        adapter = cast(wli_io.AsyncLowIntegrityProcess, proc)
        out_transport = adapter._reader_transports[0]
        try:
            assert await asyncio.wait_for(proc.wait(), timeout=15.0) == 0
            for _ in range(200):
                if not out_transport.is_reading():
                    break
                await asyncio.sleep(0.01)
            assert not out_transport.is_reading()
            # Abandon the adapter and its stdout StreamReader without reading or closing.
            del adapter
            del proc
            gc.collect()
            gc.collect()
            assert out_transport._thread is not None
            out_transport._thread.join(timeout=3.0)
            assert not out_transport._thread.is_alive()
            assert out_transport._fd_closed
        finally:
            job.close()

    asyncio.run(exercise())


def test_run_cleanup_off_loop_runs_synchronously_if_executor_future_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cleaned: list[tuple[int, tuple[int | None, int | None, int | None], pu.JobHandle]] = []
    fake_job = pu.JobHandle(None, name="busy-exec-job")
    monkeypatch.setattr(
        wli, "_cleanup_spawned_handles",
        lambda handle, fds, job, **_kw: cleaned.append((handle, fds, job)),
    )

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        cancelled_future: asyncio.Future[None] = loop.create_future()
        cancelled_future.cancel()
        monkeypatch.setattr(loop, "run_in_executor", lambda _exec, _fn: cancelled_future)
        await wli._run_cleanup_off_loop(loop, 951, (None, None, None), fake_job)

    asyncio.run(exercise())
    assert cleaned == [(951, (None, None, None), fake_job)]


