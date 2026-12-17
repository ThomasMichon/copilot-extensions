"""Regression tests for Windows S4U explicit TokenUser private directories and ACL repair."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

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

_CREATION_FLAGS: int = int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if sys.platform == "win32" else 0


def _read_sddl(path: Path) -> str:
    import ctypes
    from ctypes import wintypes

    advapi, kernel = daemon_owner._apis()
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


def _apply_legacy_owner_rights_dacl(path: Path) -> None:
    import ctypes
    from ctypes import wintypes

    advapi, kernel = daemon_owner._apis()
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
    ]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL),
    ]
    advapi.GetSecurityDescriptorDacl.restype = wintypes.BOOL
    advapi.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    advapi.SetNamedSecurityInfoW.restype = wintypes.DWORD
    sd = ctypes.c_void_p()
    assert advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)", 1, ctypes.byref(sd), None,
    )
    try:
        pres, dacl, ddef = wintypes.BOOL(), ctypes.c_void_p(), wintypes.BOOL()
        assert advapi.GetSecurityDescriptorDacl(sd, ctypes.byref(pres), ctypes.byref(dacl), ctypes.byref(ddef))
        assert pres.value
        assert advapi.SetNamedSecurityInfoW(str(path), 1, 0x80000004, None, None, dacl, None) == 0
    finally:
        kernel.LocalFree(sd)


def test_daemon_owner_sddl_parser_rejects_owner_rights_and_invalid_masks() -> None:
    sid = "S-1-5-21-100-200-300-1001"
    assert not daemon_owner._sddl_has_explicit_user_dir_access(
        f"O:{sid}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)", sid,
    )
    assert not daemon_owner._sddl_has_explicit_user_dir_access(
        f"O:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{sid})", sid,
    )
    assert not daemon_owner._sddl_has_explicit_user_dir_access(
        f"O:{sid}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICIIO;FA;;;{sid})", sid,
    )
    assert not daemon_owner._sddl_has_explicit_user_dir_access(
        f"O:{sid}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;0x001200a9;;;{sid})", sid,
    )
    assert not daemon_owner._sddl_has_explicit_user_dir_access(
        f"O:{sid}D:P(D;OICI;FA;;;{sid})(A;OICI;FA;;;{sid})", sid,
    )
    assert daemon_owner._sddl_has_explicit_user_dir_access(
        f"O:{sid}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{sid})", sid,
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows S4U ACL regression test")
def test_windows_private_retained_root_pins_explicit_token_user(tmp_path: Path) -> None:
    user_sid = daemon_owner._current_sids(os.getpid())[0]
    created = dep_config.private_retained_root(tmp_path, error_type=RuntimeError, name="helper-pub-1")
    sddl = _read_sddl(created)
    assert daemon_owner._sddl_has_explicit_user_dir_access(sddl, user_sid), f"Unexpected SDDL: {sddl}"
    assert ";;;OW)" not in sddl


@pytest.mark.skipif(sys.platform != "win32", reason="Windows S4U ACL regression test")
def test_windows_mkdir_private_repairs_legacy_owner_rights_and_skips_junction(tmp_path: Path) -> None:
    user_sid = daemon_owner._current_sids(os.getpid())[0]
    reg = tmp_path / "daemon-instances"
    reg.mkdir()
    _apply_legacy_owner_rights_dacl(reg)
    assert not daemon_owner._sddl_has_explicit_user_dir_access(_read_sddl(reg), user_sid)

    daemon_owner.mkdir_private(reg, exist_ok=True)
    repaired_sddl = _read_sddl(reg)
    assert daemon_owner._sddl_has_explicit_user_dir_access(repaired_sddl, user_sid), repaired_sddl

    # Junction target must never have its ACL modified by exist_ok repair.
    ext = tmp_path / "external"
    ext.mkdir()
    _apply_legacy_owner_rights_dacl(ext)
    junc = tmp_path / "linked-reg"
    subprocess.run(
        ["cmd.exe", "/c", "mklink", "/J", str(junc), str(ext)],
        check=True, capture_output=True, text=True, creationflags=_CREATION_FLAGS,
    )
    try:
        daemon_owner.mkdir_private(junc, exist_ok=True)
        assert not daemon_owner._sddl_has_explicit_user_dir_access(_read_sddl(ext), user_sid)
    finally:
        junc.rmdir()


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
