"""Kernel custody for reattachment across process and PID namespace loss."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

from single_instance_lease import OperationLock

from .store_identity import StoreIdentity, verify_open_store


def reattach_lease(path: Path, identity: StoreIdentity | None, scope: str) -> OperationLock | None:
    if sys.platform != "linux" or verify_open_store(identity, path) is None:
        return None
    address = path.resolve(strict=True)
    bucket = hashlib.sha256(scope.encode()).hexdigest()[:2]
    return OperationLock(address.with_name(f".{address.name}.reattach-{bucket}.lock"))


def lease_identity(lease: OperationLock) -> list[int]:
    lease.assert_owned()
    entry = lease.path.lstat()
    return [entry.st_dev, entry.st_ino]


def reattach_lease_finished(path: Path, identity: StoreIdentity | None, scope: str, expected: object) -> bool:
    if type(expected) is not list or len(expected) != 2 or any(type(value) is not int for value in expected):
        return False
    try:
        lease = reattach_lease(path, identity, scope)
        if lease is not None:
            with lease:
                return lease_identity(lease) == expected
    except (OSError, ValueError, RuntimeError):
        pass
    return False
