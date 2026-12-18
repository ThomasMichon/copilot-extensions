"""Resolve the ordinary direct launch's same-user Copilot profile."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import stat
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from agent_remote_driver.session_host.child_io import take_child_options
from agent_remote_driver.session_preferences import (
    KEYS, PreferenceApplicationError, clean, launch_preferences, native_provider_requested,
    strip_comments,
)

LOCAL_SETTINGS_MAX_BYTES = 256 * 1024
_PROFILE_READ_TIMEOUT_SECONDS = 5.0
_READ_SLOTS = threading.BoundedSemaphore(4)
_OPTIONAL_READ_SLOTS = threading.BoundedSemaphore(2)
_MAX_WAITERS = 4
_ADMISSION_LOCK = threading.Lock()
_WAITERS: dict[asyncio.Future[None], tuple[asyncio.AbstractEventLoop, threading.BoundedSemaphore]] = {}
_T = TypeVar("_T")


class LocalProfileIOError(RuntimeError):
    """Local profile preparation could not finish within its launch budget."""


def _notify(waiter: asyncio.Future[None]) -> None:
    if not waiter.done():
        waiter.set_result(None)


def _release(slots: threading.BoundedSemaphore) -> None:
    with _ADMISSION_LOCK:
        slots.release()
        waiters = tuple(
            (waiter, loop) for waiter, (loop, pool) in _WAITERS.items() if pool is slots
        )
    for waiter, loop in waiters:
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(_notify, waiter)


async def _admit(slots: threading.BoundedSemaphore, deadline: float) -> None:
    loop = asyncio.get_running_loop()
    while (remaining := deadline - loop.time()) > 0:
        with _ADMISSION_LOCK:
            if slots.acquire(blocking=False):
                return
            if sum(pool is slots for _, pool in _WAITERS.values()) >= _MAX_WAITERS:
                raise LocalProfileIOError("settings-read-busy")
            waiter: asyncio.Future[None] = loop.create_future()
            _WAITERS[waiter] = (loop, slots)
        try:
            await asyncio.wait_for(waiter, timeout=remaining)
        except asyncio.TimeoutError:
            break
        finally:
            with _ADMISSION_LOCK:
                _WAITERS.pop(waiter, None)
    raise LocalProfileIOError("settings-read-timeout")


def _settings(path: Path) -> dict[str, Any]:
    entry = path.lstat()
    try:
        info = path.stat() if stat.S_ISLNK(entry.st_mode) else entry
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("settings must be a regular file")
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("settings must be a regular file")
            raw = stream.read(LOCAL_SETTINGS_MAX_BYTES + 1)
    except FileNotFoundError as error:
        raise ValueError("settings entry could not be opened") from error
    if len(raw) > LOCAL_SETTINGS_MAX_BYTES:
        raise ValueError("settings file is too large")
    data = json.loads(strip_comments(raw.decode("utf-8-sig")))
    if not isinstance(data, dict):
        raise ValueError("settings must be an object")
    return data


def local_profile_home(env: dict[str, str]) -> Path:
    if profile := clean(env.get("COPILOT_HOME")):
        home = Path(profile)
        if not home.is_absolute():
            raise ValueError("COPILOT_HOME must be absolute")
        return home
    if sys.platform == "win32":
        user_home = env.get("USERPROFILE") or env.get("HOMEDRIVE", "") + env.get("HOMEPATH", "")
    else:
        user_home = env.get("HOME") or ""
        if not user_home:
            import pwd

            user_home = pwd.getpwuid(os.getuid()).pw_dir
    home = Path(user_home)
    if not home.is_absolute():
        raise ValueError("execution home must be absolute")
    return home / ".copilot"


def local_child_environment(env: dict[str, str]) -> dict[str, str]:
    # Match the Host's two environment overlays and its case-insensitive
    # Windows variable lookup, then apply its explicit child-only removals.
    effective = {**os.environ, **env}
    if sys.platform == "win32":
        effective = {name.upper(): value for name, value in effective.items()}
    take_child_options(effective)
    return effective


def local_execution_preferences(argv: list[str], env: dict[str, str]) -> dict[str, Any]:
    effective = local_child_environment(env)
    status = "resolved"
    values: dict[str, str] = {}
    try:
        data = _settings(local_profile_home(effective) / "settings.json")
        for setting, key in KEYS.items():
            if setting in data and data[setting] is not None and not isinstance(data[setting], str):
                raise ValueError("settings preference must be a string")
            if value := clean(data.get(setting)):
                values[key] = value
    except FileNotFoundError:
        status = "missing"
    except (OSError, ValueError, KeyError):
        return {"status": "error", "reason": "settings-unavailable"}

    provider = native_provider_requested(effective)
    if provider:
        values.pop("model", None)
    sources = dict.fromkeys(values, "target-settings")
    for key, value in launch_preferences(argv, effective).items():
        values[key] = value
        sources[key] = "launch-profile"
    return {"status": status, "values": values, "sources": sources, "provider_selected": provider}


async def run_local_profile_io(
    operation: Callable[[], _T], *, timeout: float, optional: bool = False,
) -> _T:
    """Bound settings I/O without optional probes occupying required-read capacity."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    slots = _OPTIONAL_READ_SLOTS if optional else _READ_SLOTS
    await _admit(slots, deadline)
    result: asyncio.Future[_T] = loop.create_future()

    def publish_value(value: _T) -> None:
        if not result.done():
            result.set_result(value)

    def publish_error(error: Exception) -> None:
        if not result.done():
            result.set_exception(error)

    def read() -> None:
        try:
            try:
                value = operation()
            except Exception as error:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(publish_error, error)
            else:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(publish_value, value)
        finally:
            _release(slots)

    # A stalled filesystem call must not occupy the default executor or hold
    # up daemon shutdown. Its slot stays charged until the call actually ends.
    try:
        threading.Thread(target=read, name="bridge-local-acp-preferences", daemon=True).start()
    except RuntimeError as error:
        _release(slots)
        raise LocalProfileIOError("settings-worker-unavailable") from error
    try:
        return await asyncio.wait_for(result, timeout=max(0, deadline - loop.time()))
    except asyncio.TimeoutError as error:
        raise LocalProfileIOError("settings-read-timeout") from error


async def read_local_execution_preferences(
    argv: list[str], env: dict[str, str], *, timeout: float,
) -> dict[str, Any]:
    try:
        return await run_local_profile_io(
            lambda: local_execution_preferences(argv, env), timeout=timeout,
        )
    except LocalProfileIOError as error:
        return {"status": "error", "reason": str(error)}
    except ValueError:
        return {"status": "error", "reason": "invalid-child-environment"}


async def require_local_execution_preferences(
    argv: list[str], env: dict[str, str], *, timeout: float,
    on_event: Callable[[str, dict[str, Any]], None], requested: dict[str, str | None],
) -> dict[str, Any]:
    preferences = await read_local_execution_preferences(
        argv, env, timeout=min(timeout, _PROFILE_READ_TIMEOUT_SECONDS),
    )
    if preferences["status"] != "error":
        return preferences
    reason = preferences["reason"]
    on_event("preference_resolution", {
        "source": "target-settings", "status": "error", "reason": reason,
    })
    on_event("preference_application", {
        "status": "error", "effective": {},
        "requested": {key: value for key, value in requested.items() if value},
        "failures": [{"reason": reason}],
    })
    raise PreferenceApplicationError(
        f"target-settings error: local profile could not be resolved ({reason})"
    )
