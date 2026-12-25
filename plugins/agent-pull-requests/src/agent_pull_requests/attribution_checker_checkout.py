"""Bounded local export of the exact PR head and base Git history."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath

from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned

from .attribution_checker_executable import trusted_command
from .attribution_recovery_proof import RecoveryRefusal, sha

CHECKOUT_LIMIT = 256 * 1024 * 1024
_PACK_PROGRAM = """\
import subprocess, sys
_, git, root, head, base, output, limit = sys.argv
with subprocess.Popen(
    [git, '-C', root, 'pack-objects', '--stdout', '--revs', '--no-progress'],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
) as pack:
    try:
        pack.stdin.write((head + '\\n' + base + '\\n').encode())
        pack.stdin.close()
        remaining = int(limit)
        with open(output, 'wb') as stream:
            while chunk := pack.stdout.read(min(1024 * 1024, remaining + 1)):
                remaining -= len(chunk)
                if remaining < 0:
                    sys.exit(2)
                stream.write(chunk)
        sys.exit(pack.wait())
    finally:
        if pack.poll() is None:
            pack.kill()
"""


def checker_checkout(root: Path, head: str, base: str, checker: Path, expected: bytes, archive: Path) -> None:
    """No source mutation, fetch or filter execution; sandbox performs the checkout."""
    sha(head)
    sha(base)
    git = trusted_command("git", root)
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    try:
        blob = run_caller_owned(
            [git, "-C", str(root), "cat-file", "blob", f"{head}:{checker.as_posix()}"],
            cwd=archive.parent, env=env, timeout=10, binary=True,
            max_stdout_bytes=len(expected) + 1, max_stderr_bytes=4096,
        )
        if blob.returncode or blob.stdout != expected:
            raise ValueError
        result = run_caller_owned(
            [sys.executable, "-I", "-c", _PACK_PROGRAM, git, str(root), head, base, str(archive), str(CHECKOUT_LIMIT)],
            cwd=archive.parent, env=env, timeout=60, max_stdout_bytes=4096, max_stderr_bytes=4096,
        )
        if result.returncode or not 0 < archive.stat().st_size <= CHECKOUT_LIMIT:
            raise ValueError
    except OwnedCleanupError as error:
        while True:
            try:
                error.retry_cleanup(deadline=time.monotonic() + 2)
                break
            except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
                time.sleep(1)
        raise RecoveryRefusal("Pinned Git pack cleanup was delayed; no PR write attempted") from None
    except (OSError, ValueError, subprocess.SubprocessError, RuntimeError):
        raise RecoveryRefusal("Cannot pack the exact local PR head and base within the checker budget") from None


def valid_checker_path(checker: Path) -> bool:
    path = PurePosixPath(checker.as_posix())
    return bool(path.parts and not path.is_absolute() and ".." not in path.parts)
