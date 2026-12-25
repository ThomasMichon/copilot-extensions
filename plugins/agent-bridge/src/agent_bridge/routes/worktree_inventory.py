"""Passive inventory through the attributable Worktrees installation."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import subprocess
import threading
import time
from collections.abc import Callable
from typing import cast

from agent_procutil.owned_budget import OwnedExecutionBudget
from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned, run_owned

log = logging.getLogger("agent-bridge")
_CLEANUP_TIMEOUT = 5.0
_MAX_STDOUT = 16 * 1024 * 1024
_MAX_STDERR = 1024 * 1024
WINDOWS_CLEANUP_UNCONFIRMED = "worktree_owner_cleanup_unconfirmed"
WINDOWS_READ_BUSY = "worktree_owner_read_busy"
_windows_slots: dict[str, OwnedCleanupError | None] = {}
_windows_inflight: set[str] = set()
_windows_lock = threading.Lock()

# Per-crawl shared Worktrees launch selection: ``(prefix, env)`` where an empty
# ``prefix`` caches an already-observed unavailable Worktrees owner so N local
# inventory sources do not trigger N+1 redundant selection probes.
_CRAWL_SELECTION: contextvars.ContextVar[
    tuple[tuple[str, ...], dict[str, str] | None] | None
] = contextvars.ContextVar("agent_bridge_worktree_inventory_crawl_selection", default=None)


def windows_inventory_held() -> bool:
    """Unsettled native custody cannot be captured as completed state."""
    with _windows_lock:
        return bool(_windows_slots or _windows_inflight)


async def _join_windows_worker(
    operation: Callable[[], tuple[str | None, str]],
) -> tuple[str | None, str]:
    worker = asyncio.create_task(asyncio.to_thread(operation))
    cancellation = None
    while not worker.done():
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError as error:
            cancellation = error
    result = worker.result()
    if cancellation is not None:
        raise cancellation
    return result


async def _read_windows(
    project: str, argv: list[str], *, timeout: float, env: dict[str, str],
) -> tuple[str | None, str]:
    # Discovery and archive share the same local project owner.
    with _windows_lock:
        if project in _windows_inflight:
            return None, WINDOWS_READ_BUSY
        if project in _windows_slots and _windows_slots[project] is None:
            return None, WINDOWS_CLEANUP_UNCONFIRMED
        retained = _windows_slots.get(project)
        _windows_inflight.add(project)
    try:
        if retained is not None:
            def retry() -> tuple[str | None, str]:
                try:
                    retained.retry_cleanup(deadline=time.monotonic() + _CLEANUP_TIMEOUT)
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                    return None, WINDOWS_CLEANUP_UNCONFIRMED
                with _windows_lock:
                    del _windows_slots[project]
                return None, WINDOWS_READ_BUSY

            return await _join_windows_worker(retry)
        return await _join_windows_worker(
            lambda: _execute_windows(project, argv, timeout=timeout, env=env),
        )
    finally:
        with _windows_lock:
            _windows_inflight.remove(project)


def _execute_windows(
    project: str, argv: list[str], *, timeout: float, env: dict[str, str],
) -> tuple[str | None, str]:
    settled = threading.Event()
    failure: OwnedCleanupError | None = None
    outcome: tuple[str | None, str]
    try:
        result = run_caller_owned(
            argv, timeout=timeout, max_stdout_bytes=_MAX_STDOUT, max_stderr_bytes=_MAX_STDERR,
            env=env, binary=True, on_settled=settled.set,
            budget=OwnedExecutionBudget.from_timeout(
                timeout + _CLEANUP_TIMEOUT, cleanup_reserve=_CLEANUP_TIMEOUT,
            ),
        )
        outcome = (
            cast(bytes, result.stdout).decode("utf-8") if result.returncode == 0 else None,
            cast(bytes, result.stderr).decode("utf-8", errors="replace"),
        )
    except OwnedCleanupError as error:
        failure = error
        outcome = None, WINDOWS_CLEANUP_UNCONFIRMED
    except subprocess.TimeoutExpired:
        outcome = None, "worktree_owner_timeout"
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        outcome = None, type(error).__name__
    if failure is not None or not settled.is_set():
        log.warning("Passive inventory settlement is unconfirmed for %s", project)
        with _windows_lock:
            _windows_slots[project] = failure
        return None, WINDOWS_CLEANUP_UNCONFIRMED
    return outcome


async def _read_posix(
    argv: list[str], *, timeout: float, env: dict[str, str],
) -> tuple[str | None, str]:
    # This callback requests confirmed group retirement, not only signal delivery.
    settled = threading.Event()
    worker = asyncio.create_task(asyncio.to_thread(
        run_owned, argv, timeout=timeout, env=env, on_settled=settled.set,
    ))
    try:
        result = await asyncio.shield(worker)
    except asyncio.CancelledError:
        # Do not abandon the finite owner before its unreaped group is settled.
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        try:
            worker.result()
        except OwnedCleanupError:
            raise
        except Exception:
            pass
        raise
    except subprocess.TimeoutExpired:
        return None, "worktree_owner_timeout"
    except (OSError, ValueError, RuntimeError) as error:
        return None, type(error).__name__
    if not settled.is_set():
        return None, "worktree_owner_cleanup_unconfirmed"
    return (
        cast(str, result.stdout) if result.returncode == 0 else None,
        cast(str, result.stderr),
    )


async def read(
    project: str,
    args: list[str],
    *,
    timeout: float,
    prefix: list[str] | tuple[str, ...] | None = None,
    environment: dict[str, str] | None = None,
) -> tuple[str | None, str]:
    from ..session_lifecycle_cli import (
        _agent_worktrees_environment, _agent_worktrees_launch_prefix,
    )
    try:
        if prefix is None:
            scoped = _CRAWL_SELECTION.get()
            if scoped is not None:
                prefix, scoped_env = scoped
                if environment is None and scoped_env is not None:
                    environment = scoped_env
            else:
                prefix = await asyncio.to_thread(
                    _agent_worktrees_launch_prefix, allow_path_fallback=False,
                )
        if not prefix:
            return None, "worktree_owner_unavailable"
        if environment is None:
            environment = await asyncio.to_thread(_agent_worktrees_environment)
        argv = [*prefix, "--project", project, *args]
        if os.name != "nt":
            return await _read_posix(argv, timeout=timeout, env=environment)
    except (OSError, ValueError, RuntimeError) as error:
        return None, type(error).__name__
    return await _read_windows(project, argv, timeout=timeout, env=environment)
