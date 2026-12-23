"""Owner-private, create-only local OpenSSH files; no Vault or network effects."""

from __future__ import annotations

import ctypes
from contextlib import contextmanager
from collections.abc import Iterator, Sequence
import hashlib
import os
import re
import stat
import time
import uuid
from pathlib import Path
from typing import Any, cast

_SDDL_RE = re.compile(r"\AO:([A-Za-z0-9-]+)D:([A-Z]*)(.*)\Z")
_ACE_RE = re.compile(r"\(([^()]*)\)")
_DACL_FLAG_TOKENS = ("AR", "AI", "P")
_ACE_FLAG_TOKENS = frozenset({"CI", "OI", "NP", "IO", "ID", "SA", "FA"})
_AceTuple = tuple[str, frozenset[str], str, str, str, str]
_ParsedSddl = tuple[str, frozenset[str], frozenset[_AceTuple]]


class SecurityDescriptorError(PermissionError):
    """Windows security descriptor does not satisfy the owner-private policy."""


class SecurityDescriptorUnavailableError(OSError):
    """Windows security descriptor could not be queried for the target path."""


def _parse_dacl_flags(text: str) -> frozenset[str] | None:
    flags: set[str] = set()
    position = 0
    while position < len(text):
        for token in _DACL_FLAG_TOKENS:
            if text.startswith(token, position):
                flags.add(token)
                position += len(token)
                break
        else:
            return None
    return frozenset(flags)


def _parse_ace_flags(text: str) -> frozenset[str] | None:
    if len(text) % 2:
        return None
    tokens = [text[index:index + 2] for index in range(0, len(text), 2)]
    if any(token not in _ACE_FLAG_TOKENS for token in tokens):
        return None
    return frozenset(tokens)


def _parse_sddl(text: str) -> _ParsedSddl | None:
    matched = _SDDL_RE.match(text)
    if matched is None:
        return None
    owner, dacl_flags_text, aces_text = matched.groups()
    dacl_flags = _parse_dacl_flags(dacl_flags_text)
    if dacl_flags is None:
        return None
    aces: set[_AceTuple] = set()
    position = 0
    while position < len(aces_text):
        ace_match = _ACE_RE.match(aces_text, position)
        if ace_match is None:
            return None
        position = ace_match.end()
        parts = ace_match.group(1).split(";")
        if len(parts) != 6:
            return None
        ace_type, ace_flags_text, rights, obj_guid, inherit_guid, account_sid = parts
        if not ace_type or not rights or not account_sid:
            return None
        ace_flags = _parse_ace_flags(ace_flags_text)
        if ace_flags is None:
            return None
        aces.add((ace_type, ace_flags, rights, obj_guid, inherit_guid, account_sid))
    return owner, dacl_flags, frozenset(aces)


def _descriptors_match(actual: str, expected: str) -> bool:
    """Compare Win32-canonicalized SDDL strings semantically.

    Requires matching owner, protected DACL (``P``), only benign ``AI``
    control-flag variation, and the exact expected set of allow ACEs
    regardless of ACE order.
    """
    parsed_actual = _parse_sddl(actual)
    parsed_expected = _parse_sddl(expected)
    if parsed_actual is None or parsed_expected is None:
        return False
    actual_owner, actual_flags, actual_aces = parsed_actual
    expected_owner, expected_flags, expected_aces = parsed_expected
    if actual_owner != expected_owner:
        return False
    if "P" not in expected_flags or not (expected_flags <= actual_flags <= (expected_flags | {"AI"})):
        return False
    if not expected_aces or any(ace[0] != "A" for ace in expected_aces):
        return False
    return actual_aces == expected_aces


def _win_last_error() -> int:
    return int(getattr(ctypes, "get_last_error")())


def _win_error(code: int) -> OSError:
    return cast(OSError, getattr(ctypes, "WinError")(code))


