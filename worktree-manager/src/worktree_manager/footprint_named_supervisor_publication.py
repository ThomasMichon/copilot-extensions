"""Reconcile one migration-owned fragment and its boot-link publication."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import footprint_migration_copy as copying
from .atomic_no_replace import move_no_replace as move_no_replace
from .footprint_follow import folder

_STAGE_TOKEN = re.compile(r"\.dispatch-supervisor-[a-zA-Z0-9_]+")
_LIMIT = 64 * 1024


def _identity(path: Path) -> list[int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    getuid = getattr(os, "getuid", None)
    if getuid is None or info.st_uid != getuid() or not info.st_ino:
        raise ValueError("foreign registration publication path")
    return [info.st_dev, info.st_ino]


def _ordinary_dir(path: Path) -> bool:
    return (
        _identity(path) is not None and stat.S_ISDIR(path.lstat().st_mode)
        and path.resolve(strict=True) == path
    )


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def journal_path(home: Path, name: str) -> Path:
    return journal_directory(home) / f"{name}.json"


def journal_directory(home: Path) -> Path:
    return folder(home) / "named-supervisor-publications"


class Publication:
    def __init__(
        self, home: Path, fragment: Path, link: Path, body: bytes | None,
        held: Mapping[str, Any], validate: Callable[[], None], *, profile_digest: str | None = None,
    ) -> None:
        self.fragment = fragment
        self.link = link
        self.body = body
        self.validate = validate
        self.record = journal_path(home, fragment.name)
        self.link_target = f"../{fragment.name}"
        stable_hold = {k: v for k, v in held.items() if k not in {"heldBy", "heldAt"}}
        self.binding = {
            "version": 1, "fragment": str(fragment), "link": str(link),
            "held": _sha(json.dumps(stable_hold, sort_keys=True).encode()),
        }
        if body is not None:
            self.binding["body"] = _sha(body)
        self.migration = held["heldBy"]
        self.profile_digest = profile_digest

    def pending(self) -> bool:
        return os.path.lexists(self.record)

    def _entry(self) -> dict[str, Any]:
        if not _ordinary_dir(self.record.parent):
            raise ValueError("redirected registration publication journal")
        stat_before = self.record.lstat()
        if (not stat.S_ISREG(stat_before.st_mode) or _identity(self.record) is None
                or stat.S_IMODE(stat_before.st_mode) != 0o600 or stat_before.st_size > _LIMIT):
            raise ValueError("registration publication journal is not a private ordinary file")
        with self.record.open("rb") as stream:
            data = json.loads(stream.read(_LIMIT + 1))
        if (not os.path.samestat(stat_before, self.record.lstat()) or not isinstance(data, dict)
                or any(data.get(key) != value for key, value in self.binding.items())
                or not isinstance(data.get("body"), str)
                or re.fullmatch(r"[a-f0-9]{64}", data["body"]) is None
                or (data.get("profileDigest") is not None and (
                    not isinstance(data["profileDigest"], str)
                    or re.fullmatch(r"[a-f0-9]{64}", data["profileDigest"]) is None
                ))
                or not isinstance(data.get("migration"), str) or not data["migration"]
                or data.get("phase") not in {"pending", "rolling-back"}
                or not isinstance(data.get("stage"), str)
                or _STAGE_TOKEN.fullmatch(data["stage"]) is None
                or data.get("unitDir") != _identity(self.fragment.parent)
                or data.get("wantsDir") != _identity(self.link.parent)
                or not _ordinary_dir(self.fragment.parent) or not _ordinary_dir(self.link.parent)):
            raise ValueError("registration publication journal contradicts the selected hold")
        return data

    def prepare(self) -> None:
        if sys.platform != "linux" or self.body is None or self.profile_digest is None:
            raise ValueError("named systemd publication requires Linux")
        self.validate()
        if not _ordinary_dir(self.fragment.parent):
            raise ValueError("unit publication directory is redirected or foreign-owned")
        self.link.parent.mkdir(mode=0o755, exist_ok=True)
        if not _ordinary_dir(self.link.parent):
            raise ValueError("wants directory is redirected or foreign-owned")
        copying._sync_directory(self.fragment.parent)
        if not self.record.parent.exists():
            copying.private_directory(self.record.parent)
        if not _ordinary_dir(self.record.parent):
            raise ValueError("redirected registration publication journal")

        with tempfile.NamedTemporaryFile(
            dir=self.fragment.parent, prefix=".dispatch-supervisor-", delete=False,
        ) as stream:
            staged_fragment = Path(stream.name)
            stream.write(self.body)
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
        staged_link = self.link.parent / staged_fragment.name
        staged_link.symlink_to(self.link_target)
        copying._sync_directory(staged_fragment.parent)
        copying._sync_directory(staged_link.parent)
        data = {
            **self.binding, "migration": self.migration, "phase": "pending",
            "profileDigest": self.profile_digest,
            "stage": staged_fragment.name, "unitDir": _identity(self.fragment.parent),
            "wantsDir": _identity(self.link.parent), "fragmentFile": _identity(staged_fragment),
            "linkFile": _identity(staged_link),
        }
        if not copying.create_private_exclusive(self.record, copying.json_bytes(data)):
            raise ValueError("another registration publication owns this unit")

    def _stage(self, data: Mapping[str, Any], target: Path) -> Path:
        name = data["stage"]
        if not isinstance(name, str) or _STAGE_TOKEN.fullmatch(name) is None:
            raise ValueError("invalid registration stage name")
        return target.parent / name

    def _verify_path(
        self, path: Path, identity: list[int], *, link: bool, body_digest: str,
    ) -> bool:
        current = _identity(path)
        if current is None:
            return False
        if current != identity:
            raise ValueError("registration publication entry no longer belongs to the migration")
        if link:
            if not path.is_symlink() or os.readlink(path) != self.link_target:
                raise ValueError("registration publication link was replaced")
        else:
            if not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError("registration publication fragment was replaced")
            with path.open("rb") as stream:
                body = stream.read(_LIMIT + 1)
                if len(body) > _LIMIT or _sha(body) != body_digest:
                    raise ValueError("registration publication fragment was edited")
        return True

    def profile_witness(self) -> str | None:
        witness = self._entry().get("profileDigest")
        return witness if isinstance(witness, str) else None

    def publish(
        self, check_effective: Callable[[], None], *, visible_only: bool = False,
        validate_profile: Callable[[str | None], None] = lambda _: None,
    ) -> None:
        data = self._entry()
        profile = data.get("profileDigest")
        if profile is None:
            raise ValueError("unwitnessed registration publication must be rolled back")
        if data["phase"] != "pending":
            raise ValueError("registration rollback must be completed before publication")
        entries = (
            (self.fragment, "fragmentFile", False), (self.link, "linkFile", True),
        )
        pending: list[tuple[Path, Path]] = []
        for path, key, is_link in entries:
            stage = self._stage(data, path)
            target_exists = self._verify_path(path, data[key], link=is_link, body_digest=data["body"])
            stage_exists = self._verify_path(stage, data[key], link=is_link, body_digest=data["body"])
            if target_exists == stage_exists:
                # Atomic rename consumed the stage if the link was ever visible.
                # A missing destination and stage is not permission to re-enable.
                raise ValueError("registration publication lost its pending or published entry")
            if stage_exists:
                pending.append((stage, path))
        if visible_only and pending:
            raise ValueError("registration has not published both entries before the hold")
        for stage, path in pending:
            self.validate()
            validate_profile(profile)
            move_no_replace(stage, path)
            copying._sync_directory(path.parent)
        self.validate()
        validate_profile(profile)
        check_effective()
        self.validate()
        for path, key, is_link in entries:
            if not self._verify_path(path, data[key], link=is_link, body_digest=data["body"]):
                raise ValueError("registration publication changed before commit")
        if self._entry() != data:
            raise ValueError("registration publication journal changed before commit")
        validate_profile(profile)
        self.record.unlink()
        copying._sync_directory(self.record.parent)

    def rolling_back(self) -> bool:
        return self.pending() and self._entry()["phase"] == "rolling-back"

    def rollback(self, reload_manager: Callable[[], None]) -> None:
        data = self._entry()
        entries = (
            (self.link, "linkFile", True), (self.fragment, "fragmentFile", False),
        )
        for path, key, is_link in entries:
            target_exists = self._verify_path(path, data[key], link=is_link, body_digest=data["body"])
            stage_exists = self._verify_path(
                self._stage(data, path), data[key], link=is_link, body_digest=data["body"],
            )
            if target_exists and stage_exists:
                raise ValueError("registration rollback found duplicate entries")
            if not (target_exists or stage_exists) and data["phase"] != "rolling-back":
                raise ValueError("registration rollback cannot distinguish an operator change")
        self.validate()
        if data["phase"] != "rolling-back":
            data["phase"] = "rolling-back"
            copying.write_json_private(self.record, data)
        for path, key, is_link in entries:
            for entry in (path, self._stage(data, path)):
                self.validate()
                if self._verify_path(entry, data[key], link=is_link, body_digest=data["body"]):
                    entry.unlink()
                    copying._sync_directory(entry.parent)
        reload_manager()
        self.validate()
        self._entry()
        self.record.unlink()
        copying._sync_directory(self.record.parent)
