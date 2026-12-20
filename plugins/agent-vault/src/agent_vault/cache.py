"""Opt-in persistent credentials, independent of daemon/password lifetime.

AGENT_VAULT_CACHE or AGENT_VAULT_CACHE_DIR enables this tier. Windows supports
native user-DPAPI and existing Fernet formats; explicitly prepared machine-DPAPI
copies provide read-only fallback. POSIX requires PyCryptodome and a private key
file. Machine-copy confidentiality depends on its owner/SYSTEM DACL, not user-bound
cryptography. The plugin README documents the accepted at-rest tradeoffs.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .config import IS_WINDOWS as IS_WINDOWS, default_config_path, home_dir, native_cache_enabled_state
from .config import normalize_entry
from .credential_fields import canonical_field

# Enablement / location env vars.
CACHE_ENABLE_ENV = "AGENT_VAULT_CACHE"
CACHE_DIR_ENV = "AGENT_VAULT_CACHE_DIR"

_TRUTHY = {"1", "true", "yes", "on"}
Store = dict[str, Any]
if TYPE_CHECKING:
    from .cache_dpapi import DpapiCacheCipher
    from .protected_crypto import Fernet


def _truthy(value: str | None) -> bool:
    return value is not None and value.strip().lower() in _TRUTHY


def default_cache_dir() -> Path:
    """Return the default cache directory.

    Legacy mode keeps the cache alongside the global config file. Namespaced
    mode keeps it under the selected runtime root so two installation cells do
    not share persistent cached credentials.
    """
    if "AGENT_VAULT_HOME" in os.environ:
        return home_dir() / "cache"
    return default_config_path().parent / "cache"


def cache_enabled_state() -> bool | None:
    """Return True/False for confirmed cache enablement, or None if native config failed to load."""
    explicit = os.environ.get(CACHE_ENABLE_ENV)
    if explicit is not None and explicit.strip():
        return _truthy(explicit)
    if os.environ.get(CACHE_DIR_ENV):
        return True
    return native_cache_enabled_state()


def cache_enabled() -> bool:
    """Report whether the persistent cache is enabled via env or native global config."""
    return cache_enabled_state() is True


def _path_exists(path: Path) -> bool:
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


class PersistentCache:
    """Fernet-encrypted on-disk ``(entry, field) -> value`` cache.

    Disabled caches are inert. POSIX requires PyCryptodome; Windows can use
    native DPAPI for new caches without that package.
    """

    def __init__(self, base_dir: str | Path | None = None) -> None:
        if base_dir is not None:
            base = Path(base_dir)
        elif os.environ.get(CACHE_DIR_ENV):
            base = Path(os.environ[CACHE_DIR_ENV])
        else:
            base = default_cache_dir()
        self._root_dir = base
        self._base_dir = base
        self._fernet: DpapiCacheCipher | Fernet | None = None
        self._available: bool | None = None
        self._recovery: Store | None = None
        self._replacement_mutex = threading.RLock()
        self._replacement_state = threading.local()
        self._selection_mutex = threading.RLock()
        self._store_pinned = False
        self._replacement_lock_file = base / "credential-replacement.lock"
        self._select_base(base)
        from .cache_recovery import CacheSelectionRequired

        with contextlib.suppress(CacheSelectionRequired):
            self._refresh_selection()

    def _select_base(self, base: Path) -> None:
        if self._base_dir != base:
            self._fernet = None
        self._base_dir = base
        self._cache_file = base / "credential-cache.enc"
        self._key_file = base / "credential-cache.key"
        self._lock_file = base / "credential-cache.lock"

    def _refresh_selection(self) -> None:
        if not cache_enabled():
            return
        from .cache_recovery import require_source, selected_cache

        with self._selection_guard():
            if self._store_pinned:
                if self._recovery is not None:
                    require_source(self._root_dir, self._recovery)
                return
            base, recovery = selected_cache(self._root_dir)
            if self._recovery is not None and (
                recovery is None or recovery["source"] != self._recovery["source"]
            ):
                from .cache_dpapi import CacheProtectionError

                raise CacheProtectionError("selected Vault changed during cache recovery")
            self._recovery = recovery
            self._select_base(base)

    @contextlib.contextmanager
    def _selection_guard(self) -> Iterator[None]:
        if not self._selection_mutex.acquire(timeout=2.0):
            raise TimeoutError("protected cache is busy")
        try:
            yield
        finally:
            self._selection_mutex.release()

    def prepare(self) -> Store:
        """Bound legacy adoption; only explicit population/setup calls this."""
        from .cache_recovery import prepare_cache

        result = prepare_cache(self._root_dir) if self.enabled else {"state": "disabled"}
        self._refresh_selection()
        return result

    # -- availability ------------------------------------------------------

    @property
    def enabled(self) -> bool:
        """True when the cache is switched on *and* usable (crypto present)."""
        return cache_enabled() and self._crypto_available()

    def _crypto_available(self) -> bool:
        if IS_WINDOWS:
            return True
        if self._available is not None:
            return self._available
        try:
            from .protected_crypto import Fernet as _F  # noqa: F401

            self._available = True
        except ImportError:
            self._available = False
        return self._available

    def _read_input(self, path: Path) -> bytes:
        from .cache_machine import _read, enabled

        return _read(path) if enabled(self) else path.read_bytes()

    def _get_fernet(self, *, readonly: bool = False) -> DpapiCacheCipher | Fernet | None:
        if self._fernet is not None and not readonly:
            return self._fernet
        if not self._crypto_available():
            return None
        from .cache_dpapi import MAGIC, CacheProtectionError, DpapiCacheCipher

        if IS_WINDOWS:
            if _path_exists(self._cache_file):
                with self._cache_file.open("rb") as stream:
                    native_cache = stream.read(len(MAGIC)) == MAGIC
                if native_cache:
                    self._fernet = DpapiCacheCipher()
                    return self._fernet
            try:
                from .protected_crypto import Fernet
            except ImportError as exc:
                if _path_exists(self._cache_file) or _path_exists(self._key_file):
                    raise CacheProtectionError(
                        "legacy cache requires pycryptodomex; existing cache was not replaced"
                    ) from exc
                self._fernet = DpapiCacheCipher()
                return self._fernet
        else:
            from .protected_crypto import Fernet

        from . import kek

        if not readonly:
            self._base_dir.mkdir(parents=True, exist_ok=True)
        if _path_exists(self._key_file):
            blob = self._read_input(self._key_file)
            if kek.is_wrapped(blob):
                if readonly and not IS_WINDOWS and blob.startswith(kek.WRAP_MAGIC + b"D"):
                    raise CacheProtectionError("cache key requires an unavailable Windows wrapping backend")
                try:
                    key = kek.unwrap_bytes(blob)
                except kek.KekError as exc:
                    if IS_WINDOWS and blob.startswith(kek.WRAP_MAGIC + b"D"):
                        from .cache_dpapi import CacheDecryptionUnavailable

                        raise CacheDecryptionUnavailable(
                            "Windows cache key cannot be decrypted by this logon"
                        ) from exc
                    raise
            else:
                key = blob.strip()
        else:
            if readonly:
                raise CacheProtectionError("existing cache key missing; cache was not replaced")
            key = Fernet.generate_key()
            self._write_key(key)
        self._fernet = Fernet(key)
        return self._fernet

    def _write_key(self, key: bytes) -> None:
        """Persist the Fernet key wrapped at rest (DPAPI per-user on Windows)."""
        from . import kek
        import tempfile

        wrapped = kek.wrap_bytes(key)
        fd, temporary = tempfile.mkstemp(dir=str(self._base_dir), prefix=".cache-key-", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(wrapped)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._key_file)
            if not IS_WINDOWS:
                directory_fd = os.open(self._base_dir, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(temporary)

    # -- atomic file I/O ---------------------------------------------------

    def _read_store(self, *, readonly: bool = False, strict: bool = False) -> Store:
        from .cache_dpapi import CacheDecryptionUnavailable
        from .cache_machine import enabled, read_store

        with self._selection_guard():
            try:
                return self._read_selected_store(readonly=readonly, strict=strict)
            except CacheDecryptionUnavailable:
                if not enabled(self):
                    raise
                return read_store(self)

    def _read_selected_store(self, *, readonly: bool, strict: bool) -> Store:
        self._refresh_selection()
        if not _path_exists(self._cache_file):
            if strict:
                from .cache_dpapi import CacheProtectionError, DpapiCacheCipher

                if _path_exists(self._key_file):
                    self._get_fernet(readonly=True)
                elif self._fernet is not None and not isinstance(self._fernet, DpapiCacheCipher):
                    raise CacheProtectionError("cache key disappeared; cache was not replaced")
            return {"v": 1, "entries": {}}
        if not _path_exists(self._key_file):
            from .cache_dpapi import MAGIC, CacheProtectionError

            with self._cache_file.open("rb") as stream:
                native = stream.read(len(MAGIC)) == MAGIC
            if not IS_WINDOWS or not native:
                raise CacheProtectionError("existing cache key missing; cache was not replaced")
        f = self._get_fernet(readonly=True)
        if f is None or not _path_exists(self._cache_file):
            return {"v": 1, "entries": {}}
        try:
            plaintext = f.decrypt(self._read_input(self._cache_file))
            data = json.loads(plaintext)
            if (
                not isinstance(data, dict) or data.get("v") != 1
                or not isinstance(data.get("entries"), dict)
            ):
                from .cache_dpapi import CacheProtectionError

                raise CacheProtectionError("unsupported protected cache schema; not replaced")
            return data
        except Exception as exc:
            from .cache_dpapi import CacheProtectionError

            if isinstance(exc, CacheProtectionError):
                raise
            raise CacheProtectionError("Protected cache data is invalid; not replaced") from exc

    @contextlib.contextmanager
    def _file_lock(self, lock_file: Path, *, readonly: bool = False) -> Iterator[None]:
        from .ssh_key_files import _ordinary

        if not readonly:
            self._base_dir.mkdir(parents=True, exist_ok=True)
        if _path_exists(lock_file):
            _ordinary(lock_file, directory=False)
        with open(lock_file, "r+b" if readonly else "a+b") as lock_fd:
            deadline = time.monotonic() + 2.0
            locked = False
            try:
                while not locked:
                    try:
                        if IS_WINDOWS:
                            import msvcrt

                            lock_fd.seek(0)
                            getattr(msvcrt, "locking")(lock_fd.fileno(), getattr(msvcrt, "LK_NBLCK"), 1)
                        else:
                            import fcntl

                            getattr(fcntl, "flock")(lock_fd, getattr(fcntl, "LOCK_EX") | getattr(fcntl, "LOCK_NB"))
                        locked = True
                    except (BlockingIOError, PermissionError):
                        if time.monotonic() >= deadline:
                            raise TimeoutError("protected cache is busy") from None
                        time.sleep(0.02)
                yield
            finally:
                with contextlib.suppress(Exception):
                    if locked and IS_WINDOWS:
                        lock_fd.seek(0)
                        getattr(msvcrt, "locking")(lock_fd.fileno(), getattr(msvcrt, "LK_UNLCK"), 1)
                    elif locked:
                        import fcntl

                        getattr(fcntl, "flock")(lock_fd, getattr(fcntl, "LOCK_UN"))

    @contextlib.contextmanager
    def _store_lock(self) -> Iterator[None]:
        from .cache_recovery import require_coordinated

        with self._selection_guard():
            self._refresh_selection()
            require_coordinated(self._root_dir, self._recovery)
            with self._file_lock(self._lock_file):
                selected = self._base_dir
                self._refresh_selection()
                if selected != self._base_dir:
                    raise RuntimeError("protected cache selection changed; retry the operation")
                self._store_pinned = True
                try:
                    yield
                finally:
                    self._store_pinned = False

    @contextlib.contextmanager
    def replacement_lock(self, *, readonly: bool = False) -> Iterator[None]:
        """Serialize a caller's complete credential replacement transaction."""
        if not self.enabled:
            yield
            return
        if not self._replacement_mutex.acquire(timeout=2.0):
            raise TimeoutError("protected cache is busy")
        try:
            if getattr(self._replacement_state, "held", False):
                yield
                return
            with self._file_lock(self._replacement_lock_file, readonly=readonly):
                self._replacement_state.held = True
                try:
                    yield
                finally:
                    self._replacement_state.held = False
        finally:
            self._replacement_mutex.release()

    def _write_store_unlocked(self, store: Store) -> bool:
        from .cache_machine import MachineReadStore, write_copy

        if isinstance(store, MachineReadStore):
            return False
        f = self._get_fernet()
        if f is None:
            return False
        self._base_dir.mkdir(parents=True, exist_ok=True)

        import tempfile

        try:
            plaintext = json.dumps(store, separators=(",", ":")).encode()
            ciphertext = f.encrypt(plaintext)
            from . import kek
            from .cache_dpapi import DpapiCacheCipher

            if not isinstance(f, DpapiCacheCipher) and _path_exists(self._key_file):
                blob = self._read_input(self._key_file)
                if not kek.is_wrapped(blob):
                    with contextlib.suppress(OSError, RuntimeError, ValueError):
                        self._write_key(blob.strip())

            fd, tmp_path = tempfile.mkstemp(
                dir=str(self._base_dir), prefix=".cache-", suffix=".tmp"
            )
            try:
                os.write(fd, ciphertext)
                os.fsync(fd)
                os.close(fd)
                if not IS_WINDOWS:
                    os.chmod(tmp_path, 0o600)
                write_copy(self, store, ciphertext)
                os.replace(tmp_path, str(self._cache_file))
                if not IS_WINDOWS:
                    directory_fd = os.open(self._base_dir, os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
            except Exception:
                with contextlib.suppress(OSError):
                    os.close(fd)
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)
                raise
            return True
        except Exception:
            return False

    def _write_store(self, store: Store) -> bool:
        try:
            with self._store_lock():
                return self._write_store_unlocked(store)
        except Exception:
            return False

    # -- public API --------------------------------------------------------

    @staticmethod
    def _field_record(store: Store, entry: str, field: str, *, strict: bool = False) -> Any:
        from .cache_dpapi import CacheProtectionError

        entries = store.get("entries")
        if not isinstance(entries, dict):
            return None
        fields = entries.get(entry)
        if strict and entry in entries and not isinstance(fields, dict):
            raise CacheProtectionError("Selected protected cache entry is invalid")
        if not isinstance(fields, dict):
            return None
        record = fields.get(field)
        if strict and field in fields:
            valid = isinstance(record, dict)
            if isinstance(record, dict) and "rotation" in record:
                rotation = record["rotation"]
                previous = rotation.get("previous") if isinstance(rotation, dict) else None
                valid = (
                    isinstance(rotation, dict)
                    and {"candidate", "operation", "previous"} <= rotation.keys()
                    and isinstance(rotation["candidate"], str)
                    and type(rotation["operation"]) is int
                    and (
                        previous is None
                        or (
                            isinstance(previous, dict) and "rotation" not in previous
                            and isinstance(previous.get("value"), str)
                        )
                    )
                )
            else:
                valid = isinstance(record, dict) and isinstance(record.get("value"), str)
            if not valid:
                raise CacheProtectionError("Selected protected cache record is invalid")
        return record

    @staticmethod
    def _fields_for_write(store: Store, entry: str) -> tuple[Store, Store]:
        entries = store.get("entries")
        if not isinstance(entries, dict):
            entries = {}
            store["entries"] = entries
        fields = entries.get(entry)
        if not isinstance(fields, dict):
            fields = {}
            entries[entry] = fields
        return entries, fields

    @classmethod
    def _matching_aliases(
        cls, store: Store, entry: str, field: str, *, strict: bool,
    ) -> list[tuple[str, str, Store]]:
        identity = normalize_entry(entry, "")
        matches = []
        for path, fields in store["entries"].items():
            if normalize_entry(path, "") != identity:
                continue
            if not isinstance(fields, dict):
                cls._field_record(store, path, field, strict=strict)
                continue
            for attribute in fields:
                if canonical_field(attribute) == canonical_field(field):
                    record = cls._field_record(store, path, attribute, strict=strict)
                    if isinstance(record, dict):
                        matches.append((path, attribute, record))
        return matches

    @classmethod
    def _pending_alias(cls, store: Store, entry: str, field: str, *, strict: bool) -> bool:
        return any(
            "rotation" in record
            for _path, _attribute, record in cls._matching_aliases(store, entry, field, strict=strict)
        )

    def get(
        self,
        entry: str,
        field: str = "password",
        max_age_seconds: int | None = None,
        *,
        legacy_entry: str | None = None,
        legacy_field: str | None = None,
        readonly: bool = False,
        machine_only: bool = False,
    ) -> str | None:
        """Read a cached value; readonly mode refuses migration and corrupt data."""
        if not self.enabled:
            return None
        from .cache_recovery import require_coordinated

        with self._selection_guard():
            self._refresh_selection()
            with (
                self.replacement_lock(readonly=readonly)
                if self._recovery else contextlib.nullcontext()
            ):
                require_coordinated(self._root_dir, self._recovery)
                return self._get_value(
                    entry, field, max_age_seconds, legacy_entry=legacy_entry,
                    legacy_field=legacy_field, readonly=readonly,
                    machine_only=machine_only,
                )

    def _get_value(
        self, entry: str, field: str, max_age_seconds: int | None, *,
        legacy_entry: str | None, legacy_field: str | None, readonly: bool,
        machine_only: bool = False,
    ) -> str | None:
        from .cache_dpapi import CacheDecryptionUnavailable
        from .cache_machine import MachineReadStore, read_store, write_copy

        store = read_store(self) if machine_only else (
            self._read_store(readonly=True, strict=True)
            if readonly else self._read_store()
        )
        readonly = readonly or isinstance(store, MachineReadStore)
        def missing() -> str | None:
            if isinstance(store, MachineReadStore) and not machine_only:
                raise CacheDecryptionUnavailable("User cache unavailable and machine cache has no usable value")
            return None
        if self._pending_alias(store, entry, field, strict=readonly):
            return missing()
        if not readonly and _path_exists(self._key_file):
            from . import kek

            if not kek.is_wrapped(self._read_input(self._key_file)):
                # Only a successfully decoded, still-locked store may migrate its key.
                with contextlib.suppress(OSError):
                    with self._store_lock():
                        current_store = self._read_store(readonly=True, strict=True)
                        blob = self._read_input(self._key_file)
                        if not kek.is_wrapped(blob):
                            with contextlib.suppress(OSError, RuntimeError, ValueError):
                                self._write_key(blob.strip())
                                write_copy(self, current_store, self._read_input(self._cache_file))
        rec = self._field_record(store, entry, field, strict=readonly)
        if rec is None and legacy_entry and legacy_entry != entry:
            if self._pending_alias(store, legacy_entry, field, strict=readonly):
                return missing()
            rec = self._field_record(store, legacy_entry, field, strict=readonly)
            if rec is not None and not readonly:
                self.migrate_entry(legacy_entry, entry, field)
                migrated = self._field_record(self._read_store(), entry, field)
                if migrated is not None:
                    rec = migrated
        canonical_exists = any(
            isinstance(fields, dict) and field in fields
            for fields in (store["entries"].get(entry), store["entries"].get(legacy_entry))
        )
        if rec is None and not canonical_exists and legacy_field and legacy_field != field:
            rec = self._field_record(store, entry, legacy_field, strict=readonly)
            if rec is None and legacy_entry and legacy_entry != entry:
                rec = self._field_record(store, legacy_entry, legacy_field, strict=readonly)
        if not isinstance(rec, dict) or "rotation" in rec:
            return missing()
        if max_age_seconds is not None:
            cached_epoch = rec.get("cached_at_epoch")
            if not isinstance(cached_epoch, (int, float)):
                return missing()
            if time.time() - cached_epoch > max_age_seconds:
                return missing()
        value = rec.get("value")
        return value if isinstance(value, str) else missing()

    def put(
        self,
        entry: str,
        field: str,
        value: str,
        generation: int = 0,
        *,
        strict: bool = False,
        legacy_entry: str | None = None,
    ) -> bool:
        """Cache a value (cache-through). No-op when disabled."""
        if not self.enabled:
            return False
        try:
            with self._store_lock():
                store = self._read_store(readonly=True, strict=True) if strict else self._read_store()
                if strict:
                    current = self._field_record(store, entry, field, strict=True)
                    if current is None and legacy_entry and legacy_entry != entry:
                        legacy = self._field_record(store, legacy_entry, field, strict=True)
                        if legacy is not None:
                            entry = legacy_entry
                _, fields = self._fields_for_write(store, entry)
                current = fields.get(field)
                if isinstance(current, dict) and "rotation" in current:
                    return True
                if (
                    isinstance(current, dict)
                    and int(current.get("generation", 0)) > generation
                ):
                    return True
                fields[field] = {
                    "value": value,
                    "cached_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "cached_at_epoch": time.time(),
                    "generation": generation,
                }
                return self._write_store_unlocked(store)
        except Exception:
            return False

    def begin_replace(
        self,
        entry: str,
        field: str,
        value: str,
        operation: int,
    ) -> bool:
        """Journal an ambiguous credential replacement before its backend write."""
        if not self.enabled:
            return False
        try:
            with self._store_lock():
                store = self._read_store()
                _, fields = self._fields_for_write(store, entry)
                current = fields.get(field)
                if isinstance(current, dict) and "rotation" in current:
                    return False
                fields[field] = {
                    "rotation": {
                        "candidate": value,
                        "operation": operation,
                        "previous": current,
                    },
                }
                return self._write_store_unlocked(store)
        except Exception:
            return False

    def pending_replace(self, entry: str, field: str) -> Store | None:
        """Return a pending replacement journal, if one exists."""
        if not self.enabled:
            return None
        rec = self._field_record(self._read_store(), entry, field)
        if not isinstance(rec, dict):
            return None
        rotation = rec.get("rotation")
        return rotation if isinstance(rotation, dict) else None

    def rollback_replace(
        self,
        entry: str,
        field: str,
        operation: int,
    ) -> bool:
        """Restore the prior value when a journaled backend replacement fails."""
        if not self.enabled:
            return False
        try:
            with self._store_lock():
                store = self._read_store()
                entries = store.get("entries")
                current = self._field_record(store, entry, field)
                rotation = current.get("rotation") if isinstance(current, dict) else None
                if (
                    not isinstance(entries, dict)
                    or
                    not isinstance(rotation, dict)
                    or int(rotation.get("operation", -1)) != operation
                ):
                    return False
                previous = rotation.get("previous")
                if previous is None:
                    del entries[entry][field]
                    if not entries[entry]:
                        del entries[entry]
                else:
                    entries[entry][field] = previous
                return self._write_store_unlocked(store)
        except Exception:
            return False

    def complete_replace(
        self,
        entry: str,
        field: str,
        value: str,
        operation: int,
        generation: int,
    ) -> bool:
        """Finalize one owned journal without overwriting a newer value."""
        if not self.enabled:
            return False
        try:
            with self._store_lock():
                store = self._read_store()
                _, fields = self._fields_for_write(store, entry)
                current = fields.get(field)
                rotation = current.get("rotation") if isinstance(current, dict) else None
                if isinstance(rotation, dict):
                    if int(rotation.get("operation", -1)) != operation:
                        return False
                elif (
                    isinstance(current, dict)
                    and int(current.get("generation", 0)) > generation
                ):
                    return True
                fields[field] = {
                    "value": value,
                    "cached_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "cached_at_epoch": time.time(),
                    "generation": generation,
                }
                return self._write_store_unlocked(store)
        except Exception:
            return False

    def replace(
        self,
        entry: str,
        field: str,
        value: str,
        generation: int = 0,
    ) -> bool:
        """Authoritatively replace a cached value and clear any journal."""
        if not self.enabled:
            return False
        try:
            with self._store_lock():
                store = self._read_store()
                _, fields = self._fields_for_write(store, entry)
                fields[field] = {
                    "value": value,
                    "cached_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "cached_at_epoch": time.time(),
                    "generation": generation,
                }
                return self._write_store_unlocked(store)
        except Exception:
            return False

    def reconcile_authoritative(
        self,
        entry: str,
        field: str,
        value: str,
        generation: int | None = None,
        *,
        strict: bool = False,
        legacy_entry: str | None = None,
    ) -> bool:
        """Apply a confirmed live value, clearing a pending replacement journal.

        Unlike :meth:`put`, this path may replace a positive-generation record
        when the authoritative source does not expose generations. A
        generation-aware response still cannot overwrite a newer normal record.
        """
        if not self.enabled:
            return False
        try:
            with self._store_lock():
                store = self._read_store(readonly=True, strict=True) if strict else self._read_store()
                if strict:
                    current = self._field_record(store, entry, field, strict=True)
                    if current is None and legacy_entry and legacy_entry != entry:
                        legacy = self._field_record(store, legacy_entry, field, strict=True)
                        if legacy is not None:
                            entry = legacy_entry
                _, fields = self._fields_for_write(store, entry)
                current = fields.get(field)
                aliases = self._matching_aliases(store, entry, field, strict=True)
                if (
                    generation is not None
                    and any(
                        "rotation" not in record and int(record.get("generation", 0)) > generation
                        for _path, _attribute, record in aliases
                    )
                ):
                    return (
                        isinstance(current, dict) and "rotation" not in current
                        and int(current.get("generation", 0)) > generation
                        and not any("rotation" in record for _p, _f, record in aliases)
                    )
                for path, attribute, _record in aliases:
                    if (path, attribute) != (entry, field):
                        del store["entries"][path][attribute]
                        if path != entry and not store["entries"][path]:
                            del store["entries"][path]
                fields[field] = {
                    "value": value,
                    "cached_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "cached_at_epoch": time.time(),
                    "generation": generation if generation is not None else 0,
                }
                return self._write_store_unlocked(store)
        except Exception:
            return False

    def recover_missing(
        self, entry: str, field: str, value: str, generation: int | None = None,
    ) -> bool:
        """Insert a live recovery value only when no current record owns the field."""
        if (
            not self.enabled or not isinstance(value, str)
            or generation is not None and (type(generation) is not int or generation < 0)
        ):
            return False
        from .cache_recovery import require_source

        try:
            record = self._recovery
            require_source(self._root_dir, record)
            with self.replacement_lock(), self._store_lock():
                require_source(self._root_dir, record)
                store = self._read_store(readonly=True, strict=True)
                if self._pending_alias(store, entry, field, strict=True):
                    return False
                entries = store["entries"]
                if entry in entries:
                    fields = entries[entry]
                    if not isinstance(fields, dict):
                        return False
                    if field in fields:
                        existing = self._field_record(store, entry, field, strict=True)
                        return "rotation" not in existing
                _, fields = self._fields_for_write(store, entry)
                fields[field] = {
                    "value": value,
                    "cached_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "cached_at_epoch": time.time(),
                    "generation": generation if generation is not None else 0,
                }
                require_source(self._root_dir, record)
                return self._write_store_unlocked(store)
        except (OSError, RuntimeError, ValueError):
            return False

    def migrate_entry(
        self,
        source_entry: str,
        target_entry: str,
        field: str,
    ) -> bool:
        """Move one legacy cache record when its normalized key is absent."""
        if not self.enabled or source_entry == target_entry:
            return False
        try:
            with self._store_lock():
                store = self._read_store()
                if self._field_record(store, target_entry, field) is not None:
                    return True
                entries = store.get("entries")
                if not isinstance(entries, dict):
                    return False
                source_fields = entries.get(source_entry)
                if not isinstance(source_fields, dict) or field not in source_fields:
                    return False
                record = source_fields[field]
                _, target_fields = self._fields_for_write(store, target_entry)
                target_fields[field] = record
                del source_fields[field]
                if not source_fields:
                    del entries[source_entry]
                return self._write_store_unlocked(store)
        except Exception:
            return False

    def invalidate(self, entry: str, field: str | None = None) -> bool:
        """Drop a cached entry (or one field). No-op when disabled."""
        if not self.enabled:
            return False
        try:
            with self._store_lock():
                store = self._read_store()
                entries = store.get("entries")
                if not isinstance(entries, dict) or entry not in entries:
                    return False
                fields = entries[entry]
                if not isinstance(fields, dict):
                    del entries[entry]
                    return self._write_store_unlocked(store)
                if field is None:
                    del entries[entry]
                elif field in fields:
                    del fields[field]
                    if not fields:
                        del entries[entry]
                else:
                    return False
                return self._write_store_unlocked(store)
        except Exception:
            return False

    def clear(self) -> bool:
        """Wipe the entire cache file. Safe when the file is absent."""
        try:
            self._refresh_selection()
            if not self._base_dir.exists():
                return True
            from . import service_cache_epochs

            with service_cache_epochs.guard(self):
                service_cache_epochs.revoke(self._root_dir, None, reset=True)
                if self._cache_file.exists():
                    self._cache_file.unlink()
                from .cache_machine import clear_copy
                clear_copy(self)
            return True
        except (OSError, RuntimeError, ValueError):
            return False

    def status(self) -> Store:
        """Return cache metadata (enabled, location, counts, staleness)."""
        self._refresh_selection()
        readable = True
        try:
            store = self._read_store(readonly=True, strict=True)
        except (OSError, RuntimeError, ValueError, ImportError):
            readable = False
            store = {"entries": {}}
        entries = store.get("entries", {})
        if not isinstance(entries, dict):
            entries = {}
        total_fields = sum(
            len(fields)
            for fields in entries.values()
            if isinstance(fields, dict)
        )
        oldest = newest = None
        for fields in entries.values():
            if not isinstance(fields, dict):
                continue
            for rec in fields.values():
                if not isinstance(rec, dict):
                    continue
                ts = rec.get("cached_at", "")
                if ts:
                    if oldest is None or ts < oldest:
                        oldest = ts
                    if newest is None or ts > newest:
                        newest = ts
        return {
            "enabled": cache_enabled(),
            "available": self._crypto_available(),
            "cache_dir": str(self._base_dir),
            "cache_file": str(self._cache_file),
            "cache_exists": self._cache_file.exists(),
            "key_exists": self._key_file.exists(),
            "entry_count": len(entries),
            "field_count": total_fields,
            "service_field_count": (
                len(store.get("service_entries", {}))
                if isinstance(store.get("service_entries", {}), dict) else 0
            ),
            "oldest": oldest,
            "newest": newest,
            "readable": readable,
            "recovery": self._recovery,
        }


def get_cache(base_dir: str | Path | None = None) -> PersistentCache:
    """Return a :class:`PersistentCache` bound to the current environment."""
    return PersistentCache(base_dir)