class WindowsSecurity:
    """Create native objects with their final owner/DACL, before any secret write."""

    def __init__(self) -> None:
        from ctypes import wintypes as w

        class Attributes(ctypes.Structure):
            _fields_ = [("length", w.DWORD), ("descriptor", w.LPVOID), ("inherit", w.BOOL)]

        self.attributes_type = Attributes
        win_dll = getattr(ctypes, "WinDLL")
        self.security: Any = win_dll("advapi32", use_last_error=True)
        self.kernel: Any = win_dll("kernel32", use_last_error=True)
        signatures: dict[str, tuple[Sequence[Any], Any]] = {
            "OpenProcessToken": ([w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)], w.BOOL),
            "GetTokenInformation": (
                [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD)], w.BOOL,
            ),
            "ConvertSidToStringSidW": ([w.LPVOID, ctypes.POINTER(w.LPWSTR)], w.BOOL),
            "ConvertStringSecurityDescriptorToSecurityDescriptorW": (
                [w.LPCWSTR, w.DWORD, ctypes.POINTER(w.LPVOID), w.LPVOID], w.BOOL,
            ),
            "GetFileSecurityW": (
                [w.LPCWSTR, w.DWORD, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD)], w.BOOL,
            ),
            "ConvertSecurityDescriptorToStringSecurityDescriptorW": (
                [w.LPVOID, w.DWORD, w.DWORD, ctypes.POINTER(w.LPWSTR), w.LPVOID], w.BOOL,
            ),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self.security, name)
            function.argtypes, function.restype = list(arguments), result
        kernel_signatures: tuple[tuple[str, Sequence[Any], Any], ...] = (
            ("GetCurrentProcess", [], w.HANDLE),
            ("CloseHandle", [w.HANDLE], w.BOOL),
            ("LocalFree", [w.LPVOID], w.LPVOID),
            ("CreateDirectoryW", [w.LPCWSTR, ctypes.POINTER(Attributes)], w.BOOL),
            ("CreateFileW", [
                w.LPCWSTR, w.DWORD, w.DWORD, ctypes.POINTER(Attributes),
                w.DWORD, w.DWORD, w.HANDLE,
            ], w.HANDLE),
            ("MoveFileExW", [w.LPCWSTR, w.LPCWSTR, w.DWORD], w.BOOL),
            ("CreateMutexW", [ctypes.POINTER(Attributes), w.BOOL, w.LPCWSTR], w.HANDLE),
            ("WaitForSingleObject", [w.HANDLE, w.DWORD], w.DWORD),
            ("ReleaseMutex", [w.HANDLE], w.BOOL),
        )
        for name, arguments, result in kernel_signatures:
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = list(arguments), result
        token = w.HANDLE()
        self.checked(self.security.OpenProcessToken(
            self.kernel.GetCurrentProcess(), 8, ctypes.byref(token),
        ))
        try:
            size = w.DWORD()
            self.security.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
            if _win_last_error() != 122 or not size.value:
                raise OSError("Cannot determine the SSH key account")
            user = ctypes.create_string_buffer(size.value)
            self.checked(self.security.GetTokenInformation(
                token, 1, user, size, ctypes.byref(size),
            ))
            sid = ctypes.cast(user, ctypes.POINTER(w.LPVOID))[0]
            text = w.LPWSTR()
            self.checked(self.security.ConvertSidToStringSidW(sid, ctypes.byref(text)))
            try:
                if text.value is None:
                    raise OSError("Cannot determine the SSH key account")
                self.sid: str = text.value
            finally:
                self.kernel.LocalFree(text)
        finally:
            self.kernel.CloseHandle(token)

    @staticmethod
    def checked(ok: Any) -> None:
        if not ok:
            raise _win_error(_win_last_error())

    def descriptor(self, directory: bool) -> str:
        flags = "OICI" if directory else ""
        return f"O:{self.sid}D:P(A;{flags};FA;;;{self.sid})(A;{flags};FA;;;SY)"

    def _descriptor_text(self, descriptor: Any) -> str:
        from ctypes import wintypes as w

        text = w.LPWSTR()
        self.checked(self.security.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, 5, ctypes.byref(text), None,
        ))
        try:
            if text.value is None:
                raise SecurityDescriptorUnavailableError("SSH key security descriptor unavailable")
            return text.value
        finally:
            self.kernel.LocalFree(text)

    def create(self, path: Path, *, directory: bool) -> int | None:
        from ctypes import wintypes as w

        descriptor = w.LPVOID()
        self.checked(self.security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            self.descriptor(directory), 1, ctypes.byref(descriptor), None,
        ))
        try:
            attributes = self.attributes_type(
                ctypes.sizeof(self.attributes_type), descriptor, False,
            )
            if directory:
                if not self.kernel.CreateDirectoryW(str(path), ctypes.byref(attributes)):
                    error = _win_last_error()
                    if error != 183:
                        raise _win_error(error)
                return None
            handle = self.kernel.CreateFileW(
                str(path), 0x40000000, 1, ctypes.byref(attributes), 1, 0x80, None,
            )
            if handle == ctypes.c_void_p(-1).value:
                raise _win_error(_win_last_error())
            import msvcrt

            try:
                open_osfhandle = getattr(msvcrt, "open_osfhandle")
                return int(open_osfhandle(handle, os.O_WRONLY | getattr(os, "O_BINARY", 0)))
            except OSError:
                self.kernel.CloseHandle(handle)
                raise
        finally:
            self.kernel.LocalFree(descriptor)

    def require(self, path: Path, *, directory: bool) -> None:
        from ctypes import wintypes as w

        size = w.DWORD()
        self.security.GetFileSecurityW(str(path), 5, None, 0, ctypes.byref(size))
        if _win_last_error() != 122 or not size.value:
            raise SecurityDescriptorUnavailableError("SSH key security descriptor unavailable")
        descriptor = ctypes.create_string_buffer(size.value)
        if not self.security.GetFileSecurityW(
            str(path), 5, descriptor, size, ctypes.byref(size),
        ):
            raise SecurityDescriptorUnavailableError("SSH key security descriptor unavailable")
        expected = w.LPVOID()
        self.checked(self.security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            self.descriptor(directory), 1, ctypes.byref(expected), None,
        ))
        try:
            if not _descriptors_match(
                self._descriptor_text(descriptor), self._descriptor_text(expected),
            ):
                raise SecurityDescriptorError("SSH key location is not owner-private")
        finally:
            self.kernel.LocalFree(expected)

    def publish(self, source: Path, target: Path) -> None:
        # WRITE_THROUGH, deliberately without REPLACE_EXISTING.
        if not self.kernel.MoveFileExW(str(source), str(target), 8):
            error = _win_last_error()
            if error in (80, 183):
                raise FileExistsError("SSH key destination already exists")
            raise _win_error(error)

    @contextmanager
    def publication_lock(self, directory: Path) -> Iterator[None]:
        from ctypes import wintypes as w

        info = _ordinary(directory, directory=True)
        identity = f"{self.sid}\n{info.st_dev}:{info.st_ino}"
        name = "Global\\agent-vault-ssh-key-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()
        descriptor = w.LPVOID()
        self.checked(self.security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            self.descriptor(False), 1, ctypes.byref(descriptor), None,
        ))
        try:
            attributes = self.attributes_type(ctypes.sizeof(self.attributes_type), descriptor, False)
            handle = self.kernel.CreateMutexW(ctypes.byref(attributes), False, name)
            self.checked(handle)
        finally:
            self.kernel.LocalFree(descriptor)
        try:
            result = self.kernel.WaitForSingleObject(handle, 5000)
            if result == 258:
                raise TimeoutError("SSH key directory is busy")
            if result not in (0, 128):
                raise _win_error(_win_last_error())
            try:
                yield
            finally:
                self.checked(self.kernel.ReleaseMutex(handle))
        finally:
            self.kernel.CloseHandle(handle)


