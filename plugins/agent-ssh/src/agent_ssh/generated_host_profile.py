"""Export one attributable rendered direct Host block without invoking SSH."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

from ssh_manager.generated_profile import GeneratedHostProfile

from . import fragment_registry

_MAX_FRAGMENT = 1024 * 1024


def _read_generated(
    path: Path, proof: fragment_registry.ManagedFragment,
) -> bytes:
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if os.name != "posix" or not isinstance(nofollow, int):
        raise ValueError("Generated profile export requires POSIX custody")
    fd = os.open(path, os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        get_uid = getattr(os, "geteuid", None)
        if (
            not callable(get_uid) or not stat.S_ISREG(info.st_mode) or info.st_uid != get_uid()
            or info.st_mode & 0o022 or info.st_nlink != 1
            or fragment_registry.FileIdentity.from_stat(info) != proof.file_identity
        ):
            raise ValueError("Generated SSH fragment has changed or is not owned")
        raw = stream.read(_MAX_FRAGMENT + 1)
        after = os.fstat(stream.fileno())
    if (
        len(raw) > _MAX_FRAGMENT or fragment_registry.FileIdentity.from_stat(after) != proof.file_identity
        or fragment_registry.FileIdentity.from_stat(path.lstat()) != proof.file_identity
        or not proof.matches_document(raw.decode("utf-8-sig"))
    ):
        raise ValueError("Generated SSH fragment changed while reading")
    return raw


def export_profile(alias: str, *, config_d: Path | None = None) -> GeneratedHostProfile:
    report = fragment_registry.scan_fragment_registry(
        config_d, syntax_check=lambda _path, _aliases: None,
    )
    folded = alias.casefold()
    found = [entry for entry in report.entries.values() if folded in (a.casefold() for a in entry.aliases)]
    if (
        report.unscoped_blocking or folded in report.blocked_aliases or folded in report.indeterminate_aliases
        or len(found) != 1 or found[0].transport != "direct" or found[0].metadata is None
        or alias not in found[0].aliases
    ):
        raise ValueError("No unambiguous generated direct SSH profile for that alias")
    raw = _read_generated(Path(found[0].path), found[0])
    block: list[bytes] = []
    for line in raw.splitlines(keepends=True):
        parts = line.split()
        if parts and parts[0].lower() == b"host":
            if block:
                break
            if parts == [b"Host", alias.encode("ascii")]:
                block.append(line)
        elif block:
            block.append(line)
    profile = GeneratedHostProfile(alias, hashlib.sha256(raw).hexdigest(), b"".join(block))
    profile.payload()
    return profile


def run(args: argparse.Namespace) -> int:
    try:
        profile = export_profile(args.alias, config_d=args.config_d)
        print(json.dumps(profile.payload(), separators=(",", ":")))
    except (OSError, ValueError, RuntimeError):
        print("Generated SSH profile unavailable or unsupported", file=sys.stderr)
        return 1
    return 0
