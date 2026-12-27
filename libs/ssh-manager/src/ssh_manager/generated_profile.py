"""The narrow direct Agent SSH profile contract consumed by managed Host launches."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config_sources import SSHConfig

CONTRACT = "agent-ssh.generated-host-profile"
MAX_PROFILE_BYTES = 16 * 1024
_HEX = re.compile(r"[0-9a-f]{64}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_TOKEN = re.compile(r"[A-Za-z0-9_./~,:+@=-]+")
_PATH_OPTIONS = frozenset({"identityfile", "userknownhostsfile", "globalknownhostsfile"})
_SAFE_OPTIONS = _PATH_OPTIONS | {
    "hostname", "port", "user", "hostkeyalias", "stricthostkeychecking", "identitiesonly",
    "hashknownhosts", "checkhostip", "updatehostkeys", "hostkeyalgorithms", "macs",
    "pubkeyacceptedalgorithms", "preferredauthentications",
}


def generated_destination(data: bytes, alias: str) -> dict[str, str]:
    """Parse only admissible rendered SSH; reject unknown directives, not just known bad ones."""
    if not 0 < len(data) <= MAX_PROFILE_BYTES or not _NAME.fullmatch(alias):
        raise ValueError("Generated SSH profile has an invalid alias or size")
    if any(byte < 32 and byte not in (9, 10, 13) or byte == 127 for byte in data) or b"\r" in data.replace(b"\r\n", b""):
        raise ValueError("Generated SSH profile contains unsupported control bytes")
    lines = data.decode("ascii").splitlines()
    if not lines or lines[0].split() != ["Host", alias]:
        raise ValueError("Generated SSH profile does not bind the selected alias")
    options: dict[str, str] = {}
    for line in lines[1:]:
        pieces = line.split()
        if not pieces:
            continue
        if not line.startswith((" ", "\t")) or len(pieces) != 2:
            raise ValueError("Unsupported generated SSH profile syntax")
        key, value = pieces[0].casefold(), pieces[1]
        if key in options or key not in _SAFE_OPTIONS or not _TOKEN.fullmatch(value):
            raise ValueError("Unsupported generated SSH profile option")
        if key in _PATH_OPTIONS and not value.startswith(("/", "~/")):
            raise ValueError("Generated SSH file path is not explicit")
        options[key] = value
    strict = options.get("stricthostkeychecking")
    if strict not in {"yes", "ask", "accept-new"}:
        raise ValueError("Generated SSH profile does not verify host keys")
    port = options.get("port", "22")
    if len(port) > 5 or not port.isdigit() or not 0 < int(port) <= 65535 or str(int(port)) != port:
        raise ValueError("Generated SSH profile has an invalid port")
    hostname, user = options.get("hostname", alias), options.get("user")
    if not _NAME.fullmatch(hostname) or user is None or not _NAME.fullmatch(user):
        raise ValueError("Generated SSH profile does not bind the destination")
    result = {"hostname": hostname, "port": port, "user": user}
    if "hostkeyalias" in options:
        result["hostkeyalias"] = options["hostkeyalias"]
    return result


@dataclass(frozen=True, repr=False)
class GeneratedHostProfile:
    alias: str
    source_revision: str
    data: bytes = field(repr=False)

    def payload(self) -> dict[str, Any]:
        if not _HEX.fullmatch(self.source_revision):
            raise ValueError("Generated SSH profile is missing its source revision")
        return {
            "contract": CONTRACT, "version": 1, "alias": self.alias,
            "source_revision": self.source_revision,
            "peer": generated_destination(self.data, self.alias),
            "sha256": hashlib.sha256(self.data).hexdigest(),
            "profile": base64.b64encode(self.data).decode("ascii"),
        }

    @classmethod
    def from_payload(cls, raw: object, alias: str) -> GeneratedHostProfile:
        if not isinstance(raw, dict) or not isinstance(raw.get("profile"), str):
            raise ValueError("Generated SSH profile receipt is missing or malformed")
        encoded = raw["profile"]
        revision = raw.get("source_revision")
        if (
            type(raw.get("version")) is not int or not isinstance(revision, str)
            or len(encoded) > 4 * ((MAX_PROFILE_BYTES + 2) // 3)
        ):
            raise ValueError("Generated SSH profile receipt is malformed")
        profile = cls(alias, revision, base64.b64decode(encoded, validate=True))
        if raw != profile.payload():
            raise ValueError("Generated SSH profile receipt does not agree with its bytes")
        return profile


class RetainedGeneratedProfile:
    """One invocation owner's private copy, independent of the mutable emitter output."""

    def __init__(self, profile: GeneratedHostProfile) -> None:
        if os.name != "posix":
            raise ValueError("Generated SSH profile copies require POSIX custody")
        self.destination = generated_destination(profile.data, profile.alias)
        self._profile = profile
        self._directory = tempfile.TemporaryDirectory(prefix="agent-ssh-profile-")
        directory = Path(self._directory.name).resolve(strict=True)
        self._path = directory / "profile"
        try:
            with self._path.open("xb") as stream:
                self._path.chmod(0o400)
                stream.write(profile.data)
            self._directory_id = self._identity(directory.lstat())
            self._file_id = self._identity(self._path.lstat())
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _identity(info: os.stat_result) -> tuple[int, int, int, int]:
        return info.st_dev, info.st_ino, info.st_mode, info.st_uid

    def ssh_config(self, *, forwarding: bool = False) -> SSHConfig:
        try:
            parent = self._path.parent.lstat()
            before = self._path.lstat()
            nofollow = getattr(os, "O_NOFOLLOW", None)
            if (
                self._identity(parent) != self._directory_id or stat.S_IMODE(parent.st_mode) != 0o700
                or self._identity(before) != self._file_id or stat.S_IMODE(before.st_mode) != 0o400
                or not isinstance(nofollow, int)
            ):
                raise ValueError("not the retained file")
            fd = os.open(self._path, os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(fd, "rb") as stream:
                if (
                    self._identity(os.fstat(stream.fileno())) != self._file_id
                    or stream.read(MAX_PROFILE_BYTES + 1) != self._profile.data
                ):
                    raise ValueError("not the retained bytes")
        except (OSError, ValueError):
            raise ConnectionError("Retained generated SSH profile is unavailable") from None
        options = {"StrictHostKeyChecking": "yes", "ForwardAgent": "no", "ForkAfterAuthentication": "no"}
        if not forwarding:
            options["ClearAllForwardings"] = "yes"
        return SSHConfig(
            host_alias=self._profile.alias, config_file=str(self._path),
            effective_config=tuple(self.destination.items()), extra_options=options,
        )

    def get_ssh_config(self) -> SSHConfig:
        return self.ssh_config()

    def refresh(self) -> SSHConfig:
        return self.get_ssh_config()

    def close(self) -> None:
        self._directory.cleanup()
