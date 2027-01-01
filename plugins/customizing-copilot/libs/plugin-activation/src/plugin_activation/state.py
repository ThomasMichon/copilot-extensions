"""Strict Copilot plugin inventory and activation state operations."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
import io
import json
import logging
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
from time import sleep
from typing import Any, BinaryIO, TextIO

RESTORE_RETRY_DELAY_S = 1.0


class PluginStateError(ValueError):
    """Raised when Copilot plugin state cannot be handled safely."""


@dataclass(frozen=True)
class ActivationSnapshot:
    """Activation fields that an inventory bootstrap may promote."""

    identity: str
    settings_existed: bool
    enabled_plugins_existed: bool
    user_value_existed: bool
    user_value: bool | None
    inventory_enabled: bool | None
    inventory_record_existed: bool = False


@dataclass
class _StateDocuments:
    home: Path
    config_path: Path
    config_header: str
    config: dict[str, Any]
    settings_path: Path
    settings_header: str
    settings: dict[str, Any]
    record: dict[str, Any] | None
    user_activation: bool | None


def copilot_home() -> Path:
    """Return the current user's Copilot state directory."""
    return Path.home() / ".copilot"


def validate_identity(identity: str) -> None:
    """Require a source-qualified ``name@marketplace`` plugin identity."""
    if (
        not isinstance(identity, str)
        or identity.count("@") != 1
        or identity.startswith("@")
        or identity.endswith("@")
    ):
        raise PluginStateError("plugin identity must be <name>@<marketplace>")


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise PluginStateError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


_BANNER_PREFIX_RE = re.compile(
    r"\A(?:[ \t]*(?://[^\r\n]*)?(?:\r\n|\r|\n))+|\A[ \t]*//[^\r\n]*\Z"
)


def _split_jsonc_header(raw: str) -> tuple[str, str]:
    match = _BANNER_PREFIX_RE.match(raw)
    if match is None:
        return "", raw
    return raw[: match.end()], raw[match.end() :]


def open_binary_shared(path: Path, *, nonblocking: bool = False) -> BinaryIO:
    if os.name != "nt":
        if nonblocking:
            return open(path, "rb", opener=_open_nonblocking)
        return path.open("rb")
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateFileW(str(path), 0x80000000, 0x7, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
    try:
        fd = getattr(msvcrt, "open_osfhandle")(handle, os.O_RDONLY | getattr(os, "O_BINARY"))
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    try:
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _open_nonblocking(path: str, flags: int) -> int:
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))


