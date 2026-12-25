"""End-to-end logging for ACP lifecycle calls and stalled launches."""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Iterator
from typing import Any

from .acp_permission_posture import PREAPPROVAL_ARGS
from .spawn_target import has_copilot_option

log = logging.getLogger("agent-bridge")


@contextlib.contextmanager
def acp_call(method: str, **fields: Any) -> Iterator[None]:
    """Log one ACP request's start, outcome and elapsed time."""
    detail = " ".join(f"{key}={value}" for key, value in fields.items() if value is not None)
    log.info("ACP %s: sent %s", method, detail)
    started = time.monotonic()
    try:
        yield
    except BaseException as exc:
        log.warning(
            "ACP %s: no result after %.1fs (%s) %s",
            method, time.monotonic() - started, type(exc).__name__, detail,
        )
        raise
    log.info("ACP %s: ok in %.1fs %s", method, time.monotonic() - started, detail)


def launch_stall_details(client: Any, copilot_args: list[str]) -> dict[str, Any]:
    """Describe what a timed-out launch was (not) waiting on."""
    preapproved = has_copilot_option(copilot_args, PREAPPROVAL_ARGS)
    if getattr(client, "_on_permission", None) is not None:
        # Requests go to the caller's callback; Bridge cannot see whether one waits.
        return {"permission_pending": None, "permission_delegated": True,
                "launch_preapproved": preapproved}
    pending = getattr(client, "_pending_permission_future", None) is not None
    details: dict[str, Any] = {
        "permission_pending": pending,
        "launch_preapproved": preapproved,
    }
    if not pending and not preapproved:
        details["hint"] = (
            "No ACP permission request is pending and the launch was not pre-approved; "
            "Copilot may be waiting on an approval it does not forward over ACP "
            "(for example a repository extension launch)."
        )
    return details
