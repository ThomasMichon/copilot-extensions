"""Private process composition for the Git wrapper, retaining caller-owned seams."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import subprocess
import time
from typing import TypedDict, cast

_READ_ONLY_PROBES: ContextVar[bool] = ContextVar("git_read_only_probes", default=False)


@contextmanager
def read_only_git_probes() -> Iterator[None]:
    """Disable optional Git index locks, fsmonitor spawns, auto-gc, and lazy fetches."""
    token = _READ_ONLY_PROBES.set(True)
    try:
        yield
    finally:
        _READ_ONLY_PROBES.reset(token)

ProcessResult = subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]
ProcessRunner = Callable[..., ProcessResult]
TextRunner = Callable[..., subprocess.CompletedProcess[str]]


class GitProbeOptions(TypedDict, total=False):
    timeout: float
    kill_tree: bool
    observation_deadline: float


class NoHooksOptions(TypedDict, total=False):
    no_hooks: bool


class _BoundedOptions(TypedDict, total=False):
    observation_deadline: float


def current_branch(
    cwd: str | Path, *, timeout: float | None, kill_tree: bool,
    observation_deadline: float | None, run: TextRunner,
    use_file_probe: bool = False,
) -> str | None:
    if use_file_probe and (
        observation_deadline is None or time.monotonic() < observation_deadline
    ):
        from . import git_classification_memo

        resolved, branch = git_classification_memo.read_current_branch(Path(cwd))
        if resolved:
            return branch
    options: GitProbeOptions = {}
    if timeout is not None:
        options["timeout"] = timeout
    if kill_tree:
        options["kill_tree"] = True
    if observation_deadline is not None:
        options["observation_deadline"] = observation_deadline
    result = run("rev-parse", "--abbrev-ref", "HEAD", cwd=cwd, check=False, **options)
    if result.returncode != 0:
        return None
    name = result.stdout.strip()
    return None if name == "HEAD" else name


def execute(
    command: list[str], *, cwd: str | Path | None, env: dict[str, str],
    capture: bool, timeout: float | None, kill_tree: bool,
    input_data: bytes | None, observation_deadline: float | None,
    run: ProcessRunner, bounded_run: ProcessRunner,
    window_options: Callable[[], Mapping[str, object]],
    soft_timeout: float | None = None,
) -> ProcessResult:
    if _READ_ONLY_PROBES.get() and command:
        command = [
            command[0],
            "--no-optional-locks",
            "-c", "core.fsmonitor=false",
            "-c", "gc.auto=0",
            *command[1:],
        ]
        env = {**env, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1"}
    if (
        timeout is None and soft_timeout is None and kill_tree
        and capture and input_data is None and observation_deadline is None
    ):
        from agent_procutil.owned_process import run_caller_owned

        result = run_caller_owned(
            command, cwd=cwd, env=env, timeout=None, binary=True,
            max_stdout_bytes=8 * 1024 * 1024, max_stderr_bytes=8 * 1024 * 1024,
        )
        return subprocess.CompletedProcess(
            result.args, result.returncode,
            result.stdout.decode("utf-8", errors="replace"),
            result.stderr.decode("utf-8", errors="replace"),
        )
    if soft_timeout is not None and observation_deadline is None:
        if input_data is not None or not capture:
            raise ValueError("soft timeout requires captured text output without input")
        from agent_procutil.owned_process import run_owned

        return cast(ProcessResult, run_owned(
            command, cwd=cwd, env=env, timeout=timeout, soft_timeout=soft_timeout,
            errors="replace",
        ))
    if observation_deadline is not None or (kill_tree and timeout is not None):
        bounded: _BoundedOptions = {}
        if observation_deadline is not None:
            bounded["observation_deadline"] = observation_deadline
        if input_data is not None:
            return bounded_run(
                command, cwd=cwd, env=env, timeout=timeout,
                binary=True, input=input_data, **bounded,
            )
        return bounded_run(command, cwd=cwd, env=env, timeout=timeout, **bounded)
    if input_data is not None:
        return run(
            command, cwd=cwd, capture_output=capture, env=env, timeout=timeout,
            input=input_data, **window_options(),
        )
    return run(
        command, cwd=cwd, capture_output=capture, env=env, timeout=timeout,
        text=True, encoding="utf-8", errors="replace", **window_options(),
    )
