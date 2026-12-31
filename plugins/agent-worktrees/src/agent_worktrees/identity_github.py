"""Optional owner-key carrier backed by a private GitHub repository.

Stores ONLY opaque random 32-byte symmetric key material (a versioned keyring
or legacy raw base64 key) inside an explicitly configured **private** GitHub
repository -- never raw machine names, worktree IDs, session IDs, or PR data.

Because every machine that opens GitHub PRs already holds authenticated GitHub
access for that account, a private repository acts as a portable key carrier
across machines that do not share a local KeePass database or cloud-drive
folder. Hot-path PR publication and PR lookup read ONLY the protected local
cache (zero network calls); explicit setup/refresh/rotate operations talk to
GitHub through the repository's scoped GitHub identity after verifying
``private: true`` on the repository metadata.
"""

from __future__ import annotations

import base64
import binascii
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import tempfile
from typing import Any
from urllib.parse import quote

from agent_procutil import no_window_kwargs

from . import config as cfg, repo_accounts
from .providers.base import run_cli

log = logging.getLogger("agent-worktrees")

SETTINGS_FILENAME = "identity-github.json"
CACHE_FILENAME = "identity-github-cache.json"
DEFAULT_KEY_PATH = "identity-keyring.json"
DEFAULT_HOST = "github.com"
REQUIRE_ENCRYPTED_ENV = "AGENT_WORKTREES_REQUIRE_ENCRYPTED_IDENTITY"
KEY_BYTES = 32
MAX_KEYS = 32
MAX_CONFIG_BYTES = 16384
MAX_CACHE_BYTES = 32768
MAX_REMOTE_BYTES = 32768

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}\Z")
_KID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_TRUTHY = frozenset({"1", "true", "yes", "on"})


class IdentityGitHubError(RuntimeError):
    """Sanitized failure during private GitHub repository key custody."""


def settings_path() -> Path:
    return cfg.install_dir() / SETTINGS_FILENAME


def cache_path() -> Path:
    return cfg.install_dir() / CACHE_FILENAME


def validate_repo(value: object) -> str:
    if (
        not isinstance(value, str)
        or not _REPO_RE.fullmatch(value)
        or any(part in (".", "..") for part in value.split("/"))
    ):
        raise ValueError("GitHub key repository must be an exact owner/repo slug")
    return value


def validate_key_path(value: object) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 256
        or value.startswith("/")
        or "\\" in value
        or any(ord(c) < 32 for c in value)
        or any(seg in ("", ".", "..") for seg in value.split("/"))
    ):
        raise ValueError("GitHub key path must be a relative repository path")
    return value


def validate_host(value: object) -> str:
    if not isinstance(value, str) or not _HOST_RE.fullmatch(value):
        raise ValueError("GitHub host must be a valid hostname")
    return value.lower()


