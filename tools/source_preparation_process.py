"""Adapt source preparation to the existing native process and permission owners."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager, nullcontext
import io
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import ModuleType
from typing import Any, BinaryIO, Iterator


def profile_worker_command(worker: Path, tool_dependencies: Path | None) -> list[str]:
    if tool_dependencies is None:
        return [sys.executable, str(worker)]
    from prepare_runtime_source import _check_ordinary_directory_chain

    if not tool_dependencies.is_absolute():
        raise ValueError("Profile worker requires an absolute recovery tool dependency directory")
    _check_ordinary_directory_chain(tool_dependencies)
    return [
        sys.executable, "-I", "-S", "-B", "-X", "utf8", "-c",
        "import runpy,sys;sys.path.append(sys.argv[1]);"
        "sys.argv=sys.argv[2:];runpy.run_path(sys.argv[0],run_name='__main__')",
        str(tool_dependencies), str(worker),
    ]


@contextmanager
def observe_profile_progress(
    profiles_root: Path, components: tuple[str, ...], *, enabled: bool,
    poll_interval: float | None = 0.1,
) -> Iterator[Callable[[], None]]:
    """Relay real per-component profile milestones to stderr across captured workers."""
    if not enabled or not components:
        yield lambda: None
        return
    total = len(components)
    milestones: list[tuple[Path, bool, str]] = []
    for index, name in enumerate(components, start=1):
        base = profiles_root / name
        milestones.extend((
            (base, True, f"({index}/{total}) {name}"),
            (base / "pylock.toml", False, f"({index}/{total}) {name}: lock resolved"),
            (base / "registry-lock.json", False, f"({index}/{total}) {name}: ready"),
        ))
    cursor = 0
    lock = threading.Lock()
    stop = threading.Event()

    def scan() -> None:
        nonlocal cursor
        with lock:
            while cursor < len(milestones):
                target, is_dir, label = milestones[cursor]
                try:
                    present = target.is_dir() if is_dir else target.is_file()
                except OSError:
                    present = False
                if not present:
                    return
                cursor += 1
                print(f"[prepare] {label}", file=sys.stderr, flush=True)

    if poll_interval is None:
        yield scan
        return

    interval = poll_interval

    def poll() -> None:
        while not stop.wait(interval):
            scan()

    watcher = threading.Thread(target=poll, daemon=True)
    watcher.start()
    try:
        yield scan
    finally:
        stop.set()
        watcher.join(timeout=1.0)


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


def _direct_binary_fd(stream: BinaryIO) -> int | None:
    """Return an open fd > 2 only for untransformed OS binary file streams (never wrappers like GzipFile)."""
    stream_type = type(stream)
    if stream_type is io.FileIO:
        raw: Any = stream
    elif stream_type in (io.BufferedWriter, io.BufferedRandom):
        raw = getattr(stream, "raw", None)
        if type(raw) is not io.FileIO:
            return None
    else:
        return None
    try:
        stream.flush()
        candidate_fd = raw.fileno()
    except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
        return None
    return candidate_fd if type(candidate_fd) is int and candidate_fd > 2 else None


def run(
    argv: list[str], *, deadline: float, cwd: str | Path | None = None,
    env: dict[str, str] | None = None, input: str | bytes | None = None,
    text: bool = False, encoding: str = "utf-8", errors: str = "strict",
    stdout: BinaryIO | None = None, capture_output: bool = True, stderr: int | None = None,
    timeout: float | None = None, check: bool = False, creationflags: int = 0,
    profile_progress: tuple[Path, tuple[str, ...]] | None = None,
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
    out_fd = _direct_binary_fd(stdout) if stdout is not None else None
    observer = (
        observe_profile_progress(profile_progress[0], profile_progress[1], enabled=True)
        if profile_progress is not None
        else nullcontext(lambda: None)
    )
    with observer as flush_progress:
        result: subprocess.CompletedProcess[Any] = owner.run_caller_owned(
            list(argv), cwd=cwd, env=env, timeout=remaining, binary=True,
            input_bytes=input.encode(encoding) if isinstance(input, str) else input,
            max_stdout_bytes=1 if out_fd is not None else (1 << 30),
            max_stderr_bytes=16 << 20,
            budget=budgets.OwnedExecutionBudget(end, min(5, remaining / 5)),
            stdout_fd=out_fd,
        )
        if result.returncode == 0:
            flush_progress()
    if stdout is not None and out_fd is None:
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
