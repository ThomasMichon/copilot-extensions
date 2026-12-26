"""Bounded local export of the exact PR head and base Git history."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any

from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned

from .attribution_checker_executable import trusted_command
from .attribution_checker_custody import CheckerLease, require_clear, settle_native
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


def checker_checkout(
    root: Path, head: str, base: str, checker: Path, expected: bytes, archive: Path,
    *, lease: CheckerLease | None = None,
) -> None:
    """No source mutation, fetch or filter execution; sandbox performs the checkout."""
    require_clear()
    sha(head)
    sha(base)
    git = trusted_command("git", root)
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if lease is None:
            return run_caller_owned(argv, **kwargs)
        return lease.run_native(lambda settled: run_caller_owned(argv, on_settled=settled, **kwargs))

    try:
        version = run([git, "--version"], cwd=archive.parent, env=env, timeout=5,
                                   max_stdout_bytes=256, max_stderr_bytes=4096)
        match = re.match(r"git version (\d+)\.(\d+)(?:\.|\s|$)", str(version.stdout))
        if version.returncode or match is None or tuple(map(int, match.groups())) < (2, 45):
            raise RecoveryRefusal("Recovery requires Git 2.45 or newer to disable implicit object fetching")
        shallow = run(
            [git, "-C", str(root), "rev-parse", "--is-shallow-repository"],
            cwd=archive.parent, env=env, timeout=5, max_stdout_bytes=32, max_stderr_bytes=4096,
        )
        if shallow.returncode or str(shallow.stdout).strip() != "false":
            raise RecoveryRefusal("Recovery requires a non-shallow clone with the exact PR head and base")
        blob = run(
            [git, "-C", str(root), "cat-file", "blob", f"{head}:{checker.as_posix()}"],
            cwd=archive.parent, env=env, timeout=10, binary=True,
            max_stdout_bytes=len(expected) + 1, max_stderr_bytes=4096,
        )
        if blob.returncode or blob.stdout != expected:
            raise ValueError
        result = run(
            [sys.executable, "-I", "-c", _PACK_PROGRAM, git, str(root), head, base, str(archive), str(CHECKOUT_LIMIT)],
            cwd=archive.parent, env=env, timeout=60, max_stdout_bytes=4096, max_stderr_bytes=4096,
        )
        if result.returncode or not 0 < archive.stat().st_size <= CHECKOUT_LIMIT:
            raise ValueError
    except OwnedCleanupError as error:
        settle_native(error, archive.parent)
        if lease is not None:
            lease.native_settled()
        raise RecoveryRefusal("Pinned Git pack cleanup was delayed; no PR write attempted") from None
    except RecoveryRefusal:
        raise
    except (OSError, ValueError, subprocess.SubprocessError, RuntimeError):
        raise RecoveryRefusal("Cannot pack the exact local PR head and base within the checker budget") from None


def valid_checker_path(checker: Path) -> bool:
    path = PurePosixPath(checker.as_posix())
    return bool(
        path.parts and not path.is_absolute() and ".." not in path.parts
        and not path.as_posix().startswith("-")
    )
