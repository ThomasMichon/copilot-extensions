"""Hand the resident mux daemon over between the legacy and new install footprints.

The legacy Manager root (``~/.worktree-manager``) and the new-footprint app root
(``~/.copilot-extensions/apps/worktree-manager``) each keep their own routing
table, so a daemon in one never sees a successor in the other as superseding
it. The profile's install-footprint selector decides which footprint serves:

* the selected footprint's resident daemon drains and shuts down a healthy
  daemon still routed in the other footprint;
* an unselected footprint's resident daemon retires itself once the selected
  footprint's daemon is confirmed healthy, so an older selected daemon that
  predates this handoff still converges on one daemon.

Neither side acts without a healthy daemon in the selected footprint, and a
custom ``WORKTREE_MANAGER_ROOT`` outside both footprints is never touched. The
daemon is a request server, not the PTY host, so hosted sessions survive.
"""

from __future__ import annotations

import os
import time
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zdd import routing

from . import mux_daemon_cutover

LEGACY = "legacy"
NEW = "new"
#: Seconds between handoff checks; the first check runs immediately.
CHECK_INTERVAL_S = 5.0
#: Consecutive healthy observations of the selected daemon before self-retirement.
CONFIRMATIONS = 2
_DRAIN_TIMEOUT_S = 0.5
_REQUEST_TIMEOUT_S = 3.0


@dataclass
class _State:
    next_check: float = 0.0
    confirms: int = 0


_STATES: weakref.WeakKeyDictionary[Any, _State] = weakref.WeakKeyDictionary()


def footprint_roots() -> dict[str, Path]:
    """The default Manager root of each install footprint for this profile."""
    profile = Path(os.environ.get("USERPROFILE") or os.path.expanduser("~"))
    return {
        LEGACY: profile / ".worktree-manager",
        NEW: Path.home() / ".copilot-extensions" / "apps" / "worktree-manager",
    }


def _key(path: Path) -> str:
    # Installed roots may carry the Windows extended-length prefix; resolve() keeps it.
    text = str(path.resolve())
    if os.name == "nt":
        if text[:8].casefold() == "\\\\?\\unc\\":
            text = "\\\\" + text[8:]
        elif text.startswith("\\\\?\\"):
            text = text[4:]
    return os.path.normcase(text)


def _same(left: Path, right: Path) -> bool:
    try:
        return _key(left) == _key(right)
    except OSError:
        return False


def classify(root: Path) -> tuple[str, Path] | None:
    """``(footprint, other footprint's root)`` for a default footprint root, else ``None``."""
    roots = footprint_roots()
    for name, path in roots.items():
        if _same(root, path):
            other = LEGACY if name == NEW else NEW
            return name, roots[other]
    return None


def selected_footprint() -> str | None:
    """The profile's selected footprint, or ``None`` when the selector is unreadable."""
    try:
        from .application_footprints import install_footprint

        return install_footprint()
    except (OSError, ValueError):
        return None


def _other_endpoint(root: Path) -> routing.Endpoint | None:
    try:
        table = routing.read_table(mux_daemon_cutover.routing_dir(root))
    except (OSError, ValueError, TypeError):
        return None
    raw = table.get("active") if isinstance(table, dict) else None
    endpoint = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
    if endpoint is None or not endpoint.port or endpoint.pid == os.getpid():
        return None
    return endpoint


def _healthy(endpoint: routing.Endpoint, root: Path) -> bool:
    return mux_daemon_cutover._health_check(
        endpoint.client_host, endpoint.port, root=root, timeout=_REQUEST_TIMEOUT_S,
    )


def _retire_other(endpoint: routing.Endpoint, root: Path) -> str:
    """Drain and shut down the unselected footprint's daemon; restore it if it stays busy."""
    try:
        from .mux_serving_observation import _existing_token

        token, _identity = _existing_token(root)
        client = mux_daemon_cutover.ControlClient(
            endpoint.base_url, root=root, token=token, timeout=_REQUEST_TIMEOUT_S,
        )
        # Not ControlClient.drain(): that adopts a successor routed in the *same* root.
        result = client._request(
            mux_daemon_cutover.drain_kind(),
            {"timeout": _DRAIN_TIMEOUT_S, "poll": 0.05, "force": False},
        )
        if result.get("drained"):
            client.shutdown()
            return "retired-other"
        client.undrain()
        return "drain-deferred"
    except Exception:  # noqa: BLE001 - the next check retries; serving must never fail here.
        return "retire-failed"


def sync(runtime: Any, *, resident: bool, now: float | None = None) -> str:
    """One throttled handoff check for ``runtime``; returns the action taken."""
    if not resident or runtime.passive or runtime.draining or runtime.shutdown_requested:
        return "inactive"
    state = _STATES.setdefault(runtime, _State())
    current = time.monotonic() if now is None else now
    if current < state.next_check:
        return "throttled"
    state.next_check = current + CHECK_INTERVAL_S
    mine = classify(Path(runtime.root))
    selected = selected_footprint()
    if mine is None or selected is None:
        state.confirms = 0
        return "not-applicable"
    footprint, other_root = mine
    endpoint = _other_endpoint(other_root)
    if endpoint is None or not _healthy(endpoint, other_root):
        state.confirms = 0
        return "no-other"
    if footprint == selected:
        state.confirms = 0
        return _retire_other(endpoint, other_root)
    state.confirms += 1
    if state.confirms < CONFIRMATIONS:
        return "confirming"
    runtime.begin_retire()
    return "retiring-self"
