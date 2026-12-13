"""Adapt source preparation to the existing native process and permission owners."""
from __future__ import annotations

from contextlib import contextmanager
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import ModuleType
from typing import Any, BinaryIO, Iterator


@contextmanager
def discard_on_failure(output: Path, *, enabled: bool) -> Iterator[None]:
    """Leave nothing behind when preparation of a just-created output directory fails.

    An unconfirmed native cleanup means a child or its output workers may still use the directory,
    so it is retained and the original failure propagates with its custody intact.
    """
    created = output.stat()
    try:
        yield
    except BaseException as error:
        if enabled and _cleanup_unconfirmed(error):
            print(f"Failed preparation output is retained at {output} until native cleanup settles", file=sys.stderr)
            raise
        if enabled and not procutil_module("scratch").remove_scratch(
            output, expected_directory_identity=(created.st_dev, created.st_ino),
        ):
            message = f"Failed preparation output could not be fully removed and remains at {output}"
            if isinstance(error, Exception):
                raise OSError(message) from error
            print(message, file=sys.stderr)
        raise


def _cleanup_unconfirmed(failure: BaseException) -> bool:
    unconfirmed = procutil_module("owned_process").OwnedCleanupError
    seen: set[int] = set()
    pending: list[BaseException] = [failure]
    while pending:
        link = pending.pop()
        if id(link) in seen:
            continue
        if isinstance(link, unconfirmed):
            return True
        seen.add(id(link))
        # An explicit cause does not hide an unsettled-cleanup error held as the implicit context.
        pending.extend(item for item in (link.__cause__, link.__context__) if item is not None)
    return False


def procutil_module(name: str) -> ModuleType:
    source = Path(__file__).resolve().parents[1] / "libs" / "agent-procutil" / "src"
    if not source.is_dir():
        source = Path(__file__).resolve().parent.parent / "runtime-input-provider/libs/agent-procutil/src"
    previous = sys.path.copy()
    try:
        sys.path.insert(0, str(source))
        from agent_procutil import (
            _daemon_instance_owner, owned_budget, owned_process, python_cache_permissions, scratch,
        )

        module = {
            "_daemon_instance_owner": _daemon_instance_owner,
            "owned_budget": owned_budget,
            "owned_process": owned_process,
            "python_cache_permissions": python_cache_permissions,
            "scratch": scratch,
        }[name]
    finally:
        sys.path[:] = previous
    loaded = module.__file__
    if loaded is None or Path(loaded).resolve() != (source / "agent_procutil" / (name + ".py")).resolve():
        raise ImportError("source preparation requires its repository process utilities")
    return module


def run(
    argv: list[str], *, deadline: float, cwd: str | Path | None = None,
    env: dict[str, str] | None = None, input: str | bytes | None = None,
    text: bool = False, encoding: str = "utf-8", errors: str = "strict",
    stdout: BinaryIO | None = None, capture_output: bool = True, stderr: int | None = None,
    timeout: float | None = None, check: bool = False, creationflags: int = 0,
) -> subprocess.CompletedProcess[Any]:
    """Reserve native settlement inside, never after, the caller's deadline."""
    from math import isfinite

    if type(deadline) not in (int, float) or not isfinite(deadline):
        raise ValueError("source preparation requires a finite deadline")
    owner = procutil_module("owned_process")
    budgets = procutil_module("owned_budget")
    started = time.monotonic()
    end = deadline if timeout is None else min(deadline, started + timeout)
    remaining = end - started
    if remaining <= 0:
        raise subprocess.TimeoutExpired(argv, 0)
    out_fd: int | None = None
    if stdout is not None and not isinstance(input, bytes):
        try:
            stdout.flush()
            out_fd = stdout.fileno()
        except (AttributeError, OSError, io.UnsupportedOperation):
            out_fd = None
    if stdout is not None and out_fd is not None:
        # Stream child stdout directly to the caller's open file descriptor via
        # run_owned(output_fds=...) so large archives (e.g. git archive) never
        # buffer hundreds of megabytes as base64+JSON in RAM.
        with tempfile.TemporaryFile() as stderr_file:
            result: subprocess.CompletedProcess[Any] = owner.run_owned(
                list(argv), cwd=cwd, env=env, timeout=remaining,
                input_text=input if isinstance(input, str) else None,
                capture=False,
                output_fds={"stdout": out_fd, "stderr": stderr_file.fileno()},
                budget=budgets.OwnedExecutionBudget(end, min(5, remaining / 5)),
            )
            stderr_file.seek(0)
            raw_stderr = stderr_file.read(16 << 20)
        result.stdout = None
        result.stderr = raw_stderr.decode(encoding, errors) if text else raw_stderr
    else:
        result = owner.run_caller_owned(
            list(argv), cwd=cwd, env=env, timeout=remaining, binary=True,
            input_bytes=input.encode(encoding) if isinstance(input, str) else input,
            max_stdout_bytes=1 << 30, max_stderr_bytes=16 << 20,
            budget=budgets.OwnedExecutionBudget(end, min(5, remaining / 5)),
        )
        if stdout is not None:
            view = memoryview(result.stdout)
            for offset in range(0, len(view), 1 << 20):
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(argv, remaining)
                stdout.write(view[offset:offset + (1 << 20)])
            result.stdout = None
        if text:
            result.stdout = result.stdout.decode(encoding, errors) if result.stdout is not None else None
            result.stderr = result.stderr.decode(encoding, errors) if result.stderr is not None else None
    if check:
        result.check_returncode()
    if time.monotonic() >= deadline:
        raise subprocess.TimeoutExpired(argv, remaining)
    return result
