"""Owned SHA-256 state for observed archive bytes, with Windows CNG support."""
from __future__ import annotations

import hashlib
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    import ctypes


class Digest(Protocol):
    def update(self, block: bytes) -> None: ...

    def digest(self) -> bytes: ...


class _BCrypt:
    dll: object

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise OSError("Windows SHA-256 is unavailable on this platform")
        import ctypes

        self.dll = ctypes.WinDLL("bcrypt.dll", winmode=0x800)
        handle, ulong = ctypes.c_void_p, ctypes.c_ulong
        pointer = ctypes.POINTER(handle)
        declarations = {
            "BCryptOpenAlgorithmProvider": (pointer, ctypes.c_wchar_p, ctypes.c_wchar_p, ulong),
            "BCryptCreateHash": (handle, pointer, handle, ulong, handle, ulong, ulong),
            "BCryptHashData": (handle, ctypes.c_char_p, ulong, ulong),
            "BCryptDuplicateHash": (handle, pointer, handle, ulong, ulong),
            "BCryptFinishHash": (handle, handle, ulong, ulong),
            "BCryptDestroyHash": (handle,),
            "BCryptCloseAlgorithmProvider": (handle, ulong),
        }
        for name, arguments in declarations.items():
            function = getattr(self.dll, name)
            function.argtypes = arguments
            function.restype = ctypes.c_long

    def call(self, name: str, *arguments: object) -> None:
        status = int(getattr(self.dll, name)(*arguments))
        if status != 0:
            raise OSError(f"{name} failed with NTSTATUS 0x{status & 0xFFFFFFFF:08x}")

    def open(self) -> int:
        import ctypes

        handle = ctypes.c_void_p()
        self.call("BCryptOpenAlgorithmProvider", ctypes.byref(handle), "SHA256", None, 0)
        return self._value(handle)

    def create(self, algorithm: int) -> int:
        import ctypes

        handle = ctypes.c_void_p()
        self.call("BCryptCreateHash", algorithm, ctypes.byref(handle), None, 0, None, 0, 0)
        return self._value(handle)

    def duplicate(self, source: int) -> int:
        import ctypes

        handle = ctypes.c_void_p()
        self.call("BCryptDuplicateHash", source, ctypes.byref(handle), None, 0, 0)
        return self._value(handle)

    @staticmethod
    def _value(handle: ctypes.c_void_p) -> int:
        if handle.value is None:
            raise OSError("Windows SHA-256 returned an empty handle")
        return handle.value

    def destroy(self, handle: int) -> None:
        self.call("BCryptDestroyHash", handle)

    def close(self, handle: int) -> None:
        self.call("BCryptCloseAlgorithmProvider", handle, 0)

    def finish(self, handle: int) -> bytes:
        import ctypes

        output = (ctypes.c_ubyte * 32)()
        self.call("BCryptFinishHash", handle, output, len(output), 0)
        return bytes(output)


class _WindowsSHA256:
    def __init__(self, check: Callable[[], object]) -> None:
        self._api = _BCrypt()
        self._check = check
        self._algorithm: int | None = None
        self._handle: int | None = None
        self._duplicates: set[int] = set()
        self._closing = False
        try:
            check()
            self._algorithm = self._api.open()
            check()
            self._handle = self._api.create(self._algorithm)
        except BaseException as error:
            self.close(error)
            raise

    def _active(self) -> int:
        if self._closing or self._handle is None:
            raise ValueError("Windows SHA-256 state is closed")
        self._check()
        return self._handle

    def update(self, block: bytes) -> None:
        handle = self._active()
        if len(block) > 0xFFFFFFFF:
            raise ValueError("Windows SHA-256 block exceeds ULONG length")
        if block:
            self._api.call("BCryptHashData", handle, block, len(block), 0)

    def digest(self) -> bytes:
        handle = self._active()
        duplicate = self._api.duplicate(handle)
        self._duplicates.add(duplicate)
        primary: BaseException | None = None
        try:
            self._check()
            return self._api.finish(duplicate)
        except BaseException as error:
            primary = error
            raise
        finally:
            try:
                self._api.destroy(duplicate)
                self._duplicates.remove(duplicate)
            except BaseException as error:
                if primary is None:
                    raise
                _note_cleanup(primary, error)

    def close(self, primary: BaseException | None = None) -> None:
        # Release native ownership even when the work deadline has expired.
        self._closing = True
        errors: list[BaseException] = []
        handles = tuple(self._duplicates)
        if self._handle is not None:
            handles += (self._handle,)
        for handle in handles:
            try:
                self._api.destroy(handle)
                self._duplicates.discard(handle)
                if handle == self._handle:
                    self._handle = None
            except BaseException as error:  # noqa: BLE001 - settle every owned handle before raising
                errors.append(error)
        if not self._duplicates and self._handle is None and self._algorithm is not None:
            try:
                self._api.close(self._algorithm)
                self._algorithm = None
            except BaseException as error:  # noqa: BLE001 - preserve the original failure
                errors.append(error)
        if errors:
            target = primary if primary is not None else errors[0]
            for failure in errors:
                if failure is not target:
                    _note_cleanup(target, failure)
            if primary is None:
                raise target


def _note_cleanup(primary: BaseException, failure: BaseException) -> None:
    previous = getattr(primary, "__notes__", [])
    notes = [str(note) for note in previous] if isinstance(previous, list) else []
    notes.append(f"SHA-256 cleanup failed: {failure}")
    # Python 3.10 lacks add_note; retain secondary failures on the primary.
    primary.__dict__["__notes__"] = notes


@contextmanager
def sha256(check: Callable[[], object]) -> Iterator[Digest]:
    check()
    if sys.platform != "win32":
        yield hashlib.sha256()
        return
    digest = _WindowsSHA256(check)
    primary: BaseException | None = None
    try:
        yield digest
    except BaseException as error:
        primary = error
        raise
    finally:
        digest.close(primary)
