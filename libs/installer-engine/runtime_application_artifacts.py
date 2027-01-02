"""Receipted application artifact reclamation.

The installer owns admission, quiescence and publication custody.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, astuple
import hashlib
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import sys
import time
from types import ModuleType
from typing import Any, cast

from installer_dependency_config import native_retained_path
from installer_wheel_inputs import _inspect_row_list

INVENTORY = ".application-artifacts.json"
_CONTROLS = (INVENTORY, ".install-complete.json", "install-success.json")
_MAX_ENTRIES = 65536
_MAX_RECORD_BYTES = 32 << 20
_MAX_FILE_BYTES = 512 << 20
_MAX_TREE_BYTES = 4 << 30
_READ_FLAGS = os.O_RDONLY | sum(getattr(os, flag, 0) for flag in ("O_NOFOLLOW", "O_NONBLOCK", "O_BINARY"))


def _deadline(deadline: float) -> None:
    if not math.isfinite(deadline) or time.monotonic() >= deadline:
        raise TimeoutError("application artifact deadline expired")


def _native(path: Path) -> Path:
    return Path(native_retained_path(path))


def _indirect(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _plain(path: Path) -> None:
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("application artifact paths must be absolute and ordinary")
    for parent in reversed((path, *path.parents)):
        info = _native(parent).lstat()
        if not stat.S_ISDIR(info.st_mode) or _indirect(info):
            raise ValueError("application artifact ancestry is indirect or not a directory")


def _slot(slot: Path, logical_version: str | None = None) -> None:
    match = r"~s-[0-9a-f]{24}" if logical_version is not None else r"[0-9][A-Za-z0-9._+-]*"
    if (
        slot.parent.name != "versions"
        or re.fullmatch(match, slot.name) is None
        or slot.name.endswith(".")
    ):
        raise ValueError("application artifacts require a numbered version slot")
    _plain(slot.parent)


def _binding(binding: dict[str, str]) -> None:
    rules = {
        "component": r"[a-z0-9]+(?:-[a-z0-9]+)*",
        "payload_hash": r"[a-f0-9]{64}",
        "profile_lock_id": r"sha256:[a-f0-9]{64}",
    }
    if binding.keys() != rules.keys() or any(
        not isinstance(value, str) or not re.fullmatch(rules[key], value)
        for key, value in binding.items()
    ):
        raise ValueError("application artifact Source/profile binding is invalid")


def _identity(st: os.stat_result) -> tuple[int, ...]:
    return st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_nlink


def _matches_open_file(named: os.stat_result, opened: os.stat_result) -> bool:
    if os.name != "nt":
        return _identity(named) == _identity(opened)
    # Windows path stats project creation time as ctime and derive execute bits from the suffix.
    return (
        os.path.samestat(named, opened)
        and (named.st_mode ^ opened.st_mode) & ~0o111 == 0
        and named.st_size == opened.st_size
        and named.st_mtime_ns == opened.st_mtime_ns
        and named.st_nlink == opened.st_nlink
        and getattr(named, "st_birthtime_ns", named.st_ctime_ns)
        == getattr(opened, "st_birthtime_ns", opened.st_ctime_ns)
        and not _indirect(opened)
    )


def _state(
    path: Path, deadline: float, *, _parent_verified: bool = False,
    capture: bytearray | None = None, physical: Any = None,
) -> dict[str, Any]:
    _deadline(deadline)
    if not _parent_verified:
        _plain(path.parent)
    native = _native(path)
    before = native.lstat()
    identity = _identity(before)
    indirect = _indirect(before)
    regular = stat.S_ISREG(before.st_mode)
    if capture is not None and (indirect or not regular or before.st_nlink != 1):
        raise ValueError("artifact record requires a single-link ordinary file")
    digest = ""
    if indirect:
        if (
            path.name != "lib64" or path.parent.name != ".venv"
            or os.readlink(native) != "lib"
        ):
            raise ValueError("application artifact is an unsupported link")
        kind, digest = "link", hashlib.sha256(b"lib").hexdigest()
    elif stat.S_ISDIR(before.st_mode):
        kind = "directory"
    elif regular:
        kind = "file"
        limit = _MAX_FILE_BYTES if capture is None else _MAX_RECORD_BYTES
        size = before.st_size
        if size > limit:
            raise ValueError("artifact exceeds its byte bound")
        hasher = hashlib.sha256()
        with os.fdopen(os.open(native, _READ_FLAGS), "rb") as stream:
            fd = stream.fileno()
            opened = os.fstat(fd)
            if not _matches_open_file(before, opened):
                raise RuntimeError("application artifact changed before reading")
            count = 0
            while block := stream.read(min(1 << 20, size - count + 1)):
                _deadline(deadline)
                count += len(block)
                if count > size:
                    raise RuntimeError("artifact grew while reading")
                hasher.update(block)
                if capture is not None:
                    capture.extend(block)
            if count != size or _identity(os.fstat(fd)) != _identity(opened):
                raise RuntimeError("artifact changed while reading")
        digest = hasher.hexdigest()
    else:
        raise ValueError("application artifact type is unsupported")
    if _identity(native.lstat()) != identity:
        raise RuntimeError("application artifact changed during inspection")
    if physical is not None and astuple(physical) != (*identity[:5], digest):
        raise ValueError("Short retirement requires its original issued receipt.")
    _deadline(deadline)
    return {
        "kind": kind, "device": before.st_dev, "inode": before.st_ino,
        "mode": before.st_mode, "digest": digest,
        "size": before.st_size if kind == "file" else 0,
    }


def _tree(slot: Path, deadline: float, *, include_controls: bool = False) -> dict[str, Any]:
    entries: dict[str, Any] = {}
    pending: list[tuple[str, Path]] = []
    _plain(slot)
    slot_st = _native(slot).lstat()
    dir_ids: dict[Path, tuple[int, int]] = {slot: (slot_st.st_dev, slot_st.st_ino)}

    def walk(directory: Path) -> None:
        with os.scandir(_native(directory)) as children:
            for entry in children:
                _deadline(deadline)
                if directory == slot and entry.name in _CONTROLS and not include_controls:
                    continue
                if len(entries) + len(pending) >= _MAX_ENTRIES:
                    raise ValueError("application artifact inventory exceeds its entry bound")
                path = directory / entry.name
                rel = path.relative_to(slot).as_posix()
                if entry.is_dir(follow_symlinks=False):
                    value = _state(path, deadline, _parent_verified=True)
                    if value["kind"] != "directory":
                        raise RuntimeError("application artifact changed type during inspection")
                    entries[rel] = value
                    dir_ids[path] = (value["device"], value["inode"])
                    walk(path)
                else:
                    pending.append((rel, path))

    walk(slot)
    total = 0
    rows = (
        _inspect_row_list(pending, lambda it: _state(it[1], deadline, _parent_verified=True))
        if len(pending) >= 16
        else ((it, _state(it[1], deadline, _parent_verified=True)) for it in pending)
    )
    with closing(rows):
        for (rel, _path), value in rows:
            if value["kind"] == "directory":
                raise RuntimeError("application artifact changed type during inspection")
            entries[rel] = value
            total += value["size"]
            if total > _MAX_TREE_BYTES:
                raise ValueError("application artifact inventory exceeds its byte bound")

    _plain(slot)
    for dpath, expected_id in dir_ids.items():
        _deadline(deadline)
        st = _native(dpath).lstat()
        if (
            not stat.S_ISDIR(st.st_mode)
            or _indirect(st)
            or (st.st_dev, st.st_ino) != expected_id
        ):
            raise RuntimeError("application artifact directory changed during inspection")
    return entries


def _write_once(
    path: Path, record: dict[str, Any], deadline: float, *, publication: ModuleType | None = None,
) -> Any:
    _deadline(deadline)
    _plain(path.parent)
    content = json.dumps(record, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    if len(content) > _MAX_RECORD_BYTES:
        raise ValueError("application artifact record exceeds its byte bound")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    native = _native(path)
    staged: Path | None = None
    expected = None
    if publication is None:
        fd = os.open(native, flags, 0o600)
    else:
        fd, name = publication._temporary_file(native.parent, ".retirement-")
        staged = Path(name)
    created = os.fstat(fd)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            if publication is not None:
                expected = publication.state_fd(fd, max_bytes=len(content))
                if expected.digest != hashlib.sha256(content).hexdigest():
                    raise RuntimeError("Staged retirement record changed.")
        if publication is not None and staged is not None:
            def state(name: Path) -> Any:
                return publication.state_path(name, private=True, max_bytes=len(content))

            if state(staged) != expected:
                raise RuntimeError("Staged retirement record changed before publication.")
            _deadline(deadline)
            publication._publish_receipt(staged, native)
            if state(native) != expected:
                raise RuntimeError("Published retirement record changed.")
    finally:
        if staged is not None:
            try:
                if os.path.samestat(staged.lstat(), created):
                    staged.unlink()
            except FileNotFoundError:
                pass
    _deadline(deadline)
    return expected


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("application artifact record has duplicate fields")
        result[key] = value
    return result


def _record(path: Path, deadline: float, *, physical: Any = None) -> dict[str, Any]:
    content = bytearray()
    _state(path, deadline, capture=content, physical=physical)
    result = json.loads(content, object_pairs_hook=_unique)
    if not isinstance(result, dict):
        raise ValueError("application artifact record must be an object")
    return result


def _base(
    slot: Path, binding: dict[str, str], deadline: float, logical_version: str | None = None,
) -> dict[str, Any]:
    _slot(slot, logical_version)
    _binding(binding)
    return {
        "version": 1, "slot": str(slot), "binding": binding,
        **({"logical_version": logical_version} if logical_version is not None else {}),
        "parents": [
            _state(slot.parent.parent, deadline), _state(slot.parent, deadline),
        ],
    }


def seal_inventory(
    slot: Path, binding: dict[str, str], *, deadline: float, logical_version: str | None = None,
) -> None:
    """Seal unfinished construction under the installer lease."""
    record = _base(slot, binding, deadline, logical_version)
    _plain(slot)
    if any(os.path.lexists(_native(slot / name)) for name in _CONTROLS):
        raise RuntimeError("application inventory requires unfinished, unsealed construction")
    record.update(schema="installer-engine.application-artifacts",
                  directory=_state(slot, deadline), entries=_tree(slot, deadline))
    _write_once(slot / INVENTORY, record, deadline)


def _pending(slot: Path, paths: tuple[Path, ...], deadline: float) -> dict[str, Any]:
    if len(paths) > 128 or len(set(paths)) != len(paths):
        raise ValueError("application pending artifacts must be finite and distinct")
    pending = {}
    parent = _native(slot)
    for path in paths:
        native = _native(path)
        if not path.is_absolute() or ".." in path.parts or native == parent or not native.is_relative_to(parent):
            raise ValueError("application pending artifact must be inside its original slot")
        state = _state(path, deadline)
        if state["kind"] != "file":
            raise ValueError("application pending artifact must be an ordinary file")
        name = native.relative_to(parent).as_posix()
        if name in pending:
            raise ValueError("application pending artifacts must be physically distinct")
        pending[name] = state
    return pending


def prepare_cleanup(
    slot: Path, binding: dict[str, str], receipt: Path, *, deadline: float,
    pending_artifacts: tuple[Path, ...] = (), logical_version: str | None = None,
    _publication: ModuleType | None = None,
) -> Any:
    """Receipt original objects; their owner must settle excluded transient files."""
    expected = _base(slot, binding, deadline, logical_version)
    _plain(slot)
    inventory = _record(slot / INVENTORY, deadline)
    pending = _pending(slot, pending_artifacts, deadline)
    if (
        set(inventory) != {*expected, "schema", "directory", "entries"}
        or inventory.get("schema") != "installer-engine.application-artifacts"
        or any(inventory.get(key) != value for key, value in expected.items())
        or inventory.get("directory") != _state(slot, deadline)
        or not isinstance(inventory.get("entries"), dict)
        or pending.keys() & inventory["entries"].keys()
        or {**inventory["entries"], **pending} != _tree(slot, deadline)
    ):
        raise RuntimeError("application construction inventory changed or belongs to another Source")
    entries = dict(inventory["entries"])
    for name in _CONTROLS:
        path = slot / name
        if not os.path.lexists(_native(path)):
            continue
        if name == "install-success.json":
            if logical_version is not None:
                raise RuntimeError("Published short application requires its publication owner")
            if _record(path, deadline) != {"state": "installed", "version": slot.name}:
                raise RuntimeError("application install-success publication changed")
        entries[name] = _state(path, deadline)
    if not receipt.is_absolute() or ".." in receipt.parts or receipt.is_relative_to(slot):
        raise ValueError("application cleanup receipt must be outside its candidate")
    if _publication is None:
        receipt.parent.mkdir(parents=True, exist_ok=True)
    return _write_once(receipt, {
        **expected, "schema": "installer-engine.application-cleanup",
        "directory": inventory["directory"], "entries": entries,
    }, deadline, publication=_publication)


def remove_from_receipt(
    slot: Path, binding: dict[str, str], receipt: Path, *, deadline: float,
    logical_version: str | None = None, _physical: Any = None,
) -> None:
    """Under canonical custody, remove originals; tolerate missing originals on retry."""
    if any(Path(value).resolve().is_relative_to(slot.resolve()) for value in (
        __file__, sys.executable, sys.prefix, receipt,
    )):
        raise ValueError("application cleanup owner and receipt must be outside its candidate")
    expected = _base(slot, binding, deadline, logical_version)
    record = _record(receipt, deadline, physical=_physical)
    if (
        set(record) != {*expected, "schema", "directory", "entries"}
        or record.get("schema") != "installer-engine.application-cleanup"
        or any(record.get(key) != value for key, value in expected.items())
        or not isinstance(record.get("entries"), dict)
        or len(record["entries"]) > _MAX_ENTRIES + len(_CONTROLS)
    ):
        raise RuntimeError("application cleanup receipt belongs to another installation")
    if not os.path.lexists(_native(slot)):
        return
    _plain(slot)
    if _state(slot, deadline) != record["directory"]:
        raise RuntimeError("application cleanup candidate directory changed")
    current = _tree(slot, deadline, include_controls=True)
    if any(value != record["entries"].get(name) for name, value in current.items()):
        raise RuntimeError("application cleanup found changed or unattributed artifacts")
    for name in sorted(current, key=lambda value: (-value.count("/"), value)):
        path = slot / name
        if _state(path, deadline) != record["entries"][name]:
            raise RuntimeError("application artifact changed before deletion")
        if current[name]["kind"] == "directory":
            _native(path).rmdir()
        else:
            _native(path).unlink()
        _deadline(deadline)
    if _state(slot, deadline) != record["directory"]:
        raise RuntimeError("application cleanup candidate changed before final removal")
    _native(slot).rmdir()
    _deadline(deadline)


def check_windows_paths(slot: PureWindowsPath) -> None:
    for path, limit in (
        (slot, 258),
        (slot / ".venv" / "Scripts" / "python.exe", 259),
        (slot / "install.ps1", 259),
    ):
        length = len(str(path).encode("utf-16-le")) // 2
        if length > limit:
            raise ValueError(
                f"Application candidate path is {length} UTF-16 units (limit {limit}); "
                "select a shorter application root."
            )


class ShortApplicationSlot:
    def __init__(self, runtime: ModuleType, root: Path, version: str) -> None:
        if not re.search(r"\.profile\.[0-9a-f]{16}$", version):
            raise ValueError("Short staging requires an exact Source/profile generation.")
        self.runtime, self.root, self.version = runtime, root, version
        self.reader = runtime._runtime_component("_short_runtime_slot")
        name: str = self.reader.short_runtime_name(version)
        self.path: Path = runtime.versions_root(root) / name
        self.retirement_record = root / f".retirement-{name}.json"
        self.native: Callable[[Path], Path] = runtime._runtime_component("versioned_runtime_construction").native_path
        self.created: tuple[int, int] | None = None
        if os.name == "nt":
            check_windows_paths(PureWindowsPath(self.path))

    def _stat(self, path: Path) -> os.stat_result | None:
        try:
            return self.native(path).lstat()
        except FileNotFoundError:
            return None

    def _ordinary(self, path: Path) -> os.stat_result | None:
        info = self._stat(path)
        if info is not None and (not stat.S_ISDIR(info.st_mode) or _indirect(info)):
            raise ValueError("Application candidate requires ordinary slot directories.")
        return info

    def _selector(self, name: str) -> str | None:
        path = self.root / name
        info = self._stat(path)
        if info is None:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_size > 256 or _indirect(info):
            raise ValueError("Short staging requires ordinary runtime selectors.")
        read: Callable[[Path], str] = self.runtime._runtime_component("versioned_runtime_publication").read_selector
        value = read(path).strip()
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._+-]{0,253}[A-Za-z0-9])?", value):
            raise ValueError("Short staging requires a logical version in each existing selector.")
        return value

    def _guard(self) -> None:
        runtime, root = self.runtime, self.root
        self._ordinary(root)
        self._ordinary(self.path.parent)
        if self._stat(runtime.version_dir(root, self.version)) is not None:
            raise ValueError("A full-name application slot already owns this generation.")
        selected = tuple(self._selector(name) for name in (runtime.CURRENT_VERSION_FILE, runtime.LAST_KNOWN_GOOD_FILE))
        if any(v and self.version.casefold() == v.casefold() for v in selected):
            raise ValueError("An existing selector names the short candidate generation.")
        if runtime.list_versions(root) and not any(
            v and self._ordinary(runtime.version_dir(root, v))
            and runtime.is_complete(root, v) and runtime.slot_python(root, v)
            for v in selected
        ):
            raise ValueError("Short staging requires an exact selection for incumbent runtimes.")

    def _admission(self, payload_hash: str, *, building: bool = False) -> str:
        runtime = self.runtime
        self._guard()
        info = self._ordinary(self.path)
        if info is None and not building:
            return cast(str, runtime.ADMIT_CONSTRUCT)
        if (
            info is None
            or building and self.created != (info.st_dev, info.st_ino)
            or self.reader.find_short_runtime_slot(self.path.parent, self.version) != self.path
        ):
            raise ValueError("Application candidate no longer matches its short ownership binding.")
        decision: str = runtime._check_admission_at(self.path, self.version, payload_hash=payload_hash)
        if decision == runtime.ADMIT_CONSTRUCT and not building:
            return cast(str, runtime.ADMIT_HEALTH_REPAIR_REQUIRED)
        return decision

    def admission(self, payload_hash: str) -> str:
        return self._admission(payload_hash)

    def create(self) -> Path:
        with self.runtime._publication_lease(self.root):
            self._guard()
            if self._stat(self.retirement_record) is not None:
                raise ValueError("Short staging requires settlement of its prior retirement.")
            mkdir = self.runtime._runtime_component("versioned_runtime_identity").mkdir_private
            mkdir(self.path.parent, exist_ok=True)
            self._ordinary(self.path.parent)
            mkdir(self.path)
            info = self._ordinary(self.path)
            assert info is not None
            self.created = (info.st_dev, info.st_ino)
            receipt = self.path / self.reader.SHORT_RUNTIME_OWNERSHIP_FILE
            with self.native(receipt).open("xb") as stream:
                stream.write(json.dumps({
                    "schema": "copilot-extensions.runtime-slot-ownership", "version": 1,
                    "runtime": {"version": self.version, "root": str(self.path)},
                }, sort_keys=True).encode("utf-8") + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
            if self.reader.find_short_runtime_slot(self.path.parent, self.version) != self.path:
                raise ValueError("New application candidate ownership did not validate.")
            return self.path

    def complete(self, payload_hash: str) -> None:
        self.runtime._mark_complete_at(
            self.root, self.version, self.path, payload_hash=payload_hash,
            admission=lambda: self._admission(payload_hash, building=True),
        )

    def seal(self, binding: dict[str, str], *, deadline: float) -> None:
        if self._admission(binding["payload_hash"], building=True) != self.runtime.ADMIT_CONSTRUCT:
            raise RuntimeError("Short staging can only seal its unfinished construction.")
        self.runtime._runtime_component("versioned_runtime_publication").prepare_retained_generation(self.path)
        seal_inventory(self.path, binding, deadline=deadline, logical_version=self.version)

    def retire_unpublished(self, binding: dict[str, str], receipt: Path, *, deadline: float) -> None:
        _retire_unpublished(self, self.runtime, binding, receipt, deadline=deadline)

    @contextmanager
    def retain(self, payload_hash: str, timeout: float) -> Iterator[tuple[Path, int]]:
        with self.runtime._kernel_lease(
            self.root, self.version, kind="retention", shared=True, timeout=timeout,
        ) as descriptor:
            if self.admission(payload_hash) != self.runtime.ADMIT_REUSE:
                raise ValueError("Short application candidate is not complete and reusable.")
            yield self.path, descriptor


def _sync_directory(path: Path) -> None:
    _plain(path)
    native = _native(path)
    before = native.lstat()
    fd = os.open(native, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        if not os.path.samestat(before, os.fstat(fd)):
            raise RuntimeError("Retirement directory changed before syncing.")
        os.fsync(fd)
    finally:
        os.close(fd)
    after = native.lstat()
    if _indirect(after) or not os.path.samestat(before, after):
        raise RuntimeError("Retirement directory changed while syncing.")


def _retire_unpublished(
    candidate: ShortApplicationSlot, runtime: ModuleType, binding: dict[str, str],
    receipt: Path, *, deadline: float,
) -> None:
    if os.name != "posix":
        raise NotImplementedError("Short retirement requires qualified durable directory ordering; unavailable on Windows.")
    root, version, slot = candidate.root, candidate.version, candidate.path
    if not receipt.is_absolute() or ".." in receipt.parts or any(
        Path(path).resolve().is_relative_to(root.resolve())
        for path in (__file__, sys.executable, sys.prefix, receipt)
    ):
        raise ValueError("Short retirement requires an external owner and receipt.")
    _deadline(deadline)
    _plain(slot.parent)
    info = root.lstat()
    if info.st_uid != getattr(os, "geteuid")() or info.st_mode & 0o022:
        raise PermissionError("Short retirement requires an owner-controlled installation root.")
    publication = runtime._runtime_component("versioned_runtime_publication")
    issued = candidate.retirement_record

    def check() -> None:
        _deadline(deadline)

    def unselected() -> None:
        candidate._guard()
        if os.path.lexists(_native(slot / "install-success.json")):
            raise ValueError("Published short application retirement requires its publication owner.")
        link = runtime.current_link(root)
        target = runtime._link_target(link)
        if (target is None and runtime._is_link(link)) or (
            target is not None and runtime._slot_of_path(str(target), str(slot.parent), {slot.name})
        ):
            raise RuntimeError("Short application candidate is selected.")
        protected = runtime._gc_protected_versions(root, None, False, runtime.CURRENT_LINK, check=check)
        live = runtime._leases.versions_with_live_process(
            root, versions=lambda _root, **_kw: (slot.name, version),
            recorded=runtime._recorded_live_versions, pids=runtime._iter_all_pids,
            running=runtime._running_pids, probes=(runtime._pid_cmdline_argv0, runtime._pid_image_path),
            slot_of_path=runtime._slot_of_path, versions_abs=str(slot.parent), check=check,
        )
        if protected.intersection((slot.name, version.lower())) or live:
            raise RuntimeError("Short application candidate is selected or in use.")

    def state(path: Path, bound: int) -> Any:
        return publication.state_path(_native(path), private=True, max_bytes=bound)

    with runtime._cleanup_lease(root, version) as admitted:
        if not admitted:
            raise RuntimeError("Short application candidate retirement is busy.")
        unselected()
        issued_state = state(issued, 4096)
        if issued_state is None:
            if os.path.lexists(_native(receipt)):
                raise ValueError("Short retirement receipt was not issued for this generation.")
            if (
                candidate.reader.find_short_runtime_slot(slot.parent, version) != slot
                or runtime._check_admission_at(slot, version, payload_hash=binding["payload_hash"])
                != runtime.ADMIT_REUSE
            ):
                raise ValueError("Short application retirement requires exact completed construction.")
            receipt_state = prepare_cleanup(
                slot, binding, receipt, deadline=deadline, logical_version=version, _publication=publication,
            )
        else:
            receipt_state = state(receipt, _MAX_RECORD_BYTES)
        if receipt_state is None:
            raise ValueError("Issued short retirement receipt is missing.")
        evidence = {"receipt": str(receipt), "state": asdict(receipt_state)}
        if issued_state is None:
            _sync_directory(receipt.parent)
            if state(receipt, _MAX_RECORD_BYTES) != receipt_state:
                raise ValueError("Short retirement requires its original issued receipt.")
            issued_state = _write_once(issued, evidence, deadline, publication=publication)
        if issued_state is None or _record(issued, deadline, physical=issued_state) != evidence:
            raise ValueError("Short retirement requires its original issued receipt.")
        for parent in (root, slot.parent):
            _sync_directory(parent)
        unselected()
        remove_from_receipt(
            slot, binding, receipt, deadline=deadline, logical_version=version, _physical=receipt_state,
        )
        if state(issued, 4096) != issued_state or os.path.lexists(_native(slot)):
            raise RuntimeError("Short retirement changed before settlement.")
        _sync_directory(slot.parent)
        _native(issued).unlink()
        _sync_directory(root)
