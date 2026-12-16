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
from typing import Any
from unittest.mock import AsyncMock

import pytest

import agent_procutil as pu
from agent_procutil import _windows_low_integrity as wli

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
            return json.loads(out.decode("utf-8"))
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
