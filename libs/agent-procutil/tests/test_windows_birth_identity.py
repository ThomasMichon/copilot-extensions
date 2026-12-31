"""Focused unit tests for read-only Windows process birth identity queries."""

from __future__ import annotations

import ctypes
import os
from types import SimpleNamespace
from typing import Any

import pytest

from agent_procutil import _daemon_instance_identity as identity


def test_windows_birth_identity_uses_limited_query_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[tuple[int, bool, int]] = []
    closed: list[int] = []

    def open_process(access: int, inherit: bool, pid: int) -> int:
        opened.append((access, inherit, pid))
        return 42 if pid == 999 else 0

    def close_handle(handle: int) -> bool:
        closed.append(handle)
        return True

    def get_exit_code(_handle: int, code_ptr: Any) -> bool:
        ctypes.cast(code_ptr, ctypes.POINTER(ctypes.c_uint32))[0] = 259
        return True

    fake_kernel = SimpleNamespace(
        OpenProcess=open_process,
        CloseHandle=close_handle,
        GetExitCodeProcess=get_exit_code,
    )
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: fake_kernel, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 87, raising=False)
    monkeypatch.setattr(identity, "_windows_birth", lambda handle: f"windows:birth-{handle}")
    monkeypatch.setattr(
        identity, "_windows_handle",
        lambda _pid: (_ for _ in ()).throw(AssertionError("must not open with terminate rights")),
    )
    if not hasattr(ctypes, "wintypes"):
        monkeypatch.setattr(
            ctypes, "wintypes",
            SimpleNamespace(DWORD=ctypes.c_uint32, BOOL=ctypes.c_int, HANDLE=ctypes.c_void_p),
            raising=False,
        )

    assert identity.birth_identity(999) == "windows:birth-42"
    assert opened == [(0x1000, False, 999)]
    assert closed == [42]
    with pytest.raises(ProcessLookupError):
        identity.birth_identity(888)
