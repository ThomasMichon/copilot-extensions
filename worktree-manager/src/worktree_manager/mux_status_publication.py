"""Publish Manager-owned mux presentation through the selected transport."""

from __future__ import annotations

from collections.abc import Callable
import subprocess
import threading
from typing import Any

from agent_procutil import no_window_kwargs

from . import mux_discovery

_FORMATTED_LEGACY_SESSIONS: set[tuple[str, str]] = set()
_FORMATTED_LEGACY_LOCK = threading.Lock()
_FORMATTED_LEGACY_MAX = 512


def apply_status_options(
    entry: dict[str, Any], values: dict[str, str], *,
    run: Callable[..., subprocess.CompletedProcess[str]],
) -> bool:
    """Require native PSMux readback; retain the bounded legacy tmux writer."""
    mux_bin = entry["mux_bin"]
    if not mux_discovery.passive_cli_supported(mux_bin):
        from agent_remote_driver.mux_status import apply_psmux_status

        ownership_fields = {"@aw_updater", "@aw_updater_prefix"}
        if any(not isinstance(value, str) for value in values.values()):
            return False
        # These fields elect legacy per-session writers. Manager already owns
        # this mapping; acknowledging them must not mutate native ownership.
        presentation = {
            option: value for option, value in values.items() if option not in ownership_fields
        }
        if not presentation:
            return True
        if not entry.get("last_status_rendered_at") or "@aw_ctx" in presentation:
            presentation = {
                "status": "on", "status-interval": "15",
                "status-left-length": "100", "status-left": "#{@aw_ctx} ",
                "status-right-length": "150", "status-right": "#{@aw_seg} %H:%M ",
                **presentation,
            }
        return apply_psmux_status(
            entry["mux_session"], entry.get("session_incarnation", ""),
            presentation,
        )
    session = entry["mux_session"]
    incarnation = str(entry.get("session_incarnation") or "")
    format_key = (session, incarnation)
    with _FORMATTED_LEGACY_LOCK:
        force_formats = (
            ("@aw_ctx" in values or "@aw_seg" in values)
            and format_key not in _FORMATTED_LEGACY_SESSIONS
        )
    rendered_values = mux_discovery.initial_status_values(
        entry, values, force_formats=force_formats,
    )
    initialized_formats = "status-left" in rendered_values and "status-left" not in values
    all_ok = True
    for option, value in rendered_values.items():
        try:
            result = run(
                [mux_bin, "set-option", "-t", session, str(option), str(value)],
                capture_output=True, text=True, timeout=15, **no_window_kwargs(),
            )
            if result.returncode != 0:
                all_ok = False
        except Exception:
            all_ok = False
    if all_ok and initialized_formats:
        with _FORMATTED_LEGACY_LOCK:
            if len(_FORMATTED_LEGACY_SESSIONS) >= _FORMATTED_LEGACY_MAX:
                _FORMATTED_LEGACY_SESSIONS.clear()
            _FORMATTED_LEGACY_SESSIONS.add(format_key)
    return all_ok
