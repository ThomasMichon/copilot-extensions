"""Shared SSH reachability probe used by ``verify`` and ``refresh-mesh``."""

from __future__ import annotations

import asyncio
import contextlib
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TypeVar

from agent_procutil import no_window_flags

IS_WINDOWS = sys.platform == "win32"
_ORIG_SUBPROCESS_RUN = subprocess.run

DEFAULT_VERIFY_RETRIES = 2
DEFAULT_RETRY_DELAY = 1.0
MAX_RETRY_DELAY = 4.0
_STDERR_TAIL_BYTES = 8192
_MAX_DIAGNOSTIC_CHARS = 200
_STDERR_DRAIN_GRACE_SECONDS = 0.5

_R = TypeVar("_R")

_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(authorization\s*:\s*(?:(?:bearer|basic)\s+)?|bearer\s+)[^\s,;'\"]+"
)
_SECRET_KV_RE = re.compile(
    r"(?i)\b(token|password|passwd|secret|api[_-]?key|access[_-]?key|credential)"
    r"\s*([=:])\s*[^\s,;'\"]+"
)
_TOKEN_PREFIX_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b")
_HOME_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\Users\\[^\\/\s:;'\"]+|/(?:Users|home)/[^\\/\s:;'\"]+)"
)
_GENERIC_PROXY_EOF_RE = re.compile(
    r"(?i)^(?:"
    r"connection closed by (?:unknown|remote) port \d+"
    r"|kex_exchange_identification:\s*connection closed by remote host"
    r"|ssh_exchange_identification:\s*connection closed by remote host"
    r"|banner exchange:\s*connection to unknown port \d+.*"
    r")$"
)
_NOISE_PREFIX_RE = re.compile(r"(?i)^(?:warning:\s*permanently added\b|debug\d+:)")
_NON_RETRYABLE_RE = re.compile(
    r"(?i)(?:"
    r"permission denied"
    r"|too many authentication failures"
    r"|no more authentication methods to try"
    r"|host key verification failed"
    r"|remote host identification has changed"
    r"|bad configuration option"
    r"|no such identity"
    r"|permissions .+ are too open"
    r")"
)


@dataclass(frozen=True)
class ProbeResult:
    """Outcome of an SSH reachability probe with sanitized failure detail."""

    reachable: bool
    reason: str = ""
    attempts: int = 1
    timed_out: bool = False
    returncode: int | None = None


def _clean_line(raw: str) -> str:
    text = _ANSI_RE.sub("", raw)
    text = _CONTROL_RE.sub(" ", text)
    return " ".join(text.split())


def _redact_diagnostic(line: str) -> str:
    text = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", line)
    text = _SECRET_KV_RE.sub(r"\1\2[REDACTED]", text)
    text = _TOKEN_PREFIX_RE.sub("[REDACTED]", text)
    text = _HOME_PATH_RE.sub("~", text)
    if len(text) > _MAX_DIAGNOSTIC_CHARS:
        text = text[: _MAX_DIAGNOSTIC_CHARS - 3].rstrip() + "..."
    return text


def _pick_diagnostic_line(lines: Sequence[str]) -> str:
    cleaned = [line for raw in lines if (line := _clean_line(raw))]
    if not cleaned:
        return ""
    selected_idx = len(cleaned) - 1
    for idx in range(len(cleaned) - 1, -1, -1):
        if not _NOISE_PREFIX_RE.match(cleaned[idx]):
            selected_idx = idx
            break
    selected = cleaned[selected_idx]
    if _GENERIC_PROXY_EOF_RE.match(selected):
        for idx in range(selected_idx - 1, -1, -1):
            candidate = cleaned[idx]
            if not _NOISE_PREFIX_RE.match(candidate) and not _GENERIC_PROXY_EOF_RE.match(
                candidate
            ):
                return candidate
    return selected


def sanitize_probe_error(
    raw: bytes | str | None,
    *,
    timed_out: bool = False,
    returncode: int | None = None,
    timeout: int | None = None,
) -> str:
    """Extract a bounded, single-line, redacted reason from SSH or proxy stderr."""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
    elif isinstance(raw, str):
        text = raw
    else:
        text = ""
    line = _pick_diagnostic_line(text.splitlines())
    redacted = _redact_diagnostic(line) if line else ""
    if timed_out:
        prefix = f"timed out after {timeout}s" if timeout is not None else "timed out"
        if redacted:
            combined = f"{prefix} ({redacted})"
            if len(combined) > _MAX_DIAGNOSTIC_CHARS:
                combined = combined[: _MAX_DIAGNOSTIC_CHARS - 3].rstrip() + "..."
            return combined
        return prefix
    if redacted:
        return redacted
    if returncode is not None and returncode != 0:
        return f"ssh exited with code {returncode}"
    return ""


