"""Semantic Windows SDDL validation for owner-private Vault directories and files."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent_vault import ssh_key, ssh_key_files

_SAMPLE_SID = "S-1-5-21-1000-2000-3000-1001"
_EXPECTED_DIR_SDDL = f"O:{_SAMPLE_SID}D:P(A;OICI;FA;;;{_SAMPLE_SID})(A;OICI;FA;;;SY)"
_EXPECTED_FILE_SDDL = f"O:{_SAMPLE_SID}D:P(A;;FA;;;{_SAMPLE_SID})(A;;FA;;;SY)"


def _sample_key_pair() -> tuple[bytes, bytes]:
    data = ssh_key.decode_record(ssh_key._generate_record())
    return data["private_key"].encode("ascii"), (data["public_key"] + "\n").encode("ascii")


@pytest.mark.parametrize(("actual", "expected", "should_match"), [
    (_EXPECTED_DIR_SDDL, _EXPECTED_DIR_SDDL, True),
    (_EXPECTED_FILE_SDDL, _EXPECTED_FILE_SDDL, True),
    # Reversed ACE order and benign AI (Auto-Inherited) DACL control flag
    (f"O:{_SAMPLE_SID}D:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;{_SAMPLE_SID})", _EXPECTED_DIR_SDDL, True),
    (f"O:{_SAMPLE_SID}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;{_SAMPLE_SID})", _EXPECTED_DIR_SDDL, True),
    (f"O:{_SAMPLE_SID}D:AIP(A;CIOI;FA;;;SY)(A;OICI;FA;;;{_SAMPLE_SID})", _EXPECTED_DIR_SDDL, True),
    (f"O:{_SAMPLE_SID}D:PAI(A;;FA;;;SY)(A;;FA;;;{_SAMPLE_SID})", _EXPECTED_FILE_SDDL, True),
    # Unprotected DACL (missing P) or unexpected control flags
    (f"O:{_SAMPLE_SID}D:AI(A;OICI;FA;;;SY)(A;OICI;FA;;;{_SAMPLE_SID})", _EXPECTED_DIR_SDDL, False),
    (f"O:{_SAMPLE_SID}D:(A;OICI;FA;;;SY)(A;OICI;FA;;;{_SAMPLE_SID})", _EXPECTED_DIR_SDDL, False),
    (f"O:{_SAMPLE_SID}D:PAR(A;OICI;FA;;;SY)(A;OICI;FA;;;{_SAMPLE_SID})", _EXPECTED_DIR_SDDL, False),
    (f"O:{_SAMPLE_SID}D:NO_ACCESS_CONTROL", _EXPECTED_DIR_SDDL, False),
    (f"O:{_SAMPLE_SID}D:P", _EXPECTED_DIR_SDDL, False),
    # Inherited ACE flag (ID)
    (f"O:{_SAMPLE_SID}D:PAI(A;OICIID;FA;;;SY)(A;OICIID;FA;;;{_SAMPLE_SID})", _EXPECTED_DIR_SDDL, False),
    (f"O:{_SAMPLE_SID}D:PAI(A;ID;FA;;;SY)(A;ID;FA;;;{_SAMPLE_SID})", _EXPECTED_FILE_SDDL, False),
    # Wrong owner, extra principal, missing principal, deny ACE, or weaker rights
    (f"O:S-1-5-21-9-9-9-1002D:P(A;OICI;FA;;;{_SAMPLE_SID})(A;OICI;FA;;;SY)", _EXPECTED_DIR_SDDL, False),
    (f"O:{_SAMPLE_SID}D:P(A;OICI;FA;;;{_SAMPLE_SID})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)", _EXPECTED_DIR_SDDL, False),
    (f"O:{_SAMPLE_SID}D:P(A;OICI;FA;;;{_SAMPLE_SID})(A;OICI;FA;;;SY)(A;OICI;FA;;;WD)", _EXPECTED_DIR_SDDL, False),
    (f"O:{_SAMPLE_SID}D:P(A;OICI;FA;;;SY)", _EXPECTED_DIR_SDDL, False),
    (f"O:{_SAMPLE_SID}D:P(A;OICI;FA;;;{_SAMPLE_SID})", _EXPECTED_DIR_SDDL, False),
    (f"O:{_SAMPLE_SID}D:P(D;OICI;FA;;;WD)(A;OICI;FA;;;{_SAMPLE_SID})(A;OICI;FA;;;SY)", _EXPECTED_DIR_SDDL, False),
    (f"O:{_SAMPLE_SID}D:P(A;OICI;FR;;;{_SAMPLE_SID})(A;OICI;FA;;;SY)", _EXPECTED_DIR_SDDL, False),
    # Malformed or conditional ACEs / trailing text
    (f"O:{_SAMPLE_SID}D:P(XA;OICI;FA;;;{_SAMPLE_SID};(@USER.x==1))(A;OICI;FA;;;SY)", _EXPECTED_DIR_SDDL, False),
    (f"O:{_SAMPLE_SID}D:P(A;OICI;FA;;;{_SAMPLE_SID})(A;OICI;FA;;;SY)extra", _EXPECTED_DIR_SDDL, False),
    (f"O:{_SAMPLE_SID}", _EXPECTED_DIR_SDDL, False),
])
def test_sddl_semantic_matching(actual: str, expected: str, should_match: bool) -> None:
    assert ssh_key_files._descriptors_match(actual, expected) is should_match


@pytest.mark.skipif(os.name != "nt", reason="Native Windows security descriptor semantics")
@pytest.mark.parametrize("kind", ["directory", "file"])
def test_native_windows_require_accepts_reordered_aces_and_ai_flag(
    tmp_path: Path, kind: str,
) -> None:
    import ctypes
    from ctypes import wintypes as w

    directory = tmp_path / "keys"
    private, public = _sample_key_pair()
    ssh_key_files.install(directory, private, public)
    target = directory if kind == "directory" else directory / "id_ed25519"
    windows = ssh_key_files.WindowsSecurity()
    flags = "OICI" if kind == "directory" else ""
    sddl = f"O:{windows.sid}D:PAI(A;{flags};FA;;;SY)(A;{flags};FA;;;{windows.sid})"
    descriptor = w.LPVOID()
    windows.checked(windows.security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(descriptor), None,
    ))
    set_security = windows.security.SetFileSecurityW
    set_security.argtypes, set_security.restype = [w.LPCWSTR, w.DWORD, w.LPVOID], w.BOOL
    try:
        windows.checked(set_security(str(target), 0x80000004, descriptor))
    finally:
        windows.kernel.LocalFree(descriptor)
    windows.require(target, directory=kind == "directory")
    assert ssh_key_files.install(directory, private, public)["status"] == "reused"


@pytest.mark.skipif(os.name != "nt", reason="Native Windows security descriptor rejection")
@pytest.mark.parametrize("bad_sddl", [
    "O:{sid}D:AI(A;OICI;FA;;;SY)(A;OICI;FA;;;{sid})",
    "O:{sid}D:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;{sid})(A;OICI;FA;;;BA)",
    "O:{sid}D:PAI(D;OICI;FA;;;WD)(A;OICI;FA;;;SY)(A;OICI;FA;;;{sid})",
])
def test_native_windows_require_rejects_unprotected_extra_or_deny_dacl(
    tmp_path: Path, bad_sddl: str,
) -> None:
    import ctypes
    from ctypes import wintypes as w

    windows = ssh_key_files.WindowsSecurity()
    directory = tmp_path / "keys"
    windows.create(directory, directory=True)
    descriptor = w.LPVOID()
    windows.checked(windows.security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        bad_sddl.format(sid=windows.sid), 1, ctypes.byref(descriptor), None,
    ))
    restore = w.LPVOID()
    windows.checked(windows.security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        windows.descriptor(True), 1, ctypes.byref(restore), None,
    ))
    set_security = windows.security.SetFileSecurityW
    set_security.argtypes, set_security.restype = [w.LPCWSTR, w.DWORD, w.LPVOID], w.BOOL
    try:
        # Clear SE_DACL_PROTECTED when testing an unprotected DACL.
        info = 0x80000004 if "D:P" in bad_sddl else 0x40000004
        windows.checked(set_security(str(directory), info, descriptor))
        with pytest.raises(ssh_key_files.SecurityDescriptorError):
            windows.require(directory, directory=True)
    finally:
        set_security(str(directory), 0x80000004, restore)
        windows.kernel.LocalFree(descriptor)
        windows.kernel.LocalFree(restore)