def _ordinary(path: Path, *, directory: bool) -> os.stat_result:
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    if (
        not expected(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & reparse_flag
        or (not directory and info.st_nlink != 1)
    ):
        raise PermissionError("SSH key location must not be a link or special file")
    return info


def _require(path: Path, windows: WindowsSecurity | None, *, directory: bool) -> os.stat_result:
    info = _ordinary(path, directory=directory)
    if windows:
        windows.require(path, directory=directory)
    elif (
        info.st_uid != int(getattr(os, "getuid")())
        or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)
    ):
        raise PermissionError("SSH key location is not owner-private")
    return info


def _read(path: Path, windows: WindowsSecurity | None) -> bytes:
    before = _require(path, windows, directory=False)
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(descriptor, "rb") as handle:
        opened = os.fstat(handle.fileno())
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise PermissionError("SSH key location changed while opening")
        value = handle.read(16385)
    after = _require(path, windows, directory=False)
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
    if any(getattr(before, field) != getattr(after, field) for field in fields) or len(value) > 16384:
        raise PermissionError("SSH key file changed or exceeds its size limit")
    return value


def _sync(directory: Path) -> None:
    if os.name != "nt":
        descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _write(directory: Path, target: Path, value: bytes, windows: WindowsSecurity | None) -> None:
    temporary = directory / (".ssh-key-" + uuid.uuid4().hex + ".tmp")
    descriptor = (
        windows.create(temporary, directory=False) if windows
        else os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    )
    if descriptor is None:
        raise OSError("SSH key temporary file could not be opened")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            _require(temporary, windows, directory=False)
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        _require(directory, windows, directory=True)
        try:
            if windows:
                windows.publish(temporary, target)
            else:
                os.link(temporary, target, follow_symlinks=False)
                temporary.unlink()
        except FileExistsError:
            if _read(target, windows) != value:
                raise FileExistsError("SSH key destination contains a different key") from None
        _sync(directory)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _publication_lock(
    directory: Path, windows: WindowsSecurity | None = None,
) -> Iterator[None]:
    if os.name == "nt":
        with (windows or WindowsSecurity()).publication_lock(directory):
            yield
        return
    import fcntl

    descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        deadline = time.monotonic() + 5.0
        while True:
            try:
                getattr(fcntl, "flock")(
                    descriptor, getattr(fcntl, "LOCK_EX") | getattr(fcntl, "LOCK_NB"),
                )
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("SSH key directory is busy") from None
                time.sleep(0.01)
        yield
    finally:
        os.close(descriptor)


