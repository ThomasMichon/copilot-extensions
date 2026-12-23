"""Primary protected-store publication and its fixed diagnostic stages."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .cache import PersistentCache, Store


class CacheWriteStage(StrEnum):
    PREPARATION = "preparation"
    PROTECTION = "protection"
    TEMPORARY_FILE = "temporary-file"
    REPLICA = "replica"
    PRIMARY_REPLACE = "primary-replace"
    PRIMARY_SYNC = "primary-sync"
    READBACK = "readback"


@dataclass
class CacheWriteReport:
    stage: CacheWriteStage | None = None


def write_unlocked(
    cache: PersistentCache,
    store: Store,
    report: CacheWriteReport | None,
) -> bool:
    from .cache import IS_WINDOWS, _path_exists
    from .cache_machine import MachineReadStore, write_copy

    if isinstance(store, MachineReadStore):
        return False
    if report is not None:
        report.stage = CacheWriteStage.PROTECTION
    cipher = cache._get_fernet()
    if cipher is None:
        return False
    if report is not None:
        report.stage = CacheWriteStage.TEMPORARY_FILE
    cache._base_dir.mkdir(parents=True, exist_ok=True)

    try:
        if report is not None:
            report.stage = CacheWriteStage.PROTECTION
        plaintext = json.dumps(store, separators=(",", ":")).encode()
        ciphertext = cipher.encrypt(plaintext)
        from . import kek
        from .cache_dpapi import DpapiCacheCipher

        if not isinstance(cipher, DpapiCacheCipher) and _path_exists(cache._key_file):
            blob = cache._read_input(cache._key_file)
            if not kek.is_wrapped(blob):
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    cache._write_key(blob.strip())

        if report is not None:
            report.stage = CacheWriteStage.TEMPORARY_FILE
        fd, tmp_path = tempfile.mkstemp(
            dir=str(cache._base_dir),
            prefix=".cache-",
            suffix=".tmp",
        )
        try:
            try:
                if os.write(fd, ciphertext) != len(ciphertext):
                    raise OSError("Incomplete protected cache temporary write")
                os.fsync(fd)
            finally:
                os.close(fd)
            if not IS_WINDOWS:
                os.chmod(tmp_path, 0o600)
            if report is not None:
                report.stage = CacheWriteStage.REPLICA
            write_copy(cache, store, ciphertext)
            if report is not None:
                report.stage = CacheWriteStage.PRIMARY_REPLACE
            os.replace(tmp_path, str(cache._cache_file))
            if not IS_WINDOWS:
                if report is not None:
                    report.stage = CacheWriteStage.PRIMARY_SYNC
                directory_fd = os.open(cache._base_dir, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
            raise
        if report is not None:
            report.stage = None
        return True
    except Exception:
        return False
