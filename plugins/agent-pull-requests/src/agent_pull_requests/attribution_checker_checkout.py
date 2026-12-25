"""Export an immutable Git checkout for the isolated attribution checker."""

from __future__ import annotations

import os
import subprocess
import tarfile
from pathlib import Path, PurePosixPath

from agent_procutil import no_window_kwargs

from .attribution_recovery_proof import RecoveryRefusal, sha

CHECKOUT_LIMIT = 256 * 1024 * 1024


def checker_checkout(root: Path, head: str, checker: Path, expected: bytes, archive: Path) -> None:
    """No fetch, checkout or filters: export the locally reachable pinned object only."""
    sha(head)
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    try:
        with archive.open("wb") as stream:
            result = subprocess.run(
                ["git", "-C", str(root), "-c", "core.hooksPath=", "archive", "--format=tar", head],
                stdout=stream, stderr=subprocess.DEVNULL, env=env, timeout=20, check=False,
                **no_window_kwargs(),
            )
        if result.returncode or not 0 < archive.stat().st_size <= CHECKOUT_LIMIT:
            raise ValueError
        with tarfile.open(archive, mode="r:") as tree:
            member = tree.getmember(checker.as_posix())
            file = tree.extractfile(member) if member.isfile() else None
            if file is None or file.read(len(expected) + 1) != expected:
                raise ValueError
    except (OSError, ValueError, tarfile.TarError, subprocess.SubprocessError, KeyError):
        raise RecoveryRefusal("Local checkout cannot export the exact PR head and verified checker; fetch it normally") from None


def valid_checker_path(checker: Path) -> bool:
    path = PurePosixPath(checker.as_posix())
    return bool(path.parts and not path.is_absolute() and ".." not in path.parts)
