"""Secret-free observation of the primary protected cache and its optional replica."""

from __future__ import annotations

from pathlib import Path

from . import cache_machine, cache_recovery
from .cache import PersistentCache, _path_exists, cache_enabled_state, decode_store
from .ssh_key_files import _ordinary


def inspect_scoped_primary(
    cache: PersistentCache, *, expected_scope: tuple[str, str],
) -> tuple[str, str] | None:
    """Prove the existing selected primary; do not read replicas or synthesize a store."""
    if cache_enabled_state() is not True:
        return None
    used_key: tuple[Path, tuple[int, int, int, int, int]] | None = None

    def read_key(path: Path) -> bytes:
        nonlocal used_key
        stamp = cache_machine.file_stamp(_ordinary(path, directory=False))
        value = cache_machine._read(path, expected=stamp)
        used_key = path, stamp
        return value

    try:
        with cache._selection_guard():
            cache._refresh_selection()
            pinned = cache._store_pinned
            cache._store_pinned = True
            try:
                scope = (
                    cache_recovery.source_key(cache._root_dir),
                    cache_recovery.source_key(cache._base_dir),
                )
                if scope != expected_scope:
                    return None
                primary = cache._cache_file
                stamp = cache_machine.file_stamp(_ordinary(primary, directory=False))
                ciphertext = cache_machine._read(primary, expected=stamp)
                cipher = cache._get_fernet(readonly=True, read_key=read_key)
                if cipher is None:
                    return None
                decode_store(cipher.decrypt(ciphertext))
            finally:
                cache._store_pinned = pinned
            cache._refresh_selection()
            if (
                cache_enabled_state() is True
                and primary == cache._cache_file
                and scope
                == (
                    cache_recovery.source_key(cache._root_dir),
                    cache_recovery.source_key(cache._base_dir),
                )
                and stamp == cache_machine.file_stamp(_ordinary(primary, directory=False))
                and (
                    used_key is None
                    or (
                        used_key[0] == cache._key_file
                        and used_key[1]
                        == cache_machine.file_stamp(
                            _ordinary(used_key[0], directory=False),
                        )
                    )
                )
            ):
                return scope
    except (OSError, RuntimeError, ValueError, ImportError):
        pass
    return None


def inspect(cache: PersistentCache, *, inspect_replica: bool = False) -> dict[str, str]:
    """Check the primary without allowing replica reads to mask a primary failure."""
    enabled = cache_enabled_state()
    if enabled is not True:
        return {"primary": "disabled" if enabled is False else "policy-unavailable"}
    primary, replica = "unreadable", "not-configured"
    with cache._selection_guard():
        try:
            cache._refresh_selection()
            if cache._crypto_available():
                present = _path_exists(cache._cache_file)
                cache._read_selected_store(readonly=True, strict=True)
                if present == _path_exists(cache._cache_file):
                    primary = "readable" if present else "empty"
        except (OSError, RuntimeError, ValueError, ImportError):
            pass
        if inspect_replica:
            try:
                if cache_machine.enabled(cache):
                    cache_machine.read_store(cache)
                    replica = "readable"
            except (OSError, RuntimeError, ValueError, ImportError):
                replica = "unavailable"
    return {"primary": primary, "replica": replica} if inspect_replica else {"primary": primary}
