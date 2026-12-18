"""Resolve the ordinary direct launch's same-user Copilot profile."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import stat
import sys
import threading
from pathlib import Path
from typing import Any

from agent_remote_driver.session_host.child_io import take_child_options
from agent_remote_driver.session_preferences import (
    KEYS, clean, launch_preferences, native_provider_requested, strip_comments,
)

_MAX_SETTINGS_BYTES = 256 * 1024
_READ_SLOTS = threading.BoundedSemaphore(4)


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
            raw = stream.read(_MAX_SETTINGS_BYTES + 1)
    except FileNotFoundError as error:
        raise ValueError("settings entry could not be opened") from error
    if len(raw) > _MAX_SETTINGS_BYTES:
        raise ValueError("settings file is too large")
    data = json.loads(strip_comments(raw.decode("utf-8-sig")))
    if not isinstance(data, dict):
        raise ValueError("settings must be an object")
    return data


def _profile_home(env: dict[str, str]) -> Path:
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


def local_execution_preferences(argv: list[str], env: dict[str, str]) -> dict[str, Any]:
    # Match the Host's two environment overlays and its case-insensitive
    # Windows variable lookup, then apply its explicit child-only removals.
    effective = {**os.environ, **env}
    if sys.platform == "win32":
        effective = {name.upper(): value for name, value in effective.items()}
    take_child_options(effective)

    status = "resolved"
    values: dict[str, str] = {}
    try:
        data = _settings(_profile_home(effective) / "settings.json")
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


async def read_local_execution_preferences(
    argv: list[str], env: dict[str, str], *, timeout: float,
) -> dict[str, Any]:
    slots = _READ_SLOTS
    if not slots.acquire(blocking=False):
        return {"status": "error", "reason": "settings-read-busy"}
    loop = asyncio.get_running_loop()
    result: asyncio.Future[dict[str, Any]] = loop.create_future()

    def publish(value: dict[str, Any]) -> None:
        if not result.done():
            result.set_result(value)

    def read() -> None:
        try:
            value = local_execution_preferences(argv, env)
        except Exception:
            value = {"status": "error", "reason": "settings-resolution-failed"}
        finally:
            slots.release()
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(publish, value)

    # A stalled filesystem call must not occupy the default executor or hold
    # up daemon shutdown. Its slot stays charged until the call actually ends.
    try:
        threading.Thread(target=read, name="bridge-local-acp-preferences", daemon=True).start()
    except RuntimeError:
        slots.release()
        return {"status": "error", "reason": "settings-worker-unavailable"}
    try:
        return await asyncio.wait_for(result, timeout=timeout)
    except asyncio.TimeoutError:
        return {"status": "error", "reason": "settings-read-timeout"}