def is_retryable_failure(result: ProbeResult) -> bool:
    """Return True when a failed probe may succeed on a bounded retry."""
    if result.reachable:
        return False
    if result.timed_out:
        return True
    if result.reason and _NON_RETRYABLE_RE.search(result.reason):
        return False
    return True


def _retry_backoff(attempt: int, base_delay: float) -> float:
    if base_delay <= 0:
        return 0.0
    delay: float = base_delay * (2 ** (attempt - 1))
    return min(delay, MAX_RETRY_DELAY)


def _validate_retry_args(retries: int, retry_delay: float) -> None:
    if type(retries) is not int or retries < 0:
        raise ValueError("SSH probe retries must be a non-negative integer")
    if isinstance(retry_delay, bool) or retry_delay < 0:
        raise ValueError("SSH probe retry_delay must be non-negative")


async def _drain_stderr_tail(stream: asyncio.StreamReader, buf: bytearray) -> None:
    try:
        while chunk := await stream.read(4096):
            buf.extend(chunk)
            if len(buf) > _STDERR_TAIL_BYTES:
                del buf[:-_STDERR_TAIL_BYTES]
    except OSError:
        return


async def _probe_windows_detail(
    name: str, timeout: int, *, config_file: str | None = None,
) -> ProbeResult:
    if type(timeout) is not int or timeout <= 0:
        raise ValueError("Windows SSH probe timeout must be a positive integer")
    from ssh_manager import proxy as ssh_proxy
    from ssh_manager.config_sources import SSHProfileSource
    from ssh_manager.process import terminate_ssh_process_tree

    support = getattr(ssh_proxy, "WINDOWS_OWNED_PROBE_VERSION", None)
    if type(support) is not int or support != 1:
        raise RuntimeError("Owned Windows probe support is unavailable; update the SSH runtime")
    executable = shutil.which("ssh")
    if executable is None:
        raise FileNotFoundError("OpenSSH client executable `ssh` is not available")
    source = SSHProfileSource(
        name, config_file=config_file, resolve_timeout=timeout, ssh_executable=executable,
    )
    config = await asyncio.to_thread(source.get_ssh_config)
    args = [executable]
    if config_file is not None:
        args.extend(["-F", config_file])
    args.extend([
        "-T", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout}",
        "-o", "StrictHostKeyChecking=accept-new", name, "exit 0",
    ])
    process = await ssh_proxy.create_ssh_subprocess(
        *args,
        config=config, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    stderr_tail = bytearray()
    stderr_stream = getattr(process, "stderr", None)
    drain_task: asyncio.Task[None] | None = (
        asyncio.create_task(_drain_stderr_tail(stderr_stream, stderr_tail))
        if isinstance(stderr_stream, asyncio.StreamReader)
        else None
    )
    timed_out = False
    returncode: int | None = None
    try:
        returncode = await asyncio.wait_for(process.wait(), timeout=timeout)
        if drain_task is not None:
            with contextlib.suppress(asyncio.TimeoutError, OSError):
                await asyncio.wait_for(drain_task, timeout=_STDERR_DRAIN_GRACE_SECONDS)
    except asyncio.TimeoutError:
        timed_out = True
    finally:
        try:
            await terminate_ssh_process_tree(process)
        finally:
            if drain_task is not None:
                if not drain_task.done():
                    drain_task.cancel()
                await asyncio.gather(drain_task, return_exceptions=True)
    if not timed_out and returncode == 0:
        return ProbeResult(reachable=True, returncode=0)
    return ProbeResult(
        reachable=False,
        reason=sanitize_probe_error(
            bytes(stderr_tail),
            timed_out=timed_out,
            returncode=returncode,
            timeout=timeout,
        ),
        timed_out=timed_out,
        returncode=returncode,
    )


async def _probe_windows(
    name: str, timeout: int, *, config_file: str | None = None,
) -> bool:
    return (await _probe_windows_detail(name, timeout, config_file=config_file)).reachable


def _probe_posix_sync_detail(name: str, timeout: int) -> ProbeResult:
    try:
        proc = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                f"ConnectTimeout={timeout}",
                "-o",
                "StrictHostKeyChecking=accept-new",
                name,
                "exit 0",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=timeout,
            creationflags=no_window_flags(),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return ProbeResult(
            reachable=False,
            reason=sanitize_probe_error(exc.stderr, timed_out=True, timeout=timeout),
            timed_out=True,
        )
    if proc.returncode == 0:
        return ProbeResult(reachable=True, returncode=0)
    raw_stderr = getattr(proc, "stderr", None)
    return ProbeResult(
        reachable=False,
        reason=sanitize_probe_error(raw_stderr, returncode=proc.returncode, timeout=timeout),
        returncode=proc.returncode,
    )


async def _probe_posix_async_detail(name: str, timeout: int) -> ProbeResult:
    """Async POSIX SSH reachability probe with owned child-process cleanup."""
    process = await asyncio.create_subprocess_exec(
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={timeout}",
        "-o",
        "StrictHostKeyChecking=accept-new",
        name,
        "exit 0",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    stderr_tail = bytearray()
    drain_task: asyncio.Task[None] | None = (
        asyncio.create_task(_drain_stderr_tail(process.stderr, stderr_tail))
        if process.stderr is not None
        else None
    )
    timed_out = False
    returncode: int | None = None
    try:
        returncode = await asyncio.wait_for(process.wait(), timeout=timeout)
        if drain_task is not None:
            with contextlib.suppress(asyncio.TimeoutError, OSError):
                await asyncio.wait_for(drain_task, timeout=_STDERR_DRAIN_GRACE_SECONDS)
    except asyncio.TimeoutError:
        timed_out = True
    finally:
        try:
            if process.returncode is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.wait()
        finally:
            if drain_task is not None:
                if not drain_task.done():
                    drain_task.cancel()
                await asyncio.gather(drain_task, return_exceptions=True)
    if not timed_out and returncode == 0:
        return ProbeResult(reachable=True, returncode=0)
    return ProbeResult(
        reachable=False,
        reason=sanitize_probe_error(
            bytes(stderr_tail),
            timed_out=timed_out,
            returncode=returncode,
            timeout=timeout,
        ),
        timed_out=timed_out,
        returncode=returncode,
    )


async def _probe_posix_async(name: str, timeout: int) -> bool:
    return (await _probe_posix_async_detail(name, timeout)).reachable


def _probe_with_retries_sync(
    name: str,
    timeout: int,
    *,
    retries: int,
    retry_delay: float,
    probe_fn: Callable[[str, int], ProbeResult],
) -> ProbeResult:
    last = ProbeResult(reachable=False)
    for attempt in range(1, retries + 2):
        last = probe_fn(name, timeout)
        if last.reachable:
            return ProbeResult(reachable=True, attempts=attempt, returncode=last.returncode)
        if attempt > retries or not is_retryable_failure(last):
            return ProbeResult(
                reachable=False,
                reason=last.reason,
                attempts=attempt,
                timed_out=last.timed_out,
                returncode=last.returncode,
            )
        delay = _retry_backoff(attempt, retry_delay)
        if delay > 0:
            time.sleep(delay)
    return ProbeResult(
        reachable=False,
        reason=last.reason,
        attempts=retries + 1,
        timed_out=last.timed_out,
        returncode=last.returncode,
    )


async def _probe_with_retries_async(
    name: str,
    timeout: int,
    *,
    retries: int,
    retry_delay: float,
    probe_coro: Callable[[str, int], Awaitable[ProbeResult]],
) -> ProbeResult:
    last = ProbeResult(reachable=False)
    for attempt in range(1, retries + 2):
        last = await probe_coro(name, timeout)
        if last.reachable:
            return ProbeResult(reachable=True, attempts=attempt, returncode=last.returncode)
        if attempt > retries or not is_retryable_failure(last):
            return ProbeResult(
                reachable=False,
                reason=last.reason,
                attempts=attempt,
                timed_out=last.timed_out,
                returncode=last.returncode,
            )
        delay = _retry_backoff(attempt, retry_delay)
        if delay > 0:
            await asyncio.sleep(delay)
    return ProbeResult(
        reachable=False,
        reason=last.reason,
        attempts=retries + 1,
        timed_out=last.timed_out,
        returncode=last.returncode,
    )


def probe_alias_detail(
    name: str,
    timeout: int,
    *,
    retries: int = 0,
    retry_delay: float = DEFAULT_RETRY_DELAY,
    config_file: str | None = None,
) -> ProbeResult:
    """Probe ``ssh <name> exit 0`` with optional bounded transient retries and diagnostics."""
    _validate_retry_args(retries, retry_delay)
    if IS_WINDOWS:
        return asyncio.run(
            _probe_with_retries_async(
                name,
                timeout,
                retries=retries,
                retry_delay=retry_delay,
                probe_coro=lambda alias, t: _probe_windows_detail(
                    alias, t, config_file=config_file,
                ),
            )
        )
    return _probe_with_retries_sync(
        name,
        timeout,
        retries=retries,
        retry_delay=retry_delay,
        probe_fn=_probe_posix_sync_detail,
    )


def probe_alias(name: str, timeout: int) -> bool:
    """Return ``True`` if ``ssh <name> exit 0`` succeeds within *timeout* seconds.

    A shell-agnostic no-op is required: ``true`` is a POSIX shell builtin that
    does not exist on a pwsh remote shell (the DefaultShell on every
    Windows/dtssh host in this mesh), so it made every such host register as a
    false-negative "unreachable" even though the SSH session itself
    authenticated and ran fine (copilot-extensions#2199). ``exit 0`` is valid,
    no-op syntax under both pwsh and POSIX shells (bash/sh).
    """
    return probe_alias_detail(name, timeout, retries=0).reachable


async def _probe_many_async(
    names: Sequence[str],
    timeout: int,
    *,
    max_workers: int,
    probe_coro: Callable[[str, int], Awaitable[_R]],
) -> list[_R]:
    """Probe aliases concurrently with bounded fan-out and single-pass cancellation.

    Uses ``asyncio.wait()`` rather than ``asyncio.gather()`` so cancelling the
    parent does not prematurely cancel children and trigger a second cancel
    while slower siblings are awaiting SSH process-tree cleanup.
    """
    if not names:
        return []
    semaphore = asyncio.Semaphore(max(1, int(max_workers)))

    async def _run_one(alias: str) -> _R:
        async with semaphore:
            return await probe_coro(alias, timeout)

    tasks: list[asyncio.Task[_R]] = [asyncio.create_task(_run_one(name)) for name in names]
    try:
        done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        for task in done:
            task.result()
        return [task.result() for task in tasks]
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _probe_many_windows(
    names: Sequence[str],
    timeout: int,
    *,
    max_workers: int,
    config_file: str | None = None,
) -> list[bool]:
    """Probe multiple Windows aliases concurrently with bounded fan-out."""
    return await _probe_many_async(
        names,
        timeout,
        max_workers=max_workers,
        probe_coro=lambda alias, t: _probe_windows(alias, t, config_file=config_file),
    )


def supports_async_batch() -> bool:
    """Return True when multi-host probing can use the cancellable asyncio path."""
    return IS_WINDOWS or subprocess.run is _ORIG_SUBPROCESS_RUN


def probe_aliases_detail(
    names: Sequence[str],
    timeout: int,
    *,
    max_workers: int,
    retries: int = 0,
    retry_delay: float = DEFAULT_RETRY_DELAY,
    config_file: str | None = None,
) -> list[ProbeResult]:
    """Run bounded parallel SSH probes returning sanitized diagnostics per host."""
    _validate_retry_args(retries, retry_delay)
    if IS_WINDOWS:
        return asyncio.run(
            _probe_many_async(
                names,
                timeout,
                max_workers=max_workers,
                probe_coro=lambda alias, t: _probe_with_retries_async(
                    alias,
                    t,
                    retries=retries,
                    retry_delay=retry_delay,
                    probe_coro=lambda target, limit: _probe_windows_detail(
                        target, limit, config_file=config_file,
                    ),
                ),
            )
        )
    return asyncio.run(
        _probe_many_async(
            names,
            timeout,
            max_workers=max_workers,
            probe_coro=lambda alias, t: _probe_with_retries_async(
                alias,
                t,
                retries=retries,
                retry_delay=retry_delay,
                probe_coro=_probe_posix_async_detail,
            ),
        )
    )


def probe_aliases(
    names: Sequence[str],
    timeout: int,
    *,
    max_workers: int,
    config_file: str | None = None,
) -> list[bool]:
    """Run bounded parallel SSH probes on one cancellable main-thread event loop."""
    if IS_WINDOWS:
        return asyncio.run(
            _probe_many_windows(
                names,
                timeout,
                max_workers=max_workers,
                config_file=config_file,
            )
        )
    return asyncio.run(
        _probe_many_async(
            names,
            timeout,
            max_workers=max_workers,
            probe_coro=_probe_posix_async,
        )
    )


_ORIG_PROBE_ALIASES = probe_aliases
