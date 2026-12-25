"""Darwin absent-ACL handling preserves private object validation."""
from __future__ import annotations

from collections.abc import Callable
import ctypes
from dataclasses import dataclass
import errno
import os
from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace
from typing import Literal, NoReturn, cast

import pytest

from agent_procutil import python_cache_permissions as permissions

Kind = Literal["ancestor", "directory", "file"]


class _Function:
    def __init__(self, callback: Callable[..., object]) -> None:
        self.callback = callback
        self.argtypes: list[object] | None = None
        self.restype: object = None

    def __call__(self, *arguments: object) -> object:
        return self.callback(*arguments)


@dataclass
class _Path(os.PathLike[str]):
    observations: tuple[os.stat_result | OSError, ...]
    reads: int = 0

    def __fspath__(self) -> str:
        return "fixture-cache"

    def lstat(self) -> os.stat_result:
        value = self.observations[min(self.reads, len(self.observations) - 1)]
        self.reads += 1
        if isinstance(value, OSError):
            raise value
        return value


def _info(kind: Kind, **changes: int) -> os.stat_result:
    fields = {
        "st_dev": 1, "st_ino": 10, "st_gid": 42, "st_file_attributes": 0,
        "st_uid": 0 if kind == "ancestor" else 42,
        "st_mode": stat.S_IFREG | 0o600 if kind == "file" else
        stat.S_IFDIR | (0o755 if kind == "ancestor" else 0o700),
        "st_size": 0, "st_mtime_ns": 0,
    }
    return cast(os.stat_result, SimpleNamespace(**{**fields, **changes}))


def _null_acl(monkeypatch: pytest.MonkeyPatch, error: int | None) -> list[bytes]:
    calls: list[bytes] = []

    def get(path: bytes, _kind: int) -> None:
        calls.append(path)
        if error is not None:
            ctypes.set_errno(error)

    def unexpected(*_arguments: object) -> NoReturn:
        raise AssertionError("A null ACL must not be enumerated or freed")

    library = SimpleNamespace(
        acl_get_file=_Function(get), acl_get_entry=_Function(unexpected),
        acl_get_tag_type=_Function(unexpected), acl_free=_Function(unexpected),
    )
    monkeypatch.setattr(ctypes, "CDLL", lambda *_arguments, **_options: library)
    monkeypatch.setattr(permissions, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(
        permissions, "os", SimpleNamespace(getuid=lambda: 42, fsencode=os.fsencode),
    )
    return calls


def _check(kind: Kind, path: _Path) -> None:
    candidate = cast(Path, path)
    if kind == "file":
        permissions.check_file(candidate)
    else:
        permissions.check(candidate, ancestor=kind == "ancestor", private=kind != "ancestor")


@pytest.mark.parametrize("kind", ["ancestor", "directory", "file"])
def test_absent_extended_acl_accepts_the_same_validated_object(
    monkeypatch: pytest.MonkeyPatch, kind: Kind,
) -> None:
    calls = _null_acl(monkeypatch, errno.ENOENT)
    path = _Path((_info(kind),))
    _check(kind, path)
    assert calls == [b"fixture-cache"] and path.reads == 2


@pytest.mark.parametrize("error", [0, errno.EACCES, errno.EOPNOTSUPP, errno.EINVAL, None])
def test_absent_acl_does_not_accept_other_or_stale_errors(
    monkeypatch: pytest.MonkeyPatch, error: int | None,
) -> None:
    _null_acl(monkeypatch, error)
    ctypes.set_errno(errno.ENOENT)
    with pytest.raises(PermissionError, match="ACL could not be verified"):
        _check("directory", _Path((_info("directory"),)))


@pytest.mark.parametrize("kind", ["ancestor", "directory", "file"])
@pytest.mark.parametrize("change", ["owner", "mode"])
def test_absent_acl_does_not_bypass_owner_or_mode_validation(
    monkeypatch: pytest.MonkeyPatch, kind: Kind, change: str,
) -> None:
    calls = _null_acl(monkeypatch, errno.ENOENT)
    original = _info(kind)
    info = _info(
        kind, **({"st_uid": 43} if change == "owner" else {"st_mode": original.st_mode | 0o022}),
    )
    with pytest.raises(PermissionError):
        _check(kind, _Path((info,)))
    assert not calls


@pytest.mark.parametrize("change", ["replacement", "permissions", "missing"])
def test_absent_acl_refuses_a_replaced_changed_or_missing_object(
    monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    _null_acl(monkeypatch, errno.ENOENT)
    original = _info("directory")
    current: os.stat_result | OSError = (
        FileNotFoundError(errno.ENOENT, "fixture object disappeared") if change == "missing" else
        _info("directory", st_ino=11) if change == "replacement" else
        _info("directory", st_mode=stat.S_IFDIR | 0o777)
    )
    with pytest.raises((PermissionError, FileNotFoundError)):
        _check("directory", _Path((original, current)))


@pytest.mark.parametrize("kind", ["directory", "file"])
def test_acl_revalidation_allows_unrelated_content_metadata_changes(
    monkeypatch: pytest.MonkeyPatch, kind: Kind,
) -> None:
    _null_acl(monkeypatch, errno.ENOENT)
    _check(kind, _Path((_info(kind), _info(kind, st_size=100, st_mtime_ns=100))))


@pytest.mark.portfolio_tier("T3")
@pytest.mark.skipif(sys.platform != "darwin", reason="Native Darwin ACL semantics")
@pytest.mark.parametrize("kind", ["directory", "file"])
def test_native_macos_absent_acl_and_explicit_grant(
    tmp_path: Path, kind: Kind,
) -> None:
    target = tmp_path / "private-object"
    if kind == "directory":
        target.mkdir(mode=0o700)
    else:
        descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
    subprocess.run(
        ["/bin/chmod", "-N", str(target)], check=True, capture_output=True, timeout=5,
    )
    check: Callable[[], None] = (
        (lambda: permissions.check_file(target)) if kind == "file" else
        (lambda: permissions.check(target, private=True))
    )
    check()
    grant = "user:nobody allow write" + (",delete_child" if kind == "directory" else "")
    subprocess.run(
        ["/bin/chmod", "+a", grant, str(target)], check=True, capture_output=True, timeout=5,
    )
    assert target.stat().st_mode & 0o077 == 0
    with pytest.raises(PermissionError, match="ACL grant"):
        check()