def validate_settings(value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {"version", "repo", "path", "host", "require_encrypted"}:
        raise ValueError("invalid GitHub identity configuration")
    if type(value["version"]) is not int or value["version"] != 1:
        raise ValueError("unsupported GitHub identity configuration version")
    if type(value["require_encrypted"]) is not bool:
        raise ValueError("require_encrypted must be a boolean")
    return {
        "version": 1,
        "repo": validate_repo(value["repo"]),
        "path": validate_key_path(value["path"]),
        "host": validate_host(value["host"]),
        "require_encrypted": value["require_encrypted"],
    }


def configured() -> bool:
    """True whenever a GitHub identity source file is present (even if unreadable)."""
    try:
        settings_path().stat()
        return True
    except FileNotFoundError:
        return False
    except (OSError, ValueError, RuntimeError):
        return True


def load_settings() -> dict[str, Any] | None:
    path = settings_path()
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_CONFIG_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(raw) > MAX_CONFIG_BYTES:
        raise ValueError("GitHub identity configuration is oversized")
    try:
        return validate_settings(json.loads(raw))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("GitHub identity configuration is unreadable") from exc


def save_settings(settings: dict[str, Any]) -> None:
    validated = validate_settings(settings)
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".identity-github-", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(validated, stream, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def require_encrypted_configured() -> bool:
    """True when strict encrypted attribution enforcement is active.

    Fails closed (returns ``True``) if ``identity-github.json`` exists but is
    unreadable or malformed so a corrupted policy file can never silently
    disable strict encryption enforcement.
    """
    env_val = os.environ.get(REQUIRE_ENCRYPTED_ENV, "").strip().lower()
    if env_val in _TRUTHY:
        return True
    try:
        settings = load_settings()
    except (OSError, ValueError):
        return True
    return bool(settings and settings.get("require_encrypted"))


# ── Keyring parsing & encoding ────────────────────────────────────────────


def _decode_raw_key(encoded: str) -> bytes:
    if not isinstance(encoded, str) or len(encoded) > 1024:
        raise ValueError("invalid key material")
    raw = base64.b64decode(encoded.strip(), validate=True)
    if len(raw) != KEY_BYTES:
        raise ValueError("identity key must be 32 bytes")
    return raw


def parse_keyring_bytes(raw_bytes: bytes) -> tuple[str, dict[str, bytes]]:
    """Parse either a version-1 keyring JSON or a legacy raw base64 32-byte key."""
    if len(raw_bytes) > MAX_REMOTE_BYTES:
        raise ValueError("remote identity key payload is oversized")
    text = raw_bytes.decode("utf-8").strip()
    if not text:
        raise ValueError("identity key payload is empty")
    if text.startswith("{"):
        doc = json.loads(text)
        if (
            not isinstance(doc, dict)
            or type(doc.get("version")) is not int
            or doc["version"] != 1
            or not isinstance(doc.get("active_kid"), str)
            or not _KID_RE.fullmatch(doc["active_kid"])
            or not isinstance(doc.get("keys"), dict)
            or not 1 <= len(doc["keys"]) <= MAX_KEYS
            or doc["active_kid"] not in doc["keys"]
        ):
            raise ValueError("malformed identity keyring document")
        parsed: dict[str, bytes] = {}
        for kid, b64 in doc["keys"].items():
            if not isinstance(kid, str) or not _KID_RE.fullmatch(kid):
                raise ValueError("invalid key identifier in keyring")
            parsed[kid] = _decode_raw_key(b64)
        return doc["active_kid"], parsed
    return "legacy", {"legacy": _decode_raw_key(text)}


def serialize_keyring(active_kid: str, keys: dict[str, bytes]) -> bytes:
    if active_kid not in keys or not _KID_RE.fullmatch(active_kid):
        raise ValueError("active_kid must reference a key in keyring")
    doc = {
        "version": 1,
        "active_kid": active_kid,
        "keys": {
            kid: base64.b64encode(val).decode("ascii")
            for kid, val in sorted(keys.items())
        },
    }
    return (json.dumps(doc, sort_keys=True, indent=2) + "\n").encode("utf-8")


def new_key_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"k-{stamp}-{secrets.token_hex(4)}"


# ── Local protected cache (POSIX 0600 / Windows owner-only ACL) ───────────


def _dpapi_unprotect(data: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes as w

    class _DataBlob(ctypes.Structure):
        _fields_ = [("cbData", w.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    win_dll_u: Any = getattr(ctypes, "WinDLL")
    crypt32 = win_dll_u("crypt32.dll")
    kernel32 = win_dll_u("kernel32.dll")
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, w.DWORD, ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = w.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _DataBlob(len(data), buf)
    blob_out = _DataBlob()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0x1, ctypes.byref(blob_out),
    ):
        raise IdentityGitHubError("Windows DPAPI key unprotection failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


_OWNER_SECURITY_INFORMATION = 0x00000001
_DACL_SECURITY_INFORMATION = 0x00000004
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_WINDOWS_TOKEN_USER_SID: str | None = None


def _windows_token_user_sid() -> str:
    global _WINDOWS_TOKEN_USER_SID
    if _WINDOWS_TOKEN_USER_SID:
        return _WINDOWS_TOKEN_USER_SID
    import ctypes
    from ctypes import wintypes as w

    class _SidAttr(ctypes.Structure):
        _fields_ = [("sid", w.LPVOID), ("attributes", w.DWORD)]

    kernel: Any = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    advapi: Any = getattr(ctypes, "WinDLL")("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.LocalFree.argtypes = [w.LPVOID]
    kernel.LocalFree.restype = w.LPVOID
    advapi.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
    advapi.OpenProcessToken.restype = w.BOOL
    advapi.GetTokenInformation.argtypes = [
        w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD),
    ]
    advapi.GetTokenInformation.restype = w.BOOL
    advapi.ConvertSidToStringSidW.argtypes = [w.LPVOID, ctypes.POINTER(w.LPWSTR)]
    advapi.ConvertSidToStringSidW.restype = w.BOOL

    token, text = w.HANDLE(), w.LPWSTR()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):
        raise IdentityGitHubError("failed to resolve Windows process token for identity cache ACL")
    try:
        needed = w.DWORD()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
        if not needed.value:
            raise IdentityGitHubError("failed to query Windows token user SID")
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi.GetTokenInformation(token, 1, buf, needed, ctypes.byref(needed)):
            raise IdentityGitHubError("failed to read Windows token user SID")
        user_ptr = ctypes.cast(buf, ctypes.POINTER(_SidAttr)).contents.sid
        if not advapi.ConvertSidToStringSidW(user_ptr, ctypes.byref(text)):
            raise IdentityGitHubError("failed to format Windows token user SID")
        try:
            sid = text.value or ""
        finally:
            kernel.LocalFree(ctypes.cast(text, w.LPVOID))
    finally:
        kernel.CloseHandle(token)
    if not sid:
        raise IdentityGitHubError("empty Windows token user SID")
    _WINDOWS_TOKEN_USER_SID = sid
    return sid


def _is_windows_reparse_or_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return True
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _protect_windows_private_file(path: Path) -> None:
    """Apply an owner-only protected Windows DACL usable across desktop and SSH/S4U sessions."""
    import ctypes
    from ctypes import wintypes as w

    if _is_windows_reparse_or_link(path):
        raise IdentityGitHubError("Windows identity cache must be a regular file, not a link")
    advapi: Any = getattr(ctypes, "WinDLL")("advapi32", use_last_error=True)
    kernel: Any = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [
        w.LPCWSTR, w.DWORD, ctypes.POINTER(w.LPVOID), ctypes.POINTER(w.DWORD),
    ]
    convert.restype = w.BOOL
    apply_sec = advapi.SetFileSecurityW
    apply_sec.argtypes = [w.LPCWSTR, w.DWORD, w.LPVOID]
    apply_sec.restype = w.BOOL
    kernel.LocalFree.argtypes = [w.LPVOID]
    kernel.LocalFree.restype = w.LPVOID
    sid = _windows_token_user_sid()
    # Pin Owner + explicit allow ACE to TokenUser (not OW) + SYSTEM so both
    # interactive desktop sessions and SSH/S4U logons share the same cache.
    sddl = f"O:{sid}D:P(A;;FA;;;{sid})(A;;FA;;;SY)"
    descriptor = w.LPVOID()
    if not convert(sddl, 1, ctypes.byref(descriptor), None):
        raise IdentityGitHubError("failed to build Windows owner-only DACL for identity cache")
    try:
        owner_dacl = (
            _OWNER_SECURITY_INFORMATION
            | _DACL_SECURITY_INFORMATION
            | _PROTECTED_DACL_SECURITY_INFORMATION
        )
        if not apply_sec(str(path), owner_dacl, descriptor):
            if getattr(ctypes, "get_last_error")() != 5:
                raise IdentityGitHubError(
                    "failed to apply Windows owner-only DACL to identity cache",
                )
            dacl_only = _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION
            if not apply_sec(str(path), dacl_only, descriptor):
                raise IdentityGitHubError(
                    "failed to apply Windows protected DACL to identity cache",
                )
            if not apply_sec(str(path), _OWNER_SECURITY_INFORMATION, descriptor):
                raise IdentityGitHubError("failed to pin Windows owner SID on identity cache")
    finally:
        kernel.LocalFree(descriptor)


def _write_windows_private_temp_file(tmp: Path, data: bytes) -> None:
    """Create ``tmp`` on Windows with a protected owner/SYSTEM DACL before writing any bytes."""
    import ctypes
    from ctypes import wintypes as w

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("nLength", w.DWORD),
            ("lpSecurityDescriptor", w.LPVOID),
            ("bInheritHandle", w.BOOL),
        ]

    advapi: Any = getattr(ctypes, "WinDLL")("advapi32", use_last_error=True)
    kernel: Any = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [
        w.LPCWSTR, w.DWORD, ctypes.POINTER(w.LPVOID), ctypes.POINTER(w.DWORD),
    ]
    convert.restype = w.BOOL
    kernel.LocalFree.argtypes = [w.LPVOID]
    kernel.LocalFree.restype = w.LPVOID
    kernel.CreateFileW.argtypes = [
        w.LPCWSTR, w.DWORD, w.DWORD, ctypes.POINTER(_SecurityAttributes),
        w.DWORD, w.DWORD, w.HANDLE,
    ]
    kernel.CreateFileW.restype = w.HANDLE
    kernel.WriteFile.argtypes = [
        w.HANDLE, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.c_void_p,
    ]
    kernel.WriteFile.restype = w.BOOL
    kernel.FlushFileBuffers.argtypes = [w.HANDLE]
    kernel.FlushFileBuffers.restype = w.BOOL
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.CloseHandle.restype = w.BOOL
    advapi.ConvertStringSidToSidW.argtypes = [w.LPCWSTR, ctypes.POINTER(w.LPVOID)]
    advapi.ConvertStringSidToSidW.restype = w.BOOL
    advapi.SetSecurityInfo.argtypes = [
        w.HANDLE, w.DWORD, w.DWORD, w.LPVOID, w.LPVOID, w.LPVOID, w.LPVOID,
    ]
    advapi.SetSecurityInfo.restype = w.DWORD

    sid = _windows_token_user_sid()
    # Apply protected DACL at creation time (dwShareMode=0) and pin Owner on the open
    # exclusive handle before closing so no other account can open or substitute tmp.
    dacl_sddl = f"D:P(A;;FA;;;{sid})(A;;FA;;;SY)"
    descriptor, owner_sid_ptr = w.LPVOID(), w.LPVOID()
    if not convert(dacl_sddl, 1, ctypes.byref(descriptor), None):
        raise IdentityGitHubError("failed to build Windows creation DACL for identity cache")
    if not advapi.ConvertStringSidToSidW(sid, ctypes.byref(owner_sid_ptr)):
        kernel.LocalFree(descriptor)
        raise IdentityGitHubError("failed to parse Windows owner SID for identity cache")
    invalid_handle = w.HANDLE(-1).value
    handle = invalid_handle
    try:
        attrs = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)
        access = 0x40000000 | 0x00040000 | 0x00080000  # GENERIC_WRITE | WRITE_DAC | WRITE_OWNER
        create_new = 1
        file_attr_normal = 0x80
        handle = kernel.CreateFileW(
            str(tmp), access, 0, ctypes.byref(attrs),
            create_new, file_attr_normal, None,
        )
        if handle == invalid_handle:
            raise IdentityGitHubError("failed to create private Windows identity cache temp file")
        written = w.DWORD()
        buf = ctypes.create_string_buffer(data, len(data))
        if not kernel.WriteFile(handle, buf, len(data), ctypes.byref(written), None) or (
            written.value != len(data)
        ):
            raise IdentityGitHubError("failed to write private Windows identity cache temp file")
        if not kernel.FlushFileBuffers(handle):
            raise IdentityGitHubError("failed to flush private Windows identity cache temp file")
        if advapi.SetSecurityInfo(
            handle, 1, _OWNER_SECURITY_INFORMATION, owner_sid_ptr, None, None, None,
        ) != 0:
            raise IdentityGitHubError("failed to pin Windows owner SID on open identity cache")
    finally:
        if handle != invalid_handle:
            kernel.CloseHandle(handle)
        kernel.LocalFree(owner_sid_ptr)
        kernel.LocalFree(descriptor)


def _canonicalize_windows_sid(value: str) -> str:
    """Resolve an SDDL SID alias (e.g. ``SY``, ``LA``) to its numeric SID on Windows."""
    if value.startswith("S-") or value == "OW":
        return value
    if os.name != "nt":
        return {"SY": "S-1-5-18"}.get(value, value)
    import ctypes
    from ctypes import wintypes as w

    advapi: Any = getattr(ctypes, "WinDLL")("advapi32", use_last_error=True)
    kernel: Any = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    advapi.ConvertStringSidToSidW.argtypes = [w.LPCWSTR, ctypes.POINTER(w.LPVOID)]
    advapi.ConvertStringSidToSidW.restype = w.BOOL
    advapi.ConvertSidToStringSidW.argtypes = [w.LPVOID, ctypes.POINTER(w.LPWSTR)]
    advapi.ConvertSidToStringSidW.restype = w.BOOL
    kernel.LocalFree.argtypes = [w.LPVOID]
    kernel.LocalFree.restype = w.LPVOID
    sid_ptr, text = w.LPVOID(), w.LPWSTR()
    if not advapi.ConvertStringSidToSidW(value, ctypes.byref(sid_ptr)):
        return value
    try:
        if not advapi.ConvertSidToStringSidW(sid_ptr, ctypes.byref(text)):
            return value
        try:
            return text.value or value
        finally:
            kernel.LocalFree(ctypes.cast(text, w.LPVOID))
    finally:
        kernel.LocalFree(sid_ptr)


def _verify_windows_private_sddl(
    raw: str, sid: str, *, resolve_sid: Any = None,
) -> None:
    resolver = resolve_sid if resolve_sid is not None else _canonicalize_windows_sid
    dacl_pos = raw.find("D:")
    if not raw.startswith("O:") or dacl_pos < 2:
        raise ValueError(
            "Windows identity cache requires TokenUser ownership and a protected DACL",
        )
    owner_sid = raw[2:dacl_pos]
    for marker in ("G:", "S:"):
        marker_pos = owner_sid.find(marker)
        if marker_pos >= 0:
            owner_sid = owner_sid[:marker_pos]
    dacl_sddl = raw[dacl_pos:]
    sacl_pos = dacl_sddl.find("S:")
    if sacl_pos >= 0:
        dacl_sddl = dacl_sddl[:sacl_pos]
    target_sid = resolver(sid)
    if resolver(owner_sid) != target_sid:
        raise ValueError("Windows identity cache owner SID does not match current user")
    match = re.fullmatch(r"D:P(?:AI|AR)*(\(.*)", dacl_sddl)
    if match is None:
        raise ValueError("Windows identity cache requires a protected DACL")
    aces = re.findall(r"\([^)]*\)", match.group(1))
    if "".join(aces) != match.group(1) or len(aces) != 2:
        raise ValueError("Windows identity cache requires an owner/SYSTEM-only protected DACL")
    principals: set[str] = set()
    for ace in aces:
        ace_match = re.fullmatch(r"\(A;;FA;;;([^)]+)\)", ace)
        if ace_match is None:
            raise ValueError("Windows identity cache requires an owner/SYSTEM-only protected DACL")
        trustee = ace_match.group(1)
        resolved = target_sid if trustee == "OW" else resolver(trustee)
        principals.add(resolved)
    if principals != {target_sid, "S-1-5-18"}:
        raise ValueError("Windows identity cache requires an owner/SYSTEM-only protected DACL")


def _verify_windows_private_handle(fd: int) -> None:
    """Verify Owner + protected DACL on an already-open Windows file descriptor (zero TOCTOU)."""
    import ctypes
    from ctypes import wintypes as w
    import importlib

    msvcrt: Any = importlib.import_module("msvcrt")

    advapi: Any = getattr(ctypes, "WinDLL")("advapi32", use_last_error=True)
    kernel: Any = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    advapi.GetSecurityInfo.argtypes = [
        w.HANDLE, w.DWORD, w.DWORD,
        ctypes.POINTER(w.LPVOID), ctypes.POINTER(w.LPVOID),
        ctypes.POINTER(w.LPVOID), ctypes.POINTER(w.LPVOID),
        ctypes.POINTER(w.LPVOID),
    ]
    advapi.GetSecurityInfo.restype = w.DWORD
    convert = advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW
    convert.argtypes = [
        w.LPVOID, w.DWORD, w.DWORD, ctypes.POINTER(w.LPWSTR), ctypes.POINTER(w.DWORD),
    ]
    convert.restype = w.BOOL
    kernel.LocalFree.argtypes = [w.LPVOID]
    kernel.LocalFree.restype = w.LPVOID
    info_flags = _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION
    descriptor, text = w.LPVOID(), w.LPWSTR()
    osf = getattr(msvcrt, "get_osfhandle")(fd)
    if advapi.GetSecurityInfo(
        osf, 1, info_flags, None, None, None, None, ctypes.byref(descriptor),
    ) != 0:
        raise ValueError("failed to read Windows identity cache handle security descriptor")
    try:
        if not convert(descriptor, 1, info_flags, ctypes.byref(text), None):
            raise ValueError("failed to format Windows identity cache security descriptor")
        try:
            _verify_windows_private_sddl(text.value or "", _windows_token_user_sid())
        finally:
            kernel.LocalFree(text)
    finally:
        kernel.LocalFree(descriptor)


def _verify_windows_private_file(path: Path) -> None:
    if _is_windows_reparse_or_link(path):
        raise ValueError("Windows identity cache cannot be a symlink or reparse point")
    with path.open("rb") as stream:
        _verify_windows_private_handle(stream.fileno())


def write_protected_cache(
    settings: dict[str, Any], active_kid: str, keys: dict[str, bytes],
) -> None:
    """Persist fetched keys into the local protected cache atomically."""
    validated = validate_settings(settings)
    encoded_keys: dict[str, str] = {}
    for kid, raw in sorted(keys.items()):
        if len(raw) != KEY_BYTES or not _KID_RE.fullmatch(kid):
            raise ValueError("invalid key material for cache")
        encoded_keys[kid] = base64.b64encode(raw).decode("ascii")
    payload = {
        "version": 1,
        "repo": validated["repo"],
        "path": validated["path"],
        "host": validated["host"],
        "fetched_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "active_kid": active_kid,
        "protected": "windows-acl" if os.name == "nt" else "posix-0600",
        "keys": encoded_keys,
    }
    encoded = (json.dumps(payload, sort_keys=True, indent=2) + "\n").encode("utf-8")
    target = cache_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".identity-github-cache-{secrets.token_hex(6)}.tmp"
    try:
        if os.name == "nt":
            _write_windows_private_temp_file(tmp, encoded)
        else:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(tmp, flags, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(tmp, 0o600)
        os.replace(tmp, target)
        if os.name == "nt":
            _protect_windows_private_file(target)
    finally:
        tmp.unlink(missing_ok=True)


def load_cached_github_keyring(
    settings: dict[str, Any] | None = None,
) -> tuple[str, dict[str, bytes]] | None:
    """Read the protected local key cache without touching the network."""
    try:
        selected = validate_settings(settings) if settings is not None else load_settings()
        if selected is None:
            return None
        target = cache_path()
        if target.is_symlink() or (os.name == "nt" and _is_windows_reparse_or_link(target)):
            raise ValueError("identity cache cannot be a symlink")
        with target.open("rb") as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("identity cache must be a regular file")
            if os.name != "nt" and (stat.S_IMODE(st.st_mode) & 0o077):
                raise ValueError("identity cache permissions must be owner-only (0600)")
            if st.st_size > MAX_CACHE_BYTES:
                raise ValueError("identity cache is oversized")
            raw_doc = stream.read(MAX_CACHE_BYTES + 1)
            if len(raw_doc) > MAX_CACHE_BYTES:
                raise ValueError("identity cache is oversized")
            doc = json.loads(raw_doc.decode("utf-8"))
            if (
                not isinstance(doc, dict)
                or doc.get("version") != 1
                or not isinstance(doc.get("repo"), str)
                or not isinstance(doc.get("host"), str)
                or doc["repo"].casefold() != selected["repo"].casefold()
                or doc.get("path") != selected["path"]
                or doc["host"].casefold() != selected["host"].casefold()
                or not isinstance(doc.get("active_kid"), str)
                or not isinstance(doc.get("keys"), dict)
                or doc["active_kid"] not in doc["keys"]
                or not 1 <= len(doc["keys"]) <= MAX_KEYS
            ):
                raise ValueError("identity cache does not match configured repository")
            protected = doc.get("protected")
            if os.name == "nt":
                if protected == "windows-acl":
                    _verify_windows_private_handle(stream.fileno())
                elif protected != "dpapi":
                    raise ValueError("Windows identity cache has unsupported protection mode")
            elif protected != "posix-0600":
                raise ValueError("POSIX identity cache has unexpected protection mode")
        keys: dict[str, bytes] = {}
        for kid, b64 in doc["keys"].items():
            if not isinstance(kid, str) or not _KID_RE.fullmatch(kid):
                raise ValueError("invalid cached key id")
            raw = base64.b64decode(b64, validate=True)
            unwrapped = _dpapi_unprotect(raw) if protected == "dpapi" else raw
            if len(unwrapped) != KEY_BYTES:
                raise ValueError("cached key length invalid")
            keys[kid] = unwrapped
        return doc["active_kid"], keys
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, binascii.Error, IdentityGitHubError):
        log.warning(
            "Encrypted PR attribution omitted: GitHub identity cache is unavailable or invalid; "
            "run `agent-worktrees identity-github refresh`."
        )
        return None


def ordered_keys(active_kid: str, keys: dict[str, bytes]) -> tuple[bytes, ...]:
    """Return active key first followed by historical keys in deterministic order."""
    ordered = [keys[active_kid]]
    for kid in sorted(keys):
        if kid != active_kid:
            ordered.append(keys[kid])
    return tuple(ordered)


# ── Scoped GitHub API transport ───────────────────────────────────────────


def _github_env(repo: str, host: str) -> dict[str, str]:
    """Resolve the repository-scoped GitHub auth environment (fail-closed)."""
    env = os.environ.copy()
    remote_url = f"https://{host}/{repo}"
    expected = repo_accounts.account_for_remote(remote_url)
    if expected:
        res = run_cli(["gh", "auth", "token", "--hostname", host, "--user", expected])
        token = res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else None
        if not token:
            raise IdentityGitHubError(
                f"GitHub credential unavailable for selected account {expected!r} on {host!r}; "
                "refusing ambient authentication."
            )
        for var in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
            env[var] = token
    return env


def _gh_api_json(
    host: str, endpoint: str, *, env: dict[str, str],
    method: str = "GET", payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any] | None]:
    argv = ["gh", "api", "--hostname", host, "-X", method, endpoint]
    input_bytes: str | None = None
    if payload is not None:
        argv.extend(["--input", "-"])
        input_bytes = json.dumps(payload)
    try:
        proc = subprocess.run(
            argv, input=input_bytes, capture_output=True, text=True,
            encoding="utf-8", errors="replace", env=env, timeout=30,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise IdentityGitHubError("GitHub API call failed or timed out") from exc
    if proc.returncode != 0:
        # Distinguish clean 404 from other errors without leaking raw auth headers.
        combined = f"{proc.stdout}\n{proc.stderr}"
        if "HTTP 404" in combined or '"status":"404"' in combined or '"status": "404"' in combined:
            return 404, None
        if "HTTP 422" in combined or '"status":"422"' in combined:
            return 422, None
        raise IdentityGitHubError("GitHub API request failed; check scoped account access to the private repository")
    try:
        parsed = json.loads(proc.stdout)
    except (ValueError, TypeError) as exc:
        raise IdentityGitHubError("GitHub API returned malformed JSON") from exc
    return 200, parsed if isinstance(parsed, dict) else None


def verify_private_repo(
    repo: str, host: str = DEFAULT_HOST, *, env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Confirm the configured repository exists and is strictly ``private: true``."""
    repo = validate_repo(repo)
    host = validate_host(host)
    call_env = env if env is not None else _github_env(repo, host)
    status, data = _gh_api_json(host, f"repos/{quote(repo, safe='/')}", env=call_env)
    if status == 404 or not isinstance(data, dict):
        raise IdentityGitHubError(
            f"Private key repository {repo!r} was not found or is inaccessible under the scoped GitHub account."
        )
    if data.get("private") is not True:
        raise IdentityGitHubError(
            f"Refusing to use {repo!r} as an identity key carrier: repository is not private."
        )
    full_name = data.get("full_name")
    if not isinstance(full_name, str) or full_name.casefold() != repo.casefold():
        raise IdentityGitHubError("GitHub repository metadata does not match the configured owner/repo.")
    return data


def fetch_repo_keyring(
    repo: str, path: str = DEFAULT_KEY_PATH, host: str = DEFAULT_HOST,
    *, env: dict[str, str] | None = None,
) -> tuple[str, dict[str, bytes], str] | None:
    """Verify privacy, then fetch ``(active_kid, keys, blob_sha)`` or ``None`` on clean 404."""
    repo = validate_repo(repo)
    path = validate_key_path(path)
    host = validate_host(host)
    call_env = env if env is not None else _github_env(repo, host)
    verify_private_repo(repo, host, env=call_env)
    endpoint = f"repos/{quote(repo, safe='/')}/contents/{quote(path, safe='/')}"
    status, data = _gh_api_json(host, endpoint, env=call_env)
    if status == 404:
        return None
    if not isinstance(data, dict) or data.get("type") != "file" or data.get("encoding") != "base64":
        raise IdentityGitHubError("Remote identity key entry is not a valid base64 file.")
    content_b64 = data.get("content")
    sha = data.get("sha")
    if not isinstance(content_b64, str) or not isinstance(sha, str) or not sha:
        raise IdentityGitHubError("Remote identity key response is missing content or blob SHA.")
    try:
        raw = base64.b64decode(content_b64.encode("ascii"))
        active_kid, keys = parse_keyring_bytes(raw)
    except (ValueError, binascii.Error, UnicodeError) as exc:
        raise IdentityGitHubError("Remote identity keyring is malformed; refusing to overwrite.") from exc
    return active_kid, keys, sha


def put_repo_keyring(
    repo: str, path: str, host: str, active_kid: str, keys: dict[str, bytes],
    *, sha: str | None = None, message: str, env: dict[str, str] | None = None,
) -> None:
    """Write keyring to a verified private repo (create-only when ``sha is None``)."""
    repo = validate_repo(repo)
    path = validate_key_path(path)
    host = validate_host(host)
    call_env = env if env is not None else _github_env(repo, host)
    verify_private_repo(repo, host, env=call_env)
    content = serialize_keyring(active_kid, keys)
    body: dict[str, str] = {
        "message": message,
        "content": base64.b64encode(content).decode("ascii"),
    }
    if sha is not None:
        body["sha"] = sha
    endpoint = f"repos/{quote(repo, safe='/')}/contents/{quote(path, safe='/')}"
    status, _ = _gh_api_json(host, endpoint, env=call_env, method="PUT", payload=body)
    if status == 422:
        raise IdentityGitHubError(
            "Concurrent identity keyring update detected (HTTP 422); refresh and retry without overwriting."
        )
    if status != 200:
        raise IdentityGitHubError("Failed to write identity keyring to private GitHub repository.")


def _verify_candidate_key(key: bytes) -> None:
    """Verify encrypt/decrypt roundtrip on a candidate key BEFORE activating it."""
    from . import identity_marker

    probe = identity_marker.build_identity_payload(worktree_id="identity-readiness", machine="fixture")
    token = identity_marker.encrypt_identity_payload(probe, key=key, require_key=True)
    if not token:
        raise IdentityGitHubError("Candidate GitHub identity key failed encryption verification.")
    decoded = identity_marker.decrypt_identity_payload(token, key=key)
    if decoded != probe:
        raise IdentityGitHubError("Candidate GitHub identity key failed roundtrip verification.")


def setup_github_identity(
    repo: str, *, path: str = DEFAULT_KEY_PATH, host: str = DEFAULT_HOST,
    require_encrypted: bool | None = None, initialize: bool = False,
    confirm_first_owner: bool = False,
) -> dict[str, Any]:
    """Configure, fetch (or create-only initialize), verify, and cache a private-repo keyring."""
    if initialize != confirm_first_owner:
        raise IdentityGitHubError(
            "First-owner initialization requires both --initialize and --confirm-first-owner."
        )
    if require_encrypted is None:
        try:
            existing_settings = load_settings()
            effective_require = bool(existing_settings and existing_settings.get("require_encrypted"))
        except (OSError, ValueError):
            # Fail closed during recovery from a malformed/unreadable policy file
            # unless the caller explicitly passed --no-require-encrypted.
            effective_require = True
    else:
        effective_require = require_encrypted
    settings = validate_settings({
        "version": 1,
        "repo": repo,
        "path": path,
        "host": host,
        "require_encrypted": effective_require,
    })
    env = _github_env(settings["repo"], settings["host"])
    fetched = fetch_repo_keyring(settings["repo"], settings["path"], settings["host"], env=env)
    if fetched is not None:
        active_kid, keys, _ = fetched
        action = "reused"
    else:
        if not initialize:
            raise IdentityGitHubError(
                f"No identity keyring exists at {settings['repo']}:{settings['path']}. "
                "If this is the first owner machine, re-run with --initialize --confirm-first-owner."
            )
        active_kid = new_key_id()
        keys = {active_kid: secrets.token_bytes(KEY_BYTES)}
        _verify_candidate_key(keys[active_kid])
        put_repo_keyring(
            settings["repo"], settings["path"], settings["host"],
            active_kid, keys, sha=None,
            message="Initialize shared PR attribution identity keyring",
            env=env,
        )
        action = "created"
    _verify_candidate_key(keys[active_kid])
    write_protected_cache(settings, active_kid, keys)
    save_settings(settings)
    return {
        "version": 1,
        "configured": True,
        "ready": True,
        "key": action,
        "active_kid": active_kid,
        "key_count": len(keys),
        "repo": settings["repo"],
        "path": settings["path"],
        "host": settings["host"],
        "require_encrypted": settings["require_encrypted"],
    }


def refresh_github_identity() -> dict[str, Any]:
    """Refresh the protected local cache from the configured private GitHub repo."""
    settings = load_settings()
    if settings is None:
        raise IdentityGitHubError("No GitHub identity source is configured; run identity-github setup first.")
    fetched = fetch_repo_keyring(settings["repo"], settings["path"], settings["host"])
    if fetched is None:
        raise IdentityGitHubError(
            f"Configured identity keyring {settings['repo']}:{settings['path']} is missing."
        )
    active_kid, keys, _ = fetched
    _verify_candidate_key(keys[active_kid])
    write_protected_cache(settings, active_kid, keys)
    return {
        "version": 1,
        "ready": True,
        "active_kid": active_kid,
        "key_count": len(keys),
        "repo": settings["repo"],
        "path": settings["path"],
    }


def rotate_github_identity() -> dict[str, Any]:
    """Add a new active key while retaining all previous keys for decrypting old PRs."""
    settings = load_settings()
    if settings is None:
        raise IdentityGitHubError("No GitHub identity source is configured; run identity-github setup first.")
    env = _github_env(settings["repo"], settings["host"])
    fetched = fetch_repo_keyring(settings["repo"], settings["path"], settings["host"], env=env)
    if fetched is None:
        raise IdentityGitHubError(
            f"Configured identity keyring {settings['repo']}:{settings['path']} is missing; refusing to rotate."
        )
    _, existing_keys, sha = fetched
    if len(existing_keys) >= MAX_KEYS:
        raise IdentityGitHubError(f"Keyring already holds the maximum {MAX_KEYS} keys.")
    kid = new_key_id()
    while kid in existing_keys:
        kid = new_key_id()
    new_key = secrets.token_bytes(KEY_BYTES)
    _verify_candidate_key(new_key)
    updated_keys = {**existing_keys, kid: new_key}
    put_repo_keyring(
        settings["repo"], settings["path"], settings["host"],
        kid, updated_keys, sha=sha,
        message=f"Rotate shared PR attribution identity key ({kid})",
        env=env,
    )
    write_protected_cache(settings, kid, updated_keys)
    return {
        "version": 1,
        "ready": True,
        "rotated": True,
        "active_kid": kid,
        "key_count": len(updated_keys),
        "repo": settings["repo"],
        "path": settings["path"],
    }
