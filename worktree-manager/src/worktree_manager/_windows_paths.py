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
