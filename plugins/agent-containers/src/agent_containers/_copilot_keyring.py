"""OS keyring fallback for host Copilot CLI OAuth tokens (Windows Credential Manager)."""

from __future__ import annotations

import ctypes
import sys

_CRED_TYPE_GENERIC = 1


def _decode_credential_blob(raw: bytes) -> str | None:
    if not raw:
        return None
    if b"\x00" in raw and len(raw) % 2 == 0:
        text = raw.decode("utf-16-le", errors="ignore")
    else:
        text = raw.decode("utf-8", errors="ignore")
    cleaned = text.strip("\x00 \t\r\n")
    return cleaned or None


def _read_windows_generic_credential(target_name: str) -> bytes | None:
    if sys.platform != "win32":
        return None
    import ctypes.wintypes as wt

    class _CredentialW(ctypes.Structure):
        _fields_ = [
            ("Flags", wt.DWORD),
            ("Type", wt.DWORD),
            ("TargetName", wt.LPWSTR),
            ("Comment", wt.LPWSTR),
            ("LastWritten", wt.FILETIME),
            ("CredentialBlobSize", wt.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wt.DWORD),
            ("AttributeCount", wt.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wt.LPWSTR),
            ("UserName", wt.LPWSTR),
        ]

    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        return None
    try:
        advapi32 = win_dll("advapi32", use_last_error=True)
        advapi32.CredReadW.argtypes = [
            wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.POINTER(_CredentialW)),
        ]
        advapi32.CredReadW.restype = wt.BOOL
        advapi32.CredFree.argtypes = [ctypes.c_void_p]
    except OSError:
        return None

    pcred = ctypes.POINTER(_CredentialW)()
    if not advapi32.CredReadW(target_name, _CRED_TYPE_GENERIC, 0, ctypes.byref(pcred)):
        return None
    try:
        cred = pcred.contents
        size = int(cred.CredentialBlobSize)
        if size <= 0 or not cred.CredentialBlob:
            return None
        return bytes(cred.CredentialBlob[:size])
    finally:
        advapi32.CredFree(pcred)


def windows_copilot_cli_token(account: str) -> str | None:
    """Read *account*'s Copilot CLI OAuth token from Windows Credential Manager, or ``None``."""
    if sys.platform != "win32" or not account:
        return None
    for target in (
        f"https://github.com:{account}:github.copilot-cli",
        f"https://github.com:{account}.copilot-cli",
    ):
        raw = _read_windows_generic_credential(target)
        token = _decode_credential_blob(raw) if raw is not None else None
        if token:
            return token
    return None
