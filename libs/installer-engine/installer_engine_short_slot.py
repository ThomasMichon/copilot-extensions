"""Explicit, non-activating physical allocation for an application candidate."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
from types import ModuleType
from typing import TYPE_CHECKING, Any, cast

from installer_dependency_policy import _native_retained_path

import versioned_runtime as runtime

if TYPE_CHECKING:
    from installer_wheel_snapshot import WheelInstallInputs, WheelReuseInputs

_ARTIFACT_OWNER_SHA256 = "5dfaf5c4f0967d3dacc0c19079f2df347bb23ca361ae1113515a59f73fc7f740"


def guardian_identity(api: ModuleType, candidate: Path | None) -> dict[str, Any]:
    if candidate is None:
        return {}
    if api.__file__ is None:
        raise ValueError("Child custody requires a sourced runtime module.")
    version = candidate.name
    options: dict[str, Any] = {
        "runtime_root": candidate.parent.parent, "runtime_path": Path(api.__file__),
    }
    if version.casefold().startswith("~s-"):
        reader = api._runtime_component("_short_runtime_slot")
        version = reader.read_short_runtime_version(candidate)
        if reader.find_short_runtime_slot(candidate.parent, version) != candidate:
            raise ValueError("Child custody requires the exact short application slot.")
        options["short_slot"] = candidate
    return {**options, "runtime_version": version}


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


class CandidatePaths:
    def __init__(
        self, api: ModuleType, root: Path, version: str,
        application: Path | None, short: ShortApplicationSlot | None,
    ) -> None:
        self.api, self.root, self.version, self.application, self.short = api, root, version, application, short

    def admission(self, payload_hash: str) -> str:
        if self.short is not None:
            return self.short.admission(payload_hash)
        if self.application is not None and (
            self.api._read_version_dir(self.root, self.version) != self.api.version_dir(self.root, self.version)
        ):
            raise ValueError("A short application candidate already owns this generation; refusing full-name allocation.")
        return cast(str, self.api.check_admission(self.root, self.version, payload_hash=payload_hash))

    def create(self) -> Path:
        if self.short is not None:
            assert self.application is not None
            self.short._artifacts(self.application)
            return self.short.create()
        existing = os.path.lexists(_native_retained_path(self.api.version_dir(self.root, self.version)))
        return cast(Path, self.api.slot(self.root, self.version, clean_incomplete=existing))

    def complete(
        self, payload_hash: str, dev_owner: str | None, wheels: WheelInstallInputs | WheelReuseInputs | None,
    ) -> None:
        if self.short is None:
            self.api.mark_complete(self.root, self.version, payload_hash=payload_hash, dev_owner=dev_owner)
        else:
            assert wheels is not None and self.application is not None
            profile = wheels.receipt()
            self.short.seal(self.application, {
                "component": profile["binding"]["component"], "payload_hash": payload_hash,
                "profile_lock_id": profile["lock_id"],
            }, deadline=wheels.deadline)
            self.short.complete(payload_hash)

    def retain(self, payload_hash: str, timeout: float) -> AbstractContextManager[tuple[Path, int]]:
        if self.short is not None:
            return self.short.retain(payload_hash, timeout)
        return cast(AbstractContextManager[tuple[Path, int]], self.api.retention_custody(
            self.root, self.version, payload_hash=payload_hash, timeout=timeout,
        ))


class ShortApplicationSlot:
    def __init__(self, root: Path, version: str) -> None:
        if not re.search(r"\.profile\.[0-9a-f]{16}$", version):
            raise ValueError("Short staging requires an exact Source/profile generation.")
        self.root, self.version = root, version
        self.reader = runtime._runtime_component("_short_runtime_slot")
        name: str = self.reader.short_runtime_name(version)
        self.path = runtime.versions_root(root) / name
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
        if info is not None and (
            not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
        ):
            raise ValueError("Application candidate requires ordinary slot directories.")
        return info

    def _selector(self, name: str) -> str | None:
        path = self.root / name
        info = self._stat(path)
        if info is None:
            return None
        if (
            not stat.S_ISREG(info.st_mode) or info.st_size > 256
            or getattr(info, "st_file_attributes", 0) & 0x400
        ):
            raise ValueError("Short staging requires ordinary runtime selectors.")
        read_selector: Callable[[Path], str] = runtime._runtime_component("versioned_runtime_publication").read_selector
        value = read_selector(path).strip()
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._+-]{0,253}[A-Za-z0-9])?", value):
            raise ValueError("Short staging requires a logical version in each existing selector.")
        return value

    def _guard(self) -> None:
        self._ordinary(self.root)
        self._ordinary(self.path.parent)
        if self._stat(runtime.version_dir(self.root, self.version)) is not None:
            raise ValueError("A full-name application slot already owns this generation.")
        selected = tuple(self._selector(name) for name in (runtime.CURRENT_VERSION_FILE, runtime.LAST_KNOWN_GOOD_FILE))
        if any(v and self.version.casefold() == v.casefold() for v in selected):
            raise ValueError("An existing selector names the short candidate generation.")
        if runtime.list_versions(self.root) and not any(
            v and self._ordinary(runtime.version_dir(self.root, v))
            and runtime.is_complete(self.root, v) and runtime.slot_python(self.root, v)
            for v in selected
        ):
            raise ValueError("Short staging requires an exact selection for incumbent runtimes.")

    def _admission(self, payload_hash: str, *, building: bool = False) -> str:
        self._guard()
        info = self._ordinary(self.path)
        if info is None and not building:
            return runtime.ADMIT_CONSTRUCT
        if (
            info is None
            or building and self.created != (info.st_dev, info.st_ino)
            or self.reader.find_short_runtime_slot(self.path.parent, self.version) != self.path
        ):
            raise ValueError("Application candidate no longer matches its short ownership binding.")
        decision = runtime._check_admission_at(self.path, self.version, payload_hash=payload_hash)
        if decision == runtime.ADMIT_CONSTRUCT and not building:
            return runtime.ADMIT_HEALTH_REPAIR_REQUIRED
        return decision

    def admission(self, payload_hash: str) -> str:
        return self._admission(payload_hash)

    def create(self) -> Path:
        with runtime._publication_lease(self.root):
            self._guard()
            if self._stat(self.retirement_record) is not None:
                raise ValueError("Short staging requires settlement of its prior retirement.")
            mkdir = runtime._runtime_component("versioned_runtime_identity").mkdir_private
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
        runtime._mark_complete_at(
            self.root, self.version, self.path, payload_hash=payload_hash,
            admission=lambda: self._admission(payload_hash, building=True),
        )

    def _artifacts(self, owner: Path) -> ModuleType:
        from runtime_application_install import _read, publication_directory

        tools = publication_directory(owner / "runtime")
        if tools.resolve().is_relative_to(self.root.resolve()):
            raise ValueError("Short application artifacts require an external prepared application.")
        path = tools / "runtime_application_artifacts.py"
        source = _read(path, limit=1 << 20)
        if source is None:
            raise ValueError("Prepared application is missing its artifact owner.")
        source = source.replace(b"\r\n", b"\n")
        if hashlib.sha256(source).hexdigest() != _ARTIFACT_OWNER_SHA256:
            raise ValueError("Prepared application artifact owner is unverified.")
        artifacts = ModuleType("_short_application_artifacts")
        artifacts.__file__ = str(path)
        exec(compile(source, str(path), "exec"), vars(artifacts))
        return artifacts

    def seal(self, owner: Path, binding: dict[str, str], *, deadline: float) -> None:
        if self._admission(binding["payload_hash"], building=True) != runtime.ADMIT_CONSTRUCT:
            raise RuntimeError("Short staging can only seal its unfinished construction.")
        artifacts = self._artifacts(owner)
        runtime._runtime_component("versioned_runtime_publication").prepare_retained_generation(self.path)
        artifacts.seal_inventory(self.path, binding, deadline=deadline, logical_version=self.version)

    def retire_unpublished(self, owner: Path, binding: dict[str, str], receipt: Path, *, deadline: float) -> None:
        """Use an admitted prepared application to retire one unpublished staging generation."""
        self._artifacts(owner).retire_unpublished(self, runtime, binding, receipt, deadline=deadline)

    @contextmanager
    def retain(self, payload_hash: str, timeout: float) -> Iterator[tuple[Path, int]]:
        with runtime._kernel_lease(
            self.root, self.version, kind="retention", shared=True, timeout=timeout,
        ) as descriptor:
            if self.admission(payload_hash) != runtime.ADMIT_REUSE:
                raise ValueError("Short application candidate is not complete and reusable.")
            yield self.path, descriptor
