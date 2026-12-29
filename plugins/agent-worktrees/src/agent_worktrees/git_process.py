"""Private process composition for the Git wrapper, retaining caller-owned seams."""

from __future__ import annotations

import re
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TypedDict, cast

from agent_procutil import no_window_kwargs

_READ_ONLY_PROBES: ContextVar[bool] = ContextVar("git_read_only_probes", default=False)
_GIT_VERSION_CACHE: dict[str, tuple[int, int] | None] = {}
_GIT_VERSION_RE = re.compile(r"git version (\d+)\.(\d+)")
_PROMISOR_TRUTHY = frozenset({"true", "yes", "on", "1"})


class ReadOnlyGitUnsupportedError(RuntimeError):
    """Raised when a read-only Git probe cannot prevent partial-clone lazy fetch."""


def _run_promisor_config_query(
    git_exe: str,
    cwd: str | Path,
    *,
    env: dict[str, str] | None = None,
    config_file: Path | None = None,
) -> bool:
    cmd = [git_exe, "--no-optional-locks", "config", "--includes", "-z"]
    if config_file is not None:
        cmd.extend(["--file", str(config_file)])
    cmd.extend(["--get-regexp", r"^(remote\..*\.promisor|extensions\.partialclone)$"])
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return True
    if proc.returncode == 1 and not (proc.stdout or ""):
        return False
    if proc.returncode != 0:
        return True
    for entry in (proc.stdout or "").split("\0"):
        if not entry:
            continue
        key, has_sep, raw_val = entry.partition("\n")
        low_key = key.strip().lower()
        val = raw_val.strip().lower()
        if low_key == "extensions.partialclone" and val:
            return True
        if low_key.endswith(".promisor"):
            # In Git -z config output, a valueless boolean key omits '\n' and means true.
            if not has_sep or val in _PROMISOR_TRUTHY:
                return True
    return False


def _is_partial_clone(
    git_exe: str, cwd: str | Path | None, *, env: dict[str, str] | None = None,
) -> bool:
    """Resolve effective promisor/partial-clone config (including [include]/[includeIf]).

    Uses pure config-only ``git config --includes -z`` queries with the caller's
    selected ``env`` (never accesses the Git object store). Fails closed on
    unexpected config-read errors so older Git cannot silently lazy-fetch.
    """
    if cwd is None:
        return False
    if _run_promisor_config_query(git_exe, cwd, env=env):
        return True
    base = Path(cwd)
    for candidate in (base / ".git" / "config", base / "config"):
        if candidate.is_file() and _run_promisor_config_query(
            git_exe, cwd, env=env, config_file=candidate,
        ):
            return True
    return False


def _has_checkout_filters(
    git_exe: str,
    cwd: str | Path | None,
    *,
    env: dict[str, str] | None = None,
    git_version: tuple[int, int] | None = None,
    _visited: set[Path] | None = None,
) -> bool:
    """Detect whether tracked files or initialized submodules bind clean/process filters."""
    if cwd is None:
        return False
    base = Path(cwd)
    try:
        resolved_base = base.resolve()
    except OSError:
        return True
    visited = _visited if _visited is not None else set()
    if resolved_base in visited:
        return False
    visited.add(resolved_base)

    if (git_version is None or git_version < (2, 45)) and _is_partial_clone(
        git_exe, base, env=env,
    ):
        return True

    cmd = [
        git_exe, "--no-optional-locks", "config", "--includes", "-z",
        "--get-regexp", r"^filter\..*\.(clean|process)$",
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=base,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return True
    if proc.returncode not in (0, 1) or (proc.returncode == 1 and bool(proc.stdout or "")):
        return True
    configured_filters: set[str] = set()
    if proc.returncode == 0:
        for entry in (proc.stdout or "").split("\0"):
            if not entry:
                continue
            key, has_sep, raw_val = entry.partition("\n")
            if has_sep and raw_val.strip():
                parts = key.strip().split(".")
                if len(parts) >= 3 and parts[0].lower() == "filter":
                    configured_filters.add(".".join(parts[1:-1]))

    try:
        ls_proc = subprocess.run(
            [git_exe, "--no-optional-locks", "ls-files", "--stage", "-z"],
            cwd=base,
            env=env,
            capture_output=True,
            timeout=5,
            check=False,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return True
    if ls_proc.returncode != 0:
        return True

    regular_paths: list[bytes] = []
    submodule_paths: list[str] = []
    for raw_entry in ls_proc.stdout.split(b"\0"):
        if not raw_entry:
            continue
        meta, sep, raw_path = raw_entry.partition(b"\t")
        if not sep or not raw_path:
            continue
        mode = meta.split(b" ", 1)[0]
        if mode == b"160000":
            submodule_paths.append(raw_path.decode("utf-8", errors="surrogateescape"))
        else:
            regular_paths.append(raw_path)

    if configured_filters and regular_paths:
        try:
            attr_proc = subprocess.run(
                [git_exe, "--no-optional-locks", "check-attr", "--stdin", "-z", "filter"],
                cwd=base,
                env=env,
                input=b"\0".join(regular_paths) + b"\0",
                capture_output=True,
                timeout=5,
                check=False,
                **no_window_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            return True
        if attr_proc.returncode != 0:
            return True
        tokens = attr_proc.stdout.decode("utf-8", errors="replace").split("\0")
        for idx in range(0, len(tokens) - 2, 3):
            if tokens[idx + 1] == "filter" and tokens[idx + 2] in configured_filters:
                return True

    for sub_rel in submodule_paths:
        sub_dir = base / sub_rel
        try:
            if (sub_dir / ".git").exists() and _has_checkout_filters(
                git_exe, sub_dir, env=env, git_version=git_version, _visited=visited,
            ):
                return True
        except OSError:
            return True
    return False


def _git_version(git_exe: str) -> tuple[int, int] | None:
    if git_exe in _GIT_VERSION_CACHE:
        return _GIT_VERSION_CACHE[git_exe]
    try:
        proc = subprocess.run(
            [git_exe, "--version"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=5, check=False, **no_window_kwargs(),
        )
        match = _GIT_VERSION_RE.search(proc.stdout or "")
        version = (int(match.group(1)), int(match.group(2))) if match else None
    except (OSError, subprocess.SubprocessError, ValueError):
        version = None
    _GIT_VERSION_CACHE[git_exe] = version
    return version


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
        env = {**env, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1"}
        version = _git_version(command[0])
        if (version is None or version < (2, 45)) and _is_partial_clone(
            command[0], cwd, env=env,
        ):
            raise ReadOnlyGitUnsupportedError(
                "read-only Git probe cannot prevent partial-clone lazy fetch on Git < 2.45"
            )
        if "status" in command[1:] and _has_checkout_filters(
            command[0], cwd, env=env, git_version=version,
        ):
            raise ReadOnlyGitUnsupportedError(
                "read-only Git probe cannot run status on checkout with clean/process filters"
            )
        command = [
            command[0],
            "--no-optional-locks",
            "-c", "core.fsmonitor=false",
            "-c", "gc.auto=0",
            *command[1:],
        ]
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
