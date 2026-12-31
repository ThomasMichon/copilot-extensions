"""Bounded-memory discovery of generated project commands in the user bin.

The user bin is shared with arbitrary foreign programs, some of them hundreds
of megabytes large. Discovery therefore never loads a whole unknown file:
candidates are classified from metadata and a short magic-number prefix
first, only small regular files are read at all, and hashes are computed in
fixed-size chunks. Discovery only nominates command names; retirement keeps
its own receipt and ownership gates, so a false nomination never deletes a
foreign file.
"""

from __future__ import annotations

import hashlib
import os
import platform
import stat
from pathlib import Path

from . import config as cfg
from . import project_command_templates as templates

# Generated launchers (current and historical) are well under 4 KiB. Anything
# larger cannot be one of ours and is never read.
MAX_STUB_BYTES = 64 * 1024
# Receipts hold stub hashes and, mid-transaction, base64 copies of a few
# launchers; a larger one is not trusted for discovery and falls through to
# the other recognition tiers instead of being loaded.
MAX_RECEIPT_BYTES = 1024 * 1024
_CHUNK_BYTES = 64 * 1024
_EXECUTABLE_MAGIC = (
    b"\x7fELF",  # ELF
    b"MZ",  # PE / DOS
    b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf",  # Mach-O, big-endian
    b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe",  # Mach-O, little-endian
    b"\xca\xfe\xba\xbe",  # Mach-O universal
)
_FAMILIES = ("current", "traced", "ambient")


def file_sha256(path: Path) -> str:
    """Return the SHA-256 of ``path``, streamed in fixed-size chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


_READ_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_BINARY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
)


def read_regular_bounded(path: Path, limit: int) -> bytes | None:
    """Return up to ``limit`` bytes of a regular, unlinked file, else None.

    The open never follows a final symlink or blocks on a FIFO, and the read is
    capped, so a non-regular or oversized file is rejected without loading it.
    ``OSError`` (including a missing file) propagates to the caller.
    """
    with os.fdopen(os.open(path, _READ_FLAGS), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return None
        data = stream.read(limit + 1)
    return data if len(data) <= limit else None


def read_candidate(path: Path) -> bytes | None:
    """Return the bytes of a file that could be a generated command, else None.

    Symlinks, non-regular files, oversized files and native executables are
    rejected before any content beyond the magic prefix is read; the read
    itself is capped so a file growing after ``lstat`` cannot defeat the bound.
    """
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_STUB_BYTES:
            return None
        with os.fdopen(os.open(path, _READ_FLAGS), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            head = stream.read(4)
            if head.startswith(_EXECUTABLE_MAGIC):
                return None
            data = head + stream.read(MAX_STUB_BYTES + 1 - len(head))
    except OSError:
        return None
    return data if len(data) <= MAX_STUB_BYTES else None


def _matches_receipt(name: str, path: Path, data: bytes) -> bool:
    from . import installer as inst

    try:
        receipt = inst._read_receipt(name, max_bytes=MAX_RECEIPT_BYTES)
    except inst.BinstubOwnershipError:
        return False
    expected = inst._stub_hash(receipt, path) if receipt else None
    return expected is not None and hashlib.sha256(data).hexdigest() == expected


def _matches_rendered(name: str, path: Path, data: bytes, windows: bool) -> bool:
    from . import installer as inst

    try:
        payload = inst._payload_root()
    except inst.BinstubOwnershipError:
        return False
    key = inst._stub_key(path.name)
    for family in _FAMILIES:
        for user_bin in (None, inst.local_bin()) if family == "current" else (None,):
            rendered = templates.render(
                name, payload, windows=windows, family=family, user_bin=user_bin
            )
            for file_name, content in rendered.items():
                if inst._stub_key(file_name) == key and templates.matches(data, content):
                    return True
    return False


def discover() -> dict[str, list[Path]]:
    """Map ``project -> [paths]`` for generated project commands in the user bin.

    A small candidate is ours when its streamed receipt hash matches, when it
    equals a freshly rendered launcher family, or -- for legacy launchers
    pinned to an older payload, which cannot be re-rendered -- when its
    bounded contents carry a project-launcher signature.
    """
    from . import installer as inst

    lb = inst.local_bin()
    if not lb.is_dir():
        return {}
    windows = platform.system() == "Windows"
    found: dict[str, list[Path]] = {}
    for path in lb.iterdir():
        if windows and path.suffix.lower() not in (".cmd", ".ps1"):
            continue
        name = path.stem if windows else path.name
        if not cfg._PROJECT_NAME_RE.fullmatch(name) or inst.is_reserved_project_command(name):
            continue
        data = read_candidate(path)
        if data is None:
            continue
        if (
            _matches_receipt(name, path, data)
            or _matches_rendered(name, path, data, windows)
            or inst._is_project_binstub(data.decode("utf-8", errors="replace"))
        ):
            found.setdefault(name, []).append(path)
    return found