def install(directory: Path, private: bytes, public: bytes) -> dict[str, str]:
    """Publish canonical files exclusively; matching partial pairs may be completed."""
    directory = Path(os.path.abspath(directory.expanduser()))
    windows = WindowsSecurity() if os.name == "nt" else None
    for parent in reversed(directory.parents):
        _ordinary(parent, directory=True)
        if os.name != "nt":
            info = parent.lstat()
            if info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
                raise PermissionError("SSH key ancestor permits untrusted replacement")
    if windows:
        windows.create(directory, directory=True)
    else:
        directory.mkdir(mode=0o700, exist_ok=True)
    _require(directory, windows, directory=True)
    with _publication_lock(directory, windows):
        return _install_pair(directory, private, public, windows)


def _install_pair(
    directory: Path, private: bytes, public: bytes, windows: WindowsSecurity | None,
) -> dict[str, str]:
    files = {
        directory / "id_ed25519": private,
        directory / "id_ed25519.pub": public,
    }
    present = {}
    for path, value in files.items():
        present[path] = os.path.lexists(path)
        if present[path] and _read(path, windows) != value:
            raise FileExistsError("SSH key destination contains a different key")
    for path, value in files.items():
        _require(directory, windows, directory=True)
        if not present[path]:
            _write(directory, path, value, windows)
    _sync(directory)
    _sync(directory.parent)
    for path, value in files.items():
        if _read(path, windows) != value:
            raise OSError("SSH key publication could not be confirmed")
    return {
        "status": "reused" if all(present.values()) else "recovered" if any(present.values()) else "installed",
        "private_key_path": str(directory / "id_ed25519"),
        "public_key_path": str(directory / "id_ed25519.pub"),
    }
