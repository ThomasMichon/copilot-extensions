"""Admit an owned Vault directory before the Linux installer writes into it."""

from __future__ import annotations

import errno
import os
from pathlib import PurePosixPath
import stat
import sys


_ACLS = ("system.posix_acl_access", "system.posix_acl_default")
_RECOVERY = "inspect and recover it explicitly"


def _check_acl(path: PurePosixPath) -> None:
    if sys.platform != "linux":
        raise ValueError("This Vault directory admission helper requires Linux")
    for key in _ACLS:
        try:
            os.getxattr(".", key, follow_symlinks=False)
        except OSError as error:
            if error.errno == errno.ENODATA:
                continue
        raise ValueError(f"Vault directory path has unverifiable access control entries: {path}")


def _check_ancestor(path: PurePosixPath, info: os.stat_result, owner: int) -> None:
    if info.st_uid not in (0, owner):
        raise ValueError(f"Vault directory path has an untrusted owner: {path}")
    mode = info.st_mode
    # A sticky ancestor protects its trusted child entries (e.g. /tmp).
    if mode & 0o022 and not mode & stat.S_ISVTX:
        raise ValueError(f"Vault directory path is group- or world-writable; {_RECOVERY}: {path}")
    _check_acl(path)


def _prepare(raw: str) -> None:
    if sys.platform != "linux":
        raise ValueError("This Vault directory admission helper requires Linux")
    path = PurePosixPath(raw)
    owner = os.geteuid()
    if os.getuid() != owner or not path.is_absolute() or len(path.parts) < 2 or "\n" in raw or ".." in path.parts:
        raise ValueError(f"Vault directory requires the serving user and an unredirected path: {raw}")
    expected = PurePosixPath("/")
    os.chdir(expected)
    _check_ancestor(expected, os.stat("."), owner)
    os.umask(0o077)
    for part in path.parts[1:]:
        expected /= part
        try:
            try:
                fd = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_PATH)
            except FileNotFoundError:
                try:
                    os.mkdir(part, 0o700)
                except FileExistsError:
                    pass
                fd = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_PATH)
            try:
                info = os.fstat(fd)
                os.fchdir(fd)
            finally:
                os.close(fd)
            if os.getcwd() != str(expected):
                raise ValueError(f"Vault directory requires an unredirected path: {expected}")
        except OSError as error:
            raise ValueError(f"Cannot open an unredirected Vault directory: {expected}: {error.strerror}") from error
        _check_ancestor(expected, info, owner)
    if info.st_uid != owner or info.st_mode & 0o722 != 0o700 or not os.access(".", os.R_OK | os.W_OK | os.X_OK):
        raise ValueError(f"Vault directory requires safe serving-user ownership and permissions; {_RECOVERY}: {raw}")


if __name__ == "__main__":
    try:
        _prepare(sys.argv[1])
    except (OSError, ValueError) as error:
        print(f"  [FAIL] {error}", file=sys.stderr)
        raise SystemExit(1) from None
