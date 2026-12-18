"""Resolve the ordinary direct launch's same-user Copilot profile."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

from agent_remote_driver.session_host.child_io import take_child_options
from agent_remote_driver.session_preferences import (
    KEYS, clean, launch_preferences, native_provider_requested, strip_comments,
)

_MAX_SETTINGS_BYTES = 256 * 1024


def _settings(path: Path) -> dict[str, Any]:
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("settings must be a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("settings must be a regular file")
        raw = stream.read(_MAX_SETTINGS_BYTES + 1)
    if len(raw) > _MAX_SETTINGS_BYTES:
        raise ValueError("settings file is too large")
    data = json.loads(strip_comments(raw.decode("utf-8-sig")))
    if not isinstance(data, dict):
        raise ValueError("settings must be an object")
    return data


def local_execution_preferences(argv: list[str], env: dict[str, str]) -> dict[str, Any]:
    # Match the Host's two environment overlays and its case-insensitive
    # Windows variable lookup, then apply its explicit child-only removals.
    effective = {**os.environ, **env}
    if os.name == "nt":
        effective = {name.upper(): value for name, value in effective.items()}
    take_child_options(effective)

    profile = clean(effective.get("COPILOT_HOME"))
    if profile and not Path(profile).is_absolute():
        return {"status": "error", "reason": "relative-profile"}
    if not profile and any(
        effective.get(name) != os.environ.get(name) for name in ("HOME", "USERPROFILE")
    ):
        return {"status": "error", "reason": "execution-home-overridden"}

    status = "resolved"
    values: dict[str, str] = {}
    try:
        home = Path(profile) if profile else Path.home() / ".copilot"
        data = _settings(home / "settings.json")
        for setting, key in KEYS.items():
            if setting in data and data[setting] is not None and not isinstance(data[setting], str):
                raise ValueError("settings preference must be a string")
            if value := clean(data.get(setting)):
                values[key] = value
    except FileNotFoundError:
        status = "missing"
    except (OSError, ValueError, RuntimeError):
        return {"status": "error", "reason": "settings-unavailable"}

    provider = native_provider_requested(effective)
    if provider:
        values.pop("model", None)
    sources = dict.fromkeys(values, "target-settings")
    for key, value in launch_preferences(argv, effective).items():
        values[key] = value
        sources[key] = "launch-profile"
    return {"status": status, "values": values, "sources": sources, "provider_selected": provider}
