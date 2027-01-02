"""Explicit, non-activating physical allocation for an application candidate."""

from __future__ import annotations

from contextlib import AbstractContextManager
import os
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, cast

from installer_dependency_policy import _native_retained_path

if TYPE_CHECKING:
    from installer_wheel_snapshot import WheelInstallInputs, WheelReuseInputs
    from runtime_application_artifacts import ShortApplicationSlot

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


def artifact_owner(root: Path, owner: Path) -> ModuleType:
    from runtime_application_install import _read, publication_directory

    tools = publication_directory(owner / "runtime")
    if tools.resolve().is_relative_to(root.resolve()):
        raise ValueError("Short application artifacts require an external prepared application.")
    path = tools / "runtime_application_artifacts.py"
    source = _read(path, limit=1 << 20)
    if source is None:
        raise ValueError("Prepared application is missing its artifact owner.")
    carrier = publication_directory(Path(__file__).parent) / path.name
    if carrier.is_relative_to(root.resolve()):
        raise ValueError("Short staging requires an external Source installer.")
    reference = _read(carrier, limit=1 << 20)
    if reference is None:
        raise ValueError("Short staging requires a Source installer with its artifact owner.")
    if source.replace(b"\r\n", b"\n") != reference.replace(b"\r\n", b"\n"):
        raise ValueError("Prepared application artifact owner is unverified.")
    artifacts = ModuleType("_short_application_artifacts")
    artifacts.__file__ = str(carrier)
    exec(compile(reference, str(carrier), "exec"), vars(artifacts))
    return artifacts


def open_short_slot(api: ModuleType, root: Path, version: str, owner: Path) -> ShortApplicationSlot:
    return cast("ShortApplicationSlot", artifact_owner(root, owner).ShortApplicationSlot(api, root, version))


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
            return self.short.create()
        existing = os.path.lexists(_native_retained_path(self.api.version_dir(self.root, self.version)))
        return cast(Path, self.api.slot(self.root, self.version, clean_incomplete=existing))

    def complete(
        self, payload_hash: str, dev_owner: str | None, wheels: WheelInstallInputs | WheelReuseInputs | None,
    ) -> None:
        if self.short is None:
            self.api.mark_complete(self.root, self.version, payload_hash=payload_hash, dev_owner=dev_owner)
        else:
            assert wheels is not None
            profile = wheels.receipt()
            self.short.seal({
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
