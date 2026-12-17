"""Regression tests for Windows S4U explicit TokenUser private directory creation."""

from __future__ import annotations

import os
from pathlib import Path
import sys
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _src in (
    _REPO_ROOT / "libs" / "installer-engine",
    _REPO_ROOT / "libs" / "agent-procutil" / "src",
    _REPO_ROOT / "worktree-manager" / "src",
):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

import installer_dependency_config as dep_config
from agent_procutil import _daemon_instance_owner as daemon_owner
from worktree_manager import private_state as wm_private


def _read_sddl(path: Path) -> str:
    if sys.platform != "win32":
        return ""
    import ctypes
    from ctypes import wintypes

    advapi: Any = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel: Any = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    advapi.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    sd = ctypes.c_void_p()
    err = advapi.GetNamedSecurityInfoW(str(path), 1, 0x5, None, None, None, None, ctypes.byref(sd))
    assert err == 0
    ptr = wintypes.LPWSTR()
    try:
        assert advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(sd, 1, 0x5, ctypes.byref(ptr), None)
        try:
            return ptr.value or ""
        finally:
            kernel.LocalFree(ctypes.cast(ptr, ctypes.c_void_p))
    finally:
        kernel.LocalFree(sd)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows S4U ACL regression test")
def test_windows_private_retained_root_pins_explicit_token_user(tmp_path: Path) -> None:
    user_sid = daemon_owner._current_sids(os.getpid())[0]
    created = dep_config.private_retained_root(tmp_path, error_type=RuntimeError, name="helper-pub-1")
    sddl = _read_sddl(created)
    assert sddl.startswith(f"O:{user_sid}D:P"), f"Unexpected SDDL: {sddl}"
    assert f"(A;OICI;FA;;;{user_sid})" in sddl, f"Missing explicit TokenUser ACE: {sddl}"
    assert ";;;OW)" not in sddl, f"Legacy OWNER RIGHTS ACE still present: {sddl}"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows S4U ACL regression test")
def test_windows_worktree_manager_private_state_pins_explicit_token_user(tmp_path: Path) -> None:
    user_sid = daemon_owner._current_sids(os.getpid())[0]
    state_dir = tmp_path / "wm-private"
    state_dir.mkdir()
    wm_private.protect(state_dir, directory=True)
    sddl = _read_sddl(state_dir)
    assert sddl.startswith(f"O:{user_sid}D:P")
    assert f";;;{user_sid})" in sddl
    assert ";;;OW)" not in sddl
    wm_private.verify_private(state_dir, directory=True)

    state_file = state_dir / "journal.db"
    state_file.write_bytes(b"data")
    wm_private.verify_private(state_file, directory=False, allow_inherited=True)
    wm_private.protect(state_file, directory=False)
    wm_private.verify_private(state_file, directory=False)


def test_worktree_manager_verify_windows_sddl_handles_s4u_sidecar_owner() -> None:
    sid = "S-1-5-21-100-200-300-1001"
    # S4U-created SQLite sidecar with Owner=BUILTIN\Administrators (BA or S-1-5-32-544)
    # is accepted ONLY for allow_inherited files whose inherited DACL grants explicit TokenUser+SYSTEM.
    wm_private._verify_windows_sddl(
        f"O:BAD:AI(A;ID;FA;;;{sid})(A;ID;FA;;;SY)", sid, directory=False, allow_inherited=True,
    )
    wm_private._verify_windows_sddl(
        f"O:S-1-5-32-544D:AI(A;ID;FA;;;{sid})(A;ID;FA;;;SY)", sid, directory=False, allow_inherited=True,
    )
    # Without allow_inherited, Owner=BA is rejected.
    with pytest.raises(OSError):
        wm_private._verify_windows_sddl(
            f"O:BAD:P(A;;FA;;;{sid})(A;;FA;;;SY)", sid, directory=False, allow_inherited=False,
        )
    # Owner=BA with legacy OW-only inherited DACL is rejected even with allow_inherited=True.
    with pytest.raises(OSError):
        wm_private._verify_windows_sddl(
            "O:BAD:AI(A;ID;FA;;;OW)(A;ID;FA;;;SY)", sid, directory=False, allow_inherited=True,
        )
    # Unrelated/foreign owner (e.g. SY) is rejected even with explicit TokenUser ACE.
    with pytest.raises(OSError):
        wm_private._verify_windows_sddl(
            f"O:SYD:AI(A;ID;FA;;;{sid})(A;ID;FA;;;SY)", sid, directory=False, allow_inherited=True,
        )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows SetFileSecurityW retry test")
def test_windows_private_state_protect_retries_dacl_then_owner_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes
    from types import SimpleNamespace

    target = tmp_path / "journal.db"
    target.write_bytes(b"data")

    def _run_case(outcomes: list[tuple[bool, int]]) -> list[int]:
        calls: list[int] = []
        last_err = [0]

        class _Fn:
            def __init__(self, impl: Any) -> None:
                self._impl = impl
                self.argtypes: Any = None
                self.restype: Any = None

            def __call__(self, *args: Any) -> Any:
                return self._impl(*args)

        def _convert(_sddl: Any, _rev: Any, sd_out: Any, _size: Any) -> bool:
            sd_out._obj.value = 1234
            return True

        def _set_sec(_path: Any, info: int, _sd: Any) -> bool:
            calls.append(info)
            ok, err = outcomes[len(calls) - 1]
            last_err[0] = err
            return ok

        advapi = SimpleNamespace(
            ConvertStringSecurityDescriptorToSecurityDescriptorW=_Fn(_convert),
            SetFileSecurityW=_Fn(_set_sec),
        )
        kernel = SimpleNamespace(LocalFree=_Fn(lambda _ptr: None))
        monkeypatch.setattr(wm_private, "_windows_token_user_sid", lambda: "S-1-5-21-1-2-3-1001")
        monkeypatch.setattr(
            ctypes, "WinDLL",
            lambda name, **_kw: advapi if name == "advapi32" else kernel,
        )
        monkeypatch.setattr(ctypes, "get_last_error", lambda: last_err[0])
        wm_private.protect(target, directory=False)
        return calls

    owner_dacl = (
        wm_private.OWNER_SECURITY_INFORMATION
        | wm_private.DACL_SECURITY_INFORMATION
        | wm_private.PROTECTED_DACL_SECURITY_INFORMATION
    )
    dacl_only = wm_private.DACL_SECURITY_INFORMATION | wm_private.PROTECTED_DACL_SECURITY_INFORMATION
    owner_only = wm_private.OWNER_SECURITY_INFORMATION

    # Case 1: initial OWNER|DACL returns ERROR_ACCESS_DENIED (5) -> DACL-only then OWNER-only succeeds.
    assert _run_case([(False, 5), (True, 0), (True, 0)]) == [owner_dacl, dacl_only, owner_only]

    # Case 2: DACL-only repair step fails -> error propagates without retrying owner.
    with pytest.raises(OSError):
        _run_case([(False, 5), (False, 5)])

    # Case 3: owner-only retry fails after DACL-only succeeds -> fails closed.
    with pytest.raises(OSError):
        _run_case([(False, 5), (True, 0), (False, 5)])