def _replace_state(source: str, destination: Path) -> None:
    if os.name != "nt":
        os.replace(source, destination)
        return
    import ctypes
    from ctypes import wintypes

    class RenameInfo(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD), ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD), ("FileName", wintypes.WCHAR * 1),
        ]

    kernel = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
    ]
    kernel.SetFileInformationByHandle.restype = wintypes.BOOL
    # Rename the staged name itself rather than following a substituted source link.
    handle = kernel.CreateFileW(source, 0x10000, 0x7, None, 3, 0x80 | 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
    try:
        name = str(destination.absolute()).encode("utf-16-le", errors="surrogatepass")
        offset = RenameInfo.FileName.offset
        buffer = ctypes.create_string_buffer(max(ctypes.sizeof(RenameInfo), offset + len(name) + 2))
        info = RenameInfo.from_buffer(buffer)
        info.Flags = 0x1 | 0x2  # replace-if-exists plus POSIX retained-reader semantics
        info.FileNameLength = len(name)
        ctypes.memmove(ctypes.addressof(buffer) + offset, name, len(name))
        if not kernel.SetFileInformationByHandle(handle, 22, buffer, len(buffer)):
            error = getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
            if error.winerror in {1175, 1176, 1177}:
                error.retain_staged_state = True
            raise error
    finally:
        kernel.CloseHandle(handle)


def _open_state_text(path: Path) -> TextIO:
    return io.TextIOWrapper(open_binary_shared(path), encoding="utf-8")


def read_json_object_with_stat(
    path: Path,
    *,
    jsonc_header: bool = False,
    max_bytes: int | None = None,
    allow_utf8_bom: bool = False,
) -> tuple[str, dict[str, Any], os.stat_result | None]:
    """Read one JSON object and return ``os.fstat`` from the exact handle read."""
    if not path.exists():
        return "", {}, None
    try:
        if max_bytes is None:
            with _open_state_text(path) as stream:
                st = os.fstat(stream.fileno())
                raw = stream.read()
            if allow_utf8_bom:
                raw = raw.removeprefix("\ufeff")
        else:
            if not stat.S_ISREG(path.stat().st_mode):
                raise PluginStateError("bounded settings read requires a regular file")
            with open_binary_shared(path, nonblocking=True) as binary:
                st = os.fstat(binary.fileno())
                if not stat.S_ISREG(st.st_mode):
                    raise PluginStateError("bounded settings read requires a regular file")
                if st.st_size > max_bytes:
                    raise PluginStateError("settings exceed the byte limit")
                payload = binary.read(max_bytes + 1)
            if len(payload) > max_bytes:
                raise PluginStateError("settings exceed the byte limit")
            raw = payload.decode("utf-8-sig" if allow_utf8_bom else "utf-8")
        header, body = _split_jsonc_header(raw) if jsonc_header else ("", raw)
        value = json.loads(body, object_pairs_hook=_reject_duplicates)
    except (OSError, UnicodeError, json.JSONDecodeError, PluginStateError) as exc:
        raise PluginStateError(f"cannot read {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise PluginStateError(f"{path} must contain a JSON object")
    return header, value, st


def read_json_object(
    path: Path,
    *,
    jsonc_header: bool = False,
    max_bytes: int | None = None,
    allow_utf8_bom: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Read one JSON object, rejecting malformed input and duplicate keys."""
    header, value, _st = read_json_object_with_stat(
        path, jsonc_header=jsonc_header, max_bytes=max_bytes, allow_utf8_bom=allow_utf8_bom,
    )
    return header, value


def _object_unchanged(
    path: Path,
    value: dict[str, Any],
    header: str = "",
    *,
    jsonc_header: bool = False,
    allow_utf8_bom: bool = False,
) -> bool:
    """Return whether ``path`` already holds this exact object and header.

    Used to skip a write entirely when nothing would actually change. This
    file is shared, user-global state (``~/.copilot/settings.json`` /
    ``config.json``) that every open Copilot CLI session on the machine
    watches; an unconditional rewrite on every call -- even one that changes
    nothing -- fires a distinct file-change event per call and can trigger a
    cross-session extension-host reload storm.
    """
    if not path.exists():
        return False
    try:
        existing_header, existing = read_json_object(
            path, jsonc_header=jsonc_header, allow_utf8_bom=allow_utf8_bom,
        )
    except PluginStateError:
        return False
    return existing_header == header and existing == value


def replace_file_shared(source: str | Path, destination: Path) -> None:
    """Replace ``destination`` with ``source``, allowing retained shared readers on Windows and fsyncing parent on POSIX."""
    _replace_state(str(source), destination)
    if os.name != "nt":
        descriptor = os.open(destination.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def write_json_object_atomic(
    path: Path,
    value: dict[str, Any],
    header: str = "",
) -> None:
    """Atomically write one JSON object while preserving a leading JSONC header."""
    try:
        serialized = json.dumps(value, indent=2, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise PluginStateError(f"cannot serialize {path}: {exc}") from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(header)
            stream.write(serialized)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        _replace_state(temp_name, path)
    except BaseException as exc:
        if getattr(exc, "retain_staged_state", False):
            setattr(exc, "staged_state_path", Path(temp_name))
        else:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
        raise


def inventory_identity(record: dict[str, Any]) -> str | None:
    """Return a source-qualified identity from one installed inventory record."""
    name = record.get("name")
    marketplace = record.get("marketplace")
    if not isinstance(name, str) or not name:
        return None
    identity = (
        name
        if "@" in name
        else f"{name}@{marketplace}"
        if isinstance(marketplace, str) and marketplace
        else None
    )
    if identity is not None:
        validate_identity(identity)
    return identity


def inventory_records(
    config: dict[str, Any],
    path: Path,
) -> list[dict[str, Any]]:
    """Validate and return installed plugin inventory records."""
    raw = config.get("installedPlugins", [])
    if not isinstance(raw, list):
        raise PluginStateError(f"{path}: installedPlugins must be an array")
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise PluginStateError(
                f"{path}: installedPlugins[{index}] must be an object"
            )
        identity = inventory_identity(item)
        if identity is not None:
            if identity in seen:
                raise PluginStateError(
                    f"{path}: duplicate installed plugin identity: {identity}"
                )
            seen.add(identity)
        enabled = item.get("enabled")
        if enabled is not None and not isinstance(enabled, bool):
            label = identity or str(index)
            raise PluginStateError(
                f"{path}: installed plugin {label} enabled must be boolean"
            )
        records.append(item)
    return records


def _checked_enabled_plugins(data: dict[str, Any], path: Path) -> dict[str, Any] | None:
    """``enabledPlugins`` validated for the entries this library manages, or
    ``None`` when absent.

    Only marketplace plugins (any key with an ``@``) are this library's: each
    must be a well-formed ``name@marketplace`` with a boolean value. A key
    without one is a built-in plugin's own entry (Copilot CLI's first-party
    plugins have no marketplace): it is never read, written or validated here,
    so one such entry can't make every activation read refuse."""
    enabled = data.get("enabledPlugins")
    if enabled is None and "enabledPlugins" not in data:
        return None
    if not isinstance(enabled, dict):
        raise PluginStateError(f"{path}: enabledPlugins must be an object")
    for key, value in enabled.items():
        if isinstance(key, str) and "@" not in key:
            continue
        validate_identity(key)
        if not isinstance(value, bool):
            raise PluginStateError(f"{path}: enabledPlugins.{key} must be boolean")
    return enabled


def activation_value(
    data: dict[str, Any],
    path: Path,
    identity: str,
) -> bool | None:
    """Return one activation value, distinguishing absence from ``false``."""
    validate_identity(identity)
    enabled = _checked_enabled_plugins(data, path)
    return None if enabled is None else enabled.get(identity)


def remove_activation_entries(
    settings: dict[str, Any],
    identities: Iterable[str],
    *,
    path: Path,
) -> tuple[dict[str, Any], list[str]]:
    """Remove exact user activation keys while preserving all other settings."""
    requested = sorted(set(identities))
    for identity in requested:
        validate_identity(identity)
    enabled = _checked_enabled_plugins(settings, path)
    if enabled is None:
        return dict(settings), []

    new = dict(settings)
    new_enabled = dict(enabled)
    removed = [identity for identity in requested if identity in new_enabled]
    for identity in removed:
        del new_enabled[identity]
    new["enabledPlugins"] = new_enabled
    return new, removed


def installed_plugin_identities(home: Path | None = None) -> list[str]:
    """Return source-qualified identities from persistent installed inventory."""
    home = home or copilot_home()
    config_path = home / "config.json"
    _, config = read_json_object(config_path, jsonc_header=True)
    return sorted(
        identity
        for record in inventory_records(config, config_path)
        if (identity := inventory_identity(record)) is not None
    )


def _load_state(
    identity: str,
    home: Path | None = None,
) -> _StateDocuments:
    validate_identity(identity)
    home = home or copilot_home()
    config_path = home / "config.json"
    config_header, config = read_json_object(config_path, jsonc_header=True)
    records = inventory_records(config, config_path)
    matching = [
        record for record in records if inventory_identity(record) == identity
    ]
    settings_path = home / "settings.json"
    settings_header, settings = read_json_object(
        settings_path, jsonc_header=True, allow_utf8_bom=True,
    )
    user_activation = activation_value(settings, settings_path, identity)
    return _StateDocuments(
        home=home,
        config_path=config_path,
        config_header=config_header,
        config=config,
        settings_path=settings_path,
        settings_header=settings_header,
        settings=settings,
        record=matching[0] if matching else None,
        user_activation=user_activation,
    )


def inspect_plugin_state(
    identity: str,
    home: Path | None = None,
    repo: Path | None = None,
) -> dict[str, Any]:
    """Inspect inventory, user activation, repository activation, and trust."""
    documents = _load_state(identity, home)
    repository_activation: bool | None = None
    repository_trusted: bool | None = None
    if repo is not None:
        repo = repo.expanduser().resolve()
        repo_settings_path = repo / ".github" / "copilot" / "settings.json"
        _, repo_settings = read_json_object(repo_settings_path, allow_utf8_bom=True)
        repository_activation = activation_value(
            repo_settings,
            repo_settings_path,
            identity,
        )
        trusted_folders = documents.config.get("trustedFolders", [])
        if not isinstance(trusted_folders, list) or not all(
            isinstance(item, str) for item in trusted_folders
        ):
            raise PluginStateError(
                f"{documents.config_path}: trustedFolders must be an array of paths"
            )
        repo_key = os.path.normcase(os.path.normpath(str(repo)))
        repository_trusted = any(
            os.path.normcase(
                os.path.normpath(str(Path(item).expanduser().resolve()))
            )
            == repo_key
            for item in trusted_folders
        )

    record = documents.record
    return {
        "identity": identity,
        "installed": record is not None,
        "inventoryEnabled": record.get("enabled") if record else None,
        "userActivation": (
            "absent"
            if documents.user_activation is None
            else str(documents.user_activation).lower()
        ),
        "repositoryActivation": (
            None
            if repo is None
            else "absent"
            if repository_activation is None
            else str(repository_activation).lower()
        ),
        "repositoryTrusted": repository_trusted,
        "installedButNotUserEnabled": (
            record is not None and documents.user_activation is not True
        ),
    }


_SETTINGS_THREAD_LOCK = threading.Lock()


if sys.platform == "win32":
    import msvcrt as _msvcrt

    def _lock_settings_byte(stream: BinaryIO) -> None:
        if stream.seek(0, os.SEEK_END) == 0:
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        _msvcrt.locking(stream.fileno(), _msvcrt.LK_NBLCK, 1)

    def _unlock_settings_byte(stream: BinaryIO) -> None:
        stream.seek(0)
        _msvcrt.locking(stream.fileno(), _msvcrt.LK_UNLCK, 1)
else:
    import fcntl as _fcntl

    def _lock_settings_byte(stream: BinaryIO) -> None:
        _fcntl.lockf(stream.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB, 1, 0)

    def _unlock_settings_byte(stream: BinaryIO) -> None:
        _fcntl.lockf(stream.fileno(), _fcntl.LOCK_UN, 1, 0)


def _require_plain_lock_ancestors_and_leaf(path: Path, *, allow_missing: bool = False) -> None:
    if ".." in path.parts:
        raise PluginStateError(f"Path must not contain parent traversal: {path}")
    for candidate in reversed((path, *path.parents)):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PluginStateError(f"Refusing linked/reparse path: {candidate}")
    if not allow_missing:
        try:
            info = path.lstat()
        except FileNotFoundError as exc:
            raise PluginStateError(f"Missing path: {path}") from exc
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PluginStateError(f"Refusing linked/reparse path: {path}")


@contextmanager
def settings_mutation_lock(settings_path: Path, *, timeout: float = 5.0) -> Iterator[None]:
    """Serialize full read-modify-write updates to ``settings.json`` via ``settings.json.lock``."""
    lock_path = settings_path.with_name(f"{settings_path.name}.lock")
    _require_plain_lock_ancestors_and_leaf(settings_path.parent, allow_missing=False)
    _require_plain_lock_ancestors_and_leaf(lock_path, allow_missing=True)
    deadline = time.monotonic() + timeout
    if not _SETTINGS_THREAD_LOCK.acquire(timeout=timeout):
        raise PluginStateError(f"Timed out waiting for lock: {lock_path}")
    stream: BinaryIO | None = None
    locked = False
    try:
        if os.path.lexists(lock_path):
            info = lock_path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise PluginStateError(f"Lock target is not a regular file: {lock_path}")
        stream = lock_path.open("a+b")
        while True:
            try:
                _lock_settings_byte(stream)
                locked = True
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise PluginStateError(f"Timed out waiting for lock: {lock_path}") from exc
                time.sleep(0.02)
        yield
    finally:
        if locked and stream is not None:
            try:
                _unlock_settings_byte(stream)
            except OSError:
                pass
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
        _SETTINGS_THREAD_LOCK.release()


def remove_user_activation(
    identity: str,
    home: Path | None = None,
    *,
    apply: bool = False,
) -> dict[str, Any]:
    """Preview or remove user activation without uninstalling inventory."""
    raw_home = home or copilot_home()
    resolved_home = raw_home.resolve(strict=False)
    settings_path = resolved_home / "settings.json"
    if apply and resolved_home.is_dir():
        preview = _remove_user_activation_body(identity, resolved_home, apply=False)
        if preview["changed"]:
            with settings_mutation_lock(settings_path):
                return _remove_user_activation_body(identity, resolved_home, apply=True)
        return {**preview, "mode": "apply"}
    return _remove_user_activation_body(identity, resolved_home, apply=apply)


def _remove_user_activation_body(
    identity: str,
    home: Path,
    *,
    apply: bool,
) -> dict[str, Any]:
    documents = _load_state(identity, home)
    if documents.record is None:
        raise PluginStateError(
            f"{identity} is not present in installed inventory; refusing mutation"
        )
    state = inspect_plugin_state(identity, documents.home)
    settings, removed = remove_activation_entries(
        documents.settings,
        [identity],
        path=documents.settings_path,
    )
    changes = [
        f"remove enabledPlugins.{removed_identity}"
        for removed_identity in removed
    ]
    inventory_changed = documents.record.get("enabled") is not False
    if inventory_changed:
        changes.append(f"set installedPlugins[{identity}].enabled=false")
        if apply:
            documents.record["enabled"] = False
    if apply and changes:
        if removed:
            write_json_object_atomic(
                documents.settings_path, settings, documents.settings_header,
            )
        if inventory_changed:
            write_json_object_atomic(
                documents.config_path,
                documents.config,
                documents.config_header,
            )
    return {
        **state,
        "mode": "apply" if apply else "dry-run",
        "changes": changes,
        "changed": bool(changes),
    }


def capture(identity: str, home: Path | None = None) -> ActivationSnapshot:
    """Capture exact user activation plus the inventory activation flag."""
    documents = _load_state(identity, home)
    enabled = documents.settings.get("enabledPlugins")
    enabled_existed = "enabledPlugins" in documents.settings
    user_existed = isinstance(enabled, dict) and identity in enabled
    return ActivationSnapshot(
        identity=identity,
        settings_existed=documents.settings_path.exists(),
        enabled_plugins_existed=enabled_existed,
        user_value_existed=user_existed,
        user_value=documents.user_activation,
        inventory_enabled=(
            documents.record.get("enabled")
            if documents.record is not None
            else None
        ),
        inventory_record_existed=documents.record is not None,
    )


def restore(snapshot: ActivationSnapshot, home: Path | None = None) -> None:
    """Restore activation fields without rolling back refreshed inventory."""
    for attempt in range(2):
        try:
            _restore_once(snapshot, home)
            return
        except (OSError, PluginStateError) as error:
            cause = error.__cause__ if isinstance(error, PluginStateError) else error
            code = getattr(cause, "winerror", None)
            if attempt or code not in (32, 33):
                raise
            logging.getLogger(__name__).warning(
                "Activation restoration for %s hit Windows lock error %s; "
                "retrying the original snapshot once",
                snapshot.identity, code,
            )
            sleep(RESTORE_RETRY_DELAY_S)


def _config_needs_restore(snapshot: ActivationSnapshot, home: Path) -> bool:
    config_path = home / "config.json"
    _header, config = read_json_object(config_path, jsonc_header=True)
    for record in inventory_records(config, config_path):
        if inventory_identity(record) != snapshot.identity:
            continue
        new_enabled = (
            snapshot.inventory_enabled
            if snapshot.inventory_enabled is not None
            else bool(snapshot.user_value)
            if snapshot.user_value_existed
            else False
        )
        return bool(record.get("enabled") != new_enabled)
    return False


def _restore_once(snapshot: ActivationSnapshot, home: Path | None) -> None:
    resolved_home = (home or copilot_home()).resolve(strict=False)
    settings_path = resolved_home / "settings.json"
    _header, _settings, needs_write, needs_unlink = _plan_settings_restore(snapshot, settings_path)
    needs_settings = needs_write or needs_unlink
    needs_config = False if needs_settings else _config_needs_restore(snapshot, resolved_home)
    if not needs_settings and not needs_config:
        return
    if needs_settings and not resolved_home.is_dir() and (snapshot.settings_existed or snapshot.user_value_existed):
        resolved_home.mkdir(parents=True, exist_ok=True)
        resolved_home = resolved_home.resolve(strict=False)
        settings_path = resolved_home / "settings.json"
    if resolved_home.is_dir():
        with settings_mutation_lock(settings_path):
            _apply_settings_restore(snapshot, settings_path)
            _restore_config(snapshot, resolved_home)
        return
    if needs_settings:
        _apply_settings_restore(snapshot, settings_path)
    if needs_config:
        _restore_config(snapshot, resolved_home)


def _restore_config(snapshot: ActivationSnapshot, home: Path) -> None:
    config_path = home / "config.json"
    header, config = read_json_object(config_path, jsonc_header=True)
    for record in inventory_records(config, config_path):
        if inventory_identity(record) != snapshot.identity:
            continue
        new_enabled = (
            snapshot.inventory_enabled
            if snapshot.inventory_enabled is not None
            else bool(snapshot.user_value)
            if snapshot.user_value_existed
            else False
        )
        if record.get("enabled") == new_enabled:
            return
        record["enabled"] = new_enabled
        write_json_object_atomic(config_path, config, header)
        return


def _plan_settings_restore(
    snapshot: ActivationSnapshot, settings_path: Path,
) -> tuple[str, dict[str, Any], bool, bool]:
    settings_header, settings = read_json_object(
        settings_path, jsonc_header=True, allow_utf8_bom=True,
    )
    activation_value(settings, settings_path, snapshot.identity)
    enabled = settings.get("enabledPlugins")
    if enabled is None and "enabledPlugins" not in settings:
        enabled = {}
    if not isinstance(enabled, dict):  # validated above; narrows the type
        raise PluginStateError(f"{settings_path}: enabledPlugins must be an object")
    if snapshot.user_value_existed:
        enabled[snapshot.identity] = snapshot.user_value
    else:
        enabled.pop(snapshot.identity, None)
    if enabled or snapshot.enabled_plugins_existed:
        settings["enabledPlugins"] = enabled
    else:
        settings.pop("enabledPlugins", None)
    if settings or settings_header or snapshot.settings_existed:
        needs_write = not _object_unchanged(
            settings_path, settings, settings_header, jsonc_header=True, allow_utf8_bom=True,
        )
        return settings_header, settings, needs_write, False
    return settings_header, settings, False, settings_path.exists()


def _apply_settings_restore(snapshot: ActivationSnapshot, settings_path: Path) -> None:
    settings_header, settings, needs_write, needs_unlink = _plan_settings_restore(
        snapshot, settings_path,
    )
    if needs_write:
        write_json_object_atomic(settings_path, settings, settings_header)
    elif needs_unlink and settings_path.exists():
        settings_path.unlink()


def run_install_preserving_activation(
    argv: Sequence[str],
    identity: str,
    *,
    home: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    **run_kwargs: Any,
) -> subprocess.CompletedProcess[str]:
    """Run an install command and restore activation on every exit path."""
    snapshot = capture(identity, home)
    try:
        return (runner if runner is not None else subprocess.run)(argv, **run_kwargs)
    finally:
        restore(snapshot, home)
