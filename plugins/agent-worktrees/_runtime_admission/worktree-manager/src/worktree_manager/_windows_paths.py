"""Windows extended-length path normalization for SQLite URIs and child cwds."""

from __future__ import annotations

from pathlib import Path, PurePath, PureWindowsPath
from typing import TypeVar

_PathT = TypeVar("_PathT", bound=PurePath)


def strip_extended_prefix(path: _PathT) -> _PathT:
    """Remove Windows ``\\?\\`` / ``\\?\\UNC\\`` extended prefixes for URI and cwd use."""
    if not isinstance(path, PureWindowsPath):
        return path
    value = str(path)
    if not value.startswith("\\\\?\\"):
        return path
    if value[:8].casefold() == "\\\\?\\unc\\":
        return type(path)("\\\\" + value[8:])
    if len(value) >= 6 and value[5] == ":":
        return type(path)(value[4:])
    return path


def strip_extended_path(path: _PathT) -> _PathT:
    """Remove only canonical Windows ``\\?\\<drive>:\\`` and ``\\?\\UNC\\`` prefixes.

    Leaves drive-relative forms (``\\?\\C:foo``) and device/volume namespaces
    (``\\?\\GLOBALROOT\\...``, ``\\?\\Volume{...}\\...``) untouched so
    path-identity checks remain fail-closed.
    """
    if not isinstance(path, PureWindowsPath):
        return path
    value = str(path)
    if not value.startswith("\\\\?\\"):
        return path
    if value[:8].casefold() == "\\\\?\\unc\\":
        rest = value[8:]
        if rest and not rest.startswith("\\"):
            return type(path)("\\\\" + rest)
        return path
    if len(value) >= 7 and value[4].isalpha() and value[5] == ":" and value[6] == "\\":
        return type(path)(value[4:])
    return path


def extended_path_key(path: PurePath) -> str:
    """Return a case-preserving path string with canonical Windows ``\\?\\`` stripped."""
    return str(strip_extended_path(path))


def same_extended_path(recorded: object, expected: PurePath) -> bool:
    """Compare a serialized path string against *expected*, normalizing only Windows ``\\?\\``."""
    if not isinstance(recorded, str) or not recorded or "\x00" in recorded:
        return False
    candidate = type(expected)(recorded)
    if str(candidate) == str(expected):
        return True
    if not isinstance(expected, PureWindowsPath):
        return False
    return extended_path_key(candidate) == extended_path_key(expected)


def sqlite_file_uri(
    path: Path | PureWindowsPath, query: str = "", *, resolve: bool = False,
) -> str:
    """Build a SQLite ``file:`` URI without a Windows ``\\?\\`` or host authority."""
    target: Path | PureWindowsPath
    if isinstance(path, Path):
        target = path.resolve() if resolve else path.absolute()
    else:
        target = path
    clean = strip_extended_prefix(target)
    uri = clean.as_uri()
    if uri.startswith("file://") and not uri.startswith("file:///"):
        # SQLite rejects non-empty authorities like file://server/share; use empty authority.
        uri = "file:////" + uri[len("file://"):]
    return f"{uri}?{query}" if query else uri
